from __future__ import annotations

import io
import urllib.error
from email.message import Message

import pytest

import market_data_relay.tools.binance_market_data_relay as relay
from market_data_relay.tools.binance_market_data_relay import DEFAULT_LIMITS, RelayError, SYMBOLS, build_snapshot


def _raw_candle(open_time: int, close_time: int, close: str = "100.0") -> list:
    return [
        open_time, "99.0", "101.0", "98.0", close, "1000.0", close_time,
        "100000.0", 100, "500.0", "50000.0", "0",
    ]


def test_build_snapshot_covers_22_symbols_and_four_intervals() -> None:
    ticker_rows = [{"symbol": s, "lastPrice": "100.0"} for s in SYMBOLS]
    candles = {
        s: {
            tf: [_raw_candle(1_000 + i * 10, 1_005 + i * 10) for i in range(100)]
            for tf in ("5m", "15m", "1h", "4h")
        }
        for s in SYMBOLS
    }

    snapshot = build_snapshot(
        now_ms=2_000_000,
        ticker_rows=ticker_rows,
        candles=candles,
        limits={"5m": 100, "15m": 100, "1h": 100, "4h": 100},
    )

    assert snapshot["symbol_count"] == 22
    assert len(snapshot["symbols"]) == 22
    assert set(snapshot["symbols"]["BTCUSDT"]["klines"]) == {"5m", "15m", "1h", "4h"}
    assert len(snapshot["symbols"]["BTCUSDT"]["klines"]["5m"]) == 100



def test_default_snapshot_limits_request_one_extra_forming_candle() -> None:
    # The last row returned by Binance may still be forming and is excluded
    # from history, so the Relay must request one more than each client depth.
    assert DEFAULT_LIMITS == {"5m": 301, "15m": 151, "1h": 61, "4h": 61}


def test_default_snapshot_retains_exact_closed_history_for_all_intervals() -> None:
    ticker_rows = [{"symbol": symbol, "lastPrice": "100.0"} for symbol in SYMBOLS]
    now_ms = 2_000_000_000
    closed_depth = {"5m": 300, "15m": 150, "1h": 60, "4h": 60}
    candles = {}
    for symbol in SYMBOLS:
        candles[symbol] = {}
        for interval, count in closed_depth.items():
            rows = [
                _raw_candle(
                    1_000_000_000 + index * 10_000,
                    1_000_000_999 + index * 10_000,
                )
                for index in range(count)
            ]
            # The final REST row is the active candle and must not count
            # toward the closed history sent to clients.
            active_open = now_ms - 1_000
            rows.append(_raw_candle(active_open, now_ms + 1_000))
            candles[symbol][interval] = rows

    snapshot = build_snapshot(
        now_ms=now_ms,
        ticker_rows=ticker_rows,
        candles=candles,
    )

    for symbol in SYMBOLS:
        for interval, expected in closed_depth.items():
            rows = snapshot["symbols"][symbol]["klines"][interval]
            assert len(rows) == expected
            assert all(int(row["close_time"]) < now_ms for row in rows)


def test_default_snapshot_keeps_300_closed_5m_candles_when_rest_includes_open_bar() -> None:
    assert DEFAULT_LIMITS["5m"] == 301

    ticker_rows = [{"symbol": symbol, "lastPrice": "100.0"} for symbol in SYMBOLS]
    now_ms = 2_000_000_000
    candles = {}
    for symbol in SYMBOLS:
        candles[symbol] = {}
        for interval in ("5m", "15m", "1h", "4h"):
            rows = [
                _raw_candle(1_000_000_000 + index * 300_000, 1_000_000_299 + index * 300_000)
                for index in range(300 if interval == "5m" else 100)
            ]
            if interval == "5m":
                open_time = now_ms - 100_000
                rows.append(_raw_candle(open_time, open_time + 299_999))
            candles[symbol][interval] = rows

    snapshot = build_snapshot(
        now_ms=now_ms,
        ticker_rows=ticker_rows,
        candles=candles,
    )

    for symbol in SYMBOLS:
        closed_5m = snapshot["symbols"][symbol]["klines"]["5m"]
        assert len(closed_5m) == 300
        assert all(int(row["close_time"]) < now_ms for row in closed_5m)
        assert closed_5m[-1]["open_time"] == 1_000_000_000 + 299 * 300_000

def test_build_snapshot_rejects_missing_ticker() -> None:
    ticker_rows = [{"symbol": s, "lastPrice": "100.0"} for s in SYMBOLS[:-1]]
    candles = {
        s: {
            tf: [_raw_candle(1_000 + i * 10, 1_005 + i * 10) for i in range(100)]
            for tf in ("5m", "15m", "1h", "4h")
        }
        for s in SYMBOLS
    }

    with pytest.raises(RelayError, match="Ticker coverage incomplete"):
        build_snapshot(
            now_ms=2_000_000,
            ticker_rows=ticker_rows,
            candles=candles,
            limits={"5m": 100, "15m": 100, "1h": 100, "4h": 100},
        )



def test_rest_request_fails_over_to_public_market_data_host_after_access_error(monkeypatch):
    calls = []
    primary_host = relay.BASE_URL
    fallback_host = relay.FALLBACK_BASE_URL
    monkeypatch.setattr(relay, "_ACTIVE_BASE_URL", primary_host)

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(primary_host):
            raise urllib.error.HTTPError(
                request.full_url,
                451,
                "Unavailable For Legal Reasons",
                Message(),
                io.BytesIO(b"regional restriction"),
            )
        assert request.full_url.startswith(fallback_host)
        return io.BytesIO(b'{"status":"ok"}')

    monkeypatch.setattr(relay.urllib.request, "urlopen", fake_urlopen)

    assert relay._request_json("/api/v3/ping", {}, attempts=1) == {"status": "ok"}
    assert len(calls) == 2
    assert calls[0].startswith(primary_host)
    assert calls[1].startswith(fallback_host)
    assert relay._ACTIVE_BASE_URL == fallback_host


def test_rest_request_prefers_last_successful_fallback_host(monkeypatch):
    calls = []
    monkeypatch.setattr(relay, "_ACTIVE_BASE_URL", relay.FALLBACK_BASE_URL)

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        return io.BytesIO(b'{"status":"ok"}')

    monkeypatch.setattr(relay.urllib.request, "urlopen", fake_urlopen)

    assert relay._request_json("/api/v3/ping", {}, attempts=1) == {"status": "ok"}
    assert len(calls) == 1
    assert calls[0].startswith(relay.FALLBACK_BASE_URL)


@pytest.mark.parametrize("status_code", [418, 429])
def test_rest_request_does_not_fail_over_after_ban_or_rate_limit(status_code, monkeypatch):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(
            request.full_url,
            status_code,
            "Rate limited",
            Message(),
            io.BytesIO(b"rate limited"),
        )

    monkeypatch.setattr(relay, "_ACTIVE_BASE_URL", relay.BASE_URL)
    monkeypatch.setattr(relay.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(RelayError, match=f"HTTP {status_code}"):
        relay._request_json("/api/v3/ping", {}, attempts=2)

    assert len(calls) == 1

@pytest.mark.parametrize("bad_price", ["NaN", "Infinity", "-Infinity"])
def test_build_snapshot_rejects_non_finite_ticker_price(bad_price):
    ticker_rows = [{"symbol": s, "lastPrice": "100.0"} for s in SYMBOLS]
    ticker_rows[0]["lastPrice"] = bad_price
    candles = {
        s: {
            tf: [_raw_candle(1_000 + i * 10, 1_005 + i * 10) for i in range(100)]
            for tf in ("5m", "15m", "1h", "4h")
        }
        for s in SYMBOLS
    }
    with pytest.raises(RelayError, match="invalid ticker"):
        build_snapshot(
            now_ms=2_000_000, ticker_rows=ticker_rows,
            candles=candles, limits={"5m": 100, "15m": 100, "1h": 100, "4h": 100},
        )


@pytest.mark.parametrize("field,value", [
    (4, "NaN"),  # close
    (2, "Infinity"),  # high
    (5, "-1"),  # volume
    (7, "NaN"),  # quote volume
])
def test_build_snapshot_rejects_non_finite_or_negative_closed_candle_fields(field, value):
    ticker_rows = [{"symbol": s, "lastPrice": "100.0"} for s in SYMBOLS]
    candles = {
        s: {
            tf: [_raw_candle(1_000 + i * 10, 1_005 + i * 10) for i in range(100)]
            for tf in ("5m", "15m", "1h", "4h")
        }
        for s in SYMBOLS
    }
    candles[SYMBOLS[0]]["5m"][0][field] = value
    with pytest.raises(RelayError):
        build_snapshot(
            now_ms=2_000_000, ticker_rows=ticker_rows,
            candles=candles, limits={"5m": 100, "15m": 100, "1h": 100, "4h": 100},
        )


def test_build_snapshot_rejects_inconsistent_ohlc_and_duplicate_tickers():
    ticker_rows = [{"symbol": s, "lastPrice": "100.0"} for s in SYMBOLS]
    candles = {
        s: {
            tf: [_raw_candle(1_000 + i * 10, 1_005 + i * 10) for i in range(100)]
            for tf in ("5m", "15m", "1h", "4h")
        }
        for s in SYMBOLS
    }
    candles[SYMBOLS[0]]["5m"][0][2] = "97.0"
    with pytest.raises(RelayError, match="inconsistent OHLC"):
        build_snapshot(
            now_ms=2_000_000, ticker_rows=ticker_rows,
            candles=candles, limits={"5m": 100, "15m": 100, "1h": 100, "4h": 100},
        )

    duplicate_tickers = ticker_rows + [dict(ticker_rows[0])]
    with pytest.raises(RelayError, match="duplicate ticker"):
        build_snapshot(
            now_ms=2_000_000, ticker_rows=duplicate_tickers,
            candles=candles, limits={"5m": 100, "15m": 100, "1h": 100, "4h": 100},
        )


def test_retry_after_nan_does_not_create_non_finite_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(relay.time, "sleep", sleeps.append)
    monkeypatch.setattr(relay.random, "uniform", lambda low, high: 0.0)

    def fake_urlopen(request, timeout):
        headers = Message()
        headers["Retry-After"] = "NaN"
        raise urllib.error.HTTPError(request.full_url, 503, "temporarily unavailable", headers, io.BytesIO(b""))

    monkeypatch.setattr(relay.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RelayError, match="HTTP 429"):
        relay._request_json("/api/v3/ping", {}, attempts=2)
    assert sleeps == [5.0]
