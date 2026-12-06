from __future__ import annotations

from core.paper_price_action_patterns import analyze_price_action_patterns, closed_candles


def _c(open_price, high, low, close, *, open_time=None, is_closed=True, volume=100.0):
    row = {
        "open": float(open_price),
        "high": float(high),
        "low": float(low),
        "close": float(close),
        "volume": float(volume),
        "is_closed": is_closed,
    }
    if open_time is not None:
        row["open_time"] = int(open_time)
    return row


def _double_bottom_series(*, breakout: bool) -> list[dict]:
    rows = [_c(100, 100.5, 99.5, 100, open_time=i * 300_000) for i in range(28)]
    tail = [
        (98, 99, 97, 98),
        (95, 97, 93, 95),
        (92, 94, 90, 92),
        (91, 92, 88, 91),
        (94, 96, 92, 94),
        (98, 100, 96, 98),
        (99, 101, 98, 99),
        (96, 98, 94, 96),
        (93, 95, 91, 93),
        (91.2, 93, 88.2, 91.2),
        (95, 97, 93, 95),
        (103 if breakout else 98, 104 if breakout else 99, 97, 103 if breakout else 98),
    ]
    rows.extend(
        _c(op, high, low, close, open_time=(28 + i) * 300_000)
        for i, (op, high, low, close) in enumerate(tail)
    )
    return rows


def _double_top_series(*, breakout: bool) -> list[dict]:
    rows = [_c(100, 100.5, 99.5, 100, open_time=i * 300_000) for i in range(28)]
    tail = [
        (102, 103, 101, 102),
        (105, 107, 103, 105),
        (108, 110, 106, 108),
        (109, 112, 108, 109),
        (106, 108, 104, 106),
        (102, 104, 100, 102),
        (101, 102, 99, 101),
        (104, 106, 102, 104),
        (107, 109, 105, 107),
        (108.8, 112, 107, 108.8),
        (105, 107, 103, 105),
        (97 if breakout else 102, 103, 96 if breakout else 101, 97 if breakout else 102),
    ]
    rows.extend(
        _c(op, high, low, close, open_time=(28 + i) * 300_000)
        for i, (op, high, low, close) in enumerate(tail)
    )
    return rows


def _names(result):
    return {row["pattern"] for row in result.get("patterns", [])}


def test_only_closed_candles_are_used():
    rows = _double_bottom_series(breakout=True)
    rows[-1]["is_closed"] = False
    assert len(closed_candles(rows)) == len(rows) - 1
    result = analyze_price_action_patterns(rows, symbol="TESTUSDT", timeframe="5m")
    assert "DOUBLE_BOTTOM" not in _names(result)


def test_double_bottom_requires_a_closed_neckline_break():
    pending = analyze_price_action_patterns(
        _double_bottom_series(breakout=False), symbol="TESTUSDT", timeframe="5m"
    )
    confirmed = analyze_price_action_patterns(
        _double_bottom_series(breakout=True), symbol="TESTUSDT", timeframe="5m"
    )
    assert "DOUBLE_BOTTOM" not in _names(pending)
    assert "DOUBLE_BOTTOM" in _names(confirmed)
    event = next(row for row in confirmed["patterns"] if row["pattern"] == "DOUBLE_BOTTOM")
    assert event["direction"] == "BULLISH"
    assert event["confirmation_type"] == "NECKLINE_BREAK"
    assert event["pattern_state"] == "CONFIRMED"


def test_double_top_requires_a_closed_neckline_break():
    pending = analyze_price_action_patterns(
        _double_top_series(breakout=False), symbol="TESTUSDT", timeframe="5m"
    )
    confirmed = analyze_price_action_patterns(
        _double_top_series(breakout=True), symbol="TESTUSDT", timeframe="5m"
    )
    assert "DOUBLE_TOP" not in _names(pending)
    assert "DOUBLE_TOP" in _names(confirmed)
    event = next(row for row in confirmed["patterns"] if row["pattern"] == "DOUBLE_TOP")
    assert event["direction"] == "BEARISH"


def test_false_breakout_is_detected_as_opposite_direction():
    rows = [_c(100, 100.5, 99.5, 100, open_time=i * 300_000) for i in range(39)]
    rows.append(_c(100, 103, 99.5, 99.8, open_time=39 * 300_000))
    result = analyze_price_action_patterns(rows, symbol="TESTUSDT", timeframe="5m")
    event = next(row for row in result["patterns"] if row["pattern"] == "FALSE_BREAKOUT")
    assert event["direction"] == "BEARISH"
    assert event["confirmation_type"] == "RESISTANCE_REJECTED"


def test_breakout_retest_waits_for_a_return_to_the_level():
    rows = [_c(100, 100.5, 99.5, 100, open_time=i * 300_000) for i in range(34)]
    rows.append(_c(101, 103, 100.8, 102, open_time=34 * 300_000))
    rows.append(_c(102, 103, 100.4, 101.5, open_time=35 * 300_000))
    result = analyze_price_action_patterns(rows, symbol="TESTUSDT", timeframe="5m")
    event = next(row for row in result["patterns"] if row["pattern"] == "BREAKOUT_RETEST")
    assert event["direction"] == "BULLISH"
    assert event["confirmation_type"] == "RESISTANCE_RETEST_HELD"


def test_insufficient_closed_history_fails_closed():
    result = analyze_price_action_patterns(
        [_c(100, 101, 99, 100)] * 19,
        symbol="TESTUSDT",
        timeframe="4h",
    )
    assert result["available"] is False
    assert result["patterns"] == []
