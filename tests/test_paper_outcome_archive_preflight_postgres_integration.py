"""Real PostgreSQL 16 integration tests for Paper outcome/archive reconciliation.

Only the disposable PAPER_BTC_RECOVERY_TEST_DATABASE_URL is used. The tests
exercise real MAIN, BYBIT and OKX persistence adapters in an isolated schema.
"""
from __future__ import annotations

from dataclasses import asdict
import os
import time
import uuid

import pytest

from core.paper_execution_adapter import PaperExecutionAdapter
from core.paper_lab_state import PostgresPaperLabState
from core.paper_outcome_evidence import build_paper_outcome_evidence
from core.postgres_evidence_store import PostgresEvidenceStore
from core.postgres_paper_runtime_state_store import PostgresPaperRuntimeStateStore
from scripts.neon_paper_outcome_archive_preflight import run_preflight
from trade_manager.models import (
    Position,
    PositionCloseReason,
    PositionSide,
    PositionStatus,
)
from trade_manager.repository import PositionRepository
from trade_manager_history_record import PositionHistoryRecord


_TEST_DSN_ENV = "PAPER_BTC_RECOVERY_TEST_DATABASE_URL"
_COMPRESS_FIELDS = (
    "market_data_alignment",
    "exit_protection",
    "entry_decision_chain",
    "entry_economics",
    "entry_v2",
    "brain",
    "strategy",
    "regime",
    "freshness_5m",
    "entry_forensics",
)


@pytest.fixture
def real_outcome_archive_schema():
    dsn = str(os.getenv(_TEST_DSN_ENV, "")).strip()
    if not dsn:
        pytest.skip(f"{_TEST_DSN_ENV} is not configured; PostgreSQL CI only")
    psycopg = pytest.importorskip("psycopg")
    schema = "paper_outcome_archive_it_" + uuid.uuid4().hex
    with psycopg.connect(dsn, connect_timeout=5) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
        connection.commit()
    try:
        yield dsn, schema, psycopg
    finally:
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.commit()


def _connect_factory(dsn, schema):
    import psycopg

    def connect_factory(_database_url):
        return psycopg.connect(
            dsn,
            connect_timeout=5,
            options=f"-c search_path={schema}",
        )

    return connect_factory


def _closed_position(position_id: str, venue_mode: str, *, now: float) -> Position:
    return Position(
        position_id=position_id,
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        status=PositionStatus.CLOSED,
        quantity=0.25,
        entry_price=100.0,
        current_price=105.0,
        stop_loss=98.0,
        take_profit=108.0,
        highest_price=106.0,
        lowest_price=99.0,
        max_profit_percent=6.0,
        max_drawdown_percent=1.0,
        entry_metadata={
            "venue_mode": venue_mode,
            "trade_mode": "SCALP",
            "entry_stop_loss": 98.0,
            "market_data_source": "BINANCE" if venue_mode == "MIXED" else venue_mode.split("_")[0],
        },
        exit_metadata={"exit_price": 105.0},
        entry_context={"strategy_score": {"score": 75, "trade_mode": "SCALP"}},
        opened_at=now - 3600.0,
        closed_at=now - 60.0,
        close_reason=PositionCloseReason.TAKE_PROFIT,
        gross_pnl=1.25,
        realized_pnl=1.20,
        total_fees=0.05,
        entry_fee=0.025,
        exit_fee=0.025,
        metadata={"venue_mode": venue_mode, "trade_mode": "SCALP"},
    )


def _history_record(position: Position, *, now: float) -> dict:
    return asdict(
        PositionHistoryRecord(
            position_id=position.position_id,
            symbol=position.symbol,
            side=position.side.name,
            quantity=position.quantity,
            entry_price=position.entry_price,
            exit_price=position.current_price,
            stop_loss=position.stop_loss,
            take_profit=position.take_profit,
            highest_price=position.highest_price,
            lowest_price=position.lowest_price,
            max_profit_percent=position.max_profit_percent,
            max_drawdown_percent=position.max_drawdown_percent,
            opened_at=position.opened_at,
            closed_at=position.closed_at,
            close_reason=position.close_reason.name,
            gross_pnl=position.gross_pnl,
            realized_pnl=position.realized_pnl,
            total_fees=position.total_fees,
            entry_fee=position.entry_fee,
            exit_fee=position.exit_fee,
            holding_hours=1.0,
            roi_percent=position.realized_pnl / (position.entry_price * position.quantity) * 100.0,
            entry_metadata=dict(position.entry_metadata),
            entry_context=dict(position.entry_context),
            exit_metadata=dict(position.exit_metadata),
            metadata=dict(position.metadata),
            archived_at=now,
        )
    )


def _runtime_payload() -> dict:
    return {
        "schema_version": 1,
        "position_state": {"version": 1, "positions": []},
        "paper_account_state": {
            "version": 1,
            "cash": 999.95,
            "reserved": 0.0,
            "assets": {},
            "market_prices": {},
            "fee_rate": 0.001,
        },
    }


def _persist_outcome(dsn, connect, evidence_type: str, position: Position, venue: str):
    record = build_paper_outcome_evidence(position)
    if venue != "MAIN":
        record["venue"] = venue
        record["venue_mode"] = f"{venue}_HOSTED_PAPER_LAB"
        record["market_data_policy"] = f"ISOLATED_{venue}_WEBSOCKET"
    store = PostgresEvidenceStore(
        dsn,
        evidence_type=evidence_type,
        max_records=50_000 if venue == "MAIN" else 10_000,
        connect_factory=connect,
        compress_fields=_COMPRESS_FIELDS,
    )
    try:
        assert store.append(record) is True, store.last_error
    finally:
        store.close()
    return record


def _seed_all_three_venues(dsn, schema, *, mismatch_venue: str | None = None):
    connect = _connect_factory(dsn, schema)
    now = time.time()

    # MAIN: separate runtime snapshot plus its independent position-history archive.
    main_position = _closed_position("main-closed-1", "MIXED", now=now)
    runtime_store = PostgresPaperRuntimeStateStore(
        dsn,
        state_key="main-paper-service-key",
        connect_factory=connect,
    )
    try:
        assert runtime_store.save(_runtime_payload()) is True
        assert runtime_store.seed_position_history_archive([
            _history_record(main_position, now=now)
        ]) is True
    finally:
        runtime_store.close()
    main_outcome = build_paper_outcome_evidence(main_position)
    if mismatch_venue == "MAIN":
        main_outcome["realized_pnl"] = 9.99
    main_store = PostgresEvidenceStore(
        dsn,
        evidence_type="PAPER_OUTCOME",
        max_records=50_000,
        connect_factory=connect,
        compress_fields=_COMPRESS_FIELDS,
    )
    try:
        assert main_store.append(main_outcome) is True, main_store.last_error
    finally:
        main_store.close()

    # BYBIT and OKX: each state row contains its own 40-day closed-position window.
    for venue in ("BYBIT", "OKX"):
        venue_mode = f"{venue}_HOSTED_PAPER_LAB"
        position = _closed_position(f"{venue.lower()}-closed-1", venue_mode, now=now)
        adapter = PaperExecutionAdapter(initial_cash=1000.0, fee_rate=0.001)
        repository = PositionRepository()
        repository.add(position)
        state = PostgresPaperLabState(
            dsn,
            venue=venue,
            connect_factory=connect,
        )
        try:
            assert state.save(adapter, repository) is True
        finally:
            state.close()

        outcome = build_paper_outcome_evidence(position)
        outcome["venue"] = venue
        outcome["venue_mode"] = venue_mode
        outcome["market_data_policy"] = f"ISOLATED_{venue}_WEBSOCKET"
        if mismatch_venue == venue:
            outcome["realized_pnl"] = 9.99
        outcomes = PostgresEvidenceStore(
            dsn,
            evidence_type=f"PAPER_OUTCOME_{venue}_HOSTED_LAB",
            max_records=10_000,
            connect_factory=connect,
            compress_fields=_COMPRESS_FIELDS,
        )
        try:
            assert outcomes.append(outcome) is True, outcomes.last_error
        finally:
            outcomes.close()


class _ReadOnlyWriteProbe:
    def __init__(self, connection):
        self._connection = connection
        self.write_blocked = False

    def execute(self, query, params=()):
        result = self._connection.execute(query, params)
        normalized = " ".join(str(query).split()).upper()
        if normalized.startswith("SET TRANSACTION READ ONLY"):
            self._connection.execute("SAVEPOINT outcome_archive_readonly_probe")
            try:
                self._connection.execute(
                    "CREATE TABLE forbidden_outcome_preflight_write (id INTEGER)"
                )
            except Exception as exc:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT outcome_archive_readonly_probe"
                )
                if getattr(exc, "sqlstate", None) != "25006":
                    raise
                self.write_blocked = True
            else:
                self._connection.execute(
                    "ROLLBACK TO SAVEPOINT outcome_archive_readonly_probe"
                )
                raise AssertionError("read-only outcome preflight accepted DDL")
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


def _install_readonly_probe(monkeypatch, dsn, schema, psycopg):
    original_connect = psycopg.connect
    probes = []

    def connect(database_url, *args, **kwargs):
        kwargs["options"] = f"-c search_path={schema}"
        wrapped = _ReadOnlyWriteProbe(original_connect(database_url, *args, **kwargs))
        probes.append(wrapped)
        return wrapped

    monkeypatch.setattr(psycopg, "connect", connect)
    return probes, original_connect


def test_real_postgres_reconciles_main_bybit_and_okx_without_any_write(
    real_outcome_archive_schema,
    monkeypatch,
):
    dsn, schema, psycopg = real_outcome_archive_schema
    _seed_all_three_venues(dsn, schema)
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "main-paper-service-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql://must-not-be-used.invalid/other")

    probes, original_connect = _install_readonly_probe(monkeypatch, dsn, schema, psycopg)
    code, report = run_preflight()

    assert code == 0
    assert report["status"] == "PASS"
    assert report["automatic_repair"] is False
    assert set(report["venues"]) == {"MAIN", "BYBIT", "OKX"}
    for venue, venue_report in report["venues"].items():
        assert venue_report["status"] == "PASS", (venue, venue_report)
        assert venue_report["matched_recent_positions"] == 1
        assert venue_report["archive_positions_missing_outcomes"] == 0
        assert venue_report["outcomes_without_archive_positions"] == 0
    assert len(probes) == 1
    assert probes[0].write_blocked is True

    # Verify the DDL probe left no relation and the evidence/outcome rows did not change.
    with original_connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        forbidden = connection.execute(
            "SELECT to_regclass(%s)",
            (f"{schema}.forbidden_outcome_preflight_write",),
        ).fetchone()[0]
        evidence_counts = {
            row[0]: row[1]
            for row in connection.execute(
                "SELECT evidence_type, COUNT(*) FROM paper_evidence GROUP BY evidence_type"
            ).fetchall()
        }
        history_count = connection.execute(
            "SELECT COUNT(*) FROM paper_position_history WHERE state_key = %s",
            ("main-paper-service-key",),
        ).fetchone()[0]
    assert forbidden is None
    assert evidence_counts["PAPER_OUTCOME"] == 1
    assert evidence_counts["PAPER_OUTCOME_BYBIT_HOSTED_LAB"] == 1
    assert evidence_counts["PAPER_OUTCOME_OKX_HOSTED_LAB"] == 1
    assert history_count == 1


def test_real_postgres_blocks_pnl_mismatch_and_never_repairs_it(
    real_outcome_archive_schema,
    monkeypatch,
):
    dsn, schema, psycopg = real_outcome_archive_schema
    _seed_all_three_venues(dsn, schema, mismatch_venue="BYBIT")
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", dsn)
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "main-paper-service-key")

    probes, original_connect = _install_readonly_probe(monkeypatch, dsn, schema, psycopg)
    code, report = run_preflight()

    assert code == 2
    assert report["status"] == "BLOCKED"
    assert report["venues"]["MAIN"]["status"] == "PASS"
    assert report["venues"]["OKX"]["status"] == "PASS"
    bybit = report["venues"]["BYBIT"]
    assert bybit["status"] == "BLOCKED"
    assert bybit["records_with_field_mismatches"] == 1
    assert bybit["mismatch_field_counts"] == {"realized_pnl": 1}
    assert "bybit-closed-1" not in repr(report)
    assert len(probes) == 1
    assert probes[0].write_blocked is True

    with original_connect(
        dsn,
        connect_timeout=5,
        options=f"-c search_path={schema}",
    ) as connection:
        outcome = connection.execute(
            """
            SELECT payload
            FROM paper_evidence
            WHERE evidence_type = 'PAPER_OUTCOME_BYBIT_HOSTED_LAB'
            """,
        ).fetchone()[0]
        decoded = PostgresEvidenceStore._restore_storage_record(dict(outcome))
        archive = connection.execute(
            """
            SELECT payload
            FROM paper_evidence
            WHERE evidence_type = 'PAPER_LAB_STATE_BYBIT'
            """,
        ).fetchone()[0]

    assert decoded["realized_pnl"] == 9.99
    assert archive is not None
