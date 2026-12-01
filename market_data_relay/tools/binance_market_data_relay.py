#!/usr/bin/env python3
"""Fetch a bounded Binance Spot market snapshot for the 22-symbol paper universe."""
from __future__ import annotations

import argparse
import json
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
        for attempt in range(1, retry_count + 1):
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

                if attempt >= retry_count:
                    break
                retry_after = exc.headers.get("Retry-After")
                delay = min(float(retry_after or (5 * attempt)), 30.0)
                time.sleep(delay + random.uniform(0.0, 1.0))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = host_error = exc
                if attempt >= retry_count:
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

    raise RelayError(f"Binance REST request failed across configured hosts for {path}: {last_error}") from last_error


def _candle(raw: list[Any]) -> dict[str, Any]:
    return {
        "open_time": int(raw[0]),
        "open": str(raw[1]),
        "high": str(raw[2]),
        "low": str(raw[3]),
        "close": str(raw[4]),
        "volume": str(raw[5]),
        "close_time": int(raw[6]),
        "quote_volume": str(raw[7]),
        "trade_count": int(raw[8]),
        "taker_buy_base_volume": str(raw[9]),
        "taker_buy_quote_volume": str(raw[10]),
    }


def _closed_klines(raw_rows: list[list[Any]], now_ms: int) -> list[dict[str, Any]]:
    return [_candle(row) for row in raw_rows if len(row) >= 11 and int(row[6]) < now_ms]


def build_snapshot(
    *,
    now_ms: int,
    ticker_rows: list[dict[str, Any]],
    candles: dict[str, dict[str, list[list[Any]]]],
    limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    limits = limits or DEFAULT_LIMITS
    tickers = {str(row["symbol"]).upper(): row for row in ticker_rows}

    missing_tickers = [symbol for symbol in SYMBOLS if symbol not in tickers]
    if missing_tickers:
        raise RelayError(f"Ticker coverage incomplete: missing {','.join(missing_tickers)}")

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
    tmp.write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")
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
