"""Bybit Spot public WebSocket kline stream for a Paper-only venue lab.

Ticker updates can be supplied by the rate-controlled public REST poller.
This module has no account, order, or execution responsibilities.
"""
from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from typing import Any, Iterable, Mapping

import websockets

DEFAULT_BASE_URL = "wss://stream.bybit.com/v5/public/spot"
_INTERVAL_TO_BYBIT = {
    "5m": "5",
    "15m": "15",
    "1h": "60",
    "4h": "240",
}
# Keep enough closed 5m bars for the 24-hour structural-stop shadow horizon.
_HISTORY_LIMITS = {"5m": 300, "15m": 150, "1h": 60, "4h": 60}


class BybitMarketStream:
    """Bybit Spot ticker + kline stream used only by the venue comparison lab."""

    def __init__(
        self,
        symbols: Iterable[str],
        *,
        intervals: Iterable[str] = tuple(_INTERVAL_TO_BYBIT),
        base_url: str = DEFAULT_BASE_URL,
        reconnect_min_seconds: float = 2.0,
        reconnect_max_seconds: float = 60.0,
        stale_after_seconds: float = 30.0,
    ) -> None:
        self.symbols = tuple(dict.fromkeys(str(s).upper() for s in symbols if str(s).strip()))
        self.intervals = tuple(
            dict.fromkeys(str(i) for i in intervals if str(i) in _INTERVAL_TO_BYBIT)
        )
        self.base_url = str(base_url).rstrip("/")
        self.reconnect_min_seconds = max(0.5, float(reconnect_min_seconds))
        self.reconnect_max_seconds = max(
            self.reconnect_min_seconds, float(reconnect_max_seconds)
        )
        self.stale_after_seconds = max(1.0, float(stale_after_seconds))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._connected = False
        self.ticker_websocket_enabled = True
        self._last_event_at: float | None = None
        self._events_total = 0
        self._kline_events = 0
        self._ticker_events = 0
        self._ticker_rest_updates = 0
        self._closed_kline_events = 0
        self._reconnects = 0
        self._parse_errors = 0
        self._last_error: str | None = None
        self._latest_kline: dict[tuple[str, str], dict[str, Any]] = {}
        self._latest_closed_kline: dict[tuple[str, str], dict[str, Any]] = {}
        self._latest_ticker: dict[str, dict[str, Any]] = {}
        self._runtime_kline_history: dict[tuple[str, str], list[dict[str, Any]]] = {}

    @property
    def topic_names(self) -> list[str]:
        topics: list[str] = []
        for symbol in self.symbols:
            if self.ticker_websocket_enabled:
                topics.append(f"tickers.{symbol}")
            for interval in self.intervals:
                topics.append(f"kline.{_INTERVAL_TO_BYBIT[interval]}.{symbol}")
        return topics

    def set_ticker_websocket_enabled(self, enabled: bool) -> None:
        """Enable or disable ticker topics before the WebSocket thread starts."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("ticker subscription mode cannot change after stream start")
            self.ticker_websocket_enabled = bool(enabled)

    @staticmethod
    def _chunk_topics(topics: list[str], batch_size: int = 10) -> list[list[str]]:
        size = max(1, int(batch_size))
        return [topics[i : i + size] for i in range(0, len(topics), size)]

    @property
    def subscription_batches(self) -> list[list[str]]:
        """Split Spot subscriptions to respect Bybit per-request topic limits."""
        return self._chunk_topics(self.topic_names, 10)

    @property
    def stream_count(self) -> int:
        return len(self.topic_names)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_thread,
                daemon=True,
                name="bybit-market-websocket-paper-lab",
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run_thread(self) -> None:
        asyncio.run(self._run_loop())

    async def _heartbeat(self, websocket) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(20.0)
            if self._stop.is_set():
                return
            await websocket.send(json.dumps({"op": "ping"}))

    async def _run_loop(self) -> None:
        backoff = self.reconnect_min_seconds
        first_connect = True
        while not self._stop.is_set():
            heartbeat_task = None
            try:
                async with websockets.connect(
                    self.base_url,
                    ping_interval=None,
                    ping_timeout=None,
                    close_timeout=5,
                    max_size=4 * 1024 * 1024,
                ) as websocket:
                    for topics in self.subscription_batches:
                        await websocket.send(
                            json.dumps(
                                {
                                    "op": "subscribe",
                                    "args": topics,
                                }
                            )
                        )
                    heartbeat_task = asyncio.create_task(self._heartbeat(websocket))
                    with self._lock:
                        self._connected = True
                        self._last_error = None
                        if not first_connect:
                            self._reconnects += 1
                    first_connect = False
                    backoff = self.reconnect_min_seconds

                    async for message in websocket:
                        if self._stop.is_set():
                            break
                        self._consume_message(message)
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._last_error = f"{type(exc).__name__}: {exc}"
                if self._stop.is_set():
                    break
                await asyncio.sleep(backoff)
                backoff = min(self.reconnect_max_seconds, backoff * 2.0)
            finally:
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                with self._lock:
                    self._connected = False

    def _consume_message(self, message: str | bytes) -> None:
        try:
            raw = json.loads(message)
            if not isinstance(raw, Mapping):
                return
            topic = str(raw.get("topic") or "")
            now = time.time()
            if topic.startswith("tickers."):
                self._consume_ticker(raw, now)
            elif topic.startswith("kline."):
                self._consume_kline(raw, now)
        except Exception as exc:
            with self._lock:
                self._parse_errors += 1
                self._last_error = f"{type(exc).__name__}: {exc}"

    def _consume_ticker(self, payload: Mapping[str, Any], now: float) -> None:
        data = payload.get("data")
        items = data if isinstance(data, list) else [data]
        accepted = False
        for item in items:
            if not isinstance(item, Mapping):
                continue
            symbol = str(item.get("symbol") or "").upper()
            if symbol not in self.symbols:
                continue
            row = {
                "symbol": symbol,
                "lastPrice": _strict_float(item.get("lastPrice"), missing_default=math.nan),
                "bidPrice": _strict_float(item.get("bid1Price")),
                "askPrice": _strict_float(item.get("ask1Price")),
                "quoteVolume": _strict_float(item.get("turnover24h")),
                "volume": _strict_float(item.get("volume24h")),
                "priceChangePercent": _strict_float(item.get("price24hPcnt")) * 100.0,
                "highPrice": _strict_float(item.get("highPrice24h")),
                "lowPrice": _strict_float(item.get("lowPrice24h")),
                "event_time": payload.get("ts"),
                "received_at": now,
                "market_data_source": "BYBIT",
                "market_data_transport": "WEBSOCKET",
            }
            if not _valid_ticker(row):
                continue
            with self._lock:
                self._ticker_events += 1
                self._latest_ticker[symbol] = row
            accepted = True
        if accepted:
            with self._lock:
                self._events_total += 1
                self._last_event_at = now

    def _consume_kline(self, payload: Mapping[str, Any], now: float) -> None:
        topic = str(payload.get("topic") or "")
        parts = topic.split(".")
        if len(parts) != 3:
            return
        interval_raw = parts[1]
        symbol = parts[2].upper()
        interval = next(
            (name for name, raw in _INTERVAL_TO_BYBIT.items() if raw == interval_raw),
            None,
        )
        if interval is None or symbol not in self.symbols:
            return
        data = payload.get("data")
        items = data if isinstance(data, list) else [data]
        accepted = False
        for item in items:
            if not isinstance(item, Mapping):
                continue
            candle = {
                "open_time": _int(item.get("start")),
                "close_time": _int(item.get("end")),
                "open": _strict_float(item.get("open"), missing_default=math.nan),
                "high": _strict_float(item.get("high"), missing_default=math.nan),
                "low": _strict_float(item.get("low"), missing_default=math.nan),
                "close": _strict_float(item.get("close"), missing_default=math.nan),
                "volume": _strict_float(item.get("volume"), missing_default=math.nan),
                "quote_volume": _strict_float(item.get("turnover")),
                "is_closed": bool(item.get("confirm")),
                "event_time": payload.get("ts"),
                "received_at": now,
                "market_data_source": "BYBIT",
                "market_data_transport": "WEBSOCKET",
            }
            if not _valid_ohlcv(candle):
                continue
            with self._lock:
                self._kline_events += 1
                self._latest_kline[(symbol, interval)] = candle
                self._merge_history_locked(symbol, interval, candle)
                if candle["is_closed"]:
                    self._closed_kline_events += 1
                    self._latest_closed_kline[(symbol, interval)] = dict(candle)
            accepted = True
        if accepted:
            with self._lock:
                self._events_total += 1
                self._last_event_at = now

    def _merge_history_locked(
        self,
        symbol: str,
        interval: str,
        candle: Mapping[str, Any],
    ) -> None:
        key = (symbol, interval)
        open_time = _int(candle.get("open_time"))
        if open_time <= 0 or not _valid_ohlcv(candle):
            return
        history = self._runtime_kline_history.setdefault(key, [])
        replacement = dict(candle)
        for idx, existing in enumerate(history):
            if _int(existing.get("open_time")) == open_time:
                history[idx] = replacement
                break
        else:
            history.append(replacement)
        history.sort(key=lambda item: _int(item.get("open_time")))
        max_rows = int(_HISTORY_LIMITS.get(interval, 60))
        if len(history) > max_rows:
            del history[:-max_rows]

    def seed_kline_history(
        self,
        symbol: str,
        interval: str,
        candles: Iterable[Mapping[str, Any]],
    ) -> int:
        key = (str(symbol).upper(), str(interval))
        count = 0
        with self._lock:
            for item in candles:
                if not isinstance(item, Mapping):
                    continue
                open_time = _int(item.get("open_time"))
                if open_time <= 0:
                    continue
                row = dict(item)
                row.setdefault("market_data_source", "BYBIT")
                row.setdefault("market_data_transport", "REST_COLD_START")
                self._merge_history_locked(key[0], key[1], row)
                count += 1
        return count

    def get_kline_history(
        self,
        symbol: str,
        interval: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        key = (str(symbol).upper(), str(interval))
        with self._lock:
            rows = [dict(row) for row in self._runtime_kline_history.get(key, [])]
        return rows[-int(limit):] if limit and len(rows) > int(limit) else rows

    def get_latest_ticker(self, symbol: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._latest_ticker.get(str(symbol).upper())
            return dict(value) if isinstance(value, Mapping) else None

    def publish_ticker(
        self,
        ticker: Mapping[str, Any],
        *,
        transport: str = "REST_POLL",
        received_at: float | None = None,
    ) -> bool:
        """Publish a normalized public ticker into the venue-local cache."""
        symbol = str(ticker.get("symbol") or "").upper()
        if symbol not in self.symbols:
            return False
        row = dict(ticker)
        row["symbol"] = symbol
        row["lastPrice"] = _float(ticker.get("lastPrice"), math.nan)
        row["bidPrice"] = _float(ticker.get("bidPrice"), math.nan) if ticker.get("bidPrice") not in (None, "") else 0.0
        row["askPrice"] = _float(ticker.get("askPrice"), math.nan) if ticker.get("askPrice") not in (None, "") else 0.0
        row["quoteVolume"] = _float(ticker.get("quoteVolume"), math.nan) if ticker.get("quoteVolume") not in (None, "") else 0.0
        row["volume"] = _float(ticker.get("volume"), math.nan) if ticker.get("volume") not in (None, "") else 0.0
        row["priceChangePercent"] = _float(ticker.get("priceChangePercent"), math.nan) if ticker.get("priceChangePercent") not in (None, "") else 0.0
        if not _valid_ticker(row):
            return False
        try:
            row["received_at"] = time.time() if received_at is None else float(received_at)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(row["received_at"]):
            return False
        row["market_data_source"] = "BYBIT"
        row["market_data_transport"] = str(transport).upper()
        with self._lock:
            self._latest_ticker[symbol] = row
            if str(transport).upper() != "WEBSOCKET":
                self._ticker_rest_updates += 1
        return True

    def get_latest_closed_kline(self, symbol: str, interval: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._latest_closed_kline.get((str(symbol).upper(), str(interval)))
            return dict(value) if isinstance(value, Mapping) else None

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else float(now)
        with self._lock:
            age = None if self._last_event_at is None else max(0.0, current - self._last_event_at)
            key_count = len(self._runtime_kline_history)
            row_count = sum(len(rows) for rows in self._runtime_kline_history.values())
            latest_tickers = len(self._latest_ticker)
            latest_klines = len(self._latest_kline)
            return {
                "available": True,
                "mode": "PAPER_VENUE_LAB_BYBIT_WS",
                "connected": self._connected,
                "stream_count": self.stream_count,
                "ticker_websocket_enabled": self.ticker_websocket_enabled,
                "ticker_transport": "WEBSOCKET" if self.ticker_websocket_enabled else "REST_POLL",
                "symbol_count": len(self.symbols),
                "intervals": list(self.intervals),
                "expected_kline_streams": len(self.symbols) * len(self.intervals),
                "expected_tickers": len(self.symbols),
                "symbols_with_latest_kline": latest_klines,
                "tickers_with_latest": latest_tickers,
                "coverage_kline_percent": round(
                    latest_klines / float(max(1, len(self.symbols) * len(self.intervals))) * 100.0,
                    2,
                ),
                "coverage_ticker_percent": round(
                    latest_tickers / float(max(1, len(self.symbols))) * 100.0,
                    2,
                ),
                "last_event_age_seconds": None if age is None else round(age, 3),
                "event_stream_healthy": bool(
                    self._connected and age is not None and age <= self.stale_after_seconds
                ),
                "stale_after_seconds": self.stale_after_seconds,
                "events_total": self._events_total,
                "kline_events": self._kline_events,
                "ticker_events": self._ticker_events,
                "ticker_rest_updates": self._ticker_rest_updates,
                "closed_kline_events": self._closed_kline_events,
                "reconnects": self._reconnects,
                "parse_errors": self._parse_errors,
                "last_error": self._last_error,
                "kline_history_keys": key_count,
                "kline_history_rows": row_count,
            }


def _valid_ticker(ticker: Mapping[str, Any]) -> bool:
    try:
        last = float(ticker.get("lastPrice"))
        bid = float(ticker.get("bidPrice", 0.0) or 0.0)
        ask = float(ticker.get("askPrice", 0.0) or 0.0)
        volume = float(ticker.get("volume", 0.0) or 0.0)
        quote_volume = float(ticker.get("quoteVolume", 0.0) or 0.0)
        change = float(ticker.get("priceChangePercent", 0.0) or 0.0)
        if not all(math.isfinite(value) for value in (last, bid, ask, volume, quote_volume, change)):
            return False
        if last <= 0 or bid < 0 or ask < 0 or volume < 0 or quote_volume < 0:
            return False
        return not (bid > 0 and ask > 0 and bid > ask)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False


def _valid_ohlcv(candle: Mapping[str, Any]) -> bool:
    try:
        open_time = int(candle.get("open_time"))
        close_time = int(candle.get("close_time"))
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


def _strict_float(value: Any, *, missing_default: float = 0.0) -> float:
    """Preserve a malformed present field as NaN so the row validator rejects it."""
    if value is None or value == "":
        return float(missing_default)
    if isinstance(value, bool):
        return math.nan
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return math.nan
    return result if math.isfinite(result) else math.nan


def _float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else float(default)
    except (TypeError, ValueError, OverflowError):
        try:
            fallback = float(default)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return fallback if math.isfinite(fallback) else 0.0


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


__all__ = ["BybitMarketStream"]
