from __future__ import annotations

from multi_candle_context import _closed_candle_windows, analyze_multi_candle_context


def candle(o, h, l, c, v=100.0):
    return {"open": o, "high": h, "low": l, "close": c, "volume": v}


def test_requires_eight_closed_candles():
    result = analyze_multi_candle_context([candle(10, 11, 9, 10.5)] * 7)
    assert result["available"] is False
    assert result["bias"] == "UNKNOWN"


def test_detects_five_candle_bearish_momentum():
    candles = [
        candle(100, 101, 98, 99),
        candle(99, 100, 96, 97),
        candle(97, 98, 94, 95),
        candle(95, 96, 92, 93),
        candle(93, 94, 90, 91),
        candle(91, 92, 89, 90),
        candle(90, 91, 88, 89),
        candle(89, 90, 87, 88),
    ]
    result = analyze_multi_candle_context(candles)
    assert "5C_BEARISH_MOMENTUM" in result["patterns"]
    assert result["bearish_warning"] is True
    assert result["bias"] == "BEARISH"


def test_detects_selloff_to_recovery_without_using_newest_forming_candle():
    candles = [
        candle(100, 101, 97, 98),
        candle(98, 99, 94, 95),
        candle(95, 96, 91, 92),
        candle(92, 93, 89, 90),
        candle(90, 92, 89, 91),
        candle(91, 94, 90, 93),
        candle(93, 96, 92, 95),
        candle(95, 98, 94, 97),
    ]
    result = analyze_multi_candle_context(candles)
    assert "8C_SELL_OFF_TO_RECOVERY" in result["patterns"]
    assert "LARGER_SELL_OFF_IS_RECOVERING" in result["reasons"]
    assert result["bias"] == "BULLISH"


def test_three_bearish_crows_are_flagged():
    candles = [
        candle(100, 101, 99, 100.5),
        candle(100.5, 101, 99.5, 100),
        candle(100, 100.5, 98, 98.5),
        candle(98.5, 99, 96, 96.8),
        candle(96.8, 97.2, 94, 94.7),
        candle(94.7, 95, 92, 92.8),
        candle(92.8, 93, 90, 90.9),
        candle(90.9, 91.2, 88, 89.2),
    ]
    result = analyze_multi_candle_context(candles)
    assert "THREE_BEARISH_CROWS" in result["patterns"]
    assert result["bearish_warning"] is True


def test_does_not_claim_entry_or_change_existing_score():
    candles = [candle(100 + i, 102 + i, 99 + i, 101 + i) for i in range(8)]
    result = analyze_multi_candle_context(candles)
    assert "score" not in result
    assert "signal" not in result
    assert result["window_3"] == 3
    assert result["window_5"] == 5
    assert result["window_7"] == 7
    assert result["window_8"] == 8



def _identified_candles(count):
    rows = [
        candle(100 + index, 102 + index, 99 + index, 101 + index)
        for index in range(count)
    ]
    for index, row in enumerate(rows, start=1):
        row["open_time"] = index
    return rows


def _window_ids(windows):
    return {
        size: [int(row["open_time"]) for row in rows]
        for size, rows in windows.items()
    }


def test_closed_candle_windows_use_exact_chronological_suffixes():
    candles = _identified_candles(8)

    windows = _closed_candle_windows(candles)

    assert _window_ids(windows) == {
        3: [6, 7, 8],
        4: [5, 6, 7, 8],
        5: [4, 5, 6, 7, 8],
        7: [2, 3, 4, 5, 6, 7, 8],
        8: [1, 2, 3, 4, 5, 6, 7, 8],
    }


def test_each_window_rolls_forward_exactly_one_closed_candle():
    before = _closed_candle_windows(_identified_candles(8))
    after = _closed_candle_windows(_identified_candles(9))
    before_ids = _window_ids(before)
    after_ids = _window_ids(after)

    for size in (3, 4, 5, 7, 8):
        assert after_ids[size] == before_ids[size][1:] + [9]


def test_three_bullish_advance_uses_oldest_to_newest_rising_closes():
    candles = [
        candle(100, 101, 99.5, 100.5),
        candle(100.5, 102, 100, 101.5),
        candle(101.5, 103, 101, 102.5),
        candle(102.5, 104, 102, 103.5),
        candle(103.5, 105, 103, 104.5),
        candle(104.5, 106, 104, 105.5),
        candle(105.5, 107, 105, 106.5),
        candle(106.5, 108, 106, 107.5),
    ]

    result = analyze_multi_candle_context(candles)

    assert "THREE_BULLISH_ADVANCE" in result["patterns"]
    assert "THREE_BEARISH_DECLINE" not in result["patterns"]
    assert result["bias"] == "BULLISH"


def test_three_bearish_decline_uses_oldest_to_newest_falling_closes():
    candles = [
        candle(108, 108.5, 106.5, 107),
        candle(107, 107.5, 105.5, 106),
        candle(106, 106.5, 104.5, 105),
        candle(105, 105.5, 103.5, 104),
        candle(104, 104.5, 102.5, 103),
        candle(103, 103.5, 101.5, 102),
        candle(102, 102.5, 100.5, 101),
        candle(101, 101.5, 99.5, 100),
    ]

    result = analyze_multi_candle_context(candles)

    assert "THREE_BEARISH_DECLINE" in result["patterns"]
    assert "THREE_BULLISH_ADVANCE" not in result["patterns"]
    assert result["bias"] == "BEARISH"



def test_legacy_ordering_option_reproduces_the_two_reversed_predicates():
    bullish_bodies_with_falling_closes = [
        candle(108 - i, 109 - i, 107 - i, 108.5 - i)
        for i in range(8)
    ]
    bearish_bodies_with_rising_closes = [
        candle(100 + i, 101 + i, 98 + i, 99.5 + i)
        for i in range(8)
    ]

    old_bullish = analyze_multi_candle_context(
        bullish_bodies_with_falling_closes,
        _legacy_order_predicates=True,
    )
    fixed_bullish = analyze_multi_candle_context(bullish_bodies_with_falling_closes)
    old_bearish = analyze_multi_candle_context(
        bearish_bodies_with_rising_closes,
        _legacy_order_predicates=True,
    )
    fixed_bearish = analyze_multi_candle_context(bearish_bodies_with_rising_closes)

    assert "THREE_BULLISH_ADVANCE" in old_bullish["patterns"]
    assert "THREE_BULLISH_ADVANCE" not in fixed_bullish["patterns"]
    assert "THREE_BEARISH_DECLINE" in old_bearish["patterns"]
    assert "THREE_BEARISH_DECLINE" not in fixed_bearish["patterns"]
