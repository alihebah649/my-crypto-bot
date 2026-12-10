"""Binance Spot WebSocket market feed with Paper market-data integration.

The stream remains isolated from strategy/risk/execution decisions, but when the
Paper entrypoint is running it becomes the authoritative Binance ticker source
and overlays the latest closed 5m/15m candle onto the canonical kline path.
REST remains a cold-start/stale-data fallback only.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import math
import threading
import time
from typing import Any, Iterable, Mapping

import websockets

DEFAULT_BASE_URL = "wss://stream.binance.com:9443/stream"
DEFAULT_INTERVALS = ("5m", "15m", "1h", "4h")
# 300 closed 5m bars cover the 24-hour shadow horizon plus restart buffer.
_RUNTIME_KLINE_HISTORY_LIMITS = {"5m": 300, "15m": 150, "1h": 60, "4h": 60}


class BinanceMarketStream:
    """Binance Spot ticker + kline stream used by the Paper market-data layer."""

    def __init__(
        self,
        symbols: Iterable[str],
        *,
        intervals: Iterable[str] = DEFAULT_INTERVALS,
        base_url: str = DEFAULT_BASE_URL,
        relay_url: str | None = None,
        relay_token: str | None = None,
        relay_fallback_url: str | None = None,
        relay_fallback_token: str | None = None,
        reconnect_min_seconds: float = 2.0,
        reconnect_max_seconds: float = 60.0,
        stale_after_seconds: float = 30.0,
        primary_probe_interval_seconds: float = 600.0,
        primary_probe_timeout_seconds: float = 30.0,
    ) -> None:
        self.symbols = tuple(dict.fromkeys(str(s).upper() for s in symbols if str(s).strip()))
        self.intervals = tuple(dict.fromkeys(str(i) for i in intervals))
        self.base_url = str(base_url).rstrip("/")
        self.relay_url = str(relay_url or "").strip()
        self.relay_token = str(relay_token or "").strip()
        self.relay_fallback_url = str(relay_fallback_url or "").strip()
        self.relay_fallback_token = str(relay_fallback_token or "").strip()
        if self.relay_url and not self.relay_token:
            raise ValueError("BINANCE_MARKET_DATA_RELAY_TOKEN is required when relay URL is configured")
        if self.relay_url and not self.relay_url.startswith(("wss://", "ws://")):
            raise ValueError("Binance market-data relay URL must use ws:// or wss://")
        if self.relay_fallback_url and not self.relay_url:
            raise ValueError("A primary BINANCE_MARKET_DATA_RELAY_WS_URL is required before configuring a fallback relay")
        if self.relay_fallback_url and not self.relay_fallback_token:
            raise ValueError("BINANCE_MARKET_DATA_RELAY_FALLBACK_TOKEN is required when fallback URL is configured")
        if self.relay_fallback_token and not self.relay_fallback_url:
            raise ValueError("Fallback relay token cannot be configured without a fallback URL")
        if self.relay_fallback_url and not self.relay_fallback_url.startswith(("wss://", "ws://")):
            raise ValueError("Binance fallback relay URL must use ws:// or wss://")
        if self.relay_fallback_url and self.relay_fallback_url == self.relay_url:
            raise ValueError("Primary and fallback Binance relay URLs must be different")
        self._relay_endpoints: list[dict[str, str]] = []
        if self.relay_url:
            self._relay_endpoints.append({
                "name": "primary",
                "url": self.relay_url,
                "token": self.relay_token,
            })
        if self.relay_fallback_url:
            self._relay_endpoints.append({
                "name": "fallback",
                "url": self.relay_fallback_url,
                "token": self.relay_fallback_token,
            })
        self._relay_endpoint_index = 0
        self._active_relay_endpoint: str | None = None
        self._relay_endpoint_switches = 0
        self.reconnect_min_seconds = max(0.5, float(reconnect_min_seconds))
        self.reconnect_max_seconds = max(self.reconnect_min_seconds, float(reconnect_max_seconds))
        self.stale_after_seconds = max(1.0, float(stale_after_seconds))
        # While serving the fallback relay, periodically verify that primary
        # can deliver a live market event before switching back. Keep the
        # fallback socket open throughout the probe to avoid a data gap.
        self.primary_probe_interval_seconds = max(1.0, float(primary_probe_interval_seconds))
        self.primary_probe_timeout_seconds = max(1.0, float(primary_probe_timeout_seconds))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Optional per-instance connector seam keeps failover tests isolated;
        # production defaults to the websockets package connector.
        self._websocket_connect = None
        self._connected = False
        self._last_event_at: float | None = None
        self._events_total = 0
        self._kline_events = 0
        self._ticker_events = 0
        self._closed_kline_events = 0
        self._reconnects = 0
        self._parse_errors = 0
        self._last_error: str | None = None
        self._latest_kline: dict[tuple[str, str], dict[str, Any]] = {}
        self._latest_closed_kline: dict[tuple[str, str], dict[str, Any]] = {}
        self._latest_ticker: dict[str, dict[str, Any]] = {}
        # Per-process Binance kline history. REST is used only to seed a
        # series when history is missing/insufficient; after that, closed and
        # live WebSocket candles keep the series current without repeated REST
        # refreshes.
        self._runtime_kline_history: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._runtime_kline_seeded: set[tuple[str, str]] = set()
        self._runtime_kline_seed_last_attempt: dict[tuple[str, str], float] = {}
        self._runtime_kline_rest_seed_count = 0
        self._runtime_kline_rest_retry_count = 0
        self._runtime_kline_manager_cache_seeds = 0
        self._runtime_kline_manager_cache_writes = 0
        self._runtime_kline_manager_cache_flushes = 0
        self._runtime_kline_manager_cache_dirty = False
        self._runtime_kline_manager_cache_last_flush_at = 0.0
        self._runtime_ticker_ws_hits = 0
        self._runtime_ticker_rest_fallbacks = 0
        self._runtime_ticker_rest_fallbacks_suppressed = 0
        self._runtime_kline_ws_overlays = 0
        self._runtime_integration_installed = False

    @property
    def stream_names(self) -> list[str]:
        result: list[str] = []
        for symbol in self.symbols:
            lower = symbol.lower()
            for interval in self.intervals:
                result.append(f"{lower}@kline_{interval}")
            result.append(f"{lower}@ticker")
        return result

    @property
    def stream_count(self) -> int:
        return len(self.stream_names)

    def build_url(self) -> str:
        streams = "/".join(self.stream_names)
        return f"{self.base_url}?streams={streams}"

    def start(self) -> None:
        self._install_runtime_integration()
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run_thread, daemon=True, name="binance-market-websocket-paper")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._flush_runtime_kline_manager_cache(force=True)

    def _run_thread(self) -> None:
        asyncio.run(self._run_loop())

    def _advance_relay_endpoint(self) -> str | None:
        """Rotate to the next configured relay after a connection or freshness failure."""
        if len(self._relay_endpoints) < 2:
            return None
        with self._lock:
            self._relay_endpoint_index = (self._relay_endpoint_index + 1) % len(self._relay_endpoints)
            self._relay_endpoint_switches += 1
            self._active_relay_endpoint = None
            return self._relay_endpoints[self._relay_endpoint_index]["name"]

    async def _probe_primary_relay(self, endpoint: Mapping[str, str], connector) -> bool:
        """Return True only after primary delivers a live ticker/kline event.

        Bootstrap snapshots deliberately do not qualify as recovery. This probe
        uses a short-lived second downstream connection while the fallback
        connection remains open and continues serving the bot.
        """
        connect_kwargs = {
            "ping_interval": 20,            "ping_timeout": 20,
            "close_timeout": 5,
            "max_size": 4 * 1024 * 1024,
        }
        parameters = inspect.signature(connector).parameters
        header_option = "additional_headers" if "additional_headers" in parameters else "extra_headers"
        connect_kwargs[header_option] = {"Authorization": f"Bearer {endpoint['token']}"}
        deadline = time.monotonic() + self.primary_probe_timeout_seconds
        try:
            async with connector(endpoint["url"], **connect_kwargs) as websocket:
                while not self._stop.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    try:
                        message = await asyncio.wait_for(websocket.recv(), timeout=remaining)
                    except asyncio.TimeoutError:
                        return False
                    if message is None:
                        return False
                    try:
                        raw = json.loads(message)
                        if isinstance(raw, Mapping) and raw.get("type") == "snapshot":
                            continue
                        payload = raw.get("data", raw) if isinstance(raw, Mapping) else raw
                        if not isinstance(payload, Mapping):
                            continue
                        event_type = str(payload.get("e") or "")
                        symbol = str(payload.get("s") or "").upper()
                        if event_type not in {"24hrTicker", "kline"} or symbol not in self.symbols:
                            continue
                        # Reuse the production parser/validators. A malformed
                        # ticker or candle must not count as primary recovery.
                        with self._lock:
                            events_before = self._events_total
                        self._consume_message(message)
                        with self._lock:
                            if self._events_total > events_before:
                                return True
                    except (TypeError, ValueError):
                        continue
        except Exception:
            return False
        return False

    async def _run_loop(self) -> None:
        backoff = self.reconnect_min_seconds
        first_connect = True
        # Freeze the configured endpoints for this worker's lifetime. A local
        # immutable tuple prevents accidental mutation from changing relay mode
        # into direct-Binance mode during a reconnect.
        relay_endpoints = tuple(dict(endpoint) for endpoint in self._relay_endpoints)
        relay_mode = bool(relay_endpoints)
        endpoint_index = 0
        next_primary_probe_at = time.monotonic() + self.primary_probe_interval_seconds
        connector = self._websocket_connect or websockets.connect

        while not self._stop.is_set():
            endpoint = (
                relay_endpoints[endpoint_index]
                if relay_mode
                else {"name": "direct", "url": self.build_url(), "token": ""}
            )
            try:
                target_url = endpoint["url"]
                connect_kwargs = {
                    "ping_interval": 20,
                    "ping_timeout": 20,
                    "close_timeout": 5,
                    "max_size": 4 * 1024 * 1024,
                }
                if relay_mode:
                    # websockets 12-13 use extra_headers; newer releases use
                    # additional_headers. Support both public API variants.
                    parameters = inspect.signature(connector).parameters
                    header_option = "additional_headers" if "additional_headers" in parameters else "extra_headers"
                    connect_kwargs[header_option] = {"Authorization": f"Bearer {endpoint['token']}"}
                async with connector(target_url, **connect_kwargs) as websocket:
                    with self._lock:
                        self._connected = True
                        self._active_relay_endpoint = endpoint["name"]
                        self._last_error = None
                        if not first_connect:
                            self._reconnects += 1
                    first_connect = False
                    backoff = self.reconnect_min_seconds
                    last_fallback_message_at = time.monotonic()
                    while not self._stop.is_set():
                        if (
                            relay_mode
                            and endpoint["name"] == "fallback"
                            and time.monotonic() >= next_primary_probe_at
                        ):
                            # Probe primary concurrently. Continue draining the
                            # fallback socket during the probe so the active feed
                            # is not paused while primary wakes or reconnects.
                            probe_task = asyncio.create_task(
                                self._probe_primary_relay(relay_endpoints[0], connector)
                            )
                            recovered = False
                            try:
                                while not probe_task.done() and not self._stop.is_set():
                                    try:
                                        message = await asyncio.wait_for(
                                            websocket.recv(), timeout=min(0.5, self.stale_after_seconds)
                                        )
                                    except asyncio.TimeoutError:
                                        if time.monotonic() - last_fallback_message_at >= self.stale_after_seconds:
                                            raise TimeoutError("fallback relay stopped delivering live data during primary probe")
                                        continue
                                    if message is None:
                                        raise ConnectionError("fallback relay WebSocket closed during primary probe")
                                    self._consume_message(message)
                                    last_fallback_message_at = time.monotonic()
                                if probe_task.done():
                                    recovered = await probe_task
                            finally:
                                if not probe_task.done():
                                    probe_task.cancel()
                                    try:
                                        await probe_task
                                    except asyncio.CancelledError:
                                        pass
                            next_primary_probe_at = time.monotonic() + self.primary_probe_interval_seconds
                            if recovered:
                                endpoint_index = 0
                                with self._lock:
                                    self._relay_endpoint_index = 0
                                    self._relay_endpoint_switches += 1
                                    self._active_relay_endpoint = None
                                    self._last_error = None
                                # Leave fallback only after primary delivers a
                                # live event; then reconnect normally to primary.
                                break
                            continue

                        if relay_mode:
                            # A live relay should continuously deliver ticker/kline
                            # events. A silent but technically open socket is stale.
                            message = await asyncio.wait_for(
                                websocket.recv(),
                                timeout=self.stale_after_seconds,
                            )
                            if message is None:
                                raise ConnectionError("relay WebSocket closed without a close frame")
                        else:
                            message = await websocket.recv()
                            if message is None:
                                raise ConnectionError("Binance WebSocket closed")
                        self._consume_message(message)
                        if endpoint["name"] == "fallback":
                            last_fallback_message_at = time.monotonic()
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._last_error = f"{type(exc).__name__}: {exc}"
                if self._stop.is_set():
                    break
                next_endpoint = None
                if relay_mode and len(relay_endpoints) > 1:
                    endpoint_index = (endpoint_index + 1) % len(relay_endpoints)
                    with self._lock:
                        self._relay_endpoint_index = endpoint_index
                        self._relay_endpoint_switches += 1
                        self._active_relay_endpoint = None
                    next_endpoint = relay_endpoints[endpoint_index]["name"]
                if next_endpoint:
                    # Try the alternate source promptly; keep the bounded
                    # exponential backoff for repeated failures across both.
                    self._last_error = f"{self._last_error}; switched_to={next_endpoint}"
                await asyncio.sleep(backoff)
                backoff = min(self.reconnect_max_seconds, backoff * 2.0)
            finally:
                with self._lock:
                    self._connected = False

    def _consume_message(self, message: str | bytes) -> None:
        try:
            raw = json.loads(message)
            if isinstance(raw, Mapping) and raw.get("type") == "snapshot":
                snapshot = raw.get("snapshot")
                if not isinstance(snapshot, Mapping):
                    raise ValueError("external relay bootstrap snapshot is invalid")
                self._consume_relay_snapshot(snapshot)
                return
            payload = raw.get("data", raw) if isinstance(raw, Mapping) else raw
            if not isinstance(payload, Mapping):
                return
            event_type = str(payload.get("e") or "")
            now = time.time()
            if event_type == "24hrTicker":
                self._consume_ticker(payload, now)
            elif event_type == "kline":
                self._consume_kline(payload, now)
        except Exception as exc:
            with self._lock:
                self._parse_errors += 1
                self._last_error = f"{type(exc).__name__}: {exc}"


    def _consume_relay_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        """Seed history from the relay without treating the snapshot as live data.

        Snapshot candles are historical bootstrap only. This deliberately does
        not advance the live-event clock or refresh the canonical manager cache;
        new entries still require fresh ticker/closed-candle observations.
        """
        if int(snapshot.get("schema_version", 0)) != 1:
            raise ValueError("unsupported external relay snapshot schema")
        if str(snapshot.get("source", "")) != "binance_spot_public_rest":
            raise ValueError("unexpected external relay snapshot source")
        symbols_payload = snapshot.get("symbols")
        if not isinstance(symbols_payload, Mapping):
            raise ValueError("external relay snapshot symbols are invalid")
        payload_symbols = {str(symbol).upper() for symbol in symbols_payload}
        if not set(self.symbols).issubset(payload_symbols):
            raise ValueError("external relay snapshot does not cover subscribed symbols")
        if int(snapshot.get("symbol_count", 0)) != len(symbols_payload):
            raise ValueError("external relay snapshot symbol_count mismatch")

        now = time.time()
        generated_at_ms = _int(snapshot.get("generated_at_ms"))
        now_ms = int(now * 1000)
        for symbol in self.symbols:
            item = symbols_payload.get(symbol)
            if not isinstance(item, Mapping):
                raise ValueError(f"external relay snapshot payload is missing {symbol}")
            raw_ticker = item.get("ticker")
            if isinstance(raw_ticker, Mapping):
                ticker_event_ms = _int(
                    raw_ticker.get("_relay_event_time_ms")
                    or raw_ticker.get("event_time")
                    or generated_at_ms
                )
                ticker_received_at = min(now, ticker_event_ms / 1000.0) if ticker_event_ms > 0 else 0.0
                ticker = {
                    "symbol": symbol,
                    "lastPrice": _optional_float(raw_ticker.get("lastPrice", raw_ticker.get("c")), missing_default=math.nan),
                    "bidPrice": _optional_float(raw_ticker.get("bidPrice", raw_ticker.get("b"))),
                    "askPrice": _optional_float(raw_ticker.get("askPrice", raw_ticker.get("a"))),
                    "quoteVolume": _optional_float(raw_ticker.get("quoteVolume", raw_ticker.get("q"))),
                    "priceChangePercent": _optional_float(raw_ticker.get("priceChangePercent", raw_ticker.get("P"))),
                    "event_time": ticker_event_ms,
                    "received_at": ticker_received_at,
                    "market_data_source": "BINANCE",
                    "market_data_transport": "RELAY_BOOTSTRAP",
                }
                if _valid_ticker(ticker):
                    with self._lock:
                        self._latest_ticker[symbol] = ticker

            raw_klines = item.get("klines")
            if not isinstance(raw_klines, Mapping):
                raise ValueError(f"external relay klines are missing for {symbol}")
            for interval in self.intervals:
                raw_rows = raw_klines.get(interval)
                if not isinstance(raw_rows, list):
                    raise ValueError(f"external relay history is missing for {symbol} {interval}")
                rows: list[dict[str, Any]] = []
                for row in raw_rows:
                    if not isinstance(row, Mapping):
                        continue
                    open_time = _int(row.get("open_time"))
                    close_time = _int(row.get("close_time"))
                    if open_time <= 0 or close_time <= 0 or close_time >= now_ms:
                        continue
                    rows.append({
                        "open_time": open_time,
                        "close_time": close_time,
                        "open": _optional_float(row.get("open"), missing_default=math.nan),
                        "high": _optional_float(row.get("high"), missing_default=math.nan),
                        "low": _optional_float(row.get("low"), missing_default=math.nan),
                        "close": _optional_float(row.get("close"), missing_default=math.nan),
                        "volume": _optional_float(row.get("volume"), missing_default=math.nan),
                        "quote_volume": _optional_float(row.get("quote_volume")),
                        "is_closed": True,
                        "event_time": generated_at_ms,
                        "received_at": min(now, close_time / 1000.0),
                        "market_data_source": "BINANCE",
                        "market_data_transport": "RELAY_BOOTSTRAP",
                    })
                rows.sort(key=lambda candle: _int(candle.get("open_time")))
                self._seed_runtime_kline_history(
                    symbol,
                    interval,
                    rows,
                    required_limit=_RUNTIME_KLINE_HISTORY_LIMITS.get(interval, 60),
                )
                if rows:
                    with self._lock:
                        self._latest_closed_kline[(symbol, interval)] = dict(rows[-1])

    def _consume_ticker(self, payload: Mapping[str, Any], now: float) -> None:
        symbol = str(payload.get("s") or "").upper()
        if symbol not in self.symbols:
            return
        last_price = _optional_float(payload.get("c"), missing_default=math.nan)
        if not math.isfinite(last_price) or last_price <= 0:
            return
        ticker = {"symbol": symbol, "lastPrice": last_price, "bidPrice": _optional_float(payload.get("b")), "askPrice": _optional_float(payload.get("a")), "quoteVolume": _optional_float(payload.get("q")), "priceChangePercent": _optional_float(payload.get("P")), "event_time": payload.get("E"), "received_at": now, "market_data_source": "BINANCE", "market_data_transport": "WEBSOCKET"}
        if not _valid_ticker(ticker):
            return
        with self._lock:
            self._ticker_events += 1
            self._latest_ticker[symbol] = ticker
            self._events_total += 1
            self._last_event_at = now

    def _consume_kline(self, payload: Mapping[str, Any], now: float) -> None:
        symbol = str(payload.get("s") or "").upper()
        kline = payload.get("k")
        if symbol not in self.symbols or not isinstance(kline, Mapping):
            return
        interval = str(kline.get("i") or "")
        if interval not in self.intervals:
            return
        candle = {"open_time": _int(kline.get("t")), "close_time": _int(kline.get("T")), "open": _optional_float(kline.get("o"), missing_default=math.nan), "high": _optional_float(kline.get("h"), missing_default=math.nan), "low": _optional_float(kline.get("l"), missing_default=math.nan), "close": _optional_float(kline.get("c"), missing_default=math.nan), "volume": _optional_float(kline.get("v"), missing_default=math.nan), "quote_volume": _optional_float(kline.get("q")), "is_closed": bool(kline.get("x")), "event_time": payload.get("E"), "received_at": now, "market_data_source": "BINANCE", "market_data_transport": "WEBSOCKET"}
        if not _valid_ohlcv(candle):
            return
        with self._lock:
            self._kline_events += 1
            self._latest_kline[(symbol, interval)] = candle
            self._merge_runtime_kline_locked(symbol, interval, candle)
            is_closed = bool(candle["is_closed"])
            if is_closed:
                self._closed_kline_events += 1
                self._latest_closed_kline[(symbol, interval)] = candle
            self._events_total += 1
            self._last_event_at = now
        if is_closed:
            self._persist_runtime_kline_to_manager_cache(symbol, interval)

    def get_latest_kline(self, symbol: str, interval: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._latest_kline.get((str(symbol).upper(), str(interval)))
            return dict(value) if isinstance(value, Mapping) else None

    def get_latest_closed_kline(self, symbol: str, interval: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._latest_closed_kline.get((str(symbol).upper(), str(interval)))
            return dict(value) if isinstance(value, Mapping) else None

    def get_kline_history(self, symbol: str, interval: str, limit: int) -> list[dict[str, Any]]:
        """Return a bounded copy of the locally buffered Binance kline history."""
        return self._runtime_kline_snapshot_rows(str(symbol).upper(), str(interval), int(limit))

    def seed_kline_history(
        self,
        symbol: str,
        interval: str,
        candles: Iterable[Mapping[str, Any]],
    ) -> int:
        """Seed local history from a cold-start REST response."""
        return self._seed_runtime_kline_history(
            str(symbol).upper(),
            str(interval),
            candles,
            required_limit=_RUNTIME_KLINE_HISTORY_LIMITS.get(str(interval), 60),
        )

    def get_latest_ticker(self, symbol: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._latest_ticker.get(str(symbol).upper())
            return dict(value) if isinstance(value, Mapping) else None

    def _fresh_ticker(self, symbol: str) -> dict[str, Any] | None:
        ticker = self.get_latest_ticker(symbol)
        if not ticker:
            return None
        received_at = _float(ticker.get("received_at"))
        if received_at <= 0 or time.time() - received_at > self.stale_after_seconds:
            return None
        return ticker

    def _merge_runtime_kline_locked(
        self,
        symbol: str,
        interval: str,
        candle: Mapping[str, Any],
    ) -> None:
        key = (str(symbol).upper(), str(interval))
        open_time = _int(candle.get("open_time"))
        if open_time <= 0:
            return
        history = self._runtime_kline_history.setdefault(key, [])
        replacement = dict(candle)
        for index, existing in enumerate(history):
            if _int(existing.get("open_time")) == open_time:
                history[index] = replacement
                break
        else:
            history.append(replacement)
        history.sort(key=lambda item: _int(item.get("open_time")))
        history_limit = int(_RUNTIME_KLINE_HISTORY_LIMITS.get(str(interval), 60))
        if len(history) > history_limit:
            del history[:-history_limit]

    def _seed_runtime_kline_history(
        self,
        symbol: str,
        interval: str,
        candles: Iterable[Mapping[str, Any]],
        *,
        required_limit: int | None = None,
    ) -> int:
        key = (str(symbol).upper(), str(interval))
        normalized: dict[int, dict[str, Any]] = {}
        for item in candles:
            if not isinstance(item, Mapping):
                continue
            open_time = _int(item.get("open_time"))
            if open_time <= 0 or not _valid_ohlcv(item):
                continue
            normalized[open_time] = dict(item)
        if not normalized:
            return 0
        with self._lock:
            existing = {
                _int(item.get("open_time")): dict(item)
                for item in self._runtime_kline_history.get(key, [])
                if _int(item.get("open_time")) > 0
            }
            existing.update(normalized)
            rows = [existing[key] for key in sorted(existing)]
            history_limit = int(_RUNTIME_KLINE_HISTORY_LIMITS.get(str(interval), 60))
            self._runtime_kline_history[key] = rows[-history_limit:]
            if required_limit is None or len(self._runtime_kline_history[key]) >= int(required_limit):
                self._runtime_kline_seeded.add(key)
        return len(rows)

    def _runtime_kline_snapshot_rows(
        self,
        symbol: str,
        interval: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        key = (str(symbol).upper(), str(interval))
        with self._lock:
            rows = self._runtime_kline_history.get(key, [])
            if not rows:
                return []
            result = [dict(row) for row in rows]
        return result[-int(limit):] if limit and len(result) > int(limit) else result

    def _hydrate_runtime_kline_from_manager_cache(
        self,
        symbol: str,
        interval: str,
        limit: int,
    ) -> bool:
        key = (str(symbol).upper(), str(interval))
        try:
            import shadow_main_legacy as legacy_runtime
            manager = getattr(legacy_runtime, "market_data_manager", None)
            if manager is None or not hasattr(manager, "cache"):
                return False
            cache_key = f"{key[1]}:{key[0]}:{int(limit)}"
            snapshot = manager.cache.get(cache_key)
            if snapshot is None:
                return False
            payload = snapshot.payload
            if not isinstance(payload, list):
                return False
            seeded_count = self._seed_runtime_kline_history(
                key[0],
                key[1],
                payload,
                required_limit=int(limit),
            )
            if seeded_count <= 0:
                return False
            with self._lock:
                self._runtime_kline_manager_cache_seeds += 1
            return key in self._runtime_kline_seeded
        except Exception:
            return False

    def _persist_runtime_kline_to_manager_cache(
        self,
        symbol: str,
        interval: str,
    ) -> None:
        """Update the canonical cache in memory and flush it at a bounded cadence.

        Closed WebSocket candles arrive frequently across 88 streams. Persisting
        the entire JSON cache file for every close causes repeated whole-cache
        serialization and unnecessary RSS/allocator pressure. The in-memory
        cache remains current on each close; disk persistence is coalesced to at
        most once per minute, with a forced flush on clean shutdown.
        """
        key = (str(symbol).upper(), str(interval))
        try:
            import shadow_main_legacy as legacy_runtime
            manager = getattr(legacy_runtime, "market_data_manager", None)
            if manager is None or not hasattr(manager, "cache"):
                return
            with self._lock:
                rows = [dict(row) for row in self._runtime_kline_history.get(key, [])]
            if not rows:
                return
            canonical_limit = 150 if key[1] == "15m" else 60
            if len(rows) < canonical_limit:
                return
            rows = rows[-canonical_limit:]
            cache_key = f"{key[1]}:{key[0]}:{canonical_limit}"
            cache = manager.cache
            cache.put(cache_key, rows, fetched_at=time.time(), persist=False)
            now = time.time()
            with self._lock:
                self._runtime_kline_manager_cache_writes += 1
                self._runtime_kline_manager_cache_dirty = True
                last_flush = self._runtime_kline_manager_cache_last_flush_at
                should_flush = now - last_flush >= 60.0
            if should_flush:
                self._flush_runtime_kline_manager_cache(force=True)
        except Exception:
            # Cache persistence is an optimization/data-continuity aid; never
            # make the WebSocket consumer fail because the local cache cannot
            # be written.
            return

    def _flush_runtime_kline_manager_cache(self, *, force: bool = False) -> bool:
        try:
            import shadow_main_legacy as legacy_runtime
            manager = getattr(legacy_runtime, "market_data_manager", None)
            if manager is None or not hasattr(manager, "cache"):
                return False
            cache = manager.cache
            with self._lock:
                dirty = self._runtime_kline_manager_cache_dirty
                last_flush = self._runtime_kline_manager_cache_last_flush_at
            if not dirty:
                return False
            now = time.time()
            if not force and now - last_flush < 60.0:
                return False
            cache.flush()
            with self._lock:
                self._runtime_kline_manager_cache_last_flush_at = now
                self._runtime_kline_manager_cache_flushes += 1
                self._runtime_kline_manager_cache_dirty = False
            return True
        except Exception:
            return False

    def _install_runtime_integration(self) -> None:
        """Install the smallest possible adapter into the existing Paper path."""
        if self._runtime_integration_installed:
            return
        try:
            import shadow_main_legacy as legacy
        except Exception:
            return
        if getattr(legacy, "_binance_ws_market_data_integration_installed", False):
            self._runtime_integration_installed = True
            return
        original_ticker_fetch = getattr(legacy, "fetch_24h_tickers", None)
        original_kline_fetch = getattr(legacy, "fetch_klines", None)
        if not callable(original_ticker_fetch) or not callable(original_kline_fetch):
            return
        binance_set = set(getattr(legacy, "_BINANCE_MARKET_DATA_SYMBOL_SET", ()))
        if not binance_set:
            split = len(self.symbols) // 2
            binance_set = set(self.symbols[:split])
        has_bybit_symbol_set = hasattr(legacy, "_BYBIT_MARKET_DATA_SYMBOL_SET")
        bybit_set = set(getattr(legacy, "_BYBIT_MARKET_DATA_SYMBOL_SET", ()))
        # Older standalone integration contexts may not publish a Bybit set;
        # preserve their historical split only when the attribute is absent.
        # An explicitly empty set is meaningful for Binance-only MAIN and must
        # not be expanded into an inferred Bybit lane.
        if not has_bybit_symbol_set:
            bybit_set = set(self.symbols) - binance_set

        def fetch_tickers(symbols=None):
            requested = [str(s).upper() for s in (symbols if symbols is not None else self.symbols)]
            result: dict[str, dict] = {}
            # Do not make a Binance REST fallback batch before this process has
            # successfully served at least one fresh WebSocket ticker. Render
            # restarts begin with an empty stream buffer; that cold-start batch
            # can trigger HTTP 418 while returning no useful data. Capture this
            # before consuming any ticker rows in the current call so the first
            # observation remains WebSocket-only.
            with self._lock:
                ws_fallback_ready = self._runtime_ticker_ws_hits > 0
            ws_symbols = [s for s in requested if s in binance_set]
            fallback_symbols = []
            for symbol in ws_symbols:
                ticker = self._fresh_ticker(symbol)
                if ticker is None:
                    fallback_symbols.append(symbol)
                else:
                    result[symbol] = dict(ticker)
                    with self._lock:
                        self._runtime_ticker_ws_hits += 1
            if fallback_symbols:
                try:
                    stream_state = self.snapshot()
                    websocket_healthy = bool(stream_state.get("event_stream_healthy"))
                except Exception:
                    websocket_healthy = False
                # Keep REST fallback for an isolated missing/stale ticker only
                # after the WebSocket lane has already demonstrated useful,
                # healthy data. If the stream is cold or down, fail closed for
                # this cycle and let the next market cycle consume WS snapshots.
                if ws_fallback_ready and result and websocket_healthy and not self.relay_url:
                    fallback = original_ticker_fetch(fallback_symbols)
                    for symbol, ticker in fallback.items():
                        row = dict(ticker)
                        row.setdefault("market_data_source", "BINANCE")
                        row["market_data_transport"] = "REST_FALLBACK"
                        result[symbol] = row
                        with self._lock:
                            self._runtime_ticker_rest_fallbacks += 1
                else:
                    with self._lock:
                        self._runtime_ticker_rest_fallbacks_suppressed += len(fallback_symbols)
            bybit_symbols = [s for s in requested if s in bybit_set and s not in binance_set]
            if bybit_symbols:
                for symbol, ticker in original_ticker_fetch(bybit_symbols).items():
                    result[symbol] = dict(ticker)
            return {symbol: result[symbol] for symbol in requested if symbol in result}

        def fetch_klines(symbol: str, interval: str, limit: int):
            normalized_symbol = str(symbol).upper()
            normalized_interval = str(interval)
            if normalized_symbol not in binance_set or normalized_interval not in self.intervals:
                return original_kline_fetch(symbol, interval, limit)

            key = (normalized_symbol, normalized_interval)
            now = time.time()
            rows = self._runtime_kline_snapshot_rows(normalized_symbol, normalized_interval, limit)

            # Prefer the existing canonical MarketDataManager cache as the
            # historical seed. This lets Binance WebSocket become the live
            # updater even when Binance REST is blocked by an IP-level guard.
            if len(rows) < int(limit) and key not in self._runtime_kline_seeded:
                if self._hydrate_runtime_kline_from_manager_cache(
                    normalized_symbol,
                    normalized_interval,
                    int(limit),
                ):
                    rows = self._runtime_kline_snapshot_rows(
                        normalized_symbol,
                        normalized_interval,
                        limit,
                    )

            # A relay connection must never expose partial history as if it
            # were a strategy-ready series. It also must not fall back to REST.
            if self.relay_url and len(rows) < int(limit):
                return []

            # Preserve the existing Paper kline wave scheduler for cold starts.
            # A symbol outside the claimed wave waits for its scheduler slot
            # rather than creating a startup REST burst.
            allowed_symbols = None
            try:
                import shadow_main_legacy as legacy_runtime
                candidate = getattr(
                    legacy_runtime, "_market_data_kline_refresh_symbols", None
                )
                if isinstance(candidate, set):
                    allowed_symbols = candidate
            except Exception:
                allowed_symbols = None

            if len(rows) < int(limit) and allowed_symbols is not None:
                if normalized_symbol not in allowed_symbols:
                    return rows

            # REST is a cold-start seed, not a periodic refresh. Once the
            # series has enough history, WebSocket updates replace/append the
            # current candle and each newly closed candle in-place.
            with self._lock:
                seeded = key in self._runtime_kline_seeded

            if not seeded and not self.relay_url:
                with self._lock:
                    last_attempt = self._runtime_kline_seed_last_attempt.get(key, 0.0)
                    can_attempt = now - last_attempt >= 300.0
                    if can_attempt:
                        self._runtime_kline_seed_last_attempt[key] = now
                if can_attempt:
                    data = original_kline_fetch(symbol, interval, limit)
                    seeded_count = self._seed_runtime_kline_history(
                        normalized_symbol,
                        normalized_interval,
                        data or [],
                        required_limit=int(limit),
                    )
                    with self._lock:
                        if seeded_count and key in self._runtime_kline_seeded:
                            self._runtime_kline_rest_seed_count += 1
                        else:
                            self._runtime_kline_rest_retry_count += 1
                    rows = self._runtime_kline_snapshot_rows(
                        normalized_symbol,
                        normalized_interval,
                        limit
                    )

            if not rows:
                return []

            with self._lock:
                self._runtime_kline_ws_overlays += 1
            return rows

        legacy.fetch_24h_tickers = fetch_tickers
        legacy.fetch_klines = fetch_klines

        # Critical binding: fetch_strategy_data is a function defined inside
        # shadow_main_legacy, so its global lookup table must explicitly point
        # at the WS-aware fetcher. Patching only the module attribute is not
        # sufficient when another wrapper has already captured the function.
        strategy_fetch = getattr(legacy, "fetch_strategy_data", None)
        strategy_globals = getattr(strategy_fetch, "__globals__", None)
        if isinstance(strategy_globals, dict):
            strategy_globals["fetch_24h_tickers"] = fetch_tickers
            strategy_globals["fetch_klines"] = fetch_klines
        legacy._binance_ws_market_data_integration_installed = True
        legacy.binance_market_stream = self
        self._runtime_integration_installed = True

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else float(now)
        with self._lock:
            last_age = None if self._last_event_at is None else max(0.0, current - self._last_event_at)
            expected_kline_keys = {
                (symbol, interval)
                for symbol in self.symbols
                for interval in self.intervals
            }
            present_kline_keys = set(self._latest_kline)
            missing_kline_series = sorted(
                f"{symbol}:{interval}"
                for symbol, interval in expected_kline_keys - present_kline_keys
            )
            kline_coverage_by_interval = {
                interval: sum(
                    1 for symbol in self.symbols
                    if (symbol, interval) in present_kline_keys
                )
                for interval in self.intervals
            }
            missing_ticker_symbols = sorted(
                symbol for symbol in self.symbols if symbol not in self._latest_ticker
            )
            latest_kline_count = len(present_kline_keys)
            latest_ticker_count = len(self._latest_ticker)
            history_key_count = len(self._runtime_kline_history)
            history_rows = sum(len(rows) for rows in self._runtime_kline_history.values())
            return {
                "available": True,
                "mode": "PAPER_AUTHORITATIVE_BINANCE_WS",
                "transport": "EXTERNAL_RELAY" if self.relay_url else "BINANCE_DIRECT",
                "connected": self._connected,
                "relay_failover_enabled": len(self._relay_endpoints) > 1,
                "relay_endpoint_count": len(self._relay_endpoints),
                "active_relay_endpoint": self._active_relay_endpoint,
                "relay_endpoint_switches": self._relay_endpoint_switches,
                "stream_count": self.stream_count,
                "symbol_count": len(self.symbols),
                "intervals": list(self.intervals),
                "symbols_with_latest_kline": latest_kline_count,
                "expected_kline_streams": len(expected_kline_keys),
                "kline_coverage_by_interval": kline_coverage_by_interval,
                "missing_kline_series": missing_kline_series,
                "tickers_with_latest": latest_ticker_count,
                "expected_tickers": len(self.symbols),
                "missing_ticker_symbols": missing_ticker_symbols,
                "coverage_kline_percent": round(
                    latest_kline_count / float(max(1, len(expected_kline_keys))) * 100.0, 2
                ),
                "coverage_ticker_percent": round(
                    latest_ticker_count / float(max(1, len(self.symbols))) * 100.0, 2
                ),
                "last_event_age_seconds": None if last_age is None else round(last_age, 3),
                "event_stream_healthy": bool(
                    self._connected and last_age is not None and last_age <= self.stale_after_seconds
                ),
                "stale_after_seconds": self.stale_after_seconds,
                "events_total": self._events_total,
                "kline_events": self._kline_events,
                "ticker_events": self._ticker_events,
                "closed_kline_events": self._closed_kline_events,
                "reconnects": self._reconnects,
                "parse_errors": self._parse_errors,
                "last_error": self._last_error,
                "runtime_integration": {
                    "installed": self._runtime_integration_installed,
                    "ticker_ws_hits": self._runtime_ticker_ws_hits,
                    "ticker_rest_fallbacks": self._runtime_ticker_rest_fallbacks,
                    "ticker_rest_fallbacks_suppressed": self._runtime_ticker_rest_fallbacks_suppressed,
                    "kline_ws_overlays": self._runtime_kline_ws_overlays,
                    "kline_rest_seeds": self._runtime_kline_rest_seed_count,
                    "kline_rest_retries": self._runtime_kline_rest_retry_count,
                    "kline_manager_cache_seeds": self._runtime_kline_manager_cache_seeds,
                    "kline_manager_cache_writes": self._runtime_kline_manager_cache_writes,
                    "kline_manager_cache_flushes": self._runtime_kline_manager_cache_flushes,
                    "kline_history_keys": history_key_count,
                    "kline_history_rows": history_rows,
                },
            }


def _valid_ticker(ticker: Mapping[str, Any]) -> bool:
    try:
        last = float(ticker.get("lastPrice"))
        bid = float(ticker.get("bidPrice", 0.0) or 0.0)
        ask = float(ticker.get("askPrice", 0.0) or 0.0)
        quote_volume = float(ticker.get("quoteVolume", 0.0) or 0.0)
        change = float(ticker.get("priceChangePercent", 0.0) or 0.0)
        if not all(math.isfinite(value) for value in (last, bid, ask, quote_volume, change)):
            return False
        if last <= 0 or bid < 0 or ask < 0 or quote_volume < 0:
            return False
        return not (bid > 0 and ask > 0 and bid > ask)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False


def _valid_ohlcv(candle: Mapping[str, Any]) -> bool:
    try:
        open_time = int(candle.get("open_time"))
        raw_close_time = candle.get("close_time")
        close_time = open_time if raw_close_time is None else int(raw_close_time)
        open_price = float(candle.get("open"))
        high_price = float(candle.get("high"))
        low_price = float(candle.get("low"))
        close_price = float(candle.get("close"))
        volume = float(candle.get("volume"))
        raw_quote_volume = candle.get("quote_volume")
        quote_volume = 0.0 if raw_quote_volume in (None, "") else float(raw_quote_volume)
        return (
            open_time > 0 and close_time >= open_time
            and all(math.isfinite(value) and value > 0 for value in
                    (open_price, high_price, low_price, close_price))
            and math.isfinite(volume) and volume >= 0
            and math.isfinite(quote_volume) and quote_volume >= 0
            and high_price >= max(open_price, close_price, low_price)
            and low_price <= min(open_price, close_price, high_price)
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _optional_float(value: Any, *, missing_default: float = 0.0) -> float:
    """Distinguish an absent optional field from a present malformed number."""
    if value is None or value == "":
        return float(missing_default)
    if isinstance(value, bool):
        return math.nan
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return math.nan
    return result if math.isfinite(result) else math.nan


def _float(value: Any) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


__all__ = ["BinanceMarketStream"]