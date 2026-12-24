from __future__ import annotations

import time

from trade_manager.correlation_provider import KlineCorrelationProvider
from trade_manager.models import Position, PositionSide, PositionStatus
from trade_manager.repository import PositionRepository


def _open_position(symbol: str = "BTCUSDT") -> Position:
    return Position(
        position_id=f"POS-{symbol}",
        symbol=symbol,
        side=PositionSide.LONG,
        status=PositionStatus.OPEN,
        quantity=1.0,
        entry_price=100.0,
        current_price=100.0,
        stop_loss=90.0,
        take_profit=None,
    )


def _closed_candles(
    values: list[float],
    *,
    latest_age_seconds: float = 30.0,
    latest_close_time_ms: int | None = None,
):
    now_ms = time.time() * 1000.0
    latest_close = (
        int(latest_close_time_ms)
        if latest_close_time_ms is not None
        else int(now_ms - latest_age_seconds * 1000.0)
    )
    interval_ms = 300_000
    rows = []
    for index, value in enumerate(values):
        close_time = latest_close - (len(values) - index - 1) * interval_ms
        open_time = close_time - interval_ms + 1
        rows.append({
            "open_time": open_time,
            "close_time": close_time,
            "close": value,
            "is_closed": True,
        })
    return rows


def test_returns_rolling_return_correlation_for_active_venue_positions():
    repository = PositionRepository()
    repository.add(_open_position())
    base = [100.0 + index + (index % 5) * 0.25 for index in range(70)]
    shared_close_time = int(time.time() * 1000.0 - 30_000.0)
    histories = {
        "ETHUSDT": _closed_candles(base, latest_close_time_ms=shared_close_time),
        "BTCUSDT": _closed_candles(
            [value * 1.7 for value in base],
            latest_close_time_ms=shared_close_time,
        ),
    }
    provider = KlineCorrelationProvider(
        repository=repository,
        candle_loader=lambda symbol: histories.get(symbol, []),
        lookback_candles=50,
        minimum_observations=30,
    )

    score = provider.get_score("ETHUSDT")

    assert score is not None
    assert score > 0.99


def test_ignores_forming_candles_when_calculating_correlation():
    repository = PositionRepository()
    repository.add(_open_position())
    base = [100.0 + index + (index % 5) * 0.25 for index in range(70)]
    active = {
        "open_time": int(time.time() * 1000.0),
        "close_time": int(time.time() * 1000.0) + 300_000,
        "close": 9999.0,
        "is_closed": False,
    }
    shared_close_time = int(time.time() * 1000.0 - 30_000.0)
    histories = {
        "ETHUSDT": _closed_candles(base, latest_close_time_ms=shared_close_time) + [active],
        "BTCUSDT": _closed_candles(
            [value * 1.7 for value in base],
            latest_close_time_ms=shared_close_time,
        ) + [active],
    }
    provider = KlineCorrelationProvider(
        repository=repository,
        candle_loader=lambda symbol: histories.get(symbol, []),
        lookback_candles=50,
        minimum_observations=30,
    )

    score = provider.get_score("ETHUSDT")

    assert score is not None
    assert score > 0.99


def test_returns_unavailable_when_latest_closed_candles_are_stale():
    repository = PositionRepository()
    repository.add(_open_position())
    base = [100.0 + index + (index % 5) * 0.25 for index in range(70)]
    shared_close_time = int(time.time() * 1000.0 - 600_000.0)
    histories = {
        "ETHUSDT": _closed_candles(
            base,
            latest_close_time_ms=shared_close_time,
        ),
        "BTCUSDT": _closed_candles(
            [value * 1.7 for value in base],
            latest_close_time_ms=shared_close_time,
        ),
    }
    provider = KlineCorrelationProvider(
        repository=repository,
        candle_loader=lambda symbol: histories.get(symbol, []),
        lookback_candles=50,
        minimum_observations=30,
        maximum_latest_candle_age_seconds=330.0,
    )

    assert provider.get_score("ETHUSDT") is None


def test_returns_zero_without_loading_data_when_no_other_positions_are_open():
    repository = PositionRepository()
    calls = []
    provider = KlineCorrelationProvider(
        repository=repository,
        candle_loader=lambda symbol: calls.append(symbol) or [],
    )

    assert provider.get_score("ETHUSDT") == 0.0
    assert calls == []
