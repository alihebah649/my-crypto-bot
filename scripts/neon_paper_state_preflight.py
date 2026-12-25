#!/usr/bin/env python3
"""Read-only preflight for the durable Paper runtime tables in Neon/Postgres.

This command never creates tables, writes rows, or prints connection details.
Run it in the MAIN service environment before enabling the Neon-backed runtime.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

from trade_manager_history_record import PositionHistoryRecord


REQUIRED_TABLES = {
    "paper_runtime_state",
    "paper_position_history",
    "paper_position_history_meta",
}
HISTORY_BATCH_SIZE = 500


def _state_key(override: str | None = None) -> str:
    """Resolve one isolated runtime key; an explicit CLI key takes precedence."""
    if override is not None:
        return str(override).strip()
    return str(
        os.getenv("PAPER_RUNTIME_STATE_KEY")
        or os.getenv("RENDER_SERVICE_ID")
        or os.getenv("PAPER_VENUE_MODE")
        or "MAIN"
    ).strip()


def _closed_positions(payload: dict[str, Any]) -> list[dict[str, Any]]:
    position_state = payload.get("position_state")
    if not isinstance(position_state, dict):
        raise ValueError("runtime position_state is missing or invalid")
    positions = position_state.get("positions")
    if not isinstance(positions, list):
        raise ValueError("runtime positions list is missing or invalid")
    cutoff = time.time() - 40 * 24 * 60 * 60
    result: list[dict[str, Any]] = []
    for position in positions:
        if not isinstance(position, dict):
            raise ValueError("runtime position contains a non-object")
        status = position.get("status")
        if isinstance(status, dict):
            status = str(status.get("__enum__", "")).rsplit(":", 1)[-1]
        status = str(status or "").rsplit(":", 1)[-1].upper()
        if status != "CLOSED":
            continue
        try:
            closed_at = float(position.get("closed_at") or position.get("opened_at") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("closed position timestamp is invalid") from exc
        if closed_at >= cutoff:
            position_id = str(position.get("position_id") or "").strip()
            if not position_id:
                raise ValueError("recent closed position has no identity")
            result.append(position)
    return result


def _validate_history_rows(
    cursor: Any,
    recent_ids: set[str],
    record_type: Any,
    batch_size: int = HISTORY_BATCH_SIZE,
) -> tuple[int, list[str]]:
    """Validate an ordered server-side cursor without retaining the full archive."""
    actual_count = 0
    previous_row_id: str | None = None

    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            break
        for raw_row_id, raw_record in batch:
            row_id = str(raw_row_id or "").strip()
            if isinstance(raw_record, str):
                raw_record = json.loads(raw_record)
            if not row_id or not isinstance(raw_record, dict):
                raise ValueError("history row identity or payload is invalid")
            if str(raw_record.get("position_id") or "").strip() != row_id:
                raise ValueError("history row identity mismatch")
            # The SQL query orders by position_id, so duplicate identities are adjacent.
            if row_id == previous_row_id:
                raise ValueError("duplicate history identity")

            normalized_record = dict(raw_record)
            entry_metadata = normalized_record.get("entry_metadata")
            if not isinstance(entry_metadata, dict):
                entry_metadata = {}
            normalized_record.setdefault(
                "entry_context",
                dict(entry_metadata.get("entry_context", {})),
            )
            validated_record = record_type(**normalized_record)
            if validated_record.position_id != row_id:
                raise ValueError("validated history identity mismatch")

            previous_row_id = row_id
            recent_ids.discard(row_id)
            actual_count += 1

    return actual_count, sorted(recent_ids)


def run_preflight(*, state_key: str | None = None) -> tuple[int, dict[str, Any]]:
    dsn = str(
        os.getenv("PAPER_EVIDENCE_DATABASE_URL")
        or os.getenv("DATABASE_URL")
        or ""
    ).strip()
    key = _state_key(state_key)
    if not dsn:
        return 3, {"status": "BLOCKED", "reason": "DATABASE_URL_NOT_CONFIGURED", "read_only": True}
    if not key:
        return 3, {"status": "BLOCKED", "reason": "PAPER_RUNTIME_STATE_KEY_EMPTY", "read_only": True}

    try:
        import psycopg
    except ImportError:
        return 3, {"status": "BLOCKED", "reason": "PSYCOPG_NOT_INSTALLED", "read_only": True}

    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            # Must be the first statement: all following checks are read-only.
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
            missing = sorted(REQUIRED_TABLES - present)
            if missing:
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": "RUNTIME_SCHEMA_INCOMPLETE",
                    "missing_tables": missing,
                    "state_key": key,
                    "read_only": True,
                }

            state_row = conn.execute(
                """
                SELECT schema_version, payload
                FROM paper_runtime_state
                WHERE state_key = %s
                """,
                (key,),
            ).fetchone()
            if not state_row:
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": "RUNTIME_STATE_ROW_MISSING",
                    "state_key": key,
                    "read_only": True,
                }

            schema_version, payload = state_row
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                raise ValueError("runtime payload is not an object")
            if int(schema_version) != 1 or payload.get("schema_version") != 1:
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": "RUNTIME_SCHEMA_VERSION_UNSUPPORTED",
                    "state_key": key,
                    "database_schema_version": int(schema_version),
                    "payload_schema_version": payload.get("schema_version"),
                    "read_only": True,
                }
            if not isinstance(payload.get("paper_account_state"), dict):
                raise ValueError("runtime paper account state is missing or invalid")

            manifest = conn.execute(
                """
                SELECT complete, record_count
                FROM paper_position_history_meta
                WHERE state_key = %s
                """,
                (key,),
            ).fetchone()
            if not manifest:
                conn.rollback()
                return 2, {
                    "status": "BLOCKED",
                    "reason": "HISTORY_MANIFEST_MISSING",
                    "state_key": key,
                    "read_only": True,
                }

            complete, expected_count = bool(manifest[0]), int(manifest[1])
            recent_closed = _closed_positions(payload)
            recent_ids = {
                str(position["position_id"]).strip()
                for position in recent_closed
            }

            # Named cursors stream rows from PostgreSQL in bounded batches.
            with conn.cursor(name="paper_history_preflight") as history_cursor:
                history_cursor.execute(
                    """
                    SELECT position_id, payload
                    FROM paper_position_history
                    WHERE state_key = %s
                    ORDER BY position_id
                    """,
                    (key,),
                )
                actual_count, missing_recent = _validate_history_rows(
                    history_cursor,
                    recent_ids,
                    PositionHistoryRecord,
                )
            conn.rollback()

        if not complete or expected_count != actual_count:
            return 2, {
                "status": "BLOCKED",
                "reason": "HISTORY_ARCHIVE_INCOMPLETE",
                "state_key": key,
                "manifest_complete": complete,
                "expected_history_rows": expected_count,
                "actual_history_rows": actual_count,
                "read_only": True,
            }

        if missing_recent:
            return 2, {
                "status": "BLOCKED",
                "reason": "RECENT_CLOSED_POSITIONS_MISSING_FROM_ARCHIVE",
                "state_key": key,
                "recent_closed_positions": len(recent_closed),
                "missing_recent_archive_records": len(missing_recent),
                "read_only": True,
            }

        active_positions = 0
        raw_positions = payload["position_state"]["positions"]
        for position in raw_positions:
            status = position.get("status")
            if isinstance(status, dict):
                status = str(status.get("__enum__", "")).rsplit(":", 1)[-1]
            if str(status or "").rsplit(":", 1)[-1].upper() not in {"CLOSED", "CANCELLED"}:
                active_positions += 1

        return 0, {
            "status": "PASS",
            "reason": "NEON_PAPER_STATE_AND_HISTORY_READ_ONLY_CHECKS_PASSED",
            "state_key": key,
            "runtime_schema_version": int(schema_version),
            "history_manifest_complete": complete,
            "history_rows": actual_count,
            "recent_closed_positions_in_runtime_snapshot": len(recent_closed),
            "active_positions_in_runtime_snapshot": active_positions,
            "read_only": True,
        }
    except Exception as exc:
        # Do not print exception text: database drivers may include the DSN.
        return 3, {
            "status": "BLOCKED",
            "reason": "DATABASE_PREFLIGHT_FAILED",
            "error_type": type(exc).__name__,
            "read_only": True,
            "credentials_suppressed": True,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Read-only preflight for exactly one Paper runtime state key."
    )
    parser.add_argument(
        "--state-key",
        help=(
            "Explicit isolated key to inspect (for example MAIN, or the exact "
            "BYBIT/OKX runtime key). If omitted, use runtime environment precedence."
        ),
    )
    args = parser.parse_args()
    exit_code, report = run_preflight(state_key=args.state_key)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    sys.exit(exit_code)
