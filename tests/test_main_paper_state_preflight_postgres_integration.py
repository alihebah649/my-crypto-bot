"""Real PostgreSQL integration tests for MAIN Paper runtime preflight.

Use only the disposable CI database selected by
PAPER_BTC_RECOVERY_TEST_DATABASE_URL. Never use hosted Neon credentials.
"""
from __future__ import annotations

from dataclasses import asdict
import os
import time
import uuid

import pytest

from core.postgres_paper_runtime_state_store import PostgresPaperRuntimeStateStore
from scripts.neon_paper_state_preflight import run_preflight
from trade_manager_history_record import PositionHistoryRecord


_TEST_DSN_ENV = "PAPER_BTC_RECOVERY_TEST_DATABASE_URL"


def _disposable_schema(dsn, psycopg):
    schema = "main_paper_preflight_it_" + uuid.uuid4().hex
    with psycopg.connect(dsn, connect_timeout=5) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
        connection.commit()
    return schema


@pytest.fixture
def real_main_paper_schema():
    dsn = str(os.getenv(_TEST_DSN_ENV, "")).strip()
    if not dsn:
        pytest.skip(f"{_TEST_DSN_ENV} is not configured; real PostgreSQL CI test only")
    psycopg = pytest.importorskip("psycopg")
    schema = _disposable_schema(dsn, psycopg)
    try:
        yield dsn, schema, psycopg
    finally:
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.commit()


def _scoped_connector(dsn, schema):
    import psycopg

    def connect_factory(_database_url):
        return psycopg.connect(
            dsn,
            connect_timeout=5,
            options=f"-c search_path={schema}",
        )

    return connect_factory


def _history_record(position_id: str, *, now: float) -> dict:
    return asdict(
        PositionHistoryRecord(
            position_id=position_id,
            symbol="BTCUSDT",
            side="LONG",
            quantity=0.25,
            entry_price=100.0,
            exit_price=101.0,
            stop_loss=98.0,
            take_profit=105.0,
            highest_price=102.0,
            lowest_price=99.0,
            max_profit_percent=2.0,
            max_drawdown_percent=-1.0,
            opened_at=now - 3600,
            closed_at=now - 60,
            close_reason="PAPER_TEST_CLOSE",
            gross_pnl=0.25,
            realized_pnl=0.20,
            total_fees=0.05,
            entry_fee=0.025,
            exit_fee=0.025,
            holding_hours=1.0,
            roi_percent=0.2,
            entry_metadata={"trade_mode": "SCALP"},
            entry_context={"source": "postgres-integration-test"},
            exit_metadata={"exit_price": 101.0},
            metadata={"venue": "MAIN"},
            archived_at=now,
        )
    )


def _runtime_payload(closed_position: dict) -> dict:
    return {
        "schema_version": 1,
        "position_state": {
            "version": 1,
            "positions": [
                {
                    "position_id": "main-open-position",
                    "symbol": "ETHUSDT",
                    "status": "OPEN",
                    "opened_at": time.time() - 300,
                },
                {
                    "position_id": closed_position["position_id"],
                    "symbol": closed_position["symbol"],
                    "status": {"__enum__": "trade_manager.models.PositionStatus:CLOSED"},
                    "opened_at": closed_position["opened_at"],
                    "closed_at": closed_position["closed_at"],
                },
            ],
        },
        "paper_account_state": {
            "version": 1,
            "cash": 999.95,
            "reserved": 0.0,
            "assets": {"ETHUSDT": 0.5},
            "market_prices": {},
            "fee_rate": 0.001,
        },
    }


class _ReadOnlyWriteProbeConnection:
    """Prove PostgreSQL refuses DDL in the exact MAIN preflight transaction."""

    def __init__(self, connection):
        self._connection = connection
        self.write_blocked = False

    def execute(self, query, params=()):
        result = self._connection.execute(query, params)
        normalized = " ".join(str(query).split()).upper()
        if normalized.startswith("SET TRANSACTION READ ONLY"):
            self._connection.execute("SAVEPOINT main_preflight_readonly_probe")
            try:
                self._connection.execute(
                    "CREATE TABLE main_preflight_forbidden_write (id INTEGER)"
                )
            except Exception as exc:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT main_preflight_readonly_probe"
                )
                if getattr(exc, "sqlstate", None) != "25006":
                    raise
                self.write_blocked = True
            else:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT main_preflight_readonly_probe"
                )
                raise AssertionError(
                    "PostgreSQL accepted DDL inside the MAIN read-only preflight"
                )
        return result

    def cursor(self, *args, **kwargs):
        return self._connection.cursor(*args, **kwargs)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, *args):
        return self._connection.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _install_readonly_connection(monkeypatch, dsn, schema, psycopg):
    original_connect = psycopg.connect
    probes = []

    def connect(database_url, *args, **kwargs):
        kwargs["options"] = f"-c search_path={schema}"
        scoped = original_connect(
            database_url,
            *args,
            **kwargs,
        )
        wrapped = _ReadOnlyWriteProbeConnection(scoped)
        probes.append(wrapped)
        return wrapped

    monkeypatch.setattr(psycopg, "connect", connect)
    return probes


def _main_store(dsn, state_key, connect_factory):
    return PostgresPaperRuntimeStateStore(
        dsn,
        state_key=state_key,
        connect_factory=connect_factory,
    )


def test_real_postgres_main_snapshot_and_history_roundtrip_then_readonly_preflight(
    real_main_paper_schema,
    monkeypatch,
):
    dsn, schema, psycopg = real_main_paper_schema
    state_key = "main-render-paper-service"
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", state_key)
    connect_factory = _scoped_connector(dsn, schema)

    now = time.time()
    history_record = _history_record("main-recent-closed-position", now=now)
    runtime_payload = _runtime_payload(history_record)

    writer = _main_store(dsn, state_key, connect_factory)
    try:
        assert writer.save(runtime_payload) is True
        assert writer.seed_position_history_archive([history_record]) is True
    finally:
        writer.close()

    # A fresh store proves the durable snapshot and history are independently restorable.
    restored = _main_store(dsn, state_key, connect_factory)
    try:
        assert restored.load() == runtime_payload
        archive_state = restored.load_position_history_state()
        assert archive_state["manifest_exists"] is True
        assert archive_state["complete"] is True
        assert archive_state["expected_record_count"] == 1
        assert archive_state["actual_record_count"] == 1
        assert restored.load_position_history() == [history_record]
    finally:
        restored.close()

    probes = _install_readonly_connection(monkeypatch, dsn, schema, psycopg)
    code, report = run_preflight()

    assert code == 0
    assert report["status"] == "PASS"
    assert report["state_key"] == state_key
    assert report["history_manifest_complete"] is True
    assert report["history_rows"] == 1
    assert report["recent_closed_positions_in_runtime_snapshot"] == 1
    assert report["active_positions_in_runtime_snapshot"] == 1
    assert len(probes) == 1
    assert probes[0].write_blocked is True

    # The forbidden DDL relation did not appear and the durable rows still match.
    with psycopg.connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        forbidden = connection.execute(
            "SELECT to_regclass(%s)",
            (f"{schema}.main_preflight_forbidden_write",),
        ).fetchone()[0]
        state_row = connection.execute(
            "SELECT payload FROM paper_runtime_state WHERE state_key = %s",
            (state_key,),
        ).fetchone()
        history_rows = connection.execute(
            "SELECT position_id, payload FROM paper_position_history WHERE state_key = %s",
            (state_key,),
        ).fetchall()
        manifest = connection.execute(
            "SELECT complete, record_count FROM paper_position_history_meta WHERE state_key = %s",
            (state_key,),
        ).fetchone()

    assert forbidden is None
    assert state_row[0] == runtime_payload
    assert len(history_rows) == 1
    assert history_rows[0][0] == history_record["position_id"]
    assert history_rows[0][1] == history_record
    assert manifest == (True, 1)


def test_real_postgres_main_preflight_blocks_manifest_count_mismatch_without_repairing(
    real_main_paper_schema,
    monkeypatch,
):
    dsn, schema, psycopg = real_main_paper_schema
    state_key = "main-manifest-mismatch-service"
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", state_key)
    connect_factory = _scoped_connector(dsn, schema)

    now = time.time()
    record = _history_record("main-manifest-position", now=now)
    writer = _main_store(dsn, state_key, connect_factory)
    try:
        assert writer.save(_runtime_payload(record)) is True
        assert writer.seed_position_history_archive([record]) is True
    finally:
        writer.close()

    # Deliberately corrupt only the test fixture's manifest; the preflight must not repair it.
    with psycopg.connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        connection.execute(
            "UPDATE paper_position_history_meta SET record_count = 2 WHERE state_key = %s",
            (state_key,),
        )
        connection.commit()

    probes = _install_readonly_connection(monkeypatch, dsn, schema, psycopg)
    code, report = run_preflight()

    assert code == 2
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "HISTORY_ARCHIVE_INCOMPLETE"
    assert report["manifest_complete"] is True
    assert report["expected_history_rows"] == 2
    assert report["actual_history_rows"] == 1
    assert len(probes) == 1
    assert probes[0].write_blocked is True

    with psycopg.connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        manifest = connection.execute(
            "SELECT complete, record_count FROM paper_position_history_meta WHERE state_key = %s",
            (state_key,),
        ).fetchone()
        count = connection.execute(
            "SELECT COUNT(*) FROM paper_position_history WHERE state_key = %s",
            (state_key,),
        ).fetchone()[0]
    assert manifest == (True, 2)
    assert count == 1


def test_real_postgres_main_preflight_does_not_create_missing_tables(
    real_main_paper_schema,
    monkeypatch,
):
    dsn, schema, psycopg = real_main_paper_schema
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "missing-main-service")

    probes = _install_readonly_connection(monkeypatch, dsn, schema, psycopg)
    code, report = run_preflight()

    assert code == 2
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "RUNTIME_SCHEMA_INCOMPLETE"
    assert len(probes) == 1
    assert probes[0].write_blocked is True

    with psycopg.connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        tables = connection.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = %s
            """,
            (schema,),
        ).fetchall()
    assert tables == []
