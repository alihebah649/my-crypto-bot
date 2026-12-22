from __future__ import annotations

import pandas as pd

from analytics.backtest import QuantBacktestEngine
from analytics.indicators import QuantIndicators


def test_backtest_end_of_data_exit_applies_sell_slippage_and_actual_notional_fees(monkeypatch):
    frame = pd.DataFrame({
        "timestamp": pd.date_range("2026-01-01", periods=4, freq="5min", tz="UTC"),
        "open": [100.0, 100.5, 101.5, 102.5],
        "high": [100.5, 101.5, 102.5, 103.2],
        "low": [99.5, 100.5, 101.5, 102.5],
        "close": [100.0, 101.0, 102.0, 103.0],
    })
    monkeypatch.setattr(
        QuantIndicators,
        "calculate_ema",
        staticmethod(lambda values, period: pd.Series([100.0] * len(values), index=values.index)),
    )
    monkeypatch.setattr(
        QuantIndicators,
        "calculate_rsi",
        staticmethod(lambda values, period: pd.Series([10.0] * len(values), index=values.index)),
    )

    fee_rate = 0.01
    slippage_rate = 0.005
    trades = QuantBacktestEngine(
        fee_rate=fee_rate,
        slippage_rate=slippage_rate,
    ).simulate_asset_trades(
        frame,
        {
            "ema_period": 2,
            "rsi_period": 2,
            "rsi_lower": 50.0,
            "tp_pct": 2.0,
            "sl_pct": 1.0,
        },
    )

    assert len(trades) == 1
    trade = trades[0]
    expected_entry = 101.0 * (1.0 + slippage_rate)
    expected_exit = 103.0 * (1.0 - slippage_rate)
    expected_gross = (expected_exit - expected_entry) / expected_entry
    expected_entry_fee = fee_rate
    expected_exit_fee = expected_exit * fee_rate / expected_entry

    assert trade["reason"] == "End of Data"
    assert trade["entry_price"] == expected_entry
    assert trade["exit_price"] == expected_exit
    assert abs(trade["gross_return"] - expected_gross) < 1e-12
    assert abs(trade["entry_fee_return"] - expected_entry_fee) < 1e-12
    assert abs(trade["exit_fee_return"] - expected_exit_fee) < 1e-12
    assert abs(trade["return"] - (expected_gross - expected_entry_fee - expected_exit_fee)) < 1e-12
