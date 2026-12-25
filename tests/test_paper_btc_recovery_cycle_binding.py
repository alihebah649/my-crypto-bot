from __future__ import annotations

import ast
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import json
import time

import pytest

from core.paper_btc_recovery_cycle_binding import PaperBtcRecoveryCycleBinding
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
from trade_manager.models import PositionStatus
from trade_manager.shadow_integration import ShadowTradeManagerRuntime


class MemoryEvidenceStore:
    def __init__(self):
        self.rows = []
        self.read_calls = 0
        self.append_calls = 0
        self.last_error = None
        self.fail_append = False

    def read_all(self):
        self.read_calls += 1
        self.last_error = None
        return deepcopy(self.rows)

    def append(self, record):
        self.append_calls += 1
        if self.fail_append:
            raise OSError("simulated evidence store outage")
        if any(
            row.get("capture_id") == record.get("capture_id")
            for row in self.rows
        ):
            self.last_error = None
            return False
        self.rows.append(deepcopy(dict(record)))
        self.last_error = None
        return True


class ForbiddenRepository:
    def get_all(self):
        raise AssertionError("disabled cycle binding must not read positions")


def _score():
    return {
        "symbol": "BTCUSDT",
        "swing_signal": "BUY",
        "swing_score": 88.0,
        "rsi5m": 42.0,
        "swing_reasons": ["EMA100_TREND"],
        "mtf_aligned_bullish": True,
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




def _production_paper_exit_protection(runtime):
    """Execute the exact deployed protection function with local dependencies.

    Do not import shadow_main.py: its module body starts the hosted Paper
    application. Extract only the function's AST and inject local objects.
    """
    source_path = Path(__file__).resolve().parents[1] / "shadow_main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    function_node = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_apply_paper_exit_protection"
    )
    module = ast.Module(body=[function_node], type_ignores=[])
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
            latest_scores={"BTCUSDT": _score()},
            market_state={},
            logger=SimpleNamespace(info=lambda *args, **kwargs: None),
        ),
        "json": json,
        "time": time,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["_apply_paper_exit_protection"]


def test_default_binding_does_not_read_repository_or_evidence():
    store = MemoryEvidenceStore()
    observer = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=True,
    )
    binding = PaperBtcRecoveryCycleBinding(observer)

    result = binding.observe_after_exit_protection(
        repository=ForbiddenRepository(),
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:00:00+00:00",
    )

    assert result == {
        "status": "DISABLED",
        "reason": "CYCLE_BINDING_DISABLED",
        "observed_positions": 0,
        "events_recorded": 0,
        "results": [],
    }
    assert store.read_calls == 0
    assert store.append_calls == 0


def test_enabled_binding_still_respects_observers_independent_disabled_gate():
    store = MemoryEvidenceStore()
    observer = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=False,
    )
    binding = PaperBtcRecoveryCycleBinding(observer, enabled=True)

    result = binding.observe_after_exit_protection(
        repository=ForbiddenRepository(),
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:01:00+00:00",
    )

    assert result["status"] == "DISABLED"
    assert result["events_recorded"] == 0
    assert store.read_calls == 0
    assert store.append_calls == 0



def test_composed_binding_runs_existing_callbacks_while_observation_is_disabled():
    store = MemoryEvidenceStore()
    observer = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=True,
    )
    binding = PaperBtcRecoveryCycleBinding(observer, enabled=False)
    calls = []

    result = binding.protect_then_observe_then_continue_exit_watchdog(
        exit_protection=lambda: calls.append("protection") or "PROTECTION_RAN",
        exit_watchdog=lambda: calls.append("watchdog") or "WATCHDOG_RAN",
        repository=ForbiddenRepository(),
        score_by_symbol={},
        btc_crashing=False,
        observed_at="2026-12-24T10:35:00+00:00",
    )

    assert calls == ["protection", "watchdog"]
    assert result["exit_protection_result"] == "PROTECTION_RAN"
    assert result["observation"]["status"] == "DISABLED"
    assert result["exit_watchdog_result"] == "WATCHDOG_RAN"
    assert store.read_calls == 0
    assert store.append_calls == 0


def test_binding_requires_injected_observer_before_enablement():
    with pytest.raises(ValueError, match="observer must be injected"):
        PaperBtcRecoveryCycleBinding(enabled=True)


def test_enabled_binding_delegates_post_overlay_snapshot_to_observer(tmp_path):
    runtime = _runtime(tmp_path / "paper")
    runtime.update_market("BTCUSDT", **_market(100.0))
    opened = runtime.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None
    runtime.update_market("BTCUSDT", **_market(99.0))

    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    observer = PaperBtcRecoveryRuntimeObserver(ledger, enabled=True)
    binding = PaperBtcRecoveryCycleBinding(observer, enabled=True)
    before = runtime.repository.get(opened.position_id)
    assert before is not None
    before_state = (
        before.status,
        before.current_price,
        before.stop_loss,
        before.quantity,
        before.realized_pnl,
    )

    result = binding.observe_after_exit_protection(
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:02:00+00:00",
    )

    assert result["status"] == "OK"
    assert result["observed_positions"] == 1
    assert result["events_recorded"] == 1
    assert ledger.phase(opened.position_id) == "ELIGIBLE"
    assert ledger.timeline(position_id=opened.position_id)[0]["event_type"] == (
        "ELIGIBILITY_CONFIRMED"
    )

    after = runtime.repository.get(opened.position_id)
    assert after is not None
    after_state = (
        after.status,
        after.current_price,
        after.stop_loss,
        after.quantity,
        after.realized_pnl,
    )
    assert after_state == before_state


@pytest.mark.parametrize("value", [None, 0, 1, "true"])
def test_binding_rejects_non_boolean_enablement(value):
    with pytest.raises(ValueError, match="enabled must be boolean"):
        PaperBtcRecoveryCycleBinding(enabled=value)


def _position_state(position):
    return (
        position.status,
        position.current_price,
        position.stop_loss,
        position.quantity,
        position.realized_pnl,
        position.hold_reason,
        deepcopy(position.metadata),
    )


def test_binding_observes_full_btc_recovery_lifecycle_across_restart(tmp_path):
    # Local Paper runtime and its real PositionRepository; the overlay mutation
    # below reproduces the existing shadow_main.py state update in the test
    # harness. The observer/binding itself is never allowed to make that update.
    runtime1 = _runtime(tmp_path / "paper")
    runtime1.update_market("BTCUSDT", **_market(100.0))
    opened = runtime1.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None
    runtime1.update_market("BTCUSDT", **_market(99.0))

    store = MemoryEvidenceStore()
    ledger1 = PaperBtcRecoveryEventLedger(store)
    observer1 = PaperBtcRecoveryRuntimeObserver(ledger1, enabled=True)
    binding1 = PaperBtcRecoveryCycleBinding(observer1, enabled=True)

    eligible = binding1.observe_after_exit_protection(
        repository=runtime1.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:10:00+00:00",
    )
    assert eligible["events_recorded"] == 1
    assert ledger1.phase(opened.position_id) == "ELIGIBLE"

    position = runtime1.repository.get(opened.position_id)
    assert position is not None
    original_stop = float(position.stop_loss)
    emergency_stop = btc_recovery_stop(position.entry_price)

    # Reproduce the already-existing MAIN overlay mutation explicitly in the
    # harness; it is not part of the new binding or observer.
    position.metadata["initial_stop_loss"] = original_stop
    position.stop_loss = emergency_stop
    position.status = PositionStatus.HOLD
    position.entered_hold_at = 1_798_192_200.0
    position.hold_reason = "BTC_RECOVERY_OVERLAY"
    position.metadata["paper_risk_overlay"] = "BTC_RECOVERY"
    position.metadata["btc_recovery_emergency_stop"] = emergency_stop
    runtime1.repository.update(position)

    before_observe = runtime1.repository.get(opened.position_id)
    assert before_observe is not None
    hold_state_before = _position_state(before_observe)
    watchdog_calls = []

    hold_cycle = binding1.observe_then_continue_exit_watchdog(
        repository=runtime1.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:11:00+00:00",
        exit_watchdog=lambda: watchdog_calls.append("hold") or "WATCHDOG_HOLD",
    )
    assert hold_cycle["observation"]["events_recorded"] == 1
    assert hold_cycle["exit_watchdog_result"] == "WATCHDOG_HOLD"
    assert watchdog_calls == ["hold"]
    activation = ledger1.timeline(position_id=opened.position_id)[-1]
    assert activation["event_type"] == "OVERLAY_ACTIVATED"
    assert activation["context"]["stop_loss_before"] == pytest.approx(original_stop)
    assert activation["context"]["stop_loss_after"] == pytest.approx(emergency_stop)
    after_observe = runtime1.repository.get(opened.position_id)
    assert after_observe is not None
    assert _position_state(after_observe) == hold_state_before

    # Restore the actual local Paper runtime and a fresh observer/ledger object.
    runtime2 = _runtime(tmp_path / "paper")
    restored = runtime2.repository.get(opened.position_id)
    assert restored is not None
    assert restored.status is PositionStatus.HOLD
    ledger2 = PaperBtcRecoveryEventLedger(store)
    observer2 = PaperBtcRecoveryRuntimeObserver(ledger2, enabled=True)
    binding2 = PaperBtcRecoveryCycleBinding(observer2, enabled=True)

    reconciled = binding2.observe_after_exit_protection(
        repository=runtime2.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:12:00+00:00",
    )
    assert reconciled["events_recorded"] == 0
    assert [row["event_type"] for row in ledger2.timeline(position_id=opened.position_id)] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
    ]

    closed = runtime2.facade.close_position(restored.position_id, 99.2)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    close_cycle = binding2.observe_then_continue_exit_watchdog(
        repository=runtime2.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:13:00+00:00",
        exit_watchdog=lambda: "WATCHDOG_CLOSED",
    )
    assert close_cycle["observation"]["events_recorded"] == 1
    assert close_cycle["exit_watchdog_result"] == "WATCHDOG_CLOSED"
    timeline = ledger2.timeline(position_id=opened.position_id)
    assert [row["event_type"] for row in timeline] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
        "POSITION_CLOSED",
    ]
    assert timeline[-1]["context"]["realized_pnl"] == pytest.approx(
        closed.realized_pnl
    )


def test_evidence_store_failure_does_not_block_original_exit_watchdog(tmp_path):
    runtime = _runtime(tmp_path / "paper")
    runtime.update_market("BTCUSDT", **_market(100.0))
    opened = runtime.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None
    runtime.update_market("BTCUSDT", **_market(99.0))

    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    observer = PaperBtcRecoveryRuntimeObserver(ledger, enabled=True)
    binding = PaperBtcRecoveryCycleBinding(observer, enabled=True)
    store.fail_append = True

    before = runtime.repository.get(opened.position_id)
    assert before is not None
    state_before = _position_state(before)
    watchdog_calls = []

    result = binding.observe_then_continue_exit_watchdog(
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:14:00+00:00",
        exit_watchdog=lambda: watchdog_calls.append("called") or "ORIGINAL_WATCHDOG_RAN",
    )

    assert result["observation"]["status"] == "OBSERVER_ERROR"
    assert result["observation"]["reason"] == "BTC_RECOVERY_OBSERVATION_FAILED"
    assert result["observation"]["error_type"] == "RuntimeError"
    assert result["exit_watchdog_result"] == "ORIGINAL_WATCHDOG_RAN"
    assert watchdog_calls == ["called"]

    after = runtime.repository.get(opened.position_id)
    assert after is not None
    assert _position_state(after) == state_before
    assert ledger.phase(opened.position_id) is None




def test_protection_observer_watchdog_order_survives_evidence_outage_and_recovers(tmp_path):
    runtime = _runtime(tmp_path / "paper")
    runtime.update_market("BTCUSDT", **_market(100.0))
    opened = runtime.open_position("BTCUSDT", 100.0, 99.5, "SWING")
    assert opened is not None

    store = MemoryEvidenceStore()
    ledger = PaperBtcRecoveryEventLedger(store)
    observer = PaperBtcRecoveryRuntimeObserver(ledger, enabled=True)
    binding = PaperBtcRecoveryCycleBinding(observer, enabled=True)
    apply_protection = _production_paper_exit_protection(runtime)

    order = []

    # Cycle 1: the new composition entrypoint must run the actual protection
    # function before it observes eligibility and enters the original watchdog.
    runtime.update_market("BTCUSDT", **_market(99.6))

    def first_watchdog():
        order.append("watchdog_after_eligibility")
        current = runtime.repository.get(opened.position_id)
        assert current is not None
        assert current.status is PositionStatus.OPEN
        assert current.stop_loss == pytest.approx(99.5)
        assert ledger.phase(opened.position_id) == "ELIGIBLE"
        assert ledger.timeline(position_id=opened.position_id)[-1]["event_type"] == (
            "ELIGIBILITY_CONFIRMED"
        )
        return "WATCHDOG_AFTER_ELIGIBILITY"

    first_cycle = binding.protect_then_observe_then_continue_exit_watchdog(
        exit_protection=apply_protection,
        exit_watchdog=first_watchdog,
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:30:00+00:00",
    )
    assert first_cycle["observation"]["events_recorded"] == 1
    assert first_cycle["exit_watchdog_result"] == "WATCHDOG_AFTER_ELIGIBILITY"
    assert order == ["watchdog_after_eligibility"]

    # Cycle 2: production protection applies HOLD before observation. The
    # evidence append then fails, but the original watchdog still runs against
    # the already-protected Paper position and account state.
    runtime.update_market("BTCUSDT", **_market(99.0))
    expected_emergency_stop = btc_recovery_stop(opened.entry_price)
    account_before_cycle = runtime.execution_adapter.export_snapshot()
    store.fail_append = True
    held_state_seen_by_watchdog = []

    def watchdog_after_failed_observation():
        order.append("watchdog_after_observer_error")
        current = runtime.repository.get(opened.position_id)
        assert current is not None
        assert current.status is PositionStatus.HOLD
        assert current.hold_reason == "BTC_RECOVERY_OVERLAY"
        assert current.stop_loss == pytest.approx(expected_emergency_stop)
        state = _position_state(current)
        held_state_seen_by_watchdog.append(state)
        assert runtime.execution_adapter.export_snapshot() == account_before_cycle
        # Failed evidence must not be treated as a committed activation.
        assert ledger.phase(opened.position_id) == "ELIGIBLE"
        return "WATCHDOG_AFTER_OBSERVER_ERROR"

    failed_cycle = binding.protect_then_observe_then_continue_exit_watchdog(
        exit_protection=apply_protection,
        exit_watchdog=watchdog_after_failed_observation,
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:31:00+00:00",
    )
    assert failed_cycle["observation"]["status"] == "OBSERVER_ERROR"
    assert failed_cycle["observation"]["error_type"] == "RuntimeError"
    assert failed_cycle["exit_watchdog_result"] == "WATCHDOG_AFTER_OBSERVER_ERROR"
    assert order[-1] == "watchdog_after_observer_error"
    current_after_failed_cycle = runtime.repository.get(opened.position_id)
    assert current_after_failed_cycle is not None
    assert _position_state(current_after_failed_cycle) == held_state_seen_by_watchdog[0]
    assert runtime.execution_adapter.export_snapshot() == account_before_cycle

    # Cycle 3: restore storage. Protection still executes first; then the same
    # observer reloads durable history and commits activation before watchdog.
    store.fail_append = False

    def watchdog_after_recovered_activation():
        order.append("watchdog_after_activation")
        assert ledger.phase(opened.position_id) == "OVERLAY_ACTIVE"
        activation = ledger.timeline(position_id=opened.position_id)[-1]
        assert activation["event_type"] == "OVERLAY_ACTIVATED"
        assert activation["context"]["stop_loss_before"] == pytest.approx(99.5)
        assert activation["context"]["stop_loss_after"] == pytest.approx(
            expected_emergency_stop
        )
        current = runtime.repository.get(opened.position_id)
        assert current is not None
        assert current.status is PositionStatus.HOLD
        return "WATCHDOG_AFTER_ACTIVATION"

    recovered_cycle = binding.protect_then_observe_then_continue_exit_watchdog(
        exit_protection=apply_protection,
        exit_watchdog=watchdog_after_recovered_activation,
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:32:00+00:00",
    )
    assert recovered_cycle["observation"]["status"] == "OK"
    assert recovered_cycle["observation"]["events_recorded"] == 1
    assert recovered_cycle["exit_watchdog_result"] == "WATCHDOG_AFTER_ACTIVATION"
    assert order[-1] == "watchdog_after_activation"

    # Cycle 4: the protection function runs first (and ignores CLOSED rows),
    # then the close event is recorded before the original watchdog is entered.
    closed = runtime.facade.close_position(opened.position_id, 99.2)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED

    def watchdog_after_close():
        order.append("watchdog_after_close")
        assert ledger.phase(opened.position_id) == "CLOSED"
        assert ledger.timeline(position_id=opened.position_id)[-1]["event_type"] == (
            "POSITION_CLOSED"
        )
        return "WATCHDOG_AFTER_CLOSE"

    close_cycle = binding.protect_then_observe_then_continue_exit_watchdog(
        exit_protection=apply_protection,
        exit_watchdog=watchdog_after_close,
        repository=runtime.repository,
        score_by_symbol={"BTCUSDT": _score()},
        btc_crashing=False,
        observed_at="2026-12-24T10:33:00+00:00",
    )
    assert close_cycle["observation"]["events_recorded"] == 1
    assert close_cycle["exit_watchdog_result"] == "WATCHDOG_AFTER_CLOSE"
    assert order == [
        "watchdog_after_eligibility",
        "watchdog_after_observer_error",
        "watchdog_after_activation",
        "watchdog_after_close",
    ]
    assert [row["event_type"] for row in ledger.timeline(position_id=opened.position_id)] == [
        "ELIGIBILITY_CONFIRMED",
        "OVERLAY_ACTIVATED",
        "POSITION_CLOSED",
    ]


def test_protection_exception_prevents_observation_and_watchdog():
    store = MemoryEvidenceStore()
    observer = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=True,
    )
    binding = PaperBtcRecoveryCycleBinding(observer, enabled=True)
    calls = []

    def failing_protection():
        calls.append("protection")
        raise RuntimeError("original Paper protection failure")

    def forbidden_watchdog():
        calls.append("watchdog")
        return "SHOULD_NOT_RUN"

    with pytest.raises(RuntimeError, match="original Paper protection failure"):
        binding.protect_then_observe_then_continue_exit_watchdog(
            exit_protection=failing_protection,
            exit_watchdog=forbidden_watchdog,
            repository=ForbiddenRepository(),
            score_by_symbol={},
            btc_crashing=False,
            observed_at="2026-12-24T10:34:00+00:00",
        )

    assert calls == ["protection"]
    assert store.read_calls == 0
    assert store.append_calls == 0

def test_exit_watchdog_exception_is_not_swallowed_by_observation_binding():
    store = MemoryEvidenceStore()
    observer = PaperBtcRecoveryRuntimeObserver(
        PaperBtcRecoveryEventLedger(store),
        enabled=False,
    )
    binding = PaperBtcRecoveryCycleBinding(observer, enabled=True)

    def failing_watchdog():
        raise RuntimeError("original exit watchdog failure")

    with pytest.raises(RuntimeError, match="original exit watchdog failure"):
        binding.observe_then_continue_exit_watchdog(
            repository=ForbiddenRepository(),
            score_by_symbol={},
            btc_crashing=False,
            observed_at="2026-12-24T10:15:00+00:00",
            exit_watchdog=failing_watchdog,
        )
