from __future__ import annotations

import math

import pandas as pd
import pytest

from core.models import TradeType
from core.risk_engine import RiskDecision, RiskEngine, RiskLevel
from core.strategy_engine import StrategyEngine
from core.models import TradeSignal


def _risk_kwargs():
    return {
        "symbol": "BTCUSDT",
        "equity": 1000.0,
        "free_balance": 1000.0,
        "confidence": 80.0,
        "volatility": 0.02,
        "trade_type": TradeType.SCALPING,
        "current_market_value_exposure": 0.0,
        "open_positions": 0,
        "current_open_symbols": [],
        "atr_percent": 0.02,
        "min_notional": 10.0,
        "market_regime": {},
    }


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("equity", float("nan")),
        ("free_balance", float("inf")),
        ("confidence", float("nan")),
        ("volatility", float("inf")),
        ("current_market_value_exposure", float("nan")),
        ("atr_percent", float("inf")),
        ("min_notional", float("nan")),
    ],
)
def test_legacy_risk_engine_rejects_non_finite_inputs(field, bad_value):
    kwargs = _risk_kwargs()
    kwargs[field] = bad_value
    result = RiskEngine().evaluate_trade(**kwargs)
    assert result.allowed is False
    assert result.position_size == 0.0
    assert result.reason_code == "ERR_INVALID_NUMERIC_INPUT"


def test_legacy_risk_engine_rejects_non_finite_market_regime_inputs():
    kwargs = _risk_kwargs()
    kwargs["market_regime"] = {"adx": float("nan")}
    result = RiskEngine().evaluate_trade(**kwargs)
    assert result.allowed is False
    assert result.reason_code == "ERR_INVALID_MARKET_REGIME"


def test_legacy_risk_engine_rejects_non_finite_derived_position_size():
    kwargs = _risk_kwargs()
    kwargs["equity"] = 1e308
    kwargs["free_balance"] = 1e308
    kwargs["min_notional"] = 1e307
    kwargs["current_market_value_exposure"] = 1.79e308
    result = RiskEngine().evaluate_trade(**kwargs)
    assert result.allowed is False
    assert result.position_size == 0.0
    assert result.reason_code in {
        "ERR_INVALID_POSITION_SIZE",
        "ERR_INVALID_PORTFOLIO_EXPOSURE",
    }


@pytest.mark.parametrize("bad_config", [
    {"max_portfolio_exposure": float("nan")},
    {"exposure_buffer": float("inf")},
    {"max_open_trades": 0},
])
def test_legacy_risk_engine_rejects_invalid_configuration(bad_config):
    with pytest.raises(ValueError, match="configuration"):
        RiskEngine(**bad_config)


def _indicator_frame(**overrides):
    row = {
        "trend_strength": 3,
        "momentum_score": 3,
        "atr": 1.0,
        "ema20": 100.0,
        "ema50": 99.0,
        "ema200": 98.0,
        "adx": 30.0,
        "relative_volume": 2.0,
        "roc": 1.0,
        "macd_hist": 1.0,
        "rsi": 60.0,
        "stochastic_rsi": 60.0,
        "supertrend_trend": True,
    }
    row.update(overrides)
    return pd.DataFrame([row])


def test_strategy_confidence_never_turns_nan_into_maximum_confidence():
    assert StrategyEngine().confidence(float("nan")) == 0.0
    assert StrategyEngine().confidence(float("inf")) == 0.0


def test_strategy_engine_holds_when_latest_indicator_data_is_non_finite():
    engine = StrategyEngine()
    indicators = _indicator_frame(rsi=float("nan"))
    btc = _indicator_frame()
    fast = _indicator_frame()
    slow = _indicator_frame()

    decision = engine.evaluate(
        indicators=indicators,
        btc_indicators=btc,
        fast_tf=fast,
        slow_tf=slow,
        entry_price=100.0,
    )
    assert decision.signal is TradeSignal.HOLD
    assert decision.reason == "INVALID_MARKET_OR_INDICATOR_DATA"


def test_strategy_risk_reward_filter_rejects_non_finite_prices():
    engine = StrategyEngine()
    assert engine.risk_reward_filter(
        100.0, 90.0, float("inf"), minimum_rr=2.0
    ) is False
    assert engine.risk_reward_filter(
        100.0, float("nan"), 120.0, minimum_rr=2.0
    ) is False


def test_strategy_risk_reward_filter_rejects_non_numeric_values_without_raising():
    engine = StrategyEngine()
    assert engine.risk_reward_filter("100", "bad", "120", minimum_rr=2.0) is False
    assert engine.risk_reward_filter("100", "90", "120", minimum_rr="bad") is False
    assert engine.risk_reward_filter("100", "90", "120", minimum_rr=2.0) is True
