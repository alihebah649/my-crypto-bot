from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from analytics.indicators import QuantIndicators


def test_indicator_periods_must_be_positive_integers():
    series = pd.Series([1.0, 2.0, 3.0])
    for period in (0, -1, 1.5, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="positive integer"):
            QuantIndicators.calculate_ema(series, period)


@pytest.mark.parametrize("method", [
    QuantIndicators.calculate_ema,
    QuantIndicators.calculate_sma,
    QuantIndicators.calculate_rsi,
    QuantIndicators.calculate_relative_volume,
])
def test_series_indicators_reject_nan_and_infinity(method):
    series = pd.Series([1.0, 2.0, float("nan"), 4.0])
    with pytest.raises(ValueError, match="finite"):
        method(series, 2)


def test_sma_keeps_only_expected_warmup_nan_values():
    result = QuantIndicators.calculate_sma(pd.Series([1.0, 2.0, 3.0, 4.0]), 3)
    assert np.isnan(result.iloc[:2]).all()
    assert result.iloc[2:].tolist() == pytest.approx([2.0, 3.0])


def test_rsi_boundary_conditions_preserve_legacy_values():
    rising = QuantIndicators.calculate_rsi(pd.Series([1.0, 2.0, 3.0, 4.0]), 2)
    falling = QuantIndicators.calculate_rsi(pd.Series([4.0, 3.0, 2.0, 1.0]), 2)
    flat = QuantIndicators.calculate_rsi(pd.Series([2.0, 2.0, 2.0, 2.0]), 2)

    # Legacy fillna(50): a zero-loss rise is undefined -> 50; a pure fall is
    # an actual RSI value of 0; a flat series remains neutral at 50.
    assert rising.iloc[-1] == pytest.approx(50.0)
    assert falling.iloc[-1] == pytest.approx(0.0)
    assert flat.iloc[-1] == pytest.approx(50.0)


def test_ohlc_indicators_reject_non_finite_or_inconsistent_bars():
    bad_non_finite = pd.DataFrame({
        "high": [10.0, float("inf")],
        "low": [8.0, 9.0],
        "close": [9.0, 9.5],
    })
    with pytest.raises(ValueError, match="finite"):
        QuantIndicators.calculate_atr(bad_non_finite, 2)

    bad_structure = pd.DataFrame({
        "high": [10.0, 9.0],
        "low": [8.0, 9.5],
        "close": [9.0, 9.2],
    })
    with pytest.raises(ValueError, match="inconsistent"):
        QuantIndicators.calculate_adx(bad_structure, 2)


def test_volume_indicator_rejects_negative_volume():
    with pytest.raises(ValueError, match="non-negative"):
        QuantIndicators.calculate_relative_volume(pd.Series([1.0, -1.0, 2.0]), 2)


def test_adx_and_atr_return_only_finite_values():
    frame = pd.DataFrame({
        "high": [10.0, 11.0, 12.0, 13.0, 14.0],
        "low": [8.0, 9.0, 10.0, 11.0, 12.0],
        "close": [9.0, 10.0, 11.0, 12.0, 13.0],
    })
    adx = QuantIndicators.calculate_adx(frame, 2)
    atr = QuantIndicators.calculate_atr(frame, 2)

    assert np.isfinite(adx.to_numpy(dtype=float)).all()
    assert np.isfinite(atr.to_numpy(dtype=float)).all()
