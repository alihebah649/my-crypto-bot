"""Rate-controlled per-symbol REST ticker updates for hosted Paper venue labs.

This module only reads public market data. It has no account, order, or
execution responsibilities. Requests are serialized over each client's
persistent HTTP session and spaced evenly across the polling interval.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Mapping


class VenueTickerPoller:
    """Refresh venue tickers without a high-frequency ticker WebSocket feed."""

    def __init__(
        self,
        *,
        venue: str,
        client: Any,
        stream: Any,
        symbols: list[str] | tuple[str, ...],
        interval_seconds: float = 5.0,
    ) -> None:
        self.venue = str(venue).upper()
        self.client = client
        self.stream = stream
        self._symbols = tuple(dict.fromkeys(str(s).upper() for s in symbols if str(s).strip()))
        try:
            configured_interval = float(interval_seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("ticker poll interval must be finite") from exc
        if not math.isfinite(configured_interval):
            raise ValueError("ticker poll interval must be finite")
        self.interval_seconds = max(5.0, min(30.0, configured_interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._cycles = 0
        self._requests = 0
        self._updates = 0
        self._errors = 0
        self._last_error: str | None = None
        self._last_success_at: float | None = None
        self._errors_by_symbol: dict[str, int] = {}
        self._last_error_by_symbol: dict[str, str] = {}
        self._last_success_at_by_symbol: dict[str, float] = {}
        self._last_cycle_seconds = 0.0
        self._last_cycle_at: float | None = None

    def set_symbols(self, symbols: list[str] | tuple[str, ...]) -> None:
        normalized = tuple(dict.fromkeys(str(s).upper() for s in symbols if str(s).strip()))
        with self._lock:
            self._symbols = normalized
            self._last_success_at_by_symbol = {
                symbol: timestamp
                for symbol, timestamp in self._last_success_at_by_symbol.items()
                if symbol in normalized
            }
            self._last_error_by_symbol = {
                symbol: error
                for symbol, error in self._last_error_by_symbol.items()
                if symbol in normalized
            }

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                daemon=True,
                name=f"{self.venue.lower()}-paper-ticker-rest-poller",
            )
            self._thread.start()

    def _poll_symbol(self, symbol: str) -> bool:
        with self._lock:
            self._requests += 1
        try:
            ticker = self.client.fetch_ticker(symbol)
            if not isinstance(ticker, Mapping):
                raise ValueError("INVALID_TICKER_RESPONSE")
            returned_symbol = str(ticker.get("symbol") or symbol).upper()
            price = float(ticker.get("lastPrice") or 0.0)
            if returned_symbol != symbol or not math.isfinite(price) or price <= 0.0:
                raise ValueError("INVALID_TICKER_SYMBOL_OR_PRICE")
            for field in ("bidPrice", "askPrice", "volume", "quoteVolume", "highPrice", "lowPrice", "priceChangePercent"):
                if ticker.get(field) is None:
                    continue
                value = float(ticker[field])
                if not math.isfinite(value):
                    raise ValueError(f"INVALID_TICKER_{field.upper()}")
                if field in {"bidPrice", "askPrice", "volume", "quoteVolume", "highPrice", "lowPrice"} and value < 0:
                    raise ValueError(f"INVALID_TICKER_{field.upper()}")
            bid = float(ticker.get("bidPrice") or price)
            ask = float(ticker.get("askPrice") or price)
            if bid > 0 and ask > 0 and bid > ask:
                raise ValueError("INVALID_TICKER_CROSSED_BOOK")
            accepted = bool(self.stream.publish_ticker(ticker, transport="REST_POLL"))
            if not accepted:
                raise ValueError("TICKER_PUBLISH_REJECTED")
        except Exception as exc:
            with self._lock:
                self._errors += 1
                self._last_error = type(exc).__name__
                self._errors_by_symbol[symbol] = self._errors_by_symbol.get(symbol, 0) + 1
                self._last_error_by_symbol[symbol] = type(exc).__name__
            return False

        with self._lock:
            success_at = time.monotonic()
            self._updates += 1
            self._last_success_at = success_at
            self._last_success_at_by_symbol[symbol] = success_at
            self._last_error = None
            self._last_error_by_symbol.pop(symbol, None)
        return True

    def _run(self) -> None:
        # Keep a rolling next-request deadline. Scheduling every symbol against
        # fixed offsets from cycle_started can bunch requests together when one
        # slow HTTP call makes several later offsets overdue.
        next_request_at = time.monotonic()
        while not self._stop.is_set():
            cycle_started = time.monotonic()
            with self._lock:
                symbols = self._symbols
            spacing = self.interval_seconds / max(1, len(symbols))
            for symbol in symbols:
                wait_seconds = max(0.0, next_request_at - time.monotonic())
                if wait_seconds and self._stop.wait(wait_seconds):
                    return
                if self._stop.is_set():
                    return
                request_started = time.monotonic()
                self._poll_symbol(symbol)
                # Advance from the actual request start, not a stale cycle
                # offset. A slow request delays the cycle but never compresses
                # the remaining symbols into a burst.
                next_request_at = request_started + spacing

            duration = max(0.0, time.monotonic() - cycle_started)
            with self._lock:
                self._cycles += 1
                self._last_cycle_seconds = round(duration, 4)
                self._last_cycle_at = time.monotonic()
            next_cycle_at = cycle_started + self.interval_seconds
            resume_at = max(next_cycle_at, next_request_at)
            wait_seconds = max(0.0, resume_at - time.monotonic())
            if wait_seconds and self._stop.wait(wait_seconds):
                return

    def stop(self, *, join_timeout: float = 2.0) -> bool:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(join_timeout)))
        return thread is None or not thread.is_alive()

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        current = time.monotonic() if now is None else float(now)
        if not math.isfinite(current):
            raise ValueError("ticker poll clock must be finite")
        with self._lock:
            thread = self._thread
            age = (
                None
                if self._last_success_at is None
                else max(0.0, current - self._last_success_at)
            )
            return {
                "enabled": True,
                "running": bool(thread is not None and thread.is_alive()),
                "interval_seconds": self.interval_seconds,
                "symbol_count": len(self._symbols),
                "cycles": self._cycles,
                "requests": self._requests,
                "updates": self._updates,
                "errors": self._errors,
                "last_error": self._last_error,
                "last_success_age_seconds": None if age is None else round(age, 3),
                "last_success_age_seconds_by_symbol": {
                    symbol: round(max(0.0, current - timestamp), 3)
                    for symbol, timestamp in self._last_success_at_by_symbol.items()
                },
                "errors_by_symbol": dict(self._errors_by_symbol),
                "last_error_by_symbol": dict(self._last_error_by_symbol),
                "last_cycle_seconds": self._last_cycle_seconds,
            }


__all__ = ["VenueTickerPoller"]
