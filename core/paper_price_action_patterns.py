"""Closed-candle chart-pattern recognition for Paper-only shadow research.

This module detects multi-swing price structures from already-buffered OHLCV
candles. It emits confirmed events only; it never returns BUY/SELL decisions
and is deliberately not imported by the active scoring formula.
"""
from __future__ import annotations

import hashlib
from math import isfinite
from statistics import median
from typing import Any, Mapping, Sequence

PATTERN_FAMILY = "PRICE_ACTION_STRUCTURE"
_SUPPORTED = {
    "DOUBLE_TOP", "TRIPLE_TOP", "DOUBLE_BOTTOM", "TRIPLE_BOTTOM",
    "HEAD_AND_SHOULDERS", "INVERSE_HEAD_AND_SHOULDERS",
    "RISING_WEDGE", "FALLING_WEDGE",
    "ASCENDING_TRIANGLE", "DESCENDING_TRIANGLE", "SYMMETRICAL_TRIANGLE",
    "RISING_CHANNEL", "FALLING_CHANNEL", "HORIZONTAL_CHANNEL", "RECTANGLE",
    "BULL_FLAG", "BEAR_FLAG", "BULL_PENNANT", "BEAR_PENNANT",
    "FALSE_BREAKOUT", "BREAKOUT_RETEST", "CUP_AND_HANDLE",
}
TIMEFRAME_TRADE_MODE = {
    "5m": "SCALP",
    "15m": "SWING",
    "1h": "CONTEXT",
    "4h": "CONTEXT",
}


def _number(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def _candle_time(candle: Mapping[str, Any], fallback: int) -> int:
    value = _number(candle.get("open_time"))
    return int(value) if value is not None and value > 0 else int(fallback)


def closed_candles(candles: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize a locally buffered series and exclude all forming candles."""
    rows: list[dict[str, Any]] = []
    for item in candles or []:
        if not isinstance(item, Mapping) or item.get("is_closed") is False:
            continue
        values = {key: _number(item.get(key)) for key in ("open", "high", "low", "close", "volume")}
        if any(values[key] is None for key in ("open", "high", "low", "close")):
            continue
        op, high, low, close = (float(values[key]) for key in ("open", "high", "low", "close"))
        if min(op, high, low, close) <= 0 or high < max(op, close, low) or low > min(op, close, high):
            continue
        row = dict(item)
        row.update({key: float(value) for key, value in values.items() if value is not None})
        row["open_time"] = _candle_time(item, len(rows))
        rows.append(row)
    rows.sort(key=lambda row: int(row["open_time"]))
    # Duplicate websocket/bootstrap timestamps are one candle, not two samples.
    by_time = {int(row["open_time"]): row for row in rows}
    return [by_time[key] for key in sorted(by_time)]


def _atr(rows: Sequence[Mapping[str, Any]], period: int = 14) -> float:
    if len(rows) < 2:
        return 0.0
    values = []
    for index in range(1, len(rows)):
        current, previous = rows[index], rows[index - 1]
        values.append(max(
            float(current["high"]) - float(current["low"]),
            abs(float(current["high"]) - float(previous["close"])),
            abs(float(current["low"]) - float(previous["close"])),
        ))
    tail = values[-period:]
    return sum(tail) / len(tail) if tail else 0.0


def _pivots(rows: Sequence[Mapping[str, Any]], side: str, radius: int = 2) -> list[dict[str, Any]]:
    field = "high" if side == "HIGH" else "low"
    values = [float(row[field]) for row in rows]
    found: list[dict[str, Any]] = []
    for index in range(radius, len(rows) - radius):
        value = values[index]
        left = values[index - radius:index]
        right = values[index + 1:index + radius + 1]
        if side == "HIGH":
            is_pivot = value >= max(left) and value > max(right)
        else:
            is_pivot = value <= min(left) and value < min(right)
        if is_pivot:
            found.append({
                "index": index,
                "price": value,
                "open_time_ms": int(rows[index]["open_time"]),
            })
    return found


def _fit_line(points: Sequence[Mapping[str, Any]]) -> tuple[float, float]:
    xs = [float(point["index"]) for point in points]
    ys = [float(point["price"]) for point in points]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denominator = sum((value - mean_x) ** 2 for value in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator if denominator else 0.0
    return slope, mean_y - slope * mean_x


def _line_value(line: tuple[float, float], index: int) -> float:
    return line[0] * float(index) + line[1]


def _crossed_up(previous: float, current: float, level: float) -> bool:
    return previous <= level and current > level


def _crossed_down(previous: float, current: float, level: float) -> bool:
    return previous >= level and current < level


def _volume_ratio(rows: Sequence[Mapping[str, Any]], window: int = 20) -> float | None:
    if len(rows) < window + 1:
        return None
    average = sum(float(row.get("volume") or 0.0) for row in rows[-window - 1:-1]) / float(window)
    if average <= 0:
        return None
    return round(float(rows[-1].get("volume") or 0.0) / average, 5)


def _event(
    *,
    symbol: str,
    timeframe: str,
    pattern: str,
    direction: str,
    rows: Sequence[Mapping[str, Any]],
    pivot_points: Sequence[Mapping[str, Any]],
    reference_level: float | None,
    trigger: str,
    event_identity: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    last = rows[-1]
    pivot_times = [int(point["open_time_ms"]) for point in pivot_points]
    signal_time = int(last["open_time"])
    identity_source = "|".join([
        str(symbol).upper(), timeframe, pattern, direction,
        ",".join(str(value) for value in pivot_times),
        event_identity or str(signal_time),
    ])
    event_id = hashlib.sha256(identity_source.encode("utf-8")).hexdigest()[:24]
    return {
        "event_id": event_id,
        "symbol": str(symbol).upper(),
        "timeframe": timeframe,
        "trade_mode": TIMEFRAME_TRADE_MODE.get(timeframe, "CONTEXT"),
        "pattern": pattern,
        "pattern_family": PATTERN_FAMILY,
        "direction": direction,
        "pattern_state": "CONFIRMED",
        "confirmation_type": trigger,
        "signal_open_time_ms": signal_time,
        "signal_price": float(last["close"]),
        "reference_level": round(float(reference_level), 12) if reference_level is not None else None,
        "pivot_open_times_ms": pivot_times,
        "pivot_levels": [round(float(point["price"]), 12) for point in pivot_points],
        "volume_ratio": _volume_ratio(rows),
        "details": dict(details or {}),
        "measurement": "FORWARD_DIRECTIONAL_PRICE_PATH",
        "mode": "PAPER_ONLY",
        "trading_logic_changed": False,
    }


def _between_extreme(
    rows: Sequence[Mapping[str, Any]],
    start: int,
    end: int,
    field: str,
    choose: str,
) -> tuple[float, int] | None:
    if end - start < 2:
        return None
    indexes = range(start + 1, end)
    index = (min(indexes, key=lambda i: float(rows[i][field]))
             if choose == "MIN"
             else max(indexes, key=lambda i: float(rows[i][field])))
    return float(rows[index][field]), index


def _double_triple_events(
    rows: Sequence[Mapping[str, Any]],
    highs: Sequence[Mapping[str, Any]],
    lows: Sequence[Mapping[str, Any]],
    tolerance: float,
    symbol: str,
    timeframe: str,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    previous_close = float(rows[-2]["close"])
    current_close = float(rows[-1]["close"])

    triple_top_confirmed = False
    if len(highs) >= 2:
        last_three = list(highs[-3:])
        if len(last_three) == 3:
            p1, p2, p3 = last_three
            close_levels = (
                max(float(p1["price"]), float(p2["price"]), float(p3["price"]))
                - min(float(p1["price"]), float(p2["price"]), float(p3["price"]))
                <= tolerance
            )
            if (
                close_levels
                and p2["index"] - p1["index"] >= 3
                and p3["index"] - p2["index"] >= 3
            ):
                first = _between_extreme(rows, int(p1["index"]), int(p2["index"]), "low", "MIN")
                second = _between_extreme(rows, int(p2["index"]), int(p3["index"]), "low", "MIN")
                if first and second:
                    neckline = max(first[0], second[0])
                    if _crossed_down(previous_close, current_close, neckline):
                        triple_top_confirmed = True
                        events.append(_event(
                            symbol=symbol, timeframe=timeframe, pattern="TRIPLE_TOP",
                            direction="BEARISH", rows=rows, pivot_points=last_three,
                            reference_level=neckline, trigger="NECKLINE_BREAK",
                            details={"neckline_segments": [first[0], second[0]]},
                        ))
        p1, p2 = highs[-2], highs[-1]
        if not triple_top_confirmed and p2["index"] - p1["index"] >= 3 and abs(float(p1["price"]) - float(p2["price"])) <= tolerance:
            neckline_data = _between_extreme(rows, int(p1["index"]), int(p2["index"]), "low", "MIN")
            if neckline_data and _crossed_down(previous_close, current_close, neckline_data[0]):
                events.append(_event(
                    symbol=symbol, timeframe=timeframe, pattern="DOUBLE_TOP",
                    direction="BEARISH", rows=rows, pivot_points=[p1, p2],
                    reference_level=neckline_data[0], trigger="NECKLINE_BREAK",
                ))

    triple_bottom_confirmed = False
    if len(lows) >= 2:
        last_three = list(lows[-3:])
        if len(last_three) == 3:
            p1, p2, p3 = last_three
            close_levels = (
                max(float(p1["price"]), float(p2["price"]), float(p3["price"]))
                - min(float(p1["price"]), float(p2["price"]), float(p3["price"]))
                <= tolerance
            )
            if (
                close_levels
                and p2["index"] - p1["index"] >= 3
                and p3["index"] - p2["index"] >= 3
            ):
                first = _between_extreme(rows, int(p1["index"]), int(p2["index"]), "high", "MAX")
                second = _between_extreme(rows, int(p2["index"]), int(p3["index"]), "high", "MAX")
                if first and second:
                    neckline = min(first[0], second[0])
                    if _crossed_up(previous_close, current_close, neckline):
                        triple_bottom_confirmed = True
                        events.append(_event(
                            symbol=symbol, timeframe=timeframe, pattern="TRIPLE_BOTTOM",
                            direction="BULLISH", rows=rows, pivot_points=last_three,
                            reference_level=neckline, trigger="NECKLINE_BREAK",
                            details={"neckline_segments": [first[0], second[0]]},
                        ))
        p1, p2 = lows[-2], lows[-1]
        if not triple_bottom_confirmed and p2["index"] - p1["index"] >= 3 and abs(float(p1["price"]) - float(p2["price"])) <= tolerance:
            neckline_data = _between_extreme(rows, int(p1["index"]), int(p2["index"]), "high", "MAX")
            if neckline_data and _crossed_up(previous_close, current_close, neckline_data[0]):
                events.append(_event(
                    symbol=symbol, timeframe=timeframe, pattern="DOUBLE_BOTTOM",
                    direction="BULLISH", rows=rows, pivot_points=[p1, p2],
                    reference_level=neckline_data[0], trigger="NECKLINE_BREAK",
                ))
    return events


def _head_shoulders_events(
    rows: Sequence[Mapping[str, Any]],
    highs: Sequence[Mapping[str, Any]],
    lows: Sequence[Mapping[str, Any]],
    tolerance: float,
    symbol: str,
    timeframe: str,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    previous_close, current_close = float(rows[-2]["close"]), float(rows[-1]["close"])
    if len(highs) >= 3:
        left, head, right = highs[-3:]
        left_price, head_price, right_price = map(lambda p: float(p["price"]), (left, head, right))
        if (
            left["index"] < head["index"] < right["index"]
            and abs(left_price - right_price) <= tolerance * 1.5
            and head_price >= max(left_price, right_price) + tolerance * 0.65
        ):
            valley1 = _between_extreme(rows, int(left["index"]), int(head["index"]), "low", "MIN")
            valley2 = _between_extreme(rows, int(head["index"]), int(right["index"]), "low", "MIN")
            if valley1 and valley2:
                neck1, neck2 = valley1[0], valley2[0]
                neckline = (neck1 + neck2) / 2.0
                if _crossed_down(previous_close, current_close, neckline):
                    events.append(_event(
                        symbol=symbol, timeframe=timeframe, pattern="HEAD_AND_SHOULDERS",
                        direction="BEARISH", rows=rows, pivot_points=[left, head, right],
                        reference_level=neckline, trigger="NECKLINE_BREAK",
                        details={"neckline_points": [neck1, neck2]},
                    ))

    if len(lows) >= 3:
        left, head, right = lows[-3:]
        left_price, head_price, right_price = map(lambda p: float(p["price"]), (left, head, right))
        if (
            left["index"] < head["index"] < right["index"]
            and abs(left_price - right_price) <= tolerance * 1.5
            and head_price <= min(left_price, right_price) - tolerance * 0.65
        ):
            peak1 = _between_extreme(rows, int(left["index"]), int(head["index"]), "high", "MAX")
            peak2 = _between_extreme(rows, int(head["index"]), int(right["index"]), "high", "MAX")
            if peak1 and peak2:
                neckline = (peak1[0] + peak2[0]) / 2.0
                if _crossed_up(previous_close, current_close, neckline):
                    events.append(_event(
                        symbol=symbol, timeframe=timeframe, pattern="INVERSE_HEAD_AND_SHOULDERS",
                        direction="BULLISH", rows=rows, pivot_points=[left, head, right],
                        reference_level=neckline, trigger="NECKLINE_BREAK",
                        details={"neckline_points": [peak1[0], peak2[0]]},
                    ))
    return events


def _trend_structure_events(
    rows: Sequence[Mapping[str, Any]],
    highs: Sequence[Mapping[str, Any]],
    lows: Sequence[Mapping[str, Any]],
    tolerance: float,
    symbol: str,
    timeframe: str,
) -> list[dict[str, Any]]:
    if len(highs) < 3 or len(lows) < 3:
        return []
    high_points, low_points = list(highs[-3:]), list(lows[-3:])
    high_line, low_line = _fit_line(high_points), _fit_line(low_points)
    x_end = len(rows) - 1
    x_start = min(int(high_points[0]["index"]), int(low_points[0]["index"]))
    span = max(1, x_end - x_start)
    upper_start = _line_value(high_line, x_start)
    lower_start = _line_value(low_line, x_start)
    upper_end = _line_value(high_line, x_end)
    lower_end = _line_value(low_line, x_end)
    gap_start, gap_end = upper_start - lower_start, upper_end - lower_end
    if gap_start <= 0 or gap_end <= 0:
        return []
    high_slope, low_slope = high_line[0], low_line[0]
    flat = tolerance / max(1, span)
    close = float(rows[-1]["close"])
    previous = float(rows[-2]["close"])
    pivots = sorted(high_points + low_points, key=lambda point: int(point["index"]))
    events: list[dict[str, Any]] = []

    # Rising/falling wedges: both boundaries travel in one direction while
    # converging; confirmation requires a close beyond the opposite boundary.
    converging = gap_end < gap_start * 0.82
    if converging and high_slope > flat and low_slope > high_slope + flat:
        if _crossed_down(previous, close, lower_end):
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="RISING_WEDGE",
                direction="BEARISH", rows=rows, pivot_points=pivots,
                reference_level=lower_end, trigger="LOWER_TRENDLINE_BREAK",
                details={"upper_slope": high_slope, "lower_slope": low_slope},
            ))
    elif converging and low_slope < -flat and high_slope < low_slope - flat:
        if _crossed_up(previous, close, upper_end):
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="FALLING_WEDGE",
                direction="BULLISH", rows=rows, pivot_points=pivots,
                reference_level=upper_end, trigger="UPPER_TRENDLINE_BREAK",
                details={"upper_slope": high_slope, "lower_slope": low_slope},
            ))

    # Triangle families. The breakout direction is confirmed on a closed candle.
    if abs(high_slope) <= flat and low_slope > flat:
        if _crossed_up(previous, close, upper_end):
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="ASCENDING_TRIANGLE",
                direction="BULLISH", rows=rows, pivot_points=pivots,
                reference_level=upper_end, trigger="RESISTANCE_BREAK",
            ))
    elif abs(low_slope) <= flat and high_slope < -flat:
        if _crossed_down(previous, close, lower_end):
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="DESCENDING_TRIANGLE",
                direction="BEARISH", rows=rows, pivot_points=pivots,
                reference_level=lower_end, trigger="SUPPORT_BREAK",
            ))
    elif high_slope < -flat and low_slope > flat and converging:
        if _crossed_up(previous, close, upper_end):
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="SYMMETRICAL_TRIANGLE",
                direction="BULLISH", rows=rows, pivot_points=pivots,
                reference_level=upper_end, trigger="UPPER_BREAKOUT",
            ))
        elif _crossed_down(previous, close, lower_end):
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="SYMMETRICAL_TRIANGLE",
                direction="BEARISH", rows=rows, pivot_points=pivots,
                reference_level=lower_end, trigger="LOWER_BREAKOUT",
            ))

    # Parallel channels and rectangles are recorded as directional formation
    # events once per stable set of swing points. They are measured as
    # continuation/context hypotheses, not as breakout or entry signals.
    slopes_parallel = abs(high_slope - low_slope) * span <= tolerance * 1.5
    if slopes_parallel:
        if high_slope > flat and low_slope > flat:
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="RISING_CHANNEL",
                direction="BULLISH", rows=rows, pivot_points=pivots,
                reference_level=None, trigger="CHANNEL_FORMATION",
                event_identity="CHANNEL:" + ",".join(str(p["open_time_ms"]) for p in pivots),
                details={"upper_slope": high_slope, "lower_slope": low_slope},
            ))
        elif high_slope < -flat and low_slope < -flat:
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="FALLING_CHANNEL",
                direction="BEARISH", rows=rows, pivot_points=pivots,
                reference_level=None, trigger="CHANNEL_FORMATION",
                event_identity="CHANNEL:" + ",".join(str(p["open_time_ms"]) for p in pivots),
                details={"upper_slope": high_slope, "lower_slope": low_slope},
            ))
        elif abs(high_slope) <= flat and abs(low_slope) <= flat:
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="HORIZONTAL_CHANNEL",
                direction="NEUTRAL", rows=rows, pivot_points=pivots,
                reference_level=None, trigger="RANGE_FORMATION",
                event_identity="RANGE:" + ",".join(str(p["open_time_ms"]) for p in pivots),
            ))
            events.append(_event(
                symbol=symbol, timeframe=timeframe, pattern="RECTANGLE",
                direction="NEUTRAL", rows=rows, pivot_points=pivots,
                reference_level=None, trigger="RANGE_FORMATION",
                event_identity="RECTANGLE:" + ",".join(str(p["open_time_ms"]) for p in pivots),
            ))
    return events


def _flag_events(
    rows: Sequence[Mapping[str, Any]],
    highs: Sequence[Mapping[str, Any]],
    lows: Sequence[Mapping[str, Any]],
    atr: float,
    symbol: str,
    timeframe: str,
) -> list[dict[str, Any]]:
    if len(rows) < 24 or atr <= 0:
        return []
    pole = rows[-18:-8]
    flag = rows[-8:]
    pole_move = float(pole[-1]["close"]) - float(pole[0]["open"])
    pole_size = abs(pole_move)
    if pole_size < max(atr * 3.0, float(pole[0]["close"]) * 0.012):
        return []
    flag_high = max(float(row["high"]) for row in flag[:-1])
    flag_low = min(float(row["low"]) for row in flag[:-1])
    previous, current = float(rows[-2]["close"]), float(rows[-1]["close"])
    flag_rows = rows[-8:]
    flag_high_points = _pivots(flag_rows, "HIGH", radius=1)
    flag_low_points = _pivots(flag_rows, "LOW", radius=1)
    converging = False
    if len(flag_high_points) >= 2 and len(flag_low_points) >= 2:
        up, low = _fit_line(flag_high_points[-2:]), _fit_line(flag_low_points[-2:])
        span = 7
        converging = (_line_value(up, span) - _line_value(low, span)) < (
            _line_value(up, 0) - _line_value(low, 0)
        ) * 0.8

    if pole_move > 0:
        if _crossed_up(previous, current, flag_high):
            pattern = "BULL_PENNANT" if converging else "BULL_FLAG"
            return [_event(
                symbol=symbol, timeframe=timeframe, pattern=pattern,
                direction="BULLISH", rows=rows, pivot_points=[],
                reference_level=flag_high, trigger="FLAG_BREAKOUT",
                event_identity=f"POLE:{rows[-18]['open_time']}:{rows[-1]['open_time']}",
                details={"pole_move_percent": round(pole_move / float(pole[0]["open"]) * 100.0, 5)},
            )]
    else:
        if _crossed_down(previous, current, flag_low):
            pattern = "BEAR_PENNANT" if converging else "BEAR_FLAG"
            return [_event(
                symbol=symbol, timeframe=timeframe, pattern=pattern,
                direction="BEARISH", rows=rows, pivot_points=[],
                reference_level=flag_low, trigger="FLAG_BREAKDOWN",
                event_identity=f"POLE:{rows[-18]['open_time']}:{rows[-1]['open_time']}",
                details={"pole_move_percent": round(pole_move / float(pole[0]["open"]) * 100.0, 5)},
            )]
    return []


def _false_breakout_events(
    rows: Sequence[Mapping[str, Any]],
    symbol: str,
    timeframe: str,
    tolerance: float,
) -> list[dict[str, Any]]:
    if len(rows) < 24:
        return []
    prior = rows[-24:-4]
    resistance = max(float(row["high"]) for row in prior)
    support = min(float(row["low"]) for row in prior)
    recent = rows[-4:]
    last = recent[-1]
    # A wick beyond the range followed by a close back inside is the failed
    # breakout signal described in the supplied guide.
    if float(last["high"]) > resistance + tolerance and float(last["close"]) < resistance:
        return [_event(
            symbol=symbol, timeframe=timeframe, pattern="FALSE_BREAKOUT",
            direction="BEARISH", rows=rows, pivot_points=[],
            reference_level=resistance, trigger="RESISTANCE_REJECTED",
            event_identity=f"FALSE_UP:{last['open_time']}:{round(resistance, 10)}",
        )]
    if float(last["low"]) < support - tolerance and float(last["close"]) > support:
        return [_event(
            symbol=symbol, timeframe=timeframe, pattern="FALSE_BREAKOUT",
            direction="BULLISH", rows=rows, pivot_points=[],
            reference_level=support, trigger="SUPPORT_RECLAIMED",
            event_identity=f"FALSE_DOWN:{last['open_time']}:{round(support, 10)}",
        )]
    return []


def _breakout_retest_events(
    rows: Sequence[Mapping[str, Any]],
    symbol: str,
    timeframe: str,
    tolerance: float,
) -> list[dict[str, Any]]:
    if len(rows) < 30:
        return []
    # Search for a fresh range breakout in the preceding five closed candles,
    # then require a later retest that closes back on the breakout side.
    for breakout_index in range(len(rows) - 2, max(19, len(rows) - 7), -1):
        base = rows[max(0, breakout_index - 20):breakout_index]
        if len(base) < 12:
            continue
        resistance = max(float(row["high"]) for row in base)
        support = min(float(row["low"]) for row in base)
        breakout = rows[breakout_index]
        after = rows[breakout_index + 1:]
        if not after:
            continue
        last = after[-1]
        previous_retest = after[-2] if len(after) >= 2 else None
        if (
            float(breakout["close"]) > resistance + tolerance
            and abs(float(last["low"]) - resistance) <= tolerance * 1.5
            and float(last["close"]) > resistance
            and (
                previous_retest is None
                or abs(float(previous_retest["low"]) - resistance) > tolerance * 1.5
            )
        ):
            return [_event(
                symbol=symbol, timeframe=timeframe, pattern="BREAKOUT_RETEST",
                direction="BULLISH", rows=rows, pivot_points=[],
                reference_level=resistance, trigger="RESISTANCE_RETEST_HELD",
                event_identity=f"RETEST_UP:{breakout['open_time']}:{last['open_time']}:{round(resistance, 10)}",
            )]
        if (
            float(breakout["close"]) < support - tolerance
            and abs(float(last["high"]) - support) <= tolerance * 1.5
            and float(last["close"]) < support
            and (
                previous_retest is None
                or abs(float(previous_retest["high"]) - support) > tolerance * 1.5
            )
        ):
            return [_event(
                symbol=symbol, timeframe=timeframe, pattern="BREAKOUT_RETEST",
                direction="BEARISH", rows=rows, pivot_points=[],
                reference_level=support, trigger="SUPPORT_RETEST_REJECTED",
                event_identity=f"RETEST_DOWN:{breakout['open_time']}:{last['open_time']}:{round(support, 10)}",
            )]
    return []


def _cup_and_handle_event(
    rows: Sequence[Mapping[str, Any]],
    symbol: str,
    timeframe: str,
    tolerance: float,
) -> list[dict[str, Any]]:
    if len(rows) < 36:
        return []
    window = rows[-36:]
    prices = [float(row["close"]) for row in window]
    left_rim = max(prices[:9])
    right_rim = max(prices[20:29])
    trough_index = min(range(8, 24), key=lambda i: prices[i])
    trough = prices[trough_index]
    handle = window[28:]
    if (
        abs(left_rim - right_rim) <= tolerance * 1.5
        and trough < min(left_rim, right_rim) - tolerance
        and handle
        and min(float(row["low"]) for row in handle) >= trough
    ):
        previous, current = float(rows[-2]["close"]), float(rows[-1]["close"])
        rim = min(left_rim, right_rim)
        if _crossed_up(previous, current, rim):
            pivots = [
                {"index": 0, "price": left_rim, "open_time_ms": int(window[0]["open_time"])},
                {"index": trough_index, "price": trough, "open_time_ms": int(window[trough_index]["open_time"])},
                {"index": 28, "price": right_rim, "open_time_ms": int(window[28]["open_time"])},
            ]
            return [_event(
                symbol=symbol, timeframe=timeframe, pattern="CUP_AND_HANDLE",
                direction="BULLISH", rows=rows, pivot_points=pivots,
                reference_level=rim, trigger="CUP_HANDLE_RIM_BREAK",
            )]
    return []


def analyze_price_action_patterns(
    candles: Sequence[Mapping[str, Any]] | None,
    *,
    symbol: str,
    timeframe: str,
) -> dict[str, Any]:
    """Return recent confirmed multi-swing patterns from closed candles only."""
    tf = str(timeframe or "").strip().lower()
    if tf not in TIMEFRAME_TRADE_MODE:
        return {"available": False, "patterns": [], "reason": "UNSUPPORTED_TIMEFRAME"}
    rows = closed_candles(candles)
    minimum = 36 if tf in {"5m", "15m"} else 20
    if len(rows) < minimum:
        return {
            "available": False,
            "patterns": [],
            "reason": "INSUFFICIENT_CLOSED_CANDLES",
            "closed_candles": len(rows),
        }

    # Bound all calculations to a recent window. The input is already a local
    # cache snapshot; this also caps CPU on low-resource Render services.
    rows = rows[-160:]
    average_price = median(float(row["close"]) for row in rows[-30:])
    atr = _atr(rows)
    tolerance = max(atr * 0.75, average_price * 0.0025)
    high_pivots = _pivots(rows, "HIGH", radius=2)
    low_pivots = _pivots(rows, "LOW", radius=2)

    events: list[dict[str, Any]] = []
    events.extend(_double_triple_events(rows, high_pivots, low_pivots, tolerance, symbol, tf))
    events.extend(_head_shoulders_events(rows, high_pivots, low_pivots, tolerance, symbol, tf))
    events.extend(_trend_structure_events(rows, high_pivots, low_pivots, tolerance, symbol, tf))
    events.extend(_flag_events(rows, high_pivots, low_pivots, atr, symbol, tf))
    events.extend(_false_breakout_events(rows, symbol, tf, tolerance))
    events.extend(_breakout_retest_events(rows, symbol, tf, tolerance))
    events.extend(_cup_and_handle_event(rows, symbol, tf, tolerance))

    # Prefer one strongest event per named pattern and cap total work/records.
    latest_by_pattern: dict[str, dict[str, Any]] = {}
    for item in events:
        name = str(item.get("pattern") or "")
        latest_by_pattern[name] = item
    selected = sorted(
        latest_by_pattern.values(),
        key=lambda item: (
            int(item.get("signal_open_time_ms") or 0),
            str(item.get("pattern") or ""),
        ),
    )[-8:]
    return {
        "available": True,
        "symbol": str(symbol).upper(),
        "timeframe": tf,
        "trade_mode": TIMEFRAME_TRADE_MODE[tf],
        "closed_candles": len(rows),
        "atr": round(atr, 12),
        "patterns": selected,
        "pattern_count": len(selected),
        "pattern_catalog": sorted(_SUPPORTED),
        "mode": "PAPER_ONLY",
        "trading_logic_changed": False,
    }


__all__ = ["TIMEFRAME_TRADE_MODE", "analyze_price_action_patterns", "closed_candles"]
