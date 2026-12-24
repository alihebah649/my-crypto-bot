"""Research-only capture and forward markout for near-threshold evaluations.

This module does not place orders, create positions, change entry decisions,
or estimate executable fills. It records legacy-selected BUY candidates and
comparable near-threshold non-BUY observations so their forward price paths
can be compared using the same fixed horizons.

One observation is allowed per venue/symbol/lane/closed-5m-candle and selection
status. Forward markouts are fixed-horizon price-path measurements, not simulated
trades.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import mean, median
import hashlib
import json
import math
from typing import Any, Iterable, Mapping


SCHEMA_VERSION = 1
POLICY_VERSION = "NEAR_THRESHOLD_MARKOUT_V1"
INTERVAL_MS = 5 * 60 * 1000
NEAR_MISS_MARGIN_POINTS = 10.0
SCALP_THRESHOLD = 65.0
SWING_THRESHOLD = 80.0
DEFAULT_FEE_RATE_PER_SIDE = 0.001
DEFAULT_FINALIZATION_GRACE_MS = 2 * INTERVAL_MS
VALID_VENUES = {"MAIN", "BYBIT", "OKX"}
EXPECTED_MARKET_DATA_SOURCE = {
    "MAIN": "BINANCE",
    "BYBIT": "BYBIT",
    "OKX": "OKX",
}
HORIZONS_BY_MODE = {
    "SCALP": (("5M", 1), ("15M", 3), ("30M", 6)),
    "SWING": (("60M", 12), ("120M", 24), ("240M", 48)),
}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _timestamp_ms(value: Any) -> int | None:
    """Normalize ISO-8601, epoch seconds, or epoch milliseconds to UTC ms."""
    if isinstance(value, bool) or value is None:
        return None
    numeric = _number(value)
    if numeric is not None:
        if numeric <= 0:
            return None
        return int(numeric * 1000.0) if numeric < 1_000_000_000_000 else int(numeric)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000.0)


def _iso_utc(value_ms: int) -> str:
    return datetime.fromtimestamp(value_ms / 1000.0, tz=timezone.utc).isoformat()


def _hash_id(*parts: Any) -> str:
    canonical = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _bar_open_ms(candle: Mapping[str, Any]) -> int | None:
    for key in ("open_time", "openTime", "timestamp", "time", "t"):
        parsed = _timestamp_ms(candle.get(key))
        if parsed is not None:
            return parsed
    return None


def _closed_5m_open(candle: Mapping[str, Any], captured_at_ms: int) -> int | None:
    open_ms = _bar_open_ms(candle)
    if open_ms is None or open_ms % INTERVAL_MS != 0:
        return None
    if candle.get("is_closed") is False:
        return None
    if "is_closed" in candle and not isinstance(candle.get("is_closed"), bool):
        return None
    close_ms = _timestamp_ms(candle.get("close_time", candle.get("closeTime")))
    if close_ms is None:
        close_ms = open_ms + INTERVAL_MS
    if close_ms <= open_ms or close_ms > open_ms + INTERVAL_MS:
        return None
    if close_ms > captured_at_ms or captured_at_ms < open_ms + INTERVAL_MS:
        return None
    high = _number(candle.get("high"))
    low = _number(candle.get("low"))
    close = _number(candle.get("close"))
    if any(value is None or value <= 0.0 for value in (high, low, close)):
        return None
    if high < low or close < low or close > high:
        return None
    return open_ms


def _reason_tags(values: Any, limit: int = 8) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    selected = []
    seen = set()
    for value in values:
        tag = str(value or "").strip().upper()[:80]
        if tag and tag not in seen:
            selected.append(tag)
            seen.add(tag)
        if len(selected) >= limit:
            break
    return selected


def build_near_threshold_opportunity(
    *,
    venue: str,
    symbol: str,
    trade_mode: str,
    signal: str,
    score: Any,
    price: Any,
    atr: Any,
    captured_at: Any,
    decision_5m_candle: Mapping[str, Any],
    fee_rate_per_side: Any = DEFAULT_FEE_RATE_PER_SIDE,
    score_margin_points: Any = NEAR_MISS_MARGIN_POINTS,
    rejection_reasons: Any = None,
    market_data_source: str | None = None,
    market_data_transport: str | None = None,
    related_entry_capture_id: str | None = None,
) -> dict[str, Any] | None:
    """Build one bounded observation for a selected or near-miss lane evaluation.

    Full Entry v2 captures and Paper entry-funnel dispositions remain the
    authoritative decision records. This compact observation is a parallel,
    venue-scoped markout reference for both selected BUY and non-BUY samples.
    """
    normalized_venue = str(venue or "").strip().upper()
    normalized_symbol = str(symbol or "").strip().upper()
    mode = str(trade_mode or "").strip().upper()
    action = str(signal or "").strip().upper()
    if normalized_venue not in VALID_VENUES:
        return None
    if not normalized_symbol or mode not in HORIZONS_BY_MODE:
        return None
    if not action:
        return None

    observed_score = _number(score)
    observed_price = _number(price)
    observed_at_ms = _timestamp_ms(captured_at)
    margin = _number(score_margin_points)
    fee_rate = _number(fee_rate_per_side)
    observed_atr = _number(atr)
    threshold = SCALP_THRESHOLD if mode == "SCALP" else SWING_THRESHOLD
    if observed_score is None or not 0.0 <= observed_score <= 100.0:
        return None
    if margin is None or margin <= 0.0 or margin > 20.0:
        return None
    if observed_score < threshold - margin:
        return None
    if action == "BUY" and observed_score < threshold:
        return None
    if observed_price is None or observed_price <= 0.0 or observed_at_ms is None:
        return None
    if fee_rate is None or fee_rate < 0.0 or fee_rate > 0.02:
        return None
    if not isinstance(decision_5m_candle, Mapping):
        return None
    decision_open_ms = _closed_5m_open(decision_5m_candle, observed_at_ms)
    if decision_open_ms is None:
        return None
    if observed_at_ms < decision_open_ms + INTERVAL_MS:
        return None

    expected_source = EXPECTED_MARKET_DATA_SOURCE[normalized_venue]
    source = str(market_data_source or expected_source).strip().upper()
    if source != expected_source:
        return None

    gap = round(observed_score - threshold, 4)
    selection_status = (
        "SELECTED_BY_LEGACY_SIGNAL" if action == "BUY"
        else "NOT_SELECTED_BY_LEGACY_SIGNAL"
    )
    capture_id = _hash_id(
        POLICY_VERSION,
        normalized_venue,
        normalized_symbol,
        mode,
        decision_open_ms,
        selection_status,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "OPPORTUNITY_OBSERVATION",
        "capture_policy_version": POLICY_VERSION,
        "capture_id": capture_id,
        "venue": normalized_venue,
        "symbol": normalized_symbol,
        "trade_mode": mode,
        "legacy_signal": action or "UNKNOWN",
        "selection_status": selection_status,
        "score": round(observed_score, 6),
        "entry_threshold": threshold,
        "score_margin_points": round(margin, 4),
        "score_gap_to_threshold": gap,
        "score_band": (
            "LEGACY_BUY_CANDIDATE"
            if action == "BUY"
            else (
                "AT_OR_ABOVE_THRESHOLD_NON_BUY"
                if observed_score >= threshold
                else "WITHIN_NEAR_MISS_MARGIN"
            )
        ),
        "price_at_observation": round(observed_price, 12),
        "atr_at_observation": round(observed_atr, 12) if observed_atr is not None and observed_atr > 0 else None,
        "atr_percent_at_observation": (
            round(observed_atr / observed_price * 100.0, 6)
            if observed_atr is not None and observed_atr > 0 else None
        ),
        "fee_rate_per_side": fee_rate,
        "estimated_round_trip_fee_percent": round(fee_rate * 200.0, 6),
        "observed_at_utc": _iso_utc(observed_at_ms),
        "observed_at_ms": observed_at_ms,
        "decision_5m_open_time_ms": decision_open_ms,
        "decision_5m_close_time_ms": decision_open_ms + INTERVAL_MS,
        "market_data_source": source,
        "market_data_transport": str(market_data_transport or "UNKNOWN").upper(),
        "rejection_reasons": _reason_tags(rejection_reasons),
        "related_entry_capture_id": str(related_entry_capture_id or "").strip() or None,
        "horizons": [
            {"label": label, "bars": bars}
            for label, bars in HORIZONS_BY_MODE[mode]
        ],
        "interpretation": (
            "Research-only observation of a high-scoring legacy BUY candidate or "
            "non-BUY evaluation. It is not a trade, order, fill, rejected-order record, "
            "or executable entry."
        ),
    }


def _validated_closed_candles(
    candles: Iterable[Mapping[str, Any]],
    *,
    as_of_ms: int,
) -> tuple[dict[int, dict[str, float]], set[int]]:
    valid: dict[int, dict[str, float]] = {}
    conflicts: set[int] = set()
    for candle in candles:
        if not isinstance(candle, Mapping):
            continue
        open_ms = _bar_open_ms(candle)
        if open_ms is None or open_ms <= 0 or open_ms % INTERVAL_MS != 0:
            continue
        if candle.get("is_closed") is False:
            continue
        if "is_closed" in candle and not isinstance(candle.get("is_closed"), bool):
            continue
        close_ms = _timestamp_ms(candle.get("close_time", candle.get("closeTime")))
        if close_ms is None:
            close_ms = open_ms + INTERVAL_MS
        if (
            close_ms <= open_ms
            or close_ms > open_ms + INTERVAL_MS
            or close_ms > as_of_ms
            or open_ms + INTERVAL_MS > as_of_ms
        ):
            continue
        values = {
            "high": _number(candle.get("high")),
            "low": _number(candle.get("low")),
            "close": _number(candle.get("close")),
        }
        if any(value is None or value <= 0.0 for value in values.values()):
            continue
        high = float(values["high"])
        low = float(values["low"])
        close = float(values["close"])
        if high < low or close < low or close > high:
            continue
        normalized = {key: float(value) for key, value in values.items()}
        if open_ms in valid and valid[open_ms] != normalized:
            conflicts.add(open_ms)
        else:
            valid[open_ms] = normalized
    for open_ms in conflicts:
        valid.pop(open_ms, None)
    return valid, conflicts


def build_due_forward_markouts(
    opportunity: Mapping[str, Any],
    candles: Iterable[Mapping[str, Any]],
    *,
    as_of_ms: Any,
    finalization_grace_ms: int = DEFAULT_FINALIZATION_GRACE_MS,
) -> list[dict[str, Any]]:
    """Build one immutable markout event per matured horizon.

    An incomplete horizon remains pending until its close plus a bounded grace
    period. After that, missing/duplicate/malformed bars are a DATA_GAP or
    DATA_QUALITY_ERROR, never silently interpolated.
    """
    if not isinstance(opportunity, Mapping):
        return []
    source_capture_id = str(opportunity.get("capture_id") or "").strip()
    venue = str(opportunity.get("venue") or "").strip().upper()
    symbol = str(opportunity.get("symbol") or "").strip().upper()
    mode = str(opportunity.get("trade_mode") or "").strip().upper()
    entry = _number(opportunity.get("price_at_observation"))
    decision_open_ms = _timestamp_ms(opportunity.get("decision_5m_open_time_ms"))
    observed_as_of_ms = _timestamp_ms(as_of_ms)
    fee_rate = _number(opportunity.get("fee_rate_per_side"))
    selection_status = str(opportunity.get("selection_status") or "").upper()
    legacy_signal = str(opportunity.get("legacy_signal") or "").upper()
    score = _number(opportunity.get("score"))
    entry_threshold = _number(opportunity.get("entry_threshold"))
    score_gap = _number(opportunity.get("score_gap_to_threshold"))
    score_band = str(opportunity.get("score_band") or "").upper()
    if (
        not source_capture_id
        or venue not in VALID_VENUES
        or not symbol
        or mode not in HORIZONS_BY_MODE
        or entry is None
        or entry <= 0.0
        or decision_open_ms is None
        or observed_as_of_ms is None
        or fee_rate is None
        or fee_rate < 0.0
        or selection_status not in {
            "SELECTED_BY_LEGACY_SIGNAL",
            "NOT_SELECTED_BY_LEGACY_SIGNAL",
        }
        or not legacy_signal
        or score is None
        or entry_threshold not in {SCALP_THRESHOLD, SWING_THRESHOLD}
        or score_gap is None
        or not score_band
    ):
        return []
    try:
        grace = int(finalization_grace_ms)
    except (TypeError, ValueError, OverflowError):
        return []
    if grace < 0 or grace > 24 * 60 * 60 * 1000:
        return []

    bars_by_open, conflicts = _validated_closed_candles(candles, as_of_ms=observed_as_of_ms)
    output: list[dict[str, Any]] = []
    for label, bar_count in HORIZONS_BY_MODE[mode]:
        expected_opens = [
            decision_open_ms + INTERVAL_MS * offset
            for offset in range(1, bar_count + 1)
        ]
        horizon_end_ms = expected_opens[-1] + INTERVAL_MS
        if observed_as_of_ms < horizon_end_ms:
            continue

        expected_conflicts = [value for value in expected_opens if value in conflicts]
        selected = [bars_by_open.get(value) for value in expected_opens]
        complete = all(value is not None for value in selected)
        if not complete and observed_as_of_ms < horizon_end_ms + grace:
            continue

        if expected_conflicts:
            status = "DATA_QUALITY_ERROR"
        elif not complete:
            status = "DATA_GAP"
        else:
            status = "COMPLETE"

        result: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "record_type": "OPPORTUNITY_FORWARD_MARKOUT",
            "capture_policy_version": POLICY_VERSION,
            "capture_id": _hash_id(source_capture_id, "FORWARD_MARKOUT", label),
            "source_capture_id": source_capture_id,
            "venue": venue,
            "symbol": symbol,
            "trade_mode": mode,
            "selection_status": selection_status,
            "legacy_signal": legacy_signal,
            "score": score,
            "entry_threshold": entry_threshold,
            "score_gap_to_threshold": score_gap,
            "score_band": score_band,
            "horizon": label,
            "horizon_bars": bar_count,
            "horizon_end_time_ms": horizon_end_ms,
            "computed_at_ms": observed_as_of_ms,
            "status": status,
            "price_at_observation": round(entry, 12),
            "fee_rate_per_side": fee_rate,
            "estimated_round_trip_fee_percent": round(fee_rate * 200.0, 6),
            "bars_required": bar_count,
            "bars_observed": sum(value is not None for value in selected),
            "is_trade_outcome": False,
            "order_fill_simulated": False,
        }
        if status == "COMPLETE":
            complete_bars = [value for value in selected if value is not None]
            final_close = complete_bars[-1]["close"]
            gross_return = (final_close - entry) / entry * 100.0
            mfe = (max(bar["high"] for bar in complete_bars) - entry) / entry * 100.0
            mae = (min(bar["low"] for bar in complete_bars) - entry) / entry * 100.0
            result.update({
                "forward_close_price": round(final_close, 12),
                "forward_return_percent": round(gross_return, 8),
                "forward_return_percent_after_estimated_fees": round(
                    gross_return - fee_rate * 200.0, 8
                ),
                "max_favorable_excursion_percent": round(mfe, 8),
                "max_adverse_excursion_percent": round(mae, 8),
                "data_gap_detected": False,
            })
        else:
            result.update({
                "forward_close_price": None,
                "forward_return_percent": None,
                "forward_return_percent_after_estimated_fees": None,
                "max_favorable_excursion_percent": None,
                "max_adverse_excursion_percent": None,
                "data_gap_detected": True,
            })
        result["interpretation"] = (
            "Forward price-path markout only; no hypothetical position, stop/target, "
            "spread, slippage, order fill, or executable PnL is modeled."
        )
        output.append(result)
    return output


def build_opportunity_markout_comparison(markouts: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare selected vs non-selected markouts without pooling venues or symbols.

    Duplicate records with identical metrics are counted once. If the same
    source observation/horizon has conflicting completed metrics, that cohort
    cell is marked conflicted and the conflicting source is excluded rather
    than selecting one result silently.
    """
    allowed_selection = {
        "SELECTED_BY_LEGACY_SIGNAL",
        "NOT_SELECTED_BY_LEGACY_SIGNAL",
    }
    unique: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    conflicted: set[tuple[str, str, str, str, str]] = set()
    duplicate_identical = 0
    invalid_rows = 0

    metric_keys = (
        "selection_status",
        "legacy_signal",
        "score",
        "entry_threshold",
        "score_gap_to_threshold",
        "score_band",
        "status",
        "forward_return_percent_after_estimated_fees",
        "max_favorable_excursion_percent",
        "max_adverse_excursion_percent",
        "bars_observed",
    )

    for raw in markouts:
        if not isinstance(raw, Mapping):
            invalid_rows += 1
            continue
        venue = str(raw.get("venue") or "").upper()
        symbol = str(raw.get("symbol") or "").upper()
        mode = str(raw.get("trade_mode") or "").upper()
        horizon = str(raw.get("horizon") or "").upper()
        selection = str(raw.get("selection_status") or "").upper()
        source_id = str(raw.get("source_capture_id") or "").strip()
        if (
            venue not in VALID_VENUES
            or not symbol
            or mode not in HORIZONS_BY_MODE
            or selection not in allowed_selection
            or not source_id
            or not horizon
        ):
            invalid_rows += 1
            continue
        key = (venue, symbol, mode, horizon, source_id)
        if key in conflicted:
            continue
        existing = unique.get(key)
        if existing is None:
            unique[key] = dict(raw)
            continue
        same = all(existing.get(metric) == raw.get(metric) for metric in metric_keys)
        if same:
            duplicate_identical += 1
        else:
            unique.pop(key, None)
            conflicted.add(key)

    cells: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for key, record in unique.items():
        venue, symbol, mode, horizon, _source_id = key
        cell_key = (venue, symbol, mode, horizon)
        cell = cells.setdefault(cell_key, {
            "SELECTED_BY_LEGACY_SIGNAL": {"complete": [], "data_gap": 0, "data_quality_error": 0},
            "NOT_SELECTED_BY_LEGACY_SIGNAL": {"complete": [], "data_gap": 0, "data_quality_error": 0},
            "conflicting_source_observations": 0,
        })
        status = str(record.get("status") or "").upper()
        selection = str(record.get("selection_status") or "").upper()
        if status == "COMPLETE":
            value = _number(record.get("forward_return_percent_after_estimated_fees"))
            mfe = _number(record.get("max_favorable_excursion_percent"))
            mae = _number(record.get("max_adverse_excursion_percent"))
            if value is None or mfe is None or mae is None:
                cell[selection]["data_quality_error"] += 1
                continue
            cell[selection]["complete"].append({
                "return_after_estimated_fees": value,
                "mfe": mfe,
                "mae": mae,
            })
        elif status == "DATA_GAP":
            cell[selection]["data_gap"] += 1
        elif status == "DATA_QUALITY_ERROR":
            cell[selection]["data_quality_error"] += 1
        else:
            invalid_rows += 1

    for key in conflicted:
        cell_key = key[:4]
        cell = cells.setdefault(cell_key, {
            "SELECTED_BY_LEGACY_SIGNAL": {"complete": [], "data_gap": 0, "data_quality_error": 0},
            "NOT_SELECTED_BY_LEGACY_SIGNAL": {"complete": [], "data_gap": 0, "data_quality_error": 0},
            "conflicting_source_observations": 0,
        })
        cell["conflicting_source_observations"] += 1

    comparisons = []
    for key, cell in sorted(cells.items()):
        venue, symbol, mode, horizon = key

        def summarize(selection: str) -> dict[str, Any]:
            group = cell[selection]
            rows = group["complete"]
            values = [row["return_after_estimated_fees"] for row in rows]
            wins = sum(value > 0.0 for value in values)
            losses = sum(value < 0.0 for value in values)
            flats = len(values) - wins - losses
            return {
                "complete_n": len(values),
                "wins": wins,
                "losses": losses,
                "flats": flats,
                "win_rate_pct": round(100.0 * wins / len(values), 4) if values else None,
                "mean_forward_return_after_estimated_fees_pct": (
                    round(mean(values), 8) if values else None
                ),
                "median_forward_return_after_estimated_fees_pct": (
                    round(median(values), 8) if values else None
                ),
                "mean_mfe_pct": round(mean(row["mfe"] for row in rows), 8) if rows else None,
                "mean_mae_pct": round(mean(row["mae"] for row in rows), 8) if rows else None,
                "data_gap_n": group["data_gap"],
                "data_quality_error_n": group["data_quality_error"],
            }

        selected = summarize("SELECTED_BY_LEGACY_SIGNAL")
        not_selected = summarize("NOT_SELECTED_BY_LEGACY_SIGNAL")
        selected_mean = selected["mean_forward_return_after_estimated_fees_pct"]
        not_selected_mean = not_selected["mean_forward_return_after_estimated_fees_pct"]
        comparisons.append({
            "venue": venue,
            "symbol": symbol,
            "trade_mode": mode,
            "horizon": horizon,
            "selected": selected,
            "not_selected": not_selected,
            "mean_return_difference_selected_minus_not_selected_pct": (
                round(selected_mean - not_selected_mean, 8)
                if selected_mean is not None and not_selected_mean is not None
                else None
            ),
            "conflicting_source_observations": cell["conflicting_source_observations"],
        })

    return {
        "schema_version": 1,
        "mode": "RESEARCH_ONLY_PRICE_PATH_COMPARISON",
        "groups": comparisons,
        "duplicate_identical_rows_ignored": duplicate_identical,
        "conflicting_source_observations_excluded": len(conflicted),
        "invalid_rows_ignored": invalid_rows,
        "interpretation": (
            "Descriptive forward price-path comparison only. Groups are isolated by venue, "
            "symbol, trade mode and horizon. No trades, fills, execution, stops, targets or "
            "executable PnL are simulated. The fee adjustment is an estimate and excludes "
            "spread and slippage. Adjacent observations may be dependent; no causal claim "
            "or production approval follows from this report."
        ),
    }


@dataclass(frozen=True)
class OpportunityShadowSamplingPolicy:
    """Deterministic time-stratified sampling for near-threshold observations.

    One target 5m candle is selected per venue/symbol/lane/score-band stratum
    inside each UTC bucket. The target slot is a stable hash, so repeated
    processes agree on the same candle without shared sampler state.
    """

    bucket_hours: int

    def __post_init__(self) -> None:
        if (
            isinstance(self.bucket_hours, bool)
            or not isinstance(self.bucket_hours, int)
            or self.bucket_hours <= 0
            or 24 % self.bucket_hours != 0
        ):
            raise ValueError("bucket_hours must be a positive divisor of 24")
        if (self.bucket_hours * 60 * 60 * 1000) % INTERVAL_MS:
            raise ValueError("sampling bucket must contain complete 5m candles")

    def target_open_time_ms(
        self,
        *,
        venue: str,
        symbol: str,
        trade_mode: str,
        score_band: str,
        utc_day: str,
        bucket_index: int,
    ) -> int:
        normalized_venue = str(venue or "").strip().upper()
        normalized_symbol = str(symbol or "").strip().upper()
        mode = str(trade_mode or "").strip().upper()
        band = str(score_band or "").strip().upper()
        if normalized_venue not in VALID_VENUES:
            raise ValueError("unsupported opportunity shadow venue")
        if not normalized_symbol or mode not in HORIZONS_BY_MODE:
            raise ValueError("symbol and trade mode are required")
        if band not in {
            "LEGACY_BUY_CANDIDATE",
            "WITHIN_NEAR_MISS_MARGIN",
            "AT_OR_ABOVE_THRESHOLD_NON_BUY",
        }:
            raise ValueError("unsupported opportunity score band")
        try:
            day_start = int(
                datetime.fromisoformat(str(utc_day)).replace(tzinfo=timezone.utc).timestamp()
                * 1000.0
            )
        except (TypeError, ValueError, OverflowError):
            raise ValueError("utc_day must be an ISO date such as 2026-12-24") from None
        bucket_count = 24 // self.bucket_hours
        if isinstance(bucket_index, bool) or not isinstance(bucket_index, int):
            raise ValueError("bucket_index must be an integer")
        if not 0 <= bucket_index < bucket_count:
            raise ValueError("bucket_index is outside the UTC day")
        bucket_ms = self.bucket_hours * 60 * 60 * 1000
        bucket_start = day_start + bucket_index * bucket_ms
        slot_count = bucket_ms // INTERVAL_MS
        slot_hash = _hash_id(
            POLICY_VERSION,
            "TIME_STRATIFIED_SLOT_V1",
            normalized_venue,
            normalized_symbol,
            mode,
            band,
            str(utc_day),
            bucket_index,
        )
        slot_index = int(slot_hash[:8], 16) % slot_count
        return bucket_start + slot_index * INTERVAL_MS

    def evaluate(self, record: Mapping[str, Any], *, venue: str) -> dict[str, Any]:
        """Return a stable accept/reject decision for one valid observation."""
        normalized_venue = str(venue or "").strip().upper()
        if normalized_venue not in VALID_VENUES:
            return {"selected": False, "reason": "INVALID_VENUE"}
        if not isinstance(record, Mapping) or not PaperOpportunityShadowLedger._valid_observation(
            record, normalized_venue
        ):
            return {"selected": False, "reason": "INVALID_OBSERVATION"}

        decision_open = _timestamp_ms(record.get("decision_5m_open_time_ms"))
        if decision_open is None:
            return {"selected": False, "reason": "INVALID_DECISION_TIME"}
        day_start = (decision_open // 86_400_000) * 86_400_000
        utc_day = datetime.fromtimestamp(
            day_start / 1000.0, tz=timezone.utc
        ).date().isoformat()
        bucket_ms = self.bucket_hours * 60 * 60 * 1000
        bucket_index = (decision_open - day_start) // bucket_ms
        target = self.target_open_time_ms(
            venue=normalized_venue,
            symbol=str(record.get("symbol") or ""),
            trade_mode=str(record.get("trade_mode") or ""),
            score_band=str(record.get("score_band") or ""),
            utc_day=utc_day,
            bucket_index=int(bucket_index),
        )
        return {
            "selected": decision_open == target,
            "reason": "SELECTED_TARGET_CANDLE" if decision_open == target else "OUTSIDE_TARGET_CANDLE",
            "utc_day": utc_day,
            "bucket_index": int(bucket_index),
            "target_decision_5m_open_time_ms": target,
            "bucket_hours": self.bucket_hours,
            "maximum_samples_per_stratum_bucket": 1,
        }


@dataclass(frozen=True)
class OpportunityShadowLimits:
    """Explicit per-venue daily quotas and retention ceilings.

    Quotas are mandatory; no guessed production defaults are provided.
    Markout capacity is sized to retain all three horizons for every retained
    observation, including after a process restart.
    """

    max_observations_per_utc_day: int
    max_markouts_per_utc_day: int
    max_observation_records: int
    max_markout_records: int

    def __post_init__(self) -> None:
        values = (
            self.max_observations_per_utc_day,
            self.max_markouts_per_utc_day,
            self.max_observation_records,
            self.max_markout_records,
        )
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in values
        ):
            raise ValueError("all opportunity shadow limits must be positive integers")
        if self.max_observation_records < self.max_observations_per_utc_day:
            raise ValueError("observation retention must cover at least one full UTC day")
        if self.max_markouts_per_utc_day < self.max_observations_per_utc_day * 3:
            raise ValueError("daily markout quota must cover three horizons per observation")
        if self.max_markout_records < self.max_observation_records * 3:
            raise ValueError("markout retention must cover three horizons for retained observations")


def create_postgres_opportunity_stores(
    database_url: str,
    *,
    venue: str,
    limits: OpportunityShadowLimits,
    connect_factory: Any = None,
) -> tuple[Any, Any]:
    """Construct isolated Postgres evidence stores without connecting to them.

    Callers must supply an explicit database URL and limits. No environment
    lookup or database operation occurs until the returned store is used.
    """
    normalized_venue = str(venue or "").strip().upper()
    if normalized_venue not in VALID_VENUES:
        raise ValueError("unsupported opportunity shadow venue")
    if not str(database_url or "").strip():
        raise ValueError("database_url is required")
    if not isinstance(limits, OpportunityShadowLimits):
        raise TypeError("limits must be OpportunityShadowLimits")

    from .postgres_evidence_store import PostgresEvidenceStore

    observation_store = PostgresEvidenceStore(
        database_url,
        evidence_type=f"PAPER_OPPORTUNITY_OBSERVATION_{normalized_venue}",
        max_records=limits.max_observation_records,
        connect_factory=connect_factory,
        retention_check_interval=32,
    )
    markout_store = PostgresEvidenceStore(
        database_url,
        evidence_type=f"PAPER_OPPORTUNITY_MARKOUT_{normalized_venue}",
        max_records=limits.max_markout_records,
        connect_factory=connect_factory,
        retention_check_interval=32,
    )
    return observation_store, markout_store


class PaperOpportunityShadowLedger:
    """Quota-bounded, append-only ledger with restart-safe markout completion.

    The ledger receives stores through dependency injection. A durable store
    such as PostgresEvidenceStore can be supplied by a separately approved
    runtime integration; tests use a shared fake store. This class never reads
    environment variables and never creates exchange clients or positions.
    """

    def __init__(
        self,
        *,
        venue: str,
        observation_store: Any,
        markout_store: Any,
        limits: OpportunityShadowLimits,
        sampling_policy: OpportunityShadowSamplingPolicy | None = None,
    ) -> None:
        normalized_venue = str(venue or "").strip().upper()
        if normalized_venue not in VALID_VENUES:
            raise ValueError("unsupported opportunity shadow venue")
        if observation_store is None or markout_store is None:
            raise ValueError("both evidence stores are required")
        if not isinstance(limits, OpportunityShadowLimits):
            raise TypeError("limits must be OpportunityShadowLimits")
        self.venue = normalized_venue
        self.observation_store = observation_store
        self.markout_store = markout_store
        self.limits = limits
        if sampling_policy is not None and not isinstance(
            sampling_policy, OpportunityShadowSamplingPolicy
        ):
            raise TypeError("sampling_policy must be OpportunityShadowSamplingPolicy")
        self.sampling_policy = sampling_policy
        self._observations: list[dict[str, Any]] | None = None
        self._markouts: list[dict[str, Any]] | None = None

    @staticmethod
    def _utc_day(timestamp_ms: Any) -> str | None:
        value = _timestamp_ms(timestamp_ms)
        if value is None:
            return None
        return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).date().isoformat()

    @staticmethod
    def _read_store(store: Any, label: str) -> list[dict[str, Any]]:
        reader = getattr(store, "read_all", None)
        if not callable(reader):
            raise RuntimeError(f"{label}_STORE_READ_UNAVAILABLE")
        rows = reader()
        error = getattr(store, "last_error", None)
        if error:
            raise RuntimeError(f"{label}_STORE_READ_FAILED")
        if not isinstance(rows, list):
            raise RuntimeError(f"{label}_STORE_INVALID_READ_RESULT")
        return [dict(row) for row in rows if isinstance(row, Mapping)]

    @staticmethod
    def _valid_observation(record: Mapping[str, Any], venue: str) -> bool:
        mode = str(record.get("trade_mode") or "").upper()
        symbol = str(record.get("symbol") or "").upper()
        action = str(record.get("legacy_signal") or "").upper()
        selection = str(record.get("selection_status") or "").upper()
        score = _number(record.get("score"))
        threshold = SCALP_THRESHOLD if mode == "SCALP" else SWING_THRESHOLD if mode == "SWING" else None
        margin = _number(record.get("score_margin_points"))
        price = _number(record.get("price_at_observation"))
        fee_rate = _number(record.get("fee_rate_per_side"))
        observed_at = _timestamp_ms(record.get("observed_at_ms"))
        decision_open = _timestamp_ms(record.get("decision_5m_open_time_ms"))
        if (
            record.get("record_type") != "OPPORTUNITY_OBSERVATION"
            or str(record.get("capture_policy_version") or "") != POLICY_VERSION
            or str(record.get("venue") or "").upper() != venue
            or str(record.get("market_data_source") or "").upper()
            != EXPECTED_MARKET_DATA_SOURCE[venue]
            or not symbol
            or mode not in HORIZONS_BY_MODE
            or not action
            or score is None
            or not 0.0 <= score <= 100.0
            or threshold is None
            or record.get("entry_threshold") != threshold
            or margin is None
            or margin <= 0.0
            or margin > 20.0
            or score < threshold - margin
            or (action == "BUY" and score < threshold)
            or selection not in {
                "SELECTED_BY_LEGACY_SIGNAL",
                "NOT_SELECTED_BY_LEGACY_SIGNAL",
            }
            or selection != (
                "SELECTED_BY_LEGACY_SIGNAL" if action == "BUY"
                else "NOT_SELECTED_BY_LEGACY_SIGNAL"
            )
            or price is None
            or price <= 0.0
            or fee_rate is None
            or fee_rate < 0.0
            or fee_rate > 0.02
            or observed_at is None
            or decision_open is None
            or decision_open % INTERVAL_MS != 0
            or observed_at < decision_open + INTERVAL_MS
            or record.get("decision_5m_close_time_ms") != decision_open + INTERVAL_MS
        ):
            return False

        expected_gap = round(score - threshold, 4)
        actual_gap = _number(record.get("score_gap_to_threshold"))
        expected_band = (
            "LEGACY_BUY_CANDIDATE" if action == "BUY"
            else (
                "AT_OR_ABOVE_THRESHOLD_NON_BUY"
                if score >= threshold else "WITHIN_NEAR_MISS_MARGIN"
            )
        )
        expected_id = _hash_id(
            POLICY_VERSION,
            venue,
            symbol,
            mode,
            decision_open,
            selection,
        )
        return bool(
            actual_gap is not None
            and abs(actual_gap - expected_gap) <= 0.0001
            and record.get("score_band") == expected_band
            and record.get("capture_id") == expected_id
            and record.get("horizons") == [
                {"label": label, "bars": bars}
                for label, bars in HORIZONS_BY_MODE[mode]
            ]
        )

    def _load_observations(self) -> list[dict[str, Any]]:
        if self._observations is None:
            self._observations = self._read_store(self.observation_store, "OBSERVATION")
            for record in self._observations:
                if str(record.get("venue") or "").upper() != self.venue:
                    raise RuntimeError("OBSERVATION_STORE_VENUE_MISMATCH")
        return self._observations

    def _load_markouts(self) -> list[dict[str, Any]]:
        if self._markouts is None:
            self._markouts = self._read_store(self.markout_store, "MARKOUT")
            for record in self._markouts:
                if str(record.get("venue") or "").upper() != self.venue:
                    raise RuntimeError("MARKOUT_STORE_VENUE_MISMATCH")
        return self._markouts

    @staticmethod
    def _record_map(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for record in records:
            identity = str(record.get("capture_id") or "").strip()
            if identity:
                result[identity] = record
        return result

    def _daily_count(
        self,
        records: list[dict[str, Any]],
        *,
        utc_day: str,
        timestamp_field: str,
    ) -> int:
        return sum(
            1
            for record in records
            if str(record.get("venue") or "").upper() == self.venue
            and self._utc_day(record.get(timestamp_field)) == utc_day
        )

    @staticmethod
    def _append_idempotent(
        store: Any,
        records: list[dict[str, Any]],
        record: dict[str, Any],
        *,
        label: str,
    ) -> str:
        identity = str(record.get("capture_id") or "").strip()
        if not identity:
            return "INVALID_IDENTITY"
        existing = PaperOpportunityShadowLedger._record_map(records).get(identity)
        if existing is not None:
            return "DUPLICATE" if existing == record else "IDENTITY_CONFLICT"

        append = getattr(store, "append", None)
        if not callable(append):
            return f"{label}_STORE_APPEND_UNAVAILABLE"
        inserted = append(record)
        if inserted:
            records.append(dict(record))
            return "STORED"
        if getattr(store, "last_error", None):
            return f"{label}_STORE_WRITE_FAILED"

        lookup = getattr(store, "get_by_identity", None)
        if callable(lookup):
            existing = lookup(identity)
            if getattr(store, "last_error", None):
                return f"{label}_STORE_LOOKUP_FAILED"
            if isinstance(existing, Mapping):
                if dict(existing) == record:
                    records.append(dict(existing))
                    return "DUPLICATE"
                return "IDENTITY_CONFLICT"

        return f"{label}_STORE_WRITE_UNCONFIRMED"

    def capture_opportunity(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Append one valid observation subject to its venue's UTC daily quota."""
        if not isinstance(record, Mapping):
            return {"status": "REJECTED_INVALID", "reason": "RECORD_NOT_OBJECT"}
        prepared = dict(record)
        identity = str(prepared.get("capture_id") or "").strip()
        if (
            prepared.get("record_type") != "OPPORTUNITY_OBSERVATION"
            or str(prepared.get("venue") or "").upper() != self.venue
            or str(prepared.get("capture_policy_version") or "") != POLICY_VERSION
            or not identity
            or str(prepared.get("market_data_source") or "").upper()
            != EXPECTED_MARKET_DATA_SOURCE[self.venue]
        ):
            return {"status": "REJECTED_INVALID", "reason": "OBSERVATION_IDENTITY_OR_VENUE_INVALID"}

        if not self._valid_observation(prepared, self.venue):
            return {"status": "REJECTED_INVALID", "reason": "OBSERVATION_PAYLOAD_INVALID"}

        if self.sampling_policy is not None:
            sample_decision = self.sampling_policy.evaluate(prepared, venue=self.venue)
            if not sample_decision.get("selected"):
                return {
                    "status": "NOT_IN_SAMPLE_SLOT",
                    "capture_id": identity,
                    "sampling": sample_decision,
                }

        try:
            records = self._load_observations()
        except Exception:
            return {"status": "STORE_ERROR", "reason": "OBSERVATION_STORE_READ_FAILED"}

        existing = self._record_map(records).get(identity)
        if existing is not None:
            return {
                "status": "DUPLICATE" if existing == prepared else "IDENTITY_CONFLICT",
                "capture_id": identity,
            }

        observed_day = self._utc_day(prepared.get("observed_at_ms"))
        if observed_day is None:
            return {"status": "REJECTED_INVALID", "reason": "OBSERVATION_TIME_INVALID"}

        used = self._daily_count(
            records,
            utc_day=observed_day,
            timestamp_field="observed_at_ms",
        )
        if used >= self.limits.max_observations_per_utc_day:
            return {
                "status": "DAILY_QUOTA_REACHED",
                "used": used,
                "limit": self.limits.max_observations_per_utc_day,
                "utc_day": observed_day,
            }

        status = self._append_idempotent(
            self.observation_store,
            records,
            prepared,
            label="OBSERVATION",
        )
        return {
            "status": status,
            "capture_id": identity,
            "used": used + (1 if status == "STORED" else 0),
            "limit": self.limits.max_observations_per_utc_day,
            "utc_day": observed_day,
        }

    def resume_due_markouts(
        self,
        candle_provider: Any,
        *,
        as_of_ms: Any,
    ) -> dict[str, Any]:
        """Resume every retained observation's due horizons with idempotent writes.

        candle_provider is called as provider(venue, symbol, start_ms, end_ms)
        and must return that venue's 5m candle sequence. The provider is injected;
        no network or exchange client is created here.
        """
        if not callable(candle_provider):
            return {"status": "REJECTED_INVALID", "reason": "CANDLE_PROVIDER_REQUIRED"}
        normalized_as_of = _timestamp_ms(as_of_ms)
        current_day = self._utc_day(normalized_as_of)
        if normalized_as_of is None or current_day is None:
            return {"status": "REJECTED_INVALID", "reason": "AS_OF_TIME_INVALID"}
        try:
            observations = self._load_observations()
            markouts = self._load_markouts()
        except Exception:
            return {"status": "STORE_ERROR", "reason": "EVIDENCE_STORE_READ_FAILED"}

        existing_markouts = self._record_map(markouts)
        summary = {
            "status": "OK",
            "venue": self.venue,
            "observations_scanned": 0,
            "markouts_stored": 0,
            "markouts_already_present": 0,
            "markout_data_gaps": 0,
            "markout_data_quality_errors": 0,
            "daily_quota_reached": False,
            "provider_errors": 0,
            "store_errors": 0,
        }

        for opportunity in observations:
            summary["observations_scanned"] += 1
            if not self._valid_observation(opportunity, self.venue):
                summary["store_errors"] += 1
                continue

            source_id = str(opportunity.get("capture_id") or "").strip()
            if not source_id:
                continue
            decision_open = _timestamp_ms(opportunity.get("decision_5m_open_time_ms"))
            mode = str(opportunity.get("trade_mode") or "").upper()
            if decision_open is None or mode not in HORIZONS_BY_MODE:
                continue

            due_horizons = [
                (label, bars)
                for label, bars in HORIZONS_BY_MODE[mode]
                if normalized_as_of >= decision_open + (bars + 1) * INTERVAL_MS
            ]
            if not due_horizons:
                continue

            pending_horizons = [
                (label, bars)
                for label, bars in due_horizons
                if _hash_id(source_id, "FORWARD_MARKOUT", label) not in existing_markouts
            ]
            if not pending_horizons:
                continue

            last_bar_count = max(bars for _, bars in pending_horizons)
            start_ms = decision_open + INTERVAL_MS
            end_ms = decision_open + (last_bar_count + 1) * INTERVAL_MS
            try:
                candles = candle_provider(
                    self.venue,
                    str(opportunity.get("symbol") or "").upper(),
                    start_ms,
                    end_ms,
                )
                rows = build_due_forward_markouts(
                    opportunity,
                    candles or [],
                    as_of_ms=normalized_as_of,
                )
            except Exception:
                summary["provider_errors"] += 1
                continue

            for markout in rows:
                identity = str(markout.get("capture_id") or "")
                if not identity or identity in existing_markouts:
                    continue
                if markout.get("horizon") not in {label for label, _ in pending_horizons}:
                    continue

                used = self._daily_count(
                    markouts,
                    utc_day=current_day,
                    timestamp_field="computed_at_ms",
                )
                if used >= self.limits.max_markouts_per_utc_day:
                    summary["daily_quota_reached"] = True
                    break

                status = self._append_idempotent(
                    self.markout_store,
                    markouts,
                    markout,
                    label="MARKOUT",
                )
                if status == "STORED":
                    existing_markouts[identity] = markout
                    summary["markouts_stored"] += 1
                    if markout.get("status") == "DATA_GAP":
                        summary["markout_data_gaps"] += 1
                    elif markout.get("status") == "DATA_QUALITY_ERROR":
                        summary["markout_data_quality_errors"] += 1
                elif status == "DUPLICATE":
                    existing_markouts[identity] = markout
                    summary["markouts_already_present"] += 1
                else:
                    summary["store_errors"] += 1

            if summary["daily_quota_reached"]:
                break

        if summary["store_errors"] > 0 or summary["provider_errors"] > 0:
            summary["status"] = "PARTIAL_ERRORS"
        return summary


class PaperOpportunityShadowRouter:
    """Fail-closed, opt-in router for already-isolated venue ledgers.

    This is an integration boundary for tests and a future explicitly approved
    runtime wrapper. It does not create ledgers, read environment variables,
    construct database connections, inspect Paper accounts, or create positions.
    Disabled mode returns before inspecting a ledger or invoking a provider.
    """

    def __init__(
        self,
        *,
        ledgers: Mapping[str, PaperOpportunityShadowLedger] | None = None,
        enabled: bool = False,
    ) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean")
        normalized: dict[str, PaperOpportunityShadowLedger] = {}
        for raw_venue, ledger in (ledgers or {}).items():
            venue = str(raw_venue or "").strip().upper()
            if venue not in VALID_VENUES:
                raise ValueError("router contains an unsupported venue")
            if not isinstance(ledger, PaperOpportunityShadowLedger):
                raise TypeError("router values must be PaperOpportunityShadowLedger instances")
            if ledger.venue != venue:
                raise ValueError("router key does not match the ledger venue")
            if venue in normalized:
                raise ValueError("router contains duplicate normalized venue keys")
            normalized[venue] = ledger
        if enabled and not normalized:
            raise ValueError("enabled router requires at least one isolated venue ledger")
        self.ledgers = normalized
        self.enabled = enabled

    def capture_opportunity(self, record: Mapping[str, Any] | None) -> dict[str, Any]:
        """Route a single observation without ever falling back to another venue."""
        if not self.enabled:
            return {"status": "DISABLED"}
        if not isinstance(record, Mapping):
            return {"status": "REJECTED_INVALID", "reason": "RECORD_NOT_OBJECT"}
        venue = str(record.get("venue") or "").strip().upper()
        ledger = self.ledgers.get(venue)
        if ledger is None:
            return {"status": "VENUE_NOT_CONFIGURED", "venue": venue or None}
        return ledger.capture_opportunity(record)

    def resume_due_markouts(
        self,
        venue: str,
        candle_provider: Any,
        *,
        as_of_ms: Any,
    ) -> dict[str, Any]:
        """Resume only the explicitly named venue; disabled mode is side-effect free."""
        if not self.enabled:
            return {"status": "DISABLED"}
        normalized_venue = str(venue or "").strip().upper()
        ledger = self.ledgers.get(normalized_venue)
        if ledger is None:
            return {
                "status": "VENUE_NOT_CONFIGURED",
                "venue": normalized_venue or None,
            }
        return ledger.resume_due_markouts(candle_provider, as_of_ms=as_of_ms)


__all__ = [
    "DEFAULT_FINALIZATION_GRACE_MS",
    "DEFAULT_FEE_RATE_PER_SIDE",
    "HORIZONS_BY_MODE",
    "INTERVAL_MS",
    "NEAR_MISS_MARGIN_POINTS",
    "OpportunityShadowLimits",
    "OpportunityShadowSamplingPolicy",
    "PaperOpportunityShadowLedger",
    "PaperOpportunityShadowRouter",
    "POLICY_VERSION",
    "SCALP_THRESHOLD",
    "SWING_THRESHOLD",
    "build_due_forward_markouts",
    "build_near_threshold_opportunity",
    "build_opportunity_markout_comparison",
    "create_postgres_opportunity_stores",
]
