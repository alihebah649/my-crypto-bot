from __future__ import annotations

from trade_manager.part6_risk import MarketContext, PortfolioSnapshot, RiskConfig, RiskController, RiskDecision


def _account(daily_pnl: float) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        account_balance=1000.0, account_equity=1000.0, used_margin=0.0,
        free_margin=1000.0, floating_pnl=0.0, daily_pnl=daily_pnl,
        weekly_pnl=daily_pnl, monthly_pnl=daily_pnl, open_positions=0,
    )


def _market() -> MarketContext:
    return MarketContext(symbol="BTCUSDT", last_price=100.0, bid=99.99, ask=100.01,
                         spread_percent=0.02, atr=2.0, volume=1_000_000.0,
                         volatility=0.02, timestamp=1.0)


def test_sub_limit_realized_loss_does_not_lock():
    config = RiskConfig()
    controller = RiskController(config)
    controller.loss_tracker.update(daily_pnl=-10.0, weekly_pnl=-10.0, monthly_pnl=-10.0)
    result = controller.evaluate(account=_account(-10.0), symbol="BTCUSDT", signal="SWING", market=_market())
    assert result.decision is RiskDecision.APPROVED
    assert controller.lock_manager.is_locked() is False


def test_daily_limit_breach_locks():
    config = RiskConfig()
    controller = RiskController(config)
    controller.loss_tracker.update(daily_pnl=-50.0, weekly_pnl=-50.0, monthly_pnl=-50.0)
    result = controller.evaluate(account=_account(-50.0), symbol="BTCUSDT", signal="SWING", market=_market())
    assert result.decision is RiskDecision.REJECTED
    assert result.reject_reason.name == "DAILY_LOSS_LIMIT"
    assert controller.lock_manager.is_locked() is True

import math
import pytest
from trade_manager.part6_risk import RiskRejectReason


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("daily_pnl", float("nan")),
        ("weekly_pnl", float("inf")),
        ("monthly_pnl", float("-inf")),
    ],
)
def test_non_finite_period_loss_snapshot_blocks_new_entries(field, invalid_value):
    controller = RiskController(RiskConfig())
    controller.loss_tracker.update(**{field: invalid_value})

    result = controller.evaluate(
        account=_account(-10.0),
        symbol="BTCUSDT",
        signal="SWING",
        market=_market(),
    )

    assert result.decision is RiskDecision.REJECTED
    assert result.reject_reason is RiskRejectReason.INVALID_RISK_DATA
    assert result.metadata["reason"] == "NON_FINITE_LOSS_SNAPSHOT"
    assert result.metadata["invalid_fields"] == [field]

from datetime import datetime, timezone
from types import SimpleNamespace
from trade_manager.part6_risk import LossTracker
from trade_manager.shadow_integration import _PaperLossPeriodLedger
from trade_manager.models import PositionStatus


def _closed_pnl(value: float, closed_at: datetime):
    return SimpleNamespace(
        status=PositionStatus.CLOSED,
        realized_pnl=value,
        closed_at=closed_at.timestamp(),
        opened_at=closed_at.timestamp(),
    )


def test_runtime_loss_ledger_uses_aden_midnight_for_daily_and_monthly_periods():
    tracker = LossTracker()
    ledger = _PaperLossPeriodLedger(tracker)
    current = datetime(2026, 8, 31, 21, 30, tzinfo=timezone.utc)
    after_aden_midnight = datetime(2026, 8, 31, 21, 10, tzinfo=timezone.utc)
    before_aden_midnight = datetime(2026, 8, 31, 20, 50, tzinfo=timezone.utc)

    ledger.sync(
        [
            _closed_pnl(-15.0, after_aden_midnight),
            _closed_pnl(-7.0, before_aden_midnight),
        ],
        now=current,
    )

    snapshot = tracker.snapshot()
    assert snapshot.daily_pnl == -15.0
    assert snapshot.monthly_pnl == -15.0


def test_runtime_loss_ledger_uses_aden_monday_for_weekly_periods():
    tracker = LossTracker()
    ledger = _PaperLossPeriodLedger(tracker)
    current = datetime(2026, 9, 6, 21, 30, tzinfo=timezone.utc)
    after_aden_week_boundary = datetime(2026, 9, 6, 21, 10, tzinfo=timezone.utc)
    before_aden_week_boundary = datetime(2026, 9, 6, 20, 50, tzinfo=timezone.utc)

    ledger.sync(
        [
            _closed_pnl(-15.0, after_aden_week_boundary),
            _closed_pnl(-7.0, before_aden_week_boundary),
        ],
        now=current,
    )

    assert tracker.snapshot().weekly_pnl == -15.0

