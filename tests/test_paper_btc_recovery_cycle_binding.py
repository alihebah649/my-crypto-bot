from __future__ import annotations

from copy import deepcopy

import pytest

from core.paper_btc_recovery_cycle_binding import PaperBtcRecoveryCycleBinding
from core.paper_btc_recovery_events import PaperBtcRecoveryEventLedger
from core.paper_btc_recovery_runtime_observer import PaperBtcRecoveryRuntimeObserver
from trade_manager.shadow_integration import ShadowTradeManagerRuntime


class MemoryEvidenceStore:
    def __init__(self):
        self.rows = []
        self.read_calls = 0
        self.append_calls = 0
        self.last_error = None

    def read_all(self):
        self.read_calls += 1
        self.last_error = None
        return deepcopy(self.rows)

    def append(self, record):
        self.append_calls += 1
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
