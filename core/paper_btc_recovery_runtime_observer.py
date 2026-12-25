"""Read-only lifecycle observer for the MAIN Paper BTC Recovery event ledger.

The observer is opt-in and receives both the Paper repository and event ledger
through dependency injection. It does not mutate positions, stops, orders,
accounts, environment variables, or external storage directly.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from core.paper_btc_recovery_events import PaperBtcRecoveryEventLedger
from core.paper_risk_overlay import (
    BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    btc_recovery_eligible,
)


_ACTIVE_STATUSES = {"OPEN", "PARTIALLY_CLOSED", "REVIEW_REQUIRED"}
_RECOVERY_HOLD = "BTC_RECOVERY_OVERLAY"


def _status_name(value: Any) -> str:
    name = getattr(value, "name", None)
    if name:
        return str(name).upper()
    return str(value or "").strip().upper()


def _finite_position_number(position: Any, field: str, *, positive: bool = False) -> float:
    raw = getattr(position, field, None)
    if isinstance(raw, bool):
        raise ValueError(f"BTC Recovery observer position {field} must be finite")
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"BTC Recovery observer position {field} must be finite") from exc
    if not math.isfinite(value) or (positive and value <= 0):
        raise ValueError(f"BTC Recovery observer position {field} is invalid")
    return value


class PaperBtcRecoveryRuntimeObserver:
    """Observe a MAIN Paper PositionRepository and append lifecycle events.

    Disabled by default. The disabled path returns before reading the repository
    or invoking the ledger, which makes construction safe while Neon is offline.
    A single observer instance should be retained across market cycles so it can
    distinguish an observed OPEN -> HOLD transition from a HOLD position first
    discovered after restart.
    """

    def __init__(
        self,
        ledger: PaperBtcRecoveryEventLedger,
        *,
        enabled: bool = False,
    ) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("BTC Recovery observer enabled must be boolean")
        if not isinstance(ledger, PaperBtcRecoveryEventLedger):
            raise ValueError("an injected PaperBtcRecoveryEventLedger is required")
        if ledger.venue != "MAIN":
            raise ValueError("BTC Recovery runtime observer is MAIN-only")
        self.ledger = ledger
        self.enabled = enabled
        self._last_by_position: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _position_snapshot(position: Any) -> dict[str, Any]:
        position_id = str(getattr(position, "position_id", "") or "").strip()
        symbol = str(getattr(position, "symbol", "") or "").strip().upper()
        if not position_id or not symbol:
            raise ValueError("BTC Recovery observer requires position_id and symbol")
        metadata = getattr(position, "metadata", {})
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, Mapping):
            raise ValueError("BTC Recovery observer position metadata must be an object")
        exit_metadata = getattr(position, "exit_metadata", {})
        if exit_metadata is None:
            exit_metadata = {}
        if not isinstance(exit_metadata, Mapping):
            raise ValueError("BTC Recovery observer position exit_metadata must be an object")
        raw_exit_price = exit_metadata.get("exit_price")
        try:
            recorded_exit_price = float(raw_exit_price)
        except (TypeError, ValueError, OverflowError):
            recorded_exit_price = 0.0
        if not math.isfinite(recorded_exit_price) or recorded_exit_price <= 0:
            recorded_exit_price = 0.0
        return {
            "position_id": position_id,
            "symbol": symbol,
            "status": _status_name(getattr(position, "status", None)),
            "entry_price": _finite_position_number(position, "entry_price", positive=True),
            "current_price": _finite_position_number(position, "current_price"),
            "exit_price": recorded_exit_price,
            "stop_loss": _finite_position_number(position, "stop_loss"),
            "quantity": _finite_position_number(position, "quantity", positive=True),
            "realized_pnl": _finite_position_number(position, "realized_pnl"),
            "hold_reason": str(getattr(position, "hold_reason", "") or "").strip().upper(),
            "close_reason": _status_name(getattr(position, "close_reason", None)),
            "metadata": dict(metadata),
        }

    @staticmethod
    def _recovery_hold_consistent(snapshot: Mapping[str, Any]) -> bool:
        """Require the persisted recovery marker to agree with the observed stop."""
        if snapshot.get("hold_reason") != _RECOVERY_HOLD:
            return False
        metadata = snapshot.get("metadata", {})
        if not isinstance(metadata, Mapping):
            return False
        raw_emergency_stop = metadata.get("btc_recovery_emergency_stop")
        if isinstance(raw_emergency_stop, bool):
            return False
        try:
            emergency_stop = float(raw_emergency_stop)
            observed_stop = float(snapshot["stop_loss"])
        except (TypeError, ValueError, OverflowError, KeyError):
            return False
        return bool(
            math.isfinite(emergency_stop)
            and emergency_stop > 0.0
            and math.isfinite(observed_stop)
            and math.isclose(
                emergency_stop,
                observed_stop,
                rel_tol=1e-9,
                abs_tol=1e-9,
            )
        )

    @staticmethod
    def _eligibility_context(
        snapshot: Mapping[str, Any],
        score: Mapping[str, Any],
        *,
        btc_crashing: bool,
    ) -> dict[str, Any]:
        reasons = score.get("swing_reasons") or []
        if not isinstance(reasons, (list, tuple, set)):
            raise ValueError("BTC Recovery observer swing_reasons must be a sequence")
        entry = float(snapshot["entry_price"])
        current = float(snapshot["current_price"])
        if current <= 0:
            raise ValueError("BTC Recovery observer requires a positive current BTC price")
        pnl_percent = (current - entry) / entry * 100.0
        return {
            "pnl_percent": pnl_percent,
            "swing_score": score.get("swing_score"),
            "rsi5m": score.get("rsi5m"),
            "btc_crashing": btc_crashing,
            "swing_signal": score.get("swing_signal"),
            "mtf_aligned_bullish": score.get("mtf_aligned_bullish"),
            "ema100_trend": "EMA100_TREND" in {str(value).upper() for value in reasons},
            "entry_price": entry,
            "current_price": current,
            "max_drawdown_percent": BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
        }

    def observe_cycle(
        self,
        *,
        repository: Any,
        score_by_symbol: Mapping[str, Any],
        btc_crashing: bool,
        observed_at: Any,
    ) -> dict[str, Any]:
        """Observe all BTCUSDT positions in a Paper repository without mutation."""
        if not self.enabled:
            return {
                "status": "DISABLED",
                "observed_positions": 0,
                "events_recorded": 0,
                "results": [],
            }
        if repository is None or not callable(getattr(repository, "get_all", None)):
            raise ValueError("an injected readable Paper position repository is required")
        if not isinstance(score_by_symbol, Mapping):
            raise ValueError("score_by_symbol must be a mapping")
        if not isinstance(btc_crashing, bool):
            raise ValueError("btc_crashing must be boolean")

        positions = repository.get_all()
        if not isinstance(positions, (list, tuple)):
            raise ValueError("Paper position repository get_all() must return a list")
        score = score_by_symbol.get("BTCUSDT")
        if score is not None and not isinstance(score, Mapping):
            raise ValueError("BTCUSDT strategy score must be an object")

        results: list[dict[str, Any]] = []
        observed_count = 0
        for position in positions:
            # Ignore unrelated instruments before validating BTC-specific fields.
            # A malformed ETH/altcoin snapshot must not block BTC Recovery evidence.
            raw_symbol = str(getattr(position, "symbol", "") or "").strip().upper()
            if raw_symbol != "BTCUSDT":
                continue
            snapshot = self._position_snapshot(position)
            observed_count += 1
            position_id = snapshot["position_id"]
            previous = self._last_by_position.get(position_id)
            phase = self.ledger.phase(position_id)
            status = snapshot["status"]
            metadata = snapshot["metadata"]

            if status == "CLOSED":
                if phase not in {None, "CLOSED"}:
                    close_context: dict[str, Any] = {
                        "position_status_before": (
                            previous.get("status", "UNKNOWN") if previous else "UNKNOWN"
                        ),
                        "realized_pnl": snapshot["realized_pnl"],
                        "quantity": snapshot["quantity"],
                        "close_reason": snapshot["close_reason"],
                    }
                    close_price = snapshot["exit_price"] or snapshot["current_price"]
                    if close_price > 0:
                        close_context["exit_price"] = close_price
                    result = self.ledger.record_position_closed(
                        position_id=position_id,
                        event_at=observed_at,
                        context=close_context,
                    )
                    results.append(result)
                self._last_by_position.pop(position_id, None)
                continue

            recovery_marker = str(metadata.get("paper_risk_overlay") or "").strip().upper()
            if status == "HOLD" and recovery_marker == "BTC_RECOVERY":
                if not self._recovery_hold_consistent(snapshot):
                    results.append({
                        "status": "STATE_CONFLICT",
                        "position_id": position_id,
                        "phase": phase,
                        "reason": "RECOVERY_HOLD_MARKER_INCONSISTENT",
                    })
                    self._last_by_position[position_id] = snapshot
                    continue
                if phase == "OVERLAY_ACTIVE":
                    result_status = "UNCHANGED"
                elif phase in {None, "ELIGIBLE"}:
                    activation_context = None
                    if (
                        phase == "ELIGIBLE"
                        and previous is not None
                        and previous.get("status") in _ACTIVE_STATUSES
                        and previous.get("eligibility_context")
                        and snapshot["current_price"] <= previous["stop_loss"]
                        and snapshot["hold_reason"] == _RECOVERY_HOLD
                    ):
                        activation_context = dict(previous["eligibility_context"])
                        activation_context.update({
                            "entry_price": snapshot["entry_price"],
                            "current_price": snapshot["current_price"],
                            "stop_loss_before": previous["stop_loss"],
                            "stop_loss_after": snapshot["stop_loss"],
                            "position_status_before": previous["status"],
                            "position_status_after": "HOLD",
                            "hold_reason": snapshot["hold_reason"],
                        })
                    if activation_context is not None:
                        result = self.ledger.record_overlay_activation(
                            position_id=position_id,
                            event_at=observed_at,
                            context=activation_context,
                        )
                        results.append(result)
                        result_status = result["status"]
                    else:
                        result = self.ledger.record_active_overlay_reconciliation(
                            position_id=position_id,
                            event_at=observed_at,
                            context={
                                "current_price": snapshot["current_price"],
                                "stop_loss_after": snapshot["stop_loss"],
                                "position_status_after": "HOLD",
                            },
                        )
                        results.append(result)
                        result_status = result["status"]
                else:
                    result_status = "STATE_CONFLICT"
                    results.append({
                        "status": result_status,
                        "position_id": position_id,
                        "phase": phase,
                    })
                self._last_by_position[position_id] = snapshot
                continue

            if status in _ACTIVE_STATUSES:
                if phase == "OVERLAY_ACTIVE":
                    results.append({
                        "status": "STATE_CONFLICT",
                        "position_id": position_id,
                        "phase": phase,
                        "position_status": status,
                    })
                    self._last_by_position[position_id] = snapshot
                    continue
                if score is not None:
                    required_score_fields = (
                        "swing_signal",
                        "swing_score",
                        "rsi5m",
                        "mtf_aligned_bullish",
                    )
                    if any(score.get(field) is None for field in required_score_fields):
                        results.append({
                            "status": "DATA_INCOMPLETE",
                            "position_id": position_id,
                            "missing_fields": [
                                field for field in required_score_fields
                                if score.get(field) is None
                            ],
                        })
                        self._last_by_position[position_id] = snapshot
                        continue
                    context = self._eligibility_context(
                        snapshot, score, btc_crashing=btc_crashing
                    )
                    candidate_score = {
                        "swing_signal": context["swing_signal"],
                        "swing_score": context["swing_score"],
                        "rsi5m": context["rsi5m"],
                        "swing_reasons": (
                            ["EMA100_TREND"] if context["ema100_trend"] else []
                        ),
                        "mtf_aligned_bullish": context["mtf_aligned_bullish"],
                    }
                    eligible = btc_recovery_eligible(
                        candidate_score,
                        btc_crashing=btc_crashing,
                        pnl_percent=context["pnl_percent"],
                        max_drawdown_percent=context["max_drawdown_percent"],
                    )
                    context["eligible"] = eligible
                    if eligible and phase in {None, "INELIGIBLE"}:
                        results.append(self.ledger.record_eligibility(
                            position_id=position_id,
                            eligible=True,
                            event_at=observed_at,
                            context=context,
                        ))
                    elif not eligible and phase == "ELIGIBLE":
                        results.append(self.ledger.record_eligibility(
                            position_id=position_id,
                            eligible=False,
                            event_at=observed_at,
                            context=context,
                        ))
                    snapshot["eligibility_context"] = context
                self._last_by_position[position_id] = snapshot
                continue

            self._last_by_position[position_id] = snapshot

        event_count = sum(
            1 for result in results
            if isinstance(result, Mapping) and result.get("status") == "STORED"
        )
        return {
            "status": "OK",
            "observed_positions": observed_count,
            "events_recorded": event_count,
            "results": results,
        }


__all__ = ["PaperBtcRecoveryRuntimeObserver"]
