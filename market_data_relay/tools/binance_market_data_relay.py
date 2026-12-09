#!/usr/bin/env python3
"""Fetch a bounded Binance Spot market snapshot for the 22-symbol paper universe."""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_URL = os.getenv("BINANCE_API_BASE", "https://api.binance.com").rstrip("/")
FALLBACK_BASE_URL = os.getenv(
    "BINANCE_API_BASE_FALLBACK", "https://data-api.binance.vision"
).rstrip("/")
_ACTIVE_BASE_URL = BASE_URL
SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT", "ADAUSDT", "DOTUSDT",
    "NEARUSDT", "ARBUSDT", "OPUSDT", "RENDERUSDT", "BNBUSDT", "AVAXUSDT",
    "ALGOUSDT", "ATOMUSDT", "FETUSDT", "LTCUSDT", "XRPUSDT", "XLMUSDT",
    "HBARUSDT", "SUIUSDT", "BCHUSDT", "TRXUSDT",
]
INTERVALS = ("5m", "15m", "1h", "4h")
# Binance REST includes the active (not-yet-closed) candle. Request one
# extra raw row for every interval so the Relay retains the exact closed-bar
# history consumed by MAIN after _closed_klines filters the forming candle.
# compact_snapshot trims these raw fetch limits back to the client depths.
DEFAULT_LIMITS = {"5m": 301, "15m": 151, "1h": 61, "4h": 61}


class RelayError(RuntimeError):
    pass


def _request_json(path: str, params: dict[str, Any], *, attempts: int = 3) -> Any:
    """Fetch public market data, failing over between official Binance REST hosts.

    HTTP 418 and 429 are never retried against another host: doing so could
    amplify an IP ban or rate limit. Host/access failures and exhausted
    transient failures may use the configured public-data fallback.
    """
    global _ACTIVE_BASE_URL

    query = urllib.parse.urlencode(
        {
            key: json.dumps(value, separators=(",", ":"))
            if isinstance(value, list)
            else value
            for key, value in params.items()
        }
    )
    hosts: list[str] = []
    for candidate in (_ACTIVE_BASE_URL, BASE_URL, FALLBACK_BASE_URL):
        base = str(candidate or "").rstrip("/")
        if base and base not in hosts:
            hosts.append(base)

    last_error: Exception | None = None
    retry_count = max(1, int(attempts))
    for host_index, base_url in enumerate(hosts):
        host_error: Exception | None = None
        # The active host gets the bounded retry budget. Configured fallback
        # hosts are probed once each; repeating a retry loop for every host
        # needlessly multiplies outbound traffic during a broad outage.
        host_attempts = retry_count if host_index == 0 else 1
        for attempt in range(1, host_attempts + 1):
            url = f"{base_url}{path}?{query}"
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "shadow-trading-bot-binance-relay/1.0"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    payload = json.load(response)
                if _ACTIVE_BASE_URL != base_url:
                    _ACTIVE_BASE_URL = base_url
                    print(
                        "Binance REST host switched to configured fallback",
                        file=sys.stderr,
                    )
                return payload
            except urllib.error.HTTPError as exc:
                last_error = host_error = exc
                if exc.code in (418, 429):
                    body = exc.read().decode("utf-8", errors="replace")[:500]
                    raise RelayError(
                        f"Binance HTTP {exc.code} for {path}; refusing host failover: {body}"
                    ) from exc

                # Access/routing failures are host-specific; switch immediately.
                if exc.code in (403, 404, 451):
                    break

                if exc.code not in (500, 502, 503, 504):
                    body = exc.read().decode("utf-8", errors="replace")[:500]
                    raise RelayError(
                        f"Binance HTTP {exc.code} for {path}: {body}"
                    ) from exc

                if attempt >= host_attempts:
                    break
                retry_after = exc.headers.get("Retry-After")
                try:
                    requested_delay = float(retry_after) if retry_after else float(5 * attempt)
                except (TypeError, ValueError, OverflowError):
                    requested_delay = float(5 * attempt)
                if not math.isfinite(requested_delay) or requested_delay < 0:
                    requested_delay = float(5 * attempt)
                delay = min(requested_delay, 30.0)
                time.sleep(delay + random.uniform(0.0, 1.0))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = host_error = exc
                if attempt >= host_attempts:
                    break
                time.sleep(min(5.0 * attempt, 15.0))

        if host_index < len(hosts) - 1:
            print(
                f"Binance REST host unavailable for {path}; trying configured fallback",
                file=sys.stderr,
            )
            continue
        if host_error is not None:
            break

    if isinstance(last_error, urllib.error.HTTPError):
        last_error_text = f"HTTP {last_error.code}: {last_error.reason}"
    else:
        last_error_text = str(last_error)
    raise RelayError(
        f"Binance REST request failed across configured hosts for {path}: {last_error_text}"
    ) from last_error


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _valid_ticker(row: Any, expected_symbol: str | None = None) -> bool:
    if not isinstance(row, dict):
        return False
    symbol = str(row.get("symbol") or "").upper()
    if not symbol or (expected_symbol is not None and symbol != expected_symbol.upper()):
        return False
    last_price = _finite_float(row.get("lastPrice", row.get("c")))
    if last_price is None or last_price <= 0:
        return False
    values: dict[str, float] = {}
    for field in ("bidPrice", "askPrice", "quoteVolume", "volume", "highPrice", "lowPrice", "priceChangePercent"):
        if row.get(field) is None:
            continue
        value = _finite_float(row[field])
        if value is None or (field != "priceChangePercent" and value < 0):
            return False
        values[field] = value
    bid, ask = values.get("bidPrice"), values.get("askPrice")
    if bid is not None and ask is not None and bid > 0 and ask > 0 and bid > ask:
        return False
    return True


def _candle(raw: list[Any]) -> dict[str, Any]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 11:
        raise RelayError("Binance returned a truncated kline row")
    try:
        open_time = int(raw[0])
        close_time = int(raw[6])
        prices = tuple(_finite_float(raw[index]) for index in (1, 2, 3, 4))
        volume = _finite_float(raw[5])
        quote_volume = _finite_float(raw[7])
        trade_count = int(raw[8])
        taker_buy_base = _finite_float(raw[9])
        taker_buy_quote = _finite_float(raw[10])
    except (TypeError, ValueError, OverflowError, IndexError) as exc:
        raise RelayError("Binance returned an invalid kline row") from exc
    open_price, high_price, low_price, close_price = prices
    if (
        open_time <= 0 or close_time <= open_time
        or any(value is None or value <= 0 for value in prices)
        or volume is None or volume < 0
        or quote_volume is None or quote_volume < 0
        or trade_count < 0
        or taker_buy_base is None or taker_buy_base < 0
        or taker_buy_quote is None or taker_buy_quote < 0
    ):
        raise RelayError("Binance returned non-finite or negative kline values")
    if high_price < max(open_price, close_price, low_price) or low_price > min(open_price, close_price, high_price):
        raise RelayError("Binance returned inconsistent OHLC values")
    return {
        "open_time": open_time,
        "open": str(raw[1]),
        "high": str(raw[2]),
        "low": str(raw[3]),
        "close": str(raw[4]),
        "volume": str(raw[5]),
        "close_time": close_time,
        "quote_volume": str(raw[7]),
        "trade_count": trade_count,
        "taker_buy_base_volume": str(raw[9]),
        "taker_buy_quote_volume": str(raw[10]),
    }


def _closed_klines(raw_rows: list[list[Any]], now_ms: int) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        raise RelayError("Binance kline response must be a list")
    closed: list[dict[str, Any]] = []
    previous_open = -1
    for row in raw_rows:
        if not isinstance(row, (list, tuple)) or len(row) < 11:
            raise RelayError("Binance returned a truncated kline row")
        try:
            close_time = int(row[6])
        except (TypeError, ValueError, OverflowError) as exc:
            raise RelayError("Binance returned an invalid kline close time") from exc
        if close_time >= now_ms:
            continue
        candle = _candle(row)
        if candle["open_time"] <= previous_open:
            raise RelayError("Binance kline rows are not strictly chronological")
        previous_open = candle["open_time"]
        closed.append(candle)
    return closed


def build_snapshot(
    *,
    now_ms: int,
    ticker_rows: list[dict[str, Any]],
    candles: dict[str, dict[str, list[list[Any]]]],
    limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    limits = limits or DEFAULT_LIMITS
    try:
        now_value = float(now_ms)
        normalized_now_ms = int(now_ms)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RelayError("snapshot timestamp must be finite and positive") from exc
    if not math.isfinite(now_value) or normalized_now_ms <= 0 or now_value != normalized_now_ms:
        raise RelayError("snapshot timestamp must be finite and positive")
    now_ms = normalized_now_ms
    if not isinstance(ticker_rows, list):
        raise RelayError("ticker response must be a list")
    tickers: dict[str, dict[str, Any]] = {}
    for row in ticker_rows:
        if not isinstance(row, dict):
            raise RelayError("ticker response contains a non-object row")
        symbol = str(row.get("symbol") or "").upper()
        if symbol in tickers:
            raise RelayError(f"duplicate ticker row for {symbol}")
        if not _valid_ticker(row):
            raise RelayError(f"invalid ticker price or market fields for {symbol or 'unknown symbol'}")
        tickers[symbol] = row

    missing_tickers = [symbol for symbol in SYMBOLS if symbol not in tickers]
    if missing_tickers:
        raise RelayError(f"Ticker coverage incomplete: missing {','.join(missing_tickers)}")
    unexpected_tickers = sorted(set(tickers) - set(SYMBOLS))
    if unexpected_tickers:
        raise RelayError(f"Unexpected ticker symbols: {','.join(unexpected_tickers)}")
    for interval in INTERVALS:
        try:
            limit = int(limits[interval])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise RelayError(f"invalid snapshot history limit for {interval}") from exc
        if limit <= 0 or limit != limits[interval]:
            raise RelayError(f"snapshot history limit must be a positive integer for {interval}")

    symbols: dict[str, Any] = {}
    for symbol in SYMBOLS:
        intervals: dict[str, Any] = {}
        for interval in INTERVALS:
            closed = _closed_klines(candles[symbol][interval], now_ms)
            # One raw REST row may be the currently forming candle and is
            # intentionally filtered out. For shorter context intervals,
            # require the minimum against the expected closed-bar count.
            minimum = min(100, max(1, limits[interval] - 1))
            if len(closed) < minimum:
                raise RelayError(
                    f"Insufficient closed klines {symbol} {interval}: {len(closed)} < {minimum}"
                )
            intervals[interval] = closed[-limits[interval]:]
        symbols[symbol] = {"ticker": tickers[symbol], "klines": intervals}

    return {
        "schema_version": 1,
        "generated_at": datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat(),
        "generated_at_ms": now_ms,
        "source": "binance_spot_public_rest",
        "symbol_count": len(SYMBOLS),
        "symbols": symbols,
    }


def fetch_snapshot() -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    ticker_rows = _request_json("/api/v3/ticker/24hr", {"symbols": SYMBOLS})
    if not isinstance(ticker_rows, list):
        raise RelayError("Unexpected ticker payload")

    candles: dict[str, dict[str, list[list[Any]]]] = {}
    for symbol in SYMBOLS:
        candles[symbol] = {}
        for interval in INTERVALS:
            candles[symbol][interval] = _request_json(
                "/api/v3/klines",
                {"symbol": symbol, "interval": interval, "limit": DEFAULT_LIMITS[interval]},
            )

    return build_snapshot(now_ms=now_ms, ticker_rows=ticker_rows, candles=candles)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="data/latest-market-data.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    snapshot = fetch_snapshot()
    output = Path(args.output)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "schema_version": snapshot["schema_version"],
                    "generated_at": snapshot["generated_at"],
                    "symbol_count": snapshot["symbol_count"],
                    "symbols": list(snapshot["symbols"]),
                },
                indent=2,
            )
        )
        return 0

    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(output.suffix + ".tmp")
    tmp.write_text(json.dumps(snapshot, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    tmp.replace(output)

    print(
        f"BINANCE_RELAY_OK generated_at={snapshot['generated_at']} "
        f"symbols={snapshot['symbol_count']} output={output}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RelayError as exc:
        print(f"BINANCE_RELAY_ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
