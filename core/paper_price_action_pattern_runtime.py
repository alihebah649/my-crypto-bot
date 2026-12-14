"""Venue-isolated Paper shadow runtime for confirmed price-action patterns.

The runtime reads only already-buffered, closed candles. It writes one compact
WATCH row per unique pattern event and updates that row once when the forward
measurement horizon completes. It never submits orders or changes a strategy.
"""
from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from core.paper_price_action_patterns import analyze_price_action_patterns

TRIAL_NAME = "PAPER_PRICE_ACTION_PATTERN"
_INTERVAL_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
_HISTORY_LIMIT = {"5m": 160, "15m": 120, "1h": 60, "4h": 40}
_HORIZON_BARS = {"5m": 24, "15m": 16, "1h": 24, "4h": 6}
_SUPPORTED_TIMEFRAMES = tuple(_INTERVAL_MS)


def _as_int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and result not in (float("inf"), float("-inf")) else None


def build_pattern_watch(
    event: Mapping[str, Any],
    *,
    venue: str,
    venue_mode: str,
    fee_rate_per_side: float,
) -> dict[str, Any]:
    """Create one stable, compact forward-price-path watch."""
    event_id = str(event.get("event_id") or "").strip()
    symbol = str(event.get("symbol") or "").strip().upper()
    timeframe = str(event.get("timeframe") or "").strip().lower()
    direction = str(event.get("direction") or "").strip().upper()
    signal_time = _as_int(event.get("signal_open_time_ms"))
    signal_price = _as_float(event.get("signal_price"))
    if not event_id or not symbol or timeframe not in _SUPPORTED_TIMEFRAMES:
        raise ValueError("PATTERN_EVENT_IDENTITY_UNAVAILABLE")
    if direction not in {"BULLISH", "BEARISH", "NEUTRAL"} or signal_time is None or signal_price is None or signal_price <= 0:
        raise ValueError("PATTERN_EVENT_SIGNAL_UNAVAILABLE")

    if direction == "NEUTRAL":
        return {
            "schema_version": 1,
            "trial_name": TRIAL_NAME,
            "record_type": "STRUCTURE",
            "record_id": f"PATTERN:{event_id}",
            "event_id": event_id,
            **dict(event),
            "venue": str(venue or "UNKNOWN").upper(),
            "venue_mode": str(venue_mode or "UNKNOWN").upper(),
            "status": "STRUCTURE_ONLY",
            "sample_eligible": False,
            "directional_outcome_measured": False,
            "mode": "PAPER_ONLY",
            "trading_logic_changed": False,
        }

    fee = max(0.0, _as_float(fee_rate_per_side) or 0.0)
    return {
        "schema_version": 1,
        "trial_name": TRIAL_NAME,
        "record_type": "WATCH",
        "record_id": f"PATTERN:{event_id}",
        "event_id": event_id,
        **dict(event),
        "venue": str(venue or "UNKNOWN").upper(),
        "venue_mode": str(venue_mode or "UNKNOWN").upper(),
        "status": "OBSERVING",
        "sample_eligible": False,
        "directional_outcome_measured": False,
        "signal_open_time_ms": signal_time,
        "signal_price": signal_price,
        "fee_rate_per_side": fee,
        "estimated_round_trip_cost_percent": round(fee * 200.0, 8),
        "max_bars": _HORIZON_BARS[timeframe],
        "bars_observed": 0,
        "last_processed_open_time_ms": signal_time,
        "highest_price_after_signal": signal_price,
        "lowest_price_after_signal": signal_price,
        "max_favorable_directional_percent": 0.0,
        "max_adverse_directional_percent": 0.0,
        "mode": "PAPER_ONLY",
        "measurement_caveat": (
            "Directional research only on the selected venue's closed candles. "
            "No order, fill, spread, slippage, queue position, or short trade is simulated. "
            "Bearish outcomes measure downside follow-through, not executable Spot profit. "
            "Estimated round-trip fees are shown as a hurdle, not as realized Paper PnL."
        ),
        "trading_logic_changed": False,
    }


def advance_pattern_watch(
    watch: Mapping[str, Any],
    candles: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Advance one pattern watch using new, closed candles from its own venue."""
    updated = deepcopy(dict(watch))
    if str(updated.get("record_type") or "").upper() != "WATCH":
        return updated, False

    timeframe = str(updated.get("timeframe") or "").lower()
    interval_ms = _INTERVAL_MS.get(timeframe)
    signal_time = _as_int(updated.get("signal_open_time_ms"))
    signal_price = _as_float(updated.get("signal_price"))
    last_time = _as_int(updated.get("last_processed_open_time_ms"))
    if interval_ms is None or signal_time is None or signal_price is None or last_time is None or signal_price <= 0:
        updated.update({"record_type": "FINAL", "status": "UNMEASURABLE_CONTEXT", "sample_eligible": False})
        return updated, True

    ordered = sorted(
        (
            row for row in candles
            if isinstance(row, Mapping)
            and row.get("is_closed") is not False
            and _as_int(row.get("open_time")) is not None
            and _as_int(row.get("open_time")) > last_time
        ),
        key=lambda row: int(row["open_time"]),
    )
    if not ordered:
        return updated, False

    direction = str(updated.get("direction") or "").upper()
    sign = 1.0 if direction == "BULLISH" else -1.0
    highest = _as_float(updated.get("highest_price_after_signal")) or signal_price
    lowest = _as_float(updated.get("lowest_price_after_signal")) or signal_price
    favorable = _as_float(updated.get("max_favorable_directional_percent")) or 0.0
    adverse = _as_float(updated.get("max_adverse_directional_percent")) or 0.0
    bars_observed = int(updated.get("bars_observed") or 0)
    previous_time = last_time
    final_close = None
    data_gap = False

    for row in ordered:
        open_time = _as_int(row.get("open_time"))
        high = _as_float(row.get("high"))
        low = _as_float(row.get("low"))
        close = _as_float(row.get("close"))
        if open_time is None or high is None or low is None or close is None or min(high, low, close) <= 0:
            continue
        if open_time - previous_time > int(interval_ms * 1.5):
            data_gap = True
            break
        highest = max(highest, high)
        lowest = min(lowest, low)
        if sign > 0:
            favorable = max(favorable, (high - signal_price) / signal_price * 100.0)
            adverse = max(adverse, (signal_price - low) / signal_price * 100.0)
        else:
            favorable = max(favorable, (signal_price - low) / signal_price * 100.0)
            adverse = max(adverse, (high - signal_price) / signal_price * 100.0)
        bars_observed += 1
        previous_time = open_time
        final_close = close
        if bars_observed >= int(updated.get("max_bars") or _HORIZON_BARS[timeframe]):
            break

    updated.update({
        "bars_observed": bars_observed,
        "last_processed_open_time_ms": previous_time,
        "highest_price_after_signal": highest,
        "lowest_price_after_signal": lowest,
        "max_favorable_directional_percent": round(favorable, 8),
        "max_adverse_directional_percent": round(adverse, 8),
    })
    if data_gap:
        updated.update({
            "record_type": "FINAL",
            "status": "DATA_GAP",
            "sample_eligible": False,
            "directional_outcome_measured": False,
            "exclusion_reason": "CLOSED_CANDLE_GAP_EXCEEDED_1_5_INTERVALS",
        })
        return updated, True

    if bars_observed >= int(updated.get("max_bars") or _HORIZON_BARS[timeframe]) and final_close is not None:
        raw_return = (final_close - signal_price) / signal_price * 100.0
        directional_return = raw_return * sign
        estimated_cost = _as_float(updated.get("estimated_round_trip_cost_percent")) or 0.0
        after_cost = directional_return - estimated_cost
        updated.update({
            "record_type": "FINAL",
            "status": "COMPLETED",
            "sample_eligible": True,
            "directional_outcome_measured": True,
            "completed_at_open_time_ms": previous_time,
            "horizon_bars_observed": bars_observed,
            "horizon_close_price": final_close,
            "raw_price_return_percent": round(raw_return, 8),
            "directional_return_percent": round(directional_return, 8),
            "directional_return_after_estimated_cost_percent": round(after_cost, 8),
            "directional_follow_through": after_cost > 0,
            "result_class": (
                "DIRECTIONAL_FOLLOW_THROUGH"
                if after_cost > 0
                else "NO_DIRECTIONAL_FOLLOW_THROUGH_AFTER_COST"
            ),
        })
        return updated, True

    return updated, bool(bars_observed > int(watch.get("bars_observed") or 0))


class PaperPriceActionPatternRuntime:
    """One-venue detector and forward-outcome collector using local candle caches."""

    def __init__(
        self,
        *,
        venue: str,
        venue_mode: str,
        stream: Any,
        symbols: Sequence[str],
        evidence_store: Any,
        fee_rate_per_side: float = 0.001,
        logger: logging.Logger | None = None,
    ) -> None:
        self.venue = str(venue or "UNKNOWN").upper()
        self.venue_mode = str(venue_mode or "UNKNOWN").upper()
        self.stream = stream
        self.symbols = tuple(dict.fromkeys(str(symbol).upper() for symbol in symbols if str(symbol).strip()))
        self.store = evidence_store
        self.fee_rate_per_side = max(0.0, float(fee_rate_per_side or 0.0))
        self.logger = logger or logging.getLogger(__name__)
        self._lock = threading.RLock()
        self._active: dict[str, dict[str, Any]] = {}
        self._known_ids: set[str] = set()
        self._restored = False
        self._cycles = 0
        self._detected = 0
        self._completed = 0
        self._excluded = 0
        self.restore()

    @staticmethod
    def _store_identity(event_id: str) -> str:
        return f"PATTERN:{event_id}"

    def restore(self) -> int:
        if self.store is None or self._restored:
            return 0
        reader = getattr(self.store, "read_by_payload_values", None)
        if not callable(reader):
            self._restored = True
            return 0
        rows = reader("record_type", ["WATCH"])
        error = getattr(self.store, "last_error", None)
        if error:
            self.logger.error("[PAPER-PRICE-ACTION] restore failed venue=%s error=%s", self.venue, error)
            return 0
        restored = 0
        with self._lock:
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                event_id = str(row.get("event_id") or "").strip()
                if not event_id:
                    continue
                self._active[event_id] = dict(row)
                self._known_ids.add(event_id)
                restored += 1
            self._restored = True
        self.logger.info("[PAPER-PRICE-ACTION] restored venue=%s active_watches=%d", self.venue, restored)
        return restored

    def _persist_new_event(
        self,
        event: Mapping[str, Any],
        *,
        existing_keys: set[str],
    ) -> bool:
        return self._persist_new_events((event,), existing_keys=existing_keys) == 1

    def _persist_new_events(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        existing_keys: set[str],
    ) -> int:
        """Persist new event watches in one bounded database upsert batch."""
        pending: list[tuple[str, dict[str, Any]]] = []
        for event in events:
            event_id = str(event.get("event_id") or "").strip()
            if not event_id:
                continue
            identity_key = self._store_identity(event_id)
            with self._lock:
                if event_id in self._known_ids:
                    continue
                self._known_ids.add(event_id)
            if identity_key in existing_keys:
                continue
            try:
                record = build_pattern_watch(
                    event,
                    venue=self.venue,
                    venue_mode=self.venue_mode,
                    fee_rate_per_side=self.fee_rate_per_side,
                )
            except (TypeError, ValueError) as exc:
                self.logger.warning(
                    "[PAPER-PRICE-ACTION] invalid event venue=%s reason=%s",
                    self.venue,
                    exc,
                )
                continue
            pending.append((event_id, record))

        if not pending:
            return 0

        batch_writer = getattr(self.store, "upsert_many", None)
        if callable(batch_writer):
            persisted = batch_writer([record for _event_id, record in pending])
            error = getattr(self.store, "last_error", None)
            if error or int(persisted or 0) != len(pending):
                reason = error or "BATCH_UPSERT_COUNT_MISMATCH"
                with self._lock:
                    for event_id, _record in pending:
                        self._known_ids.discard(event_id)
                for event_id, _record in pending:
                    self.logger.error(
                        "[PAPER-PRICE-ACTION] WATCH persistence failed venue=%s event_id=%s error=%s",
                        self.venue,
                        event_id,
                        reason,
                    )
                return 0
        else:
            persisted_rows: list[tuple[str, dict[str, Any]]] = []
            for event_id, record in pending:
                self.store.upsert(record)
                error = getattr(self.store, "last_error", None)
                if error:
                    with self._lock:
                        self._known_ids.discard(event_id)
                    self.logger.error(
                        "[PAPER-PRICE-ACTION] WATCH persistence failed venue=%s event_id=%s error=%s",
                        self.venue,
                        event_id,
                        error,
                    )
                    continue
                persisted_rows.append((event_id, record))
            pending = persisted_rows

        with self._lock:
            for event_id, record in pending:
                if record["record_type"] == "WATCH":
                    self._active[event_id] = record
                self._detected += 1
        for event_id, record in pending:
            self.logger.info(
                "[PAPER-PRICE-ACTION] detected venue=%s symbol=%s timeframe=%s pattern=%s direction=%s state=%s event_id=%s",
                self.venue,
                record.get("symbol"),
                record.get("timeframe"),
                record.get("pattern"),
                record.get("direction"),
                record.get("record_type"),
                event_id,
            )
        return len(pending)

    def observe(self) -> int:
        """Detect patterns from the existing local stream cache; no network I/O.

        Existence checks are batched once per cycle, avoiding one Postgres
        read for every candidate in a busy market.
        """
        if self.store is None or self.stream is None:
            return 0
        getter = getattr(self.stream, "get_kline_history", None)
        if not callable(getter):
            return 0
        candidates: dict[str, dict[str, Any]] = {}
        for symbol in self.symbols:
            for timeframe in _SUPPORTED_TIMEFRAMES:
                try:
                    rows = getter(symbol, timeframe, _HISTORY_LIMIT[timeframe]) or []
                except Exception:
                    self.logger.exception(
                        "[PAPER-PRICE-ACTION] local history read failed venue=%s symbol=%s timeframe=%s",
                        self.venue, symbol, timeframe,
                    )
                    continue
                analysis = analyze_price_action_patterns(
                    rows,
                    symbol=symbol,
                    timeframe=timeframe,
                )
                for event in analysis.get("patterns", []):
                    event_id = str(event.get("event_id") or "").strip()
                    if event_id:
                        candidates[event_id] = dict(event)

        if not candidates:
            with self._lock:
                self._cycles += 1
            return 0

        unseen = []
        with self._lock:
            unseen = [
                event_id for event_id in candidates
                if event_id not in self._known_ids
            ]
        if not unseen:
            with self._lock:
                self._cycles += 1
            return 0

        identity_keys = [self._store_identity(event_id) for event_id in unseen]
        existing = self.store.existing_identity_keys(identity_keys)
        if getattr(self.store, "last_error", None):
            self.logger.error(
                "[PAPER-PRICE-ACTION] batched identity lookup failed venue=%s candidate_count=%d error=%s",
                self.venue, len(identity_keys), self.store.last_error,
            )
            with self._lock:
                self._cycles += 1
            return 0

        detected = self._persist_new_events(
            [candidates[event_id] for event_id in unseen],
            existing_keys=existing,
        )
        with self._lock:
            self._cycles += 1
        return detected

    def advance(self) -> int:
        """Advance watches in groups so each symbol/timeframe cache is read once."""
        if self.store is None or self.stream is None:
            return 0
        with self._lock:
            active = list(self._active.items())
        grouped: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for event_id, watch in active:
            grouped[(str(watch.get("symbol") or "").upper(), str(watch.get("timeframe") or "").lower())].append((event_id, watch))

        completed = 0
        pending_finals: list[tuple[str, str, str, dict[str, Any]]] = []
        for (symbol, timeframe), watches in grouped.items():
            getter = getattr(self.stream, "get_kline_history", None)
            if not callable(getter):
                continue
            try:
                candles = getter(symbol, timeframe, _HISTORY_LIMIT.get(timeframe, 60)) or []
            except Exception:
                self.logger.exception(
                    "[PAPER-PRICE-ACTION] forward history read failed venue=%s symbol=%s timeframe=%s",
                    self.venue, symbol, timeframe,
                )
                continue
            for event_id, previous in watches:
                try:
                    updated, changed = advance_pattern_watch(previous, candles)
                except Exception:
                    self.logger.exception(
                        "[PAPER-PRICE-ACTION] forward watch failed venue=%s event_id=%s",
                        self.venue, event_id,
                    )
                    continue
                if not changed:
                    continue
                if str(updated.get("record_type") or "").upper() == "FINAL":
                    pending_finals.append((event_id, symbol, timeframe, updated))
                else:
                    with self._lock:
                        self._active[event_id] = updated

        if pending_finals:
            batch_writer = getattr(self.store, "upsert_many", None)
            if callable(batch_writer):
                persisted = batch_writer([record for _event_id, _symbol, _timeframe, record in pending_finals])
                error = getattr(self.store, "last_error", None)
                if error or int(persisted or 0) != len(pending_finals):
                    reason = error or "FINAL_BATCH_UPSERT_COUNT_MISMATCH"
                    for event_id, _symbol, _timeframe, _record in pending_finals:
                        self.logger.error(
                            "[PAPER-PRICE-ACTION] FINAL persistence failed venue=%s event_id=%s error=%s",
                            self.venue,
                            event_id,
                            reason,
                        )
                    return completed
            else:
                successful = []
                for item in pending_finals:
                    event_id, _symbol, _timeframe, record = item
                    self.store.upsert(record)
                    if getattr(self.store, "last_error", None):
                        self.logger.error(
                            "[PAPER-PRICE-ACTION] FINAL persistence failed venue=%s event_id=%s error=%s",
                            self.venue,
                            event_id,
                            self.store.last_error,
                        )
                        continue
                    successful.append(item)
                pending_finals = successful

            with self._lock:
                for event_id, _symbol, _timeframe, updated in pending_finals:
                    self._active.pop(event_id, None)
                    self._completed += int(bool(updated.get("sample_eligible")))
                    self._excluded += int(not bool(updated.get("sample_eligible")))
            for event_id, symbol, timeframe, updated in pending_finals:
                completed += 1
                self.logger.info(
                    "[PAPER-PRICE-ACTION] FINAL venue=%s symbol=%s timeframe=%s pattern=%s direction=%s status=%s directional_return_after_cost=%s event_id=%s",
                    self.venue,
                    symbol,
                    timeframe,
                    updated.get("pattern"),
                    updated.get("direction"),
                    updated.get("status"),
                    updated.get("directional_return_after_estimated_cost_percent"),
                    event_id,
                )
        return completed

    def process_cycle(self) -> dict[str, int]:
        """Run detection then forward-path advancement for one venue cycle."""
        detected = self.observe()
        completed = self.advance()
        return {"detected": detected, "completed": completed}

    def read_all_records(self) -> list[dict[str, Any]]:
        if self.store is None:
            return []
        rows = self.store.read_all()
        if getattr(self.store, "last_error", None):
            raise RuntimeError("PAPER_PRICE_ACTION_PATTERN_REPORT_READ_FAILED")
        return [dict(row) for row in rows if isinstance(row, Mapping)]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "available": self.store is not None,
                "mode": "PAPER_ONLY",
                "venue": self.venue,
                "cycles": self._cycles,
                "detected_events": self._detected,
                "active_watches": len(self._active),
                "completed_samples": self._completed,
                "excluded_samples": self._excluded,
                "timeframes": list(_SUPPORTED_TIMEFRAMES),
                "market_data_reads": "LOCAL_STREAM_CACHE_ONLY",
                "trading_logic_changed": False,
            }


__all__ = [
    "TRIAL_NAME",
    "PaperPriceActionPatternRuntime",
    "advance_pattern_watch",
    "build_pattern_watch",
]
