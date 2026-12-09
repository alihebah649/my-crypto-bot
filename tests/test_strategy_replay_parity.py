from __future__ import annotations

import importlib.util
import math
import random
import sys
from pathlib import Path

import pytest

import dual_mode_strategy as candidate


BASELINE_PATH = (
    Path(__file__).parent / "fixtures" / "dual_mode_strategy_baseline.py"
)
_SPEC = importlib.util.spec_from_file_location(
    "dual_mode_strategy_pre_market_guard",
    BASELINE_PATH,
)
assert _SPEC is not None and _SPEC.loader is not None
baseline = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = baseline
_SPEC.loader.exec_module(baseline)


COMPARABLE_FIELDS = (
    "score",
    "signal",
    "trade_mode",
    "swing_score",
    "scalp_score",
    "swing_signal",
    "scalp_signal",
    "scalp_gate",
    "scalp_gate_reasons",
    "scalp_confirmed_reversal",
    "scalp_high_confidence_recovery",
    "scalp_recovery_confirmation",
    "scalp_recovery_trigger_count",
    "scalp_recovery_trigger_reasons",
    "scalp_context_only",
    "scalp_score_raw",
    "scalp_pre_calibration_score",
    "scalp_pre_calibration_gate",
    "scalp_pre_calibration_signal",
    "scalp_structural_confirmation",
    "mtf_context_available",
    "mtf_bias",
    "mtf_net",
    "mtf_weighted_bull",
    "mtf_weighted_bear",
    "mtf_timeframe_bias",
    "mtf_timeframe_strength",
    "seller_failure_confirmed",
    "reasons",
    "swing_reasons",
    "scalp_reasons",
    "price",
    "ema100",
    "rsi",
    "rsi5m",
    "atr",
    "atr5m",
    "volume_ratio",
    "volume_ratio_5m",
    "pattern",
    "pattern_confirmed",
)


def _candle(open_price, high, low, close, volume):
    return {
        "open": float(open_price),
        "high": float(high),
        "low": float(low),
        "close": float(close),
        "volume": float(volume),
    }


def _random_history(count: int, start: float, seed: int, *, interval_ms: int):
    rng = random.Random(seed)
    price = float(start)
    rows = []
    for index in range(count):
        open_price = price
        move = rng.uniform(-0.006, 0.006)
        close = max(1.0, open_price * (1.0 + move))
        high = max(open_price, close) * (1.0 + rng.uniform(0.0001, 0.004))
        low = min(open_price, close) * (1.0 - rng.uniform(0.0001, 0.004))
        volume = rng.uniform(50.0, 250.0)
        row = _candle(open_price, high, low, close, volume)
        row["open_time"] = 1_700_000_000_000 + index * interval_ms
        row["close_time"] = row["open_time"] + interval_ms - 1
        row["is_closed"] = True
        rows.append(row)
        price = close
    return rows


def _replay_case(seed: int):
    candles_15m = _random_history(
        140, 100.0 + seed, seed * 17 + 3, interval_ms=900_000
    )
    candles_5m = _random_history(
        48, 100.0 + seed, seed * 29 + 7, interval_ms=300_000
    )
    candles_1h = _random_history(
        36, 100.0 + seed, seed * 43 + 11, interval_ms=3_600_000
    )
    candles_4h = _random_history(
        30, 100.0 + seed, seed * 59 + 13, interval_ms=14_400_000
    )
    ticker = {"lastPrice": candles_5m[-1]["close"]}
    return ticker, candles_15m, candles_5m, candles_1h, candles_4h


def _assert_same_decision(before, after, *, case: str):
    for field in COMPARABLE_FIELDS:
        assert field in before, f"baseline missing {field} in {case}"
        assert field in after, f"candidate missing {field} in {case}"
        old_value = before[field]
        new_value = after[field]
        if isinstance(old_value, (int, float)) and not isinstance(old_value, bool):
            assert math.isclose(
                float(old_value), float(new_value), rel_tol=1e-12, abs_tol=1e-12
            ), f"{case}: {field} changed: {old_value!r} -> {new_value!r}"
        else:
            assert new_value == old_value, (
                f"{case}: {field} changed: {old_value!r} -> {new_value!r}"
            )


@pytest.mark.parametrize("seed", range(1, 21))
def test_valid_closed_candle_replay_matches_pre_guard_strategy(seed):
    ticker, candles_15m, candles_5m, candles_1h, candles_4h = _replay_case(seed)

    before = baseline.score_symbol(
        f"REPLAY{seed}USDT",
        ticker,
        candles_15m,
        candles_5m,
        candles_1h,
        candles_4h,
    )
    after = candidate.score_symbol(
        f"REPLAY{seed}USDT",
        ticker,
        candles_15m,
        candles_5m,
        candles_1h,
        candles_4h,
    )

    _assert_same_decision(before, after, case=f"valid-seed-{seed}")


def test_unconfirmed_historical_candle_is_removed_before_scoring():
    candles_15m = _random_history(140, 100.0, 20261209, interval_ms=900_000)
    candles_5m = [
        _candle(100.0, 100.1, 99.9, 100.0, 100.0)
        for _ in range(30)
    ]
    for index, row in enumerate(candles_5m):
        row["open_time"] = 1_700_000_000_000 + index * 300_000
        row["close_time"] = row["open_time"] + 299_999
        row["is_closed"] = True

    # A severe but structurally valid candle whose WebSocket confirmation
    # flag was lost. A newer candle follows it, so the old helper retained it.
    candles_5m[-2] = _candle(100.0, 100.5, 89.5, 90.0, 100_000.0)
    candles_5m[-2]["open_time"] = 1_700_000_000_000 + 28 * 300_000
    candles_5m[-2]["close_time"] = candles_5m[-2]["open_time"] + 299_999
    candles_5m[-2]["is_closed"] = False

    ticker = {"lastPrice": 100.0}
    before = baseline.score_symbol(
        "REPLAYUNCONFIRMEDUSDT", ticker, candles_15m, candles_5m
    )
    after = candidate.score_symbol(
        "REPLAYUNCONFIRMEDUSDT", ticker, candles_15m, candles_5m
    )
    cleaned_5m = [row for row in candles_5m if row.get("is_closed") is not False]
    cleaned = candidate.score_symbol(
        "REPLAYUNCONFIRMEDUSDT", ticker, candles_15m, cleaned_5m
    )

    assert len(candidate._closed_candles(candles_5m)) == len(candles_5m) - 1
    assert after["rsi5m"] == pytest.approx(cleaned["rsi5m"])
    assert after["volume_ratio_5m"] == pytest.approx(cleaned["volume_ratio_5m"])
    assert before["rsi5m"] != pytest.approx(after["rsi5m"])
    assert before["volume_ratio_5m"] != pytest.approx(after["volume_ratio_5m"])
    # The old version treated this unconfirmed row as valid history, so its
    # Scalp score must differ; the guarded version scores only confirmed bars.
    assert before["scalp_score"] != after["scalp_score"]


def test_strategy_thresholds_remain_unchanged_during_replay():
    assert candidate.SCALP_SCORE_THRESHOLD == 65
    assert candidate.SWING_SCORE_THRESHOLD == 80
    assert baseline.SCALP_SCORE_THRESHOLD == 65
    assert baseline.SWING_SCORE_THRESHOLD == 80
