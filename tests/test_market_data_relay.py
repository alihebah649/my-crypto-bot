from __future__ import annotations

import asyncio
import json
import time

import pytest

from market_data_relay.app import (
    CLIENT_HISTORY_LIMITS,
    RelayState,
    _snapshot_is_valid,
    _env_seconds,
    authorized,
    compact_snapshot,
)
from tools.binance_market_data_relay import INTERVALS, SYMBOLS


def _snapshot(rows_per_interval: int = 320) -> dict:
    symbols = {}
    generated_ms = int(time.time() * 1000)
    for symbol in SYMBOLS:
        ticker = {
            "symbol": symbol,
            "lastPrice": "100.0",
            "bidPrice": "99.9",
            "askPrice": "100.1",
            "quoteVolume": "1000000",
            "priceChangePercent": "1.0",
        }
        klines = {}
        for interval in INTERVALS:
            rows = []
            for index in range(rows_per_interval):
                open_time = (index + 1) * 60_000
                rows.append({
                    "open_time": open_time,
                    "open": "100",
                    "high": "101",
                    "low": "99",
                    "close": "100.5",
                    "volume": "10",
                    "close_time": open_time + 59_999,
                    "quote_volume": "1000",
                    "trade_count": 10,
                    "taker_buy_base_volume": "5",
                    "taker_buy_quote_volume": "500",
                })
            klines[interval] = rows
        symbols[symbol] = {"ticker": ticker, "klines": klines}
    return {
        "schema_version": 1,
        "source": "binance_spot_public_rest",
        "generated_at": "2026-10-11T00:00:00+00:00",
        "generated_at_ms": generated_ms,
        "symbol_count": len(SYMBOLS),
        "symbols": symbols,
    }


def test_bearer_auth_rejects_missing_wrong_and_short_tokens():
    secret = "a" * 64
    assert authorized(f"Bearer {secret}", secret)
    assert not authorized(None, secret)
    assert not authorized("Basic abc", secret)
    assert not authorized(f"Bearer {'b' * 64}", secret)
    assert not authorized(f"Bearer {'a' * 64}", "short")


def test_compact_snapshot_limits_depth_and_preserves_full_universe():
    payload = compact_snapshot(_snapshot(rows_per_interval=320))
    assert payload["symbol_count"] == 22
    assert set(payload["symbols"]) == set(SYMBOLS)
    for symbol in SYMBOLS:
        for interval, limit in CLIENT_HISTORY_LIMITS.items():
            assert len(payload["symbols"][symbol]["klines"][interval]) == limit


def test_short_legacy_persisted_snapshot_is_rejected_for_full_5m_history():
    legacy_snapshot = _snapshot(rows_per_interval=299)
    assert _snapshot_is_valid(legacy_snapshot) is False

    full_snapshot = _snapshot(rows_per_interval=320)
    assert _snapshot_is_valid(full_snapshot) is True


def test_closed_kline_event_updates_history_but_open_kline_does_not():
    state = RelayState(token="s" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state.snapshot = _snapshot(rows_per_interval=5)
    symbol = SYMBOLS[0]
    baseline = len(state.snapshot["symbols"][symbol]["klines"]["5m"])
    event = {
        "stream": f"{symbol.lower()}@kline_5m",
        "data": {
            "e": "kline",
            "E": 1_700_001_000_500,
            "s": symbol,
            "k": {
                "t": 1_700_001_000_000,
                "T": 1_700_001_299_999,
                "i": "5m",
                "o": "100",
                "h": "102",
                "l": "99",
                "c": "101",
                "v": "25",
                "q": "2525",
                "n": 12,
                "V": "12",
                "Q": "1212",
                "x": False,
            },
        },
    }
    state._apply_market_event(json.dumps(event))
    assert len(state.snapshot["symbols"][symbol]["klines"]["5m"]) == baseline

    event["data"]["k"]["x"] = True
    state._apply_market_event(json.dumps(event))
    rows = state.snapshot["symbols"][symbol]["klines"]["5m"]
    assert len(rows) == baseline + 1
    assert rows[-1]["_relay_transport"] == "WEBSOCKET"
    assert rows[-1]["close"] == "101"
    assert state._closed_candle_count == 1


def test_rest_refresh_merge_does_not_overwrite_newer_live_candle():
    state = RelayState(token="s" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    old = _snapshot(rows_per_interval=5)
    symbol = SYMBOLS[0]
    old_row = dict(old["symbols"][symbol]["klines"]["5m"][-1])
    old_row.update({"close": "999", "_relay_transport": "WEBSOCKET"})
    old["symbols"][symbol]["klines"]["5m"][-1] = old_row
    state.snapshot = old

    fresh = _snapshot(rows_per_interval=5)
    fresh["symbols"][symbol]["klines"]["5m"][-1]["close"] = "111"
    state._merge_rest_snapshot(fresh)
    rows = state.snapshot["symbols"][symbol]["klines"]["5m"]
    assert rows[-1]["close"] == "999"
    assert rows[-1]["_relay_transport"] == "WEBSOCKET"



@pytest.mark.parametrize(
    "event_age_seconds,expected_price,expect_websocket",
    [
        (10.0, "99.5", True),
        (60.0, "101.0", False),
    ],
)
def test_rest_refresh_preserves_only_fresh_websocket_tickers(
    event_age_seconds, expected_price, expect_websocket
):
    state = RelayState(token="t" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    old = _snapshot(rows_per_interval=5)
    fresh = _snapshot(rows_per_interval=5)
    symbol = SYMBOLS[0]
    now_ms = int(time.time() * 1000)

    old["symbols"][symbol]["ticker"].update({
        "lastPrice": "99.5",
        "_relay_transport": "WEBSOCKET",
        "_relay_event_time_ms": now_ms - int(event_age_seconds * 1000),
    })
    fresh["symbols"][symbol]["ticker"]["lastPrice"] = "101.0"
    state.snapshot = old

    state._merge_rest_snapshot(fresh)

    ticker = state.snapshot["symbols"][symbol]["ticker"]
    assert ticker["lastPrice"] == expected_price
    assert (ticker.get("_relay_transport") == "WEBSOCKET") is expect_websocket


def test_live_candle_update_does_not_reset_rest_refresh_clock():
    state = RelayState(token="r" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state._merge_rest_snapshot(_snapshot(rows_per_interval=320))
    rest_refresh_time = state.last_rest_refresh_at
    rest_refresh_ms = int(rest_refresh_time * 1000)

    now_ms = int(time.time() * 1000)
    symbol = SYMBOLS[0]
    event = {
        "stream": f"{symbol.lower()}@kline_5m",
        "data": {
            "e": "kline",
            "E": now_ms,
            "s": symbol,
            "k": {
                "t": now_ms - 300_000,
                "T": now_ms - 1,
                "i": "5m",
                "o": "100",
                "h": "102",
                "l": "99",
                "c": "101",
                "v": "25",
                "q": "2525",
                "n": 12,
                "V": "12",
                "Q": "1212",
                "x": True,
            },
        },
    }
    state._apply_market_event(json.dumps(event))

    assert state.last_rest_refresh_at == rest_refresh_time
    assert state.snapshot["_relay_meta"]["last_rest_refresh_at_ms"] == rest_refresh_ms



def test_persisted_rest_refresh_clock_is_not_advanced_by_live_candles(tmp_path):
    source = RelayState(token="p" * 64, snapshot_path=tmp_path / "source.json")
    source._merge_rest_snapshot(_snapshot(rows_per_interval=320))
    rest_refresh_ms = source.snapshot["_relay_meta"]["last_rest_refresh_at_ms"]

    # The market timestamp may be newer than the last successful REST repair.
    persisted_rest_refresh_ms = rest_refresh_ms - 600_000
    source.snapshot["_relay_meta"]["last_rest_refresh_at_ms"] = persisted_rest_refresh_ms
    source._write_snapshot_atomic(source.snapshot)

    restored = RelayState(token="p" * 64, snapshot_path=tmp_path / "source.json")
    assert restored.load_persisted_snapshot()
    assert int(restored.last_rest_refresh_at * 1000) == persisted_rest_refresh_ms



def test_downstream_ticker_updates_are_coalesced_per_symbol(monkeypatch):
    state = RelayState(token="s" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state.snapshot = _snapshot(rows_per_interval=5)
    sent = []
    state._broadcast = sent.append
    clock = [100.0]
    monkeypatch.setattr("market_data_relay.app.time.monotonic", lambda: clock[0])

    def deliver(symbol):
        event = {
            "stream": f"{symbol.lower()}@ticker",
            "data": {
                "e": "24hrTicker",
                "E": int(clock[0] * 1000),
                "s": symbol,
                "c": "100.5",
                "b": "100.4",
                "a": "100.6",
                "q": "1000000",
                "P": "1.0",
            },
        }
        asyncio.run(state.handle_upstream_message(json.dumps(event)))

    deliver("BTCUSDT")
    clock[0] += 1.0
    deliver("BTCUSDT")
    deliver("ETHUSDT")  # A different symbol has its own independent cadence.
    clock[0] += 4.1
    deliver("BTCUSDT")

    assert len(sent) == 3
    assert state._downstream_market_events_sent == 3
    assert state._downstream_market_events_coalesced == 1


def test_downstream_open_kline_cadence_and_immediate_close_delivery(monkeypatch):
    state = RelayState(token="k" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state.snapshot = _snapshot(rows_per_interval=5)
    sent = []
    state._broadcast = sent.append
    clock = [200.0]
    monkeypatch.setattr("market_data_relay.app.time.monotonic", lambda: clock[0])

    def deliver(interval, *, closed=False):
        now_ms = int(time.time() * 1000)
        event = {
            "stream": f"btcusdt@kline_{interval}",
            "data": {
                "e": "kline",
                "E": now_ms,
                "s": "BTCUSDT",
                "k": {
                    "t": now_ms - 300_000,
                    "T": now_ms - 1 if closed else now_ms + 299_999,
                    "i": interval,
                    "o": "100",
                    "h": "102",
                    "l": "99",
                    "c": "101",
                    "v": "25",
                    "q": "2525",
                    "n": 12,
                    "V": "12",
                    "Q": "1212",
                    "x": closed,
                },
            },
        }
        asyncio.run(state.handle_upstream_message(json.dumps(event)))

    deliver("5m")
    clock[0] += 2.0
    deliver("5m")  # Coalesced inside the 5-second fast interval.
    clock[0] += 3.1
    deliver("5m")  # Sent after the fast interval.
    deliver("1h")  # Separate 15-second context cadence.
    clock[0] += 10.0
    deliver("1h")  # Still coalesced.
    clock[0] += 5.1
    deliver("1h")
    clock[0] += 0.1
    deliver("1h", closed=True)  # Closed bar bypasses the throttle.
    clock[0] += 0.1
    deliver("1h")  # The close reset the cadence window.

    assert len(sent) == 5
    assert state._downstream_market_events_sent == 5
    assert state._downstream_market_events_coalesced == 3



def test_downstream_send_metrics_separate_bootstrap_from_live_payloads():
    state = RelayState(token="m" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    bootstrap = '{"type":"snapshot"}'
    live = '{"data":{"e":"24hrTicker"}}'

    state.record_downstream_send(bootstrap, bootstrap=True)
    state.record_downstream_send(live)

    health = state.health_payload()
    assert health["downstream_payload_bytes_sent_total"] == len(bootstrap.encode("utf-8")) + len(live.encode("utf-8"))
    assert health["downstream_bootstrap_payload_bytes_sent_total"] == len(bootstrap.encode("utf-8"))
    assert health["downstream_live_payload_bytes_sent_total"] == len(live.encode("utf-8"))
    assert health["downstream_messages_sent_total"] == 2
    assert health["downstream_bootstrap_messages_sent_total"] == 1
    assert health["downstream_live_messages_sent_total"] == 1


def test_periodic_rest_refresh_does_not_rebroadcast_full_snapshot(monkeypatch):
    state = RelayState(token="n" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state.snapshot = _snapshot(rows_per_interval=320)
    state.last_rest_refresh_at = time.time() - 3600
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=512)
    state.subscribers[object()] = queue
    broadcast_calls = []
    state._broadcast = broadcast_calls.append

    async def no_persist():
        return None

    async def stop_after_refresh(_delay):
        state._stop.set()

    monkeypatch.setattr(state, "persist_snapshot", no_persist)
    monkeypatch.setattr("market_data_relay.app.fetch_snapshot", lambda: _snapshot(rows_per_interval=320))
    monkeypatch.setattr("market_data_relay.app.asyncio.sleep", stop_after_refresh)

    asyncio.run(state.refresh_loop())

    assert state._rest_refresh_count == 1
    assert state.last_rest_refresh_at > 0
    assert queue.empty()
    assert broadcast_calls == []
    assert len(state.subscribers) == 1



def test_downstream_egress_metrics_expose_rolling_windows_and_utc_day(monkeypatch):
    from datetime import datetime, timezone

    state = RelayState(token="w" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    clock = [datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc).timestamp()]
    monkeypatch.setattr("market_data_relay.app.time.time", lambda: clock[0])

    state.record_downstream_send("abc", bootstrap=True)  # 3 bytes on Dec 1
    clock[0] += 120
    state.record_downstream_send("12345")  # 5 bytes on Dec 2

    health = state.health_payload()
    assert health["downstream_payload_bytes_last_60m"] == 8
    assert health["downstream_payload_bytes_last_24h"] == 8
    assert health["downstream_payload_bytes_utc_day"] == 5
    assert health["downstream_bootstrap_payload_bytes_last_24h"] == 3
    assert health["downstream_live_payload_bytes_last_24h"] == 5


def test_downstream_egress_buckets_are_bounded_to_24_hours(monkeypatch):
    state = RelayState(token="v" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    clock = [1_800_000_000.0]
    monkeypatch.setattr("market_data_relay.app.time.time", lambda: clock[0])

    state.record_downstream_send("old")
    clock[0] += 25 * 60 * 60
    state.record_downstream_send("new")

    health = state.health_payload()
    assert health["downstream_payload_bytes_last_24h"] == 3
    assert health["downstream_messages_last_24h"] == 1
    assert len(state._downstream_egress_minute_buckets) == 1



def test_upstream_disconnect_requests_one_downstream_history_resync(monkeypatch):
    state = RelayState(token="u" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")

    class DroppedUpstream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise RuntimeError("simulated upstream drop")

    monkeypatch.setattr("market_data_relay.app.websockets.connect", lambda *args, **kwargs: DroppedUpstream())

    async def cancel_backoff(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr("market_data_relay.app.asyncio.sleep", cancel_backoff)
    try:
        asyncio.run(state.run_upstream())
    except asyncio.CancelledError:
        pass

    assert state.upstream_connected is False
    assert state._pending_resync is True


def test_pending_upstream_resync_broadcasts_one_snapshot_on_successful_rest_refresh(monkeypatch):
    state = RelayState(token="r" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state.snapshot = _snapshot(rows_per_interval=320)
    state.last_rest_refresh_at = time.time()  # Not due for routine maintenance.
    state._pending_resync = True
    state.upstream_connected = True
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=512)
    state.subscribers[object()] = queue
    broadcast_calls = []
    state._broadcast = broadcast_calls.append

    async def no_persist():
        return None

    async def stop_after_refresh(_delay):
        state._stop.set()

    monkeypatch.setattr(state, "persist_snapshot", no_persist)
    monkeypatch.setattr("market_data_relay.app.fetch_snapshot", lambda: _snapshot(rows_per_interval=320))
    monkeypatch.setattr("market_data_relay.app.asyncio.sleep", stop_after_refresh)

    asyncio.run(state.refresh_loop())

    assert state._rest_refresh_count == 1
    assert state._pending_resync is False
    assert len(broadcast_calls) == 1
    assert json.loads(broadcast_calls[0])["type"] == "snapshot"
    assert queue.empty()



def test_pending_resync_is_not_cleared_while_upstream_is_still_down(monkeypatch):
    state = RelayState(token="d" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state.snapshot = _snapshot(rows_per_interval=320)
    state.last_rest_refresh_at = time.time()  # Not due for routine maintenance.
    state._pending_resync = True
    state.upstream_connected = False
    broadcasts = []
    state._broadcast = broadcasts.append

    async def no_persist():
        return None

    async def stop_after_refresh(_delay):
        state._stop.set()

    # The refresh is not due while the upstream remains disconnected, so the
    # loop should wait rather than repeatedly hitting Binance REST.
    monkeypatch.setattr(state, "persist_snapshot", no_persist)
    monkeypatch.setattr("market_data_relay.app.fetch_snapshot", lambda: _snapshot(rows_per_interval=320))
    monkeypatch.setattr("market_data_relay.app.asyncio.sleep", stop_after_refresh)

    asyncio.run(state.refresh_loop())

    assert state._pending_resync is True
    assert broadcasts == []

def test_snapshot_validation_rejects_non_finite_ticker_and_candle_fields():
    import copy

    cases = []
    bad_ticker = _snapshot()
    bad_ticker["symbols"][SYMBOLS[0]]["ticker"]["lastPrice"] = "NaN"
    cases.append(bad_ticker)

    bad_bid_ask = _snapshot()
    bad_bid_ask["symbols"][SYMBOLS[0]]["ticker"].update({
        "bidPrice": "101.0", "askPrice": "100.0",
    })
    cases.append(bad_bid_ask)

    bad_close = _snapshot()
    bad_close["symbols"][SYMBOLS[0]]["klines"]["5m"][0]["close"] = "Infinity"
    cases.append(bad_close)

    bad_ohlc = _snapshot()
    bad_ohlc["symbols"][SYMBOLS[0]]["klines"]["5m"][0]["high"] = "98"
    cases.append(bad_ohlc)

    bad_volume = _snapshot()
    bad_volume["symbols"][SYMBOLS[0]]["klines"]["5m"][0]["volume"] = "NaN"
    cases.append(bad_volume)

    for snapshot in cases:
        assert _snapshot_is_valid(snapshot) is False
        try:
            compact_snapshot(snapshot)
        except ValueError:
            pass
        else:
            raise AssertionError("compact_snapshot accepted malformed market data")


def test_relay_drops_invalid_ticker_and_candle_events_before_freshness_or_broadcast():
    symbol = SYMBOLS[0]
    state = RelayState(token="i" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    state.snapshot = _snapshot()
    sent = []
    state._broadcast = sent.append

    bad_ticker = {
        "stream": f"{symbol.lower()}@ticker",
        "data": {"e": "24hrTicker", "E": int(time.time() * 1000),
                 "s": symbol, "c": float("nan"), "b": "99", "a": "101", "q": "1000", "P": "1"},
    }
    asyncio.run(state.handle_upstream_message(json.dumps(bad_ticker)))
    assert state.last_event_at is None
    assert state._message_count == 0
    assert sent == []
    assert state.snapshot["symbols"][symbol]["ticker"]["lastPrice"] == "100.0"

    now_ms = int(time.time() * 1000)
    bad_candle = {
        "stream": f"{symbol.lower()}@kline_5m",
        "data": {"e": "kline", "E": now_ms, "s": symbol,
                 "k": {"t": now_ms - 120000, "T": now_ms - 1, "i": "5m",
                       "o": "100", "h": "90", "l": "99", "c": "101",
                       "v": "1", "q": "100", "n": 1, "V": "0.5", "Q": "50", "x": True}},
    }
    before = list(state.snapshot["symbols"][symbol]["klines"]["5m"])
    asyncio.run(state.handle_upstream_message(json.dumps(bad_candle)))
    assert state._message_count == 0
    assert len(state.snapshot["symbols"][symbol]["klines"]["5m"]) == len(before)
    assert sent == []
    assert state.health_payload()["invalid_market_events_total"] == 2


def test_relay_does_not_buffer_invalid_early_websocket_events():
    state = RelayState(token="j" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
    message = json.dumps({
        "stream": "btcusdt@ticker",
        "data": {"e": "24hrTicker", "s": "BTCUSDT", "c": "Infinity",
                 "b": "99", "a": "101", "q": "100", "P": "0"},
    })
    asyncio.run(state.handle_upstream_message(message))
    assert len(state._early_messages) == 0
    assert state.last_event_at is None
    assert state._invalid_market_event_count == 1


def test_relay_snapshot_persistence_refuses_invalid_market_payload(tmp_path):
    state = RelayState(token="p" * 64, snapshot_path=tmp_path / "snapshot.json")
    state.snapshot = _snapshot()
    state.snapshot["symbols"][SYMBOLS[0]]["ticker"]["lastPrice"] = "NaN"
    try:
        state._write_snapshot_atomic(state.snapshot)
    except ValueError as exc:
        assert "invalid market-data snapshot" in str(exc)
    else:
        raise AssertionError("invalid snapshot was persisted")
    assert not (tmp_path / "snapshot.json").exists()


@pytest.mark.parametrize("bad_value", ["NaN", "Infinity", "-Infinity", "not-a-number"])
def test_relay_timer_environment_rejects_non_finite_values(monkeypatch, bad_value):
    monkeypatch.setenv("RELAY_TEST_INTERVAL", bad_value)
    with pytest.raises(ValueError, match="finite"):
        _env_seconds("RELAY_TEST_INTERVAL", 30.0, 1.0)


def test_relay_timer_environment_preserves_existing_minimum_clamp(monkeypatch):
    monkeypatch.setenv("RELAY_TEST_INTERVAL", "0.25")
    assert _env_seconds("RELAY_TEST_INTERVAL", 30.0, 1.0) == 1.0
    monkeypatch.setenv("RELAY_TEST_INTERVAL", "15.5")
    assert _env_seconds("RELAY_TEST_INTERVAL", 30.0, 1.0) == 15.5



def test_start_loads_snapshot_without_opening_upstream_or_rest_tasks(tmp_path, monkeypatch):
    async def scenario():
        state = RelayState(token="z" * 64, snapshot_path=tmp_path / "missing.json")

        async def unexpected(*args, **kwargs):
            raise AssertionError("standby startup must not start network tasks")

        monkeypatch.setattr(state, "run_upstream", unexpected)
        monkeypatch.setattr(state, "refresh_loop", unexpected)
        monkeypatch.setattr(state, "persist_loop", unexpected)
        await state.start()
        assert state._active is False
        assert state.upstream_connected is False
        assert state._upstream_task is None
        assert state._refresh_task is None
        assert state._persist_task is None

    asyncio.run(scenario())


def test_activate_starts_upstream_refresh_and_persistence_on_demand():
    async def scenario():
        state = RelayState(token="y" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
        waiting = asyncio.Event()

        async def wait_forever():
            await waiting.wait()

        state.run_upstream = wait_forever
        state.refresh_loop = wait_forever
        state.persist_loop = wait_forever
        await state.activate()
        assert state._active is True
        assert state._upstream_task is not None
        assert state._refresh_task is not None
        assert state._persist_task is not None
        await state.stop()

    asyncio.run(scenario())


def test_idle_shutdown_cancels_all_binance_work_when_last_subscriber_leaves(monkeypatch):
    import market_data_relay.app as relay_app

    async def scenario():
        state = RelayState(token="x" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
        state._active = True
        waiting = asyncio.Event()

        async def wait_forever():
            await waiting.wait()

        async def no_persist():
            return None

        state._upstream_task = asyncio.create_task(wait_forever())
        state._refresh_task = asyncio.create_task(wait_forever())
        state._persist_task = asyncio.create_task(wait_forever())
        state.persist_snapshot = no_persist
        state.schedule_idle_shutdown()
        await asyncio.sleep(0.05)
        assert state._active is False
        assert state._upstream_task is None
        assert state._refresh_task is None
        assert state._persist_task is None
        assert state._idle_shutdowns == 1

    monkeypatch.setattr(relay_app, "IDLE_SHUTDOWN_GRACE_SECONDS", 0.01)
    asyncio.run(scenario())


def test_new_consumer_cancels_pending_idle_shutdown(monkeypatch):
    import market_data_relay.app as relay_app

    async def scenario():
        state = RelayState(token="w" * 64, snapshot_path="/tmp/nonexistent-relay-cache.json")
        state._active = True
        state.schedule_idle_shutdown()
        await asyncio.sleep(0.01)
        state.cancel_idle_shutdown()
        await asyncio.sleep(0.07)
        assert state._active is True
        assert state._idle_shutdowns == 0

    monkeypatch.setattr(relay_app, "IDLE_SHUTDOWN_GRACE_SECONDS", 0.05)
    asyncio.run(scenario())
