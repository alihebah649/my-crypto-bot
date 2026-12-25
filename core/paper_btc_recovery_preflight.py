"""Read-only preflight for the MAIN BTC Recovery event-sequence index."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Mapping

from core.paper_btc_recovery_events import (
    EVIDENCE_TYPE,
    PaperBtcRecoveryEventLedger,
)

READY_FOR_INDEX = "READY_FOR_INDEX"
BLOCKED_DUPLICATE_SEQUENCE = "BLOCKED_DUPLICATE_SEQUENCE"
BLOCKED_INVALID_SEQUENCE = "BLOCKED_INVALID_SEQUENCE"
BLOCKED_HISTORY_INTEGRITY = "BLOCKED_HISTORY_INTEGRITY"
READ_ERROR = "READ_ERROR"


class _ValidationOnlyStore:
    last_error = None

    def read_all(self):
        return []

    def append(self, _record):
        raise RuntimeError("read-only validation store")


def analyze_btc_recovery_sequence_records(rows: Any) -> dict[str, Any]:
    """Validate already-read records without accessing a store or database."""
    empty = {
        "row_count": 0,
        "duplicate_sequences": [],
        "invalid_sequence_rows": 0,
        "missing_sequences": 0,
        "sequence_gaps": [],
        "sequence_gap_count": 0,
        "sequence_gaps_truncated": False,
        "duplicate_event_ids": 0,
        "duplicate_capture_ids": 0,
        "history_errors": [],
    }
    if not isinstance(rows, (list, tuple)):
        return {
            "status": BLOCKED_HISTORY_INTEGRITY,
            **empty,
            "history_errors": [
                "History records must be a list; a missing result is not an empty history."
            ],
        }

    result = dict(empty)
    result["row_count"] = len(rows)
    sequence_counts: dict[int, int] = defaultdict(int)
    valid_sequences: list[int] = []
    event_ids: list[str] = []
    capture_ids: list[str] = []
    validator = PaperBtcRecoveryEventLedger(_ValidationOnlyStore())

    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            result["invalid_sequence_rows"] += 1
            result["history_errors"].append(
                f"Row {index + 1}: record is not an object."
            )
            continue
        seq = row.get("event_sequence")
        if seq is None:
            result["missing_sequences"] += 1
            result["invalid_sequence_rows"] += 1
        elif isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            result["invalid_sequence_rows"] += 1
        else:
            valid_sequences.append(seq)
            sequence_counts[seq] += 1

        if isinstance(row.get("event_id"), str) and row["event_id"]:
            event_ids.append(row["event_id"])
        if isinstance(row.get("capture_id"), str) and row["capture_id"]:
            capture_ids.append(row["capture_id"])
        try:
            validator._validate_stored_event(row)
        except Exception as exc:
            result["history_errors"].append(
                f"Row {index + 1}: {type(exc).__name__}."
            )

    result["duplicate_sequences"] = [
        {"sequence": seq, "count": count}
        for seq, count in sorted(sequence_counts.items())
        if count > 1
    ]
    result["duplicate_event_ids"] = sum(
        count - 1 for count in Counter(event_ids).values() if count > 1
    )
    result["duplicate_capture_ids"] = sum(
        count - 1 for count in Counter(capture_ids).values() if count > 1
    )

    unique = sorted(set(valid_sequences))
    gaps: list[int] = []
    gap_count = 0
    if unique:
        if unique[0] > 1:
            gap_count += unique[0] - 1
            gaps.extend(range(1, min(unique[0], 1001)))
        for left, right in zip(unique, unique[1:]):
            missing = right - left - 1
            if missing > 0:
                gap_count += missing
                remaining = max(0, 1000 - len(gaps))
                if remaining:
                    gaps.extend(
                        range(left + 1, min(right, left + 1 + remaining))
                    )
    result["sequence_gaps"] = gaps
    result["sequence_gap_count"] = gap_count
    result["sequence_gaps_truncated"] = gap_count > len(gaps)

    if not result["history_errors"] and not result["invalid_sequence_rows"]:
        try:
            events = [validator._validate_stored_event(row) for row in rows]
            events.sort(key=lambda event: event["event_sequence"])
            if [event["event_sequence"] for event in events] != list(
                range(1, len(events) + 1)
            ):
                result["history_errors"].append(
                    "Event sequence is not contiguous from 1."
                )
            times = [event["event_at_ms"] for event in events]
            if times != sorted(times):
                result["history_errors"].append(
                    "Event timestamps are not chronological."
                )
            phases: dict[str, str] = {}
            for event in events:
                validator._set_phase(event, phases=phases)
        except Exception as exc:
            result["history_errors"].append(
                f"Lifecycle validation failed: {type(exc).__name__}."
            )

    if result["duplicate_sequences"]:
        status = BLOCKED_DUPLICATE_SEQUENCE
    elif result["invalid_sequence_rows"]:
        status = BLOCKED_INVALID_SEQUENCE
    elif (
        result["history_errors"]
        or result["sequence_gaps"]
        or result["duplicate_event_ids"]
        or result["duplicate_capture_ids"]
    ):
        status = BLOCKED_HISTORY_INTEGRITY
    else:
        status = READY_FOR_INDEX
    return {"status": status, **result}


def analyze_btc_recovery_sequence_preflight(store: Any) -> dict[str, Any]:
    """Read once through read_all_readonly(), then validate the complete history.

    Generic read_all() is deliberately not accepted: PostgresEvidenceStore's
    normal read path may initialize schema and create indexes on first use.
    """
    empty = {
        "row_count": 0,
        "duplicate_sequences": [],
        "invalid_sequence_rows": 0,
        "missing_sequences": 0,
        "sequence_gaps": [],
        "sequence_gap_count": 0,
        "sequence_gaps_truncated": False,
        "duplicate_event_ids": 0,
        "duplicate_capture_ids": 0,
        "history_errors": [],
    }
    if (
        store is None
        or getattr(store, "evidence_type", None) != EVIDENCE_TYPE
        or not callable(getattr(store, "read_all_readonly", None))
    ):
        return {
            "status": READ_ERROR,
            **empty,
            "history_errors": [
                "A BTC Recovery store with an explicit read-only read method is required."
            ],
        }
    try:
        rows = store.read_all_readonly()
        if getattr(store, "last_error", None):
            raise RuntimeError("read error")
        return analyze_btc_recovery_sequence_records(rows)
    except Exception:
        return {
            "status": READ_ERROR,
            **empty,
            "history_errors": ["Unable to read BTC Recovery event history."],
        }
