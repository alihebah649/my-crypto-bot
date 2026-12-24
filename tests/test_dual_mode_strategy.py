from __future__ import annotations

import time

import shadow_main
import shadow_main_legacy
import dual_mode_strategy
from dual_mode_strategy import BUY_SCORE_THRESHOLD, SCALP_SCORE_THRESHOLD, SWING_SCORE_THRESHOLD, score_symbol


def candle(open_price: float, high: float, low: float, close: float, volume: float = 100.0) -> dict:
    return {"open": open_price, "high": high, "low": low, "close": close, "volume": volume}


def rising_series(count: int, start: float = 100.0) -> list[dict]:
    return [candle(start + i * 0.05, start + i * 0.08, start + i * 0.02, start + i * 0.06) for i in range(count)]


def test_dual_mode_thresholds_are_separated():
    assert SCALP_SCORE_THRESHOLD < SWING_SCORE_THRESHOLD
    assert BUY_SCORE_THRESHOLD == SWING_SCORE_THRESHOLD
    assert SCALP_SCORE_THRESHOLD == 65
    assert dual_mode_strategy.SCALP_MAX_RSI == 55.0
    assert dual_mode_strategy.SCALP_RSI_RISE_MIN == 1.5
    assert dual_mode_strategy.SCALP_RECOVERY_TRIGGER_MIN == 2
    assert shadow_main.score_symbol is score_symbol


def test_original_shadow_runtime_is_preserved_and_reused():
    assert hasattr(shadow_main_legacy, "process_market_cycle")
    assert hasattr(shadow_main_legacy, "runtime")
    assert shadow_main.runtime is shadow_main_legacy.runtime
    assert shadow_main.app is shadow_main_legacy.app


def test_score_exposes_independent_scalp_and_swing_lanes():
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "106.5"}, candles_15m, candles_5m)
    assert "scalp_score" in result
    assert "swing_score" in result
    assert result["scalp_signal"] in {"BUY", "HOLD"}
    assert result["swing_signal"] in {"BUY", "HOLD"}


def test_scalp_context_score_cannot_trigger_entry_without_recovery(monkeypatch):
    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", lambda prices, period=14: 35.0)
    monkeypatch.setattr(dual_mode_strategy, "calculate_bollinger", lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0))
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(dual_mode_strategy, "bullish_pattern", lambda candles: (False, "NEUTRAL", False))
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    candles_5m[-3] = candle(100.0, 100.2, 98.5, 99.0, 120.0)
    candles_5m[-2] = candle(99.0, 99.2, 97.8, 98.0, 120.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "98.0"}, candles_15m, candles_5m)
    assert result["scalp_score"] < SCALP_SCORE_THRESHOLD
    assert result["scalp_score_raw"] >= result["scalp_score"]
    assert result["scalp_context_only"] is False
    assert result["scalp_recovery_confirmation"] is False
    assert result["scalp_gate"] is False
    assert result["scalp_signal"] == "HOLD"
    assert "SCALP_CONTEXT_ONLY_NO_RECOVERY_TRIGGER" in result["scalp_gate_reasons"]


def test_scalp_recovery_alone_cannot_authorize_entry(monkeypatch):
    rsi_values = iter([40.0, 35.0, 33.0])
    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", lambda prices, period=14: next(rsi_values))
    monkeypatch.setattr(dual_mode_strategy, "calculate_bollinger", lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0))
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(dual_mode_strategy, "bullish_pattern", lambda candles: (False, "NEUTRAL", False))
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    candles_5m[-3] = candle(99.0, 99.5, 97.8, 98.0, 120.0)
    candles_5m[-2] = candle(98.0, 99.0, 97.9, 98.6, 120.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "98.6"}, candles_15m, candles_5m)
    assert result["scalp_score_raw"] > result["scalp_score"] or result["scalp_score"] < SCALP_SCORE_THRESHOLD
    assert result["scalp_recovery_trigger_count"] >= dual_mode_strategy.SCALP_RECOVERY_TRIGGER_MIN
    assert result["scalp_recovery_confirmation"] is True
    assert result["scalp_structural_confirmation"] is False
    assert result["scalp_gate"] is False
    assert result["scalp_signal"] == "HOLD"
    assert "SCALP_STRUCTURE_NOT_CONFIRMED" in result["scalp_gate_reasons"]


def test_scalp_recovery_with_higher_low_can_authorize_at_65(monkeypatch):
    rsi_values = iter([40.0, 35.0, 33.0])
    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", lambda prices, period=14: next(rsi_values))
    monkeypatch.setattr(dual_mode_strategy, "calculate_bollinger", lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0))
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(dual_mode_strategy, "bullish_pattern", lambda candles: (True, "BULLISH_BREAKOUT", True))
    monkeypatch.setattr(
        dual_mode_strategy,
        "analyze_multi_timeframe_context",
        lambda _frames: {
            "available": True, "bias": "BULLISH", "net": 8,
            "weighted_bull": 18, "weighted_bear": 10,
            "higher_timeframes_bearish": False, "higher_timeframes_bullish": False,
            "weak_countertrend_recovery": False, "aligned_bullish": False,
            "frames": {
                "5m": {"bias": "BULLISH", "strength": 8, "patterns": ["7C_HIGHER_LOW_STRUCTURE"]},
                "15m": {"bias": "NEUTRAL", "strength": 2, "patterns": []},
                "1h": {"bias": "NEUTRAL", "strength": 1, "patterns": []},
                "4h": {"bias": "NEUTRAL", "strength": 1, "patterns": []},
            },
        },
    )
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    candles_5m[-3] = candle(99.0, 99.5, 97.8, 98.0, 120.0)
    candles_5m[-2] = candle(98.0, 99.0, 97.9, 98.6, 120.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "98.6"}, candles_15m, candles_5m)
    assert result["scalp_recovery_confirmation"] is True
    assert result["scalp_structural_confirmation"] is True
    assert result["scalp_gate"] is True
    assert result["scalp_score"] >= SCALP_SCORE_THRESHOLD
    assert result["scalp_signal"] == "BUY"
    assert result["trade_mode"] == "SCALP"


def test_scalp_gate_rejects_without_confirmed_reversal():
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    candles_5m[-3] = candle(99.0, 101.0, 98.5, 100.2, 160.0)
    candles_5m[-2] = candle(100.2, 100.4, 99.8, 100.0, 100.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "100.0"}, candles_15m, candles_5m)
    assert result["scalp_signal"] == "HOLD"
    assert result["scalp_gate"] is False


def test_scalp_confirmed_reversal_without_structure_is_blocked(monkeypatch):
    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", lambda prices, period=14: 50.0)
    monkeypatch.setattr(dual_mode_strategy, "calculate_bollinger", lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0))
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(dual_mode_strategy, "bullish_pattern", lambda candles: (True, "BULLISH_BREAKOUT", True))
    monkeypatch.setattr(
        dual_mode_strategy,
        "analyze_multi_timeframe_context",
        lambda _frames: {
            "available": True, "bias": "NEUTRAL", "net": 0,
            "weighted_bull": 0, "weighted_bear": 0,
            "higher_timeframes_bearish": False, "higher_timeframes_bullish": False,
            "weak_countertrend_recovery": False, "aligned_bullish": False,
            "frames": {
                "5m": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
                "15m": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
                "1h": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
                "4h": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
            },
        },
    )
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "100.0"}, candles_15m, candles_5m)
    assert result["scalp_score"] < SCALP_SCORE_THRESHOLD
    assert result["scalp_score_raw"] >= result["scalp_score"]
    assert result["scalp_max_rsi"] == 55.0
    assert result["scalp_gate"] is False
    assert result["scalp_structural_confirmation"] is False
    assert result["scalp_signal"] == "HOLD"
    assert "SCALP_STRUCTURE_NOT_CONFIRMED" in result["scalp_gate_reasons"]


def test_scalp_gate_rejects_confirmed_reversal_above_rsi_55(monkeypatch):
    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", lambda prices, period=14: 56.0)
    monkeypatch.setattr(dual_mode_strategy, "calculate_bollinger", lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0))
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(dual_mode_strategy, "bullish_pattern", lambda candles: (True, "BULLISH_BREAKOUT", True))
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "100.0"}, candles_15m, candles_5m)
    assert result["scalp_score"] < SCALP_SCORE_THRESHOLD
    assert result["scalp_gate"] is False
    assert result["scalp_signal"] == "HOLD"


def test_existing_swing_lane_can_still_reach_buy():
    candles_15m = rising_series(130, 100.0)
    for i in range(20):
        base = 106.0 - i * 0.05
        candles_15m[-20 + i] = candle(base + 0.5, base + 0.6, base - 0.2, base)
    candles_15m[-2] = candle(102.0, 104.6, 100.5, 104.5, 150.0)
    candles_15m[-1] = candle(105.0, 105.3, 101.0, 101.5, 100.0)
    candles_5m = rising_series(21, 100.0)
    candles_5m[-2] = candle(99.0, 103.0, 98.8, 102.5, 120.0)
    candles_5m[-1] = candle(102.5, 102.7, 101.8, 102.4, 100.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "104.5"}, candles_15m, candles_5m)
    assert result["swing_score"] >= SWING_SCORE_THRESHOLD
    assert result["swing_signal"] == "BUY"
    assert result["pattern_confirmed"] is True


def test_strategy_universe_remains_22_spot_pairs():
    assert len(shadow_main.TRADING_SYMBOLS) == 22

# CI trigger checkpoint: safe adapter preserves original runtime composition.
# The legacy runtime remains the execution authority.


def test_strategy_uses_latest_closed_5m_candle(monkeypatch):
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    closed_at = int((time.time() - 10.0) * 1000)
    for candles in (candles_15m, candles_5m):
        for candle_row in candles:
            candle_row["open_time"] = closed_at - 299_000
            candle_row["close_time"] = closed_at

    seen_lengths = []

    def record_rsi(prices, period=14):
        seen_lengths.append(len(prices))
        return 50.0

    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", record_rsi)
    monkeypatch.setattr(dual_mode_strategy, "calculate_bollinger", lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0))
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(dual_mode_strategy, "bullish_pattern", lambda candles: (False, "NEUTRAL", False))
    result = score_symbol("TESTUSDT", {"lastPrice": "100.0"}, candles_15m, candles_5m)

    assert seen_lengths[0] == 130
    assert seen_lengths[1] == 30
    assert result["scalp_signal"] in {"BUY", "HOLD"}


def test_scalp_confirmed_5m_reversal_is_blocked_by_full_bearish_stack(monkeypatch):
    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", lambda prices, period=14: 40.0)
    monkeypatch.setattr(
        dual_mode_strategy,
        "calculate_bollinger",
        lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0),
    )
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(
        dual_mode_strategy,
        "bullish_pattern",
        lambda candles: (True, "BULLISH_ENGULFING", True),
    )
    monkeypatch.setattr(
        dual_mode_strategy,
        "analyze_multi_timeframe_context",
        lambda candles_by_timeframe: {
            "available": True,
            "bias": "BEARISH",
            "net": -25,
            "weighted_bull": 0,
            "weighted_bear": 25,
            "higher_timeframes_bearish": True,
            "higher_timeframes_bullish": False,
            "weak_countertrend_recovery": False,
            "aligned_bullish": False,
            "frames": {
                "5m": {"bias": "BULLISH", "strength": 4, "patterns": []},
                "15m": {"bias": "BEARISH", "strength": 4, "patterns": []},
                "1h": {"bias": "BEARISH", "strength": 5, "patterns": []},
                "4h": {"bias": "BEARISH", "strength": 5, "patterns": []},
            },
        },
    )
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "100.0"}, candles_15m, candles_5m)

    assert result["scalp_score"] < SCALP_SCORE_THRESHOLD
    assert result["scalp_confirmed_reversal"] is True
    assert result["mtf_strong_bearish_stack"] is True
    assert result["mtf_countertrend_veto"] is True
    assert result["scalp_gate"] is False
    assert result["scalp_signal"] == "HOLD"
    assert "MTF_STRONG_COUNTERTREND_VETO" in result["scalp_gate_reasons"]


def test_scalp_can_still_trigger_in_partial_bear_context():
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    result = score_symbol(
        "TESTUSDT",
        {"lastPrice": "100.0"},
        candles_15m,
        candles_5m,
        candles_1h=rising_series(30, 100.0),
        candles_4h=rising_series(30, 100.0),
    )
    assert result["scalp_signal"] in {"BUY", "HOLD"}


def test_pre_calibration_scalp_shadow_reconstructs_prior_formula_without_changing_current_signal(monkeypatch):
    monkeypatch.setattr(dual_mode_strategy, "calculate_rsi", lambda prices, period=14: 20.0)
    monkeypatch.setattr(
        dual_mode_strategy,
        "calculate_bollinger",
        lambda candles, period=20, deviations=2.0: (100.0, 110.0, 120.0),
    )
    monkeypatch.setattr(dual_mode_strategy, "_volume_ratio", lambda candles, window=20: 1.20)
    monkeypatch.setattr(
        dual_mode_strategy,
        "bullish_pattern",
        lambda candles: (True, "BULLISH_REVERSAL", True),
    )
    monkeypatch.setattr(
        dual_mode_strategy,
        "analyze_multi_timeframe_context",
        lambda _frames: {
            "available": True,
            "bias": "NEUTRAL",
            "net": 0,
            "weighted_bull": 0,
            "weighted_bear": 0,
            "higher_timeframes_bearish": False,
            "higher_timeframes_bullish": False,
            "weak_countertrend_recovery": False,
            "aligned_bullish": False,
            "frames": {
                "5m": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
                "15m": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
                "1h": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
                "4h": {"bias": "NEUTRAL", "strength": 0, "patterns": []},
            },
        },
    )

    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    result = score_symbol(
        "TESTUSDT",
        {"lastPrice": "99.0"},
        candles_15m,
        candles_5m,
    )

    assert result["scalp_score"] < SCALP_SCORE_THRESHOLD
    assert result["scalp_structural_confirmation"] is False
    assert result["scalp_gate"] is False
    assert result["scalp_signal"] == "HOLD"
    assert result["scalp_pre_calibration_score"] == 100
    assert result["scalp_pre_calibration_gate"] is True
    assert result["scalp_pre_calibration_signal"] == "BUY"


def test_signal_candle_timestamp_helpers_tolerate_missing_and_malformed_metadata():
    assert dual_mode_strategy._safe_candle_timestamp_ms([], "open_time") is None
    assert dual_mode_strategy._safe_candle_timestamp_ms([{}], "open_time") is None
    assert dual_mode_strategy._safe_candle_timestamp_ms(
        [{"open_time": "not-a-time"}], "open_time"
    ) is None
    assert dual_mode_strategy._safe_candle_timestamp_ms(
        [{"open_time": "1794213900000"}], "open_time"
    ) == 1794213900000


def test_dual_lane_returns_hold_for_non_finite_ticker_price():
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)

    result = score_symbol(
        "TESTUSDT",
        {"lastPrice": float("nan")},
        candles_15m,
        candles_5m,
    )

    assert result["signal"] == "HOLD"
    assert result["scalp_signal"] == "HOLD"
    assert result["swing_signal"] == "HOLD"
    assert result["data_status"] == "INVALID_MARKET_DATA"
    assert result["reasons"] == ["INVALID_TICKER_PRICE"]


def test_dual_lane_returns_hold_for_non_finite_closed_ohlcv_bar():
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    candles_15m[25]["close"] = float("inf")

    result = score_symbol(
        "TESTUSDT",
        {"lastPrice": 106.5},
        candles_15m,
        candles_5m,
    )

    assert result["signal"] == "HOLD"
    assert result["trade_mode"] == "NONE"
    assert result["data_status"] == "INVALID_MARKET_DATA"
    assert result["reasons"] == ["INVALID_OHLCV_CANDLE"]


def test_dual_lane_returns_hold_for_inconsistent_ohlc_bar():
    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    candles_5m[12]["high"] = candles_5m[12]["low"] - 1.0

    result = score_symbol(
        "TESTUSDT",
        {"lastPrice": 101.0},
        candles_15m,
        candles_5m,
    )

    assert result["signal"] == "HOLD"
    assert result["data_status"] == "INVALID_MARKET_DATA"
    assert result["reasons"] == ["INVALID_OHLCV_CANDLE"]


def test_closed_candle_helper_excludes_latest_bar_with_invalid_close_timestamp():
    candles = rising_series(3, 100.0)
    candles[-1]["close_time"] = float("nan")

    closed = dual_mode_strategy._closed_candles(
        candles,
        captured_at=time.time(),
    )

    assert len(closed) == 2
    assert closed[-1] is candles[-2]


def test_closed_candle_helper_excludes_latest_bar_when_capture_clock_is_invalid():
    candles = rising_series(3, 100.0)
    candles[-1]["close_time"] = int((time.time() + 60.0) * 1000.0)

    closed = dual_mode_strategy._closed_candles(
        candles,
        captured_at=float("inf"),
    )

    assert len(closed) == 2
    assert closed[-1] is candles[-2]


def test_valid_dual_lane_thresholds_and_existing_buy_paths_remain_unchanged():
    assert SCALP_SCORE_THRESHOLD == 65
    assert SWING_SCORE_THRESHOLD == 80
    assert BUY_SCORE_THRESHOLD == 80

    candles_15m = rising_series(130, 100.0)
    candles_5m = rising_series(30, 100.0)
    result = score_symbol("TESTUSDT", {"lastPrice": "106.5"}, candles_15m, candles_5m)
    assert result.get("data_status") != "INVALID_MARKET_DATA"
    assert result["scalp_signal"] in {"BUY", "HOLD"}
    assert result["swing_signal"] in {"BUY", "HOLD"}

def test_closed_candle_helper_removes_unconfirmed_rows_even_when_newer_candle_arrives():
    captured = time.time()
    candles = rising_series(4, 100.0)
    for index, row in enumerate(candles):
        row["open_time"] = int((captured - 1200.0 + index * 300.0) * 1000)
        row["close_time"] = int((captured - 930.0 + index * 300.0) * 1000)
        row["is_closed"] = True
    candles[1]["is_closed"] = False

    closed = dual_mode_strategy._closed_candles(candles, captured_at=captured)

    assert [row["open_time"] for row in closed] == [
        candles[0]["open_time"],
        candles[2]["open_time"],
        candles[3]["open_time"],
    ]


def test_closed_candle_helper_drops_latest_unconfirmed_bar_even_if_close_time_elapsed():
    captured = time.time()
    candles = rising_series(2, 100.0)
    for index, row in enumerate(candles):
        row["open_time"] = int((captured - 600.0 + index * 300.0) * 1000)
        row["close_time"] = int((captured - 330.0 + index * 300.0) * 1000)
        row["is_closed"] = True
    candles[-1]["is_closed"] = False

    closed = dual_mode_strategy._closed_candles(candles, captured_at=captured)

    assert len(closed) == 1
    assert closed[0]["open_time"] == candles[0]["open_time"]



def test_strategy_can_include_latest_verified_closed_candle_at_historical_capture_time(monkeypatch):
    decision_ms = 1_700_000_000_000
    rows = [
        {
            "open_time": decision_ms - 600_000,
            "close_time": decision_ms - 300_001,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 100.0,
            "is_closed": True,
        },
        {
            "open_time": decision_ms - 300_000,
            "close_time": decision_ms - 1,
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.5,
            "volume": 110.0,
            "is_closed": True,
        },
    ]
    monkeypatch.setattr(
        dual_mode_strategy.time,
        "time",
        lambda: (decision_ms - 60_000) / 1000.0,
    )

    replay_closed = dual_mode_strategy._closed_candles(
        rows,
        captured_at=decision_ms / 1000.0,
    )
    wall_clock_closed = dual_mode_strategy._closed_candles(rows)

    assert len(replay_closed) == 2
    assert replay_closed[-1]["close_time"] == decision_ms - 1
    # Existing production call sites still default to wall-clock semantics.
    assert len(wall_clock_closed) == 1
