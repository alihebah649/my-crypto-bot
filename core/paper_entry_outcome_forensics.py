"""Linked, read-only forensics for Paper entry captures and closed outcomes.

Joins MAIN outcomes by Entry-v2 capture_id and hosted labs by position_id.
It computes empirical execution economics; it never changes a trade decision.
"""
from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

from engine.adaptive_scalp_shadow import classify_adaptive_scalp
from .multi_candle_ordering_differential import build_multi_candle_ordering_differential


_ADAPTIVE_SCALP_CLASSIFICATIONS = frozenset({
    "NORMAL_SCALP",
    "BEAR_RECOVERY_STRONG",
    "BEAR_RECOVERY_CAUTION",
    "BEAR_HIGH_RISK",
    "BEAR_RECOVERY",
    "BEAR_WEAK_RECOVERY",
})
_VALID_SHADOW_ACTIONS = frozenset({"WOULD_ALLOW", "WOULD_BLOCK"})
_KNOWN_MTF_BIASES = frozenset({
    "BULL", "BULLISH", "BEAR", "BEARISH", "NEUTRAL",
    "UPTREND", "DOWNTREND", "SIDEWAYS", "TRANSITION",
})
_ENTRY_TIMEFRAMES = ("5m", "15m", "1h", "4h")
_STOP_LOSS_ENTRY_DIAGNOSTICS_SOFT_BUDGET_BYTES = 3600
# Verified Render completion times for the PR #279 corrected candle-ordering code.
# Entry-structure diagnostics must not mix records opened before these cutoffs.
_MULTI_CANDLE_CORRECTED_DEPLOYMENT_CUTOFFS_UTC = {
    "MAIN": "2026-12-07T11:22:37.604831+00:00",
    "BYBIT": "2026-12-07T11:30:23.529258+00:00",
    "OKX": "2026-12-07T11:30:30.253012+00:00",
}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def _first_number(*values: Any) -> float | None:
    for value in values:
        result = _number(value)
        if result is not None:
            return result
    return None


def _percent(value: float | None) -> float | None:
    return round(value, 4) if value is not None and isfinite(value) else None


def _parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an offset-aware ISO timestamp as UTC; reject ambiguous naive values."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _price(value: Any) -> float | None:
    result = _number(value)
    return result if result is not None and result > 0 else None


def _capture_id_from_outcome(outcome: Mapping[str, Any]) -> str:
    entry_v2 = _mapping(outcome.get("entry_v2"))
    chain = _mapping(outcome.get("entry_decision_chain"))
    chain_v2 = _mapping(chain.get("entry_v2"))
    brain = _mapping(outcome.get("brain"))
    return str(
        entry_v2.get("capture_id")
        or chain_v2.get("capture_id")
        or brain.get("capture_id")
        or ""
    ).strip()


def _capture_index(
    captures: list[Mapping[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    by_id: dict[str, Mapping[str, Any]] = {}
    by_position: dict[str, Mapping[str, Any]] = {}
    for capture in captures:
        capture_id = str(capture.get("capture_id") or "").strip()
        position_id = str(capture.get("position_id") or "").strip()
        if capture_id:
            by_id[capture_id] = capture
        if position_id:
            by_position[position_id] = capture
    return by_id, by_position


def _capture_parts(capture: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    candidate = _mapping(capture.get("candidate"))
    legacy = _mapping(capture.get("legacy_result"))
    scenario = _mapping(capture.get("entry_scenario"))
    scenario_risk = _mapping(scenario.get("risk"))
    return candidate, legacy, scenario, scenario_risk


def _peak_gain_band(value: Any) -> str:
    """Bucket recorded peak gain in percentage points for exit-protection analysis."""
    peak = _number(value)
    if peak is None:
        return "UNKNOWN"
    if peak <= 0.0:
        return "NON_POSITIVE"
    if peak < 0.20:
        return "POSITIVE_UNDER_0_20"
    if peak < 0.40:
        return "0_20_TO_0_40"
    if peak < 0.60:
        return "0_40_TO_0_60"
    if peak < 1.00:
        return "0_60_TO_1_00"
    if peak < 2.00:
        return "1_00_TO_2_00"
    return "2_PLUS"


def _classification_snapshots(
    capture: Mapping[str, Any],
    outcome: Mapping[str, Any],
    *,
    legacy: Mapping[str, Any],
    strategy: Mapping[str, Any],
    scenario: Mapping[str, Any],
    trade_mode: str,
) -> dict[str, Any]:
    """Resolve frozen rule labels from an entry capture or embedded Paper evidence."""
    outcome_forensics = _mapping(outcome.get("entry_forensics"))
    outcome_v2 = _mapping(outcome.get("entry_v2"))
    candidate = _mapping(capture.get("candidate"))

    classification_input = dict(strategy)
    classification_input.update(legacy)
    for key, value in candidate.items():
        classification_input.setdefault(key, value)
    classification_input["trade_mode"] = trade_mode

    adaptive = _mapping(capture.get("adaptive_scalp_shadow"))
    adaptive_source = "ENTRY_CAPTURE" if adaptive else ""
    if not adaptive:
        adaptive = _mapping(outcome_forensics.get("adaptive_scalp_shadow"))
        adaptive_source = "OUTCOME_EMBEDDED" if adaptive else ""
    if not adaptive and trade_mode == "SCALP":
        adaptive = classify_adaptive_scalp(classification_input, scenario)
        adaptive_source = "RECOMPUTED_FROM_CAPTURED_ENTRY_CONTEXT"

    neutral = _mapping(adaptive.get("neutral_low_score_experiment"))
    if not neutral:
        neutral = _mapping(outcome_forensics.get("neutral_low_score_shadow"))
    neutral = dict(neutral)
    neutral["scalp_score"] = _first_number(
        legacy.get("scalp_score"), legacy.get("score"),
        candidate.get("scalp_score"), candidate.get("score"),
        strategy.get("scalp_score"), strategy.get("score"),
    )
    mtf_bias = next(
        (
            str(value).upper()
            for value in (
                legacy.get("mtf_bias"),
                candidate.get("mtf_bias"),
                strategy.get("mtf_bias"),
            )
            if str(value or "").upper() in _KNOWN_MTF_BIASES
        ),
        None,
    )
    neutral["mtf_bias"] = mtf_bias

    frame_bias = _mapping(classification_input.get("mtf_timeframe_bias"))
    adaptive_context_available = bool(
        mtf_bias
        or _number(classification_input.get("mtf_net")) is not None
        or any(
            str(frame_bias.get(frame) or "").upper() in _KNOWN_MTF_BIASES
            for frame in ("15m", "1h", "4h")
        )
    )

    maturity = _mapping(adaptive.get("maturity_experiment"))
    if not maturity:
        maturity = _mapping(outcome_forensics.get("maturity_experiment"))
    maturity = dict(maturity)

    trigger_reasons = classification_input.get("scalp_recovery_trigger_reasons")
    if not isinstance(trigger_reasons, (list, tuple)):
        trigger_reasons = strategy.get("scalp_recovery_trigger_reasons")
    trigger_count = _number(
        classification_input.get(
            "scalp_recovery_trigger_count",
            strategy.get("scalp_recovery_trigger_count"),
        )
    )
    if trigger_count is None and isinstance(trigger_reasons, (list, tuple)):
        trigger_count = float(len(trigger_reasons))
    if trigger_count is not None:
        maturity.setdefault("recovery_trigger_count", trigger_count)

    trigger = _mapping(scenario.get("trigger"))
    recovery = _mapping(trigger.get("recovery_follow_through_shadow"))
    if not recovery:
        recovery = _mapping(outcome_v2.get("recovery_follow_through_shadow"))

    return {
        "adaptive_scalp": dict(adaptive),
        "adaptive_context_available": adaptive_context_available,
        "neutral_low_score": neutral,
        "maturity": maturity,
        "recovery_follow_through": dict(recovery),
        "adaptive_evidence_source": adaptive_source or "UNAVAILABLE",
    }


def _classification_label(
    row: Mapping[str, Any],
    rule_name: str,
) -> tuple[str | None, str | None]:
    evidence = _mapping(row.get("classification_evidence"))
    if rule_name == "adaptive_scalp":
        observation = _mapping(evidence.get("adaptive_scalp"))
        label = str(observation.get("classification") or "").upper()
        if label not in _ADAPTIVE_SCALP_CLASSIFICATIONS:
            return None, "CLASSIFICATION_UNAVAILABLE"
        if evidence.get("adaptive_context_available") is not True:
            return None, "CLASSIFICATION_CONTEXT_UNAVAILABLE"
        return label, None

    if rule_name == "neutral_low_score":
        observation = _mapping(evidence.get("neutral_low_score"))
        action = str(observation.get("would_be_action") or "").upper()
        if action not in _VALID_SHADOW_ACTIONS:
            return None, "ACTION_UNAVAILABLE"
        if _number(observation.get("scalp_score")) is None:
            return None, "SCORE_UNAVAILABLE"
        bias = str(observation.get("mtf_bias") or "").upper()
        if bias not in _KNOWN_MTF_BIASES:
            return None, "MTF_BIAS_UNAVAILABLE"
        return action, None

    if rule_name == "maturity":
        observation = _mapping(evidence.get("maturity"))
        action = str(observation.get("would_be_action") or "").upper()
        if action not in _VALID_SHADOW_ACTIONS:
            return None, "ACTION_UNAVAILABLE"
        if _number(observation.get("recovery_trigger_count")) is None:
            return None, "RECOVERY_TRIGGER_COUNT_UNAVAILABLE"
        return action, None

    if rule_name == "recovery_follow_through":
        observation = _mapping(evidence.get("recovery_follow_through"))
        if not observation:
            return None, "OBSERVATION_UNAVAILABLE"
        if observation.get("applicable") is not True:
            return None, "NOT_APPLICABLE"
        if observation.get("available") is not True:
            return None, "INSUFFICIENT_DATA"
        action = str(observation.get("would_be_action") or "").upper()
        if action not in _VALID_SHADOW_ACTIONS:
            return None, "ACTION_UNAVAILABLE"
        return action, None

    return None, "UNKNOWN_RULE"


def _empty_classification_bucket() -> dict[str, Any]:
    return {
        "positions": 0,
        "wins": 0,
        "losses": 0,
        "flat": 0,
        "net_pnl_after_fees": 0.0,
        "fees": 0.0,
    }


def _build_classification_cohort(
    rows: list[Mapping[str, Any]],
    *,
    rule_name: str,
    trade_mode: str,
    sample_target: int,
) -> dict[str, Any]:
    if trade_mode != "SCALP":
        return {
            "applicable": False,
            "sample_target": None,
            "completed": 0,
            "remaining": None,
            "valid_unique_closed_positions": 0,
            "not_applicable_positions": len(rows),
            "excluded_positions": len(rows),
            "exclusion_reasons": {"MODE_NOT_APPLICABLE": len(rows)} if rows else {},
            "by_classification": {},
            "samples": [],
        }

    exclusions: dict[str, int] = {}
    seen_position_ids: set[str] = set()
    valid_rows: list[dict[str, Any]] = []

    def exclude(reason: str) -> None:
        exclusions[reason] = exclusions.get(reason, 0) + 1

    ordered_rows = sorted(
        rows,
        key=lambda row: (
            str(row.get("closed_at_utc") or ""),
            str(row.get("position_id") or ""),
        ),
    )
    for row in ordered_rows:
        position_id = str(row.get("position_id") or "").strip()
        if not position_id:
            exclude("MISSING_POSITION_ID")
            continue
        if position_id in seen_position_ids:
            exclude("DUPLICATE_POSITION_ID")
            continue
        seen_position_ids.add(position_id)

        status = str(row.get("status") or "CLOSED").upper()
        if status != "CLOSED":
            exclude("POSITION_NOT_CLOSED")
            continue

        label, reason = _classification_label(row, rule_name)
        if reason:
            exclude(reason)
            continue

        net_pnl = _number(row.get("net_pnl"))
        if net_pnl is None:
            exclude("NET_PNL_UNAVAILABLE")
            continue
        fees = _number(row.get("fees"))
        if fees is None:
            exclude("FEES_UNAVAILABLE")
            continue

        valid_rows.append({
            "venue": str(row.get("venue") or "UNKNOWN").upper(),
            "trade_mode": trade_mode,
            "position_id": position_id,
            "capture_id": row.get("capture_id"),
            "symbol": str(row.get("symbol") or "UNKNOWN").upper(),
            "classification": label,
            "net_pnl_after_fees": round(net_pnl, 8),
            "fees": round(fees, 8),
            "closed_at_utc": row.get("closed_at_utc"),
            "close_reason": str(row.get("close_reason") or "UNKNOWN").upper(),
            "evidence_source": _mapping(row.get("classification_evidence")).get(
                "adaptive_evidence_source", "OUTCOME_EMBEDDED_OR_ENTRY_CAPTURE"
            ),
        })

    counted_rows = valid_rows[:sample_target]
    by_classification: dict[str, dict[str, Any]] = {}
    for sample in counted_rows:
        label = str(sample["classification"])
        bucket = by_classification.setdefault(label, _empty_classification_bucket())
        bucket["positions"] += 1
        bucket["net_pnl_after_fees"] += sample["net_pnl_after_fees"]
        bucket["fees"] += sample["fees"]
        if sample["net_pnl_after_fees"] > 0:
            bucket["wins"] += 1
        elif sample["net_pnl_after_fees"] < 0:
            bucket["losses"] += 1
        else:
            bucket["flat"] += 1

    for bucket in by_classification.values():
        bucket["net_pnl_after_fees"] = round(bucket["net_pnl_after_fees"], 8)
        bucket["fees"] = round(bucket["fees"], 8)

    valid_count = len(valid_rows)
    return {
        "applicable": True,
        "sample_target": sample_target,
        "completed": min(valid_count, sample_target),
        "remaining": max(0, sample_target - valid_count),
        "valid_unique_closed_positions": valid_count,
        "additional_valid_positions_beyond_target": max(0, valid_count - sample_target),
        "excluded_positions": sum(exclusions.values()),
        "exclusion_reasons": dict(sorted(exclusions.items())),
        "by_classification": by_classification,
        "samples": counted_rows,
    }


def build_classification_shadow_report(
    venue: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    sample_target: int = 50,
) -> dict[str, Any]:
    """Join four Scalp-only shadow classifications to unique closed Paper outcomes."""
    if sample_target < 1:
        raise ValueError("CLASSIFICATION_SHADOW_SAMPLE_TARGET_MUST_BE_POSITIVE")
    row_list = [dict(row) for row in rows if isinstance(row, Mapping)]
    modes = {"SCALP", "SWING"}
    modes.update(str(row.get("trade_mode") or "UNKNOWN").upper() for row in row_list)
    rules = {
        "adaptive_scalp": "Adaptive Scalp regime/confirmation class",
        "neutral_low_score": "SCALP score 65–69 with neutral MTF bias versus the other observed Scalp scores",
        "maturity": "Recovery trigger count >= 3 versus fewer than 3",
        "recovery_follow_through": "Two-closed-candle recovery follow-through label",
    }
    report_rules: dict[str, Any] = {}
    for rule_name, description in rules.items():
        cohorts = {
            mode: _build_classification_cohort(
                [row for row in row_list if str(row.get("trade_mode") or "UNKNOWN").upper() == mode],
                rule_name=rule_name,
                trade_mode=mode,
                sample_target=sample_target,
            )
            for mode in sorted(modes)
        }
        report_rules[rule_name] = {
            "description": description,
            "scope": "SCALP_ONLY",
            "by_trade_mode": cohorts,
        }

    return {
        "schema_version": 1,
        "venue": str(venue or "UNKNOWN").upper(),
        "sample_target_per_rule_and_trade_mode": sample_target,
        "accounting": (
            "PAPER_OUTCOME.realized_pnl is already net of recorded fees; "
            "net_pnl_after_fees uses that value without subtracting fees a second time."
        ),
        "rules": report_rules,
        "interpretation": (
            "These are descriptive labels attached to positions opened by the existing Paper authority. "
            "A WOULD_BLOCK outcome is the actual Paper P&L for that executed position, not proof of "
            "the counterfactual result had the entry been blocked."
        ),
    }


def _joined_row(
    venue: str,
    outcome: Mapping[str, Any],
    capture: Mapping[str, Any] | None,
) -> dict[str, Any]:
    # An exact capture remains the strongest source. When it is absent, the
    # closed outcome may still contain a frozen copy of entry-time fields.
    # Keep the provenance explicit rather than treating that fallback as a
    # recovered ENTRY_V2_CAPTURE row.
    capture = _mapping(capture)
    candidate, legacy, scenario, scenario_risk = _capture_parts(capture)
    outcome_v2 = _mapping(outcome.get("entry_v2"))
    entry_chain = _mapping(outcome.get("entry_decision_chain"))
    chain_v2 = _mapping(entry_chain.get("entry_v2"))
    chain_legacy = _mapping(entry_chain.get("legacy"))
    capture_v2 = _mapping(capture.get("v2_decision"))
    outcome_forensics = _mapping(outcome.get("entry_forensics"))
    outcome_regime = _mapping(outcome.get("regime"))
    outcome_strategy = _mapping(outcome.get("strategy"))
    chain_brain = _mapping(entry_chain.get("brain_authority"))
    chain_final = _mapping(entry_chain.get("final"))

    mode = str(
        outcome.get("trade_mode")
        or candidate.get("trade_mode")
        or scenario.get("trade_mode")
        or legacy.get("trade_mode")
        or entry_chain.get("trade_mode")
        or "UNKNOWN"
    ).upper()
    entry = _price(
        outcome.get("entry_price")
        or candidate.get("entry_price")
        or legacy.get("price")
    )
    if entry is None:
        entry = _price(scenario_risk.get("entry_price"))

    stop_source = str(
        _mapping(outcome.get("entry_forensics")).get("stop_distance_source") or ""
    ).upper()
    if stop_source == "ENTRY_METADATA":
        stop = _price(outcome.get("entry_stop_loss"))
    else:
        stop = _price(candidate.get("stop_loss"))
        if stop is None:
            stop = _price(outcome.get("entry_stop_loss"))
    if stop is None:
        stop = _price(scenario_risk.get("atr_stop_loss") or outcome.get("stop_loss"))
    if stop is None:
        # The normalized outcome persists the entry-time stop distance even
        # when its absolute stop price is unavailable.
        stop_percent = _number(outcome_forensics.get("stop_distance_percent"))
        entry_for_stop = _price(entry)
        if stop_percent is not None and stop_percent > 0 and entry_for_stop is not None:
            stop = entry_for_stop * (1.0 - stop_percent / 100.0)

    target = _price(
        scenario_risk.get("target_price")
        or outcome_v2.get("target_price")
        or candidate.get("target_price")
    )
    economics = _mapping(
        capture.get("entry_economics") or outcome.get("entry_economics")
    )
    risk = _mapping(scenario_risk)
    strategy = outcome_strategy
    atr = _first_number(
        legacy.get("atr"),
        strategy.get("atr"),
        candidate.get("atr"),
        outcome_forensics.get("atr"),
    )
    quantity = _first_number(outcome.get("quantity"))
    gross_pnl = _first_number(outcome.get("gross_pnl"))
    net_pnl = _first_number(outcome.get("realized_pnl"))
    fees = _first_number(outcome.get("fees"))
    exit_protection = _mapping(outcome.get("exit_protection"))
    protection_flag = exit_protection.get("paper_profit_protection")
    protection_triggered = (
        protection_flag if isinstance(protection_flag, bool) else None
    )
    protection_detail = _mapping(
        exit_protection.get("paper_profit_protection_detail")
    )
    shadow_trial = _mapping(exit_protection.get("net_floor_shadow_trial"))
    shadow_status = str(shadow_trial.get("status") or "UNKNOWN").upper()
    shadow_triggered_value = shadow_trial.get("triggered")
    shadow_triggered = (
        shadow_triggered_value if isinstance(shadow_triggered_value, bool) else None
    )
    shadow_net_pnl = _first_number(
        shadow_trial.get("net_pnl_estimate_after_fees")
    )
    shadow_exit_price = _price(shadow_trial.get("exit_price"))
    shadow_delta_vs_actual = (
        shadow_net_pnl - net_pnl
        if shadow_net_pnl is not None and net_pnl is not None
        and shadow_triggered is True
        else None
    )
    entry_v2_approved = capture_v2.get(
        "approved",
        outcome_v2.get("approved", chain_v2.get("approved")),
    )
    if entry_v2_approved is not None:
        entry_v2_approved = bool(entry_v2_approved)

    score = _first_number(
        candidate.get("score"),
        legacy.get("score"),
        legacy.get("scalp_score") if mode == "SCALP" else None,
        legacy.get("swing_score") if mode == "SWING" else None,
        strategy.get("score"),
        strategy.get("scalp_score") if mode == "SCALP" else None,
        strategy.get("swing_score") if mode == "SWING" else None,
        chain_legacy.get("score"),
    )
    expected_rr = _first_number(
        economics.get("reward_risk"),
        risk.get("reward_risk"),
        outcome_v2.get("reward_risk"),
    )
    expected_rr_source = (
        "ENTRY_ECONOMICS"
        if _number(economics.get("reward_risk")) is not None
        else "ENTRY_SCENARIO_RISK"
        if _number(risk.get("reward_risk")) is not None
        else "ENTRY_V2_OUTCOME"
        if _number(outcome_v2.get("reward_risk")) is not None
        else "UNAVAILABLE"
    )
    entry_price = entry or 0.0
    stop_distance = (
        entry_price - stop
        if entry is not None and stop is not None and stop < entry_price
        else None
    )
    risk_percent = _first_number(economics.get("risk_percent"))
    if risk_percent is None and stop_distance is not None and entry_price > 0:
        risk_percent = stop_distance / entry_price * 100.0
    stop_atr_multiple = (
        stop_distance / atr
        if stop_distance is not None and atr is not None and atr > 0
        else None
    )
    planned_net_reward_percent = _first_number(economics.get("net_reward_percent"))
    expected_net_rr = (
        planned_net_reward_percent / risk_percent
        if planned_net_reward_percent is not None
        and risk_percent is not None
        and risk_percent > 0
        else None
    )
    quote_notional = entry_price * quantity if quantity is not None else None
    fee_percent = (
        fees / quote_notional * 100.0
        if fees is not None and quote_notional is not None and quote_notional > 0
        else None
    )
    risk_notional = (
        stop_distance * quantity
        if stop_distance is not None and quantity is not None
        and stop_distance > 0 and quantity > 0
        else None
    )
    realized_r = (
        net_pnl / risk_notional
        if net_pnl is not None and risk_notional is not None
        else None
    )
    fee_r_multiple = (
        fees / risk_notional
        if fees is not None and risk_notional is not None
        else None
    )

    highest = _price(outcome.get("highest_price"))
    max_profit_percent = _number(outcome.get("max_profit_percent"))
    if highest is not None and entry is not None and quantity is not None:
        gross_mfe = max(0.0, highest - entry) * quantity
        net_mfe = gross_mfe - (fees or 0.0)
        mfe_source = "HIGHEST_PRICE_MINUS_RECORDED_FEES"
    elif max_profit_percent is not None and quote_notional is not None:
        gross_mfe = quote_notional * max(0.0, max_profit_percent) / 100.0
        net_mfe = gross_mfe - (fees or 0.0)
        mfe_source = "MAX_PROFIT_PERCENT_MINUS_RECORDED_FEES"
    else:
        gross_mfe = None
        net_mfe = None
        mfe_source = "UNAVAILABLE"

    target_reached = (
        highest >= target
        if highest is not None and target is not None
        else None
    )
    close_reason = str(outcome.get("close_reason") or "UNKNOWN").upper()
    symbol = str(outcome.get("symbol") or candidate.get("symbol") or capture.get("symbol") or "UNKNOWN").upper()
    raw_regime = (
        capture.get("market_regime")
        or candidate.get("market_regime")
        or outcome_regime.get("market")
        or _mapping(scenario.get("market")).get("regime")
        or strategy.get("market_regime")
    )
    regime_source = (
        "ENTRY_CAPTURE"
        if capture.get("market_regime") or candidate.get("market_regime")
        else "OUTCOME_REGIME"
        if outcome_regime.get("market")
        else "ENTRY_SCENARIO"
        if _mapping(scenario.get("market")).get("regime")
        else "STRATEGY_SNAPSHOT"
        if strategy.get("market_regime")
        else "UNKNOWN"
    )
    market_regime = str(raw_regime or "UNKNOWN").upper()
    symbol_regime = str(
        outcome_regime.get("symbol")
        or strategy.get("symbol_regime")
        or _mapping(scenario.get("market")).get("symbol_regime")
        or "UNKNOWN"
    ).upper()
    mtf_bias = str(
        outcome_forensics.get("mtf_bias")
        or strategy.get("mtf_bias")
        or outcome_regime.get("mtf_bias")
        or "UNKNOWN"
    ).upper()
    mtf_net = _first_number(
        outcome_forensics.get("mtf_net"),
        strategy.get("mtf_net"),
        outcome_regime.get("mtf_net"),
    )
    rsi5m = _first_number(
        legacy.get("rsi5m"),
        strategy.get("rsi5m"),
        candidate.get("rsi5m"),
        outcome_forensics.get("rsi5m"),
    )
    volume_ratio_5m = _first_number(
        legacy.get("volume_ratio_5m"),
        strategy.get("volume_ratio_5m"),
        candidate.get("volume_ratio_5m"),
        outcome_forensics.get("volume_ratio_5m"),
    )

    # Preserve the exact entry-time 5m candle label and per-frame context.
    # Missing frame data stays UNKNOWN; it is never inferred from aggregate MTF.
    entry_pattern_sources = (legacy, strategy, candidate, outcome_forensics)
    entry_pattern = next(
        (
            str(source.get("pattern")).strip().upper()
            for source in entry_pattern_sources
            if isinstance(source.get("pattern"), str) and source.get("pattern").strip()
        ),
        "UNKNOWN",
    )
    entry_pattern_confirmed = next(
        (
            source.get("pattern_confirmed")
            for source in entry_pattern_sources
            if isinstance(source.get("pattern_confirmed"), bool)
        ),
        None,
    )
    confirmation_label = (
        "CONFIRMED"
        if entry_pattern_confirmed is True
        else "UNCONFIRMED"
        if entry_pattern_confirmed is False
        else "CONFIRMATION_UNKNOWN"
    )
    entry_pattern_group = (
        f"{entry_pattern}_{confirmation_label}"
        if entry_pattern != "UNKNOWN"
        else "UNKNOWN"
    )

    mtf_bias_sources = tuple(
        _mapping(source.get("mtf_timeframe_bias"))
        for source in (legacy, strategy, candidate, outcome_forensics)
        if isinstance(source.get("mtf_timeframe_bias"), Mapping)
    )
    mtf_pattern_sources = tuple(
        _mapping(source.get("mtf_patterns"))
        for source in (legacy, strategy, candidate, outcome_forensics)
        if isinstance(source.get("mtf_patterns"), Mapping)
    )
    mtf_timeframe_bias: dict[str, str] = {}
    mtf_patterns: dict[str, list[str]] = {}
    mtf_pattern_tags_available: dict[str, bool] = {}
    for timeframe in _ENTRY_TIMEFRAMES:
        raw_bias = next(
            (
                source.get(timeframe)
                for source in mtf_bias_sources
                if source.get(timeframe) not in (None, "")
            ),
            None,
        )
        normalized_bias = str(raw_bias or "").strip().upper()
        mtf_timeframe_bias[timeframe] = (
            normalized_bias if normalized_bias in _KNOWN_MTF_BIASES else "UNKNOWN"
        )

        pattern_source_found = any(
            isinstance(source.get(timeframe), (list, tuple))
            for source in mtf_pattern_sources
        )
        raw_patterns = next(
            (
                source.get(timeframe)
                for source in mtf_pattern_sources
                if isinstance(source.get(timeframe), (list, tuple))
            ),
            (),
        )
        mtf_pattern_tags_available[timeframe] = pattern_source_found
        mtf_patterns[timeframe] = sorted({
            str(pattern).strip().upper()
            for pattern in (raw_patterns or ())
            if isinstance(pattern, str) and pattern.strip()
        })

    setup_type = str(
        capture_v2.get("setup_type")
        or scenario.get("setup_type")
        or outcome_v2.get("setup_type")
        or chain_v2.get("setup_type")
        or "UNKNOWN"
    ).upper()

    mtf_net_band = (
        "UNKNOWN" if mtf_net is None else
        "BELOW_-20" if mtf_net <= -20 else
        "-20_TO_-10" if mtf_net < -10 else
        "-10_TO_0" if mtf_net < 0 else
        "0_TO_10" if mtf_net < 10 else
        "10_TO_20" if mtf_net < 20 else
        "20_PLUS"
    )
    volume_band = (
        "UNKNOWN" if volume_ratio_5m is None else
        "BELOW_1_0" if volume_ratio_5m < 1.0 else
        "1_00_TO_1_49" if volume_ratio_5m < 1.5 else
        "1_50_TO_1_99" if volume_ratio_5m < 2.0 else
        "2_PLUS"
    )
    rsi5m_band = (
        "UNKNOWN" if rsi5m is None else
        "30_OR_BELOW" if rsi5m <= 30 else
        "30_TO_40" if rsi5m < 40 else
        "40_TO_49" if rsi5m < 49 else
        "49_TO_60" if rsi5m < 60 else
        "60_PLUS"
    )
    outcome_has_entry_context = any(
        value is not None and value != ""
        for value in (
            outcome.get("entry_stop_loss"),
            outcome.get("signal_entry_price"),
            outcome_v2.get("decision"),
            outcome_v2.get("approved"),
            outcome_v2.get("failed_gate"),
            outcome_v2.get("reward_risk"),
            outcome_v2.get("target_price"),
            economics.get("reward_risk"),
            economics.get("risk_percent"),
            economics.get("net_reward_percent"),
            strategy.get("score"),
            strategy.get("scalp_score"),
            strategy.get("swing_score"),
            strategy.get("rsi5m"),
            strategy.get("volume_ratio_5m"),
            outcome_forensics.get("mtf_bias"),
            outcome_forensics.get("mtf_net"),
            outcome_regime.get("market"),
            chain_legacy.get("score"),
            chain_legacy.get("signal"),
            chain_brain.get("allowed"),
            chain_brain.get("reason"),
            chain_final.get("failed_gate"),
        )
    )
    capture_matched = bool(capture)
    decision_evidence_source = (
        "ENTRY_CAPTURE"
        if capture_matched
        else "OUTCOME_EMBEDDED_ENTRY_CONTEXT"
        if outcome_has_entry_context
        else "OUTCOME_ONLY"
    )
    score_band = (
        "UNKNOWN" if score is None else
        "BELOW_65" if score < 65 else
        "65_69" if score < 70 else
        "70_74" if score < 75 else
        "75_79" if score < 80 else
        "80_84" if score < 85 else
        "85_89" if score < 90 else
        "90_PLUS"
    )
    peak_gain_band = _peak_gain_band(max_profit_percent)
    classification_evidence = _classification_snapshots(
        capture,
        outcome,
        legacy=legacy,
        strategy=strategy,
        scenario=scenario,
        trade_mode=mode,
    )

    return {
        "venue": str(venue).upper(),
        "position_id": str(outcome.get("position_id") or "").strip(),
        "opened_at_utc": outcome.get("opened_at_utc"),
        "capture_id": str(capture.get("capture_id") or _capture_id_from_outcome(outcome) or "").strip() or None,
        "status": str(outcome.get("status") or "CLOSED").upper(),
        "closed_at_utc": outcome.get("closed_at_utc"),
        "capture_matched": capture_matched,
        "decision_evidence_source": decision_evidence_source,
        "entry_context_available": bool(capture_matched or outcome_has_entry_context),
        "entry_context_source": (
            "ENTRY_CAPTURE"
            if capture_matched
            else "OUTCOME_EMBEDDED_CONTEXT"
            if outcome_has_entry_context
            else "NO_ENTRY_CONTEXT"
        ),
        "symbol": symbol,
        "trade_mode": mode,
        "score": score,
        "score_band": score_band,
        "market_regime_source": regime_source,
        "entry_price": entry,
        "entry_stop_loss": stop,
        "target_price": target,
        "close_reason": close_reason,
        "gross_pnl": gross_pnl,
        "net_pnl": net_pnl,
        "fees": fees,
        "classification_evidence": classification_evidence,
        "fee_percent_of_entry_notional": fee_percent,
        "expected_rr": expected_rr,
        "expected_rr_source": expected_rr_source,
        "expected_net_rr_after_fees": expected_net_rr,
        "planned_risk_percent": risk_percent,
        "planned_net_reward_percent": planned_net_reward_percent,
        "stop_atr_multiple": stop_atr_multiple,
        "realized_r_multiple_net": realized_r,
        "fees_as_r_multiple": fee_r_multiple,
        "highest_price": highest,
        "max_profit_percent": max_profit_percent,
        "net_mfe": net_mfe,
        "mfe_source": mfe_source,
        "peak_gain_percent": max_profit_percent,
        "peak_gain_band": peak_gain_band,
        "paper_profit_protection_triggered": protection_triggered,
        "paper_profit_protection_detail": (
            {
                "current_gain_percent": _number(protection_detail.get("current_gain_percent")),
                "peak_gain_percent": _number(protection_detail.get("peak_gain_percent")),
                "retrace_percent": _number(protection_detail.get("retrace_percent")),
                "min_gain_percent": _number(protection_detail.get("min_gain_percent")),
                "min_retrace_percent": _number(protection_detail.get("min_retrace_percent")),
            }
            if protection_detail else None
        ),
        "profit_protection_shadow_status": shadow_status,
        "profit_protection_shadow_triggered": shadow_triggered,
        "profit_protection_shadow_net_pnl_after_fees": shadow_net_pnl,
        "profit_protection_shadow_delta_vs_actual": shadow_delta_vs_actual,
        "profit_protection_shadow_exit_price": shadow_exit_price,
        "profit_protection_shadow_detail": (
            {
                "current_gain_percent": _number(shadow_trial.get("current_gain_percent")),
                "peak_gain_percent": _number(shadow_trial.get("peak_gain_percent")),
                "retrace_percent": _number(shadow_trial.get("retrace_percent")),
                "gross_pnl_estimate": _number(shadow_trial.get("gross_pnl_estimate")),
                "entry_fee_paid": _number(shadow_trial.get("entry_fee_paid")),
                "estimated_exit_fee": _number(shadow_trial.get("estimated_exit_fee")),
                "net_pnl_estimate_after_fees": shadow_net_pnl,
            }
            if shadow_trial else None
        ),
        "target_reached": target_reached,
        "entry_v2_approved_shadow": entry_v2_approved,
        "entry_v2_decision_shadow": str(
            capture_v2.get("decision")
            or outcome_v2.get("decision")
            or chain_v2.get("decision")
            or "UNAVAILABLE"
        ).upper(),
        "entry_v2_failed_gate_shadow": str(
            capture_v2.get("failed_gate")
            or outcome_v2.get("failed_gate")
            or chain_v2.get("failed_gate")
            or "NONE"
        ).upper(),
        "setup_type": setup_type,
        "entry_pattern": entry_pattern,
        "entry_pattern_confirmed": entry_pattern_confirmed,
        "entry_pattern_group": entry_pattern_group,
        "mtf_timeframe_bias": mtf_timeframe_bias,
        "mtf_patterns": mtf_patterns,
        "mtf_pattern_tags_available": mtf_pattern_tags_available,
        "market_regime": market_regime,
        "symbol_regime": symbol_regime,
        "mtf_bias": mtf_bias,
        "mtf_net": mtf_net,
        "mtf_net_band": mtf_net_band,
        "rsi5m": rsi5m,
        "rsi5m_band": rsi5m_band,
        "volume_ratio_5m": volume_ratio_5m,
        "volume_band": volume_band,
        "atr_percent_of_entry": _first_number(
            _mapping(outcome.get("entry_forensics")).get("atr_percent_of_entry"),
            (atr / entry * 100.0) if atr is not None and entry is not None and entry > 0 else None,
        ),
    }


def _aggregate(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    wins = [row for row in rows if (_number(row.get("net_pnl")) or 0.0) > 0]
    losses = [row for row in rows if (_number(row.get("net_pnl")) or 0.0) < 0]
    flats = len(rows) - len(wins) - len(losses)
    net_values = [_number(row.get("net_pnl")) for row in rows]
    gross_values = [_number(row.get("gross_pnl")) for row in rows]
    fee_values = [_number(row.get("fees")) for row in rows]
    positive_sum = sum(value or 0.0 for value in net_values if value is not None and value > 0)
    negative_sum = abs(sum(value or 0.0 for value in net_values if value is not None and value < 0))
    valid_rr = [_number(row.get("expected_rr")) for row in rows]
    valid_net_rr = [_number(row.get("expected_net_rr_after_fees")) for row in rows]
    paired_rr_rows = [
        row for row in rows
        if _number(row.get("expected_rr")) is not None
        and _number(row.get("expected_net_rr_after_fees")) is not None
    ]
    paired_gross_rr = [_number(row.get("expected_rr")) for row in paired_rr_rows]
    paired_net_rr = [
        _number(row.get("expected_net_rr_after_fees")) for row in paired_rr_rows
    ]
    valid_realized_r = [_number(row.get("realized_r_multiple_net")) for row in rows]
    valid_fee_r = [_number(row.get("fees_as_r_multiple")) for row in rows]
    valid_stop_atr = [_number(row.get("stop_atr_multiple")) for row in rows]
    valid_mfe = [_number(row.get("net_mfe")) for row in rows]
    losing_rows = [row for row in rows if (_number(row.get("net_pnl")) or 0.0) < 0]
    losing_with_positive_mfe = [
        row for row in losing_rows
        if _number(row.get("net_mfe")) is not None and float(row["net_mfe"]) > 0
    ]
    target_rows = [row for row in rows if row.get("target_reached") is not None]
    target_hits = [row for row in target_rows if row.get("target_reached") is True]
    protection_rows = [
        row for row in rows
        if isinstance(row.get("paper_profit_protection_triggered"), bool)
    ]
    protection_triggered_rows = [
        row for row in protection_rows
        if row.get("paper_profit_protection_triggered") is True
    ]
    peak_gain_values = [_number(row.get("peak_gain_percent")) for row in rows]
    shadow_observed_rows = [
        row for row in rows
        if str(row.get("profit_protection_shadow_status") or "UNKNOWN").upper()
        in {"OBSERVING", "TRIGGERED"}
    ]
    shadow_triggered_rows = [
        row for row in rows
        if str(row.get("profit_protection_shadow_status") or "UNKNOWN").upper()
        == "TRIGGERED"
    ]
    shadow_estimates = [
        _number(row.get("profit_protection_shadow_net_pnl_after_fees"))
        for row in shadow_triggered_rows
    ]
    shadow_actuals = [_number(row.get("net_pnl")) for row in shadow_triggered_rows]
    shadow_deltas = [
        _number(row.get("profit_protection_shadow_delta_vs_actual"))
        for row in shadow_triggered_rows
    ]
    shadow_skipped_partial = sum(
        str(row.get("profit_protection_shadow_status") or "").upper()
        == "SKIPPED_PARTIAL_EXIT"
        for row in rows
    )

    def mean(values: list[float | None]) -> float | None:
        clean = [value for value in values if value is not None and isfinite(value)]
        return round(sum(clean) / len(clean), 4) if clean else None

    return {
        "closed_trades": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "flat": flats,
        "win_rate_percent": round(len(wins) / len(rows) * 100.0, 2) if rows else None,
        "net_pnl_after_fees": round(sum(value or 0.0 for value in net_values), 6),
        "gross_pnl": round(sum(value or 0.0 for value in gross_values), 6),
        "fees": round(sum(value or 0.0 for value in fee_values), 6),
        "profit_factor_net": round(positive_sum / negative_sum, 4) if negative_sum else (None if not positive_sum else "INF"),
        "average_win_net": mean([_number(row.get("net_pnl")) for row in wins]),
        "average_loss_net": mean([_number(row.get("net_pnl")) for row in losses]),
        "average_expected_rr": mean(valid_rr),
        "expected_rr_sample_count": sum(value is not None for value in valid_rr),
        "average_expected_net_rr_after_fees": mean(valid_net_rr),
        "expected_net_rr_sample_count": sum(value is not None for value in valid_net_rr),
        "paired_expected_rr_sample_count": len(paired_rr_rows),
        "paired_average_expected_rr": mean(paired_gross_rr),
        "paired_average_expected_net_rr_after_fees": mean(paired_net_rr),
        "average_realized_r_multiple_net": mean(valid_realized_r),
        "average_fees_as_r_multiple": mean(valid_fee_r),
        "fees_as_r_sample_count": sum(value is not None for value in valid_fee_r),
        "average_stop_atr_multiple": mean(valid_stop_atr),
        "average_fee_percent_of_entry_notional": mean([
            _number(row.get("fee_percent_of_entry_notional")) for row in rows
        ]),
        "target_observed_trades": len(target_rows),
        "target_reached": len(target_hits),
        "target_reached_percent_of_observed": (
            round(len(target_hits) / len(target_rows) * 100.0, 2) if target_rows else None
        ),
        "losers_with_positive_net_favorable_excursion": len(losing_with_positive_mfe),
        "losers_with_positive_net_favorable_excursion_percent": (
            round(len(losing_with_positive_mfe) / len(losing_rows) * 100.0, 2)
            if losing_rows else None
        ),
        "losers_without_observed_positive_net_excursion": (
            len(losing_rows) - len(losing_with_positive_mfe)
        ),
        "average_net_favorable_excursion_usd": mean(valid_mfe),
        "peak_gain_percent_observed_trades": sum(value is not None for value in peak_gain_values),
        "average_peak_gain_percent": mean(peak_gain_values),
        "paper_profit_protection_observed_trades": len(protection_rows),
        "paper_profit_protection_triggered_trades": len(protection_triggered_rows),
        "paper_profit_protection_trigger_rate_percent": (
            round(len(protection_triggered_rows) / len(protection_rows) * 100.0, 2)
            if protection_rows else None
        ),
        "net_floor_shadow_observed_trades": len(shadow_observed_rows),
        "net_floor_shadow_triggered_trades": len(shadow_triggered_rows),
        "net_floor_shadow_trigger_rate_percent": (
            round(len(shadow_triggered_rows) / len(shadow_observed_rows) * 100.0, 2)
            if shadow_observed_rows else None
        ),
        "net_floor_shadow_skipped_partial_exit_trades": shadow_skipped_partial,
        "net_floor_shadow_estimated_net_pnl_on_triggered_trades": round(
            sum(value or 0.0 for value in shadow_estimates), 6
        ),
        "actual_net_pnl_on_shadow_triggered_trades": round(
            sum(value or 0.0 for value in shadow_actuals), 6
        ),
        "net_floor_shadow_delta_vs_actual_on_triggered_trades": round(
            sum(value or 0.0 for value in shadow_deltas), 6
        ),
        "average_net_floor_shadow_delta_vs_actual": mean(shadow_deltas),
    }


def _deployment_entry_cohort(
    rows: list[Mapping[str, Any]],
    deployment_cutoff_utc: str | None,
    comparison_window_end_utc: str | None,
) -> dict[str, Any]:
    """Compare closed Paper outcomes by actual position-open time."""
    cutoff = _parse_utc_timestamp(deployment_cutoff_utc)
    if cutoff is None:
        return {
            "available": False,
            "reason": "VALID_DEPLOYMENT_CUTOFF_UTC_REQUIRED",
            "entry_timestamp_field": "opened_at_utc",
        }

    before: list[Mapping[str, Any]] = []
    after: list[Mapping[str, Any]] = []
    missing_timestamps = 0
    invalid_timestamps = 0
    parsed_by_row: list[tuple[Mapping[str, Any], datetime]] = []
    for row in rows:
        raw_timestamp = row.get("opened_at_utc")
        opened_at = _parse_utc_timestamp(raw_timestamp)
        if opened_at is None:
            if raw_timestamp in (None, ""):
                missing_timestamps += 1
            else:
                invalid_timestamps += 1
            continue
        parsed_by_row.append((row, opened_at))
        if opened_at >= cutoff:
            after.append(row)
        else:
            before.append(row)

    timed_count = len(parsed_by_row)
    comparison_end = _parse_utc_timestamp(comparison_window_end_utc)
    matched_window: dict[str, Any]
    if comparison_end is None:
        matched_window = {
            "available": False,
            "reason": "VALID_COMPARISON_WINDOW_END_UTC_REQUIRED",
        }
    elif comparison_end <= cutoff:
        matched_window = {
            "available": False,
            "reason": "COMPARISON_WINDOW_END_MUST_FOLLOW_DEPLOYMENT",
        }
    else:
        elapsed_to_report_end = comparison_end - cutoff
        window_duration = min(elapsed_to_report_end, timedelta(hours=48))
        matched_start = cutoff - window_duration
        matched_end = cutoff + window_duration
        matched_before: list[Mapping[str, Any]] = []
        matched_after: list[Mapping[str, Any]] = []
        for row, opened_at in parsed_by_row:
            if matched_start <= opened_at < cutoff:
                matched_before.append(row)
            elif cutoff <= opened_at <= matched_end:
                matched_after.append(row)

        pre_by_mode = _group(matched_before, "trade_mode")
        post_by_mode = _group(matched_after, "trade_mode")
        modes = sorted(set(pre_by_mode) | set(post_by_mode))
        matched_window = {
            "available": True,
            "comparison_method": "EQUAL_ELAPSED_ENTRY_TIME_WINDOWS_CAPPED_AT_48_HOURS",
            "window_cap_hours": 48.0,
            "duration_hours": round(window_duration.total_seconds() / 3600.0, 4),
            "pre_deployment_start_utc": matched_start.isoformat(),
            "deployment_cutoff_utc": cutoff.isoformat(),
            "post_deployment_end_utc": matched_end.isoformat(),
            "pre_deployment": _aggregate(matched_before),
            "post_deployment": _aggregate(matched_after),
            "by_trade_mode": {
                mode: {
                    "pre_deployment": pre_by_mode.get(mode, _aggregate([])),
                    "post_deployment": post_by_mode.get(mode, _aggregate([])),
                }
                for mode in modes
            },
            "valid_timestamp_outcomes_outside_matched_window": (
                timed_count - len(matched_before) - len(matched_after)
            ),
            "post_deployment_elapsed_hours_available": round(
                elapsed_to_report_end.total_seconds() / 3600.0, 4
            ),
        }

    return {
        "available": True,
        "deployment_cutoff_utc": cutoff.isoformat(),
        "entry_timestamp_field": "opened_at_utc",
        "cohort_boundary": "opened_at_utc >= deployment_cutoff_utc is POST_DEPLOYMENT",
        "timestamp_coverage": {
            "outcomes_with_valid_entry_timestamp": timed_count,
            "outcomes_missing_entry_timestamp": missing_timestamps,
            "outcomes_with_invalid_or_ambiguous_entry_timestamp": invalid_timestamps,
            "timestamp_coverage_percent": (
                round(timed_count / len(rows) * 100.0, 2) if rows else None
            ),
        },
        "pre_deployment": _aggregate(before),
        "post_deployment": _aggregate(after),
        "matched_elapsed_window": matched_window,
    }


def _group(rows: list[Mapping[str, Any]], key: str) -> dict[str, Any]:
    buckets: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        value = row.get(key)
        label = "UNKNOWN" if value is None or value == "" else str(value).upper()
        buckets[label].append(row)
    return {
        label: _aggregate(buckets[label])
        for label in sorted(buckets)
    }


def _group_by_two_keys(
    rows: list[Mapping[str, Any]],
    first_key: str,
    second_key: str,
) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, list[Mapping[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for row in rows:
        first = str(row.get(first_key) or "UNKNOWN").upper()
        second_value = row.get(second_key)
        second = "UNKNOWN" if second_value is None or second_value == "" else str(second_value).upper()
        buckets[first][second].append(row)
    return {
        first: {
            second: _aggregate(buckets[first][second])
            for second in sorted(buckets[first])
        }
        for first in sorted(buckets)
    }



def _group_by_three_keys(
    rows: list[Mapping[str, Any]],
    first_key: str,
    second_key: str,
    third_key: str,
) -> dict[str, dict[str, dict[str, Any]]]:
    buckets: dict[str, dict[str, dict[str, list[Mapping[str, Any]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    for row in rows:
        first = str(row.get(first_key) or "UNKNOWN").upper()
        second = str(row.get(second_key) or "UNKNOWN").upper()
        third = str(row.get(third_key) or "UNKNOWN").upper()
        buckets[first][second][third].append(row)
    return {
        first: {
            second: {
                third: _aggregate(buckets[first][second][third])
                for third in sorted(buckets[first][second])
            }
            for second in sorted(buckets[first])
        }
        for first in sorted(buckets)
    }


def _group_by_mtf_frame_bias(
    rows: list[Mapping[str, Any]],
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    modes = sorted({
        str(row.get("trade_mode") or "UNKNOWN").upper()
        for row in rows
    })
    result: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for mode in modes:
        mode_rows = [
            row for row in rows
            if str(row.get("trade_mode") or "UNKNOWN").upper() == mode
        ]
        result[mode] = {}
        for timeframe in _ENTRY_TIMEFRAMES:
            buckets: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
            for row in mode_rows:
                frame_bias = _mapping(row.get("mtf_timeframe_bias"))
                label = str(frame_bias.get(timeframe) or "UNKNOWN").upper()
                buckets[label].append(row)
            result[mode][timeframe] = {
                label: _aggregate(buckets[label])
                for label in sorted(buckets)
            }
    return result


def _group_by_mtf_frame_pattern(
    rows: list[Mapping[str, Any]],
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """Group multi-candle tags per frame; a trade may count under several tags."""
    modes = sorted({
        str(row.get("trade_mode") or "UNKNOWN").upper()
        for row in rows
    })
    result: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for mode in modes:
        mode_rows = [
            row for row in rows
            if str(row.get("trade_mode") or "UNKNOWN").upper() == mode
        ]
        result[mode] = {}
        for timeframe in _ENTRY_TIMEFRAMES:
            buckets: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
            for row in mode_rows:
                pattern_map = _mapping(row.get("mtf_patterns"))
                patterns = pattern_map.get(timeframe)
                labels = {
                    str(pattern).strip().upper()
                    for pattern in (patterns or ())
                    if isinstance(pattern, str) and pattern.strip()
                } if isinstance(patterns, (list, tuple)) else set()
                if labels:
                    for label in labels:
                        buckets[label].append(row)
                    continue

                available_map = _mapping(row.get("mtf_pattern_tags_available"))
                missing_label = (
                    "NO_PATTERN_TAGS"
                    if available_map.get(timeframe) is True
                    else "UNKNOWN"
                )
                buckets[missing_label].append(row)

            result[mode][timeframe] = {
                label: _aggregate(buckets[label])
                for label in sorted(buckets)
            }
    return result


def _entry_structure_coverage(
    rows: list[Mapping[str, Any]],
) -> dict[str, Any]:
    def dimension(observed: int, total: int) -> dict[str, Any]:
        return {
            "observed": observed,
            "missing": total - observed,
            "observed_percent": round(observed / total * 100.0, 2) if total else None,
        }

    modes = sorted({
        str(row.get("trade_mode") or "UNKNOWN").upper()
        for row in rows
    })
    by_mode: dict[str, Any] = {}
    for mode in modes:
        mode_rows = [
            row for row in rows
            if str(row.get("trade_mode") or "UNKNOWN").upper() == mode
        ]
        total = len(mode_rows)
        by_mode[mode] = {
            "closed_trades": total,
            "setup_type": dimension(
                sum(str(row.get("setup_type") or "UNKNOWN").upper() != "UNKNOWN" for row in mode_rows),
                total,
            ),
            "entry_pattern": dimension(
                sum(str(row.get("entry_pattern") or "UNKNOWN").upper() != "UNKNOWN" for row in mode_rows),
                total,
            ),
            "entry_pattern_confirmation": dimension(
                sum(isinstance(row.get("entry_pattern_confirmed"), bool) for row in mode_rows),
                total,
            ),
            "mtf_timeframe_bias": {
                timeframe: dimension(
                    sum(
                        str(_mapping(row.get("mtf_timeframe_bias")).get(timeframe) or "UNKNOWN").upper()
                        in _KNOWN_MTF_BIASES
                        for row in mode_rows
                    ),
                    total,
                )
                for timeframe in _ENTRY_TIMEFRAMES
            },
            "mtf_frame_patterns": {
                timeframe: dimension(
                    sum(
                        _mapping(row.get("mtf_pattern_tags_available")).get(timeframe) is True
                        for row in mode_rows
                    ),
                    total,
                )
                for timeframe in _ENTRY_TIMEFRAMES
            },
        }

    return {
        "closed_trades": len(rows),
        "by_trade_mode": by_mode,
    }


def build_net_floor_sample_progress(
    venue: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    sample_target: int = 50,
) -> dict[str, Any]:
    """Count unique closed Paper positions with a measurable Net-Floor observation."""
    if sample_target < 1:
        raise ValueError("NET_FLOOR_SAMPLE_TARGET_MUST_BE_POSITIVE")
    row_list = [dict(row) for row in rows if isinstance(row, Mapping)]
    modes = {"SCALP", "SWING"}
    modes.update(str(row.get("trade_mode") or "UNKNOWN").upper() for row in row_list)
    cohorts: dict[str, Any] = {}
    for mode in sorted(modes):
        cohort_rows = [
            row for row in row_list
            if str(row.get("trade_mode") or "UNKNOWN").upper() == mode
        ]
        if mode not in {"SCALP", "SWING"}:
            cohorts[mode] = {
                "applicable": False,
                "sample_target": None,
                "completed": 0,
                "remaining": None,
                "excluded_positions": len(cohort_rows),
                "exclusion_reasons": {"UNSUPPORTED_TRADE_MODE": len(cohort_rows)} if cohort_rows else {},
                "by_status": {},
                "samples": [],
            }
            continue

        seen: set[str] = set()
        exclusions: dict[str, int] = {}
        valid: list[dict[str, Any]] = []
        status_counts: dict[str, int] = {}

        def exclude(reason: str) -> None:
            exclusions[reason] = exclusions.get(reason, 0) + 1

        for row in sorted(cohort_rows, key=lambda item: str(item.get("closed_at_utc") or "")):
            position_id = str(row.get("position_id") or "").strip()
            if not position_id:
                exclude("MISSING_POSITION_ID")
                continue
            if position_id in seen:
                exclude("DUPLICATE_POSITION_ID")
                continue
            seen.add(position_id)
            status = str(row.get("profit_protection_shadow_status") or "UNKNOWN").upper()
            if status == "SKIPPED_PARTIAL_EXIT":
                exclude("PARTIAL_EXIT_EXCLUDED")
                continue
            if status not in {"OBSERVING", "TRIGGERED"}:
                exclude("SHADOW_OBSERVATION_UNAVAILABLE")
                continue
            if str(row.get("status") or "CLOSED").upper() != "CLOSED":
                exclude("POSITION_NOT_CLOSED")
                continue
            net_pnl = _number(row.get("net_pnl"))
            fees = _number(row.get("fees"))
            if net_pnl is None:
                exclude("NET_PNL_UNAVAILABLE")
                continue
            if fees is None:
                exclude("FEES_UNAVAILABLE")
                continue
            status_counts[status] = status_counts.get(status, 0) + 1
            valid.append({
                "venue": str(venue or "UNKNOWN").upper(),
                "trade_mode": mode,
                "position_id": position_id,
                "capture_id": row.get("capture_id"),
                "symbol": str(row.get("symbol") or "UNKNOWN").upper(),
                "status": status,
                "triggered": status == "TRIGGERED",
                "net_pnl_after_fees": round(net_pnl, 8),
                "fees": round(fees, 8),
                "closed_at_utc": row.get("closed_at_utc"),
                "close_reason": str(row.get("close_reason") or "UNKNOWN").upper(),
            })
        cohorts[mode] = {
            "applicable": True,
            "sample_target": sample_target,
            "completed": min(len(valid), sample_target),
            "remaining": max(0, sample_target - len(valid)),
            "valid_unique_closed_positions": len(valid),
            "additional_valid_positions_beyond_target": max(0, len(valid) - sample_target),
            "excluded_positions": sum(exclusions.values()),
            "exclusion_reasons": dict(sorted(exclusions.items())),
            "by_status": status_counts,
            "samples": valid[:sample_target],
        }
    return {
        "schema_version": 1,
        "venue": str(venue or "UNKNOWN").upper(),
        "sample_target_per_trade_mode": sample_target,
        "cohorts": cohorts,
        "interpretation": (
            "OBSERVING and TRIGGERED are measurable Net-Floor observations on closed actual Paper positions. "
            "Partial-exit positions, missing observations and duplicate position IDs are excluded. "
            "PAPER_OUTCOME.realized_pnl is already net of recorded fees."
        ),
    }


def build_linked_entry_outcome_analysis(
    venue: str,
    outcomes: Iterable[Mapping[str, Any]],
    captures: Iterable[Mapping[str, Any]],
    *,
    deployment_cutoff_utc: str | None = None,
    comparison_window_end_utc: str | None = None,
) -> dict[str, Any]:
    """Join executed closed trades to their original entry captures, then aggregate."""
    venue_name = str(venue or "").strip().upper()
    if venue_name not in {"MAIN", "BYBIT", "OKX"}:
        raise ValueError(f"unsupported Paper venue: {venue_name or 'EMPTY'}")

    outcome_rows = [row for row in outcomes if isinstance(row, Mapping)]
    capture_rows = [row for row in captures if isinstance(row, Mapping)]
    by_id, by_position = _capture_index(capture_rows)

    # Aggregate every closed outcome. Exact capture matches and outcome-only
    # fallbacks are tracked separately so wider analysis coverage is never
    # misreported as recovered capture linkage.
    joined: list[dict[str, Any]] = []
    unmatched_outcomes: list[Mapping[str, Any]] = []
    matched_capture_ids: set[str] = set()
    matched_position_keys: set[str] = set()
    capture_matched_count = 0
    outcome_context_fallback_count = 0
    unmatched_without_entry_context_count = 0

    for outcome in outcome_rows:
        position_id = str(outcome.get("position_id") or "").strip()
        capture_id = _capture_id_from_outcome(outcome)
        capture = by_id.get(capture_id) if capture_id else None
        if capture is None and position_id:
            capture = by_position.get(position_id)
        if capture is None:
            unmatched_outcomes.append(outcome)
            row = _joined_row(venue_name, outcome, {})
            if row.get("entry_context_available"):
                outcome_context_fallback_count += 1
            else:
                unmatched_without_entry_context_count += 1
        else:
            row = _joined_row(venue_name, outcome, capture)
            capture_matched_count += 1
            matched_capture_id = str(capture.get("capture_id") or "").strip()
            if matched_capture_id:
                matched_capture_ids.add(matched_capture_id)
            if position_id:
                matched_position_keys.add(position_id)
        joined.append(row)

    decision_evidence_covered = sum(
        bool(row.get("entry_context_available")) for row in joined
    )
    unmatched_captures = len([
        capture for capture in capture_rows
        if str(capture.get("capture_id") or "").strip() not in matched_capture_ids
        and str(capture.get("position_id") or "").strip() not in matched_position_keys
    ])
    losing_positive_mfe = sorted(
        [
            row for row in joined
            if (_number(row.get("net_pnl")) or 0.0) < 0
            and _number(row.get("net_mfe")) is not None
            and float(row["net_mfe"]) > 0
        ],
        key=lambda row: float(row["net_mfe"]),
        reverse=True,
    )
    worst = sorted(
        [row for row in joined if _number(row.get("net_pnl")) is not None],
        key=lambda row: float(row["net_pnl"]),
    )[:5]
    best = sorted(
        [row for row in joined if _number(row.get("net_pnl")) is not None],
        key=lambda row: float(row["net_pnl"]),
        reverse=True,
    )[:5]

    def public_sample(row: Mapping[str, Any]) -> dict[str, Any]:
        fields = (
            "position_id", "capture_id", "opened_at_utc", "closed_at_utc", "capture_matched",
            "decision_evidence_source", "entry_context_available",
            "symbol", "trade_mode", "score", "net_pnl", "fees",
            "setup_type", "entry_pattern", "entry_pattern_confirmed",
            "entry_pattern_group", "mtf_timeframe_bias", "mtf_patterns",
            "mtf_pattern_tags_available",
            "expected_rr", "expected_net_rr_after_fees",
            "realized_r_multiple_net", "stop_atr_multiple",
            "net_mfe", "peak_gain_percent", "peak_gain_band",
            "paper_profit_protection_triggered", "paper_profit_protection_detail",
            "profit_protection_shadow_status", "profit_protection_shadow_triggered",
            "profit_protection_shadow_net_pnl_after_fees",
            "profit_protection_shadow_delta_vs_actual", "profit_protection_shadow_exit_price",
            "profit_protection_shadow_detail",
            "target_reached", "close_reason",
            "entry_v2_approved_shadow", "entry_v2_failed_gate_shadow",
            "market_regime", "market_regime_source", "symbol_regime",
            "mtf_bias", "mtf_net", "mtf_net_band",
            "rsi5m", "rsi5m_band", "volume_ratio_5m", "volume_band",
        )
        return {key: row.get(key) for key in fields}

    deployment_entry_cohort = _deployment_entry_cohort(
        joined,
        deployment_cutoff_utc,
        comparison_window_end_utc,
    )

    # Directional entry-structure cross-tabs use only positions opened after
    # the corrected multi-candle implementation was live on this venue.
    # Actual historical PnL and the other non-structure aggregates remain intact.
    structure_cutoff_raw = _MULTI_CANDLE_CORRECTED_DEPLOYMENT_CUTOFFS_UTC[venue_name]
    structure_cutoff = _parse_utc_timestamp(structure_cutoff_raw)
    clean_entry_structure_rows: list[Mapping[str, Any]] = []
    pre_fix_structure_excluded = 0
    missing_structure_entry_time = 0
    invalid_structure_entry_time = 0
    for row in joined:
        raw_opened_at = row.get("opened_at_utc")
        opened_at = _parse_utc_timestamp(raw_opened_at)
        if opened_at is None:
            if raw_opened_at in (None, ""):
                missing_structure_entry_time += 1
            else:
                invalid_structure_entry_time += 1
            continue
        if opened_at >= structure_cutoff:
            clean_entry_structure_rows.append(row)
        else:
            pre_fix_structure_excluded += 1

    entry_structure_window = {
        "basis": "POSITION_OPEN_TIME_AFTER_PR279_CORRECTED_CODE_DEPLOYMENT",
        "entry_timestamp_field": "opened_at_utc",
        "deployment_cutoff_utc": structure_cutoff.isoformat(),
        "cutoff_source": "VERIFIED_RENDER_DEPLOY_COMPLETION",
        "eligible_post_fix_closed_trades": len(clean_entry_structure_rows),
        "excluded_pre_fix_closed_trades": pre_fix_structure_excluded,
        "excluded_missing_entry_timestamp": missing_structure_entry_time,
        "excluded_invalid_or_ambiguous_entry_timestamp": invalid_structure_entry_time,
        "historical_pnl_aggregates_preserved": True,
    }
    matched_window = deployment_entry_cohort.get("matched_elapsed_window")
    if isinstance(matched_window, dict) and matched_window.get("available") is True:
        pre_start = _parse_utc_timestamp(matched_window.get("pre_deployment_start_utc"))
        cutoff = _parse_utc_timestamp(matched_window.get("deployment_cutoff_utc"))
        post_end = _parse_utc_timestamp(matched_window.get("post_deployment_end_utc"))
        if pre_start is not None and cutoff is not None and post_end is not None:
            matched_pre_rows: list[Mapping[str, Any]] = []
            matched_post_rows: list[Mapping[str, Any]] = []
            for row in joined:
                opened_at = _parse_utc_timestamp(row.get("opened_at_utc"))
                if opened_at is None:
                    continue
                if pre_start <= opened_at < cutoff:
                    matched_pre_rows.append(row)
                elif cutoff <= opened_at <= post_end:
                    matched_post_rows.append(row)

            sort_key = lambda row: (
                str(row.get("opened_at_utc") or ""),
                str(row.get("position_id") or ""),
            )
            matched_window["pre_deployment_trades"] = [
                public_sample(row) for row in sorted(matched_pre_rows, key=sort_key)
            ]
            matched_window["post_deployment_trades"] = [
                public_sample(row) for row in sorted(matched_post_rows, key=sort_key)
            ]

    return {
        "schema_version": 2,
        "venue": venue_name,
        "multi_candle_ordering_differential": build_multi_candle_ordering_differential(
            venue_name,
            outcome_rows,
            capture_rows,
        ),
        "coverage": {
            "outcome_records_read": len(outcome_rows),
            "entry_captures_read": len(capture_rows),
            "matched_closed_trades": capture_matched_count,
            "unmatched_outcomes": len(unmatched_outcomes),
            "unmatched_entry_captures": unmatched_captures,
            "matched_percent_of_outcomes": (
                round(capture_matched_count / len(outcome_rows) * 100.0, 2)
                if outcome_rows else None
            ),
            "outcome_context_fallback_trades": outcome_context_fallback_count,
            "unmatched_outcomes_without_entry_context": unmatched_without_entry_context_count,
            "analyzed_closed_trades": len(joined),
            "analyzed_percent_of_outcomes": (
                round(len(joined) / len(outcome_rows) * 100.0, 2)
                if outcome_rows else None
            ),
            "decision_evidence_covered_trades": decision_evidence_covered,
            "decision_evidence_coverage_percent": (
                round(decision_evidence_covered / len(outcome_rows) * 100.0, 2)
                if outcome_rows else None
            ),
        },
        "overall": _aggregate(joined),
        "deployment_entry_cohort": deployment_entry_cohort,
        "directional_entry_analysis_window": {
            **entry_structure_window,
            "applies_to": [
                "classification_shadow",
                "entry_v2_shadow_approval_and_failed_gate",
                "score_band",
                "failed_gate",
                "market_and_symbol_regime",
                "mtf_bias_and_mtf_net_band",
                "setup_and_entry_pattern_cross_tabs",
                "per_timeframe_mtf_bias_and_multi_candle_patterns",
            ],
        },
        "classification_shadow": build_classification_shadow_report(
            venue_name, clean_entry_structure_rows
        ),
        "net_floor_sample_progress": build_net_floor_sample_progress(venue_name, joined),
        "by_trade_mode": _group(joined, "trade_mode"),
        "entry_structure_window": entry_structure_window,
        "entry_structure_coverage": _entry_structure_coverage(clean_entry_structure_rows),
        "by_trade_mode_and_setup_type": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "setup_type"
        ),
        "by_trade_mode_and_entry_pattern": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "entry_pattern_group"
        ),
        "by_trade_mode_and_setup_type_and_entry_pattern": _group_by_three_keys(
            clean_entry_structure_rows, "trade_mode", "setup_type", "entry_pattern_group"
        ),
        "by_trade_mode_and_mtf_frame_bias": _group_by_mtf_frame_bias(
            clean_entry_structure_rows
        ),
        "by_trade_mode_and_mtf_frame_pattern": _group_by_mtf_frame_pattern(
            clean_entry_structure_rows
        ),
        "by_trade_mode_and_failed_gate": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "entry_v2_failed_gate_shadow"
        ),
        "by_trade_mode_and_score_band": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "score_band"
        ),
        "by_trade_mode_and_market_regime": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "market_regime"
        ),
        "by_trade_mode_and_symbol_regime": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "symbol_regime"
        ),
        "by_trade_mode_and_mtf_bias": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "mtf_bias"
        ),
        "by_trade_mode_and_mtf_net_band": _group_by_two_keys(
            clean_entry_structure_rows, "trade_mode", "mtf_net_band"
        ),
        "by_trade_mode_and_volume_band": _group_by_two_keys(
            joined, "trade_mode", "volume_band"
        ),
        "by_trade_mode_and_rsi5m_band": _group_by_two_keys(
            joined, "trade_mode", "rsi5m_band"
        ),
        "by_trade_mode_and_decision_evidence_source": _group_by_two_keys(
            joined, "trade_mode", "decision_evidence_source"
        ),
        "by_trade_mode_and_peak_gain_band": _group_by_two_keys(
            joined, "trade_mode", "peak_gain_band"
        ),
        "by_trade_mode_and_paper_profit_protection": _group_by_two_keys(
            joined, "trade_mode", "paper_profit_protection_triggered"
        ),
        "by_trade_mode_and_profit_protection_shadow_status": _group_by_two_keys(
            joined, "trade_mode", "profit_protection_shadow_status"
        ),
        "by_close_reason": _group(joined, "close_reason"),
        "by_paper_profit_protection_triggered": _group(
            joined, "paper_profit_protection_triggered"
        ),
        "by_entry_v2_shadow_approval": _group(clean_entry_structure_rows, "entry_v2_approved_shadow"),
        "by_entry_v2_shadow_failed_gate": _group(clean_entry_structure_rows, "entry_v2_failed_gate_shadow"),
        "by_market_regime": _group(clean_entry_structure_rows, "market_regime"),
        "by_market_regime_source": _group(clean_entry_structure_rows, "market_regime_source"),
        "losers_with_positive_net_favorable_excursion": [
            public_sample(row) for row in losing_positive_mfe[:10]
        ],
        "worst_trades": [public_sample(row) for row in worst],
        "best_trades": [public_sample(row) for row in best],
        "limitations": [
            "Only closed outcomes in the requested time window are analyzed.",
            "A target hit is inferred from the recorded highest price; it is unavailable when that price was not persisted.",
            "Net favorable excursion subtracts the trade's recorded total fees from the peak-price gross gain; it is a counterfactual estimate, not an executed exit.",
            "Peak-gain bands use the captured maximum favorable percentage; they do not reconstruct the order of intratrade price ticks.",
            "Profit-protection activation is read from the persisted exit_protection flag; historical rows without that flag remain unknown.",
            "Net-floor shadow exits are counterfactual Paper-only observations at the first qualifying fresh mark; they do not execute an exit or model later slippage.",
            "Shadow-versus-actual PnL deltas are only computed for completed trades where the shadow trigger was persisted; partial-exit trades are excluded.",
            "A missing capture remains unmatched for capture-linkage coverage; aggregate analysis may use entry-time fields already embedded in that same closed outcome, with explicit OUTCOME_EMBEDDED_ENTRY_CONTEXT provenance.",
            "Market-regime, symbol-regime, MTF bias/net, RSI and volume are reported as separate dimensions; MTF fields are not inferred into an overall market-regime label.",
            "Entry candle pattern and confirmation are read from the frozen strategy snapshot; missing values remain UNKNOWN.",
            "Per-timeframe MTF bias and multi-candle tags are read from the frozen entry snapshot, never inferred from aggregate MTF bias.",
            "An empty persisted pattern list is reported as NO_PATTERN_TAGS; an absent timeframe pattern field is reported as UNKNOWN.",
            "Multi-candle pattern groups are multi-label: a single position can appear under several pattern tags within one timeframe.",
            "Entry-structure cross-tabs, classification-shadow samples, Entry v2 approval/failed-gate cohorts, score-band, market/symbol-regime and MTF-bias/net groupings are restricted to positions opened after the verified PR #279 corrected-code deployment cutoff for each venue; earlier rows and rows without valid opened_at_utc are excluded from these directional entry analyses only.",
        ],
    }


def build_compact_stop_loss_entry_diagnostics(
    venue: str,
    outcomes: Iterable[Mapping[str, Any]],
    captures: Iterable[Mapping[str, Any]],
    *,
    max_groups_per_feature: int = 2,
) -> dict[str, Any]:
    """Build bounded entry-feature comparisons for STOP_LOSS vs TRAILING_STOP.

    This is descriptive Paper-only attribution. It deliberately returns grouped
    values only, never position IDs, capture IDs, raw payloads, or candle rows.
    Entry-v2 labels remain shadow/advisory evidence and are not treated as
    actual veto decisions.
    """
    venue_name = str(venue or "").strip().upper()
    if venue_name not in {"MAIN", "BYBIT", "OKX"}:
        raise ValueError(f"unsupported Paper venue: {venue_name or 'EMPTY'}")
    if not 1 <= int(max_groups_per_feature) <= 5:
        raise ValueError("MAX_GROUPS_PER_FEATURE_OUT_OF_RANGE")

    outcome_rows = [row for row in outcomes if isinstance(row, Mapping)]
    capture_rows = [row for row in captures if isinstance(row, Mapping)]
    by_id, by_position = _capture_index(capture_rows)

    joined: list[dict[str, Any]] = []
    matched_capture_count = 0
    context_covered_count = 0
    other_close_reason_count = 0
    for outcome in outcome_rows:
        if str(outcome.get("status") or "CLOSED").upper() != "CLOSED":
            continue
        position_id = str(outcome.get("position_id") or "").strip()
        capture_id = _capture_id_from_outcome(outcome)
        capture = by_id.get(capture_id) if capture_id else None
        if capture is None and position_id:
            capture = by_position.get(position_id)
        if capture:
            matched_capture_count += 1
        row = _joined_row(venue_name, outcome, capture or {})
        if row.get("entry_context_available"):
            context_covered_count += 1
        close_reason = str(row.get("close_reason") or "UNKNOWN").upper()
        if close_reason not in {"STOP_LOSS", "TRAILING_STOP"}:
            other_close_reason_count += 1
            continue
        if _number(row.get("net_pnl")) is None:
            continue
        joined.append(row)

    def expected_rr_band(value: Any) -> str:
        number = _number(value)
        if number is None:
            return "UNKNOWN"
        if number < 1.5:
            return "BELOW_1_5"
        if number < 2.0:
            return "1_5_TO_2"
        return "2_PLUS"

    def entry_gate(row: Mapping[str, Any]) -> str:
        approved = row.get("entry_v2_approved_shadow")
        if approved is True:
            return "V2_SHADOW_APPROVED"
        if approved is False:
            failed = str(row.get("entry_v2_failed_gate_shadow") or "NONE").upper()
            return f"V2_SHADOW_FAILED:{failed}" if failed not in {"", "NONE"} else "V2_SHADOW_NOT_APPROVED"
        return "UNKNOWN"

    def setup_pattern(row: Mapping[str, Any]) -> str:
        setup = str(row.get("setup_type") or "UNKNOWN").upper()
        pattern = str(row.get("entry_pattern_group") or "UNKNOWN").upper()
        return f"{setup}|{pattern}"[:42]

    def htf_bias_stack(row: Mapping[str, Any]) -> str:
        frames = _mapping(row.get("mtf_timeframe_bias"))
        return "/".join(
            f"{frame}={str(frames.get(frame) or 'UNKNOWN').upper()}"
            for frame in ("15m", "1h", "4h")
        )[:42]

    feature_functions = {
        "entry_v2_shadow_gate": entry_gate,
        "setup_and_entry_pattern": setup_pattern,
        "higher_timeframe_bias": htf_bias_stack,
        "volume_and_rsi_band": lambda row: (
            f"VOL={str(row.get('volume_band') or 'UNKNOWN').upper()}|"
            f"RSI={str(row.get('rsi5m_band') or 'UNKNOWN').upper()}"
        )[:42],
        "expected_rr_band": lambda row: expected_rr_band(row.get("expected_rr")),
    }

    def compact_stats(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
        stop_rows = [row for row in rows if str(row.get("close_reason") or "").upper() == "STOP_LOSS"]
        trailing_rows = [row for row in rows if str(row.get("close_reason") or "").upper() == "TRAILING_STOP"]

        def average(selected: list[Mapping[str, Any]]) -> float | None:
            values = [
                value for value in (_number(row.get("net_pnl")) for row in selected)
                if value is not None
            ]
            return round(sum(values) / len(values), 6) if values else None

        total = len(stop_rows) + len(trailing_rows)
        return {
            "n": total,
            "sl": len(stop_rows),
            "trail": len(trailing_rows),
            "sl_pct": round(len(stop_rows) / total * 100.0, 1) if total else None,
            "sl_avg": average(stop_rows),
            "trail_avg": average(trailing_rows),
            "low_n": total < 5,
        }

    modes = sorted({
        str(row.get("trade_mode") or "UNKNOWN").upper()
        for row in joined
    })
    by_mode: dict[str, Any] = {}
    data_quality_by_mode: dict[str, Any] = {}

    def data_quality_summary(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
        rr_sources = {
            "entry_economics": 0,
            "scenario_risk": 0,
            "entry_v2_outcome": 0,
        }
        for row in rows:
            source = str(row.get("expected_rr_source") or "").upper()
            if source == "ENTRY_ECONOMICS":
                rr_sources["entry_economics"] += 1
            elif source == "ENTRY_SCENARIO_RISK":
                rr_sources["scenario_risk"] += 1
            elif source == "ENTRY_V2_OUTCOME":
                rr_sources["entry_v2_outcome"] += 1

        def known(value: Any) -> bool:
            return str(value or "").strip().upper() not in {"", "UNKNOWN", "UNAVAILABLE"}

        htf_frames = ("15m", "1h", "4h")
        return {
            # Compact arrays avoid repeating long provenance field names for each mode.
            # entry_context = [exact_capture, embedded_context_only, no_context]
            "entry_context": [
                sum(
                    str(row.get("entry_context_source") or "") == "ENTRY_CAPTURE"
                    for row in rows
                ),
                sum(
                    str(row.get("entry_context_source") or "") == "OUTCOME_EMBEDDED_CONTEXT"
                    for row in rows
                ),
                sum(
                    str(row.get("entry_context_source") or "") == "NO_ENTRY_CONTEXT"
                    for row in rows
                ),
            ],
            # rr = [known, entry_economics, entry_scenario_risk, entry_v2_outcome]
            "rr": [
                sum(_number(row.get("expected_rr")) is not None for row in rows),
                rr_sources["entry_economics"],
                rr_sources["scenario_risk"],
                rr_sources["entry_v2_outcome"],
            ],
            "pattern_known": sum(
                known(row.get("setup_type")) and known(row.get("entry_pattern"))
                for row in rows
            ),
            "htf_3of3": sum(
                all(
                    str(_mapping(row.get("mtf_timeframe_bias")).get(frame) or "").upper()
                    in _KNOWN_MTF_BIASES
                    for frame in htf_frames
                )
                for row in rows
            ),
            "volume_rsi_2of2": sum(
                _number(row.get("volume_ratio_5m")) is not None
                and _number(row.get("rsi5m")) is not None
                for row in rows
            ),
        }

    for mode in modes:
        mode_rows = [
            row for row in joined
            if str(row.get("trade_mode") or "UNKNOWN").upper() == mode
        ]
        stop_rows = [row for row in mode_rows if str(row.get("close_reason") or "").upper() == "STOP_LOSS"]
        trailing_rows = [row for row in mode_rows if str(row.get("close_reason") or "").upper() == "TRAILING_STOP"]
        def reason_summary(selected: list[Mapping[str, Any]]) -> dict[str, Any]:
            values = [
                value for value in (_number(row.get("net_pnl")) for row in selected)
                if value is not None
            ]
            return {
                "n": len(selected),
                "avg_net": round(sum(values) / len(values), 6) if values else None,
            }

        mode_report: dict[str, Any] = {
            "n": len(mode_rows),
            "by_close_reason": {
                "STOP_LOSS": reason_summary(stop_rows),
                "TRAILING_STOP": reason_summary(trailing_rows),
            },
            "sl_pct": (
                round(len(stop_rows) / len(mode_rows) * 100.0, 1) if mode_rows else None
            ),
            "context_n": sum(bool(row.get("entry_context_available")) for row in mode_rows),
            "features": {},
        }
        for feature_name, feature_fn in feature_functions.items():
            buckets: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
            for row in mode_rows:
                label = str(feature_fn(row) or "UNKNOWN").strip().upper()[:72] or "UNKNOWN"
                buckets[label].append(row)
            ranked = sorted(
                buckets.items(),
                key=lambda item: (-len(item[1]), item[0]),
            )[:int(max_groups_per_feature)]
            mode_report["features"][feature_name] = {
                label: compact_stats(group_rows)
                for label, group_rows in ranked
            }
        by_mode[mode] = mode_report
        data_quality_by_mode[mode] = data_quality_summary(mode_rows)

    report = {
        "schema_version": 2,
        "available": True,
        "mode": "PAPER_ONLY",
        "venue": venue_name,
        "scope": "STOP_LOSS_VS_TRAILING_STOP",
        "window_basis": "PAPER_OUTCOME.closed_at_utc",
        "coverage": {
            "outcome_records_read": len(outcome_rows),
            "closed_outcomes_analyzed": sum(
                1 for row in outcome_rows
                if str(row.get("status") or "CLOSED").upper() == "CLOSED"
            ),
            "entry_captures_read": len(capture_rows),
            "matched_entry_captures": matched_capture_count,
            "outcomes_with_entry_context": context_covered_count,
            "other_close_reasons_excluded": other_close_reason_count,
        },
        "by_trade_mode": by_mode,
        "data_quality": data_quality_by_mode,
        "feature_groups_per_dimension": int(max_groups_per_feature),
        "interpretation": (
            "Descriptive, not causal. Entry-v2 is shadow/advisory only. "
            "Groups under five combined outcomes are low-sample. "
            "Data-quality arrays: entry_context=[exact,embedded,missing]; "
            "rr=[known,economics,scenario_risk,entry_v2]."
        ),
        "trading_logic_changed": False,
        "raw_trade_rows_exported": False,
        "raw_candle_rows_exported": False,
    }

    # Keep the endpoint under its 4 KiB envelope without dropping dimensions,
    # provenance counts, coverage, or the dominant group in any dimension.
    serialized_size = len(
        json.dumps(report, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    if serialized_size > _STOP_LOSS_ENTRY_DIAGNOSTICS_SOFT_BUDGET_BYTES:
        for mode_report in by_mode.values():
            features = mode_report.get("features")
            if not isinstance(features, dict):
                continue
            for groups in features.values():
                if isinstance(groups, dict) and len(groups) > 1:
                    first_group = next(iter(groups.items()))
                    groups.clear()
                    groups[first_group[0]] = first_group[1]
        report["feature_groups_per_dimension"] = 1

    return report



__all__ = [
    "build_classification_shadow_report",
    "build_compact_stop_loss_entry_diagnostics",
    "build_linked_entry_outcome_analysis",
    "build_net_floor_sample_progress",
]
