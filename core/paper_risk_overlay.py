"""Paper-only risk overlay for the Shadow Trading entrypoint.

This module sits outside Trade Manager. It addresses observed Paper Trading
failure modes at the orchestration boundary without changing strategy scores
or the Trade Manager implementation.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Iterable

def _finite_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def _env_finite(name: str, default: str, *, minimum: float, maximum: float | None = None) -> float:
    raw = os.getenv(name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not isfinite(value) or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{name} is outside its finite supported range")
    return value


REENTRY_COOLDOWN_SECONDS = 2.0 * 60.0 * 60.0
PROFIT_PROTECTION_MIN_GAIN_PERCENT = _env_finite(
    "PAPER_PROFIT_PROTECTION_MIN_GAIN_PERCENT", "0.60", minimum=0.0, maximum=100.0
)
PROFIT_PROTECTION_MIN_RETRACE_PERCENT = _env_finite(
    "PAPER_PROFIT_PROTECTION_MIN_RETRACE_PERCENT", "0.35", minimum=0.0, maximum=100.0
)
BTC_RECOVERY_MAX_DRAWDOWN_PERCENT = 1.20

PAPER_SCALP_MIN_REWARD_RISK = _env_finite(
    "PAPER_SCALP_MIN_REWARD_RISK", "1.20", minimum=0.0
)
PAPER_SWING_MIN_REWARD_RISK = _env_finite(
    "PAPER_SWING_MIN_REWARD_RISK", "1.50", minimum=0.0
)
PAPER_MIN_NET_REWARD_PERCENT = _env_finite(
    "PAPER_MIN_NET_REWARD_PERCENT", "0.20", minimum=0.0, maximum=100.0
)
PAPER_DEFAULT_FEE_RATE = _env_finite(
    "PAPER_DEFAULT_FEE_RATE", "0.001", minimum=0.0, maximum=0.5
)


def paper_entry_economics(
    *,
    trade_mode: str,
    entry_price: float,
    stop_loss: float,
    target_price: float | None,
    target_status: str | None,
    reward_risk: float | None,
    fee_rate: float = PAPER_DEFAULT_FEE_RATE,
) -> dict[str, Any]:
    """Selective Paper-only entry economics check using current target evidence."""
    mode = str(trade_mode or "").upper()
    required_rr = (
        PAPER_SCALP_MIN_REWARD_RISK
        if mode == "SCALP"
        else PAPER_SWING_MIN_REWARD_RISK
        if mode == "SWING"
        else max(PAPER_SCALP_MIN_REWARD_RISK, PAPER_SWING_MIN_REWARD_RISK)
    )

    try:
        entry = float(entry_price)
        stop = float(stop_loss)
        fee = float(fee_rate)
    except (TypeError, ValueError, OverflowError):
        entry = stop = fee = float("nan")
    target: float | None = None
    if target_price is not None:
        try:
            target = float(target_price)
        except (TypeError, ValueError, OverflowError):
            target = float("nan")
    rr_input: float | None = None
    if reward_risk is not None:
        try:
            rr_input = float(reward_risk)
        except (TypeError, ValueError, OverflowError):
            rr_input = float("nan")

    result = {
        "available": bool(target_status is not None or reward_risk is not None or target_price is not None),
        "trade_mode": mode,
        "entry_price": entry if isfinite(entry) else None,
        "stop_loss": stop if isfinite(stop) else None,
        "target_price": target if target is not None and isfinite(target) else None,
        "target_status": str(target_status or ""),
        "reward_risk": rr_input if rr_input is not None and isfinite(rr_input) else None,
        "required_reward_risk": required_rr,
        "round_trip_fee_percent": fee * 2.0 * 100.0 if isfinite(fee) else None,
        "minimum_net_reward_percent": PAPER_MIN_NET_REWARD_PERCENT,
    }

    # Invalid financial inputs must never pass a boolean comparison as an
    # apparently valid setup (notably NaN, for which ordered comparisons are false).
    if (
        not all(isfinite(value) for value in (entry, stop, fee))
        or entry <= 0.0 or stop <= 0.0 or fee < 0.0 or fee >= 0.5
    ):
        result.update({"approved": False, "reason": "INVALID_FINANCIAL_INPUT", "net_reward_percent": None})
        return result
    if target is not None and (not isfinite(target) or target <= 0.0):
        result.update({"approved": False, "reason": "INVALID_TARGET_PRICE", "net_reward_percent": None})
        return result
    if rr_input is not None and (not isfinite(rr_input) or rr_input <= 0.0):
        result.update({"approved": False, "reason": "INVALID_REWARD_RISK", "net_reward_percent": None})
        return result
    if stop >= entry:
        result.update({"approved": False, "reason": "INVALID_STOP_DISTANCE", "net_reward_percent": None})
        return result

    round_trip_fee_percent = fee * 2.0 * 100.0
    result["round_trip_fee_percent"] = round_trip_fee_percent

    # Entry v2 remains advisory: if no target evidence is available, record a
    # bypass rather than inventing a target or vetoing a Legacy entry.
    if not result["available"]:
        result.update({
            "approved": True,
            "reason": "TARGET_DATA_UNAVAILABLE",
            "net_reward_percent": None,
        })
        return result

    if target is None or str(target_status or "").upper() != "VALID" or target <= entry:
        result.update({
            "approved": False,
            "reason": "NO_VALID_TARGET",
            "risk_percent": (entry - stop) / entry * 100.0,
            "gross_reward_percent": max(0.0, (target - entry) / entry * 100.0) if target is not None else 0.0,
            "net_reward_percent": None,
        })
        return result

    risk_percent = (entry - stop) / entry * 100.0
    gross_reward_percent = (target - entry) / entry * 100.0
    computed_rr = (target - entry) / (entry - stop)
    rr = computed_rr if rr_input is None else rr_input
    net_reward_percent = gross_reward_percent - round_trip_fee_percent
    derived = (risk_percent, gross_reward_percent, computed_rr, rr, net_reward_percent)
    if not all(isfinite(value) for value in derived):
        result.update({"approved": False, "reason": "INVALID_ECONOMIC_CALCULATION", "net_reward_percent": None})
        return result

    result.update({
        "risk_percent": risk_percent,
        "gross_reward_percent": gross_reward_percent,
        "net_reward_percent": net_reward_percent,
        "computed_reward_risk": computed_rr,
        "reward_risk": rr,
    })

    if rr < required_rr:
        result.update({"approved": False, "reason": "REWARD_RISK_TOO_LOW"})
        return result
    if net_reward_percent < PAPER_MIN_NET_REWARD_PERCENT:
        result.update({"approved": False, "reason": "NET_REWARD_AFTER_FEES_TOO_LOW"})
        return result

    result.update({"approved": True, "reason": "APPROVED"})
    return result



def loss_cooldown_remaining(positions: Iterable[Any], symbol: str, *, now: float, cooldown_seconds: float = REENTRY_COOLDOWN_SECONDS) -> float:
    try:
        current = float(now)
        cooldown = float(cooldown_seconds)
    except (TypeError, ValueError, OverflowError):
        return REENTRY_COOLDOWN_SECONDS
    if not isfinite(current) or not isfinite(cooldown) or cooldown < 0:
        return REENTRY_COOLDOWN_SECONDS
    target = str(symbol).upper()
    latest_loss = 0.0
    for position in positions:
        if str(getattr(position, "symbol", "")).upper() != target:
            continue
        pnl = _finite_float(getattr(position, "realized_pnl", 0.0) or 0.0)
        closed_at = _finite_float(getattr(position, "closed_at", 0.0) or 0.0)
        if pnl is None or closed_at is None or pnl >= 0.0 or closed_at <= 0.0:
            continue
        latest_loss = max(latest_loss, closed_at)
    if latest_loss <= 0.0:
        return 0.0
    return max(0.0, latest_loss + cooldown - current)


def strong_bullish_btc_exception(score: dict[str, Any]) -> bool:
    if not isinstance(score, dict):
        return False
    swing_score = _finite_float(score.get("swing_score", 0.0) or 0.0)
    if swing_score is None:
        return False
    swing_reasons = set(score.get("swing_reasons", []) or [])
    return bool(
        score.get("swing_signal") == "BUY"
        and swing_score >= 90.0
        and "EMA100_TREND" in swing_reasons
        and bool(score.get("pattern_confirmed"))
        and bool(score.get("mtf_aligned_bullish"))
    )


def profit_protection_snapshot(
    *,
    entry_price: float,
    current_price: float,
    highest_price: float,
    max_profit_percent: float,
    min_gain_percent: float = PROFIT_PROTECTION_MIN_GAIN_PERCENT,
    min_retrace_percent: float = PROFIT_PROTECTION_MIN_RETRACE_PERCENT,
) -> dict[str, float | bool]:
    normalized = tuple(_finite_float(value) for value in (
        entry_price, current_price, highest_price, max_profit_percent,
        min_gain_percent, min_retrace_percent,
    ))
    if any(value is None for value in normalized):
        return {
            "triggered": False,
            "invalid_input": True,
            "current_gain_percent": 0.0,
            "peak_gain_percent": 0.0,
            "retrace_percent": 0.0,
            "min_gain_percent": PROFIT_PROTECTION_MIN_GAIN_PERCENT,
            "min_retrace_percent": PROFIT_PROTECTION_MIN_RETRACE_PERCENT,
        }
    entry, current, highest, peak_gain, min_gain, min_retrace = normalized
    if (
        entry <= 0 or current <= 0 or highest <= 0
        or min_gain < 0 or min_retrace < 0
    ):
        return {
            "triggered": False,
            "invalid_input": True,
            "current_gain_percent": 0.0,
            "peak_gain_percent": peak_gain,
            "retrace_percent": 0.0,
            "min_gain_percent": min_gain,
            "min_retrace_percent": min_retrace,
        }
    current_gain = (current - entry) / entry * 100.0
    retrace = (highest - current) / highest * 100.0
    if not all(isfinite(value) for value in (current_gain, retrace)):
        return {
            "triggered": False,
            "invalid_input": True,
            "current_gain_percent": 0.0,
            "peak_gain_percent": peak_gain,
            "retrace_percent": 0.0,
            "min_gain_percent": min_gain,
            "min_retrace_percent": min_retrace,
        }
    triggered = bool(
        peak_gain >= min_gain
        and current_gain >= min_gain
        and retrace >= min_retrace
        and current < highest
    )
    return {
        "triggered": triggered,
        "current_gain_percent": round(current_gain, 6),
        "peak_gain_percent": round(peak_gain, 6),
        "retrace_percent": round(retrace, 6),
        "min_gain_percent": min_gain,
        "min_retrace_percent": min_retrace,
    }


def profit_protection_net_floor_shadow_snapshot(
    *,
    entry_price: float,
    current_price: float,
    highest_price: float,
    max_profit_percent: float,
    quantity: float,
    entry_fee_paid: float,
    exit_fee_rate: float,
    min_gain_percent: float = PROFIT_PROTECTION_MIN_GAIN_PERCENT,
    min_retrace_percent: float = PROFIT_PROTECTION_MIN_RETRACE_PERCENT,
) -> dict[str, float | bool]:
    """Evaluate the Paper-only net-floor alternative without executing an exit."""
    names = (
        "entry_price", "current_price", "highest_price", "max_profit_percent",
        "quantity", "entry_fee_paid", "exit_fee_rate", "min_gain_percent",
        "min_retrace_percent",
    )
    raw_values = (
        entry_price, current_price, highest_price, max_profit_percent,
        quantity, entry_fee_paid, exit_fee_rate, min_gain_percent,
        min_retrace_percent,
    )
    values = {name: _finite_float(value) for name, value in zip(names, raw_values)}
    if any(value is None for value in values.values()):
        return {"triggered": False, "invalid_input": True, "net_pnl_estimate_after_fees": 0.0}
    (
        entry, current, highest, peak_gain, qty, paid_entry_fee,
        fee_rate, min_gain, min_retrace,
    ) = (values[name] for name in names)
    if (
        entry <= 0 or current <= 0 or highest <= 0 or qty <= 0
        or paid_entry_fee < 0 or not 0 <= fee_rate < 1
        or min_gain < 0 or min_retrace < 0
    ):
        return {"triggered": False, "invalid_input": True, "net_pnl_estimate_after_fees": 0.0}

    current_gain = (current - entry) / entry * 100.0
    retrace = (highest - current) / highest * 100.0
    gross_estimate = (current - entry) * qty
    exit_fee_estimate = current * qty * fee_rate
    net_estimate = gross_estimate - paid_entry_fee - exit_fee_estimate
    if not all(isfinite(value) for value in (
        current_gain, retrace, gross_estimate, exit_fee_estimate, net_estimate
    )):
        return {"triggered": False, "invalid_input": True, "net_pnl_estimate_after_fees": 0.0}
    triggered = bool(
        peak_gain >= min_gain
        and retrace >= min_retrace
        and current < highest
        and net_estimate > 0.0
    )
    return {
        "triggered": triggered,
        "current_gain_percent": round(current_gain, 6),
        "peak_gain_percent": round(peak_gain, 6),
        "retrace_percent": round(retrace, 6),
        "min_gain_percent": min_gain,
        "min_retrace_percent": min_retrace,
        "gross_pnl_estimate": round(gross_estimate, 8),
        "entry_fee_paid": round(paid_entry_fee, 8),
        "estimated_exit_fee": round(exit_fee_estimate, 8),
        "net_pnl_estimate_after_fees": round(net_estimate, 8),
        "exit_fee_rate": round(fee_rate, 8),
    }


def record_profit_protection_net_floor_shadow(
    position: Any,
    calculator: Any,
    *,
    observed_at: str | None = None,
) -> bool:
    """Persist the first net-floor shadow trigger on an open Paper position.

    Returns True only when position metadata changes. Partial-exit positions
    are explicitly excluded because their remaining quantity and prior
    proceeds would otherwise make the simple counterfactual incomparable.
    """
    metadata = getattr(position, "metadata", None)
    if not isinstance(metadata, dict):
        metadata = {}
        position.metadata = metadata
    existing = metadata.get("paper_profit_protection_shadow")
    created = not isinstance(existing, dict)
    stamp = observed_at or datetime.now(timezone.utc).isoformat()
    existing_exit_fee = _finite_float(getattr(position, "exit_fee", 0.0) or 0.0)
    if existing_exit_fee is None:
        return False
    if existing_exit_fee > 0.0:
        previous_first_seen = (
            existing.get("first_observed_at")
            if isinstance(existing, dict) else stamp
        )
        if (
            isinstance(existing, dict)
            and str(existing.get("status") or "").upper() == "SKIPPED_PARTIAL_EXIT"
        ):
            return False
        metadata["paper_profit_protection_shadow"] = {
            "version": "PAPER_PROFIT_PROTECTION_NET_FLOOR_V1",
            "status": "SKIPPED_PARTIAL_EXIT",
            "triggered": False,
            "first_observed_at": previous_first_seen,
            "skipped_at": stamp,
            "reason": "PARTIAL_EXIT_ALREADY_EXECUTED",
        }
        return True
    if isinstance(existing, dict):
        status = str(existing.get("status") or "").upper()
        if status in {"TRIGGERED", "SKIPPED_PARTIAL_EXIT"}:
            return False

    entry = _finite_float(getattr(position, "entry_price", 0.0) or 0.0)
    current = _finite_float(getattr(position, "current_price", 0.0) or 0.0)
    highest = _finite_float(getattr(position, "highest_price", 0.0) or 0.0)
    quantity = _finite_float(getattr(position, "quantity", 0.0) or 0.0)
    entry_fee_rate = _finite_float(getattr(calculator, "entry_fee_rate", 0.001))
    exit_fee_rate = _finite_float(getattr(calculator, "exit_fee_rate", 0.001))
    entry_fee_paid = _finite_float(getattr(position, "entry_fee", 0.0) or 0.0)
    max_profit = _finite_float(getattr(position, "max_profit_percent", 0.0) or 0.0)
    if any(value is None for value in (
        entry, current, highest, quantity, entry_fee_rate, exit_fee_rate,
        entry_fee_paid, max_profit,
    )):
        return False
    if (
        entry <= 0 or current <= 0 or highest <= 0 or quantity <= 0
        or entry_fee_rate < 0 or not 0 <= exit_fee_rate < 1 or entry_fee_paid < 0
    ):
        return False
    if entry_fee_paid <= 0.0:
        entry_fee_paid = entry * quantity * entry_fee_rate
        if not isfinite(entry_fee_paid):
            return False

    if not isinstance(existing, dict):
        existing = {
            "version": "PAPER_PROFIT_PROTECTION_NET_FLOOR_V1",
            "status": "OBSERVING",
            "triggered": False,
            "first_observed_at": stamp,
            "min_gain_percent": float(PROFIT_PROTECTION_MIN_GAIN_PERCENT),
            "min_retrace_percent": float(PROFIT_PROTECTION_MIN_RETRACE_PERCENT),
            "entry_fee_rate": entry_fee_rate,
            "exit_fee_rate": exit_fee_rate,
        }
        metadata["paper_profit_protection_shadow"] = existing

    snapshot = profit_protection_net_floor_shadow_snapshot(
        entry_price=entry,
        current_price=current,
        highest_price=highest,
        max_profit_percent=max_profit,
        quantity=quantity,
        entry_fee_paid=entry_fee_paid,
        exit_fee_rate=exit_fee_rate,
    )
    if snapshot.get("triggered"):
        existing.update(snapshot)
        existing.update({
            "status": "TRIGGERED",
            "triggered": True,
            "triggered_at": stamp,
            "exit_price": current,
            "entry_fee_rate": entry_fee_rate,
        })
        return True
    # Existing OBSERVING records are intentionally not rewritten each market
    # cycle. Persist only the first observation and the eventual first trigger.
    return created


def profit_protection_trigger(
    *,
    entry_price: float,
    current_price: float,
    highest_price: float,
    max_profit_percent: float,
    min_gain_percent: float = PROFIT_PROTECTION_MIN_GAIN_PERCENT,
    min_retrace_percent: float = PROFIT_PROTECTION_MIN_RETRACE_PERCENT,
) -> bool:
    return bool(
        profit_protection_snapshot(
            entry_price=entry_price,
            current_price=current_price,
            highest_price=highest_price,
            max_profit_percent=max_profit_percent,
            min_gain_percent=min_gain_percent,
            min_retrace_percent=min_retrace_percent,
        )["triggered"]
    )


def btc_recovery_eligible(score: dict[str, Any], *, btc_crashing: bool, pnl_percent: float, max_drawdown_percent: float = BTC_RECOVERY_MAX_DRAWDOWN_PERCENT) -> bool:
    pnl = _finite_float(pnl_percent)
    max_drawdown = _finite_float(max_drawdown_percent)
    if (
        not isinstance(score, dict) or btc_crashing or pnl is None or max_drawdown is None
        or max_drawdown <= 0 or pnl >= 0.0 or abs(pnl) > max_drawdown
    ):
        return False
    swing_score = _finite_float(score.get("swing_score", 0.0) or 0.0)
    rsi5m = _finite_float(score.get("rsi5m", 100.0) or 100.0)
    if swing_score is None or rsi5m is None:
        return False
    return bool(
        swing_score >= 80.0
        and score.get("swing_signal") == "BUY"
        and rsi5m <= 45.0
        and ("EMA100_TREND" in set(score.get("swing_reasons", []) or []) or bool(score.get("mtf_aligned_bullish")))
    )


def btc_recovery_stop(entry_price: float, *, max_drawdown_percent: float = BTC_RECOVERY_MAX_DRAWDOWN_PERCENT) -> float:
    entry = _finite_float(entry_price)
    drawdown = _finite_float(max_drawdown_percent)
    if entry is None or drawdown is None or entry <= 0 or not 0 < drawdown < 100:
        raise ValueError("BTC recovery stop requires finite positive entry and drawdown in (0, 100)")
    result = entry * (1.0 - drawdown / 100.0)
    if not isfinite(result) or result <= 0:
        raise ValueError("BTC recovery stop calculation is invalid")
    return result


def paper_stop_fill_price(stop_price: float, current_price: float) -> float:
    """Use the configured stop as the Paper fill when polling detects a breach."""
    stop = _finite_float(stop_price)
    current = _finite_float(current_price)
    if stop is None or current is None or stop <= 0 or current <= 0:
        raise ValueError("Paper stop fill requires finite positive prices")
    return stop if current < stop else current
