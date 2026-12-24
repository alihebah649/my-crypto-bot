from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from core.paper_btc_recovery_events import PaperBtcRecoveryEventLedger
from core.paper_btc_recovery_runtime_observer import PaperBtcRecoveryRuntimeObserver
from core.paper_risk_overlay import (
    BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    btc_recovery_eligible,
    btc_recovery_stop,
    profit_protection_snapshot,
    record_profit_protection_net_floor_shadow,
)
from trade_manager.risk_manager import PositionExitDecision, PositionExitReason
from trade_manager.models import (
    Position,
    PositionCloseReason,
    PositionSide,
    PositionStatus,
)
from trade_manager.repository import PositionRepository
from trade_manager.shadow_integration import ShadowTradeManagerRuntime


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


def _score(**overrides):
    return {
        "symbol": "BTCUSDT",
        "swing_signal": "BUY",
        "swing_score": 88.0,
        "rsi5m": 42.0,
        "swing_reasons": ["EMA100_TREND"],
        "mtf_aligned_bullish": True,
        **overrides,
    }


def _market(price: float) -> dict:
    return {
        "price": price,
        "bid": price - 0.01,
        "ask": price + 0.01,
        "spread_percent": 0.02,
        "atr": 0.5,
        "volume_usdt": 1_000_000.0,
        "volatility": 0.01,
        "ema100": 90.0,
    }


def _runtime(path):
    return ShadowTradeManagerRuntime(
        initial_cash=1_000.0,
        fee_rate=0.001,
        persistence_dir=str(path),
        paper_state_store_enabled=False,
    )




def _production_paper_exit_protection(runtime, score):
    """Compile only the deployed function body without importing its app entrypoint.

    Importing shadow_main.py starts the full hosted Paper application. Extracting
    this one function's AST lets the test execute the exact production body with
    injected local Paper objects and no module-level startup side effects.
    """
    source_path = Path(__file__).resolve().parents[1] / "shadow_main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    function_node = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_apply_paper_exit_protection"
    )
    isolated_module = ast.Module(body=[function_node], type_ignores=[])
    namespace = {
        "runtime": runtime,
        "PositionStatus": PositionStatus,
        "record_profit_protection_net_floor_shadow": record_profit_protection_net_floor_shadow,
        "profit_protection_snapshot": profit_protection_snapshot,
        "PositionExitDecision": PositionExitDecision,
        "PositionExitReason": PositionExitReason,
        "btc_recovery_eligible": btc_recovery_eligible,
        "BTC_RECOVERY_MAX_DRAWDOWN_PERCENT": BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
        "btc_recovery_stop": btc_recovery_stop,
        "_last_btc_guard": {"crashing": False},
        "_legacy": SimpleNamespace(
            latest_scores={"BTCUSDT": dict(score)},
            market_state={},
            logger=SimpleNamespace(info=lambda *args, **kwargs: None),
        ),
        "json": json,
        "time": time,
    }
    exec(compile(isolated_module, str(source_path), "exec"), namespace)
    return namespace["_apply_paper_exit_protection"]


def test_disabled_observer_does_not_read_repository_or_ledger():
    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    observer = PaperBtcRecoveryRuntimeObserver(ledger)

    class ForbiddenRepository:
        def get_all(self):
            raise AssertionError("disabled observer must not inspect Paper positions")

    result = observer.observe_cycle(
        repository=ForbiddenRepository(),
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T09:00:00+00:00",
    )
    assert result == {
        "status": "DISABLED",
        "observed_positions": 0,
        "events_recorded": 0,
        "results": [],
    }
    assert store.read_calls == 0
    assert store.append_calls == 0


def test_observer_records_actual_paper_open_hold_close_cycle_across_restart(tmp_path):
    runtime1 = _runtime(tmp_path / "paper")
    runtime1.update_market("BTCUSDT", **_market(100.0))
    opened = runtime1.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None
    runtime1.update_market("BTCUSDT", **_market(99.0))

    position = runtime1.repository.get(opened.position_id)
    assert position is not None
    initial_stop = float(position.stop_loss)

    store = MemoryEvidenceStore()
    ledger1 = PaperBtcRecoveryEventLedger(store)
    observer1 = PaperBtcRecoveryRuntimeObserver(ledger1, enabled=True)

    open_result = observer1.observe_cycle(
        repository=runtime1.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T09:00:00+00:00",
    )
    assert ledger1.phase(position.position_id) == "ELIGIBLE"
    assert open_result["events_recorded"] == 1

    # Execute the exact _apply_paper_exit_protection() function body from
    # shadow_main.py against this local Paper runtime. The production module
    # itself is not imported, so no hosted startup or external store is touched.
    account_before_protection = runtime1.execution_adapter.export_snapshot()
    apply_existing_protection = _production_paper_exit_protection(
        runtime1,
        _score(),
    )
    apply_existing_protection()

    protected_position = runtime1.repository.get(position.position_id)
    assert protected_position is not None
    emergency_stop = btc_recovery_stop(
        protected_position.entry_price,
        max_drawdown_percent=BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    )
    assert protected_position.status is PositionStatus.HOLD
    assert protected_position.stop_loss == pytest.approx(emergency_stop)
    assert protected_position.metadata["initial_stop_loss"] == pytest.approx(initial_stop)
    assert protected_position.hold_reason == "BTC_RECOVERY_OVERLAY"
    assert protected_position.metadata["paper_risk_overlay"] == "BTC_RECOVERY"
    assert protected_position.metadata["btc_recovery_emergency_stop"] == pytest.approx(
        emergency_stop
    )
    # Applying the existing HOLD overlay must not fill or close the position.
    assert protected_position.closed_at is None
    assert runtime1.execution_adapter.export_snapshot() == account_before_protection

    # The observer receives the repository state produced by the real
    # protection function; it may append evidence but may not alter Paper state.
    position_before_observer = asdict(protected_position)
    account_before_observer = runtime1.execution_adapter.export_snapshot()
    hold_result = observer1.observe_cycle(
        repository=runtime1.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T09:01:00+00:00",
    )
    assert hold_result["events_recorded"] == 1
    assert asdict(runtime1.repository.get(position.position_id)) == position_before_observer
    assert runtime1.execution_adapter.export_snapshot() == account_before_observer
    assert ledger1.phase(position.position_id) == "OVERLAY_ACTIVE"
    activation = ledger1.timeline(position_id=position.position_id)[-1]
    assert activation["event_type"] == "OVERLAY_ACTIVATED"
    assert activation["context"]["stop_loss_before"] == pytest.approx(initial_stop)
    assert activation["context"]["stop_loss_after"] == pytest.approx(emergency_stop)
    assert activation["context"]["position_status_before"] == "OPEN"
    assert activation["context"]["position_status_after"] == "HOLD"

    # Runtime restart restores the Paper HOLD position. A fresh observer does
    # not infer a second activation from the restored position metadata.
    runtime2 = _runtime(tmp_path / "paper")
    restored = runtime2.repository.get(position.position_id)
    assert restored is not None
    assert restored.status is PositionStatus.HOLD
    observer2 = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=True,
    )
    restart_result = observer2.observe_cycle(
        repository=runtime2.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T09:02:00+00:00",
    )
    assert restart_result["events_recorded"] == 0
    assert len(observer2.ledger.timeline(position_id=position.position_id)) == 2

    closed = runtime2.facade.close_position(restored.position_id, 99.2)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    close_result = observer2.observe_cycle(
        repository=runtime2.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T09:05:00+00:00",
    )
    assert close_result["events_recorded"] == 1
    timeline = observer2.ledger.timeline(position_id=position.position_id)
    assert [row["event_type"] for row in timeline] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
        "POSITION_CLOSED",
    ]
    assert timeline[-1]["context"]["realized_pnl"] == pytest.approx(
        closed.realized_pnl
    )


def test_observer_reconciles_restored_hold_without_inventing_activation_history(tmp_path):
    runtime = _runtime(tmp_path / "paper")
    runtime.update_market("BTCUSDT", **_market(100.0))
    opened = runtime.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None
    position = runtime.repository.get(opened.position_id)
    assert position is not None

    position.status = PositionStatus.HOLD
    position.hold_reason = "BTC_RECOVERY_OVERLAY"
    position.stop_loss = 98.8
    position.metadata["paper_risk_overlay"] = "BTC_RECOVERY"
    position.metadata["btc_recovery_emergency_stop"] = 98.8
    runtime.repository.update(position)

    store = MemoryEvidenceStore()
    observer = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=True,
    )
    result = observer.observe_cycle(
        repository=runtime.repository,
        score_by_symbol={},
        btc_crashing=False,
        observed_at="2026-12-24T09:03:00+00:00",
    )

    assert result["events_recorded"] == 1
    event = observer.ledger.timeline(position_id=position.position_id)[0]
    assert event["event_type"] == "OVERLAY_ACTIVE_RECONCILED"
    assert event["event_at_utc"] == "2026-12-24T09:03:00+00:00"
    assert event["context"]["position_status_after"] == "HOLD"
    assert "stop_loss_before" not in event["context"]


def test_incomplete_score_does_not_revoke_previously_confirmed_eligibility(tmp_path):
    runtime = _runtime(tmp_path / "paper")
    runtime.update_market("BTCUSDT", **_market(100.0))
    opened = runtime.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None
    runtime.update_market("BTCUSDT", **_market(99.0))

    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    observer = PaperBtcRecoveryRuntimeObserver(ledger, enabled=True)
    observer.observe_cycle(
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T09:00:00+00:00",
    )
    incomplete = observer.observe_cycle(
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score(rsi5m=None)},
        btc_crashing=True,
        observed_at="2026-12-24T09:01:00+00:00",
    )

    assert incomplete["results"][0]["status"] == "DATA_INCOMPLETE"
    assert ledger.phase(opened.position_id) == "ELIGIBLE"
    assert [row["event_type"] for row in ledger.timeline()] == [
        "ELIGIBILITY_CONFIRMED"
    ]


def test_activation_observer_preserves_all_supported_pre_hold_statuses():
    from core.paper_btc_recovery_events import build_btc_recovery_event

    for status in ("OPEN", "PARTIALLY_CLOSED", "REVIEW_REQUIRED"):
        event = build_btc_recovery_event(
            position_id=f"btc-{status.lower()}",
            event_type="OVERLAY_ACTIVATED",
            event_at="2026-12-24T09:00:00+00:00",
            context={
                "eligible": True,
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
                "position_status_before": status,
                "position_status_after": "HOLD",
                "hold_reason": "BTC_RECOVERY_OVERLAY",
            },
        )
        assert event["event_type"] == "OVERLAY_ACTIVATED"


def test_non_btc_position_is_skipped_before_btc_snapshot_validation():
    store = MemoryEvidenceStore()
    observer = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=True,
    )

    class MalformedUnrelatedPosition:
        symbol = "ETHUSDT"
        # Deliberately omit every BTC-specific position field.

    class Repository:
        def get_all(self):
            return [MalformedUnrelatedPosition()]

    result = observer.observe_cycle(
        repository=Repository(),
        score_by_symbol={},
        btc_crashing=False,
        observed_at="2026-12-24T09:06:00+00:00",
    )

    assert result == {
        "status": "OK",
        "observed_positions": 0,
        "events_recorded": 0,
        "results": [],
    }
    assert store.read_calls == 0
    assert store.append_calls == 0


@pytest.mark.parametrize("inconsistency", ["emergency_stop", "hold_reason"])
def test_inconsistent_recovery_hold_marker_is_a_state_conflict(
    tmp_path,
    inconsistency,
):
    runtime = _runtime(tmp_path / "paper")
    runtime.update_market("BTCUSDT", **_market(100.0))
    opened = runtime.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None
    position = runtime.repository.get(opened.position_id)
    assert position is not None

    position.status = PositionStatus.HOLD
    position.hold_reason = "BTC_RECOVERY_OVERLAY"
    position.metadata["paper_risk_overlay"] = "BTC_RECOVERY"
    position.metadata["btc_recovery_emergency_stop"] = 98.8
    position.stop_loss = 98.8
    if inconsistency == "emergency_stop":
        position.metadata["btc_recovery_emergency_stop"] = 98.7
    else:
        position.hold_reason = "OTHER_HOLD_REASON"
    runtime.repository.update(position)

    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    observer = PaperBtcRecoveryRuntimeObserver(ledger, enabled=True)
    result = observer.observe_cycle(
        repository=runtime.repository,
        score_by_symbol={},
        btc_crashing=False,
        observed_at="2026-12-24T09:07:00+00:00",
    )

    assert result["events_recorded"] == 0
    assert result["results"] == [{
        "status": "STATE_CONFLICT",
        "position_id": position.position_id,
        "phase": None,
        "reason": "RECOVERY_HOLD_MARKER_INCONSISTENT",
    }]
    assert ledger.timeline(position_id=position.position_id) == []
    assert store.append_calls == 0


def test_multiple_btc_positions_keep_independent_lifecycles_across_restart(tmp_path):
    repository_path = tmp_path / "positions.json"
    repository1 = PositionRepository(str(repository_path))
    first = Position(
        position_id="btc-paper-position-a",
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        status=PositionStatus.OPEN,
        quantity=0.01,
        entry_price=100.0,
        current_price=99.0,
        stop_loss=99.5,
        take_profit=None,
    )
    second = Position(
        position_id="btc-paper-position-b",
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        status=PositionStatus.OPEN,
        quantity=0.02,
        entry_price=100.0,
        current_price=99.0,
        stop_loss=99.5,
        take_profit=None,
    )
    repository1.add(first)
    repository1.add(second)

    store = MemoryEvidenceStore()
    ledger1 = PaperBtcRecoveryEventLedger(store)
    observer1 = PaperBtcRecoveryRuntimeObserver(ledger1, enabled=True)

    first_cycle = observer1.observe_cycle(
        repository=repository1,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:20:00+00:00",
    )
    assert first_cycle["events_recorded"] == 2
    assert ledger1.phase(first.position_id) == "ELIGIBLE"
    assert ledger1.phase(second.position_id) == "ELIGIBLE"
    assert [event["event_sequence"] for event in ledger1.timeline()] == [1, 2]

    # Only position A receives the existing BTC Recovery HOLD marker.
    held = repository1.get(first.position_id)
    assert held is not None
    held.metadata["initial_stop_loss"] = held.stop_loss
    held.stop_loss = btc_recovery_stop(held.entry_price)
    held.status = PositionStatus.HOLD
    held.entered_hold_at = 1_798_192_200.0
    held.hold_reason = "BTC_RECOVERY_OVERLAY"
    held.metadata["paper_risk_overlay"] = "BTC_RECOVERY"
    held.metadata["btc_recovery_emergency_stop"] = held.stop_loss
    repository1.update(held)

    second_cycle = observer1.observe_cycle(
        repository=repository1,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:21:00+00:00",
    )
    assert second_cycle["events_recorded"] == 1
    assert ledger1.phase(first.position_id) == "OVERLAY_ACTIVE"
    assert ledger1.phase(second.position_id) == "ELIGIBLE"
    assert [
        event["event_type"]
        for event in ledger1.timeline(position_id=first.position_id)
    ] == ["ELIGIBILITY_CONFIRMED", "OVERLAY_ACTIVATED"]
    assert [
        event["event_type"]
        for event in ledger1.timeline(position_id=second.position_id)
    ] == ["ELIGIBILITY_CONFIRMED"]

    # Repeated polling must not add events to either position.
    repeated = observer1.observe_cycle(
        repository=repository1,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:21:30+00:00",
    )
    assert repeated["events_recorded"] == 0
    assert len(ledger1.timeline()) == 3

    # Both the Paper repository and event ledger are reconstructed independently.
    repository2 = PositionRepository(str(repository_path))
    ledger2 = PaperBtcRecoveryEventLedger(store)
    observer2 = PaperBtcRecoveryRuntimeObserver(ledger2, enabled=True)
    restored = observer2.observe_cycle(
        repository=repository2,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:22:00+00:00",
    )
    assert restored["events_recorded"] == 0
    assert ledger2.phase(first.position_id) == "OVERLAY_ACTIVE"
    assert ledger2.phase(second.position_id) == "ELIGIBLE"
    assert [event["event_sequence"] for event in ledger2.timeline()] == [1, 2, 3]

    # Close both independent positions. Their terminal events must retain the
    # global sequence while each position's own lifecycle remains valid.
    closed_first = repository2.get(first.position_id)
    closed_second = repository2.get(second.position_id)
    assert closed_first is not None and closed_second is not None
    closed_first.status = PositionStatus.CLOSED
    closed_first.realized_pnl = -0.20
    closed_first.close_reason = PositionCloseReason.RECOVERY_FAILED
    closed_first.closed_at = 1_798_192_260.0
    closed_first.exit_metadata["exit_price"] = 99.0
    repository2.update(closed_first)

    closed_second.status = PositionStatus.CLOSED
    closed_second.realized_pnl = 0.15
    closed_second.close_reason = PositionCloseReason.TAKE_PROFIT
    closed_second.closed_at = 1_798_192_261.0
    closed_second.exit_metadata["exit_price"] = 100.3
    repository2.update(closed_second)

    close_cycle = observer2.observe_cycle(
        repository=repository2,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:23:00+00:00",
    )
    assert close_cycle["events_recorded"] == 2
    assert ledger2.phase(first.position_id) == "CLOSED"
    assert ledger2.phase(second.position_id) == "CLOSED"
    assert [event["event_sequence"] for event in ledger2.timeline()] == [
        1, 2, 3, 4, 5
    ]
    assert [
        event["event_type"]
        for event in ledger2.timeline(position_id=first.position_id)
    ] == ["ELIGIBILITY_CONFIRMED", "OVERLAY_ACTIVATED", "POSITION_CLOSED"]
    assert [
        event["event_type"]
        for event in ledger2.timeline(position_id=second.position_id)
    ] == ["ELIGIBILITY_CONFIRMED", "POSITION_CLOSED"]
    closed_events = {
        event["position_id"]: event
        for event in ledger2.timeline()
        if event["event_type"] == "POSITION_CLOSED"
    }
    assert closed_events[first.position_id]["context"]["realized_pnl"] == pytest.approx(-0.20)
    assert closed_events[second.position_id]["context"]["realized_pnl"] == pytest.approx(0.15)

    final_repeat = observer2.observe_cycle(
        repository=repository2,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:24:00+00:00",
    )
    assert final_repeat["events_recorded"] == 0
    assert len(ledger2.timeline()) == 5
