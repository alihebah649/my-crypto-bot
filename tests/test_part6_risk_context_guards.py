from __future__ import annotations

from dataclasses import replace

import pytest

from trade_manager.part6_risk import (
    MarketContext,
    MarketRiskConfig,
    PortfolioSnapshot,
    RiskConfig,
    RiskController,
    RiskDecision,
    RiskRejectReason,
)


def _valid_context():
    account = PortfolioSnapshot(
        account_balance=1_000.0,
        account_equity=1_000.0,
        used_margin=0.0,
        free_margin=1_000.0,
        floating_pnl=0.0,
        daily_pnl=0.0,
        weekly_pnl=0.0,
        monthly_pnl=0.0,
        open_positions=0,
    )
    market = MarketContext(
        symbol="BTCUSDT",
        last_price=100.0,
        bid=99.9,
        ask=100.1,
        spread_percent=0.2,
        atr=1.0,
        volume=1_000_000.0,
        volatility=0.01,
        timestamp=1_700_000_000.0,
    )
    return account, market


@pytest.mark.parametrize(
    ("target", "field", "bad_value"),
    [
        ("account", "account_equity", float("inf")),
        ("account", "free_margin", float("nan")),
        ("account", "used_margin", float("-inf")),
        ("market", "last_price", float("nan")),
        ("market", "spread_percent", float("nan")),
        ("market", "volume", float("inf")),
        ("market", "atr", float("nan")),
        ("market", "bid", float("inf")),
    ],
)
def test_part6_risk_controller_rejects_non_finite_context(target, field, bad_value):
    account, market = _valid_context()
    if target == "account":
        account = replace(account, **{field: bad_value})
    else:
        market = replace(market, **{field: bad_value})

    result = RiskController().evaluate(
        account=account,
        symbol="BTCUSDT",
        signal="SCALP",
        market=market,
        correlation_score=0.0,
    )

    assert result.decision is RiskDecision.REJECTED
    assert result.reject_reason is RiskRejectReason.INVALID_RISK_DATA
    assert result.metadata["reason"] == "INVALID_ACCOUNT_OR_MARKET_CONTEXT"


@pytest.mark.parametrize(
    ("correlation_score", "bad_spread", "bad_bid", "bad_ask"),
    [
        (float("nan"), 0.2, 99.9, 100.1),
        (0.0, -0.1, 99.9, 100.1),
        (0.0, 0.2, 101.0, 100.0),
        (1.5, 0.2, 99.9, 100.1),
    ],
)
def test_part6_risk_controller_rejects_invalid_market_relationships(
    correlation_score, bad_spread, bad_bid, bad_ask
):
    account, market = _valid_context()
    market = replace(
        market,
        spread_percent=bad_spread,
        bid=bad_bid,
        ask=bad_ask,
    )

    result = RiskController().evaluate(
        account=account,
        symbol="BTCUSDT",
        signal="SCALP",
        market=market,
        correlation_score=correlation_score,
    )

    assert result.decision is RiskDecision.REJECTED
    assert result.reject_reason is RiskRejectReason.INVALID_RISK_DATA


def test_part6_risk_controller_rejects_non_finite_risk_configuration():
    config = RiskConfig(
        market=MarketRiskConfig(
            maximum_spread_percent=float("nan"),
            maximum_slippage_percent=0.2,
            minimum_volume_usdt=500_000.0,
        )
    )
    account, market = _valid_context()

    result = RiskController(config=config).evaluate(
        account=account,
        symbol="BTCUSDT",
        signal="SCALP",
        market=market,
        correlation_score=0.0,
    )

    assert result.decision is RiskDecision.REJECTED
    assert result.reject_reason is RiskRejectReason.INVALID_RISK_DATA
    assert result.metadata["reason"] == "INVALID_RISK_CONFIGURATION"


def test_part6_risk_controller_preserves_approval_for_valid_context():
    account, market = _valid_context()

    result = RiskController().evaluate(
        account=account,
        symbol="BTCUSDT",
        signal="SCALP",
        market=market,
        correlation_score=0.25,
    )

    assert result.decision is RiskDecision.APPROVED
    assert result.reject_reason is RiskRejectReason.NONE
