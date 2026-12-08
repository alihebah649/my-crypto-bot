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

BASE_URL = os.getenv("BINANCE_API_BASE", "https://api.binance.com")
SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT", "ADAUSDT", "DOTUSDT",
    "NEARUSDT", "ARBUSDT", "OPUSDT", "RENDERUSDT", "BNBUSDT", "AVAXUSDT",
    "ALGOUSDT", "ATOMUSDT", "FETUSDT", "LTCUSDT", "XRPUSDT", "XLMUSDT",
    "HBARUSDT", "SUIUSDT", "BCHUSDT", "TRXUSDT",
]
INTERVALS = ("5m", "15m", "1h", "4h")
# Binance includes the currently forming 5m candle in REST limits. Fetch one extra
# so filtering to closed candles still leaves the relay-required 300-bar history.
DEFAULT_LIMITS = {"5m": 301, "15m": 300, "1h": 200, "4h": 200}


class RelayError(RuntimeError):
    pass


def _request_json(path: str, params: dict[str, Any], *, attempts: int = 3) -> Any:
    query = urllib.parse.urlencode(
        {
            key: json.dumps(value, separators=(",", ":"))
            if isinstance(value, list)
            else value
            for key, value in params.items()
        }
    )
    url = f"{BASE_URL}{path}?{query}"
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "shadow-trading-bot-binance-relay/1.0"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 418:
                raise RelayError(
                    f"Binance returned 418 for {path}; refusing to retry a ban response"
                ) from exc
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= attempts:
                body = exc.read().decode("utf-8", errors="replace")[:500]
                raise RelayError(
                    f"Binance HTTP {exc.code} for {path}: {body}"
                ) from exc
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
            last_error = exc
            if attempt >= attempts:
                raise RelayError(f"Binance request failed for {path}: {exc}") from exc
            time.sleep(min(5.0 * attempt, 15.0))

    raise RelayError(f"Binance request failed for {path}: {last_error}")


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
    normalized: dict[str, float] = {}
    for field in ("bidPrice", "askPrice", "quoteVolume", "volume", "highPrice", "lowPrice", "priceChangePercent"):
        if row.get(field) is None:
            continue
        value = _finite_float(row[field])
        if value is None:
            return False
        if field != "priceChangePercent" and value < 0:
            return False
        normalized[field] = value
    bid, ask = normalized.get("bidPrice"), normalized.get("askPrice")
    if bid is not None and ask is not None and bid > 0 and ask > 0 and bid > ask:
        return False
    return True


def _candle(raw: list[Any]) -> dict[str, Any]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 11:
        raise RelayError("Binance returned a truncated kline row")
    try:
        open_time = int(raw[0])
        close_time = int(raw[6])
        open_price = _finite_float(raw[1])
        high_price = _finite_float(raw[2])
        low_price = _finite_float(raw[3])
        close_price = _finite_float(raw[4])
        volume = _finite_float(raw[5])
        quote_volume = _finite_float(raw[7])
        trade_count = int(raw[8])
        taker_buy_base_volume = _finite_float(raw[9])
        taker_buy_quote_volume = _finite_float(raw[10])
    except (TypeError, ValueError, OverflowError, IndexError) as exc:
        raise RelayError("Binance returned an invalid kline row") from exc
    prices = (open_price, high_price, low_price, close_price)
    if (
        open_time <= 0 or close_time <= open_time
        or any(value is None or value <= 0 for value in prices)
        or volume is None or volume < 0
        or quote_volume is None or quote_volume < 0
        or trade_count < 0
        or taker_buy_base_volume is None or taker_buy_base_volume < 0
        or taker_buy_quote_volume is None or taker_buy_quote_volume < 0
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
        normalized_now_ms = int(now_ms)
        finite_now_ms = float(now_ms)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RelayError("snapshot timestamp must be finite and positive") from exc
    if not math.isfinite(finite_now_ms) or normalized_now_ms <= 0 or finite_now_ms != normalized_now_ms:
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
            try:
                raw_rows = candles[symbol][interval]
            except (KeyError, TypeError) as exc:
                raise RelayError(f"missing {symbol} {interval} kline response") from exc
            closed = _closed_klines(raw_rows, int(now_ms))
            minimum = min(100, limits[interval])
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
