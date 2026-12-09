"""Valid-input parity tests for guarded QuantIndicators.

The reference functions below preserve the formulas from the pre-guard main
implementation. These tests prove that fail-closed validation does not alter
ordinary finite-input indicator values.
"""
import numpy as np
import pandas as pd
import pandas.testing as pdt

from analytics.indicators import QuantIndicators


def _legacy_adx(df, period=14):
    high, low, close = df["high"], df["low"], df["close"]
    tr1 = high - low
    tr2 = (high - close.shift(1)).abs()
    tr3 = (low - close.shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    tr_smoothed = pd.Series(tr).ewm(alpha=1 / period, adjust=False).mean()
    plus_di = 100 * (pd.Series(plus_dm).ewm(alpha=1 / period, adjust=False).mean() / tr_smoothed.replace(0.0, np.nan))
    minus_di = 100 * (pd.Series(minus_dm).ewm(alpha=1 / period, adjust=False).mean() / tr_smoothed.replace(0.0, np.nan))
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    adx = pd.Series(dx).ewm(alpha=1 / period, adjust=False).mean()
    return pd.DataFrame({
        "ADX": adx.fillna(0.0),
        "Plus_DI": plus_di.fillna(0.0),
        "Minus_DI": minus_di.fillna(0.0),
    }, index=df.index)


def _legacy_rsi(series, period=14):
    delta = series.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50.0)


def _legacy_atr(df, period=14):
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean().bfill()


def _market_frame(index=None):
    n = 96
    x = np.arange(n, dtype=float)
    close = 100.0 + 0.17 * x + 2.2 * np.sin(x / 4.7)
    open_ = close - 0.35 * np.cos(x / 3.1)
    high = np.maximum(open_, close) + 0.8 + 0.1 * (x % 4)
    low = np.minimum(open_, close) - 0.7 - 0.08 * (x % 3)
    frame = pd.DataFrame({
        "open": open_, "high": high, "low": low, "close": close,
        "volume": 1200.0 + 17.0 * x + 90.0 * np.sin(x / 5.0),
    })
    if index is not None:
        frame.index = index
    return frame


def test_valid_series_indicators_match_legacy_formulas():
    frame = _market_frame()
    close = frame["close"]
    volume = frame["volume"]
    period = 14

    pdt.assert_series_equal(
        QuantIndicators.calculate_ema(close, period),
        close.ewm(span=period, adjust=False).mean(),
    )
    pdt.assert_series_equal(
        QuantIndicators.calculate_sma(close, period),
        close.rolling(window=period).mean(),
    )
    pdt.assert_series_equal(
        QuantIndicators.calculate_rsi(close, period),
        _legacy_rsi(close, period),
    )
    pdt.assert_series_equal(
        QuantIndicators.calculate_relative_volume(volume, 20),
        (volume / volume.rolling(window=20).mean().replace(0.0, np.nan)).fillna(1.0),
    )


def test_valid_ohlc_indicators_match_legacy_range_index_formulas():
    frame = _market_frame()
    period = 14
    pdt.assert_frame_equal(
        QuantIndicators.calculate_adx(frame[["high", "low", "close"]], period),
        _legacy_adx(frame[["high", "low", "close"]], period),
    )
    pdt.assert_series_equal(
        QuantIndicators.calculate_atr(frame[["high", "low", "close"]], period),
        _legacy_atr(frame[["high", "low", "close"]], period),
    )


def test_adx_preserves_non_default_index_and_returns_finite_values():
    frame = _market_frame(index=pd.Index(np.arange(500, 596) * 3, name="bar_id"))
    result = QuantIndicators.calculate_adx(frame[["high", "low", "close"]], 14)
    assert result.index.equals(frame.index)
    assert np.isfinite(result.to_numpy(dtype=float)).all()
    # The corrected index alignment must preserve the actual RangeIndex formula.
    expected = _legacy_adx(_market_frame()[["high", "low", "close"]], 14)
    np.testing.assert_allclose(result.to_numpy(), expected.to_numpy(), rtol=1e-12, atol=1e-12)


def test_atr_first_row_is_already_finite_so_legacy_backfill_is_noop():
    frame = _market_frame()
    actual = QuantIndicators.calculate_atr(frame[["high", "low", "close"]], 14)
    assert np.isfinite(actual.iloc[0])
    pdt.assert_series_equal(actual, _legacy_atr(frame[["high", "low", "close"]], 14))
