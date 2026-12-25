"""Ordered, research-only event ledger for the MAIN Paper BTC recovery overlay.

This module observes and records lifecycle transitions. It never evaluates
trade eligibility, changes stops, mutates positions, sends orders, or connects
to a database. Storage is injected by the caller.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Mapping

from core.paper_risk_overlay import (
    BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    btc_recovery_eligible,
    btc_recovery_stop,
)


SCHEMA_VERSION = 1
POLICY_VERSION = "BTC_RECOVERY_EVENT_LEDGER_V1"
EVIDENCE_TYPE = "PAPER_BTC_RECOVERY_EVENT"
VENUE = "MAIN"
SYMBOL = "BTCUSDT"

EVENT_TYPES = {
    "ELIGIBILITY_CONFIRMED",
    "ELIGIBILITY_REVOKED",
    "OVERLAY_ACTIVATED",
    "OVERLAY_ACTIVE_RECONCILED",
    "POSITION_CLOSED",
}
TERMINAL_PHASES = {"OVERLAY_ACTIVE", "CLOSED"}

_NUMERIC_CONTEXT_FIELDS = {
    "pnl_percent",
    "swing_score",
    "rsi5m",
    "entry_price",
    "current_price",
    "stop_loss_before",
    "stop_loss_after",
    "max_drawdown_percent",
    "realized_pnl",
    "exit_price",
    "quantity",
}
_BOOLEAN_CONTEXT_FIELDS = {
    "eligible",
    "btc_crashing",
    "mtf_aligned_bullish",
    "ema100_trend",
    "overlay_active",
}
_STRING_CONTEXT_FIELDS = {
    "swing_signal",
    "position_status_before",
    "position_status_after",
    "hold_reason",
    "close_reason",
    "observation_source",
    "venue_mode",
}
_ALLOWED_CONTEXT_FIELDS = (
    _NUMERIC_CONTEXT_FIELDS
    | _BOOLEAN_CONTEXT_FIELDS
    | _STRING_CONTEXT_FIELDS
)


def _timestamp(value: Any) -> tuple[int, str]:
    if isinstance(value, bool) or value is None:
        raise ValueError("event timestamp is required and must be valid")
    numeric: float | None = None
    if isinstance(value, (int, float)):
        numeric = float(value)
    else:
        raw = str(value).strip()
        if not raw:
            raise ValueError("event timestamp is empty")
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("event timestamp must be ISO-8601 or epoch time") from exc
        if parsed.tzinfo is None:
            raise ValueError("event timestamp must include a timezone")
        timestamp_ms = int(parsed.astimezone(timezone.utc).timestamp() * 1000.0)
        if timestamp_ms <= 0:
            raise ValueError("event timestamp must be positive")
        return timestamp_ms, datetime.fromtimestamp(
            timestamp_ms / 1000.0, tz=timezone.utc
        ).isoformat()

    if numeric is None:
        raise ValueError("event timestamp must be numeric or ISO-8601")
    if not math.isfinite(numeric) or numeric <= 0:
        raise ValueError("event timestamp must be finite and positive")
    timestamp_ms = int(numeric * 1000.0) if numeric < 1_000_000_000_000 else int(numeric)
    if timestamp_ms <= 0:
        raise ValueError("event timestamp must be positive")
    return timestamp_ms, datetime.fromtimestamp(
        timestamp_ms / 1000.0, tz=timezone.utc
    ).isoformat()


def _sanitize_context(context: Mapping[str, Any] | None) -> dict[str, Any]:
    if context is None:
        context = {}
    if not isinstance(context, Mapping):
        raise ValueError("event context must be an object")
    unknown = set(context) - _ALLOWED_CONTEXT_FIELDS
    if unknown:
        raise ValueError(f"unsupported BTC recovery context fields: {sorted(unknown)}")

    result: dict[str, Any] = {}
    for field, value in context.items():
        if value is None:
            continue
        if field in _NUMERIC_CONTEXT_FIELDS:
            if isinstance(value, bool):
                raise ValueError(f"{field} must be a finite number")
            try:
                numeric = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{field} must be a finite number") from exc
            if not math.isfinite(numeric):
                raise ValueError(f"{field} must be a finite number")
            result[field] = round(numeric, 10)
        elif field in _BOOLEAN_CONTEXT_FIELDS:
            if not isinstance(value, bool):
                raise ValueError(f"{field} must be boolean")
            result[field] = value
        else:
            normalized = str(value).strip().upper()
            if not normalized:
                continue
            result[field] = normalized[:100]

    return result


def _existing_recovery_criteria_satisfied(context: Mapping[str, Any]) -> bool:
    required = {
        "pnl_percent",
        "swing_score",
        "rsi5m",
        "btc_crashing",
        "swing_signal",
        "mtf_aligned_bullish",
        "ema100_trend",
    }
    missing = required - set(context)
    if missing:
        raise ValueError(
            f"recovery eligibility evidence is missing fields: {sorted(missing)}"
        )
    score = {
        "swing_signal": context["swing_signal"],
        "swing_score": context["swing_score"],
        "rsi5m": context["rsi5m"],
        "swing_reasons": ["EMA100_TREND"] if context["ema100_trend"] else [],
        "mtf_aligned_bullish": context["mtf_aligned_bullish"],
    }
    max_drawdown = context.get(
        "max_drawdown_percent",
        BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    )
    return btc_recovery_eligible(
        score,
        btc_crashing=context["btc_crashing"],
        pnl_percent=context["pnl_percent"],
        max_drawdown_percent=max_drawdown,
    )


def _validate_existing_recovery_eligibility(context: Mapping[str, Any]) -> None:
    if not _existing_recovery_criteria_satisfied(context):
        raise ValueError("captured evidence does not satisfy the existing BTC recovery criteria")


def _validate_existing_recovery_ineligibility(context: Mapping[str, Any]) -> None:
    if _existing_recovery_criteria_satisfied(context):
        raise ValueError("captured evidence still satisfies the existing BTC recovery criteria")



def _event_identity(
    *,
    position_id: str,
    event_type: str,
    event_at_ms: int,
    context: Mapping[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "policy_version": POLICY_VERSION,
            "venue": VENUE,
            "symbol": SYMBOL,
            "position_id": position_id,
            "event_type": event_type,
            "event_at_ms": event_at_ms,
            "context": context,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def build_btc_recovery_event(
    *,
    position_id: str,
    event_type: str,
    event_at: Any,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one canonical event without touching a position or external store."""
    identity = str(position_id or "").strip()
    kind = str(event_type or "").strip().upper()
    if not identity or len(identity) > 200:
        raise ValueError("position_id must contain 1..200 characters")
    if kind not in EVENT_TYPES:
        raise ValueError("unsupported BTC recovery event type")

    event_at_ms, event_at_utc = _timestamp(event_at)
    safe_context = _sanitize_context(context)

    if kind == "ELIGIBILITY_CONFIRMED":
        if safe_context.get("eligible") is not True:
            raise ValueError("ELIGIBILITY_CONFIRMED requires eligible=true")
        _validate_existing_recovery_eligibility(safe_context)
    if kind == "ELIGIBILITY_REVOKED":
        if safe_context.get("eligible") is not False:
            raise ValueError("ELIGIBILITY_REVOKED requires eligible=false")
        _validate_existing_recovery_ineligibility(safe_context)
    if kind == "OVERLAY_ACTIVATED":
        _validate_existing_recovery_eligibility(safe_context)
        required_activation = {
            "entry_price",
            "current_price",
            "stop_loss_before",
            "stop_loss_after",
            "position_status_before",
            "position_status_after",
            "hold_reason",
        }
        missing = required_activation - set(safe_context)
        if missing:
            raise ValueError(
                f"OVERLAY_ACTIVATED is missing fields: {sorted(missing)}"
            )
        if (
            safe_context.get("position_status_before") not in {
                "OPEN",
                "PARTIALLY_CLOSED",
                "REVIEW_REQUIRED",
            }
            or safe_context.get("position_status_after") != "HOLD"
            or safe_context.get("hold_reason") != "BTC_RECOVERY_OVERLAY"
            or safe_context["current_price"] > safe_context["stop_loss_before"]
        ):
            raise ValueError("OVERLAY_ACTIVATED does not match the observed stop-breach transition")
        expected_stop = btc_recovery_stop(
            safe_context["entry_price"],
            max_drawdown_percent=safe_context.get(
                "max_drawdown_percent",
                BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
            ),
        )
        if not math.isclose(
            safe_context["stop_loss_after"],
            expected_stop,
            rel_tol=1e-9,
            abs_tol=1e-9,
        ):
            raise ValueError("OVERLAY_ACTIVATED emergency stop differs from the existing BTC recovery stop")
    if kind == "OVERLAY_ACTIVE_RECONCILED":
        if safe_context.get("overlay_active") is not True:
            raise ValueError("OVERLAY_ACTIVE_RECONCILED requires overlay_active=true")
        if safe_context.get("observation_source") != "POSITION_METADATA":
            raise ValueError("OVERLAY_ACTIVE_RECONCILED requires POSITION_METADATA source")
        if safe_context.get("position_status_after") != "HOLD":
            raise ValueError("OVERLAY_ACTIVE_RECONCILED requires the restored position to remain HOLD")
    if kind == "POSITION_CLOSED" and safe_context.get("position_status_after") != "CLOSED":
        raise ValueError("POSITION_CLOSED requires position_status_after=CLOSED")

    event_id = _event_identity(
        position_id=identity,
        event_type=kind,
        event_at_ms=event_at_ms,
        context=safe_context,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "BTC_RECOVERY_EVENT",
        "evidence_type": EVIDENCE_TYPE,
        "policy_version": POLICY_VERSION,
        "capture_id": event_id,
        "event_id": event_id,
        "event_sequence": None,
        "venue": VENUE,
        "symbol": SYMBOL,
        "position_id": identity,
        "event_type": kind,
        "event_at_ms": event_at_ms,
        "event_at_utc": event_at_utc,
        "context": safe_context,
        "is_trade_outcome": False,
        "order_fill_simulated": False,
        "interpretation": (
            "Ordered Paper risk-overlay lifecycle evidence only; "
            "not an entry signal, order, fill, or independent trade outcome."
        ),
    }


class PaperBtcRecoveryEventLedger:
    """Append-only MAIN/BTC event sequence with restart-safe idempotency.

    A single writer per MAIN service is required for sequence assignment.
    The injected store must expose read_all(), append(record), and last_error.
    """

    def __init__(self, store: Any, *, venue: str = VENUE) -> None:
        normalized = str(venue or "").strip().upper()
        if normalized != VENUE:
            raise ValueError("BTC recovery overlay ledger is MAIN-only")
        if store is None or not callable(getattr(store, "read_all", None)):
            raise ValueError("an injected readable evidence store is required")
        if not callable(getattr(store, "append", None)):
            raise ValueError("injected evidence store must support append")
        self.store = store
        self.venue = normalized
        self._loaded = False
        self._events: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._phase_by_position: dict[str, str] = {}
        self._last_sequence = 0

    def _invalidate_cache(self) -> None:
        """Discard every cached phase and sequence after an ambiguous store result."""
        self._loaded = False
        self._events = []
        self._by_id = {}
        self._phase_by_position = {}
        self._last_sequence = 0

    @staticmethod
    def _copy_event(event: Mapping[str, Any]) -> dict[str, Any]:
        return json.loads(json.dumps(event, ensure_ascii=False, allow_nan=False))

    def _validate_stored_event(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            raise ValueError("stored BTC recovery event must be an object")
        event = dict(raw)
        if (
            event.get("schema_version") != SCHEMA_VERSION
            or event.get("record_type") != "BTC_RECOVERY_EVENT"
            or event.get("evidence_type") != EVIDENCE_TYPE
            or event.get("policy_version") != POLICY_VERSION
            or event.get("venue") != VENUE
            or event.get("symbol") != SYMBOL
        ):
            raise ValueError("stored BTC recovery event schema or venue mismatch")

        position_id = str(event.get("position_id") or "").strip()
        event_type = str(event.get("event_type") or "").strip().upper()
        if not position_id or event_type not in EVENT_TYPES:
            raise ValueError("stored BTC recovery event identity is invalid")
        sequence_value = event.get("event_sequence")
        if isinstance(sequence_value, bool) or not isinstance(sequence_value, int) or sequence_value <= 0:
            raise ValueError("stored BTC recovery event sequence is invalid")
        sequence = sequence_value

        event_at_ms = event.get("event_at_ms")
        if isinstance(event_at_ms, bool) or not isinstance(event_at_ms, int) or event_at_ms <= 0:
            raise ValueError("stored BTC recovery event timestamp is invalid")
        if event.get("event_type") != event_type or event.get("position_id") != position_id:
            raise ValueError("stored BTC recovery event identity fields are not canonical")
        if event.get("is_trade_outcome") is not False or event.get("order_fill_simulated") is not False:
            raise ValueError("stored BTC recovery event research-only markers are invalid")
        expected_interpretation = (
            "Ordered Paper risk-overlay lifecycle evidence only; "
            "not an entry signal, order, fill, or independent trade outcome."
        )
        if event.get("interpretation") != expected_interpretation:
            raise ValueError("stored BTC recovery event interpretation is invalid")
        _ms, event_at_utc = _timestamp(event_at_ms)
        raw_context = event.get("context")
        context = _sanitize_context(raw_context)
        if not isinstance(raw_context, Mapping) or dict(raw_context) != context:
            raise ValueError("stored BTC recovery event context is not canonical")
        expected_id = _event_identity(
            position_id=position_id,
            event_type=event_type,
            event_at_ms=event_at_ms,
            context=context,
        )
        if event.get("event_id") != expected_id or event.get("capture_id") != expected_id:
            raise ValueError("stored BTC recovery event identity hash mismatch")
        if event.get("event_at_utc") != event_at_utc:
            raise ValueError("stored BTC recovery event timestamp mismatch")
        # Re-use the event builder to validate type-specific lifecycle requirements.
        validated = build_btc_recovery_event(
            position_id=position_id,
            event_type=event_type,
            event_at=event_at_ms,
            context=context,
        )
        validated["event_sequence"] = sequence
        return validated

    def _set_phase(
        self,
        event: Mapping[str, Any],
        *,
        phases: dict[str, str] | None = None,
    ) -> None:
        """Validate and apply one lifecycle transition for its position.

        This runs both while restoring persisted history and after a successful
        append, so a self-consistent but semantically impossible event sequence
        cannot become the reconstructed runtime state. Restore passes a temporary
        map so a failed restore never leaves partially reconstructed state behind.
        """
        phase_map = self._phase_by_position if phases is None else phases
        kind = str(event["event_type"])
        position_id = str(event["position_id"])
        phase = phase_map.get(position_id)

        if kind == "ELIGIBILITY_CONFIRMED":
            if phase not in {None, "INELIGIBLE"}:
                raise ValueError("BTC recovery eligibility confirmation is out of order")
            next_phase = "ELIGIBLE"
        elif kind == "ELIGIBILITY_REVOKED":
            if phase != "ELIGIBLE":
                raise ValueError("BTC recovery eligibility revocation has no eligible predecessor")
            next_phase = "INELIGIBLE"
        elif kind == "OVERLAY_ACTIVATED":
            if phase != "ELIGIBLE":
                raise ValueError("BTC recovery overlay activation has no eligible predecessor")
            next_phase = "OVERLAY_ACTIVE"
        elif kind == "OVERLAY_ACTIVE_RECONCILED":
            if phase not in {None, "ELIGIBLE"}:
                raise ValueError("BTC recovery overlay reconciliation conflicts with prior lifecycle")
            next_phase = "OVERLAY_ACTIVE"
        elif kind == "POSITION_CLOSED":
            if phase not in {"ELIGIBLE", "INELIGIBLE", "OVERLAY_ACTIVE"}:
                raise ValueError("BTC recovery close event has no tracked lifecycle predecessor")
            next_phase = "CLOSED"
        else:  # Stored events are validated before reaching this method.
            raise ValueError("unsupported BTC recovery lifecycle transition")

        phase_map[position_id] = next_phase

    def _load(self) -> None:
        if self._loaded:
            return
        rows = self.store.read_all()
        if getattr(self.store, "last_error", None):
            raise RuntimeError("BTC recovery event history read failed")
        validated = [self._validate_stored_event(row) for row in (rows or [])]
        validated.sort(key=lambda event: int(event["event_sequence"]))
        sequences = [int(event["event_sequence"]) for event in validated]
        if sequences != list(range(1, len(sequences) + 1)):
            raise ValueError("BTC recovery event sequence has a gap or duplicate")
        timestamps = [int(event["event_at_ms"]) for event in validated]
        if timestamps != sorted(timestamps):
            raise ValueError("BTC recovery event timestamps are not chronological")
        restored_by_id: dict[str, dict[str, Any]] = {}
        restored_phases: dict[str, str] = {}
        for event in validated:
            event_id = event["event_id"]
            if event_id in restored_by_id:
                raise ValueError("duplicate BTC recovery event identity in stored history")
            self._set_phase(event, phases=restored_phases)
            restored_by_id[event_id] = event

        # Commit the reconstructed state only after the entire history passes.
        self._events = validated
        self._by_id = restored_by_id
        self._phase_by_position = restored_phases
        self._last_sequence = len(validated)
        self._loaded = True

    def _append_transition(
        self,
        *,
        position_id: str,
        event_type: str,
        event_at: Any,
        context: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        self._load()
        event = build_btc_recovery_event(
            position_id=position_id,
            event_type=event_type,
            event_at=event_at,
            context=context,
        )
        if self._events and int(event["event_at_ms"]) < int(self._events[-1]["event_at_ms"]):
            raise ValueError("BTC recovery event timestamp precedes the latest ledger event")
        existing = self._by_id.get(event["event_id"])
        if existing is not None:
            return {"status": "DUPLICATE", "event": self._copy_event(existing)}

        # Validate the next phase before touching the evidence store. This is
        # deliberately performed on a copy so a rejected transition cannot
        # leave a durable bad row or partially mutate the in-memory phase map.
        prospective_phases = dict(self._phase_by_position)
        self._set_phase(event, phases=prospective_phases)

        event["event_sequence"] = self._last_sequence + 1
        try:
            appended = self.store.append(event)
        except Exception as exc:
            # The store may have committed before the client lost its response.
            # Never keep a possibly stale in-memory sequence/phase after that.
            self._invalidate_cache()
            raise RuntimeError(
                "BTC recovery event append raised; ledger history must be reloaded"
            ) from exc

        if not appended:
            append_error = str(getattr(self.store, "last_error", "") or "")
            if append_error:
                sequence_index = "idx_paper_btc_recovery_event_sequence_unique"
                if sequence_index not in append_error:
                    # Unknown storage failures remain fail-closed. We do not
                    # infer the commit outcome from an unrelated error.
                    self._invalidate_cache()
                    raise RuntimeError(
                        "BTC recovery event append failed; ledger history must be reloaded"
                    )

                # Another Ledger committed a different event using the same
                # sequence from a stale snapshot. Reload the durable winner
                # immediately, then revalidate this transition against the
                # current position phase before considering one safe retry.
                self._invalidate_cache()
                try:
                    self._load()
                except Exception as exc:
                    self._invalidate_cache()
                    raise RuntimeError(
                        "BTC recovery event history could not be reloaded after a concurrent sequence conflict"
                    ) from exc

                committed = self._by_id.get(event["event_id"])
                if committed is not None:
                    return {"status": "DUPLICATE", "event": self._copy_event(committed)}

                if (
                    self._events
                    and int(event["event_at_ms"]) < int(self._events[-1]["event_at_ms"])
                ):
                    raise ValueError(
                        "BTC recovery event timestamp precedes the latest event after concurrent state change"
                    )

                refreshed_phases = dict(self._phase_by_position)
                try:
                    self._set_phase(event, phases=refreshed_phases)
                except ValueError as exc:
                    current_phase = self._phase_by_position.get(str(position_id or "").strip())
                    raise ValueError(
                        "BTC recovery transition rejected after concurrent state change "
                        f"(current phase: {current_phase or 'UNTRACKED'})"
                    ) from exc

                # If this transition remains valid (for example, another
                # position won the sequence race), allocate from the refreshed
                # history and retry exactly once.
                event["event_sequence"] = self._last_sequence + 1
                try:
                    retried = self.store.append(event)
                except Exception as exc:
                    self._invalidate_cache()
                    raise RuntimeError(
                        "BTC recovery event append raised after concurrent sequence reload"
                    ) from exc

                if not retried:
                    retry_error = str(getattr(self.store, "last_error", "") or "")
                    if retry_error:
                        self._invalidate_cache()
                        raise RuntimeError(
                            "BTC recovery event append failed after one concurrent sequence retry"
                        )
                    self._invalidate_cache()
                    try:
                        self._load()
                    except Exception as exc:
                        self._invalidate_cache()
                        raise RuntimeError(
                            "BTC recovery history could not be reloaded after duplicate retry"
                        ) from exc
                    committed = self._by_id.get(event["event_id"])
                    if committed is not None:
                        return {"status": "DUPLICATE", "event": self._copy_event(committed)}
                    raise RuntimeError(
                        "BTC recovery event append outcome remained ambiguous after concurrent retry"
                    )

                prospective_phases = refreshed_phases
            else:
                # A duplicate identity can mean the prior commit succeeded but
                # its acknowledgement was lost. Reconcile against durable history.
                try:
                    refreshed = self.store.read_all()
                except Exception as exc:
                    self._invalidate_cache()
                    raise RuntimeError(
                        "BTC recovery event history could not be re-read; outcome remains ambiguous"
                    ) from exc
                if getattr(self.store, "last_error", None):
                    self._invalidate_cache()
                    raise RuntimeError(
                        "BTC recovery event history could not be re-read; outcome remains ambiguous"
                    )
                matches = [
                    row for row in (refreshed or [])
                    if isinstance(row, Mapping) and row.get("event_id") == event["event_id"]
                ]
                if len(matches) != 1:
                    self._invalidate_cache()
                    raise RuntimeError(
                        "BTC recovery event append outcome is ambiguous; ledger history must be reloaded"
                    )
                try:
                    stored = self._validate_stored_event(matches[0])
                except Exception:
                    self._invalidate_cache()
                    raise
                if stored.get("event_sequence") != event["event_sequence"]:
                    self._invalidate_cache()
                    raise RuntimeError("BTC recovery event sequence changed during append")
                event = stored

        self._events.append(event)
        self._by_id[event["event_id"]] = event
        self._last_sequence = int(event["event_sequence"])
        self._phase_by_position = prospective_phases
        return {"status": "STORED", "event": self._copy_event(event)}

    def phase(self, position_id: str) -> str | None:
        self._load()
        return self._phase_by_position.get(str(position_id or "").strip())

    def record_eligibility(
        self,
        *,
        position_id: str,
        eligible: bool,
        event_at: Any,
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record only eligibility state transitions, not every repeated scan."""
        if not isinstance(eligible, bool):
            raise ValueError("eligible must be boolean")
        self._load()
        phase = self._phase_by_position.get(str(position_id or "").strip())
        if phase in TERMINAL_PHASES:
            return {"status": "IGNORED_TERMINAL_PHASE", "phase": phase, "event": None}
        if eligible and phase == "ELIGIBLE":
            return {"status": "UNCHANGED", "phase": phase, "event": None}
        if not eligible and phase != "ELIGIBLE":
            return {"status": "UNCHANGED", "phase": phase, "event": None}
        normalized_context = dict(context or {})
        normalized_context["eligible"] = eligible
        event_type = "ELIGIBILITY_CONFIRMED" if eligible else "ELIGIBILITY_REVOKED"
        return self._append_transition(
            position_id=position_id,
            event_type=event_type,
            event_at=event_at,
            context=normalized_context,
        )

    def record_overlay_activation(
        self,
        *,
        position_id: str,
        event_at: Any,
        context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Record the actual before/after position state after the overlay is applied."""
        self._load()
        phase = self._phase_by_position.get(str(position_id or "").strip())
        if phase == "OVERLAY_ACTIVE":
            return {"status": "UNCHANGED", "phase": phase, "event": None}
        if phase != "ELIGIBLE":
            raise ValueError("overlay activation requires a prior eligible event")
        return self._append_transition(
            position_id=position_id,
            event_type="OVERLAY_ACTIVATED",
            event_at=event_at,
            context=context,
        )

    def record_active_overlay_reconciliation(
        self,
        *,
        position_id: str,
        event_at: Any,
        context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Record discovery of an already-active overlay after process restart."""
        self._load()
        phase = self._phase_by_position.get(str(position_id or "").strip())
        if phase in TERMINAL_PHASES:
            return {"status": "UNCHANGED", "phase": phase, "event": None}
        normalized_context = dict(context)
        normalized_context["overlay_active"] = True
        normalized_context["observation_source"] = "POSITION_METADATA"
        return self._append_transition(
            position_id=position_id,
            event_type="OVERLAY_ACTIVE_RECONCILED",
            event_at=event_at,
            context=normalized_context,
        )

    def record_position_closed(
        self,
        *,
        position_id: str,
        event_at: Any,
        context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Record the final Paper close only for a previously observed recovery lifecycle."""
        self._load()
        phase = self._phase_by_position.get(str(position_id or "").strip())
        if phase == "CLOSED":
            return {"status": "UNCHANGED", "phase": phase, "event": None}
        if phase not in {"ELIGIBLE", "INELIGIBLE", "OVERLAY_ACTIVE"}:
            return {"status": "NOT_TRACKED", "phase": phase, "event": None}
        normalized_context = dict(context)
        normalized_context["position_status_after"] = "CLOSED"
        return self._append_transition(
            position_id=position_id,
            event_type="POSITION_CLOSED",
            event_at=event_at,
            context=normalized_context,
        )

    def timeline(self, *, position_id: str | None = None) -> list[dict[str, Any]]:
        """Return the append sequence, optionally filtered to one BTC position."""
        self._load()
        target = str(position_id or "").strip() or None
        return [
            self._copy_event(event)
            for event in self._events
            if target is None or event["position_id"] == target
        ]


__all__ = [
    "EVIDENCE_TYPE",
    "EVENT_TYPES",
    "PaperBtcRecoveryEventLedger",
    "POLICY_VERSION",
    "build_btc_recovery_event",
]
