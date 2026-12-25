#!/usr/bin/env python3
"""Read-only reconciliation of Paper outcomes against all three Paper archives.

Requires PAPER_EVIDENCE_DATABASE_URL explicitly. Never falls back to
DATABASE_URL, creates schema, repairs records, or changes runtime state.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping
from typing import Any

from core.paper_outcome_archive_preflight import (
    analyze_paper_outcome_archive_reconciliation,
)
from core.paper_lab_state import PostgresPaperLabState
from core.postgres_evidence_store import PostgresEvidenceStore
from scripts.neon_paper_state_preflight import _state_key
from trade_manager_history_record import PositionHistoryRecord


REQUIRED_TABLES = {
    "paper_evidence",
    "paper_runtime_state",
    "paper_position_history",
    "paper_position_history_meta",
}
OUTCOME_TYPES = {
    "MAIN": "PAPER_OUTCOME",
    "BYBIT": "PAPER_OUTCOME_BYBIT_HOSTED_LAB",
    "OKX": "PAPER_OUTCOME_OKX_HOSTED_LAB",
}
LAB_STATE_TYPES = {
    "BYBIT": "PAPER_LAB_STATE_BYBIT",
    "OKX": "PAPER_LAB_STATE_OKX",
}
LAB_STATE_RECORD_ID = "paper_venue_lab_runtime_v1"


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise ValueError("stored payload must be a JSON object")
    return dict(value)


def _status_name(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("__enum__", "")
    return str(getattr(value, "name", value) or "").rsplit(":", 1)[-1].strip().upper()


def _closed_at(position: Mapping[str, Any]) -> float | None:
    value = position.get("closed_at")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result > 0 else None


def _load_main_recent_history(
    conn: Any,
    *,
    state_key: str,
    cutoff: float,
    now: float,
) -> tuple[list[dict[str, Any]], int, int, str | None]:
    manifest = conn.execute(
        """
        SELECT complete, record_count
        FROM paper_position_history_meta
        WHERE state_key = %s
        """,
        (state_key,),
    ).fetchone()
    if not manifest:
        return [], 0, 0, "MAIN_HISTORY_MANIFEST_MISSING"

    expected_count = int(manifest[1])
    actual_count_row = conn.execute(
        "SELECT COUNT(*) FROM paper_position_history WHERE state_key = %s",
        (state_key,),
    ).fetchone()
    actual_count = int(actual_count_row[0]) if actual_count_row else 0
    if not bool(manifest[0]) or expected_count != actual_count:
        return [], actual_count, 0, "MAIN_HISTORY_ARCHIVE_INCOMPLETE"

    recent_records: list[dict[str, Any]] = []
    invalid_count = 0
    seen: set[str] = set()
    with conn.cursor(name="paper_outcome_main_history") as cursor:
        cursor.execute(
            """
            SELECT position_id, payload
            FROM paper_position_history
            WHERE state_key = %s
            ORDER BY position_id
            """,
            (state_key,),
        )
        while True:
            batch = cursor.fetchmany(500)
            if not batch:
                break
            for raw_id, raw_payload in batch:
                try:
                    row_id = str(raw_id or "").strip()
                    record = _json_object(raw_payload)
                    normalized = dict(record)
                    payload_id = str(normalized.get("position_id") or "").strip()
                    if not row_id or payload_id != row_id or row_id in seen:
                        raise ValueError("history identity mismatch or duplicate")
                    normalized.setdefault(
                        "entry_context",
                        dict(normalized.get("entry_metadata", {}).get("entry_context", {})),
                    )
                    validated = PositionHistoryRecord(**normalized)
                    if validated.closed_at is None:
                        raise ValueError("closed archive record has no closed_at")
                    closed_at = float(validated.closed_at)
                    if closed_at > now + 300.0:
                        raise ValueError("future closed_at")
                    seen.add(row_id)
                    if closed_at >= cutoff:
                        recent_records.append(normalized)
                except Exception:
                    invalid_count += 1
    return recent_records, actual_count, invalid_count, None


def _read_evidence_rows(
    conn: Any,
    *,
    cutoff: float,
    now: float,
    main_outcome_type: str,
):
    outcome_types = dict(OUTCOME_TYPES)
    outcome_types["MAIN"] = str(main_outcome_type)
    evidence_types = sorted(set(outcome_types.values()) | set(LAB_STATE_TYPES.values()))
    grouped_outcomes: dict[str, list[dict[str, Any]]] = {venue: [] for venue in OUTCOME_TYPES}
    grouped_states: dict[str, list[dict[str, Any]]] = {venue: [] for venue in LAB_STATE_TYPES}
    outcome_totals = {venue: 0 for venue in OUTCOME_TYPES}
    invalid_outcomes = {venue: 0 for venue in OUTCOME_TYPES}
    invalid_states = {venue: 0 for venue in LAB_STATE_TYPES}

    with conn.cursor(name="paper_outcome_evidence_rows") as cursor:
        cursor.execute(
            """
            SELECT evidence_type, identity_key, payload
            FROM paper_evidence
            WHERE evidence_type = ANY(%s)
            ORDER BY id ASC
            """,
            (evidence_types,),
        )
        while True:
            batch = cursor.fetchmany(250)
            if not batch:
                break
            for evidence_type, identity_key, raw_payload in batch:
                kind = str(evidence_type or "")
                venue = next(
                    (name for name, value in outcome_types.items() if value == kind),
                    None,
                )
                state_venue = next(
                    (name for name, value in LAB_STATE_TYPES.items() if value == kind),
                    None,
                )
                try:
                    payload = _json_object(raw_payload)
                    if venue is not None:
                        outcome_totals[venue] += 1
                        try:
                            restored = PostgresEvidenceStore._restore_storage_record(payload)
                            grouped_outcomes[venue].append({
                                "identity_key": str(identity_key or ""),
                                "payload": restored,
                            })
                        except Exception:
                            invalid_outcomes[venue] += 1
                            grouped_outcomes[venue].append({
                                "identity_key": "",
                                "payload": None,
                            })
                    elif state_venue is not None:
                        try:
                            grouped_states[state_venue].append({
                                "identity_key": str(identity_key or ""),
                                "payload": payload,
                            })
                        except Exception:
                            invalid_states[state_venue] += 1
                except Exception:
                    if venue is not None:
                        outcome_totals[venue] += 1
                        invalid_outcomes[venue] += 1
                        grouped_outcomes[venue].append({
                            "identity_key": "",
                            "payload": None,
                        })
                    elif state_venue is not None:
                        invalid_states[state_venue] += 1

    return grouped_outcomes, grouped_states, outcome_totals, invalid_outcomes, invalid_states


def _load_lab_closed_positions(
    venue: str,
    state_rows: list[dict[str, Any]],
    *,
    cutoff: float,
    now: float,
) -> tuple[list[dict[str, Any]], int, str | None]:
    if len(state_rows) != 1:
        return [], 0, "LAB_STATE_SNAPSHOT_MISSING" if not state_rows else "LAB_STATE_SNAPSHOT_DUPLICATE"

    row = state_rows[0]
    payload = row.get("payload")
    if not isinstance(payload, Mapping):
        return [], 0, "LAB_STATE_SNAPSHOT_INVALID"
    record = dict(payload)
    try:
        if row.get("identity_key") != LAB_STATE_RECORD_ID:
            raise ValueError("lab state identity mismatch")
        if record.get("record_id") != LAB_STATE_RECORD_ID:
            raise ValueError("lab state record id mismatch")
        if type(record.get("schema_version")) is not int or record["schema_version"] != 1:
            raise ValueError("lab state schema unsupported")
        if str(record.get("venue") or "").strip().upper() != venue:
            raise ValueError("lab state venue mismatch")
        account, position_state = PostgresPaperLabState._decode_snapshot_payload(record)
        if not isinstance(account, dict) or not isinstance(position_state, dict):
            raise ValueError("lab state snapshot is incomplete")
        if type(position_state.get("version")) is not int or position_state["version"] != 1:
            raise ValueError("lab position snapshot schema unsupported")
        positions = position_state.get("positions")
        if not isinstance(positions, list):
            raise ValueError("lab positions must be a list")
    except Exception:
        return [], 0, "LAB_STATE_SNAPSHOT_INVALID"

    recent: list[dict[str, Any]] = []
    total_closed = 0
    seen: set[str] = set()
    for raw in positions:
        if not isinstance(raw, Mapping):
            return [], total_closed, "LAB_POSITION_RECORD_INVALID"
        position = dict(raw)
        position_id = str(position.get("position_id") or "").strip()
        if not position_id or position_id in seen:
            return [], total_closed, "LAB_POSITION_ID_MISSING_OR_DUPLICATE"
        seen.add(position_id)
        status = _status_name(position.get("status"))
        if status != "CLOSED":
            continue
        total_closed += 1
        closed_at = _closed_at(position)
        if closed_at is None or closed_at > now + 300.0:
            return [], total_closed, "LAB_CLOSED_POSITION_TIMESTAMP_INVALID"
        if closed_at >= cutoff:
            recent.append(position)
    return recent, total_closed, None


def run_preflight(
    *,
    state_key: str | None = None,
    window_days: int = 40,
) -> tuple[int, dict[str, Any]]:
    dsn = str(os.getenv("PAPER_EVIDENCE_DATABASE_URL") or "").strip()
    key = _state_key(state_key)
    if not dsn:
        return 3, {
            "status": "READ_ERROR",
            "reason": "PAPER_EVIDENCE_DATABASE_URL_NOT_CONFIGURED",
            "read_only": True,
        }
    if not key:
        return 3, {
            "status": "READ_ERROR",
            "reason": "PAPER_RUNTIME_STATE_KEY_EMPTY",
            "read_only": True,
        }
    if int(window_days) < 1 or int(window_days) > 400:
        return 3, {
            "status": "READ_ERROR",
            "reason": "WINDOW_DAYS_OUT_OF_RANGE",
            "read_only": True,
        }

    try:
        import psycopg
    except ImportError:
        return 3, {
            "status": "READ_ERROR",
            "reason": "PSYCOPG_NOT_INSTALLED",
            "read_only": True,
        }

    now = time.time()
    cutoff = now - int(window_days) * 86400.0
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            # First statement in the transaction. This connection cannot write.
            conn.execute("SET TRANSACTION READ ONLY")
            table_rows = conn.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_name = ANY(%s)
                """,
                (sorted(REQUIRED_TABLES),),
            ).fetchall()
            present = {str(row[0]) for row in table_rows}
            missing_tables = sorted(REQUIRED_TABLES - present)
            if missing_tables:
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": "PAPER_OUTCOME_ARCHIVE_SCHEMA_INCOMPLETE",
                    "missing_tables": missing_tables,
                    "read_only": True,
                }

            main_state = conn.execute(
                """
                SELECT schema_version, payload
                FROM paper_runtime_state
                WHERE state_key = %s
                """,
                (key,),
            ).fetchone()
            if not main_state:
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": "MAIN_RUNTIME_STATE_ROW_MISSING",
                    "state_key": key,
                    "read_only": True,
                }
            runtime_version = int(main_state[0])
            runtime_payload = _json_object(main_state[1])
            if (
                runtime_version != 1
                or runtime_payload.get("schema_version") != 1
                or not isinstance(runtime_payload.get("paper_account_state"), Mapping)
            ):
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": "MAIN_RUNTIME_STATE_INVALID",
                    "state_key": key,
                    "read_only": True,
                }

            main_archive, main_archive_total, main_invalid_archive, archive_error = (
                _load_main_recent_history(
                    conn,
                    state_key=key,
                    cutoff=cutoff,
                    now=now,
                )
            )
            if archive_error:
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": archive_error,
                    "state_key": key,
                    "read_only": True,
                }

            main_mode = str(os.getenv("PAPER_VENUE_MODE") or "MIXED").strip().upper()
            main_outcome_type = (
                "PAPER_OUTCOME" if main_mode == "MIXED"
                else f"PAPER_OUTCOME_{main_mode}"
            )
            (
                outcomes_by_venue,
                lab_states,
                outcome_totals,
                invalid_outcomes_from_decode,
                invalid_lab_states,
            ) = _read_evidence_rows(
                conn,
                cutoff=cutoff,
                now=now,
                main_outcome_type=main_outcome_type,
            )

            archive_inputs = {"MAIN": main_archive}
            archive_totals = {"MAIN": main_archive_total}
            invalid_archive_counts = {"MAIN": main_invalid_archive}
            state_errors: dict[str, str] = {}

            for venue in ("BYBIT", "OKX"):
                recent, total_closed, state_error = _load_lab_closed_positions(
                    venue,
                    lab_states[venue],
                    cutoff=cutoff,
                    now=now,
                )
                archive_inputs[venue] = recent
                archive_totals[venue] = total_closed
                invalid_archive_counts[venue] = 0
                if invalid_lab_states[venue]:
                    state_error = "LAB_STATE_SNAPSHOT_INVALID"
                if state_error:
                    state_errors[venue] = state_error

            conn.rollback()

        reports: dict[str, dict[str, Any]] = {}
        for venue in ("MAIN", "BYBIT", "OKX"):
            outcome_rows = list(outcomes_by_venue[venue])
            outcome_rows.extend(
                {"identity_key": "", "payload": None}
                for _ in range(invalid_outcomes_from_decode[venue])
            )
            report = analyze_paper_outcome_archive_reconciliation(
                venue,
                archive_inputs[venue],
                outcome_rows,
                now_epoch=now,
                window_days=int(window_days),
                archive_total_records=archive_totals[venue],
                outcome_total_records=outcome_totals[venue],
                preexisting_invalid_archive_records=invalid_archive_counts[venue],
            )
            if venue in state_errors:
                report["status"] = "BLOCKED"
                report["reason"] = state_errors[venue]
            reports[venue] = report

        blocked = any(report.get("status") != "PASS" for report in reports.values())
        return (2 if blocked else 0), {
            "status": "BLOCKED" if blocked else "PASS",
            "reason": (
                "PAPER_OUTCOME_ARCHIVE_RECONCILIATION_BLOCKED"
                if blocked
                else "PAPER_OUTCOME_ARCHIVE_RECONCILIATION_PASSED"
            ),
            "state_key": key,
            "window_days": int(window_days),
            "venues": reports,
            "read_only": True,
            "automatic_repair": False,
        }
    except Exception as exc:
        return 3, {
            "status": "READ_ERROR",
            "reason": "PAPER_OUTCOME_ARCHIVE_READ_FAILED",
            "error_type": type(exc).__name__,
            "read_only": True,
            "credentials_suppressed": True,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Read-only reconciliation of Paper outcomes and closed-position archives."
    )
    parser.add_argument(
        "--state-key",
        help="Exact MAIN runtime state key; if omitted, use runtime environment precedence.",
    )
    parser.add_argument("--window-days", type=int, default=40)
    args = parser.parse_args()
    exit_code, report = run_preflight(
        state_key=args.state_key,
        window_days=args.window_days,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    sys.exit(exit_code)
