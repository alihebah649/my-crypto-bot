"""Read-only reconciliation of Paper outcome evidence against closed positions.

MAIN uses the durable paper_position_history archive. Hosted BYBIT/OKX labs
retain the recent closed-position window in their own PAPER_LAB_STATE snapshots.
This module is pure and never reads configuration or performs database I/O.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any


_REQUIRED_NUMERIC_PAIRS = {
    "quantity": ("quantity", "quantity"),
    "entry_price": ("entry_price", "entry_price"),
    "highest_price": ("highest_price", "highest_price"),
    "max_profit_percent": ("max_profit_percent", "max_profit_percent"),
    "gross_pnl": ("gross_pnl", "gross_pnl"),
    "realized_pnl": ("realized_pnl", "realized_pnl"),
    "fees": ("total_fees", "fees"),
    "opened_at": ("opened_at", "opened_at"),
    "closed_at": ("closed_at", "closed_at"),
}
_OPTIONAL_NUMERIC_PAIRS = {
    "stop_loss": ("stop_loss", "stop_loss"),
    "take_profit": ("take_profit", "take_profit"),
}
_MONEY_FIELDS = {"gross_pnl", "realized_pnl", "fees"}
_TIME_FIELDS = {"opened_at", "closed_at"}


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and result not in (float("inf"), float("-inf")) else None


def _epoch(value: Any) -> float | None:
    numeric = _number(value)
    if numeric is not None:
        return numeric if numeric > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        result = parsed.timestamp()
        return result if result > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _enum_label(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("__enum__", "")
    return str(getattr(value, "name", value) or "").rsplit(":", 1)[-1].strip().upper()


def _valid_recent_records(records: list[Mapping[str, Any]], cutoff: float, now: float):
    recent: dict[str, dict[str, Any]] = {}
    invalid = 0
    duplicates = 0
    for raw in records:
        if not isinstance(raw, Mapping):
            invalid += 1
            continue
        record = dict(raw)
        position_id = str(record.get("position_id") or "").strip()
        closed_at = _epoch(record.get("closed_at") or record.get("closed_at_utc"))
        if not position_id or not str(record.get("symbol") or "").strip() or closed_at is None:
            invalid += 1
            continue
        if closed_at > now + 300.0:
            invalid += 1
            continue
        if closed_at < cutoff:
            continue
        if position_id in recent:
            duplicates += 1
            continue
        recent[position_id] = record
    return recent, invalid, duplicates


def _same_value(field: str, archive_value: Any, outcome_value: Any) -> bool:
    if field == "symbol":
        return str(archive_value or "").strip().upper() == str(outcome_value or "").strip().upper()
    if field == "close_reason":
        left, right = _enum_label(archive_value), _enum_label(outcome_value)
        return bool(left and right and left == right)
    left = _number(archive_value)
    right = _number(outcome_value)
    if left is None or right is None:
        return archive_value is None and outcome_value is None and field in _OPTIONAL_NUMERIC_PAIRS
    if field in _TIME_FIELDS:
        return abs(left - right) <= 0.001
    if field in _MONEY_FIELDS:
        return abs(left - right) <= max(1e-8, max(abs(left), abs(right)) * 1e-8)
    return abs(left - right) <= max(1e-8, max(abs(left), abs(right)) * 1e-8)


def analyze_paper_outcome_archive_reconciliation(
    venue: str,
    archive_records: list[Mapping[str, Any]],
    outcome_rows: list[Mapping[str, Any]],
    *,
    now_epoch: float,
    window_days: int = 40,
    archive_total_records: int | None = None,
    outcome_total_records: int | None = None,
    preexisting_invalid_archive_records: int = 0,
) -> dict[str, Any]:
    """Compare recent CLOSED positions to their durable PAPER_OUTCOME rows.

    Outcome row shape is {"identity_key": str, "payload": dict}. Only recent
    rows are compared, because hosted-lab snapshots intentionally keep a
    40-day closed-position window while append-only outcome evidence can be
    older. No identifiers or payloads are included in the returned report.
    """
    venue_name = str(venue or "").strip().upper()
    if venue_name not in {"MAIN", "BYBIT", "OKX"}:
        raise ValueError("unsupported Paper venue")
    if int(window_days) < 1:
        raise ValueError("window_days must be positive")
    now = float(now_epoch)
    cutoff = now - int(window_days) * 86400.0

    archive_recent, invalid_archive, duplicate_archive = _valid_recent_records(
        archive_records, cutoff, now
    )
    invalid_archive += max(0, int(preexisting_invalid_archive_records))

    normalized_outcomes: list[dict[str, Any]] = []
    invalid_outcomes = 0
    wrong_venue = 0
    for row in outcome_rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("payload"), Mapping):
            invalid_outcomes += 1
            continue
        identity_key = str(row.get("identity_key") or "").strip()
        payload = dict(row["payload"])
        position_id = str(payload.get("position_id") or "").strip()
        if not position_id or identity_key != position_id:
            invalid_outcomes += 1
            continue
        if venue_name in {"BYBIT", "OKX"}:
            expected_mode = f"{venue_name}_HOSTED_PAPER_LAB"
            if (
                str(payload.get("venue") or "").strip().upper() != venue_name
                or str(payload.get("venue_mode") or "").strip().upper() != expected_mode
            ):
                wrong_venue += 1
                continue
        else:
            mode = str(payload.get("venue_mode") or "UNKNOWN").strip().upper()
            if mode.startswith(("BYBIT_", "OKX_")):
                wrong_venue += 1
                continue
        normalized_outcomes.append(payload)

    outcome_recent, invalid_recent_outcomes, duplicate_outcomes = _valid_recent_records(
        normalized_outcomes, cutoff, now
    )
    invalid_outcomes += invalid_recent_outcomes

    common_ids = set(archive_recent).intersection(outcome_recent)
    missing_outcomes = set(archive_recent) - set(outcome_recent)
    outcomes_without_archive = set(outcome_recent) - set(archive_recent)

    mismatch_fields: Counter[str] = Counter()
    records_with_mismatch = 0
    for position_id in common_ids:
        archived = archive_recent[position_id]
        outcome = outcome_recent[position_id]
        fields_to_compare = dict(_REQUIRED_NUMERIC_PAIRS)
        fields_to_compare["symbol"] = ("symbol", "symbol")
        fields_to_compare["close_reason"] = ("close_reason", "close_reason")
        for field, (archive_key, outcome_key) in _OPTIONAL_NUMERIC_PAIRS.items():
            if archive_key in archived or outcome_key in outcome:
                fields_to_compare[field] = (archive_key, outcome_key)

        changed = []
        for field, (archive_key, outcome_key) in fields_to_compare.items():
            if not _same_value(field, archived.get(archive_key), outcome.get(outcome_key)):
                changed.append(field)
        if changed:
            records_with_mismatch += 1
            mismatch_fields.update(changed)

    archive_total = len(archive_records) if archive_total_records is None else int(archive_total_records)
    outcome_total = len(outcome_rows) if outcome_total_records is None else int(outcome_total_records)
    blocked = any((
        invalid_archive,
        duplicate_archive,
        invalid_outcomes,
        duplicate_outcomes,
        wrong_venue,
        missing_outcomes,
        outcomes_without_archive,
        records_with_mismatch,
    ))
    return {
        "status": "BLOCKED" if blocked else "PASS",
        "reason": (
            "PAPER_OUTCOME_ARCHIVE_RECONCILIATION_MISMATCH"
            if blocked
            else "PAPER_OUTCOME_ARCHIVE_RECONCILIATION_PASSED"
        ),
        "venue": venue_name,
        "window_days": int(window_days),
        "archive_total_records": archive_total,
        "outcome_total_records": outcome_total,
        "recent_closed_archive_records": len(archive_recent),
        "recent_outcome_records": len(outcome_recent),
        "matched_recent_positions": len(common_ids),
        "archive_positions_missing_outcomes": len(missing_outcomes),
        "outcomes_without_archive_positions": len(outcomes_without_archive),
        "records_with_field_mismatches": records_with_mismatch,
        "mismatch_field_counts": dict(sorted(mismatch_fields.items())),
        "invalid_archive_records": invalid_archive,
        "duplicate_archive_position_ids": duplicate_archive,
        "invalid_outcome_records": invalid_outcomes,
        "duplicate_outcome_position_ids": duplicate_outcomes,
        "wrong_venue_outcome_records": wrong_venue,
        "read_only": True,
    }


__all__ = ["analyze_paper_outcome_archive_reconciliation"]
