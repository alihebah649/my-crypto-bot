from __future__ import annotations

import base64
import gzip
import json
import sys
from types import SimpleNamespace

from scripts.paper_venue_restore_preflight import (
    LAB_RECORD_ID,
    REQUIRED_TABLES,
    run_preflight,
)


def _account(cash: float) -> dict:
    return {
        "version": 1,
        "cash": cash,
        "reserved": 0.0,
        "assets": {},
        "market_prices": {},
        "fee_rate": 0.001,
    }


def _position_state() -> dict:
    return {"version": 1, "positions": []}


def _lab_record(venue: str, cash: float = 900.0) -> dict:
    payload = {
        "account": _account(cash),
        "positions": _position_state(),
    }
    packed = gzip.compress(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        mtime=0,
    )
    return {
        "record_id": LAB_RECORD_ID,
        "schema_version": 1,
        "venue": venue,
        "state_compression": "gzip+base64+json",
        "state_payload": base64.b64encode(packed).decode("ascii"),
    }


class _Result:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = list(rows or [])

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)


class _HistoryCursor:
    def __init__(self):
        self.rows = []
        self.batch_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        assert normalized.startswith("SELECT POSITION_ID, PAYLOAD FROM PAPER_POSITION_HISTORY")
        assert params == ("main-key",)

    def fetchmany(self, size):
        self.batch_sizes.append(size)
        return []


class _Connection:
    def __init__(self, database):
        self.database = database
        self.statements = []
        self.rollback_calls = 0
        self.commit_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        self.statements.append(normalized)

        if normalized == "SET TRANSACTION READ ONLY":
            return _Result()
        if normalized.startswith("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES"):
            return _Result(rows=[(name,) for name in sorted(REQUIRED_TABLES)])
        if normalized.startswith("SELECT SCHEMA_VERSION, PAYLOAD FROM PAPER_RUNTIME_STATE"):
            assert params == ("main-key",)
            return _Result(self.database.main_state)
        if normalized.startswith("SELECT COMPLETE, RECORD_COUNT FROM PAPER_POSITION_HISTORY_META"):
            assert params == ("main-key",)
            return _Result(self.database.main_manifest)
        if normalized.startswith("SELECT EVIDENCE_TYPE, IDENTITY_KEY, PAYLOAD FROM PAPER_EVIDENCE"):
            wanted = set(params[0])
            return _Result(rows=[
                row for row in self.database.lab_rows if row[0] in wanted
            ])
        raise AssertionError(f"Unexpected SQL in read-only preflight: {normalized}")

    def cursor(self, name=None):
        assert name == "paper_venue_restore_main_history"
        return _HistoryCursor()

    def rollback(self):
        self.rollback_calls += 1

    def commit(self):
        self.commit_calls += 1


class _Database:
    def __init__(self):
        main_payload = {
            "schema_version": 1,
            "paper_account_state": _account(1000.0),
            "position_state": _position_state(),
        }
        self.main_state = (1, main_payload)
        self.main_manifest = (True, 0)
        self.lab_rows = [
            ("PAPER_LAB_STATE_BYBIT", LAB_RECORD_ID, _lab_record("BYBIT", 875.0)),
            ("PAPER_LAB_STATE_OKX", LAB_RECORD_ID, _lab_record("OKX", 825.0)),
        ]


def _run(monkeypatch, database):
    connection = _Connection(database)
    calls = []

    def connect(dsn, connect_timeout=0):
        calls.append((dsn, connect_timeout))
        return connection

    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgres://redacted/test")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "main-key")
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))
    code, report = run_preflight()
    return code, report, connection, calls


def test_preflight_validates_three_independent_wallets_and_main_history_read_only(monkeypatch):
    database = _Database()
    code, report, connection, calls = _run(monkeypatch, database)

    assert code == 0
    assert report["status"] == "PASS"
    assert set(report["venues"]) == {"MAIN", "BYBIT", "OKX"}
    assert report["venues"]["MAIN"]["cash"] == 1000.0
    assert report["venues"]["BYBIT"]["cash"] == 875.0
    assert report["venues"]["OKX"]["cash"] == 825.0
    assert len({
        report["venues"][venue]["state_fingerprint_sha256"]
        for venue in ("MAIN", "BYBIT", "OKX")
    }) == 3

    assert calls == [("postgres://redacted/test", 5)]
    assert connection.statements[0] == "SET TRANSACTION READ ONLY"
    assert all(
        statement == "SET TRANSACTION READ ONLY" or statement.startswith("SELECT")
        for statement in connection.statements
    )
    assert connection.rollback_calls == 1
    assert connection.commit_calls == 0
    # The input account rows are read but never replaced or mutated.
    assert len(database.lab_rows) == 2
    assert database.main_state[1]["paper_account_state"]["cash"] == 1000.0


def test_missing_bybit_state_blocks_without_substituting_okx_or_creating_account(monkeypatch):
    database = _Database()
    database.lab_rows = [row for row in database.lab_rows if row[0] != "PAPER_LAB_STATE_BYBIT"]
    original_rows = list(database.lab_rows)

    code, report, connection, _calls = _run(monkeypatch, database)

    assert code == 2
    assert report["status"] == "BLOCKED"
    assert report["failed_venues"] == ["BYBIT"]
    assert report["venues"]["BYBIT"]["reason"] == "LAB_STATE_MISSING"
    assert report["venues"]["OKX"]["status"] == "PASS"
    assert database.lab_rows == original_rows
    assert connection.commit_calls == 0


def test_lab_snapshot_with_cross_venue_payload_is_rejected(monkeypatch):
    database = _Database()
    database.lab_rows = [
        (
            "PAPER_LAB_STATE_BYBIT",
            LAB_RECORD_ID,
            _lab_record("OKX", 700.0),
        ),
        database.lab_rows[1],
    ]

    code, report, _connection, _calls = _run(monkeypatch, database)

    assert code == 2
    assert report["venues"]["BYBIT"]["reason"] == "LAB_STATE_VENUE_MISMATCH"
    assert report["venues"]["OKX"]["status"] == "PASS"


def test_corrupt_lab_payload_fails_closed_with_platform_identity(monkeypatch):
    database = _Database()
    corrupt = dict(database.lab_rows[0][2])
    corrupt["state_payload"] = "not-valid-base64"
    database.lab_rows[0] = (
        "PAPER_LAB_STATE_BYBIT",
        LAB_RECORD_ID,
        corrupt,
    )

    code, report, _connection, _calls = _run(monkeypatch, database)

    assert code == 2
    assert report["venues"]["BYBIT"]["reason"] == "LAB_STATE_SNAPSHOT_INVALID"
    assert report["venues"]["BYBIT"]["error_type"] == "ValueError"
    assert report["venues"]["OKX"]["status"] == "PASS"


def test_missing_database_url_never_attempts_a_connection(monkeypatch):
    monkeypatch.delenv("PAPER_EVIDENCE_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "main-key")

    def forbidden_connect(*args, **kwargs):
        raise AssertionError("connection must not be attempted without a DSN")

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=forbidden_connect))
    code, report = run_preflight()

    assert code == 3
    assert report["reason"] == "DATABASE_URL_NOT_CONFIGURED"
    assert report["read_only"] is True
