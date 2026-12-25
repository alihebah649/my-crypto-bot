"""Real PostgreSQL integration tests for BTC Recovery event concurrency.

These tests use only a disposable CI database. They never read runtime
environment variables such as DATABASE_URL or PAPER_EVIDENCE_DATABASE_URL.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import uuid

import pytest

from core.paper_btc_recovery_events import (
    EVIDENCE_TYPE,
    PaperBtcRecoveryEventLedger,
    build_btc_recovery_event,
)
from core.postgres_evidence_store import PostgresEvidenceStore
from core.paper_btc_recovery_preflight import (
    READY_FOR_INDEX,
    READ_ERROR,
    analyze_btc_recovery_sequence_preflight,
)


_TEST_DSN_ENV = "PAPER_BTC_RECOVERY_TEST_DATABASE_URL"


class _InsertBarrierConnection:
    """Pause each independent connection immediately before its first INSERT."""

    def __init__(self, connection, barrier: threading.Barrier, state: dict):
        self._connection = connection
        self._barrier = barrier
        self._state = state

    def execute(self, query, params=()):
        normalized = " ".join(str(query).split()).upper()
        should_wait = False
        if normalized.startswith("INSERT INTO PAPER_EVIDENCE"):
            with self._state["lock"]:
                if not self._state["waited"]:
                    self._state["waited"] = True
                    should_wait = True
        if should_wait:
            self._barrier.wait(timeout=15)
        return self._connection.execute(query, params)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _eligibility_context():
    return {
        "pnl_percent": -0.8,
        "swing_score": 88.0,
        "rsi5m": 42.0,
        "btc_crashing": False,
        "swing_signal": "BUY",
        "mtf_aligned_bullish": True,
        "ema100_trend": True,
        "entry_price": 100.0,
        "current_price": 99.2,
    }


def _activation_context():
    return {
        **_eligibility_context(),
        "stop_loss_before": 99.5,
        "stop_loss_after": 98.8,
        "position_status_before": "OPEN",
        "position_status_after": "HOLD",
        "hold_reason": "BTC_RECOVERY_OVERLAY",
    }


def _disposable_schema(dsn, psycopg):
    schema = "btc_recovery_it_" + uuid.uuid4().hex
    with psycopg.connect(dsn, connect_timeout=5) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
        connection.commit()
    return schema


def _store_and_ledger(dsn, schema, *, barrier=None):
    import psycopg

    state = {"waited": False, "lock": threading.Lock()}

    def connect_factory(_database_url):
        connection = psycopg.connect(
            dsn,
            connect_timeout=5,
            options=f"-c search_path={schema}",
        )
        if barrier is not None:
            return _InsertBarrierConnection(connection, barrier, state)
        return connection

    store = PostgresEvidenceStore(
        dsn,
        evidence_type=EVIDENCE_TYPE,
        max_records=1000,
        connect_factory=connect_factory,
    )
    return store, PaperBtcRecoveryEventLedger(store)


@pytest.fixture
def real_postgres_schema():
    dsn = str(os.getenv(_TEST_DSN_ENV, "")).strip()
    if not dsn:
        pytest.skip(f"{_TEST_DSN_ENV} is not configured; real PostgreSQL CI test only")

    psycopg = pytest.importorskip("psycopg")
    schema = _disposable_schema(dsn, psycopg)
    try:
        yield dsn, schema
    finally:
        # Each test owns a random schema in the disposable CI database.
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.commit()



class _ReadOnlyWriteProbeConnection:
    """Assert PostgreSQL actually rejects DDL inside the preflight transaction."""

    def __init__(self, connection):
        self._connection = connection
        self.write_blocked = False

    def execute(self, query, params=()):
        result = self._connection.execute(query, params)
        normalized = " ".join(str(query).split()).upper()
        if normalized.startswith("SET TRANSACTION READ ONLY"):
            self._connection.execute("SAVEPOINT btc_preflight_readonly_probe")
            try:
                self._connection.execute(
                    "CREATE TABLE btc_preflight_forbidden_write (id INTEGER)"
                )
            except Exception as exc:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT btc_preflight_readonly_probe"
                )
                if getattr(exc, "sqlstate", None) != "25006":
                    raise
                self.write_blocked = True
            else:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT btc_preflight_readonly_probe"
                )
                raise AssertionError(
                    "PostgreSQL accepted DDL inside the read-only preflight transaction"
                )
        return result

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _preflight_store(dsn, schema, *, probe_read_only=False):
    import psycopg

    probes = []

    def connect_factory(_database_url):
        connection = psycopg.connect(
            dsn,
            connect_timeout=5,
            options=f"-c search_path={schema}",
        )
        if probe_read_only:
            wrapped = _ReadOnlyWriteProbeConnection(connection)
            probes.append(wrapped)
            return wrapped
        return connection

    store = PostgresEvidenceStore(
        dsn,
        evidence_type=EVIDENCE_TYPE,
        max_records=1000,
        connect_factory=connect_factory,
    )
    return store, probes


def _create_evidence_table_and_seed_event(dsn, schema):
    import psycopg

    event = build_btc_recovery_event(
        position_id="btc-readonly-preflight",
        event_type="ELIGIBILITY_CONFIRMED",
        event_at="2026-12-24T12:20:00+00:00",
        context={
            "eligible": True,
            "pnl_percent": -0.8,
            "swing_score": 88.0,
            "rsi5m": 42.0,
            "btc_crashing": False,
            "swing_signal": "BUY",
            "mtf_aligned_bullish": True,
            "ema100_trend": True,
        },
    )
    event["event_sequence"] = 1
    with psycopg.connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        connection.execute(
            """
            CREATE TABLE paper_evidence (
                id BIGSERIAL PRIMARY KEY,
                evidence_type TEXT NOT NULL,
                identity_key TEXT NOT NULL,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                payload JSONB NOT NULL,
                UNIQUE (evidence_type, identity_key)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO paper_evidence (evidence_type, identity_key, payload)
            VALUES (%s, %s, %s::jsonb)
            """,
            (EVIDENCE_TYPE, event["capture_id"], json.dumps(event)),
        )
        connection.commit()
    return event


def test_real_postgres_readonly_preflight_preserves_history_and_rejects_ddl(
    real_postgres_schema,
):
    dsn, schema = real_postgres_schema
    expected_event = _create_evidence_table_and_seed_event(dsn, schema)
    store, probes = _preflight_store(dsn, schema, probe_read_only=True)

    try:
        result = analyze_btc_recovery_sequence_preflight(store)

        assert result["status"] == READY_FOR_INDEX
        assert result["row_count"] == 1
        assert result["sequence_gaps"] == []
        assert store.last_error is None
        assert store._initialized is False
        assert len(probes) == 1
        assert probes[0].write_blocked is True

        import psycopg

        with psycopg.connect(
            dsn,
            connect_timeout=5,
            options=f"-c search_path={schema}",
        ) as connection:
            rows = connection.execute(
                "SELECT payload FROM paper_evidence WHERE evidence_type = %s",
                (EVIDENCE_TYPE,),
            ).fetchall()
            index_rows = connection.execute(
                """
                SELECT indexname
                FROM pg_indexes
                WHERE schemaname = %s
                  AND indexname = 'idx_paper_btc_recovery_event_sequence_unique'
                """,
                (schema,),
            ).fetchall()

        assert len(rows) == 1
        assert rows[0][0] == expected_event
        assert index_rows == []
    finally:
        store.close()


def test_real_postgres_readonly_preflight_does_not_create_a_missing_table(
    real_postgres_schema,
):
    dsn, schema = real_postgres_schema
    store, probes = _preflight_store(dsn, schema, probe_read_only=True)

    try:
        result = analyze_btc_recovery_sequence_preflight(store)

        assert result["status"] == READ_ERROR
        assert store.last_error is not None
        assert store._initialized is False
        assert len(probes) == 2
        assert all(probe.write_blocked for probe in probes)

        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as connection:
            relation = connection.execute(
                "SELECT to_regclass(%s)",
                (f"{schema}.paper_evidence",),
            ).fetchone()[0]
        assert relation is None
    finally:
        store.close()


def test_real_postgres_two_stale_writers_reserve_distinct_sequences(real_postgres_schema):
    dsn, schema = real_postgres_schema
    barrier = threading.Barrier(2)
    store_a, ledger_a = _store_and_ledger(dsn, schema, barrier=barrier)
    store_b, ledger_b = _store_and_ledger(dsn, schema, barrier=barrier)

    try:
        # Initialize the table/index and prime both independent caches before
        # either writer begins. Both ledgers now hold the same empty snapshot.
        assert ledger_a.timeline() == []
        assert ledger_b.timeline() == []

        event_at = "2026-12-24T12:00:00+00:00"

        def write(ledger, position_id):
            return ledger.record_eligibility(
                position_id=position_id,
                eligible=True,
                event_at=event_at,
                context=_eligibility_context(),
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            future_a = executor.submit(write, ledger_a, "btc-real-pg-writer-a")
            future_b = executor.submit(write, ledger_b, "btc-real-pg-writer-b")
            result_a = future_a.result(timeout=30)
            result_b = future_b.result(timeout=30)

        assert result_a["status"] == "STORED"
        assert result_b["status"] == "STORED"
        assert {result_a["event"]["event_sequence"], result_b["event"]["event_sequence"]} == {1, 2}

        # Verify the durable rows through a fresh store/ledger, not either
        # writer's Python cache.
        reader_store, reader = _store_and_ledger(dsn, schema)
        timeline = reader.timeline()
        assert [row["event_sequence"] for row in timeline] == [1, 2]
        assert {row["position_id"] for row in timeline} == {
            "btc-real-pg-writer-a",
            "btc-real-pg-writer-b",
        }
        assert len({row["capture_id"] for row in timeline}) == 2
        assert reader.phase("btc-real-pg-writer-a") == "ELIGIBLE"
        assert reader.phase("btc-real-pg-writer-b") == "ELIGIBLE"
        assert reader_store.last_error is None
        reader_store.close()
    finally:
        store_a.close()
        store_b.close()


def test_real_postgres_same_position_race_rejects_stale_transition(real_postgres_schema):
    dsn, schema = real_postgres_schema
    seed_store, seed_ledger = _store_and_ledger(dsn, schema)
    barrier = threading.Barrier(2)
    store_a = store_b = None

    try:
        position_id = "btc-real-pg-same-position"
        confirmed = seed_ledger.record_eligibility(
            position_id=position_id,
            eligible=True,
            event_at="2026-12-24T12:10:00+00:00",
            context=_eligibility_context(),
        )
        assert confirmed["event"]["event_sequence"] == 1

        store_a, ledger_a = _store_and_ledger(dsn, schema, barrier=barrier)
        store_b, ledger_b = _store_and_ledger(dsn, schema, barrier=barrier)
        assert ledger_a.phase(position_id) == "ELIGIBLE"
        assert ledger_b.phase(position_id) == "ELIGIBLE"

        def activate():
            return ledger_a.record_overlay_activation(
                position_id=position_id,
                event_at="2026-12-24T12:11:00+00:00",
                context=_activation_context(),
            )

        def revoke():
            return ledger_b.record_eligibility(
                position_id=position_id,
                eligible=False,
                event_at="2026-12-24T12:11:00+00:00",
                context={
                    **_eligibility_context(),
                    "pnl_percent": -1.3,
                    "btc_crashing": True,
                },
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            future_activate = executor.submit(activate)
            future_revoke = executor.submit(revoke)
            outcomes = []
            for future in (future_activate, future_revoke):
                try:
                    outcomes.append(("stored", future.result(timeout=30)))
                except ValueError as exc:
                    outcomes.append(("rejected", str(exc)))

        stored = [value for kind, value in outcomes if kind == "stored"]
        rejected = [value for kind, value in outcomes if kind == "rejected"]
        assert len(stored) == 1
        assert len(rejected) == 1
        assert "rejected after concurrent state change" in rejected[0]

        reader_store, reader = _store_and_ledger(dsn, schema)
        timeline = reader.timeline(position_id=position_id)
        assert [row["event_sequence"] for row in timeline] == [1, 2]
        assert timeline[1]["event_type"] in {"OVERLAY_ACTIVATED", "ELIGIBILITY_REVOKED"}
        assert reader.phase(position_id) == (
            "OVERLAY_ACTIVE"
            if timeline[1]["event_type"] == "OVERLAY_ACTIVATED"
            else "INELIGIBLE"
        )
        reader_store.close()
    finally:
        seed_store.close()
        if store_a is not None:
            store_a.close()
        if store_b is not None:
            store_b.close()
