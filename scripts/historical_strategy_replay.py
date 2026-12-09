#!/usr/bin/env python3
"""Compare pre-guard and guarded strategy outputs on bounded real Binance candles.

This is a read-only market-data research utility. It never submits orders and
does not simulate fills, positions, exits, fees, or profitability.
"""
from __future__ import annotations

import argparse
import gzip
import importlib.util
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dual_mode_strategy as candidate
from core.venue_universe import TRADING_SYMBOLS

BASELINE_PATH = ROOT / "tests" / "fixtures" / "dual_mode_strategy_baseline.py"
DEFAULT_BASE_URL = "https://data-api.binance.vision"
INTERVALS = ("5m", "15m", "1h", "4h")
DEFAULT_LIMIT = 1000
DEFAULT_POINTS = 800
MAX_LIMIT = 1000
USER_AGENT = "shadow-trading-bot-historical-replay/1.0"

COMPARABLE_FIELDS = (
    "score", "signal", "trade_mode", "swing_score", "scalp_score",
    "swing_signal", "scalp_signal", "scalp_gate", "scalp_gate_reasons",
    "scalp_confirmed_reversal", "scalp_high_confidence_recovery",
    "scalp_recovery_confirmation", "scalp_recovery_trigger_count",
    "scalp_recovery_trigger_reasons", "scalp_context_only",
    "scalp_score_raw", "scalp_pre_calibration_score",
    "scalp_pre_calibration_gate", "scalp_pre_calibration_signal",
    "scalp_structural_confirmation", "mtf_context_available", "mtf_bias",
    "mtf_net", "mtf_weighted_bull", "mtf_weighted_bear",
    "mtf_timeframe_bias", "mtf_timeframe_strength",
    "seller_failure_confirmed", "reasons", "swing_reasons", "scalp_reasons",
    "price", "ema100", "rsi", "rsi5m", "atr", "atr5m",
    "volume_ratio", "volume_ratio_5m", "pattern", "pattern_confirmed",
)


class ReplayDataError(RuntimeError):
    """Raised when the requested public-candle sample is incomplete or invalid."""


def _load_baseline():
    if not BASELINE_PATH.is_file():
        raise ReplayDataError(f"baseline fixture is missing: {BASELINE_PATH}")
    spec = importlib.util.spec_from_file_location(
        "dual_mode_strategy_pre_market_guard_replay",
        BASELINE_PATH,
    )
    if spec is None or spec.loader is None:
        raise ReplayDataError("could not load the pre-guard strategy fixture")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


baseline = _load_baseline()


def parse_symbols(value: str | None = None) -> list[str]:
    if value is None:
        raw = TRADING_SYMBOLS
    else:
        raw = value.split(",")
        if any(not str(item).strip() for item in raw):
            raise ValueError("empty symbol in --symbols list")
    symbols = [str(item).strip().upper() for item in raw]
    if not symbols:
        raise ValueError("at least one symbol is required")
    if any(not re.fullmatch(r"[A-Z0-9]{3,20}", item) for item in symbols):
        raise ValueError("symbols must be comma-separated Binance Spot ticker codes")
    if len(set(symbols)) != len(symbols):
        raise ValueError("duplicate symbols are not allowed")
    return symbols


def normalize_klines(payload: Any, received_at_ms: int) -> list[dict[str, Any]]:
    """Validate Binance kline rows and retain only candles closed at receipt time."""
    if not isinstance(payload, list):
        raise ReplayDataError("Binance kline response must be a JSON array")
    rows: list[dict[str, Any]] = []
    seen_open_times: set[int] = set()
    previous_open_time = -1

    for index, item in enumerate(payload):
        if not isinstance(item, (list, tuple)) or len(item) < 7:
            raise ReplayDataError(f"malformed kline row at index {index}")
        try:
            open_time = int(item[0])
            open_price, high, low, close, volume = (
                float(item[1]), float(item[2]), float(item[3]),
                float(item[4]), float(item[5]),
            )
            close_time = int(item[6])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ReplayDataError(f"non-numeric kline value at index {index}") from exc

        numeric = (open_price, high, low, close, volume)
        if not all(math.isfinite(value) for value in numeric):
            raise ReplayDataError(f"non-finite OHLCV value at index {index}")
        if (
            open_time <= 0
            or close_time <= open_time
            or open_time <= previous_open_time
            or open_time in seen_open_times
        ):
            raise ReplayDataError(f"invalid or unordered candle timestamps at index {index}")
        if (
            min(open_price, high, low, close) <= 0
            or volume < 0
            or high < max(open_price, close, low)
            or low > min(open_price, close, high)
        ):
            raise ReplayDataError(f"inconsistent OHLCV values at index {index}")

        previous_open_time = open_time
        seen_open_times.add(open_time)
        if close_time >= int(received_at_ms):
            continue

        rows.append({
            "open_time": open_time,
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "close_time": close_time,
            "is_closed": True,
        })
    return rows


def fetch_klines(
    symbol: str,
    interval: str,
    limit: int,
    *,
    base_url: str = DEFAULT_BASE_URL,
    attempts: int = 3,
) -> list[dict[str, Any]]:
    if interval not in INTERVALS:
        raise ValueError(f"unsupported interval: {interval}")
    if not 1 <= int(limit) <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if not 1 <= int(attempts) <= 5:
        raise ValueError("attempts must be between 1 and 5")

    query = urllib.parse.urlencode({
        "symbol": symbol,
        "interval": interval,
        "limit": int(limit),
    })
    url = f"{base_url.rstrip('/')}/api/v3/klines?{query}"
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.load(response)
                received_at_ms = int(time.time() * 1000)
            rows = normalize_klines(payload, received_at_ms)
            if len(rows) < 100:
                raise ReplayDataError(
                    f"{symbol} {interval}: only {len(rows)} closed candles; "
                    "at least 100 are required for a fair replay"
                )
            return rows
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 418:
                raise ReplayDataError(
                    "Binance returned HTTP 418; stopping immediately without retry"
                ) from exc
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= attempts:
                body = exc.read().decode("utf-8", errors="replace")[:300]
                raise ReplayDataError(
                    f"Binance HTTP {exc.code} for {symbol} {interval}: {body}"
                ) from exc
            retry_after = exc.headers.get("Retry-After")
            try:
                delay = float(retry_after) if retry_after else 2.0 * attempt
            except (TypeError, ValueError, OverflowError):
                delay = 2.0 * attempt
            if not math.isfinite(delay) or delay < 0:
                delay = 2.0 * attempt
            time.sleep(min(delay, 30.0))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt >= attempts:
                break
            time.sleep(min(2.0 * attempt, 10.0))

    raise ReplayDataError(
        f"could not fetch {symbol} {interval} after {attempts} attempts: {last_error}"
    )


def candles_as_of(
    rows: list[dict[str, Any]],
    decision_time_ms: int,
) -> list[dict[str, Any]]:
    """Return only candles whose close time precedes this decision timestamp."""
    cutoff = int(decision_time_ms)
    return [dict(row) for row in rows if int(row["close_time"]) < cutoff]


def _values_equal(old: Any, new: Any) -> bool:
    if isinstance(old, bool) or isinstance(new, bool):
        return old is new
    if isinstance(old, (int, float)) and isinstance(new, (int, float)):
        return math.isfinite(float(old)) and math.isfinite(float(new)) and math.isclose(
            float(old), float(new), rel_tol=1e-12, abs_tol=1e-12
        )
    return old == new


def compare_results(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    differences: dict[str, dict[str, Any]] = {}
    for field in COMPARABLE_FIELDS:
        if field not in old or field not in new:
            differences[field] = {
                "old": old.get(field, "<MISSING>"),
                "new": new.get(field, "<MISSING>"),
            }
        elif not _values_equal(old[field], new[field]):
            differences[field] = {"old": old[field], "new": new[field]}
    return differences


def replay_symbol(
    symbol: str,
    candles: dict[str, list[dict[str, Any]]],
    points: int,
    *,
    mismatch_limit: int = 10,
) -> dict[str, Any]:
    five_minute = candles["5m"]
    decisions = five_minute[-points:]
    result: dict[str, Any] = {
        "symbol": symbol,
        "evaluations": 0,
        "skipped_insufficient_history": 0,
        "matches": 0,
        "mismatches": 0,
        "signal_changes": 0,
        "score_changes": 0,
        "first_decision_utc": None,
        "last_decision_utc": None,
        "mismatch_examples": [],
    }

    for trigger in decisions:
        decision_time = int(trigger["close_time"]) + 1
        by_timeframe = {
            interval: candles_as_of(candles[interval], decision_time)
            for interval in INTERVALS
        }
        if (
            len(by_timeframe["5m"]) < 22
            or len(by_timeframe["15m"]) < 101
            or len(by_timeframe["1h"]) < 8
            or len(by_timeframe["4h"]) < 8
        ):
            result["skipped_insufficient_history"] += 1
            continue

        ticker = {"lastPrice": float(trigger["close"])}
        old_result = baseline.score_symbol(
            symbol,
            ticker,
            by_timeframe["15m"],
            by_timeframe["5m"],
            by_timeframe["1h"],
            by_timeframe["4h"],
        )
        new_result = candidate.score_symbol(
            symbol,
            ticker,
            by_timeframe["15m"],
            by_timeframe["5m"],
            by_timeframe["1h"],
            by_timeframe["4h"],
        )
        differences = compare_results(old_result, new_result)
        result["evaluations"] += 1
        decision_utc = datetime.fromtimestamp(
            decision_time / 1000, tz=timezone.utc
        ).isoformat()
        if result["first_decision_utc"] is None:
            result["first_decision_utc"] = decision_utc
        result["last_decision_utc"] = decision_utc

        if differences:
            result["mismatches"] += 1
            if old_result.get("signal") != new_result.get("signal"):
                result["signal_changes"] += 1
            if not _values_equal(old_result.get("score"), new_result.get("score")):
                result["score_changes"] += 1
            if len(result["mismatch_examples"]) < mismatch_limit:
                result["mismatch_examples"].append({
                    "decision_utc": decision_utc,
                    "differences": differences,
                })
        else:
            result["matches"] += 1

    return result


def _default_output() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return ROOT / "data" / "replay" / f"strategy-replay-{stamp}.json.gz"


def run_replay(args: argparse.Namespace) -> tuple[int, dict[str, Any], Path]:
    symbols = parse_symbols(args.symbols)
    if not 1 <= args.points <= 800:
        raise ValueError("--points must be between 1 and 800")
    if not 120 <= args.limit <= MAX_LIMIT:
        raise ValueError(f"--limit must be between 120 and {MAX_LIMIT}")

    fetched: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for symbol in symbols:
        fetched[symbol] = {}
        for interval in INTERVALS:
            print(f"Downloading {symbol} {interval} ({args.limit} bars)...", flush=True)
            fetched[symbol][interval] = fetch_klines(
                symbol,
                interval,
                args.limit,
                base_url=args.base_url,
            )
            # The kline route is low-weight; a small pause avoids needless bursts.
            time.sleep(0.05)

    per_symbol = [
        replay_symbol(symbol, fetched[symbol], args.points)
        for symbol in symbols
    ]
    total = {
        key: sum(int(row[key]) for row in per_symbol)
        for key in (
            "evaluations", "skipped_insufficient_history", "matches",
            "mismatches", "signal_changes", "score_changes",
        )
    }
    payload = {
        "metadata": {
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": args.base_url.rstrip("/"),
            "symbols": symbols,
            "timeframes": list(INTERVALS),
            "limit_per_symbol_timeframe": args.limit,
            "requested_5m_decision_points_per_symbol": args.points,
            "comparison": "pre-guard fixture vs guarded dual_mode_strategy",
            "compared_fields": list(COMPARABLE_FIELDS),
            "thresholds": {
                "scalp": candidate.SCALP_SCORE_THRESHOLD,
                "swing": candidate.SWING_SCORE_THRESHOLD,
            },
            "paper_only": True,
            "orders_submitted": False,
            "profitability_tested": False,
        },
        "totals": total,
        "symbols": per_symbol,
        "candles": fetched,
        "interpretation": (
            "This verifies strategy-output parity on real, closed historical candles. "
            "It does not simulate entries, fills, positions, exits, fees, or PnL."
        ),
    }

    output = Path(args.output).expanduser() if args.output else _default_output()
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(output, "wt", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))

    exit_code = 0 if total["mismatches"] == 0 and total["evaluations"] > 0 else 1
    return exit_code, payload, output


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare old/new strategy scores on bounded real Binance Spot candles."
    )
    parser.add_argument(
        "--symbols",
        help="comma-separated symbols; defaults to the bot's canonical 22-symbol Spot universe",
    )
    parser.add_argument("--points", type=int, default=DEFAULT_POINTS)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--output", help="gzip JSON report path; defaults under data/replay/")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        exit_code, payload, output = run_replay(args)
    except (ReplayDataError, ValueError, OSError) as exc:
        parser.exit(2, f"Replay aborted safely: {exc}\n")

    totals = payload["totals"]
    print("\n=== HISTORICAL STRATEGY REPLAY ===")
    print(f"Symbols: {len(payload['metadata']['symbols'])}")
    print(f"Evaluations: {totals['evaluations']}")
    print(f"Exact matches: {totals['matches']}")
    print(f"Mismatches: {totals['mismatches']}")
    print(f"Skipped (insufficient history): {totals['skipped_insufficient_history']}")
    print(f"Signal changes: {totals['signal_changes']}")
    print(f"Score changes: {totals['score_changes']}")
    print(f"Report: {output}")
    print("Profitability/PnL: NOT TESTED (score parity only)")
    if exit_code:
        print("RESULT: REVIEW REQUIRED")
    else:
        print("RESULT: EXACT PARITY ON THE DOWNLOADED CLOSED-CANDLE SAMPLE")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
