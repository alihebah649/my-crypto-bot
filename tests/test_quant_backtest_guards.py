from __future__ import annotations

import pandas as pd
import pytest

from analytics.backtest import QuantBacktestEngine


def _valid_market_frame():
    return pd.DataFrame({
        "timestamp": pd.date_range("2026-01-01", periods=5, freq="5min", tz="UTC"),
        "open": [100.0, 101.0, 102.0, 103.0, 104.0],
        "high": [101.0, 102.0, 103.0, 104.0, 105.0],
        "low": [99.0, 100.0, 101.0, 102.0, 103.0],
        "close": [100.0, 101.0, 102.0, 103.0, 104.0],
    })


def _valid_params():
    return {
        "ema_period": 2,
        "rsi_period": 2,
        "rsi_lower": 50.0,
        "tp_pct": 2.0,
        "sl_pct": 1.0,
    }


@pytest.mark.parametrize("kwargs", [
    {"fee_rate": float("nan")},
    {"fee_rate": float("inf")},
    {"slippage_rate": float("nan")},
    {"slippage_rate": -0.01},
    {"slippage_rate": 1.0},
])
def test_backtest_rejects_invalid_fee_and_slippage_configuration(kwargs):
    with pytest.raises(ValueError, match="finite"):
        QuantBacktestEngine(**kwargs)


@pytest.mark.parametrize("field,value", [
    ("close", float("nan")),
    ("high", float("inf")),
    ("low", -1.0),
])
def test_backtest_rejects_non_finite_or_non_positive_market_data(field, value):
    frame = _valid_market_frame()
    frame.loc[2, field] = value
    with pytest.raises(ValueError, match="OHLC"):
        QuantBacktestEngine().simulate_asset_trades(frame, _valid_params())


@pytest.mark.parametrize("field,value", [
    ("ema_period", float("nan")),
    ("rsi_period", float("inf")),
    ("rsi_lower", float("nan")),
    ("tp_pct", float("inf")),
    ("sl_pct", 100.0),
])
def test_backtest_rejects_invalid_strategy_parameters(field, value):
    params = _valid_params()
    params[field] = value
    with pytest.raises(ValueError, match="parameters"):
        QuantBacktestEngine().simulate_asset_trades(_valid_market_frame(), params)


@pytest.mark.parametrize("bad_trade", [
    {"return": float("nan"), "duration": 1},
    {"return": float("inf"), "duration": 1},
    {"return": -1.0, "duration": 1},
    {"return": 0.1, "duration": float("nan")},
    {"return": 0.1, "duration": -1},
])
def test_backtest_metrics_reject_non_finite_or_impossible_trade_rows(bad_trade):
    result = QuantBacktestEngine().calculate_advanced_metrics([bad_trade])
    assert result["status"] == "REJECTED_INVALID_TRADE_DATA"
    assert result["score"] == 0.0


def test_backtest_metrics_accept_valid_finite_trade_rows():
    result = QuantBacktestEngine().calculate_advanced_metrics([
        {"return": 0.1, "duration": 2},
        {"return": -0.02, "duration": 3},
    ])
    assert result["status"] == "SUCCESS"
    assert result["total_trades"] == 2
