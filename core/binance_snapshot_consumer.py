"""Opt-in consumer for the GitHub-published Binance Paper market snapshot.

This module only hydrates the existing MarketDataManager cache. It does not
change strategy, scoring, Brain, risk, Trade Manager, or execution policy.
The existing Binance WebSocket remains responsible for live updates.
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from typing import Any, Iterable


class BinanceSnapshotError(RuntimeError):
    pass


DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_STALE_SECONDS = 900.0
# A stale relay snapshot may be used only as historical bootstrap. Entry
# freshness remains governed by the live WS/MarketDataManager clocks.
DEFAULT_BOOTSTRAP_MAX_STALE_SECONDS = 21600.0
SUPPORTED_INTERVALS = ("5m", "15m", "1h", "4h")
DEFAULT_LIMITS = {"5m": 60, "15m": 150, "1h": 60, "4h": 60}


def _finite_positive(value: Any, name: str) -> float:
    try:
        normalized = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise BinanceSnapshotError(f"{name} must be finite and positive") from exc
    if not math.isfinite(normalized) or normalized <= 0.0:
        raise BinanceSnapshotError(f"{name} must be finite and positive")
    return normalized


def _validated_clock(value: Any) -> float:
    try:
        current = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise BinanceSnapshotError("snapshot clock must be finite") from exc
    if not math.isfinite(current) or current <= 0.0:
        raise BinanceSnapshotError("snapshot clock must be finite and positive")
    return current


def _fetch_json(url: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, Any]:
    timeout = _finite_positive(timeout, "snapshot request timeout")
    request = urllib.request.Request(
        str(url),
        headers={"User-Agent": "shadow-trading-bot-binance-snapshot-consumer/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout)) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise BinanceSnapshotError(f"snapshot fetch failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise BinanceSnapshotError("snapshot payload is not an object")
    return payload


def _normalise_candle(row: dict[str, Any]) -> dict[str, Any]:
    try:
        candle = {
            "open_time": int(row["open_time"]),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row["volume"]),
            "close_time": int(row["close_time"]),
        }
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise BinanceSnapshotError("invalid kline row in snapshot") from exc

    prices = (candle["open"], candle["high"], candle["low"], candle["close"])
    if (
        candle["open_time"] <= 0
        or candle["close_time"] < candle["open_time"]
        or not all(math.isfinite(value) and value > 0 for value in prices)
        or not math.isfinite(candle["volume"])
        or candle["volume"] < 0
        or candle["high"] < max(candle["open"], candle["close"], candle["low"])
        or candle["low"] > min(candle["open"], candle["close"], candle["high"])
    ):
        raise BinanceSnapshotError("non-finite or inconsistent kline row in snapshot")
    return candle


def _validate_snapshot(
    snapshot: dict[str, Any],
    expected_symbols: Iterable[str],
    *,
    now: float,
    max_stale_seconds: float,
    bootstrap_max_stale_seconds: float = DEFAULT_BOOTSTRAP_MAX_STALE_SECONDS,
) -> tuple[dict[str, Any], float, bool]:
    current = _validated_clock(now)
    max_stale = _finite_positive(max_stale_seconds, "max_stale_seconds")
    bootstrap_max_stale = _finite_positive(
        bootstrap_max_stale_seconds,
        "bootstrap_max_stale_seconds",
    )
    if bootstrap_max_stale < max_stale:
        raise BinanceSnapshotError(
            "bootstrap_max_stale_seconds must be >= max_stale_seconds"
        )
    if type(snapshot.get("schema_version")) is not int or snapshot["schema_version"] != 1:
        raise BinanceSnapshotError("unsupported snapshot schema")
    if str(snapshot.get("source", "")) != "binance_spot_public_rest":
        raise BinanceSnapshotError("unexpected snapshot source")

    try:
        generated_at_ms = int(snapshot["generated_at_ms"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise BinanceSnapshotError("missing generated_at_ms") from exc

    generated_at = generated_at_ms / 1000.0
    age = current - generated_at
    if age < -30.0:
        raise BinanceSnapshotError("snapshot timestamp is unexpectedly in the future")
    bootstrap_stale = False
    if age > max_stale:
        if age <= bootstrap_max_stale:
            bootstrap_stale = True
        else:
            raise BinanceSnapshotError(
                f"snapshot is too stale: age={age:.1f}s max={max_stale:.1f}s bootstrap_max={bootstrap_max_stale:.1f}s"
            )

    expected = {str(symbol).upper() for symbol in expected_symbols}
    symbols = snapshot.get("symbols")
    if not isinstance(symbols, dict) or set(symbols) != expected:
        raise BinanceSnapshotError("snapshot symbol coverage does not match the configured universe")
    if int(snapshot.get("symbol_count", -1)) != len(expected):
        raise BinanceSnapshotError("snapshot symbol_count mismatch")

    for symbol in sorted(expected):
        payload = symbols.get(symbol)
        if not isinstance(payload, dict):
            raise BinanceSnapshotError(f"{symbol} payload is invalid")
        ticker = payload.get("ticker")
        if not isinstance(ticker, dict):
            raise BinanceSnapshotError(f"{symbol} ticker is invalid")
        try:
            last_price = float(ticker.get("lastPrice", ticker.get("c")))
        except (TypeError, ValueError) as exc:
            raise BinanceSnapshotError(f"{symbol} ticker price is invalid") from exc
        if not math.isfinite(last_price) or last_price <= 0:
            raise BinanceSnapshotError(f"{symbol} ticker price must be finite and positive")
        for field in ("bidPrice", "askPrice", "quoteVolume", "volume"):
            if field not in ticker:
                continue
            try:
                ticker_value = float(ticker[field])
            except (TypeError, ValueError) as exc:
                raise BinanceSnapshotError(f"{symbol} ticker {field} is invalid") from exc
            if not math.isfinite(ticker_value) or ticker_value < 0:
                raise BinanceSnapshotError(f"{symbol} ticker {field} must be finite and non-negative")
        bid = float(ticker.get("bidPrice", 0.0) or 0.0)
        ask = float(ticker.get("askPrice", 0.0) or 0.0)
        if bid > 0 and ask > 0 and bid > ask:
            raise BinanceSnapshotError(f"{symbol} ticker bid exceeds ask")
        klines = payload.get("klines")
        if not isinstance(klines, dict):
            raise BinanceSnapshotError(f"{symbol} klines container is invalid")
        for interval in SUPPORTED_INTERVALS:
            rows = klines.get(interval)
            if not isinstance(rows, list) or not rows:
                raise BinanceSnapshotError(f"{symbol} {interval} has no candles")
            previous = -1
            for row in rows:
                if not isinstance(row, dict):
                    raise BinanceSnapshotError(f"{symbol} {interval} contains an invalid row")
                candle = _normalise_candle(row)
                if candle["open_time"] <= previous:
                    raise BinanceSnapshotError(f"{symbol} {interval} is not strictly chronological")
                if candle["close_time"] >= int(current * 1000):
                    raise BinanceSnapshotError(f"{symbol} {interval} contains an unclosed candle")
                previous = candle["open_time"]
    return symbols, generated_at, bootstrap_stale


def hydrate_market_data_manager(
    manager: Any,
    snapshot_url: str,
    expected_symbols: Iterable[str],
    *,
    now: float | None = None,
    max_stale_seconds: float = DEFAULT_MAX_STALE_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    persist: bool = True,
    bootstrap_max_stale_seconds: float = DEFAULT_BOOTSTRAP_MAX_STALE_SECONDS,
    cache_symbols: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Fetch the full snapshot, then seed only the requested venue lane.

    expected_symbols describes the complete snapshot universe. cache_symbols
    optionally narrows which of those validated symbols are written to this
    runtime's cache, allowing MIXED mode to seed Binance-owned symbols without
    importing Binance candles into symbols whose authoritative feed is Bybit.
    """
    if not str(snapshot_url).strip():
        return {"enabled": False, "loaded": False, "reason": "URL_NOT_CONFIGURED"}

    expected = tuple(dict.fromkeys(str(symbol).upper() for symbol in expected_symbols))
    selected_symbols = expected if cache_symbols is None else tuple(
        dict.fromkeys(str(symbol).upper() for symbol in cache_symbols)
    )
    unknown_selected = set(selected_symbols) - set(expected)
    if unknown_selected:
        raise BinanceSnapshotError(
            "cache_symbols contains symbols outside the validated universe"
        )

    current = _validated_clock(time.time() if now is None else now)
    timeout = _finite_positive(timeout, "snapshot request timeout")
    max_stale = _finite_positive(max_stale_seconds, "max_stale_seconds")
    bootstrap_max_stale = _finite_positive(
        bootstrap_max_stale_seconds,
        "bootstrap_max_stale_seconds",
    )
    if bootstrap_max_stale < max_stale:
        raise BinanceSnapshotError(
            "bootstrap_max_stale_seconds must be >= max_stale_seconds"
        )
    snapshot = _fetch_json(snapshot_url, timeout=timeout)
    symbols, generated_at, bootstrap_stale = _validate_snapshot(
        snapshot,
        expected,
        now=current,
        max_stale_seconds=max_stale,
        bootstrap_max_stale_seconds=bootstrap_max_stale,
    )

    written = 0
    for symbol in selected_symbols:
        payload = symbols[symbol]

        ticker = payload.get("ticker")
        if not isinstance(ticker, dict):
            raise BinanceSnapshotError(f"{symbol} ticker is invalid")
        manager.cache.put(
            f"ticker:{symbol}",
            dict(ticker),
            fetched_at=generated_at,
            persist=False,
        )
        written += 1

        klines = payload["klines"]
        for interval, limit in DEFAULT_LIMITS.items():
            rows = [_normalise_candle(row) for row in klines[interval]]
            selected_rows = rows[-limit:]
            manager.cache.put(
                f"{interval}:{symbol}:{limit}",
                selected_rows,
                fetched_at=generated_at,
                persist=False,
            )
            written += 1

    if persist:
        manager.cache.flush()

    return {
        "enabled": True,
        "loaded": True,
        "generated_at": generated_at,
        "age_seconds": round(max(0.0, current - generated_at), 3),
        "bootstrap_stale": bool(bootstrap_stale),
        "entry_fresh": not bootstrap_stale,
        "symbols": len(symbols),
        "cache_symbols": len(selected_symbols),
        "cache_entries_written": written,
    }


__all__ = [
    "BinanceSnapshotError",
    "DEFAULT_LIMITS",
    "DEFAULT_MAX_STALE_SECONDS",
    "DEFAULT_BOOTSTRAP_MAX_STALE_SECONDS",
    "hydrate_market_data_manager",
]
