from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from trade_manager.correlation_provider import KlineCorrelationProvider
from trade_manager.models import PositionStatus


class _Repository:
    def __init__(self, positions):
        self._positions = list(positions)

    def get_open_positions(self):
        return list(self._positions)


def _closed_rows(*, count: int = 35, base: float = 100.0, now_ms: int | None = None):
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    interval_ms = 5 * 60 * 1000
    rows = []
    for index in range(count):
        open_time = now_ms - (count - index + 2) * interval_ms
        close = base + index * 0.75 + (index % 4) * 0.03
        rows.append(
            {
                "open_time": open_time,
                "close_time": open_time + interval_ms - 1,
                "close": close,
                "is_closed": True,
            }
        )
    return rows


def test_correlation_uses_only_closed_5m_candles():
    anchor_ms = int(time.time() * 1000)
    history = {
        "ETHUSDT": _closed_rows(base=100.0, now_ms=anchor_ms),
        "BTCUSDT": _closed_rows(base=100.0, now_ms=anchor_ms),
    }
    # A forming candle with an extreme price must not affect the correlation.
    future_open = anchor_ms - 30_000
    interval_ms = 5 * 60 * 1000
    history["ETHUSDT"].append(
        {
            "open_time": future_open,
            "close_time": future_open + interval_ms - 1,
            "close": 50_000.0,
            "is_closed": False,
        }
    )
    history["BTCUSDT"].append(
        {
            "open_time": future_open,
            "close_time": future_open + interval_ms - 1,
            "close": 1.0,
            "is_closed": False,
        }
    )
    calls = []

    def loader(symbol: str):
        calls.append(symbol)
        return history.get(symbol, [])

    provider = KlineCorrelationProvider(
        repository=_Repository(
            [SimpleNamespace(symbol="BTCUSDT", status=PositionStatus.OPEN)]
        ),
        candle_loader=loader,
        lookback_candles=30,
        minimum_observations=30,
    )

    score = provider.get_score("ETHUSDT")

    assert score == pytest.approx(1.0, abs=1e-9)
    assert calls == ["ETHUSDT", "BTCUSDT"]


def test_correlation_fails_closed_when_an_active_symbol_lacks_closed_history():
    provider = KlineCorrelationProvider(
        repository=_Repository(
            [SimpleNamespace(symbol="BTCUSDT", status=PositionStatus.OPEN)]
        ),
        candle_loader=lambda symbol: (
            _closed_rows() if symbol == "ETHUSDT" else []
        ),
        lookback_candles=30,
        minimum_observations=30,
    )

    assert provider.get_score("ETHUSDT") is None


def test_correlation_returns_zero_when_no_other_position_is_open():
    provider = KlineCorrelationProvider(
        repository=_Repository([]),
        candle_loader=lambda _symbol: pytest.fail("no series should be requested"),
        lookback_candles=30,
        minimum_observations=30,
    )

    assert provider.get_score("ETHUSDT") == 0.0
