from __future__ import annotations

import time

import pytest

from engine.paper_lifecycle_replay import (
    HistoricalCandleBook,
    ReplayCandle,
    ReplayClock,
    ReplayDataError,
    ReplayExecutionModel,
    resolve_long_exit,
)


def _row(open_time, close_time, *, opening=100.0, high=102.0, low=99.0, close=101.0, volume=10.0, closed=True):
    return {
        "open_time": open_time,
        "close_time": close_time,
        "open": opening,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "is_closed": closed,
    }


def test_candle_book_only_returns_strictly_closed_bars_as_of_decision_time():
    book = HistoricalCandleBook({
        "btcusdt": {
            "5m": [
                _row(1000, 1299),
                _row(1300, 1599, opening=101, high=103, low=100, close=102),
                _row(1600, 1899, opening=102, high=104, low=101, close=103),
            ]
        }
    })

    # A candle whose close_time equals the decision instant is not yet
    # available to that decision. One millisecond later it is historical.
    selected_at_close = book.as_of("BTCUSDT", "5m", 1599)
    selected_after_close = book.as_of("BTCUSDT", "5m", 1600)

    assert [candle.close_time_ms for candle in selected_at_close] == [1299]
    assert [candle.close_time_ms for candle in selected_after_close] == [1299, 1599]
    assert book.symbols() == ("BTCUSDT",)
    assert book.timeframes("BTCUSDT") == ("5m",)


@pytest.mark.parametrize(
    "row",
    [
        _row(1000, 1299, high=100.5, close=101.0),
        _row(1000, 1299, low=101.5, close=101.0),
        _row(1000, 1299, volume=-1),
        _row(1000, 1299, closed=False),
        _row(1000, 1299, opening=float("nan")),
        _row(1000, 1299, opening=0),
    ],
)
def test_candle_book_rejects_invalid_or_unclosed_candle_rows(row):
    with pytest.raises(ReplayDataError):
        HistoricalCandleBook({"BTCUSDT": {"5m": [row]}})


def test_candle_series_rejects_out_of_order_and_overlapping_bars():
    with pytest.raises(ReplayDataError, match="strictly increasing"):
        HistoricalCandleBook({
            "BTCUSDT": {"5m": [_row(1300, 1599), _row(1000, 1299)]}
        })
    with pytest.raises(ReplayDataError, match="must not overlap"):
        HistoricalCandleBook({
            "BTCUSDT": {"5m": [_row(1000, 1399), _row(1300, 1599)]}
        })


def test_fill_model_charges_fee_on_adverse_spread_and_slippage_adjusted_fill():
    model = ReplayExecutionModel(fee_rate=0.001, slippage_rate=0.002)
    buy = model.fill(side="BUY", quantity=2, reference_price=100, spread_percent=0.2)
    sell = model.fill(side="SELL", quantity=2, reference_price=100, spread_percent=0.2)

    assert buy.fill_price == pytest.approx(100.3)
    assert sell.fill_price == pytest.approx(99.7)
    assert buy.fee == pytest.approx(0.2006)
    assert sell.fee == pytest.approx(0.1994)
    assert buy.slippage_percent == pytest.approx(0.2)


def test_fill_model_rejects_invalid_inputs():
    model = ReplayExecutionModel()
    with pytest.raises(ValueError):
        model.fill(side="SHORT", quantity=1, reference_price=100)
    with pytest.raises(ValueError):
        model.fill(side="BUY", quantity=1, reference_price=0)
    with pytest.raises(ValueError):
        model.fill(side="SELL", quantity=1, reference_price=100, spread_percent=200)


def test_long_exit_uses_open_when_market_gaps_through_stop():
    candle = ReplayCandle.from_mapping(
        "BTCUSDT", "5m",
        _row(1000, 1299, opening=94, high=98, low=93, close=96),
    )

    result = resolve_long_exit(candle, stop_price=95, take_profit_price=110)

    assert result is not None
    assert result.reason == "STOP_LOSS"
    assert result.reference_price == 94
    assert result.gap_through_stop is True
    assert result.intrabar_ambiguity is False


def test_long_exit_prefers_stop_when_both_stop_and_target_are_touched():
    candle = ReplayCandle.from_mapping(
        "BTCUSDT", "5m",
        _row(1000, 1299, opening=100, high=112, low=94, close=108),
    )

    result = resolve_long_exit(candle, stop_price=95, take_profit_price=110)

    assert result is not None
    assert result.reason == "STOP_LOSS"
    assert result.reference_price == 95
    assert result.gap_through_stop is False
    assert result.intrabar_ambiguity is True


def test_long_exit_checks_target_only_after_stop_safety():
    candle = ReplayCandle.from_mapping(
        "BTCUSDT", "5m",
        _row(1000, 1299, opening=100, high=111, low=99, close=110),
    )

    result = resolve_long_exit(candle, stop_price=95, take_profit_price=110)

    assert result is not None
    assert result.reason == "TAKE_PROFIT"
    assert result.reference_price == 110


def test_replay_clock_virtualizes_and_restores_global_time_even_after_exception():
    original = time.time
    clock = ReplayClock(1000.0)

    with pytest.raises(RuntimeError, match="test failure"):
        with clock.activate():
            assert time.time() == 1000.0
            clock.advance_to_ms(2_000_000)
            assert time.time() == 2000.0
            raise RuntimeError("test failure")

    assert time.time is original
    assert time.time() != 2000.0


def test_replay_clock_rejects_backwards_time_and_recursive_activation():
    clock = ReplayClock(1000.0)
    with pytest.raises(ValueError, match="backwards"):
        clock.advance_to(999.0)

    with clock.activate():
        with pytest.raises(RuntimeError, match="recursively"):
            with clock.activate():
                pass


def test_candle_book_rejects_duplicate_buckets_after_symbol_normalization():
    with pytest.raises(ReplayDataError, match="duplicate normalized"):
        HistoricalCandleBook({
            "btcusdt": {"5m": [_row(1000, 1299)]},
            "BTCUSDT": {"5m": [_row(2000, 2299)]},
        })


def test_candle_book_rejects_non_iterable_candle_rows_with_domain_error():
    with pytest.raises(ReplayDataError, match="must be iterable"):
        HistoricalCandleBook({"BTCUSDT": {"5m": None}})



def test_candle_book_rejects_zero_duration_candles():
    with pytest.raises(ReplayDataError, match="greater than open_time"):
        HistoricalCandleBook({
            "BTCUSDT": {"5m": [_row(1000, 1000)]}
        })


def test_replay_clock_exposes_activation_state():
    clock = ReplayClock(1000.0)
    assert clock.active is False
    with clock.activate():
        assert clock.active is True
    assert clock.active is False
