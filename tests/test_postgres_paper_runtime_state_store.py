from __future__ import annotations

import json
from copy import deepcopy

import pytest

from core.postgres_paper_runtime_state_store import PostgresPaperRuntimeStateStore
from core import render_egress_metrics


class _Result:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = list(rows or [])

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)


class _Database:
    def __init__(self):
        self.row = None
        self.history = {}
        self.schema_created = False
        self.commits = 0


class _Connection:
    closed = False

    def __init__(self, database):
        self.database = database

    def execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        if normalized.startswith("CREATE TABLE"):
            self.database.schema_created = True
            return _Result()
        if normalized.startswith("SELECT SCHEMA_VERSION, PAYLOAD"):
            if self.database.row is None:
                return _Result()
            return _Result((self.database.row[0], dict(self.database.row[1])))
        if normalized.startswith("INSERT INTO PAPER_RUNTIME_STATE"):
            state_key, version, raw_payload = params
            self.database.row = (int(version), json.loads(raw_payload), str(state_key))
            return _Result()
        if normalized.startswith("SELECT PAYLOAD FROM PAPER_POSITION_HISTORY"):
            state_key = str(params[0])
            rows = [
                (deepcopy(payload),)
                for (key, _position_id), payload in sorted(self.database.history.items())
                if key == state_key
            ]
            return _Result(rows=rows)
        if normalized.startswith("INSERT INTO PAPER_POSITION_HISTORY"):
            state_key, position_id, raw_payload = params
            self.database.history[(str(state_key), str(position_id))] = json.loads(raw_payload)
            return _Result()
        raise AssertionError(f"Unexpected SQL: {normalized}")

    def commit(self):
        self.database.commits += 1

    def rollback(self):
        return None

    def close(self):
        self.closed = True


def test_postgres_paper_runtime_state_store_upserts_one_atomic_snapshot():
    database = _Database()

    def connect(_url):
        return _Connection(database)

    first = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="main-paper-service",
        connect_factory=connect,
    )
    initial = {
        "schema_version": 1,
        "position_state": {"version": 1, "positions": []},
        "paper_account_state": {
            "version": 1,
            "cash": 1000.0,
            "reserved": 0.0,
            "assets": {},
            "market_prices": {},
            "fee_rate": 0.001,
        },
    }

    before = render_egress_metrics.snapshot()["postgres_evidence_writes"]
    assert first.save(initial) is True
    after = render_egress_metrics.snapshot()["postgres_evidence_writes"]
    assert database.schema_created is True
    assert after["record_count"] == before["record_count"] + 1

    second = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="main-paper-service",
        connect_factory=connect,
    )
    commits_before_load = database.commits
    assert second.load() == initial
    # A fresh store instance commits CREATE TABLE and then the SELECT read.
    assert database.commits == commits_before_load + 2

    updated = {
        **initial,
        "paper_account_state": {
            **initial["paper_account_state"],
            "cash": 949.95,
            "assets": {"BTCUSDT": 0.5},
        },
    }
    assert second.save(updated) is True
    third = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="main-paper-service",
        connect_factory=connect,
    )
    assert third.load() == updated


def test_postgres_paper_runtime_state_store_keeps_service_keys_isolated():
    database = {}

    def connect(_url):
        return _IsolatedConnection(database)

    first = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="main",
        connect_factory=connect,
    )
    second = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="bybit-lab",
        connect_factory=connect,
    )
    main_payload = {"schema_version": 1, "position_state": {"positions": []}}
    lab_payload = {"schema_version": 1, "position_state": {"positions": [{"id": "lab"}]}}

    assert first.save(main_payload) is True
    assert second.save(lab_payload) is True
    assert first.load() == main_payload
    assert second.load() == lab_payload


class _IsolatedConnection(_Connection):
    def execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        if normalized.startswith("CREATE TABLE"):
            return _Result()
        if normalized.startswith("SELECT SCHEMA_VERSION, PAYLOAD"):
            key = params[0]
            row = self.database.get(key)
            return _Result((row[0], dict(row[1])) if row else None)
        if normalized.startswith("INSERT INTO PAPER_RUNTIME_STATE"):
            key, version, raw_payload = params
            self.database[key] = (int(version), json.loads(raw_payload))
            return _Result()
        raise AssertionError(f"Unexpected SQL: {normalized}")

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        self.closed = True



def test_empty_runtime_state_load_commits_read_transaction():
    database = _Database()
    store = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="main",
        connect_factory=lambda _url: _Connection(database),
    )

    commits_before_load = database.commits
    assert store.load() is None
    # One commit creates the table; a second closes the SELECT transaction.
    assert database.commits == commits_before_load + 2


def test_postgres_paper_runtime_state_store_upserts_history_rows_independently():
    database = _Database()
    connect = lambda _url: _Connection(database)
    store = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="main-paper-service",
        connect_factory=connect,
    )
    first_record = {
        "position_id": "POS-1",
        "symbol": "BTCUSDT",
        "realized_pnl": 12.5,
        "entry_context": {"trade_mode": "SCALP"},
    }
    second_record = {
        "position_id": "POS-2",
        "symbol": "ETHUSDT",
        "realized_pnl": -3.0,
    }

    assert store.save_position_history_record(first_record) is True
    assert store.save_position_history_record(second_record) is True
    assert store.load_position_history() == [first_record, second_record]

    updated = {**first_record, "realized_pnl": 15.0}
    assert store.save_position_history_record(updated) is True
    assert store.load_position_history() == [updated, second_record]
    assert len(database.history) == 2


def test_postgres_paper_runtime_state_store_rejects_non_finite_payload():
    database = _Database()
    store = PostgresPaperRuntimeStateStore(
        "postgres://secret@example.invalid/db",
        state_key="main",
        connect_factory=lambda _url: _Connection(database),
    )

    assert store.save({"schema_version": 1, "cash": float("nan")}) is False
    assert "non-finite" in (store.last_error or "")
    assert database.row is None


def test_postgres_paper_runtime_state_store_rejects_empty_state_key():
    with pytest.raises(ValueError, match="state_key"):
        PostgresPaperRuntimeStateStore(
            "postgres://secret@example.invalid/db",
            state_key="",
            connect_factory=lambda _url: _Connection(_Database()),
        )
