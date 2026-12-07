from __future__ import annotations

from core.multi_candle_ordering_differential import (
    build_multi_candle_ordering_differential,
)


def _rising_bullish_candles():
    return [
        {"open": 100 + i, "high": 102 + i, "low": 99.5 + i, "close": 100.5 + i, "volume": 100}
        for i in range(8)
    ]


def _falling_bearish_candles():
    return [
        {"open": 108 - i, "high": 108.5 - i, "low": 106.5 - i, "close": 107 - i, "volume": 100}
        for i in range(8)
    ]


def _capture(capture_id, windows):
    return {
        "capture_id": capture_id,
        "symbol": "BTCUSDT",
        "closed_candle_windows": {
            timeframe: [dict(row) for row in windows]
            for timeframe in ("5m", "15m", "1h", "4h")
        },
    }


def test_rising_bullish_entry_windows_are_newly_recognized_in_all_frames():
    candles = _rising_bullish_candles()
    report = build_multi_candle_ordering_differential(
        "MAIN",
        [{
            "position_id": "POS-1",
            "symbol": "BTCUSDT",
            "trade_mode": "SCALP",
            "realized_pnl": -1.25,
            "close_reason": "STOP_LOSS",
            "entry_v2": {"capture_id": "CAP-1"},
        }],
        [_capture("CAP-1", candles)],
    )

    assert report["coverage"]["analyzed_closed_positions"] == 1
    assert report["coverage"]["full_four_timeframe_replays"] == 1
    assert report["overall"]["affected_positions"] == 1
    assert report["overall"]["affected_by_either_predicate"]["net_pnl_after_fees"] == -1.25
    assert report["overall"]["mtf_flag_change_counts"]["higher_timeframes_bearish"] == 0
    for timeframe in ("5m", "15m", "1h", "4h"):
        assert report["by_timeframe"][timeframe]["corrected_only_three_bullish_advance"] == 1
        assert report["by_timeframe"][timeframe]["legacy_only_three_bullish_advance"] == 0


def test_falling_bearish_entry_windows_are_newly_recognized_in_all_frames():
    candles = _falling_bearish_candles()
    report = build_multi_candle_ordering_differential(
        "BYBIT",
        [{
            "position_id": "POS-2",
            "symbol": "ETHUSDT",
            "trade_mode": "SWING",
            "realized_pnl": 0.4,
            "close_reason": "TRAILING_STOP",
            "entry_v2": {"capture_id": "CAP-2"},
        }],
        [_capture("CAP-2", candles)],
    )

    assert report["coverage"]["analyzed_closed_positions"] == 1
    assert report["overall"]["affected_positions"] == 1
    for timeframe in ("5m", "15m", "1h", "4h"):
        assert report["by_timeframe"][timeframe]["corrected_only_three_bearish_decline"] == 1
        assert report["by_timeframe"][timeframe]["legacy_only_three_bearish_decline"] == 0


def test_unmatched_outcome_is_not_joined_to_an_unrelated_capture():
    report = build_multi_candle_ordering_differential(
        "OKX",
        [{
            "position_id": "POS-UNKNOWN",
            "symbol": "XRPUSDT",
            "trade_mode": "SCALP",
            "realized_pnl": -0.2,
            "entry_v2": {"capture_id": "CAP-MISSING"},
        }],
        [_capture("CAP-UNRELATED", _rising_bullish_candles())],
    )

    assert report["coverage"]["outcomes_without_exact_capture"] == 1
    assert report["coverage"]["analyzed_closed_positions"] == 0
    assert report["overall"]["affected_positions"] == 0
    assert report["available"] is False


def test_capture_with_insufficient_closed_candles_is_excluded_from_replay():
    candles = _rising_bullish_candles()[:7]
    report = build_multi_candle_ordering_differential(
        "MAIN",
        [{
            "position_id": "POS-SHORT",
            "trade_mode": "SCALP",
            "realized_pnl": -0.1,
            "entry_v2": {"capture_id": "CAP-SHORT"},
        }],
        [_capture("CAP-SHORT", candles)],
    )

    assert report["coverage"]["captures_without_usable_candle_windows"] == 1
    assert report["coverage"]["analyzed_closed_positions"] == 0
    assert report["coverage"]["sampled_but_not_replayed"] == 1
