"""Authenticated, continuously streaming Binance Spot market-data relay.

This process runs outside Render. It owns the single upstream Binance market
WebSocket and fans out messages to authenticated consumers. A validated REST
snapshot seeds closed candle history; consumers must still observe fresh live
events before treating data as current.
"""
from __future__ import annotations

import asyncio
import copy
import hmac
import json
import logging
import math
import os
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from aiohttp import WSMsgType, web
import websockets

from tools.binance_market_data_relay import (
    DEFAULT_LIMITS as RELAY_HISTORY_LIMITS,
    INTERVALS,
    SYMBOLS,
    RelayError,
    fetch_snapshot,
)

LOG = logging.getLogger("binance-market-data-relay")


def _env_seconds(name: str, default: float, minimum: float) -> float:
    raw = os.getenv(name, str(default))
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number of seconds") from exc
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number of seconds")
    return max(float(minimum), value)


LIVE_WS_BASE = os.getenv("BINANCE_WS_BASE", "wss://stream.binance.com:9443/stream").rstrip("/")
REST_REFRESH_AFTER_SECONDS = _env_seconds("RELAY_REST_REFRESH_AFTER_SECONDS", 900.0, 60.0)
EVENT_STALE_AFTER_SECONDS = _env_seconds("RELAY_EVENT_STALE_AFTER_SECONDS", 45.0, 10.0)
PERSIST_INTERVAL_SECONDS = _env_seconds("RELAY_PERSIST_INTERVAL_SECONDS", 3.0, 1.0)
# Preserve the full 24-hour structural-stop horizon plus a 1-hour restart buffer.
CLIENT_HISTORY_LIMITS = {"5m": 300, "15m": 150, "1h": 60, "4h": 60}
BOOTSTRAP_MAX_AGE_SECONDS = 10 * 365 * 24 * 60 * 60
# Keep the relay's Binance upstream idle when no authenticated consumer needs it.
IDLE_SHUTDOWN_GRACE_SECONDS = _env_seconds("RELAY_IDLE_SHUTDOWN_SECONDS", 90.0, 15.0)

# Downstream cadence is intentionally slower than Binance's raw event rate.
# Closed candles always bypass these limits so no completed bar is delayed.
DOWNSTREAM_TICKER_INTERVAL_SECONDS = 5.0
DOWNSTREAM_FAST_KLINE_INTERVAL_SECONDS = 5.0  # 5m / 15m strategy inputs
DOWNSTREAM_SLOW_KLINE_INTERVAL_SECONDS = 15.0  # 1h / 4h context inputs


def _utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _valid_ticker(ticker: Any, symbol: str | None = None) -> bool:
    if not isinstance(ticker, Mapping):
        return False
    ticker_symbol = str(ticker.get("symbol") or symbol or "").upper()
    if symbol is not None and ticker_symbol != symbol.upper():
        return False
    last_price = _finite_float(ticker.get("lastPrice", ticker.get("c")))
    if last_price is None or last_price <= 0:
        return False
    optional_nonnegative = (
        "bidPrice", "askPrice", "quoteVolume", "volume", "highPrice",
        "lowPrice", "priceChangePercent", "P",
    )
    normalized: dict[str, float] = {}
    for field in optional_nonnegative:
        if ticker.get(field) is None:
            continue
        value = _finite_float(ticker[field])
        if value is None:
            return False
        if field != "priceChangePercent" and field != "P" and value < 0:
            return False
        normalized[field] = value
    bid = normalized.get("bidPrice")
    ask = normalized.get("askPrice")
    if bid is not None and ask is not None and bid > 0 and ask > 0 and bid > ask:
        return False
    return True


def _valid_candle(
    row: Any,
    *,
    require_closed_before_ms: int | None = None,
) -> bool:
    if not isinstance(row, Mapping):
        return False
    open_time = _int(row.get("open_time"), -1)
    close_time = _int(row.get("close_time"), -1)
    if open_time <= 0 or close_time <= open_time:
        return False
    if require_closed_before_ms is not None and close_time >= require_closed_before_ms:
        return False
    prices = tuple(_finite_float(row.get(field)) for field in ("open", "high", "low", "close"))
    volume = _finite_float(row.get("volume"))
    if any(value is None or value <= 0 for value in prices):
        return False
    if volume is None or volume < 0:
        return False
    open_price, high_price, low_price, close_price = prices
    if high_price < max(open_price, close_price, low_price):
        return False
    if low_price > min(open_price, close_price, high_price):
        return False
    for field in (
        "quote_volume", "trade_count", "taker_buy_base_volume",
        "taker_buy_quote_volume",
    ):
        if row.get(field) is None:
            continue
        value = _finite_float(row[field])
        if value is None or value < 0:
            return False
    return True


def _valid_upstream_market_event(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    event_type = str(payload.get("e") or "")
    symbol = str(payload.get("s") or "").upper()
    if event_type == "24hrTicker":
        if symbol not in SYMBOLS or not _valid_ticker({
            "symbol": symbol,
            "lastPrice": payload.get("c"),
            "bidPrice": payload.get("b"),
            "askPrice": payload.get("a"),
            "quoteVolume": payload.get("q"),
            "priceChangePercent": payload.get("P"),
        }, symbol):
            return False
        return True
    if event_type == "kline":
        kline = payload.get("k")
        if symbol not in SYMBOLS or not isinstance(kline, Mapping):
            return False
        interval = str(kline.get("i") or "")
        if interval not in INTERVALS or not isinstance(kline.get("x"), bool):
            return False
        row = {
            "open_time": kline.get("t"),
            "close_time": kline.get("T"),
            "open": kline.get("o"),
            "high": kline.get("h"),
            "low": kline.get("l"),
            "close": kline.get("c"),
            "volume": kline.get("v"),
            "quote_volume": kline.get("q"),
            "trade_count": kline.get("n"),
            "taker_buy_base_volume": kline.get("V"),
            "taker_buy_quote_volume": kline.get("Q"),
        }
        if not _valid_candle(row):
            return False
        if bool(kline.get("x")) and _int(kline.get("T"), -1) >= int(time.time() * 1000):
            return False
        return True
    # Keep non-market/control frames forward-compatible.
    return True


def authorized(authorization_header: str | None, expected_token: str) -> bool:
    """Check a bearer token without exposing either value in logs."""
    if not expected_token or len(expected_token) < 32:
        return False
    prefix = "Bearer "
    if not isinstance(authorization_header, str) or not authorization_header.startswith(prefix):
        return False
    supplied = authorization_header[len(prefix):].strip()
    return bool(supplied) and hmac.compare_digest(supplied, expected_token)


def _snapshot_is_valid(snapshot: Any) -> bool:
    """Validate the complete relay snapshot without depending on bot internals."""
    if not isinstance(snapshot, dict):
        return False
    if _int(snapshot.get("schema_version")) != 1:
        return False
    if str(snapshot.get("source", "")) != "binance_spot_public_rest":
        return False
    generated_ms = _int(snapshot.get("generated_at_ms"))
    if generated_ms <= 0:
        return False
    now = time.time()
    age = now - generated_ms / 1000.0
    if age < -30.0 or age > BOOTSTRAP_MAX_AGE_SECONDS:
        return False
    symbols = snapshot.get("symbols")
    if not isinstance(symbols, Mapping) or set(symbols) != set(SYMBOLS):
        return False
    if _int(snapshot.get("symbol_count"), -1) != len(SYMBOLS):
        return False
    now_ms = int(now * 1000)
    required = {"open_time", "close_time", "open", "high", "low", "close", "volume"}
    for symbol in SYMBOLS:
        item = symbols.get(symbol)
        if not isinstance(item, Mapping):
            return False
        if not _valid_ticker(item.get("ticker"), symbol):
            return False
        klines = item.get("klines")
        if not isinstance(klines, Mapping):
            return False
        for interval, limit in CLIENT_HISTORY_LIMITS.items():
            rows = klines.get(interval)
            if not isinstance(rows, list) or len(rows) < limit:
                return False
            previous_open = -1
            for row in rows:
                if not isinstance(row, Mapping) or not required.issubset(row):
                    return False
                open_time = _int(row.get("open_time"), -1)
                if (
                    open_time <= previous_open
                    or not _valid_candle(row, require_closed_before_ms=now_ms)
                ):
                    return False
                previous_open = open_time
    return True


def compact_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Trim the REST snapshot to the strategy history depth before streaming."""
    symbols_in = snapshot.get("symbols")
    if not isinstance(symbols_in, Mapping) or set(symbols_in) != set(SYMBOLS):
        raise ValueError("snapshot symbol coverage mismatch")
    symbols_out: dict[str, Any] = {}
    for symbol in SYMBOLS:
        item = symbols_in.get(symbol)
        if not isinstance(item, Mapping):
            raise ValueError(f"invalid snapshot symbol: {symbol}")
        ticker = item.get("ticker")
        klines = item.get("klines")
        if not _valid_ticker(ticker, symbol) or not isinstance(klines, Mapping):
            raise ValueError(f"invalid snapshot payload: {symbol}")
        compact_klines: dict[str, list[dict[str, Any]]] = {}
        for interval, limit in CLIENT_HISTORY_LIMITS.items():
            rows = klines.get(interval)
            now_ms = int(time.time() * 1000)
            if (
                not isinstance(rows, list)
                or any(not _valid_candle(row, require_closed_before_ms=now_ms) for row in rows)
            ):
                raise ValueError(f"invalid {symbol} {interval} history")
            compact_klines[interval] = [dict(row) for row in rows[-limit:]]
        symbols_out[symbol] = {"ticker": dict(ticker), "klines": compact_klines}
    generated_ms = _int(snapshot.get("generated_at_ms"))
    return {
        "schema_version": 1,
        "source": "binance_spot_public_rest",
        "generated_at": snapshot.get("generated_at") or _utc_iso(generated_ms),
        "generated_at_ms": generated_ms,
        "symbol_count": len(SYMBOLS),
        "symbols": symbols_out,
        "bootstrap_only": True,
    }


class RelayState:
    """Current market snapshot, upstream socket, and downstream fan-out queues."""

    def __init__(
        self,
        *,
        token: str,
        snapshot_path: str | Path = "/data/latest-market-data.json",
        ws_base: str = LIVE_WS_BASE,
    ) -> None:
        if len(str(token or "")) < 32:
            raise ValueError("RELAY_SHARED_TOKEN must contain at least 32 characters")
        self.token = str(token)
        self.snapshot_path = Path(snapshot_path)
        self.ws_base = str(ws_base).rstrip("/")
        self.snapshot: dict[str, Any] | None = None
        self.upstream_connected = False
        self.last_event_at: float | None = None
        self.last_error: str | None = None
        self.last_refresh_error: str | None = None
        self.subscribers: dict[web.WebSocketResponse, asyncio.Queue[str]] = {}
        self._early_messages: deque[str] = deque(maxlen=20_000)
        self._snapshot_dirty = False
        self._stop = asyncio.Event()
        self._upstream_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self._persist_task: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None
        self._active_lock = asyncio.Lock()
        self._active = False
        self._snapshot_ready = asyncio.Event()
        self._idle_shutdowns = 0
        self._rest_retry_after = 0.0
        self._rest_backoff = 30.0
        self._message_count = 0
        self._invalid_market_event_count = 0
        self._closed_candle_count = 0
        self._last_downstream_broadcast_at: dict[str, float] = {}
        self._downstream_market_events_sent = 0
        self._downstream_market_events_coalesced = 0
        self._downstream_payload_bytes_sent = 0
        self._downstream_messages_sent = 0
        self._downstream_bootstrap_payload_bytes_sent = 0
        self._downstream_bootstrap_messages_sent = 0
        self._downstream_live_payload_bytes_sent = 0
        self._downstream_live_messages_sent = 0
        self._downstream_queue_peak_depth = 0
        self._downstream_queue_overflow_disconnects = 0
        self._rest_refresh_count = 0
        self._pending_resync = False
        # Bounded one-minute buckets make rolling egress visible without storing
        # every market event or allowing telemetry memory to grow with uptime.
        self._downstream_egress_minute_buckets: dict[int, dict[str, int]] = {}
        self.last_rest_refresh_at = 0.0

    @property
    def upstream_url(self) -> str:
        names: list[str] = []
        for symbol in SYMBOLS:
            lower = symbol.lower()
            names.extend(f"{lower}@kline_{interval}" for interval in INTERVALS)
            names.append(f"{lower}@ticker")
        return f"{self.ws_base}?streams={'/'.join(names)}"

    def load_persisted_snapshot(self) -> bool:
        try:
            payload = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not _snapshot_is_valid(payload):
            LOG.warning("persisted snapshot rejected; a fresh REST bootstrap is required")
            return False
        self.snapshot = payload
        self._snapshot_ready.set()
        meta = payload.get("_relay_meta", {})
        meta_refresh_ms = _int(meta.get("last_rest_refresh_at_ms")) if isinstance(meta, Mapping) else 0
        # Older snapshots did not store a separate REST-refresh timestamp. Use
        # their generated time once; live candle updates must never reset this clock.
        fallback_refresh_ms = _int(payload.get("generated_at_ms"))
        self.last_rest_refresh_at = (meta_refresh_ms if meta_refresh_ms > 0 else fallback_refresh_ms) / 1000.0
        LOG.info(
            "snapshot loaded from disk generated_at_ms=%s symbols=%d",
            payload.get("generated_at_ms"),
            _int(payload.get("symbol_count")),
        )
        return True

    async def start(self) -> None:
        # Loading a persisted snapshot is local I/O only. Do not consume Binance
        # resources until an authenticated downstream stream actually connects.
        self.load_persisted_snapshot()

    async def activate(self) -> None:
        """Start upstream Binance work only while a consumer needs live data."""
        async with self._active_lock:
            if self._stop.is_set() or self._active:
                return
            self.cancel_idle_shutdown()
            self._active = True
            # An idle interval can contain closed candles that the local snapshot
            # missed. Repair history after the live socket reconnects.
            if self.snapshot is not None:
                self._pending_resync = True
            self._upstream_task = asyncio.create_task(self.run_upstream(), name="binance-upstream-ws")
            self._refresh_task = asyncio.create_task(self.refresh_loop(), name="binance-snapshot-refresh")
            self._persist_task = asyncio.create_task(self.persist_loop(), name="binance-snapshot-persist")
            LOG.info("relay activated for downstream demand")

    async def wait_for_snapshot(self, timeout: float = 45.0) -> bool:
        if self.snapshot is not None:
            return True
        try:
            await asyncio.wait_for(self._snapshot_ready.wait(), timeout=max(0.1, float(timeout)))
        except asyncio.TimeoutError:
            return False
        return self.snapshot is not None

    def cancel_idle_shutdown(self) -> None:
        task = self._idle_task
        self._idle_task = None
        if task is not None and not task.done():
            task.cancel()

    def schedule_idle_shutdown(self) -> None:
        if self._stop.is_set() or self.subscribers or not self._active:
            return
        if self._idle_task is not None and not self._idle_task.done():
            return
        self._idle_task = asyncio.create_task(
            self._shutdown_when_idle(), name="binance-relay-idle-shutdown"
        )

    async def _shutdown_when_idle(self) -> None:
        try:
            await asyncio.sleep(IDLE_SHUTDOWN_GRACE_SECONDS)
            async with self._active_lock:
                if self._stop.is_set() or self.subscribers or not self._active:
                    return
                self._active = False
                tasks = [
                    task for task in (self._upstream_task, self._refresh_task, self._persist_task)
                    if task is not None
                ]
                self._upstream_task = None
                self._refresh_task = None
                self._persist_task = None
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                self.upstream_connected = False
                self._pending_resync = self.snapshot is not None
                await self.persist_snapshot()
                self._idle_shutdowns += 1
                LOG.info("relay upstream paused after idle grace; no downstream subscribers")
        except asyncio.CancelledError:
            raise
        finally:
            if self._idle_task is asyncio.current_task():
                self._idle_task = None

    async def stop(self) -> None:
        self._stop.set()
        self.cancel_idle_shutdown()
        tasks = [task for task in (self._upstream_task, self._refresh_task, self._persist_task) if task]
        self._upstream_task = None
        self._refresh_task = None
        self._persist_task = None
        self._active = False
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.persist_snapshot()

    async def run_upstream(self) -> None:
        backoff = 2.0
        first_connection = True
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    self.upstream_url,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=4 * 1024 * 1024,
                ) as upstream:
                    self.upstream_connected = True
                    self.last_error = None
                    if not first_connection:
                        LOG.warning("Binance upstream WebSocket reconnected")
                    else:
                        LOG.info(
                            "Binance upstream WebSocket connected streams=%d",
                            len(SYMBOLS) * (len(INTERVALS) + 1),
                        )
                    first_connection = False
                    backoff = 2.0
                    async for message in upstream:
                        if self._stop.is_set():
                            break
                        await self.handle_upstream_message(message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.warning("Binance upstream WebSocket disconnected error=%s", self.last_error)
                await asyncio.sleep(backoff)
                backoff = min(60.0, backoff * 2.0)
            finally:
                was_connected = self.upstream_connected
                self.upstream_connected = False
                if was_connected and not self._stop.is_set():
                    # The upstream may have missed closed candles during the gap.
                    # Ask the REST refresh loop to repair history and send one
                    # bootstrap to already-connected downstream consumers.
                    self._pending_resync = True
                    LOG.warning("Binance upstream interruption; downstream history resync pending")

    async def handle_upstream_message(self, message: str | bytes) -> None:
        text = message.decode("utf-8", errors="replace") if isinstance(message, bytes) else str(message)
        try:
            raw = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            return
        payload = raw.get("data", raw) if isinstance(raw, Mapping) else raw
        if not _valid_upstream_market_event(payload):
            self._invalid_market_event_count += 1
            return
        self.last_event_at = time.time()
        self._message_count += 1
        if self.snapshot is None:
            self._early_messages.append(text)
            return
        self._apply_market_event(text)
        if self._should_broadcast_market_event(text):
            self._broadcast(text)

    def _apply_market_event(self, message: str) -> None:
        if self.snapshot is None:
            return
        try:
            raw = json.loads(message)
        except json.JSONDecodeError:
            return
        payload = raw.get("data", raw) if isinstance(raw, Mapping) else raw
        if not isinstance(payload, Mapping) or not _valid_upstream_market_event(payload):
            self._invalid_market_event_count += 1
            return
        event_type = str(payload.get("e") or "")
        symbol = str(payload.get("s") or "").upper()
        if symbol not in self.snapshot["symbols"]:
            return
        target = self.snapshot["symbols"][symbol]
        now_ms = int(time.time() * 1000)
        if event_type == "24hrTicker":
            target["ticker"] = {
                "symbol": symbol,
                "lastPrice": payload.get("c"),
                "bidPrice": payload.get("b"),
                "askPrice": payload.get("a"),
                "quoteVolume": payload.get("q"),
                "priceChangePercent": payload.get("P"),
                "_relay_event_time_ms": _int(payload.get("E"), now_ms),
                "_relay_transport": "WEBSOCKET",
            }
            return
        if event_type != "kline":
            return
        kline = payload.get("k")
        if not isinstance(kline, Mapping):
            return
        interval = str(kline.get("i") or "")
        if interval not in INTERVALS or not bool(kline.get("x")):
            return
        open_time = _int(kline.get("t"))
        close_time = _int(kline.get("T"))
        if open_time <= 0 or close_time >= now_ms:
            return
        row = {
            "open_time": open_time,
            "open": str(kline.get("o", "0")),
            "high": str(kline.get("h", "0")),
            "low": str(kline.get("l", "0")),
            "close": str(kline.get("c", "0")),
            "volume": str(kline.get("v", "0")),
            "close_time": close_time,
            "quote_volume": str(kline.get("q", "0")),
            "trade_count": _int(kline.get("n")),
            "taker_buy_base_volume": str(kline.get("V", "0")),
            "taker_buy_quote_volume": str(kline.get("Q", "0")),
            "_relay_transport": "WEBSOCKET",
        }
        rows = target["klines"][interval]
        by_time = {
            _int(item.get("open_time")): dict(item)
            for item in rows
            if isinstance(item, Mapping)
        }
        by_time[open_time] = row
        cap = int(RELAY_HISTORY_LIMITS[interval])
        target["klines"][interval] = [by_time[key] for key in sorted(by_time)][-cap:]
        self.snapshot["generated_at_ms"] = now_ms
        self.snapshot["generated_at"] = _utc_iso(now_ms)
        self._snapshot_dirty = True
        self._closed_candle_count += 1

    def _apply_early_messages(self) -> None:
        buffered = list(self._early_messages)
        self._early_messages.clear()
        for message in buffered:
            self._apply_market_event(message)

    def _merge_rest_snapshot(self, fresh: dict[str, Any]) -> None:
        """Repair historical gaps without overwriting newer live observations."""
        old = self.snapshot
        now_ms = int(time.time() * 1000)
        if old is not None:
            for symbol in SYMBOLS:
                old_item = old.get("symbols", {}).get(symbol, {})
                new_item = fresh["symbols"][symbol]
                old_ticker = old_item.get("ticker", {}) if isinstance(old_item, Mapping) else {}
                if isinstance(old_ticker, Mapping) and old_ticker.get("_relay_transport") == "WEBSOCKET":
                    event_time_ms = _int(old_ticker.get("_relay_event_time_ms"), -1)
                    event_age_ms = now_ms - event_time_ms
                    # Preserve a live observation only while its source event
                    # is inside the relay freshness window. After a disconnect,
                    # an old WEBSOCKET label must not override a newer REST
                    # ticker simply because the transport once was live.
                    if (
                        event_time_ms > 0
                        and -30_000 <= event_age_ms <= EVENT_STALE_AFTER_SECONDS * 1000.0
                    ):
                        new_item["ticker"] = dict(old_ticker)
                old_klines = old_item.get("klines", {}) if isinstance(old_item, Mapping) else {}
                for interval in INTERVALS:
                    old_rows = old_klines.get(interval, []) if isinstance(old_klines, Mapping) else []
                    fresh_rows = new_item["klines"][interval]
                    combined = {_int(row.get("open_time")): dict(row) for row in fresh_rows}
                    for row in old_rows if isinstance(old_rows, list) else []:
                        if not isinstance(row, Mapping) or row.get("_relay_transport") != "WEBSOCKET":
                            continue
                        key = _int(row.get("open_time"))
                        if key > 0:
                            combined[key] = dict(row)
                    new_item["klines"][interval] = [
                        combined[key] for key in sorted(combined)
                    ][-int(RELAY_HISTORY_LIMITS[interval]):]
        fresh["generated_at_ms"] = max(now_ms, _int(fresh.get("generated_at_ms")))
        fresh["generated_at"] = _utc_iso(_int(fresh["generated_at_ms"]))
        fresh["_relay_meta"] = {"last_rest_refresh_at_ms": now_ms}
        self.last_rest_refresh_at = now_ms / 1000.0
        self.snapshot = fresh
        self._snapshot_ready.set()
        self._apply_early_messages()
        self._snapshot_dirty = True

    def _should_broadcast_market_event(self, message: str) -> bool:
        """Rate-limit redundant live updates while always forwarding closed bars."""
        try:
            raw = json.loads(message)
        except (TypeError, json.JSONDecodeError):
            return True
        if not isinstance(raw, Mapping):
            return True
        payload = raw.get("data", raw)
        if not isinstance(payload, Mapping):
            return True

        event_type = str(payload.get("e") or "")
        symbol = str(payload.get("s") or "").upper()
        if not symbol:
            return True

        if event_type == "24hrTicker":
            key = f"ticker:{symbol}"
            minimum_interval = DOWNSTREAM_TICKER_INTERVAL_SECONDS
        elif event_type == "kline":
            kline = payload.get("k")
            if not isinstance(kline, Mapping):
                return True
            interval = str(kline.get("i") or "")
            if interval not in INTERVALS:
                return True
            key = f"kline:{symbol}:{interval}"
            if bool(kline.get("x")):
                # A just-closed candle is authoritative; never coalesce it.
                self._last_downstream_broadcast_at[key] = time.monotonic()
                self._downstream_market_events_sent += 1
                return True
            minimum_interval = (
                DOWNSTREAM_FAST_KLINE_INTERVAL_SECONDS
                if interval in ("5m", "15m")
                else DOWNSTREAM_SLOW_KLINE_INTERVAL_SECONDS
            )
        else:
            # Preserve non-market/control frames unchanged for forward compatibility.
            return True

        now = time.monotonic()
        last_sent = self._last_downstream_broadcast_at.get(key)
        if last_sent is not None and now - last_sent < minimum_interval:
            self._downstream_market_events_coalesced += 1
            return False

        self._last_downstream_broadcast_at[key] = now
        self._downstream_market_events_sent += 1
        return True

    def _broadcast(self, message: str) -> None:
        for websocket, queue in list(self.subscribers.items()):
            try:
                queue.put_nowait(message)
                self._downstream_queue_peak_depth = max(
                    self._downstream_queue_peak_depth, queue.qsize()
                )
            except asyncio.QueueFull:
                self._downstream_queue_overflow_disconnects += 1
                self.subscribers.pop(websocket, None)
                asyncio.create_task(websocket.close(code=1013, message=b"consumer too slow"))

    def record_downstream_send(self, message: str, *, bootstrap: bool = False) -> None:
        """Record UTF-8 payload bytes after a successful downstream WebSocket send.

        These counters measure application payload bytes, not WebSocket/TLS framing.
        """
        payload_bytes = len(message.encode("utf-8"))
        self._downstream_payload_bytes_sent += payload_bytes
        self._downstream_messages_sent += 1
        bucket_minute = int(time.time() // 60)
        bucket = self._downstream_egress_minute_buckets.setdefault(
            bucket_minute,
            {
                "payload_bytes": 0,
                "messages": 0,
                "bootstrap_bytes": 0,
                "bootstrap_messages": 0,
                "live_bytes": 0,
                "live_messages": 0,
            },
        )
        bucket["payload_bytes"] += payload_bytes
        bucket["messages"] += 1
        if bootstrap:
            self._downstream_bootstrap_payload_bytes_sent += payload_bytes
            self._downstream_bootstrap_messages_sent += 1
            bucket["bootstrap_bytes"] += payload_bytes
            bucket["bootstrap_messages"] += 1
        else:
            self._downstream_live_payload_bytes_sent += payload_bytes
            self._downstream_live_messages_sent += 1
            bucket["live_bytes"] += payload_bytes
            bucket["live_messages"] += 1

        # Keep at most the most recent 24 hours of minute buckets.
        oldest_minute = bucket_minute - (24 * 60 - 1)
        for minute in tuple(self._downstream_egress_minute_buckets):
            if minute < oldest_minute:
                del self._downstream_egress_minute_buckets[minute]

    def _downstream_egress_window(self, start_minute: int) -> dict[str, int]:
        totals = {
            "payload_bytes": 0,
            "messages": 0,
            "bootstrap_bytes": 0,
            "bootstrap_messages": 0,
            "live_bytes": 0,
            "live_messages": 0,
        }
        for minute, bucket in self._downstream_egress_minute_buckets.items():
            if minute < start_minute:
                continue
            for key in totals:
                totals[key] += int(bucket.get(key, 0))
        return totals

    def compact_bootstrap_message(self) -> str:
        if self.snapshot is None:
            raise RuntimeError("snapshot not ready")
        return json.dumps(
            {"type": "snapshot", "snapshot": compact_snapshot(self.snapshot)},
            separators=(",", ":"),
            allow_nan=False,
        )

    async def refresh_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            seconds_since_rest_refresh = (
                max(0.0, now - self.last_rest_refresh_at)
                if self.last_rest_refresh_at > 0
                else float("inf")
            )
            if (
                self.snapshot is None
                or seconds_since_rest_refresh >= REST_REFRESH_AFTER_SECONDS
                or (self._pending_resync and self.upstream_connected)
            ):
                if now >= self._rest_retry_after:
                    try:
                        fresh = await asyncio.to_thread(fetch_snapshot)
                        if not _snapshot_is_valid(fresh):
                            raise RelayError("fetched REST snapshot failed validation")
                        self._merge_rest_snapshot(fresh)
                        LOG.info(
                            "REST bootstrap refreshed symbols=%d seconds_since_previous_rest_refresh=%.1fs",
                            len(fresh["symbols"]),
                            seconds_since_rest_refresh,
                        )
                        self.last_refresh_error = None
                        self._rest_backoff = 30.0
                        await self.persist_snapshot()
                        self._rest_refresh_count += 1
                        if self._pending_resync and self.upstream_connected:
                            # A full recovery snapshot is justified only after an
                            # upstream interruption and once the live source is back.
                            # If REST refresh happens during a long outage, keep the
                            # resync pending until the live WebSocket reconnects.
                            self._broadcast(self.compact_bootstrap_message())
                            self._pending_resync = False
                            LOG.info("downstream history resync snapshot broadcast after upstream recovery")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.last_refresh_error = f"{type(exc).__name__}: {exc}"
                        LOG.error("REST bootstrap refresh failed: %s", self.last_refresh_error)
                        delay = 3600.0 if "418" in self.last_refresh_error else min(900.0, self._rest_backoff)
                        self._rest_retry_after = time.time() + delay
                        self._rest_backoff = min(900.0, self._rest_backoff * 2.0)
            await asyncio.sleep(30.0)

    async def persist_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(PERSIST_INTERVAL_SECONDS)
            if self._snapshot_dirty:
                await self.persist_snapshot()

    async def persist_snapshot(self) -> None:
        if self.snapshot is None:
            return
        payload = copy.deepcopy(self.snapshot)
        try:
            await asyncio.to_thread(self._write_snapshot_atomic, payload)
            self._snapshot_dirty = False
        except (OSError, ValueError) as exc:
            LOG.error("snapshot persistence failed validation or I/O: %s", exc)

    def _write_snapshot_atomic(self, payload: dict[str, Any]) -> None:
        if not _snapshot_is_valid(payload):
            raise ValueError("refusing to persist invalid market-data snapshot")
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.snapshot_path.with_suffix(self.snapshot_path.suffix + ".tmp")
        temp.write_text(
            json.dumps(payload, separators=(",", ":"), allow_nan=False),
            encoding="utf-8",
        )
        os.replace(temp, self.snapshot_path)

    def health_payload(self) -> dict[str, Any]:
        now = time.time()
        last_event_age = None if self.last_event_at is None else round(max(0.0, now - self.last_event_at), 3)
        snapshot_ms = _int((self.snapshot or {}).get("generated_at_ms"))
        snapshot_age = None if snapshot_ms <= 0 else round(max(0.0, now - snapshot_ms / 1000.0), 3)
        current_minute = int(now // 60)
        egress_60m = self._downstream_egress_window(current_minute - 59)
        egress_24h = self._downstream_egress_window(current_minute - (24 * 60 - 1))
        utc_day_start = datetime.fromtimestamp(now, timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        egress_utc_day = self._downstream_egress_window(int(utc_day_start.timestamp() // 60))
        return {
            "service": "binance-market-data-relay",
            "snapshot_ready": self.snapshot is not None,
            "upstream_connected": self.upstream_connected,
            "upstream_active": self._active,
            "upstream_paused_no_subscribers": not self._active and not self.subscribers,
            "idle_shutdowns_total": self._idle_shutdowns,
            "idle_shutdown_grace_seconds": IDLE_SHUTDOWN_GRACE_SECONDS,
            "upstream_healthy": bool(
                self.upstream_connected and last_event_age is not None and last_event_age <= EVENT_STALE_AFTER_SECONDS
            ),
            "symbols": len(SYMBOLS),
            "intervals": list(INTERVALS),
            "upstream_stream_count": len(SYMBOLS) * (len(INTERVALS) + 1),
            "last_event_age_seconds": last_event_age,
            "snapshot_age_seconds": snapshot_age,
            "subscriber_count": len(self.subscribers),
            "events_total": self._message_count,
            "closed_candles_total": self._closed_candle_count,
            "downstream_market_events_sent": self._downstream_market_events_sent,
            "downstream_market_events_coalesced": self._downstream_market_events_coalesced,
            "invalid_market_events_total": self._invalid_market_event_count,
            "downstream_market_coalesce_ratio": round(
                self._downstream_market_events_coalesced
                / max(1, self._downstream_market_events_sent + self._downstream_market_events_coalesced),
                4,
            ),
            "downstream_payload_bytes_sent_total": self._downstream_payload_bytes_sent,
            "downstream_payload_mb_sent_total": round(self._downstream_payload_bytes_sent / 1_000_000, 3),
            "downstream_messages_sent_total": self._downstream_messages_sent,
            "downstream_bootstrap_payload_bytes_sent_total": self._downstream_bootstrap_payload_bytes_sent,
            "downstream_bootstrap_messages_sent_total": self._downstream_bootstrap_messages_sent,
            "downstream_live_payload_bytes_sent_total": self._downstream_live_payload_bytes_sent,
            "downstream_live_messages_sent_total": self._downstream_live_messages_sent,
            "downstream_payload_bytes_last_60m": egress_60m["payload_bytes"],
            "downstream_payload_mb_last_60m": round(egress_60m["payload_bytes"] / 1_000_000, 3),
            "downstream_messages_last_60m": egress_60m["messages"],
            "downstream_payload_bytes_last_24h": egress_24h["payload_bytes"],
            "downstream_payload_mb_last_24h": round(egress_24h["payload_bytes"] / 1_000_000, 3),
            "downstream_messages_last_24h": egress_24h["messages"],
            "downstream_bootstrap_payload_bytes_last_24h": egress_24h["bootstrap_bytes"],
            "downstream_live_payload_bytes_last_24h": egress_24h["live_bytes"],
            "downstream_payload_bytes_utc_day": egress_utc_day["payload_bytes"],
            "downstream_payload_mb_utc_day": round(egress_utc_day["payload_bytes"] / 1_000_000, 3),
            "downstream_queue_peak_depth": self._downstream_queue_peak_depth,
            "downstream_queue_capacity": 512,
            "downstream_queue_overflow_disconnects_total": self._downstream_queue_overflow_disconnects,
            "rest_refreshes_total": self._rest_refresh_count,
            "pending_downstream_resync": self._pending_resync,
            "downstream_broadcast_intervals_seconds": {
                "ticker": DOWNSTREAM_TICKER_INTERVAL_SECONDS,
                "kline_5m_15m": DOWNSTREAM_FAST_KLINE_INTERVAL_SECONDS,
                "kline_1h_4h": DOWNSTREAM_SLOW_KLINE_INTERVAL_SECONDS,
                "closed_kline": "immediate",
            },
            "last_error": self.last_error,
            "last_refresh_error": self.last_refresh_error,
        }


async def health_handler(request: web.Request) -> web.Response:
    state: RelayState = request.app["relay_state"]
    return web.json_response(state.health_payload(), status=200)


async def snapshot_handler(request: web.Request) -> web.Response:
    state: RelayState = request.app["relay_state"]
    if not authorized(request.headers.get("Authorization"), state.token):
        return web.json_response({"error": "unauthorized"}, status=401)
    if state.snapshot is None:
        return web.json_response({"error": "snapshot_not_ready"}, status=503)
    try:
        return web.json_response(compact_snapshot(state.snapshot))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=503)


async def stream_handler(request: web.Request) -> web.StreamResponse:
    state: RelayState = request.app["relay_state"]
    if not authorized(request.headers.get("Authorization"), state.token):
        return web.json_response({"error": "unauthorized"}, status=401)
    await state.activate()
    if not await state.wait_for_snapshot():
        state.schedule_idle_shutdown()
        return web.json_response({"error": "snapshot_not_ready"}, status=503)
    websocket = web.WebSocketResponse(heartbeat=20.0, max_msg_size=4 * 1024 * 1024)
    await websocket.prepare(request)
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=512)
    state.cancel_idle_shutdown()
    state.subscribers[websocket] = queue
    sender: asyncio.Task | None = None
    try:
        bootstrap_message = state.compact_bootstrap_message()
        await websocket.send_str(bootstrap_message)
        state.record_downstream_send(bootstrap_message, bootstrap=True)

        async def send_pending() -> None:
            while not websocket.closed:
                message = await queue.get()
                await websocket.send_str(message)
                state.record_downstream_send(message)

        sender = asyncio.create_task(send_pending(), name="relay-subscriber-sender")
        async for message in websocket:
            if message.type == WSMsgType.ERROR:
                LOG.warning("downstream WebSocket error: %s", websocket.exception())
    finally:
        state.subscribers.pop(websocket, None)
        if sender is not None:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        if not websocket.closed:
            await websocket.close()
        state.schedule_idle_shutdown()
    return websocket


async def _startup(app: web.Application) -> None:
    await app["relay_state"].start()


async def _cleanup(app: web.Application) -> None:
    await app["relay_state"].stop()


def create_app(*, token: str | None = None, snapshot_path: str | Path | None = None) -> web.Application:
    resolved_token = token if token is not None else os.getenv("RELAY_SHARED_TOKEN", "")
    resolved_path = snapshot_path if snapshot_path is not None else os.getenv(
        "RELAY_SNAPSHOT_PATH", "/data/latest-market-data.json"
    )
    state = RelayState(token=resolved_token, snapshot_path=resolved_path)
    app = web.Application(client_max_size=1024 * 1024)
    app["relay_state"] = state
    app.router.add_get("/healthz", health_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/snapshot", snapshot_handler)
    app.router.add_get("/stream", stream_handler)
    app.on_startup.append(_startup)
    app.on_cleanup.append(_cleanup)
    return app


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        port = int(os.getenv("PORT", "8080"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("PORT must be a valid TCP port") from exc
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be in the range 1..65535")
    web.run_app(create_app(), host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
