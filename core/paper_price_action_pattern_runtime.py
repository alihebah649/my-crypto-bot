"""Venue-isolated Paper shadow runtime for confirmed price-action patterns.

The runtime reads only buffered, closed candles. It checkpoints event rows and
per-series scan cursors in one bounded transaction. It never submits orders or
changes a strategy.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from core.paper_price_action_patterns import analyze_price_action_patterns, closed_candles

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
    """One-venue pattern observer with restart-safe, batched evidence checkpoints.

    Candle analysis still runs on every market cycle. Only Neon persistence is
    coalesced into aligned 15-minute checkpoints. Each checkpoint stores the
    event changes and per-series candle cursors in one atomic upsert batch, so
    a restart can replay every candle newer than the last committed cursor.
    """

    PERSIST_INTERVAL_SECONDS = 900.0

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
        self._last_processed_open_time: dict[tuple[str, str], int] = {}
        self._pending_records: dict[str, dict[str, Any]] = {}
        self._pending_new_event_ids: set[str] = set()
        self._last_flush_slot = int(time.time() // self.PERSIST_INTERVAL_SECONDS)
        self._last_flush_attempt_slot = -1
        self._needs_initial_checkpoint = True
        self._restored = False
        self._cycles = 0
        self._detected = 0
        self._completed = 0
        self._excluded = 0
        self._scan_gaps = 0
        self._scan_gap_boundaries: set[tuple[str, str, int, int]] = set()
        self.restore()

    @staticmethod
    def _store_identity(event_id: str) -> str:
        return f"PATTERN:{event_id}"

    @staticmethod
    def _series_key(symbol: str, timeframe: str) -> tuple[str, str]:
        return str(symbol or "").strip().upper(), str(timeframe or "").strip().lower()

    @classmethod
    def _cursor_record_id(cls, venue: str) -> str:
        venue_key = str(venue or "UNKNOWN").strip().upper()
        return f"PATTERN_CURSOR_STATE:{venue_key}"

    def restore(self) -> int:
        """Restore active watches and one compact, venue-wide scan-cursor record."""
        if self.store is None or self._restored:
            return 0
        reader = getattr(self.store, "read_by_payload_values", None)
        if not callable(reader):
            self._restored = True
            return 0
        rows = reader("record_type", ["WATCH", "CURSOR_STATE"])
        error = getattr(self.store, "last_error", None)
        if error:
            self.logger.error(
                "[PAPER-PRICE-ACTION] restore failed venue=%s error=%s",
                self.venue,
                error,
            )
            return 0

        restored_watches = 0
        with self._lock:
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                record_type = str(row.get("record_type") or "").upper()
                if record_type == "CURSOR_STATE":
                    cursors = row.get("scan_cursors")
                    if isinstance(cursors, Mapping):
                        for raw_key, raw_cursor in cursors.items():
                            parts = str(raw_key).split("|", 1)
                            if len(parts) != 2:
                                continue
                            key = self._series_key(parts[0], parts[1])
                            cursor = _as_int(raw_cursor)
                            if key[0] and key[1] in _SUPPORTED_TIMEFRAMES and cursor is not None:
                                self._last_processed_open_time[key] = cursor
                    continue
                if record_type != "WATCH":
                    continue
                event_id = str(row.get("event_id") or "").strip()
                if not event_id:
                    continue
                self._active[event_id] = dict(row)
                self._known_ids.add(event_id)
                restored_watches += 1
            expected_cursors = {
                (symbol, timeframe)
                for symbol in self.symbols
                for timeframe in _SUPPORTED_TIMEFRAMES
            }
            self._needs_initial_checkpoint = not expected_cursors.issubset(
                set(self._last_processed_open_time)
            )
            self._restored = True

        self.logger.info(
            "[PAPER-PRICE-ACTION] restored venue=%s active_watches=%d scan_cursors=%d initial_checkpoint_required=%s",
            self.venue,
            restored_watches,
            len(self._last_processed_open_time),
            self._needs_initial_checkpoint,
        )
        return restored_watches

    def _queue_cursor(self, symbol: str, timeframe: str, open_time: int) -> None:
        """Advance the in-memory cursor; the complete map is queued once per cycle."""
        key = self._series_key(symbol, timeframe)
        self._last_processed_open_time[key] = int(open_time)

    def _queue_cursor_checkpoint(self) -> None:
        """Build one venue-wide checkpoint row for all symbol/timeframe cursors."""
        record_id = self._cursor_record_id(self.venue)
        scan_cursors = {
            f"{symbol}|{timeframe}": int(open_time)
            for (symbol, timeframe), open_time in sorted(self._last_processed_open_time.items())
        }
        if not scan_cursors:
            return
        self._pending_records[record_id] = {
            "schema_version": 1,
            "trial_name": TRIAL_NAME,
            "record_type": "CURSOR_STATE",
            "record_id": record_id,
            "venue": self.venue,
            "venue_mode": self.venue_mode,
            "scan_cursors": scan_cursors,
            "mode": "PAPER_ONLY",
            "trading_logic_changed": False,
        }

    def _queue_new_events(self, events: Mapping[str, Mapping[str, Any]]) -> int:
        detected = 0
        for event_id, event in events.items():
            identity = str(event_id or "").strip()
            if not identity or identity in self._known_ids:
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
                self._known_ids.add(identity)
                continue

            record_id = str(record["record_id"])
            self._known_ids.add(identity)
            self._pending_new_event_ids.add(identity)
            self._pending_records[record_id] = record
            if record["record_type"] == "WATCH":
                self._active[identity] = record
            self._detected += 1
            detected += 1
            self.logger.info(
                "[PAPER-PRICE-ACTION] detected venue=%s symbol=%s timeframe=%s pattern=%s direction=%s state=%s event_id=%s",
                self.venue,
                record.get("symbol"),
                record.get("timeframe"),
                record.get("pattern"),
                record.get("direction"),
                record.get("record_type"),
                identity,
            )
        return detected

    def _flush_pending(self, *, force: bool = False) -> bool:
        """Persist event changes and scan cursors together at a bounded cadence."""
        if self.store is None:
            return False
        slot = int(time.time() // self.PERSIST_INTERVAL_SECONDS)
        if not force and slot <= self._last_flush_slot:
            return False
        if slot <= self._last_flush_attempt_slot:
            return False

        with self._lock:
            pending = dict(self._pending_records)
            new_event_ids = set(self._pending_new_event_ids)
        if not pending:
            return False

        self._last_flush_attempt_slot = slot
        existing_keys: set[str] = set()
        if new_event_ids:
            checker = getattr(self.store, "existing_identity_keys", None)
            if callable(checker):
                identity_keys = [self._store_identity(event_id) for event_id in sorted(new_event_ids)]
                existing_keys = set(checker(identity_keys) or ())
                error = getattr(self.store, "last_error", None)
                if error:
                    self.logger.error(
                        "[PAPER-PRICE-ACTION] checkpoint identity lookup failed venue=%s candidate_count=%d error=%s",
                        self.venue,
                        len(identity_keys),
                        error,
                    )
                    return False

        # A replay can rediscover an event already finalized before the last
        # legacy cursor existed. Never replace that FINAL row with a new WATCH.
        for event_id in new_event_ids:
            if self._store_identity(event_id) not in existing_keys:
                continue
            record_id = self._store_identity(event_id)
            pending.pop(record_id, None)
            with self._lock:
                self._pending_records.pop(record_id, None)
                self._pending_new_event_ids.discard(event_id)
                self._known_ids.add(event_id)
                self._active.pop(event_id, None)

        batch_writer = getattr(self.store, "upsert_many", None)
        if not callable(batch_writer):
            self.logger.error(
                "[PAPER-PRICE-ACTION] checkpoint store lacks atomic upsert_many venue=%s",
                self.venue,
            )
            return False

        if pending:
            persisted = batch_writer(list(pending.values()))
            error = getattr(self.store, "last_error", None)
            if error or int(persisted or 0) != len(pending):
                reason = error or "CHECKPOINT_UPSERT_COUNT_MISMATCH"
                self.logger.error(
                    "[PAPER-PRICE-ACTION] checkpoint persistence failed venue=%s rows=%d error=%s",
                    self.venue,
                    len(pending),
                    reason,
                )
                return False

        committed_event_ids = {
            str(record.get("event_id") or "").strip()
            for record in pending.values()
            if record.get("event_id")
        }
        with self._lock:
            for record_id, record in pending.items():
                if self._pending_records.get(record_id) == record:
                    self._pending_records.pop(record_id, None)
            self._pending_new_event_ids.difference_update(committed_event_ids)
            self._last_flush_slot = slot
            self._needs_initial_checkpoint = False

        self.logger.info(
            "[PAPER-PRICE-ACTION] checkpoint committed venue=%s rows=%d event_rows=%d cursor_rows=%d interval_seconds=%.0f",
            self.venue,
            len(pending),
            sum(1 for row in pending.values() if row.get("record_type") in {"WATCH", "STRUCTURE", "FINAL"}),
            sum(1 for row in pending.values() if row.get("record_type") == "CURSOR_STATE"),
            self.PERSIST_INTERVAL_SECONDS,
        )
        return True

    def observe(self) -> int:
        """Capture every newly closed candle from local caches without per-cycle DB reads.

        For a new deployment or a series with no cursor, preserve the previous
        behavior by scanning its current bounded history once. After that, run
        the same analyzer at each newly closed candle prefix. This catches up
        after restart and prevents an event from disappearing behind the
        analyzer's latest-per-pattern window before it reaches the next DB
        checkpoint.
        """
        if self.store is None or self.stream is None:
            return 0
        if not self._restored:
            self.restore()
            if not self._restored:
                return 0
        getter = getattr(self.stream, "get_kline_history", None)
        if not callable(getter):
            return 0

        candidates: dict[str, dict[str, Any]] = {}
        cursor_advanced = False
        for symbol in self.symbols:
            for timeframe in _SUPPORTED_TIMEFRAMES:
                try:
                    raw_rows = getter(symbol, timeframe, _HISTORY_LIMIT[timeframe]) or []
                except Exception:
                    self.logger.exception(
                        "[PAPER-PRICE-ACTION] local history read failed venue=%s symbol=%s timeframe=%s",
                        self.venue,
                        symbol,
                        timeframe,
                    )
                    continue

                rows = closed_candles(raw_rows)
                if not rows:
                    continue

                series_key = self._series_key(symbol, timeframe)
                previous_time = self._last_processed_open_time.get(series_key)
                scan_indexes: list[int]
                if previous_time is None:
                    scan_indexes = [len(rows) - 1]
                else:
                    scan_indexes = [
                        index
                        for index, row in enumerate(rows)
                        if int(row["open_time"]) > previous_time
                    ]

                if not scan_indexes:
                    continue

                last_scanned_time = previous_time
                interval_ms = _INTERVAL_MS[timeframe]
                # Determine the latest contiguous candle segment for every
                # prefix, including gaps already present in the local cache.
                # Otherwise the first scan after startup could bridge an old
                # gap even though no new gap occurred after the saved cursor.
                segment_starts: list[int] = []
                segment_start_index = 0
                for row_index, row in enumerate(rows):
                    if (
                        row_index > 0
                        and int(row["open_time"]) - int(rows[row_index - 1]["open_time"])
                        > int(interval_ms * 1.5)
                    ):
                        segment_start_index = row_index
                        previous_candle_time = int(rows[row_index - 1]["open_time"])
                        gap_key = (symbol, timeframe, previous_candle_time, int(row["open_time"]))
                        if gap_key not in self._scan_gap_boundaries:
                            self._scan_gap_boundaries.add(gap_key)
                            self._scan_gaps += 1
                            self.logger.warning(
                                "[PAPER-PRICE-ACTION-SCAN-GAP] venue=%s symbol=%s timeframe=%s previous_open_time_ms=%d next_open_time_ms=%d; restarting pattern context after gap",
                                self.venue,
                                symbol,
                                timeframe,
                                previous_candle_time,
                                int(row["open_time"]),
                            )
                    segment_starts.append(segment_start_index)

                for index in scan_indexes:
                    candle_time = int(rows[index]["open_time"])
                    if (
                        last_scanned_time is not None
                        and candle_time - last_scanned_time > int(interval_ms * 1.5)
                    ):
                        gap_key = (symbol, timeframe, int(last_scanned_time), candle_time)
                        if gap_key not in self._scan_gap_boundaries:
                            self._scan_gap_boundaries.add(gap_key)
                            self._scan_gaps += 1
                            self.logger.warning(
                                "[PAPER-PRICE-ACTION-SCAN-GAP] venue=%s symbol=%s timeframe=%s previous_open_time_ms=%d next_open_time_ms=%d; restarting pattern context after gap",
                                self.venue,
                                symbol,
                                timeframe,
                                last_scanned_time,
                                candle_time,
                            )
                    analysis = analyze_price_action_patterns(
                        rows[segment_starts[index]: index + 1],
                        symbol=symbol,
                        timeframe=timeframe,
                    )
                    for event in analysis.get("patterns", []):
                        event_id = str(event.get("event_id") or "").strip()
                        if event_id:
                            candidates.setdefault(event_id, dict(event))
                    last_scanned_time = candle_time

                if last_scanned_time is not None:
                    self._queue_cursor(symbol, timeframe, last_scanned_time)
                    cursor_advanced = True

        if cursor_advanced:
            self._queue_cursor_checkpoint()

        detected = self._queue_new_events(candidates)
        with self._lock:
            self._cycles += 1
        self._flush_pending(force=self._needs_initial_checkpoint)
        return detected

    def advance(self) -> int:
        """Advance active watches in memory; persist completed updates at checkpoints."""
        if self.store is None or self.stream is None:
            return 0
        with self._lock:
            active = list(self._active.items())
        grouped: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for event_id, watch in active:
            grouped[
                (
                    str(watch.get("symbol") or "").upper(),
                    str(watch.get("timeframe") or "").lower(),
                )
            ].append((event_id, watch))

        completed = 0
        for (symbol, timeframe), watches in grouped.items():
            getter = getattr(self.stream, "get_kline_history", None)
            if not callable(getter):
                continue
            try:
                candles = getter(symbol, timeframe, _HISTORY_LIMIT.get(timeframe, 60)) or []
            except Exception:
                self.logger.exception(
                    "[PAPER-PRICE-ACTION] forward history read failed venue=%s symbol=%s timeframe=%s",
                    self.venue,
                    symbol,
                    timeframe,
                )
                continue

            for event_id, previous in watches:
                try:
                    updated, changed = advance_pattern_watch(previous, candles)
                except Exception:
                    self.logger.exception(
                        "[PAPER-PRICE-ACTION] forward watch failed venue=%s event_id=%s",
                        self.venue,
                        event_id,
                    )
                    continue
                if not changed:
                    continue

                record_id = self._store_identity(event_id)
                if str(updated.get("record_type") or "").upper() == "FINAL":
                    with self._lock:
                        self._active.pop(event_id, None)
                        self._pending_records[record_id] = updated
                        self._completed += int(bool(updated.get("sample_eligible")))
                        self._excluded += int(not bool(updated.get("sample_eligible")))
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
                else:
                    with self._lock:
                        self._active[event_id] = updated
                        if record_id in self._pending_records:
                            self._pending_records[record_id] = updated

        self._flush_pending(force=self._needs_initial_checkpoint)
        return completed

    def process_cycle(self) -> dict[str, int]:
        """Run incremental detection then forward-path advancement for one venue cycle."""
        detected = self.observe()
        completed = self.advance()
        return {"detected": detected, "completed": completed}

    def read_all_records(self) -> list[dict[str, Any]]:
        if self.store is None:
            return []
        rows = self.store.read_all()
        if getattr(self.store, "last_error", None):
            raise RuntimeError("PAPER_PRICE_ACTION_PATTERN_REPORT_READ_FAILED")
        return [
            dict(row)
            for row in rows
            if isinstance(row, Mapping)
            and str(row.get("record_type") or "").upper() in {"WATCH", "FINAL", "STRUCTURE"}
        ]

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
                "persistence_interval_seconds": self.PERSIST_INTERVAL_SECONDS,
                "pending_persistence_records": len(self._pending_records),
                "scan_cursor_count": len(self._last_processed_open_time),
                "scan_gap_count": self._scan_gaps,
                "trading_logic_changed": False,
            }


__all__ = [
    "TRIAL_NAME",
    "PaperPriceActionPatternRuntime",
    "advance_pattern_watch",
    "build_pattern_watch",
]
