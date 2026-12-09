from __future__ import annotations

import pytest

from scripts import historical_strategy_replay as replay


def _raw_kline(open_time, close_time, *, opening=10.0, high=12.0, low=9.0, close=11.0, volume=5.0):
    return [
        open_time,
        str(opening),
        str(high),
        str(low),
        str(close),
        str(volume),
        close_time,
        "0",
        1,
        "0",
        "0",
        "0",
    ]


def test_normalize_klines_keeps_only_closed_valid_rows():
    rows = replay.normalize_klines(
        [
            _raw_kline(100, 109),
            _raw_kline(110, 119, opening=11.0, close=12.0),
            _raw_kline(120, 129, opening=12.0, high=14.0, close=13.0),
        ],
        received_at_ms=125,
    )

    assert len(rows) == 2
    assert rows[0]["is_closed"] is True
    assert rows[1]["close_time"] == 119
    assert rows[1]["close"] == 12.0


@pytest.mark.parametrize(
    "payload",
    [
        {"not": "a list"},
        [[100, "10", "12", "9", "11", "5"]],
        [_raw_kline(100, 109, high=10.5, close=11.0)],
        [_raw_kline(100, 109, low=11.5, close=11.0)],
        [_raw_kline(100, 109), _raw_kline(100, 119)],
    ],
)
def test_normalize_klines_rejects_malformed_or_inconsistent_data(payload):
    with pytest.raises(replay.ReplayDataError):
        replay.normalize_klines(payload, received_at_ms=1_000)


def test_candles_as_of_excludes_current_and_future_timeframe_bars():
    rows = [
        {"open_time": 1, "close_time": 99, "close": 10.0},
        {"open_time": 100, "close_time": 199, "close": 11.0},
        {"open_time": 200, "close_time": 299, "close": 12.0},
    ]

    selected = replay.candles_as_of(rows, decision_time_ms=200)

    assert [row["close"] for row in selected] == [10.0, 11.0]
    assert selected[0] is not rows[0]


def test_comparison_uses_all_comparable_fields_and_numeric_tolerance():
    old = {field: 0 for field in replay.COMPARABLE_FIELDS}
    new = dict(old)
    old["score"] = 80.0
    new["score"] = 80.0 + 1e-13
    old["reasons"] = ["A", "B"]
    new["reasons"] = ["A", "B"]

    assert replay.compare_results(old, new) == {}

    new["signal"] = "BUY"
    assert replay.compare_results(old, new) == {
        "signal": {"old": 0, "new": "BUY"}
    }


def test_symbol_parser_defaults_to_the_project_universe():
    assert replay.parse_symbols() == list(replay.TRADING_SYMBOLS)
    assert replay.parse_symbols("btcusdt, ethusdt") == ["BTCUSDT", "ETHUSDT"]


@pytest.mark.parametrize(
    "value",
    ["", "BTCUSDT,BTCUSDT", "BTC/USDT", "BTCUSDT,"],
)
def test_symbol_parser_rejects_empty_duplicate_or_malformed_symbols(value):
    with pytest.raises(ValueError):
        replay.parse_symbols(value)
