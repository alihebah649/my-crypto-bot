from __future__ import annotations

import json

from core.postgres_evidence_store import PostgresEvidenceStore, safe_database_error
from core.paper_btc_recovery_events import (
    EVIDENCE_TYPE as BTC_RECOVERY_EVIDENCE_TYPE,
    build_btc_recovery_event,
)
from core import render_egress_metrics


class _FakeResult:
    def __init__(self, rowcount: int = 0, rows=None):
        self.rowcount = rowcount
        self._rows = list(rows or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeDatabase:
    def __init__(self):
        self.rows = {}
        self.schema_created = False
        self.count_queries = 0
        self.upsert_queries = 0
        self.read_only_transactions = 0
        self.read_only_selects = 0
        self.btc_sequence_unique_index_created = False


class _FakeConnection:
    closed = False

    def __init__(self, db: _FakeDatabase):
        self.db = db
        self.in_transaction = False
        self.read_only = False

    def execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        self.in_transaction = True
        if normalized.startswith("SET TRANSACTION READ ONLY"):
            self.read_only = True
            self.db.read_only_transactions += 1
            return _FakeResult()
        if self.read_only and normalized.startswith((
            "CREATE ", "INSERT ", "UPDATE ", "DELETE ", "ALTER ", "DROP "
        )):
            raise AssertionError("write statement attempted in READ ONLY transaction")
        if normalized.startswith("CREATE TABLE"):
            self.db.schema_created = True
            return _FakeResult()
        if normalized.startswith("CREATE UNIQUE INDEX"):
            if "IDX_PAPER_BTC_RECOVERY_EVENT_SEQUENCE_UNIQUE" in normalized:
                sequences = [
                    int(payload["event_sequence"])
                    for (kind, _), payload in self.db.rows.items()
                    if kind == BTC_RECOVERY_EVIDENCE_TYPE
                    and payload.get("event_sequence") is not None
                ]
                if len(sequences) != len(set(sequences)):
                    raise RuntimeError("duplicate BTC Recovery event sequence")
                self.db.btc_sequence_unique_index_created = True
            return _FakeResult()
        if normalized.startswith("CREATE INDEX"):
            return _FakeResult()
        if normalized.startswith("INSERT INTO PAPER_EVIDENCE"):
            is_upsert = "DO UPDATE" in normalized
            if is_upsert:
                self.db.upsert_queries += 1
            affected = 0
            if len(params) % 3:
                raise AssertionError("Paper evidence insert parameters must be triplets")
            for offset in range(0, len(params), 3):
                evidence_type, identity_key, payload = params[offset:offset + 3]
                key = (evidence_type, identity_key)
                if key in self.db.rows and not is_upsert:
                    continue
                self.db.rows[key] = json.loads(payload)
                affected += 1
            return _FakeResult(rowcount=affected)
        if normalized.startswith("SELECT COUNT(*)"):
            self.db.count_queries += 1
            evidence_type = params[0]
            count = sum(1 for key in self.db.rows if key[0] == evidence_type)
            return _FakeResult(rows=[(count,)])
        if normalized.startswith("SELECT IDENTITY_KEY"):
            evidence_type = params[0]
            identities = set(params[1])
            rows = [
                (identity,) for (kind, identity) in self.db.rows
                if kind == evidence_type and identity in identities
            ]
            return _FakeResult(rows=rows)
        if normalized.startswith("SELECT PAYLOAD"):
            if self.read_only:
                self.db.read_only_selects += 1
            evidence_type = params[0]
            if "IDENTITY_KEY = %S" in normalized:
                identity_key = params[1]
                payload = self.db.rows.get((evidence_type, identity_key))
                return _FakeResult(rows=[(payload,)] if payload is not None else [])
            if "IDENTITY_KEY = ANY(%S::TEXT[])" in normalized:
                identities = set(params[1])
                rows = [
                    (payload,) for (kind, identity), payload in self.db.rows.items()
                    if kind == evidence_type and identity in identities
                ]
                return _FakeResult(rows=rows)
            if "PAYLOAD ->> %S = ANY(%S::TEXT[])" in normalized:
                field = params[1]
                values = set(params[2])
                rows = [
                    (payload,) for (kind, _), payload in self.db.rows.items()
                    if kind == evidence_type and str(payload.get(field, "")) in values
                ]
                return _FakeResult(rows=rows)
            if "PAYLOAD ?" in normalized:
                field = params[1]
                start = str(params[3])
                end = str(params[5])
                rows = []
                for (kind, _), payload in self.db.rows.items():
                    if kind != evidence_type or field not in payload:
                        continue
                    value = str(payload[field])
                    if start <= value < end:
                        rows.append((payload,))
                return _FakeResult(rows=rows)
            rows = [(payload,) for (kind, _), payload in self.db.rows.items() if kind == evidence_type]
            return _FakeResult(rows=rows)
        if normalized.startswith("DELETE FROM PAPER_EVIDENCE"):
            evidence_type = params[0]
            delete_count = int(params[1])
            keys = [key for key in self.db.rows if key[0] == evidence_type][:delete_count]
            for key in keys:
                self.db.rows.pop(key, None)
            return _FakeResult()
        raise AssertionError(f"Unhandled SQL: {normalized}")

    def commit(self):
        self.in_transaction = False

    def rollback(self):
        self.in_transaction = False

    def close(self):
        self.closed = True


def test_postgres_store_persists_across_new_store_instances_and_is_idempotent():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    first = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="ENTRY_V2_CAPTURE",
        connect_factory=connect,
    )
    record = {
        "capture_id": "CAP-1",
        "symbol": "BTCUSDT",
        "adaptive_scalp_shadow": {
            "maturity_experiment": {
                "rule_version": 1,
                "shadow_only": True,
                "would_be_action": "WOULD_ALLOW",
            }
        },
    }

    before_writes = render_egress_metrics.snapshot()["postgres_evidence_writes"]
    assert first.append(record) is True
    after_first_write = render_egress_metrics.snapshot()["postgres_evidence_writes"]
    assert after_first_write["record_count"] == before_writes["record_count"] + 1
    assert after_first_write["json_payload_bytes_sent"] == (
        before_writes["json_payload_bytes_sent"]
        + len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    )
    assert first.append(record) is False
    assert first.summary() == {
        "backend": "postgres",
        "schema_version": 1,
        "evidence_type": "ENTRY_V2_CAPTURE",
        "record_count": 1,
        "last_error": None,
    }

    second = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="ENTRY_V2_CAPTURE",
        connect_factory=connect,
    )
    assert second.read_all() == [record]
    assert second.count() == 1



def test_postgres_reads_track_decoded_payload_bytes_by_type_and_operation():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_OUTCOME_READ_TELEMETRY",
        connect_factory=connect,
    )
    record = {
        "position_id": "POS-READ-1",
        "symbol": "BTCUSDT",
        "details": {"net_pnl": -0.25, "reason": "STOP_LOSS"},
    }
    assert store.append(record) is True

    before = render_egress_metrics.snapshot()["postgres_evidence_reads"]
    before_queries = render_egress_metrics.snapshot()["postgres_query_requests"]
    assert store.read_all() == [record]
    assert store.get_by_identity("POS-READ-1") == record
    assert store.count() == 1
    after = render_egress_metrics.snapshot()["postgres_evidence_reads"]
    after_queries = render_egress_metrics.snapshot()["postgres_query_requests"]

    expected_bytes = len(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    assert after["query_count"] == before["query_count"] + 3
    assert after_queries["query_count"] == before_queries["query_count"] + 3
    assert after_queries["estimated_request_bytes"] > before_queries["estimated_request_bytes"]
    assert after_queries["query_count_by_evidence_type_operation"][
        "PAPER_OUTCOME_READ_TELEMETRY:read_all"
    ] >= 1
    assert after["returned_row_count"] == before["returned_row_count"] + 2
    assert after["json_payload_bytes_returned"] == before["json_payload_bytes_returned"] + (
        expected_bytes * 2 + len(b"1")
    )
    assert after["query_count_by_evidence_type"]["PAPER_OUTCOME_READ_TELEMETRY"] >= 2
    assert after["json_payload_bytes_by_evidence_type"]["PAPER_OUTCOME_READ_TELEMETRY"] >= expected_bytes * 2
    assert after["query_count_by_evidence_type_operation"][
        "PAPER_OUTCOME_READ_TELEMETRY:read_all"
    ] >= 1
    assert after["query_count_by_evidence_type_operation"][
        "PAPER_OUTCOME_READ_TELEMETRY:get_by_identity"
    ] >= 1
    safe_snapshot = json.dumps(after, sort_keys=True)
    assert "secret@" not in safe_snapshot
    assert "POS-READ-1" not in safe_snapshot

def test_existing_identity_keys_checks_presence_without_fetching_payloads():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_OUTCOME_EXISTENCE",
        connect_factory=connect,
    )
    assert store.append({"position_id": "POS-EXISTING", "details": "large" * 100}) is True

    before_reads = render_egress_metrics.snapshot()["postgres_evidence_reads"]
    before_queries = render_egress_metrics.snapshot()["postgres_query_requests"]
    found = store.existing_identity_keys([
        "POS-EXISTING",
        "POS-MISSING",
        "POS-EXISTING",
    ])
    after_reads = render_egress_metrics.snapshot()["postgres_evidence_reads"]
    after_queries = render_egress_metrics.snapshot()["postgres_query_requests"]

    assert found == {"POS-EXISTING"}
    assert after_reads["query_count"] == before_reads["query_count"] + 1
    assert after_reads["returned_row_count"] == before_reads["returned_row_count"] + 1
    assert after_queries["query_count"] == before_queries["query_count"] + 1
    before_operations = before_queries["query_count_by_evidence_type_operation"]
    after_operations = after_queries["query_count_by_evidence_type_operation"]
    operation_delta = (
        after_operations.get("PAPER_OUTCOME_EXISTENCE:existing_identity_keys", 0)
        - before_operations.get("PAPER_OUTCOME_EXISTENCE:existing_identity_keys", 0)
    )
    overflow_delta = after_operations.get("OTHER", 0) - before_operations.get("OTHER", 0)
    # The process-local diagnostics intentionally cap operation cardinality
    # and aggregate additional keys into OTHER after 40 distinct entries.
    assert operation_delta == 1 or overflow_delta == 1
    assert after_reads["json_payload_bytes_returned"] - before_reads["json_payload_bytes_returned"] == len(
        b"POS-EXISTING"
    )
    safe_snapshot = json.dumps(sorted(store.existing_identity_keys(["POS-EXISTING"])), sort_keys=True)
    assert "secret@" not in safe_snapshot


def test_all_evidence_store_read_paths_close_idle_transactions():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="READ_TRANSACTION_CHECK",
        connect_factory=connect,
    )
    record = {
        "position_id": "POS-TX-1",
        "symbol": "BTCUSDT",
        "closed_at_utc": "2026-12-14T00:00:00+00:00",
    }

    # append_many performs a retention COUNT query on its first write. That
    # read must be committed even when no retention deletion is necessary.
    assert store.append(record) is True
    connection = store._conn
    assert connection is not None
    assert connection.in_transaction is False

    read_operations = [
        ("read_all", lambda: store.read_all()),
        ("get_by_identity", lambda: store.get_by_identity("POS-TX-1")),
        ("existing_identity_keys", lambda: store.existing_identity_keys(["POS-TX-1"])),
        ("read_by_identity_keys", lambda: store.read_by_identity_keys(["POS-TX-1"])),
        ("read_by_payload_values", lambda: store.read_by_payload_values("symbol", ["BTCUSDT"])),
        (
            "read_time_range",
            lambda: store.read_time_range(
                "closed_at_utc",
                "2026-12-13T00:00:00+00:00",
                "2026-12-15T00:00:00+00:00",
            ),
        ),
        ("count", lambda: store.count()),
        ("summary", lambda: store.summary()),
    ]

    for operation, read in read_operations:
        read()
        assert connection.in_transaction is False, (
            f"{operation} left the Postgres connection idle-in-transaction"
        )


def test_postgres_store_separates_evidence_types():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    captures = PostgresEvidenceStore("postgres://x", evidence_type="ENTRY_V2_CAPTURE", connect_factory=connect)
    outcomes = PostgresEvidenceStore("postgres://x", evidence_type="PAPER_OUTCOME", connect_factory=connect)

    assert captures.append({"capture_id": "CAP-1", "symbol": "ETHUSDT"}) is True
    assert outcomes.append({"position_id": "POS-1", "symbol": "ETHUSDT", "realized_pnl": -0.5}) is True

    assert captures.read_all() == [{"capture_id": "CAP-1", "symbol": "ETHUSDT"}]
    assert outcomes.read_all() == [{"position_id": "POS-1", "symbol": "ETHUSDT", "realized_pnl": -0.5}]


def test_count_does_not_load_payload_rows():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="ENTRY_V2_CAPTURE",
        connect_factory=connect,
    )
    assert store.append({"capture_id": "CAP-1", "symbol": "BTCUSDT"}) is True
    assert store.append({"capture_id": "CAP-2", "symbol": "ETHUSDT"}) is True

    original_execute = _FakeConnection.execute

    def guarded_execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        if normalized.startswith("SELECT PAYLOAD"):
            raise AssertionError("count() must not select payload rows")
        return original_execute(self, sql, params)

    _FakeConnection.execute = guarded_execute
    try:
        assert store.count() == 2
    finally:
        _FakeConnection.execute = original_execute



def test_get_by_identity_fetches_only_the_matching_evidence_record(monkeypatch):
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="BRAIN_AUTHORITY",
        connect_factory=connect,
    )
    for index in range(1500):
        assert store.append({
            "capture_id": f"CAP-{index}",
            "symbol": "BTCUSDT",
            "context": {"score": index},
        }) is True

    def fail_read_all():
        raise AssertionError("identity lookup must not call read_all()")

    monkeypatch.setattr(store, "read_all", fail_read_all)

    assert store.get_by_identity("CAP-1499") == {
        "capture_id": "CAP-1499",
        "symbol": "BTCUSDT",
        "context": {"score": 1499},
    }
    assert store.get_by_identity("MISSING") is None
    assert store.get_by_identity("") is None


def test_summary_counts_without_loading_evidence_payloads(monkeypatch):
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="BRAIN_SHADOW",
        connect_factory=connect,
    )
    assert store.append({"capture_id": "CAP-1", "context": {"score": 80}}) is True
    assert store.append({"capture_id": "CAP-2", "context": {"score": 81}}) is True

    def fail_read_all():
        raise AssertionError("summary must not call read_all()")

    monkeypatch.setattr(store, "read_all", fail_read_all)

    assert store.summary() == {
        "backend": "postgres",
        "schema_version": 1,
        "evidence_type": "BRAIN_SHADOW",
        "record_count": 2,
        "last_error": None,
    }


def test_read_time_range_returns_only_records_in_requested_window():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_OUTCOME",
        connect_factory=connect,
    )
    assert store.append({
        "position_id": "POS-1",
        "closed_at_utc": "2026-09-29T23:30:00+00:00",
        "symbol": "BTCUSDT",
        "realized_pnl": 0.25,
    }) is True
    assert store.append({
        "position_id": "POS-2",
        "closed_at_utc": "2026-09-30T00:30:00+00:00",
        "symbol": "ETHUSDT",
        "realized_pnl": -0.25,
    }) is True

    rows = store.read_time_range(
        "closed_at_utc",
        "2026-09-29T00:00:00+00:00",
        "2026-09-30T00:00:00+00:00",
    )

    assert rows == [{
        "position_id": "POS-1",
        "closed_at_utc": "2026-09-29T23:30:00+00:00",
        "symbol": "BTCUSDT",
        "realized_pnl": 0.25,
    }]



def test_upsert_replaces_mutable_state_without_growing_evidence_rows():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_LAB_ACCOUNT_STATE_BYBIT",
        max_records=1,
        connect_factory=connect,
    )

    assert store.upsert({
        "record_id": "account_snapshot_v1",
        "cash": 1000.0,
        "assets": {},
    }) is True
    assert store.upsert({
        "record_id": "account_snapshot_v1",
        "cash": 987.5,
        "assets": {"BTCUSDT": 0.01},
    }) is True

    assert store.count() == 1
    assert store.read_all() == [{
        "record_id": "account_snapshot_v1",
        "cash": 987.5,
        "assets": {"BTCUSDT": 0.01},
    }]



def test_upsert_many_batches_mutable_records_and_collapses_duplicate_identities():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_LAB_ACCOUNT_STATE_BYBIT",
        connect_factory=connect,
    )

    assert store.upsert_many([
        {"record_id": "account-A", "cash": 1000.0},
        {"record_id": "account-B", "cash": 500.0},
    ]) == 2
    assert db.upsert_queries == 1
    assert len(db.rows) == 2

    # Existing identities are updated in the same multi-row statement.
    assert store.upsert_many([
        {"record_id": "account-A", "cash": 987.5},
        {"record_id": "account-B", "cash": 490.0},
    ]) == 2
    assert db.upsert_queries == 2
    assert len(db.rows) == 2

    # A repeated key in one batch uses its last payload instead of causing
    # PostgreSQL's ON CONFLICT DO UPDATE multiple-affect error.
    assert store.upsert_many([
        {"record_id": "account-C", "cash": 1.0},
        {"record_id": "account-C", "cash": 2.0},
    ]) == 1
    assert db.upsert_queries == 3
    assert len(db.rows) == 3
    assert store.get_by_identity("account-C") == {"record_id": "account-C", "cash": 2.0}


def test_read_by_identity_keys_loads_only_matching_capture_payloads(monkeypatch):
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="ENTRY_V2_CAPTURE",
        connect_factory=connect,
    )
    for index in range(200):
        assert store.append({
            "capture_id": f"CAP-{index}",
            "symbol": "BTCUSDT",
            "closed_candle_windows": {"5m": [{"close": index}] * 8},
        }) is True

    def fail_read_all():
        raise AssertionError("selective identity lookup must not call read_all()")

    monkeypatch.setattr(store, "read_all", fail_read_all)
    selected = store.read_by_identity_keys(["CAP-3", "CAP-150", "CAP-3", "MISSING"])

    assert {row["capture_id"] for row in selected} == {"CAP-3", "CAP-150"}
    assert store.last_error is None


def test_read_by_payload_values_loads_only_matching_position_captures(monkeypatch):
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB",
        connect_factory=connect,
    )
    for index in range(200):
        assert store.append({
            "capture_id": f"CAP-{index}",
            "position_id": f"POS-{index}" if index % 2 == 0 else None,
            "candidate": {"symbol": "BTCUSDT"},
        }) is True

    def fail_read_all():
        raise AssertionError("selective JSON payload lookup must not call read_all()")

    monkeypatch.setattr(store, "read_all", fail_read_all)
    selected = store.read_by_payload_values("position_id", ["POS-2", "POS-100", "POS-2"])

    assert {row["position_id"] for row in selected} == {"POS-2", "POS-100"}
    assert store.last_error is None


def test_selected_large_fields_are_compressed_at_rest_and_restored_on_reads():
    import base64
    import gzip

    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB",
        compress_fields=("entry_scenario", "closed_candle_windows"),
        connect_factory=connect,
    )
    record = {
        "capture_id": "CAP-COMPRESSED-1",
        "position_id": "POS-COMPRESSED-1",
        "observed_at": "2026-12-05T00:00:00+00:00",
        "entry_scenario": {
            "diagnostics": "market-context-" * 300,
            "levels": [{"price": 100 + index} for index in range(100)],
        },
        "closed_candle_windows": {"5m": [{"close": 100.0}] * 32},
        "final_decision": "REJECTED_BRAIN_AUTHORITY",
    }

    assert store.append(record) is True
    stored = db.rows[("ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB", "CAP-COMPRESSED-1")]
    compressed = stored["__paper_evidence_compressed_fields_v1"]
    assert "entry_scenario" not in stored
    assert "closed_candle_windows" not in stored
    assert set(compressed) == {"entry_scenario", "closed_candle_windows"}
    restored = json.loads(
        gzip.decompress(base64.b64decode(compressed["entry_scenario"])).decode("utf-8")
    )
    assert restored == record["entry_scenario"]

    assert store.get_by_identity("CAP-COMPRESSED-1") == record
    assert store.read_by_payload_values("position_id", ["POS-COMPRESSED-1"]) == [record]
    assert store.read_all() == [record]


def test_cached_count_tracks_appends_without_requerying_every_read():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="ENTRY_V2_CAPTURE",
        connect_factory=connect,
    )

    assert store.append({"capture_id": "CACHE-1"}) is True
    assert db.count_queries == 1
    assert store.cached_count() == 1
    assert store.cached_count() == 1
    assert db.count_queries == 1

    assert store.append({"capture_id": "CACHE-2"}) is True
    assert store.cached_count() == 2
    assert db.count_queries == 1

    # A duplicate append does not inflate the cached unique-record count.
    assert store.append({"capture_id": "CACHE-2"}) is False
    assert store.cached_count() == 2
    assert db.count_queries == 1

    # count() deliberately remains an authoritative database read.
    assert store.count() == 2
    assert db.count_queries == 2


def test_retention_count_checks_are_amortized_without_changing_record_ceiling(monkeypatch):
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="RETENTION_BATCH_TEST",
        max_records=3,
        retention_check_interval=3,
        connect_factory=connect,
    )
    calls = {"count": 0}
    original_compact = store._compact_if_needed

    def tracked_compact(conn):
        calls["count"] += 1
        return original_compact(conn)

    monkeypatch.setattr(store, "_compact_if_needed", tracked_compact)

    for index in range(4):
        assert store.append({"capture_id": f"RET-{index}", "value": index}) is True

    assert calls["count"] == 2
    assert store.count() == 3


def test_postgres_store_rejects_nested_non_finite_values_before_database_io():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_OUTCOME",
        connect_factory=connect,
    )

    assert store.append({
        "record_id": "BAD-NAN",
        "metrics": {"net_pnl": float("nan")},
    }) is False
    assert store.append_many([{
        "record_id": "BAD-INF",
        "rows": [{"fee": float("inf")}],
    }]) == 0
    assert store.upsert({
        "record_id": "BAD-NEG-INF",
        "metrics": {"drawdown": float("-inf")},
    }) is False

    assert store.last_error is not None
    assert "non-finite" in store.last_error
    assert db.schema_created is False
    assert db.rows == {}


def test_postgres_store_continues_accepting_finite_numeric_evidence():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_OUTCOME",
        connect_factory=connect,
    )

    assert store.append({
        "record_id": "FINITE",
        "metrics": {"net_pnl": -1.25, "win_rate": 0.5},
    }) is True
    assert store.last_error is None
    assert len(db.rows) == 1



def test_safe_database_error_redacts_embedded_connection_urls_and_key_value_secrets():
    error = RuntimeError(
        'invalid channel_binding value: "require://paper_user:supersecret@ep-neon.example/neondb"'
    )

    sanitized = safe_database_error(error)

    assert "supersecret" not in sanitized
    assert "paper_user" not in sanitized
    assert "[REDACTED_DATABASE_URL]" in sanitized

    key_value = safe_database_error("OperationalError: password=secret user=paper")
    assert "secret" not in key_value
    assert "paper" not in key_value
    assert "password=[REDACTED]" in key_value
    assert "user=[REDACTED]" in key_value


def test_read_all_readonly_does_not_initialize_schema_or_issue_ddl():
    db = _FakeDatabase()
    record = {"event_sequence": 1, "event_id": "event-1"}
    db.rows[("PAPER_BTC_RECOVERY_EVENT", "event-1")] = record

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type="PAPER_BTC_RECOVERY_EVENT",
        connect_factory=connect,
    )

    assert store.read_all_readonly() == [record]
    assert store.last_error is None
    assert db.schema_created is False
    assert db.read_only_transactions == 1
    assert db.read_only_selects == 1
    assert store._initialized is False


def test_read_all_readonly_rejects_non_object_json_payload_without_ddl():
    db = _FakeDatabase()
    # JSONB can hold arrays/scalars unless the application validates the shape.
    # A corrupt payload must never be silently omitted from a readiness scan.
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, "malformed-payload")] = ["not", "an", "event"]

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type=BTC_RECOVERY_EVIDENCE_TYPE,
        connect_factory=connect,
    )

    assert store.read_all_readonly() == []
    assert store.last_error is not None
    assert "payload must be a JSON object" in store.last_error
    assert db.schema_created is False
    assert db.read_only_transactions == 2
    assert db.read_only_selects == 2
    assert store._initialized is False



def test_read_all_readonly_fails_closed_when_table_is_missing():
    db = _FakeDatabase()

    def connect(_url):
        return _FakeConnection(db)

    original_execute = _FakeConnection.execute

    def missing_table_execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        if normalized.startswith("SELECT PAYLOAD") and not self.db.schema_created:
            raise RuntimeError("relation paper_evidence does not exist")
        return original_execute(self, sql, params)

    _FakeConnection.execute = missing_table_execute
    try:
        store = PostgresEvidenceStore(
            "postgres://secret@example.invalid/db",
            evidence_type="PAPER_BTC_RECOVERY_EVENT",
            connect_factory=connect,
        )
        assert store.read_all_readonly() == []
        assert store.last_error is not None
        assert db.schema_created is False
    finally:
        _FakeConnection.execute = original_execute


def _btc_recovery_eligibility_record(position_id, sequence, event_at_ms):
    record = build_btc_recovery_event(
        position_id=position_id,
        event_type="ELIGIBILITY_CONFIRMED",
        event_at=event_at_ms,
        context={
            "eligible": True,
            "pnl_percent": -1.0,
            "swing_score": 80,
            "rsi5m": 40,
            "btc_crashing": False,
            "swing_signal": "BUY",
            "mtf_aligned_bullish": True,
            "ema100_trend": True,
        },
    )
    record["event_sequence"] = sequence
    return record


def test_btc_recovery_schema_creation_preflights_clean_history_before_index():
    db = _FakeDatabase()
    first = _btc_recovery_eligibility_record("p1", 1, 1_800_000_000_001)
    second = _btc_recovery_eligibility_record("p2", 2, 1_800_000_000_002)
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, first["capture_id"])] = first
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, second["capture_id"])] = second

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type=BTC_RECOVERY_EVIDENCE_TYPE,
        connect_factory=connect,
    )
    assert store.read_all() == [first, second]
    assert store.last_error is None
    assert db.btc_sequence_unique_index_created is True


def test_btc_recovery_schema_creation_blocks_non_object_payloads():
    db = _FakeDatabase()
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, "malformed-payload")] = ["not", "an", "event"]

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type=BTC_RECOVERY_EVIDENCE_TYPE,
        connect_factory=connect,
    )

    assert store.read_all() == []
    assert store.last_error is not None
    assert "payload must be a JSON object" in store.last_error
    assert db.btc_sequence_unique_index_created is False
    assert db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, "malformed-payload")] == [
        "not", "an", "event"
    ]



def test_btc_recovery_schema_creation_blocks_duplicate_legacy_sequences():
    db = _FakeDatabase()
    first = _btc_recovery_eligibility_record("p1", 1, 1_800_000_000_001)
    second = _btc_recovery_eligibility_record("p2", 1, 1_800_000_000_002)
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, first["capture_id"])] = first
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, second["capture_id"])] = second

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type=BTC_RECOVERY_EVIDENCE_TYPE,
        connect_factory=connect,
    )
    assert store.read_all() == []
    assert store.last_error is not None
    assert "BLOCKED_DUPLICATE_SEQUENCE" in store.last_error
    assert db.btc_sequence_unique_index_created is False
    assert len(db.rows) == 2


def test_btc_recovery_schema_creation_blocks_legacy_sequence_gaps():
    db = _FakeDatabase()
    first = _btc_recovery_eligibility_record("p1", 1, 1_800_000_000_001)
    third = _btc_recovery_eligibility_record("p2", 3, 1_800_000_000_003)
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, first["capture_id"])] = first
    db.rows[(BTC_RECOVERY_EVIDENCE_TYPE, third["capture_id"])] = third

    def connect(_url):
        return _FakeConnection(db)

    store = PostgresEvidenceStore(
        "postgres://secret@example.invalid/db",
        evidence_type=BTC_RECOVERY_EVIDENCE_TYPE,
        connect_factory=connect,
    )
    assert store.read_all() == []
    assert store.last_error is not None
    assert "BLOCKED_HISTORY_INTEGRITY" in store.last_error
    assert db.btc_sequence_unique_index_created is False
    assert len(db.rows) == 2
