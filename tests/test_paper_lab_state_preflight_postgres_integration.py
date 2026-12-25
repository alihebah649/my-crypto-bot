"""Real PostgreSQL integration tests for isolated Paper lab state preflight.

Uses only the disposable CI database configured by the dedicated BTC Recovery
PostgreSQL workflow. Never reads production DATABASE_URL or Neon credentials.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import uuid

import pytest

from core.paper_execution_adapter import PaperExecutionAdapter
from core.paper_lab_state import PostgresPaperLabState
from core.postgres_evidence_store import PostgresEvidenceStore
from scripts.neon_paper_lab_state_preflight import run_preflight
from trade_manager.models import Position, PositionSide, PositionStatus
from trade_manager.repository import PositionRepository


_TEST_DSN_ENV = "PAPER_BTC_RECOVERY_TEST_DATABASE_URL"


def _disposable_schema(dsn, psycopg):
    schema = "paper_lab_preflight_it_" + uuid.uuid4().hex
    with psycopg.connect(dsn, connect_timeout=5) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
        connection.commit()
    return schema


@pytest.fixture
def real_paper_lab_schema():
    dsn = str(os.getenv(_TEST_DSN_ENV, "")).strip()
    if not dsn:
        pytest.skip(f"{_TEST_DSN_ENV} is not configured; real PostgreSQL CI test only")
    psycopg = pytest.importorskip("psycopg")
    schema = _disposable_schema(dsn, psycopg)
    try:
        yield dsn, schema
    finally:
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.commit()


def _snapshot(venue: str) -> dict:
    account = {
        "version": 1,
        "cash": {"BYBIT": 980.0, "OKX": 970.0}[venue],
        "reserved": 0.0,
        "assets": {"BTCUSDT": 0.01},
        "market_prices": {},
        "fee_rate": 0.001,
    }
    positions = {
        "version": 1,
        "positions": [
            {"position_id": f"{venue.lower()}-open", "symbol": "BTCUSDT", "status": "OPEN"}
        ],
    }
    raw = json.dumps(
        {"account": account, "positions": positions},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "record_id": "paper_venue_lab_runtime_v1",
        "schema_version": 1,
        "venue": venue,
        "state_compression": "gzip+base64+json",
        "state_payload": base64.b64encode(gzip.compress(raw, mtime=0)).decode("ascii"),
    }


def _create_evidence_table(dsn, schema, *, rows=()):
    import psycopg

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
        for venue, record in rows:
            connection.execute(
                """
                INSERT INTO paper_evidence (evidence_type, identity_key, payload)
                VALUES (%s, %s, %s::jsonb)
                """,
                (
                    f"PAPER_LAB_STATE_{venue}",
                    f"paper_venue_lab_runtime_v1:{venue}",
                    json.dumps(record, ensure_ascii=False),
                ),
            )
        connection.commit()


def _store_factory(dsn, schema, *, probe=None):
    import psycopg

    def connect_factory(_database_url):
        connection = psycopg.connect(
            dsn,
            connect_timeout=5,
            options=f"-c search_path={schema}",
        )
        if probe is not None:
            wrapped = _ReadOnlyWriteProbeConnection(connection)
            probe.append(wrapped)
            return wrapped
        return connection

    return lambda database_url, **kwargs: PostgresEvidenceStore(
        database_url,
        connect_factory=connect_factory,
        **kwargs,
    )


class _ReadOnlyWriteProbeConnection:
    """Confirm PostgreSQL rejects DDL inside the store's actual transaction."""

    def __init__(self, connection):
        self._connection = connection
        self.write_blocked = False

    def execute(self, query, params=()):
        result = self._connection.execute(query, params)
        normalized = " ".join(str(query).split()).upper()
        if normalized.startswith("SET TRANSACTION READ ONLY"):
            self._connection.execute("SAVEPOINT paper_lab_preflight_readonly_probe")
            try:
                self._connection.execute(
                    "CREATE TABLE paper_lab_preflight_forbidden_write (id INTEGER)"
                )
            except Exception as exc:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT paper_lab_preflight_readonly_probe"
                )
                if getattr(exc, "sqlstate", None) != "25006":
                    raise
                self.write_blocked = True
            else:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT paper_lab_preflight_readonly_probe"
                )
                raise AssertionError(
                    "PostgreSQL accepted DDL inside the read-only venue-lab preflight"
                )
        return result

    def __getattr__(self, name):
        return getattr(self._connection, name)


def test_real_postgres_preflight_reads_only_the_requested_venue_and_rejects_ddl(
    real_paper_lab_schema,
    monkeypatch,
):
    dsn, schema = real_paper_lab_schema
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    _create_evidence_table(
        dsn,
        schema,
        rows=(("BYBIT", _snapshot("BYBIT")), ("OKX", _snapshot("OKX"))),
    )
    probes = []
    factory = _store_factory(dsn, schema, probe=probes)

    bybit_code, bybit = run_preflight(venue="BYBIT", store_factory=factory)
    okx_code, okx = run_preflight(venue="OKX", store_factory=factory)

    assert bybit_code == 0
    assert bybit["status"] == "PASS"
    assert bybit["venue"] == "BYBIT"
    assert bybit["active_positions"] == 1
    assert okx_code == 0
    assert okx["status"] == "PASS"
    assert okx["venue"] == "OKX"
    assert okx["active_positions"] == 1
    assert len(probes) == 2
    assert all(probe.write_blocked for probe in probes)

    import psycopg

    with psycopg.connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        rows = connection.execute(
            "SELECT evidence_type, COUNT(*) FROM paper_evidence GROUP BY evidence_type"
        ).fetchall()
        forbidden_relation = connection.execute(
            "SELECT to_regclass(%s)",
            (f"{schema}.paper_lab_preflight_forbidden_write",),
        ).fetchone()[0]

    assert {row[0]: row[1] for row in rows} == {
        "PAPER_LAB_STATE_BYBIT": 1,
        "PAPER_LAB_STATE_OKX": 1,
    }
    assert forbidden_relation is None


def test_real_postgres_preflight_fails_closed_when_evidence_table_is_missing(
    real_paper_lab_schema,
    monkeypatch,
):
    dsn, schema = real_paper_lab_schema
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    probes = []
    factory = _store_factory(dsn, schema, probe=probes)

    code, report = run_preflight(venue="BYBIT", store_factory=factory)

    assert code == 3
    assert report["status"] == "READ_ERROR"
    assert report["reason"] == "PAPER_LAB_STATE_READ_ONLY_PREFLIGHT_FAILED"
    assert len(probes) == 2
    assert all(probe.write_blocked for probe in probes)

    import psycopg

    with psycopg.connect(dsn, connect_timeout=5) as connection:
        relation = connection.execute(
            "SELECT to_regclass(%s)",
            (f"{schema}.paper_evidence",),
        ).fetchone()[0]
    assert relation is None


def test_real_postgres_preflight_blocks_missing_venue_snapshot(
    real_paper_lab_schema,
    monkeypatch,
):
    dsn, schema = real_paper_lab_schema
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    _create_evidence_table(dsn, schema, rows=(("BYBIT", _snapshot("BYBIT")),))
    factory = _store_factory(dsn, schema)

    code, report = run_preflight(venue="OKX", store_factory=factory)

    assert code == 2
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "PAPER_LAB_STATE_SNAPSHOT_MISSING"
    assert report["records_found"] == 0



def _lab_connect_factory(dsn, schema):
    import psycopg

    def connect_factory(_database_url):
        return psycopg.connect(
            dsn,
            connect_timeout=5,
            options=f"-c search_path={schema}",
        )

    return connect_factory


def _open_position(position_id: str, symbol: str, price: float) -> Position:
    return Position(
        position_id=position_id,
        symbol=symbol,
        side=PositionSide.LONG,
        status=PositionStatus.OPEN,
        quantity=0.25,
        entry_price=price,
        current_price=price,
        stop_loss=price * 0.98,
        take_profit=price * 1.04,
        entry_metadata={"venue_mode": "ISOLATED_VENUE_LAB"},
        metadata={"trade_mode": "SCALP"},
    )


def test_real_postgres_venue_lab_save_preflight_and_restore_remain_isolated(
    real_paper_lab_schema,
    monkeypatch,
):
    """Exercise actual lab persistence, readonly scan, and restoration on PostgreSQL."""
    dsn, schema = real_paper_lab_schema
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    connect_factory = _lab_connect_factory(dsn, schema)

    original = {}
    for venue, cash, symbol, asset_amount in (
        ("BYBIT", 980.0, "BTCUSDT", 0.01),
        ("OKX", 970.0, "ETHUSDT", 0.2),
    ):
        adapter = PaperExecutionAdapter(initial_cash=1000.0, fee_rate=0.001)
        adapter.balance.cash = cash
        adapter.balance.assets = {symbol: asset_amount}
        repository = PositionRepository()
        position_id = f"{venue.lower()}-real-pg-position"
        repository.add(_open_position(position_id, symbol, 100.0))
        state = PostgresPaperLabState(
            dsn,
            venue=venue,
            connect_factory=connect_factory,
        )
        assert state.save(adapter, repository) is True
        state.close()
        original[venue] = (cash, symbol, asset_amount, position_id)

    # Validate snapshots with the actual read-only evidence-store path.
    factory = _store_factory(dsn, schema)
    for venue in ("BYBIT", "OKX"):
        code, report = run_preflight(venue=venue, store_factory=factory)
        assert code == 0
        assert report["status"] == "PASS"
        assert report["venue"] == venue
        assert report["active_positions"] == 1

    # Restore each snapshot through the production lab state class and make
    # sure neither account can see the other venue's balance, assets, or IDs.
    restored_ids = {}
    for venue in ("BYBIT", "OKX"):
        cash, symbol, asset_amount, position_id = original[venue]
        restored_adapter = PaperExecutionAdapter(
            initial_cash=1000.0,
            fee_rate=0.001,
        )
        restored_repository = PositionRepository()
        restored_state = PostgresPaperLabState(
            dsn,
            venue=venue,
            connect_factory=connect_factory,
        )
        try:
            assert restored_state.load_into(
                restored_adapter,
                restored_repository,
                require_existing=True,
            ) is True
            assert restored_adapter.balance.cash == pytest.approx(cash)
            assert restored_adapter.balance.assets == {
                symbol: pytest.approx(asset_amount)
            }
            restored_position = restored_repository.get(position_id)
            assert restored_position is not None
            assert restored_position.status is PositionStatus.OPEN
            restored_ids[venue] = {
                position.position_id
                for position in restored_repository.get_open_positions()
            }
        finally:
            restored_state.close()

    assert restored_ids["BYBIT"] == {"bybit-real-pg-position"}
    assert restored_ids["OKX"] == {"okx-real-pg-position"}
    assert restored_ids["BYBIT"].isdisjoint(restored_ids["OKX"])
