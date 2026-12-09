from __future__ import annotations

import math
import pytest

from core.venue_ticker_poller import VenueTickerPoller


class FakeTickerClient:
    def fetch_ticker(self, symbol):
        return {
            "symbol": symbol,
            "lastPrice": 100.0,
            "bidPrice": 99.9,
            "askPrice": 100.1,
            "quoteVolume": 5000.0,
        }


class FakeTickerStream:
    def __init__(self):
        self.rows = []

    def publish_ticker(self, ticker, *, transport):
        self.rows.append((dict(ticker), transport))
        return True


def test_venue_ticker_poller_publishes_symbol_scoped_rest_ticker():
    stream = FakeTickerStream()
    poller = VenueTickerPoller(
        venue="BYBIT",
        client=FakeTickerClient(),
        stream=stream,
        symbols=["BTCUSDT"],
        interval_seconds=5,
    )

    assert poller._poll_symbol("BTCUSDT") is True
    assert stream.rows[0][0]["symbol"] == "BTCUSDT"
    assert stream.rows[0][1] == "REST_POLL"
    snapshot = poller.snapshot()
    assert snapshot["requests"] == 1
    assert snapshot["updates"] == 1
    assert snapshot["errors"] == 0
    assert snapshot["symbol_count"] == 1
    assert "BTCUSDT" in snapshot["last_success_age_seconds_by_symbol"]


def test_venue_ticker_poller_rejects_mismatched_or_empty_price():
    class BadClient:
        def fetch_ticker(self, symbol):
            return {"symbol": "ETHUSDT", "lastPrice": 0}

    stream = FakeTickerStream()
    poller = VenueTickerPoller(
        venue="OKX",
        client=BadClient(),
        stream=stream,
        symbols=["BTCUSDT"],
        interval_seconds=5,
    )

    assert poller._poll_symbol("BTCUSDT") is False
    assert stream.rows == []
    snapshot = poller.snapshot()
    assert snapshot["requests"] == 1
    assert snapshot["updates"] == 0
    assert snapshot["errors"] == 1
    assert snapshot["errors_by_symbol"] == {"BTCUSDT": 1}
    assert snapshot["last_error_by_symbol"] == {"BTCUSDT": "ValueError"}


def test_venue_ticker_poller_rejects_non_finite_ticker_values():
    class InvalidTickerClient:
        def fetch_ticker(self, symbol):
            return {
                "symbol": symbol,
                "lastPrice": 100.0,
                "bidPrice": float("nan"),
                "askPrice": 100.1,
            }

    stream = FakeTickerStream()
    poller = VenueTickerPoller(
        venue="OKX", client=InvalidTickerClient(), stream=stream,
        symbols=["BTCUSDT"], interval_seconds=5,
    )
    assert poller._poll_symbol("BTCUSDT") is False
    assert stream.rows == []
    with pytest.raises(ValueError, match="finite"):
        VenueTickerPoller(
            venue="BYBIT", client=FakeTickerClient(), stream=stream,
            symbols=["BTCUSDT"], interval_seconds=float("inf"),
        )


def test_venue_ticker_poller_clamps_interval_to_conservative_bounds():
    stream = FakeTickerStream()
    too_fast = VenueTickerPoller(
        venue="BYBIT",
        client=FakeTickerClient(),
        stream=stream,
        symbols=["BTCUSDT"],
        interval_seconds=0.5,
    )
    too_slow = VenueTickerPoller(
        venue="OKX",
        client=FakeTickerClient(),
        stream=stream,
        symbols=["BTCUSDT"],
        interval_seconds=100,
    )

    assert too_fast.interval_seconds == 5.0
    assert too_slow.interval_seconds == 30.0

def test_venue_ticker_poller_does_not_burst_after_one_slow_request(monkeypatch):
    import core.venue_ticker_poller as poller_module

    class FakeClock:
        now = 0.0

        def monotonic(self):
            return self.now

    clock = FakeClock()
    starts = []

    class FakeStop:
        def __init__(self):
            self.stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, seconds):
            clock.now += max(0.0, seconds)
            # Stop after the first complete cycle, at its cycle-boundary wait.
            if len(starts) >= 4:
                self.stopped = True
                return True
            return False

    monkeypatch.setattr(poller_module.time, "monotonic", clock.monotonic)
    poller = VenueTickerPoller(
        venue="BYBIT",
        client=FakeTickerClient(),
        stream=FakeTickerStream(),
        symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"],
        interval_seconds=8.0,
    )
    poller._stop = FakeStop()

    def slow_first_request(symbol):
        starts.append((symbol, clock.now))
        clock.now += 5.0 if len(starts) == 1 else 0.1
        return True

    monkeypatch.setattr(poller, "_poll_symbol", slow_first_request)
    poller._run()

    assert [symbol for symbol, _ in starts] == [
        "BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"
    ]
    spacing = poller.interval_seconds / 4
    assert starts[1][1] - starts[0][1] >= spacing
    assert starts[2][1] - starts[1][1] >= spacing
    assert starts[3][1] - starts[2][1] >= spacing
    assert [round(at, 2) for _, at in starts] == [0.0, 5.0, 7.0, 9.0]

