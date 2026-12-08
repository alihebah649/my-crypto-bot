from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import requests

import shadow_main


def http_error(status: int, retry_after: str | None = None) -> requests.HTTPError:
    response = SimpleNamespace(status_code=status, headers={})
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    error = requests.HTTPError(f"HTTP {status}")
    error.response = response
    return error


def reset_guard() -> None:
    shadow_main._binance_block_until = 0.0
    shadow_main._binance_backoff_seconds = 300.0
    shadow_main._binance_guard.update(
        {
            "state": "READY",
            "status_code": None,
            "blocked_until": 0.0,
            "retry_after_seconds": 0.0,
            "last_error": None,
            "last_path": None,
        }
    )
    with shadow_main._kline_cache_lock:
        shadow_main._kline_cache.clear()


def test_429_activates_guard_and_blocks_immediate_retry():
    reset_guard()
    calls = []

    def fail_once(symbols=None):
        calls.append("request")
        raise http_error(429, "17")

    with patch.object(shadow_main, "_BYBIT_MARKET_DATA_ENABLED", False),          patch.object(shadow_main, "_original_fetch_24h_tickers", side_effect=fail_once):
        assert shadow_main._guarded_fetch_24h_tickers() == {}
        assert shadow_main._guarded_fetch_24h_tickers() == {}

    assert calls == ["request"]
    assert shadow_main._binance_guard["state"] == "BLOCKED"
    assert shadow_main._binance_guard["status_code"] == 429
    assert shadow_main._binance_guard["retry_after_seconds"] == 17.0
    assert shadow_main._market_data_guard_snapshot()["blocked"] is True


def test_418_uses_retry_after_and_increases_future_backoff():
    reset_guard()

    with patch.object(shadow_main, "_BYBIT_MARKET_DATA_ENABLED", False),          patch.object(
            shadow_main,
            "_original_fetch_24h_tickers",
            side_effect=http_error(418, "120"),
         ):
        assert shadow_main._guarded_fetch_24h_tickers() == {}

    assert shadow_main._binance_guard["status_code"] == 418
    assert shadow_main._binance_guard["retry_after_seconds"] == 120.0
    assert shadow_main._binance_backoff_seconds >= 120.0


def test_guard_expires_and_allows_request_again():
    reset_guard()
    shadow_main._binance_block_until = 100.0
    shadow_main._binance_guard["state"] = "BLOCKED"

    with patch.object(shadow_main.time, "time", return_value=100.1):
        assert shadow_main._binance_guard_active() is False

    assert shadow_main._binance_guard["state"] == "READY"


def test_kline_429_blocks_follow_up_requests_without_hammering_binance():
    reset_guard()
    calls = []

    def fail_once(symbol, interval, limit):
        calls.append((symbol, interval, limit))
        raise http_error(429, "30")

    with patch.object(shadow_main, "_original_fetch_klines", side_effect=fail_once):
        assert shadow_main._guarded_fetch_klines("ADAUSDT", "5m", 60) == []
        assert shadow_main._guarded_fetch_klines("ADAUSDT", "5m", 60) == []

    assert calls == [("ADAUSDT", "5m", 60)]
    assert shadow_main._market_data_guard_snapshot()["blocked"] is True


def _valid_bar(timestamp: int, close: float = 100.0) -> dict:
    return {
        "open_time": timestamp,
        "close_time": timestamp + 299_999,
        "open": close,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": 10.0,
    }


def test_kline_cache_avoids_second_exchange_request_when_healthy():
    reset_guard()
    calls = []

    def succeed(symbol, interval, limit):
        calls.append((symbol, interval, limit))
        return [_valid_bar(1_700_000_000_000)]

    with patch.object(shadow_main, "_original_fetch_klines", side_effect=succeed):
        first = shadow_main._guarded_fetch_klines("ADAUSDT", "5m", 60)
        second = shadow_main._guarded_fetch_klines("ADAUSDT", "5m", 60)

    assert first == second == [_valid_bar(1_700_000_000_000)]
    assert calls == [("ADAUSDT", "5m", 60)]


def test_btc_crash_guard_reuses_current_cycle_mtf_hourly_series():
    reset_guard()
    hourly = [
        _valid_bar(1_700_000_000_000 + index * 3_600_000, 100.0 + index)
        for index in range(60)
    ]

    with patch.object(shadow_main, "_mtf_candles", {"BTCUSDT": {"1h": hourly}}):
        with patch.object(
            shadow_main,
            "_original_fetch_klines",
            side_effect=AssertionError("redundant BTC 1h REST request"),
        ):
            rows = shadow_main._guarded_fetch_klines("BTCUSDT", "1h", 6)

    assert rows == hourly[-6:]
    assert rows is not hourly
    assert rows[0] is not hourly[-6]
    assert rows[-1]["open_time"] == hourly[-1]["open_time"]


def test_btc_crash_guard_preserves_existing_fetch_when_mtf_history_is_short():
    reset_guard()
    short_hourly = [
        _valid_bar(1_700_000_000_000 + index * 3_600_000, 100.0 + index)
        for index in range(5)
    ]
    fetched = [
        _valid_bar(1_700_000_000_000 + index * 3_600_000, 200.0 + index)
        for index in range(6)
    ]
    calls = []

    def succeed(symbol, interval, limit):
        calls.append((symbol, interval, limit))
        return fetched

    with patch.object(
        shadow_main,
        "_mtf_candles",
        {"BTCUSDT": {"1h": short_hourly}},
    ), patch.object(
        shadow_main._legacy,
        "market_data_manager",
        None,
    ), patch.object(
        shadow_main._legacy,
        "_market_data_kline_refresh_symbols",
        None,
        create=True,
    ), patch.object(
        shadow_main,
        "_original_fetch_klines",
        side_effect=succeed,
    ):
        rows = shadow_main._guarded_fetch_klines("BTCUSDT", "1h", 6)

    assert rows == fetched
    assert calls == [("BTCUSDT", "1h", 6)]


def test_binance_metrics_exposes_own_traffic_separately_from_ip_wide_weight():
    import sitecustomize

    now = 10_000.0
    with sitecustomize._BINANCE_METRICS_LOCK:
        old_events = list(sitecustomize._BINANCE_METRICS_EVENTS)
        old_last_weight = sitecustomize._BINANCE_METRICS_LAST_WEIGHT_1M
        sitecustomize._BINANCE_METRICS_EVENTS.clear()
        sitecustomize._BINANCE_METRICS_EVENTS.append({
            "at": now - 10.0,
            "path": "/api/v3/ticker/24hr",
            "synthetic": False,
        })
        sitecustomize._BINANCE_METRICS_EVENTS.append({
            "at": now - 5.0,
            "path": "/api/v3/klines",
            "synthetic": False,
        })
        sitecustomize._BINANCE_METRICS_EVENTS.append({
            "at": now - 4.0,
            "path": "/api/v3/ticker/24hr",
            "synthetic": True,
        })
        sitecustomize._BINANCE_METRICS_LAST_WEIGHT_1M = 6120
    try:
        rolling = sitecustomize._rolling_binance_request_diagnostics(now)
        assert rolling["own_real_requests"] == 2
        assert rolling["own_requests_by_path"] == {
            "/api/v3/ticker/24hr": 1,
            "/api/v3/klines": 1,
        }
        assert rolling["own_estimated_known_weight"] == 4
        assert rolling["last_observed_ip_weight_1m"] == 6120
        assert rolling["ip_weight_over_limit"] is True
    finally:
        with sitecustomize._BINANCE_METRICS_LOCK:
            sitecustomize._BINANCE_METRICS_EVENTS.clear()
            sitecustomize._BINANCE_METRICS_EVENTS.extend(old_events)
            sitecustomize._BINANCE_METRICS_LAST_WEIGHT_1M = old_last_weight


def test_paper_market_data_uses_dedicated_public_market_data_endpoint(monkeypatch):
    import shadow_main_legacy

    captured = {}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured.update({"url": url, "params": params, "headers": headers, "timeout": timeout})
        return _Response()

    monkeypatch.setattr(shadow_main_legacy.requests, "get", fake_get)
    shadow_main_legacy.BINANCE_MARKET_DATA_REST = "https://data-api.binance.vision"
    assert shadow_main_legacy._binance_get("/api/v3/klines", {"symbol": "BTCUSDT"}) == {"ok": True}
    assert captured["url"] == "https://data-api.binance.vision/api/v3/klines"
    assert captured["url"] != "https://api.binance.com/api/v3/klines"

def test_outer_ticker_cache_uses_active_ws_aware_provider_before_direct_rest():
    reset_guard()
    with shadow_main._ticker_cache_lock:
        shadow_main._ticker_cache = None
        shadow_main._ticker_cache_hits = 0
        shadow_main._ticker_cache_misses = 0
        shadow_main._ticker_cache_stale_uses = 0
        shadow_main._ticker_cache_stale_active = False
        shadow_main._ticker_stale_symbols = set()

    symbols = tuple(shadow_main.TRADING_SYMBOLS)
    calls = []

    def active_provider(requested=None):
        calls.append(tuple(requested or ()))
        return {
            symbol: {
                "symbol": symbol,
                "lastPrice": 100.0,
                "bidPrice": 99.9,
                "askPrice": 100.1,
                "quoteVolume": 1_000_000.0,
                "market_data_source": "BINANCE",
                "market_data_transport": "WEBSOCKET",
            }
            for symbol in symbols
        }

    with patch.object(
        shadow_main,
        "_paper_original_24h_tickers",
        side_effect=active_provider,
    ), patch.object(
        shadow_main,
        "_guarded_fetch_24h_tickers",
        side_effect=AssertionError(
            "outer ticker cache must not bypass the active provider"
        ),
    ):
        result = shadow_main._guarded_fetch_24h_tickers_with_cache()

    assert set(result) == set(symbols)
    assert calls == [symbols]
    assert shadow_main._ticker_cache_snapshot()["fresh"] is True


def test_market_health_treats_expired_rate_limit_as_up_when_data_is_available(monkeypatch):
    # A previously detected outage has recovered; an expired historical 429
    # must produce the single healthy recovery notification.
    shadow_main._MARKET_HEALTH_STATE = "MARKET DATA DOWN"
    sent = []

    monkeypatch.setattr(
        shadow_main,
        "_market_data_guard_snapshot",
        lambda: {
            "status_code": 429,
            "blocked": False,
            "last_path": "/api/v3/ticker/24hr",
            "blocked_for_seconds": 0.0,
            "kline_cache_entries": 89,
        },
    )
    monkeypatch.setattr(
        shadow_main,
        "_selected_venue_websocket_snapshot",
        lambda: (
            "BINANCE",
            {
                "available": True,
                "transport": "EXTERNAL_RELAY",
                "connected": True,
                "event_stream_healthy": True,
                "symbols_with_latest_kline": 88,
                "expected_kline_streams": 88,
                "tickers_with_latest": 22,
                "expected_tickers": 22,
                "last_event_age_seconds": 0.02,
                "runtime_integration": {
                    "kline_history_keys": 88,
                    "kline_history_rows": 8448,
                },
            },
        ),
    )
    monkeypatch.setattr(shadow_main._legacy, "latest_scores", {f"S{i}": {} for i in range(22)})
    monkeypatch.setattr(
        shadow_main._legacy,
        "send_telegram_message",
        lambda message: sent.append(message) or True,
    )

    shadow_main._observe_market_health()

    assert len(sent) == 1
    assert "State: MARKET DATA UP" in sent[0]
    assert "BINANCE RATE LIMIT 429" not in sent[0]


def test_market_health_reports_429_only_while_guard_is_active(monkeypatch):
    # A healthy baseline has already been established; this is a real outage.
    shadow_main._MARKET_HEALTH_STATE = "MARKET DATA UP"
    sent = []

    monkeypatch.setattr(
        shadow_main,
        "_market_data_guard_snapshot",
        lambda: {
            "status_code": 429,
            "blocked": True,
            "last_path": "/api/v3/ticker/24hr",
            "blocked_for_seconds": 17.0,
            "kline_cache_entries": 89,
        },
    )
    monkeypatch.setattr(shadow_main._legacy, "latest_scores", {f"S{i}": {} for i in range(22)})
    monkeypatch.setattr(
        shadow_main._legacy,
        "send_telegram_message",
        lambda message: sent.append(message) or True,
    )

    shadow_main._observe_market_health()

    assert len(sent) == 1
    assert "State: BINANCE RATE LIMIT 429" in sent[0]
    assert "Retry in: 17s" in sent[0]

def test_market_health_suppresses_startup_warmup_until_healthy_baseline(monkeypatch):
    shadow_main._MARKET_HEALTH_STATE = "UNKNOWN"
    sent = []

    monkeypatch.setattr(
        shadow_main,
        "_market_data_guard_snapshot",
        lambda: {
            "status_code": None,
            "blocked": False,
            "last_path": None,
            "blocked_for_seconds": 0.0,
            "kline_cache_entries": 0,
        },
    )
    monkeypatch.setattr(
        shadow_main,
        "_selected_venue_websocket_snapshot",
        lambda: ("BINANCE", {"available": False, "connected": False}),
    )
    monkeypatch.setattr(shadow_main._legacy, "latest_scores", {})
    monkeypatch.setattr(
        shadow_main._legacy,
        "send_telegram_message",
        lambda message: sent.append(message) or True,
    )

    shadow_main._observe_market_health()

    assert sent == []
    assert shadow_main._MARKET_HEALTH_STATE == "UNKNOWN"

