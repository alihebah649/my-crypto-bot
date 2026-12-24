from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from core.postgres_evidence_store import PostgresEvidenceStore
from core.paper_btc_recovery_events import (
    EVIDENCE_TYPE,
    PaperBtcRecoveryEventLedger,
    build_btc_recovery_event,
)
from core.paper_risk_overlay import (
    BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    btc_recovery_eligible,
    btc_recovery_stop,
)


class MemoryEvidenceStore:
    def __init__(self):
        self.rows = []
        self.last_error = None
        self.read_calls = 0
        self.append_calls = 0

    def read_all(self):
        self.read_calls += 1
        self.last_error = None
        return deepcopy(self.rows)

    def append(self, record):
        self.append_calls += 1
        if any(row.get("capture_id") == record.get("capture_id") for row in self.rows):
            self.last_error = None
            return False
        self.rows.append(deepcopy(dict(record)))
        self.last_error = None
        return True


class _TransactionalPostgresResult:
    def __init__(self, rowcount=0, rows=None):
        self.rowcount = rowcount
        self._rows = list(rows or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _TransactionalPostgresDatabase:
    """Small transactional SQL double for the real PostgresEvidenceStore."""

    def __init__(self):
        self.rows = {}
        self.schema_created = False
        self.fail_before_persist_remaining = 0
        self.fail_after_persist_remaining = 0
        self.insert_attempts = 0
        self.committed_insert_count = 0
        self.btc_sequence_unique_index_created = False

    def connect(self, _database_url):
        return _TransactionalPostgresConnection(self)


class _TransactionalPostgresConnection:
    def __init__(self, database):
        self.database = database
        self.pending = {}
        self.closed = False
        self.in_transaction = False

    def execute(self, sql, params=()):
        normalized = " ".join(str(sql).split()).upper()
        self.in_transaction = True
        if normalized.startswith("CREATE TABLE"):
            self.database.schema_created = True
            return _TransactionalPostgresResult()
        if normalized.startswith("CREATE UNIQUE INDEX"):
            sequences = [
                int(payload["event_sequence"])
                for (kind, _), payload in self.database.rows.items()
                if kind == EVIDENCE_TYPE and payload.get("event_sequence") is not None
            ]
            if len(sequences) != len(set(sequences)):
                raise RuntimeError(
                    "duplicate key violates idx_paper_btc_recovery_event_sequence_unique"
                )
            self.database.btc_sequence_unique_index_created = True
            return _TransactionalPostgresResult()
        if normalized.startswith("CREATE INDEX"):
            return _TransactionalPostgresResult()
        if normalized.startswith("INSERT INTO PAPER_EVIDENCE"):
            self.database.insert_attempts += 1
            if len(params) % 3:
                raise AssertionError("Paper evidence insert parameters must be triplets")
            inserted = 0
            for offset in range(0, len(params), 3):
                evidence_type, identity_key, payload_json = params[offset:offset + 3]
                key = (evidence_type, identity_key)
                if key in self.database.rows or key in self.pending:
                    continue
                payload = json.loads(payload_json)
                if (
                    self.database.btc_sequence_unique_index_created
                    and evidence_type == EVIDENCE_TYPE
                    and payload.get("event_sequence") is not None
                ):
                    sequence = int(payload["event_sequence"])
                    existing_sequences = [
                        int(row["event_sequence"])
                        for (kind, _), row in self.database.rows.items()
                        if kind == EVIDENCE_TYPE and row.get("event_sequence") is not None
                    ]
                    existing_sequences.extend(
                        int(row["event_sequence"])
                        for (kind, _), row in self.pending.items()
                        if kind == EVIDENCE_TYPE and row.get("event_sequence") is not None
                    )
                    if sequence in existing_sequences:
                        raise RuntimeError(
                            "duplicate key violates idx_paper_btc_recovery_event_sequence_unique"
                        )
                self.pending[key] = payload
                inserted += 1
            return _TransactionalPostgresResult(rowcount=inserted)
        if normalized.startswith("SELECT COUNT(*)"):
            evidence_type = params[0]
            count = sum(1 for kind, _ in self.database.rows if kind == evidence_type)
            count += sum(1 for kind, _ in self.pending if kind == evidence_type)
            return _TransactionalPostgresResult(rows=[(count,)])
        if normalized.startswith("SELECT PAYLOAD"):
            evidence_type = params[0]
            selected = [
                payload for (kind, _), payload in self.database.rows.items()
                if kind == evidence_type
            ]
            selected.extend(
                payload for (kind, _), payload in self.pending.items()
                if kind == evidence_type
            )
            return _TransactionalPostgresResult(
                rows=[(deepcopy(payload),) for payload in selected]
            )
        raise AssertionError(f"Unhandled transactional SQL: {normalized}")

    def _persist_pending(self):
        inserted = 0
        for key, payload in self.pending.items():
            if key not in self.database.rows:
                self.database.rows[key] = deepcopy(payload)
                inserted += 1
        self.pending.clear()
        self.database.committed_insert_count += inserted

    def commit(self):
        if self.pending and self.database.fail_before_persist_remaining:
            self.database.fail_before_persist_remaining -= 1
            raise OSError("simulated connection loss before PostgreSQL commit")

        had_pending = bool(self.pending)
        self._persist_pending()
        self.in_transaction = False

        if had_pending and self.database.fail_after_persist_remaining:
            self.database.fail_after_persist_remaining -= 1
            raise OSError("simulated lost acknowledgement after PostgreSQL commit")

    def rollback(self):
        self.pending.clear()
        self.in_transaction = False

    def close(self):
        # Closing an uncommitted connection discards its transaction.
        self.pending.clear()
        self.closed = True


def _eligibility_context(**overrides):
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
        "max_drawdown_percent": BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
        **overrides,
    }


def _activation_context(**overrides):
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
        "stop_loss_before": 99.5,
        "stop_loss_after": 98.8,
        "max_drawdown_percent": BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
        "position_status_before": "OPEN",
        "position_status_after": "HOLD",
        "hold_reason": "BTC_RECOVERY_OVERLAY",
        **overrides,
    }


def test_event_builder_creates_canonical_research_only_record():
    context = _eligibility_context()
    original = deepcopy(context)
    event = build_btc_recovery_event(
        position_id="btc-paper-1",
        event_type="ELIGIBILITY_CONFIRMED",
        event_at="2026-12-24T09:00:00+00:00",
        context={**context, "eligible": True},
    )

    assert event["evidence_type"] == EVIDENCE_TYPE
    assert event["venue"] == "MAIN"
    assert event["symbol"] == "BTCUSDT"
    assert event["event_type"] == "ELIGIBILITY_CONFIRMED"
    assert event["event_at_utc"] == "2026-12-24T09:00:00+00:00"
    assert event["capture_id"] == event["event_id"]
    assert event["event_sequence"] is None
    assert event["is_trade_outcome"] is False
    assert event["order_fill_simulated"] is False
    assert context == original


def test_lifecycle_is_ordered_and_repeated_market_cycles_do_not_duplicate_events():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)

    first = ledger.record_eligibility(
        position_id="btc-paper-1",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    repeated = ledger.record_eligibility(
        position_id="btc-paper-1",
        eligible=True,
        event_at="2026-12-24T09:01:00+00:00",
        context=_eligibility_context(),
    )
    activated = ledger.record_overlay_activation(
        position_id="btc-paper-1",
        event_at="2026-12-24T09:02:00+00:00",
        context=_activation_context(),
    )
    closed = ledger.record_position_closed(
        position_id="btc-paper-1",
        event_at="2026-12-24T09:06:00+00:00",
        context={
            "position_status_before": "HOLD",
            "realized_pnl": -0.42,
            "exit_price": 99.2,
            "close_reason": "PAPER_TEST_CLOSE",
        },
    )

    assert first["status"] == "STORED"
    assert repeated["status"] == "UNCHANGED"
    assert activated["status"] == "STORED"
    assert closed["status"] == "STORED"
    events = ledger.timeline(position_id="btc-paper-1")
    assert [row["event_sequence"] for row in events] == [1, 2, 3]
    assert [row["event_type"] for row in events] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
        "POSITION_CLOSED",
    ]
    assert events[1]["context"]["stop_loss_before"] == 99.5
    assert events[1]["context"]["stop_loss_after"] == 98.8
    assert events[2]["context"]["realized_pnl"] == -0.42
    assert ledger.phase("btc-paper-1") == "CLOSED"
    assert store.append_calls == 3


def test_eligibility_revocation_and_reconfirmation_are_recorded_only_on_transitions():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)

    assert ledger.record_eligibility(
        position_id="btc-paper-2",
        eligible=False,
        event_at="2026-12-24T09:00:00+00:00",
        context={**_eligibility_context(pnl_percent=-1.5, btc_crashing=True), "eligible": False},
    )["status"] == "UNCHANGED"
    ledger.record_eligibility(
        position_id="btc-paper-2",
        eligible=True,
        event_at="2026-12-24T09:01:00+00:00",
        context=_eligibility_context(),
    )
    assert ledger.record_eligibility(
        position_id="btc-paper-2",
        eligible=False,
        event_at="2026-12-24T09:02:00+00:00",
        context={**_eligibility_context(pnl_percent=-1.3, btc_crashing=True), "eligible": False},
    )["status"] == "STORED"
    assert ledger.record_eligibility(
        position_id="btc-paper-2",
        eligible=False,
        event_at="2026-12-24T09:03:00+00:00",
        context={**_eligibility_context(pnl_percent=-1.4, btc_crashing=True), "eligible": False},
    )["status"] == "UNCHANGED"
    ledger.record_eligibility(
        position_id="btc-paper-2",
        eligible=True,
        event_at="2026-12-24T09:04:00+00:00",
        context=_eligibility_context(),
    )

    assert [row["event_type"] for row in ledger.timeline()] == [
        "ELIGIBILITY_CONFIRMED",
        "ELIGIBILITY_REVOKED",
        "ELIGIBILITY_CONFIRMED",
    ]
    assert [row["event_sequence"] for row in ledger.timeline()] == [1, 2, 3]


def test_ledger_recovers_sequence_and_phase_after_process_restart():
    store = MemoryEvidenceStore()
    first_process = PaperBtcRecoveryEventLedger(store)
    first_process.record_eligibility(
        position_id="btc-paper-3",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    first_process.record_overlay_activation(
        position_id="btc-paper-3",
        event_at="2026-12-24T09:01:00+00:00",
        context=_activation_context(),
    )

    restarted = PaperBtcRecoveryEventLedger(store)
    assert restarted.phase("btc-paper-3") == "OVERLAY_ACTIVE"
    assert restarted.record_eligibility(
        position_id="btc-paper-3",
        eligible=True,
        event_at="2026-12-24T09:02:00+00:00",
        context=_eligibility_context(),
    )["status"] == "IGNORED_TERMINAL_PHASE"
    assert restarted.record_active_overlay_reconciliation(
        position_id="btc-paper-3",
        event_at="2026-12-24T09:03:00+00:00",
        context={"current_price": 99.0, "position_status_after": "HOLD"},
    )["status"] == "UNCHANGED"
    restarted.record_position_closed(
        position_id="btc-paper-3",
        event_at="2026-12-24T09:05:00+00:00",
        context={"realized_pnl": -0.3, "exit_price": 99.1},
    )

    assert [row["event_sequence"] for row in restarted.timeline()] == [1, 2, 3]
    assert restarted.timeline()[-1]["event_type"] == "POSITION_CLOSED"


def test_restart_reconciliation_records_active_metadata_when_activation_event_is_missing():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)

    result = ledger.record_active_overlay_reconciliation(
        position_id="btc-paper-restored",
        event_at="2026-12-24T09:10:00+00:00",
        context={
            "overlay_active": True,
            "observation_source": "POSITION_METADATA",
            "current_price": 99.0,
            "stop_loss_after": 98.8,
            "position_status_after": "HOLD",
        },
    )

    assert result["status"] == "STORED"
    assert result["event"]["event_type"] == "OVERLAY_ACTIVE_RECONCILED"
    assert ledger.phase("btc-paper-restored") == "OVERLAY_ACTIVE"


def test_closed_or_active_position_cannot_be_reopened_in_event_lifecycle():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    ledger.record_eligibility(
        position_id="btc-paper-4",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    ledger.record_overlay_activation(
        position_id="btc-paper-4",
        event_at="2026-12-24T09:01:00+00:00",
        context=_activation_context(),
    )
    assert ledger.record_eligibility(
        position_id="btc-paper-4",
        eligible=False,
        event_at="2026-12-24T09:02:00+00:00",
        context={**_eligibility_context(pnl_percent=-1.4, btc_crashing=True), "eligible": False},
    )["status"] == "IGNORED_TERMINAL_PHASE"

    ledger.record_position_closed(
        position_id="btc-paper-4",
        event_at="2026-12-24T09:03:00+00:00",
        context={"realized_pnl": -0.25, "exit_price": 99.0},
    )
    assert ledger.record_position_closed(
        position_id="btc-paper-4",
        event_at="2026-12-24T09:04:00+00:00",
        context={"realized_pnl": -0.25, "exit_price": 99.0},
    )["status"] == "UNCHANGED"
    assert ledger.record_eligibility(
        position_id="btc-paper-4",
        eligible=True,
        event_at="2026-12-24T09:05:00+00:00",
        context=_eligibility_context(),
    )["status"] == "IGNORED_TERMINAL_PHASE"


def test_invalid_event_inputs_fail_closed():
    with pytest.raises(ValueError, match="position_id"):
        build_btc_recovery_event(
            position_id="",
            event_type="ELIGIBILITY_CONFIRMED",
            event_at="2026-12-24T09:00:00+00:00",
            context={"eligible": True},
        )
    with pytest.raises(ValueError, match="timezone"):
        build_btc_recovery_event(
            position_id="p",
            event_type="ELIGIBILITY_CONFIRMED",
            event_at="2026-12-24T09:00:00",
            context={"eligible": True},
        )
    with pytest.raises(ValueError, match="finite number"):
        build_btc_recovery_event(
            position_id="p",
            event_type="ELIGIBILITY_CONFIRMED",
            event_at="2026-12-24T09:00:00+00:00",
            context={"eligible": True, "swing_score": float("nan")},
        )
    with pytest.raises(ValueError, match="unsupported BTC recovery context"):
        build_btc_recovery_event(
            position_id="p",
            event_type="ELIGIBILITY_CONFIRMED",
            event_at="2026-12-24T09:00:00+00:00",
            context={"eligible": True, "secret": "not-allowed"},
        )
    with pytest.raises(ValueError, match="requires eligible=true"):
        build_btc_recovery_event(
            position_id="p",
            event_type="ELIGIBILITY_CONFIRMED",
            event_at="2026-12-24T09:00:00+00:00",
            context={"eligible": False},
        )
    with pytest.raises(ValueError, match="MAIN-only"):
        PaperBtcRecoveryEventLedger(MemoryEvidenceStore(), venue="BYBIT")


def test_invalid_activation_and_close_order_are_rejected():
    ledger = PaperBtcRecoveryEventLedger(MemoryEvidenceStore())
    with pytest.raises(ValueError, match="prior eligible event"):
        ledger.record_overlay_activation(
            position_id="btc-paper-5",
            event_at="2026-12-24T09:00:00+00:00",
            context=_activation_context(),
        )
    assert ledger.record_position_closed(
        position_id="btc-paper-untracked",
        event_at="2026-12-24T09:01:00+00:00",
        context={"realized_pnl": 0.2, "exit_price": 100.2},
    )["status"] == "NOT_TRACKED"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda rows: rows[0].update(event_sequence=2),
        lambda rows: rows[0].update(venue="BYBIT"),
        lambda rows: rows[0].update(event_id="bad-hash"),
        lambda rows: rows[0].update(event_at_utc="2026-12-24T10:00:00+00:00"),
    ],
)
def test_corrupt_or_cross_venue_history_blocks_restart(mutate):
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    ledger.record_eligibility(
        position_id="btc-paper-6",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    mutate(store.rows)
    restarted = PaperBtcRecoveryEventLedger(store)
    with pytest.raises(ValueError):
        restarted.timeline()


def test_actual_paper_runtime_btc_recovery_lifecycle_is_recorded_across_restart(tmp_path: Path):
    from trade_manager.models import PositionStatus
    from trade_manager.shadow_integration import ShadowTradeManagerRuntime

    market = {
        "price": 100.0,
        "bid": 99.99,
        "ask": 100.01,
        "spread_percent": 0.02,
        "atr": 0.5,
        "volume_usdt": 1_000_000.0,
        "volatility": 0.01,
        "ema100": 90.0,
    }
    runtime1 = ShadowTradeManagerRuntime(
        initial_cash=1_000.0,
        fee_rate=0.001,
        persistence_dir=str(tmp_path),
        paper_state_store_enabled=False,
    )
    runtime1.update_market("BTCUSDT", **market)
    position = runtime1.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert position is not None

    current_price = 99.0
    runtime1.update_market(
        "BTCUSDT",
        price=current_price,
        bid=98.99,
        ask=99.01,
        spread_percent=0.02,
        atr=0.5,
        volume_usdt=1_000_000.0,
        volatility=0.01,
        ema100=90.0,
    )
    position = runtime1.repository.get(position.position_id)
    pnl_percent = (current_price - position.entry_price) / position.entry_price * 100.0
    score = {
        "swing_signal": "BUY",
        "swing_score": 88.0,
        "rsi5m": 42.0,
        "swing_reasons": ["EMA100_TREND"],
        "mtf_aligned_bullish": True,
    }
    assert btc_recovery_eligible(
        score,
        btc_crashing=False,
        pnl_percent=pnl_percent,
        max_drawdown_percent=BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    )
    ledger_store = MemoryEvidenceStore()
    ledger1 = PaperBtcRecoveryEventLedger(ledger_store)
    eligibility = ledger1.record_eligibility(
        position_id=position.position_id,
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(
            pnl_percent=pnl_percent,
            entry_price=position.entry_price,
            current_price=current_price,
        ),
    )
    assert eligibility["status"] == "STORED"

    # Apply exactly the existing MAIN Paper overlay mutation; the event ledger
    # observes the before/after facts but never performs this mutation itself.
    stop_before = float(position.stop_loss)
    assert current_price <= stop_before
    emergency_stop = btc_recovery_stop(
        position.entry_price,
        max_drawdown_percent=BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    )
    position.metadata["initial_stop_loss"] = float(position.stop_loss)
    position.stop_loss = emergency_stop
    position.status = PositionStatus.HOLD
    position.entered_hold_at = 1_798_118_400.0
    position.hold_reason = "BTC_RECOVERY_OVERLAY"
    position.metadata["paper_risk_overlay"] = "BTC_RECOVERY"
    position.metadata["btc_recovery_emergency_stop"] = emergency_stop
    runtime1.repository.update(position)
    activation = ledger1.record_overlay_activation(
        position_id=position.position_id,
        event_at="2026-12-24T09:01:00+00:00",
        context=_activation_context(
            pnl_percent=pnl_percent,
            entry_price=position.entry_price,
            current_price=current_price,
            stop_loss_before=stop_before,
            stop_loss_after=emergency_stop,
        ),
    )
    assert activation["status"] == "STORED"
    assert position.stop_loss == pytest.approx(emergency_stop)
    assert position.status is PositionStatus.HOLD

    # The actual Paper runtime and local disk snapshots restart. Neon is not used.
    runtime2 = ShadowTradeManagerRuntime(
        initial_cash=1_000.0,
        fee_rate=0.001,
        persistence_dir=str(tmp_path),
        paper_state_store_enabled=False,
    )
    restored = runtime2.repository.get(position.position_id)
    assert restored is not None
    assert restored.status is PositionStatus.HOLD
    assert restored.metadata["paper_risk_overlay"] == "BTC_RECOVERY"
    ledger2 = PaperBtcRecoveryEventLedger(ledger_store)
    assert ledger2.phase(restored.position_id) == "OVERLAY_ACTIVE"
    assert ledger2.record_active_overlay_reconciliation(
        position_id=restored.position_id,
        event_at="2026-12-24T09:02:00+00:00",
        context={"current_price": current_price, "position_status_after": "HOLD"},
    )["status"] == "UNCHANGED"

    runtime2.update_market(
        "BTCUSDT",
        price=99.2,
        bid=99.19,
        ask=99.21,
        spread_percent=0.02,
        atr=0.5,
        volume_usdt=1_000_000.0,
        volatility=0.01,
        ema100=90.0,
    )
    closed = runtime2.facade.close_position(restored.position_id, 99.2)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    ledger2.record_position_closed(
        position_id=closed.position_id,
        event_at="2026-12-24T09:05:00+00:00",
        context={
            "position_status_before": "HOLD",
            "realized_pnl": float(closed.realized_pnl),
            "exit_price": 99.2,
            "close_reason": "PAPER_TEST_CLOSE",
        },
    )

    events = ledger2.timeline(position_id=position.position_id)
    assert [event["event_sequence"] for event in events] == [1, 2, 3]
    assert [event["event_type"] for event in events] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
        "POSITION_CLOSED",
    ]
    assert events[-1]["context"]["realized_pnl"] == pytest.approx(closed.realized_pnl)



def test_eligibility_event_cannot_claim_confirmation_when_existing_criteria_fail():
    context = _eligibility_context(swing_score=79.0)
    with pytest.raises(ValueError, match="does not satisfy"):
        build_btc_recovery_event(
            position_id="btc-weak-score",
            event_type="ELIGIBILITY_CONFIRMED",
            event_at="2026-12-24T09:00:00+00:00",
            context={**context, "eligible": True},
        )


def test_activation_is_idempotent_and_must_match_existing_emergency_stop():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    ledger.record_eligibility(
        position_id="btc-activation",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    ledger.record_overlay_activation(
        position_id="btc-activation",
        event_at="2026-12-24T09:01:00+00:00",
        context=_activation_context(),
    )
    repeated = ledger.record_overlay_activation(
        position_id="btc-activation",
        event_at="2026-12-24T09:02:00+00:00",
        context=_activation_context(),
    )
    assert repeated["status"] == "UNCHANGED"
    assert len(ledger.timeline()) == 2

    wrong_stop = PaperBtcRecoveryEventLedger(MemoryEvidenceStore())
    wrong_stop.record_eligibility(
        position_id="btc-wrong-stop",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    with pytest.raises(ValueError, match="emergency stop differs"):
        wrong_stop.record_overlay_activation(
            position_id="btc-wrong-stop",
            event_at="2026-12-24T09:01:00+00:00",
            context=_activation_context(stop_loss_after=98.0),
        )


def test_event_timestamp_cannot_move_backwards_after_a_newer_sequence():
    ledger = PaperBtcRecoveryEventLedger(MemoryEvidenceStore())
    ledger.record_eligibility(
        position_id="btc-clock",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    with pytest.raises(ValueError, match="precedes the latest ledger event"):
        ledger.record_eligibility(
            position_id="btc-clock",
            eligible=False,
            event_at="2026-12-24T08:59:59+00:00",
            context={**_eligibility_context(pnl_percent=-1.3, btc_crashing=True), "eligible": False},
        )


def test_position_close_is_kept_after_recovery_eligibility_is_revoked():
    ledger = PaperBtcRecoveryEventLedger(MemoryEvidenceStore())
    ledger.record_eligibility(
        position_id="btc-revoked-close",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    ledger.record_eligibility(
        position_id="btc-revoked-close",
        eligible=False,
        event_at="2026-12-24T09:01:00+00:00",
        context={**_eligibility_context(pnl_percent=-1.4, btc_crashing=True), "eligible": False},
    )
    closed = ledger.record_position_closed(
        position_id="btc-revoked-close",
        event_at="2026-12-24T09:02:00+00:00",
        context={"realized_pnl": -1.4, "exit_price": 98.6},
    )
    assert closed["status"] == "STORED"
    assert [row["event_type"] for row in ledger.timeline()] == [
        "ELIGIBILITY_CONFIRMED",
        "ELIGIBILITY_REVOKED",
        "POSITION_CLOSED",
    ]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda row: row.update(is_trade_outcome=True),
        lambda row: row.update(order_fill_simulated=True),
        lambda row: row.update(interpretation="untrusted"),
        lambda row: row.update(event_sequence="1"),
        lambda row: row.update(event_sequence=1.5),
        lambda row: row.update(event_at_ms=str(row["event_at_ms"])),
        lambda row: row.update(event_at_ms=row["event_at_ms"] + 0.5),
        lambda row: row["context"].update(swing_signal="buy"),
        lambda row: row["context"].update(unexpected_field="value"),
    ],
)
def test_restart_rejects_noncanonical_or_tampered_stored_payloads(mutate):
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    ledger.record_eligibility(
        position_id="btc-strict-integrity",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    mutate(store.rows[0])
    restarted = PaperBtcRecoveryEventLedger(store)
    with pytest.raises(ValueError):
        restarted.timeline()


def _stored_history(event_specs):
    """Seed validly hashed rows so restore tests isolate lifecycle-order checks."""
    store = MemoryEvidenceStore()
    for sequence, (position_id, event_type, minute, context) in enumerate(event_specs, start=1):
        event = build_btc_recovery_event(
            position_id=position_id,
            event_type=event_type,
            event_at=f"2026-12-24T09:{minute:02d}:00+00:00",
            context=context,
        )
        event["event_sequence"] = sequence
        store.rows.append(deepcopy(event))
    return store


@pytest.mark.parametrize(
    "event_specs",
    [
        [
            ("btc-order-1", "ELIGIBILITY_REVOKED", 0,
             {**_eligibility_context(pnl_percent=-1.4, btc_crashing=True), "eligible": False}),
        ],
        [
            ("btc-order-2", "OVERLAY_ACTIVATED", 0, _activation_context()),
        ],
        [
            ("btc-order-3", "POSITION_CLOSED", 0,
             {"position_status_after": "CLOSED", "realized_pnl": -0.2}),
        ],
        [
            ("btc-order-4", "ELIGIBILITY_CONFIRMED", 0,
             {**_eligibility_context(), "eligible": True}),
            ("btc-order-4", "ELIGIBILITY_REVOKED", 1,
             {**_eligibility_context(pnl_percent=-1.4, btc_crashing=True), "eligible": False}),
            ("btc-order-4", "OVERLAY_ACTIVATED", 2, _activation_context()),
        ],
        [
            ("btc-order-5", "ELIGIBILITY_CONFIRMED", 0,
             {**_eligibility_context(), "eligible": True}),
            ("btc-order-5", "POSITION_CLOSED", 1,
             {"position_status_after": "CLOSED", "realized_pnl": -0.2}),
            ("btc-order-5", "ELIGIBILITY_CONFIRMED", 2,
             {**_eligibility_context(), "eligible": True}),
        ],
        [
            ("btc-order-6", "ELIGIBILITY_CONFIRMED", 0,
             {**_eligibility_context(), "eligible": True}),
            ("btc-order-6", "ELIGIBILITY_CONFIRMED", 1,
             {**_eligibility_context(), "eligible": True}),
        ],
    ],
)
def test_restore_rejects_semantically_impossible_lifecycle_order(event_specs):
    store = _stored_history(event_specs)
    with pytest.raises(ValueError, match="BTC recovery"):
        PaperBtcRecoveryEventLedger(store).timeline()


def test_restore_accepts_interleaved_valid_lifecycles_for_distinct_positions():
    store = _stored_history([
        ("btc-position-a", "ELIGIBILITY_CONFIRMED", 0,
         {**_eligibility_context(), "eligible": True}),
        ("btc-position-b", "ELIGIBILITY_CONFIRMED", 1,
         {**_eligibility_context(), "eligible": True}),
        ("btc-position-a", "ELIGIBILITY_REVOKED", 2,
         {**_eligibility_context(pnl_percent=-1.4, btc_crashing=True), "eligible": False}),
        ("btc-position-b", "OVERLAY_ACTIVATED", 3, _activation_context()),
        ("btc-position-a", "POSITION_CLOSED", 4,
         {"position_status_after": "CLOSED", "realized_pnl": -0.3}),
        ("btc-position-b", "POSITION_CLOSED", 5,
         {"position_status_after": "CLOSED", "realized_pnl": -0.1}),
    ])
    ledger = PaperBtcRecoveryEventLedger(store)
    assert ledger.phase("btc-position-a") == "CLOSED"
    assert ledger.phase("btc-position-b") == "CLOSED"
    assert [row["event_sequence"] for row in ledger.timeline()] == [1, 2, 3, 4, 5, 6]


def test_failed_restore_does_not_leave_partial_reconstructed_state():
    store = _stored_history([
        ("btc-restore-good", "ELIGIBILITY_CONFIRMED", 0,
         {**_eligibility_context(), "eligible": True}),
        ("btc-restore-bad", "ELIGIBILITY_REVOKED", 1,
         {**_eligibility_context(pnl_percent=-1.4, btc_crashing=True), "eligible": False}),
    ])
    ledger = PaperBtcRecoveryEventLedger(store)

    with pytest.raises(ValueError, match="revocation has no eligible predecessor"):
        ledger.timeline()

    # Repair the source history and retry with the same object: the failed
    # attempt must not have cached the valid prefix or its reconstructed phase.
    store.rows.pop()
    restored = ledger.timeline()
    assert len(restored) == 1
    assert ledger.phase("btc-restore-good") == "ELIGIBLE"
    assert ledger.phase("btc-restore-bad") is None


def test_eligibility_revocation_must_match_existing_ineligible_criteria():
    valid_context = _eligibility_context()
    with pytest.raises(ValueError, match="still satisfies"):
        build_btc_recovery_event(
            position_id="btc-false-revocation",
            event_type="ELIGIBILITY_REVOKED",
            event_at="2026-12-24T09:00:00+00:00",
            context={**valid_context, "eligible": False},
        )

    revoked = build_btc_recovery_event(
        position_id="btc-real-revocation",
        event_type="ELIGIBILITY_REVOKED",
        event_at="2026-12-24T09:00:00+00:00",
        context={
            **_eligibility_context(pnl_percent=-1.3, btc_crashing=True),
            "eligible": False,
        },
    )
    assert revoked["event_type"] == "ELIGIBILITY_REVOKED"


def test_active_overlay_reconciliation_requires_restored_hold_status():
    with pytest.raises(ValueError, match="remain HOLD"):
        build_btc_recovery_event(
            position_id="btc-reconcile-open",
            event_type="OVERLAY_ACTIVE_RECONCILED",
            event_at="2026-12-24T09:00:00+00:00",
            context={
                "overlay_active": True,
                "observation_source": "POSITION_METADATA",
                "position_status_after": "OPEN",
            },
        )


def test_eligibility_revocation_must_match_existing_ineligible_criteria():
    valid_context = _eligibility_context()
    with pytest.raises(ValueError, match="still satisfies"):
        build_btc_recovery_event(
            position_id="btc-false-revocation",
            event_type="ELIGIBILITY_REVOKED",
            event_at="2026-12-24T09:00:00+00:00",
            context={**valid_context, "eligible": False},
        )

    revoked = build_btc_recovery_event(
        position_id="btc-real-revocation",
        event_type="ELIGIBILITY_REVOKED",
        event_at="2026-12-24T09:00:00+00:00",
        context={
            **_eligibility_context(pnl_percent=-1.3, btc_crashing=True),
            "eligible": False,
        },
    )
    assert revoked["event_type"] == "ELIGIBILITY_REVOKED"


def test_active_overlay_reconciliation_requires_restored_hold_status():
    with pytest.raises(ValueError, match="remain HOLD"):
        build_btc_recovery_event(
            position_id="btc-reconcile-open",
            event_type="OVERLAY_ACTIVE_RECONCILED",
            event_at="2026-12-24T09:00:00+00:00",
            context={
                "overlay_active": True,
                "observation_source": "POSITION_METADATA",
                "position_status_after": "OPEN",
            },
        )


def test_missing_event_history_reconciles_from_restored_hold_metadata_only():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)

    reconciled = ledger.record_active_overlay_reconciliation(
        position_id="btc-recovered-without-ledger",
        event_at="2026-12-24T09:02:00+00:00",
        context={"current_price": 99.1, "position_status_after": "HOLD"},
    )
    assert reconciled["status"] == "STORED"
    assert ledger.phase("btc-recovered-without-ledger") == "OVERLAY_ACTIVE"
    event = ledger.timeline()[0]
    assert event["event_type"] == "OVERLAY_ACTIVE_RECONCILED"
    assert event["context"]["observation_source"] == "POSITION_METADATA"
    assert event["event_at_utc"] == "2026-12-24T09:02:00+00:00"
    assert "stop_loss_before" not in event["context"]
    assert "stop_loss_after" not in event["context"]

    repeated = ledger.record_active_overlay_reconciliation(
        position_id="btc-recovered-without-ledger",
        event_at="2026-12-24T09:03:00+00:00",
        context={"current_price": 99.0, "position_status_after": "HOLD"},
    )
    assert repeated["status"] == "UNCHANGED"
    assert store.append_calls == 1

    closed = ledger.record_position_closed(
        position_id="btc-recovered-without-ledger",
        event_at="2026-12-24T09:05:00+00:00",
        context={"realized_pnl": -0.18, "exit_price": 99.0},
    )
    assert closed["status"] == "STORED"
    assert [row["event_type"] for row in ledger.timeline()] == [
        "OVERLAY_ACTIVE_RECONCILED",
        "POSITION_CLOSED",
    ]


def test_reconciliation_conflict_is_rejected_before_any_evidence_append():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    ledger.record_eligibility(
        position_id="btc-ineligible-reconcile",
        eligible=True,
        event_at="2026-12-24T09:00:00+00:00",
        context=_eligibility_context(),
    )
    ledger.record_eligibility(
        position_id="btc-ineligible-reconcile",
        eligible=False,
        event_at="2026-12-24T09:01:00+00:00",
        context={
            **_eligibility_context(pnl_percent=-1.3, btc_crashing=True),
            "eligible": False,
        },
    )
    append_count = store.append_calls

    with pytest.raises(ValueError, match="reconciliation conflicts"):
        ledger.record_active_overlay_reconciliation(
            position_id="btc-ineligible-reconcile",
            event_at="2026-12-24T09:02:00+00:00",
            context={"current_price": 99.0, "position_status_after": "HOLD"},
        )

    assert store.append_calls == append_count
    assert ledger.phase("btc-ineligible-reconcile") == "INELIGIBLE"
    assert [row["event_type"] for row in ledger.timeline()] == [
        "ELIGIBILITY_CONFIRMED",
        "ELIGIBILITY_REVOKED",
    ]


class FaultInjectingEvidenceStore(MemoryEvidenceStore):
    """Deterministic store faults for interrupted reads and ambiguous appends."""

    def __init__(self):
        super().__init__()
        self.fail_next_read = False
        self.partial_read_once = False
        self.fail_next_append_before_commit = False
        self.commit_then_return_false_once = False
        self.commit_then_raise_once = False

    def read_all(self):
        self.read_calls += 1
        if self.fail_next_read:
            self.fail_next_read = False
            self.last_error = "simulated evidence read outage"
            return []
        if self.partial_read_once:
            self.partial_read_once = False
            self.last_error = "simulated interrupted partial evidence read"
            return deepcopy(self.rows[:1])
        self.last_error = None
        return deepcopy(self.rows)

    def append(self, record):
        self.append_calls += 1
        if self.fail_next_append_before_commit:
            self.fail_next_append_before_commit = False
            self.last_error = "simulated evidence write outage before commit"
            return False

        identity = record.get("capture_id")
        inserted = not any(
            row.get("capture_id") == identity
            for row in self.rows
        )
        if inserted:
            self.rows.append(deepcopy(dict(record)))

        if self.commit_then_raise_once:
            self.commit_then_raise_once = False
            self.last_error = "simulated lost acknowledgement after commit"
            raise OSError("simulated connection lost after durable commit")

        if self.commit_then_return_false_once:
            self.commit_then_return_false_once = False
            # The record is durable, but the store cannot confirm insertion.
            self.last_error = None
            return False

        self.last_error = None
        return inserted


def test_partial_read_does_not_cache_a_prefix_of_the_event_history():
    store = FaultInjectingEvidenceStore()
    writer = PaperBtcRecoveryEventLedger(store)
    writer.record_eligibility(
        position_id="btc-partial-read",
        eligible=True,
        event_at="2026-12-24T10:30:00+00:00",
        context={**_eligibility_context(), "eligible": True},
    )
    writer.record_eligibility(
        position_id="btc-partial-read",
        eligible=False,
        event_at="2026-12-24T10:31:00+00:00",
        context={
            **_eligibility_context(pnl_percent=-1.3, btc_crashing=True),
            "eligible": False,
        },
    )
    assert len(store.rows) == 2

    store.partial_read_once = True
    reader = PaperBtcRecoveryEventLedger(store)
    with pytest.raises(RuntimeError, match="history read failed"):
        reader.timeline()

    assert reader._loaded is False
    assert reader._events == []
    assert reader.phase("btc-partial-read") == "INELIGIBLE"
    assert [event["event_type"] for event in reader.timeline()] == [
        "ELIGIBILITY_CONFIRMED",
        "ELIGIBILITY_REVOKED",
    ]


def test_read_outage_before_restore_can_retry_on_the_same_ledger_instance():
    store = FaultInjectingEvidenceStore()
    store.fail_next_read = True
    ledger = PaperBtcRecoveryEventLedger(store)

    with pytest.raises(RuntimeError, match="history read failed"):
        ledger.timeline()

    assert ledger._loaded is False
    assert ledger._events == []

    assert ledger.timeline() == []
    assert ledger._loaded is True


def test_append_failure_before_commit_leaves_ledger_reloadable_for_retry():
    store = FaultInjectingEvidenceStore()
    store.fail_next_append_before_commit = True
    ledger = PaperBtcRecoveryEventLedger(store)

    with pytest.raises(RuntimeError, match="append failed"):
        ledger.record_eligibility(
            position_id="btc-write-before-commit",
            eligible=True,
            event_at="2026-12-24T10:40:00+00:00",
            context={**_eligibility_context(), "eligible": True},
        )

    assert store.rows == []
    assert ledger._loaded is False
    assert ledger._events == []

    recovered = ledger.record_eligibility(
        position_id="btc-write-before-commit",
        eligible=True,
        event_at="2026-12-24T10:41:00+00:00",
        context={**_eligibility_context(), "eligible": True},
    )
    assert recovered["status"] == "STORED"
    assert ledger.phase("btc-write-before-commit") == "ELIGIBLE"
    assert [event["event_sequence"] for event in ledger.timeline()] == [1]
    assert len(store.rows) == 1


def test_committed_append_with_lost_ack_and_read_outage_is_reconciled_before_retry():
    store = FaultInjectingEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    # Prime the empty in-memory ledger so the fault hits the post-append
    # reconciliation read, not the initial restore read.
    assert ledger.timeline() == []
    store.commit_then_return_false_once = True
    store.fail_next_read = True

    with pytest.raises(RuntimeError, match="could not be re-read"):
        ledger.record_eligibility(
            position_id="btc-lost-ack",
            eligible=True,
            event_at="2026-12-24T10:50:00+00:00",
            context={**_eligibility_context(), "eligible": True},
        )

    # The store committed the event, but its acknowledgement and the immediate
    # reconciliation read were both unavailable. The Ledger must discard its
    # cached phase/sequence and reload before allowing another transition.
    assert len(store.rows) == 1
    assert store.rows[0]["event_sequence"] == 1
    assert ledger._loaded is False
    assert ledger._events == []

    retry = ledger.record_eligibility(
        position_id="btc-lost-ack",
        eligible=True,
        event_at="2026-12-24T10:51:00+00:00",
        context={**_eligibility_context(), "eligible": True},
    )

    assert retry["status"] == "UNCHANGED"
    assert ledger.phase("btc-lost-ack") == "ELIGIBLE"
    assert len(store.rows) == 1
    timeline = ledger.timeline(position_id="btc-lost-ack")
    assert len(timeline) == 1
    assert timeline[0]["event_sequence"] == 1
    assert timeline[0]["event_type"] == "ELIGIBILITY_CONFIRMED"
    assert store.append_calls == 1


def test_append_exception_after_durable_commit_invalidates_stale_ledger_cache():
    store = FaultInjectingEvidenceStore()
    store.commit_then_raise_once = True
    ledger = PaperBtcRecoveryEventLedger(store)

    with pytest.raises(RuntimeError, match="append raised"):
        ledger.record_eligibility(
            position_id="btc-commit-then-raise",
            eligible=True,
            event_at="2026-12-24T11:00:00+00:00",
            context={**_eligibility_context(), "eligible": True},
        )

    assert len(store.rows) == 1
    assert ledger._loaded is False
    assert ledger._events == []

    retry = ledger.record_eligibility(
        position_id="btc-commit-then-raise",
        eligible=True,
        event_at="2026-12-24T11:01:00+00:00",
        context={**_eligibility_context(), "eligible": True},
    )
    assert retry["status"] == "UNCHANGED"
    assert len(store.rows) == 1
    assert [event["event_sequence"] for event in ledger.timeline()] == [1]
    assert store.append_calls == 1

def _postgres_backed_btc_recovery_ledger(database):
    store = PostgresEvidenceStore(
        "postgres://paper-test.invalid/btc_recovery",
        evidence_type=EVIDENCE_TYPE,
        max_records=1000,
        connect_factory=database.connect,
    )
    return store, PaperBtcRecoveryEventLedger(store)


def test_real_postgres_evidence_store_handles_commit_faults_without_losing_event_order():
    database = _TransactionalPostgresDatabase()
    store, ledger = _postgres_backed_btc_recovery_ledger(database)

    # Prime schema and the empty history before injecting transaction faults.
    assert ledger.timeline() == []
    assert database.schema_created is True

    # A failure before commit must discard the uncommitted attempt. The
    # PostgresEvidenceStore retry then commits exactly one canonical event.
    database.fail_before_persist_remaining = 1
    confirmed = ledger.record_eligibility(
        position_id="btc-postgres-commit-fault",
        eligible=True,
        event_at="2026-12-24T11:10:00+00:00",
        context=_eligibility_context(),
    )
    assert confirmed["status"] == "STORED"
    assert confirmed["event"]["event_sequence"] == 1
    assert len(database.rows) == 1

    # The next event is durably committed, but its acknowledgement is lost.
    # PostgresEvidenceStore retries; the unique capture_id makes that retry
    # idempotent, and the Ledger reconciles the committed row by read_all().
    database.fail_after_persist_remaining = 1
    activated = ledger.record_overlay_activation(
        position_id="btc-postgres-commit-fault",
        event_at="2026-12-24T11:11:00+00:00",
        context=_activation_context(),
    )
    assert activated["status"] == "STORED"
    assert activated["event"]["event_sequence"] == 2

    closed = ledger.record_position_closed(
        position_id="btc-postgres-commit-fault",
        event_at="2026-12-24T11:12:00+00:00",
        context={
            "position_status_after": "CLOSED",
            "realized_pnl": 0.35,
            "exit_price": 99.4,
            "close_reason": "TRAILING_STOP",
        },
    )
    assert closed["status"] == "STORED"
    assert closed["event"]["event_sequence"] == 3

    durable = list(database.rows.values())
    assert len(durable) == 3
    assert [row["event_sequence"] for row in durable] == [1, 2, 3]
    assert [row["event_type"] for row in durable] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
        "POSITION_CLOSED",
    ]
    assert len({row["capture_id"] for row in durable}) == 3
    assert {identity for (kind, identity) in database.rows if kind == EVIDENCE_TYPE} == {
        row["capture_id"] for row in durable
    }
    assert store.last_error is None

    # A fresh Store and Ledger must rebuild the same lifecycle and sequence
    # from the PostgresEvidenceStore read path, not from the old Python cache.
    restored_store, restored_ledger = _postgres_backed_btc_recovery_ledger(database)
    timeline = restored_ledger.timeline(position_id="btc-postgres-commit-fault")
    assert [event["event_sequence"] for event in timeline] == [1, 2, 3]
    assert [event["event_type"] for event in timeline] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
        "POSITION_CLOSED",
    ]
    assert restored_ledger.phase("btc-postgres-commit-fault") == "CLOSED"
    assert restored_store.last_error is None


def test_persistent_postgres_commit_failure_invalidates_ledger_until_store_recovers():
    database = _TransactionalPostgresDatabase()
    store, ledger = _postgres_backed_btc_recovery_ledger(database)
    assert ledger.timeline() == []

    first = ledger.record_eligibility(
        position_id="btc-postgres-outage",
        eligible=True,
        event_at="2026-12-24T11:20:00+00:00",
        context=_eligibility_context(),
    )
    assert first["status"] == "STORED"
    assert first["event"]["event_sequence"] == 1

    # Both write attempts fail before durable commit. No partial row may
    # survive, and the failed Ledger must not retain its pre-failure cache.
    database.fail_before_persist_remaining = 2
    with pytest.raises(RuntimeError, match="append failed"):
        ledger.record_overlay_activation(
            position_id="btc-postgres-outage",
            event_at="2026-12-24T11:21:00+00:00",
            context=_activation_context(),
        )

    assert len(database.rows) == 1
    assert ledger._loaded is False
    assert ledger._events == []
    assert store.last_error is not None

    # Once storage is available, the same Ledger instance first restores the
    # durable first event and then writes the next transition at sequence 2.
    retried = ledger.record_overlay_activation(
        position_id="btc-postgres-outage",
        event_at="2026-12-24T11:22:00+00:00",
        context=_activation_context(),
    )
    assert retried["status"] == "STORED"
    assert retried["event"]["event_sequence"] == 2
    assert [event["event_sequence"] for event in ledger.timeline()] == [1, 2]
    assert len(database.rows) == 2
    assert store.last_error is None


def test_two_stale_postgres_ledgers_resequence_valid_transition_after_concurrent_writer():
    database = _TransactionalPostgresDatabase()
    store_a, ledger_a = _postgres_backed_btc_recovery_ledger(database)
    store_b, ledger_b = _postgres_backed_btc_recovery_ledger(database)

    # Both processes restore the same empty history before either appends.
    assert ledger_a.timeline() == []
    assert ledger_b.timeline() == []
    assert database.btc_sequence_unique_index_created is True

    first = ledger_a.record_eligibility(
        position_id="btc-concurrent-writer-a",
        eligible=True,
        event_at="2026-12-24T11:30:00+00:00",
        context=_eligibility_context(),
    )
    assert first["status"] == "STORED"
    assert first["event"]["event_sequence"] == 1
    assert ledger_b._last_sequence == 0  # Deliberately stale second writer.

    # A different position has no conflicting lifecycle phase. The stale
    # sequence is rejected, the winner is reloaded, and the valid transition
    # is safely retried at sequence 2 without requiring a caller retry.
    second = ledger_b.record_eligibility(
        position_id="btc-concurrent-writer-b",
        eligible=True,
        event_at="2026-12-24T11:31:00+00:00",
        context=_eligibility_context(),
    )
    assert second["status"] == "STORED"
    assert second["event"]["event_sequence"] == 2
    assert ledger_b._loaded is True
    assert ledger_b._last_sequence == 2
    assert [row["event_sequence"] for row in database.rows.values()] == [1, 2]
    assert len({row["capture_id"] for row in database.rows.values()}) == 2
    assert ledger_a.phase("btc-concurrent-writer-a") == "ELIGIBLE"
    assert ledger_b.phase("btc-concurrent-writer-b") == "ELIGIBLE"

    restored_store, restored_ledger = _postgres_backed_btc_recovery_ledger(database)
    timeline = restored_ledger.timeline()
    assert [row["event_sequence"] for row in timeline] == [1, 2]
    assert [row["position_id"] for row in timeline] == [
        "btc-concurrent-writer-a",
        "btc-concurrent-writer-b",
    ]
    assert restored_ledger.phase("btc-concurrent-writer-a") == "ELIGIBLE"
    assert restored_ledger.phase("btc-concurrent-writer-b") == "ELIGIBLE"
    assert restored_store.last_error is None


def test_same_position_stale_eligibility_revocation_is_rejected_after_overlay_activation_wins():
    database = _TransactionalPostgresDatabase()
    store_a, ledger_a = _postgres_backed_btc_recovery_ledger(database)

    assert ledger_a.timeline() == []
    confirmed = ledger_a.record_eligibility(
        position_id="btc-concurrent-same-position-a",
        eligible=True,
        event_at="2026-12-24T11:30:00+00:00",
        context=_eligibility_context(),
    )
    assert confirmed["event"]["event_sequence"] == 1

    # Create the second independent writer from the same persisted ELIGIBLE
    # history; it becomes stale only after the first writer activates overlay.
    store_b, ledger_b = _postgres_backed_btc_recovery_ledger(database)
    assert [row["event_sequence"] for row in ledger_b.timeline()] == [1]
    assert ledger_b.phase("btc-concurrent-same-position-a") == "ELIGIBLE"

    activated = ledger_a.record_overlay_activation(
        position_id="btc-concurrent-same-position-a",
        event_at="2026-12-24T11:31:00+00:00",
        context=_activation_context(),
    )
    assert activated["event"]["event_sequence"] == 2

    # The stale writer proposes ELIGIBILITY_REVOKED from ELIGIBLE. The DB
    # sequence guard forces a reload; the restored OVERLAY_ACTIVE phase then
    # makes that transition invalid and it must not be appended.
    with pytest.raises(ValueError, match="rejected after concurrent state change"):
        ledger_b.record_eligibility(
            position_id="btc-concurrent-same-position-a",
            eligible=False,
            event_at="2026-12-24T11:32:00+00:00",
            context=_eligibility_context(pnl_percent=-1.3, btc_crashing=True),
        )

    assert ledger_b._loaded is True
    assert ledger_b._last_sequence == 2
    assert ledger_b.phase("btc-concurrent-same-position-a") == "OVERLAY_ACTIVE"
    assert [row["event_type"] for row in ledger_b.timeline()] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
    ]
    assert [row["event_sequence"] for row in database.rows.values()] == [1, 2]
    assert len(database.rows) == 2


def test_same_position_stale_overlay_activation_is_rejected_after_eligibility_revocation_wins():
    database = _TransactionalPostgresDatabase()
    store_a, ledger_a = _postgres_backed_btc_recovery_ledger(database)

    assert ledger_a.timeline() == []
    confirmed = ledger_a.record_eligibility(
        position_id="btc-concurrent-same-position-b",
        eligible=True,
        event_at="2026-12-24T11:30:00+00:00",
        context=_eligibility_context(),
    )
    assert confirmed["event"]["event_sequence"] == 1

    # Both writers start from the same persisted ELIGIBLE phase.
    store_b, ledger_b = _postgres_backed_btc_recovery_ledger(database)
    assert ledger_b.phase("btc-concurrent-same-position-b") == "ELIGIBLE"

    revoked = ledger_a.record_eligibility(
        position_id="btc-concurrent-same-position-b",
        eligible=False,
        event_at="2026-12-24T11:31:00+00:00",
        context=_eligibility_context(pnl_percent=-1.3, btc_crashing=True),
    )
    assert revoked["status"] == "STORED"
    assert revoked["event"]["event_sequence"] == 2

    # Activation is stale: after reload the current phase is INELIGIBLE.
    with pytest.raises(ValueError, match="rejected after concurrent state change"):
        ledger_b.record_overlay_activation(
            position_id="btc-concurrent-same-position-b",
            event_at="2026-12-24T11:32:00+00:00",
            context=_activation_context(),
        )

    assert ledger_b._loaded is True
    assert ledger_b._last_sequence == 2
    assert ledger_b.phase("btc-concurrent-same-position-b") == "INELIGIBLE"
    assert [row["event_type"] for row in ledger_b.timeline()] == [
        "ELIGIBILITY_CONFIRMED",
        "ELIGIBILITY_REVOKED",
    ]
    assert [row["event_sequence"] for row in database.rows.values()] == [1, 2]
    assert len(database.rows) == 2

def test_postgres_sequence_index_fails_closed_when_legacy_history_has_duplicate_sequences():
    database = _TransactionalPostgresDatabase()
    first = build_btc_recovery_event(
        position_id="btc-legacy-duplicate-a",
        event_type="ELIGIBILITY_CONFIRMED",
        event_at="2026-12-24T11:40:00+00:00",
        context={**_eligibility_context(), "eligible": True},
    )
    second = build_btc_recovery_event(
        position_id="btc-legacy-duplicate-b",
        event_type="ELIGIBILITY_CONFIRMED",
        event_at="2026-12-24T11:41:00+00:00",
        context={**_eligibility_context(), "eligible": True},
    )
    first["event_sequence"] = 1
    second["event_sequence"] = 1
    database.rows[(EVIDENCE_TYPE, first["capture_id"])] = first
    database.rows[(EVIDENCE_TYPE, second["capture_id"])] = second

    store, ledger = _postgres_backed_btc_recovery_ledger(database)

    # Creating the unique index must not hide or rewrite existing bad history.
    # Schema initialization fails, reads surface last_error, and Ledger refuses
    # to expose a partial/ambiguous lifecycle as valid.
    with pytest.raises(RuntimeError, match="history read failed"):
        ledger.timeline()

    assert len(database.rows) == 2
    assert database.btc_sequence_unique_index_created is False
    assert store.last_error is not None
    assert "BLOCKED_DUPLICATE_SEQUENCE" in store.last_error


def test_multiple_independent_stale_ledgers_resequence_in_order_after_successive_writers():
    database = _TransactionalPostgresDatabase()
    ledgers = [
        _postgres_backed_btc_recovery_ledger(database)
        for _ in range(4)
    ]

    # Four independent writers all load the same empty history. Each later
    # writer must recover from the sequence conflict created by every earlier
    # writer, rather than assuming only one stale competing process exists.
    for _store, ledger in ledgers:
        assert ledger.timeline() == []
        assert ledger._last_sequence == 0

    for index, (_store, ledger) in enumerate(ledgers, start=1):
        stored = ledger.record_eligibility(
            position_id=f"btc-multi-writer-{index}",
            eligible=True,
            event_at=f"2026-12-24T11:{40 + index:02d}:00+00:00",
            context=_eligibility_context(),
        )

        assert stored["status"] == "STORED"
        assert stored["event"]["event_sequence"] == index
        assert ledger._last_sequence == index
        assert ledger.phase(f"btc-multi-writer-{index}") == "ELIGIBLE"
        assert sorted(
            row["event_sequence"] for row in database.rows.values()
        ) == list(range(1, index + 1))

    # A new reader must reconstruct the complete, contiguous durable order.
    _restored_store, restored = _postgres_backed_btc_recovery_ledger(database)
    timeline = restored.timeline()
    assert [row["event_sequence"] for row in timeline] == [1, 2, 3, 4]
    assert [row["position_id"] for row in timeline] == [
        "btc-multi-writer-1",
        "btc-multi-writer-2",
        "btc-multi-writer-3",
        "btc-multi-writer-4",
    ]
    assert all(restored.phase(f"btc-multi-writer-{i}") == "ELIGIBLE" for i in range(1, 5))
    assert len({row["capture_id"] for row in timeline}) == 4
    assert database.btc_sequence_unique_index_created is True
