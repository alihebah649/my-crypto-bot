#!/usr/bin/env python3
"""Read-only continuity preflight for MAIN, BYBIT, and OKX Paper wallets.

The command never creates tables, restores state into a running adapter,
updates evidence, or writes Paper positions. MAIN is read from the runtime
snapshot tables; BYBIT and OKX are read from their isolated paper_evidence rows.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from typing import Any, Mapping

from core.paper_execution_adapter import PaperExecutionAdapter
from core.paper_lab_state import PostgresPaperLabState
from scripts.neon_paper_state_preflight import (
    HISTORY_BATCH_SIZE,
    REQUIRED_TABLES as MAIN_REQUIRED_TABLES,
    _closed_positions,
    _state_key,
    _validate_history_rows,
)
from trade_manager.repository import PositionRepository


LAB_VENUES = ("BYBIT", "OKX")
LAB_RECORD_ID = "paper_venue_lab_runtime_v1"
REQUIRED_TABLES = set(MAIN_REQUIRED_TABLES) | {"paper_evidence"}


class PreflightBlocked(RuntimeError):
    """A durable snapshot is absent or fails integrity checks."""

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details


def _json_object(value: Any, *, label: str) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _fingerprint(venue: str, account: Mapping[str, Any], positions: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {"venue": venue, "account": account, "positions": positions},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_portfolio_snapshot(
    venue: str,
    account_payload: Any,
    position_payload: Any,
) -> dict[str, Any]:
    account = _json_object(account_payload, label=f"{venue} account snapshot")
    positions = _json_object(position_payload, label=f"{venue} position snapshot")

    # These objects are created only in memory, with no state_path and no
    # external adapter/database. Their restore methods validate the same
    # durable shapes used by the Paper runtime without changing live state.
    try:
        configured_fee = float(account.get("fee_rate", 0.001))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{venue} fee_rate is invalid") from exc
    adapter = PaperExecutionAdapter(initial_cash=0.0, fee_rate=configured_fee)
    adapter.restore_snapshot(account)

    repository = PositionRepository()
    repository.restore_snapshot(positions)
    all_positions = repository.get_all()
    return {
        "cash": float(adapter.balance.cash),
        "reserved": float(adapter.balance.reserved),
        "asset_count": len(adapter.balance.assets),
        "position_count": len(all_positions),
        "open_position_count": len(repository.get_open_positions()),
        "state_fingerprint_sha256": _fingerprint(venue, account, positions),
    }


def _main_report(conn: Any, state_key: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT schema_version, payload
        FROM paper_runtime_state
        WHERE state_key = %s
        """,
        (state_key,),
    ).fetchone()
    if not row:
        raise PreflightBlocked("MAIN_RUNTIME_STATE_MISSING", state_key=state_key)

    schema_version, raw_payload = row
    payload = _json_object(raw_payload, label="MAIN runtime payload")
    if int(schema_version) != 1 or payload.get("schema_version") != 1:
        raise PreflightBlocked(
            "MAIN_RUNTIME_SCHEMA_UNSUPPORTED",
            state_key=state_key,
            database_schema_version=int(schema_version),
            payload_schema_version=payload.get("schema_version"),
        )

    account = payload.get("paper_account_state")
    position_state = payload.get("position_state")
    if not isinstance(account, dict) or not isinstance(position_state, dict):
        raise ValueError("MAIN runtime account or position state is missing")
    raw_positions = position_state.get("positions")
    if not isinstance(raw_positions, list):
        raise ValueError("MAIN runtime positions list is missing")

    summary = _validate_portfolio_snapshot("MAIN", account, position_state)

    manifest = conn.execute(
        """
        SELECT complete, record_count
        FROM paper_position_history_meta
        WHERE state_key = %s
        """,
        (state_key,),
    ).fetchone()
    if not manifest:
        raise PreflightBlocked("MAIN_HISTORY_MANIFEST_MISSING", state_key=state_key)

    complete, expected_count = bool(manifest[0]), int(manifest[1])
    recent_closed = _closed_positions(payload)
    recent_ids = {
        str(position["position_id"]).strip()
        for position in recent_closed
    }
    with conn.cursor(name="paper_venue_restore_main_history") as history_cursor:
        history_cursor.execute(
            """
            SELECT position_id, payload
            FROM paper_position_history
            WHERE state_key = %s
            ORDER BY position_id
            """,
            (state_key,),
        )
        actual_count, missing_recent = _validate_history_rows(
            history_cursor,
            recent_ids,
            __import__(
                "trade_manager_history_record",
                fromlist=["PositionHistoryRecord"],
            ).PositionHistoryRecord,
            batch_size=HISTORY_BATCH_SIZE,
        )

    if not complete or expected_count != actual_count:
        raise PreflightBlocked(
            "MAIN_HISTORY_ARCHIVE_INCOMPLETE",
            state_key=state_key,
            manifest_complete=complete,
            expected_history_rows=expected_count,
            actual_history_rows=actual_count,
        )
    if missing_recent:
        raise PreflightBlocked(
            "MAIN_RECENT_CLOSED_POSITIONS_MISSING_FROM_ARCHIVE",
            state_key=state_key,
            missing_recent_archive_records=len(missing_recent),
        )

    return {
        "status": "PASS",
        "state_key": state_key,
        "history_manifest_complete": complete,
        "history_rows": actual_count,
        "recent_closed_positions_in_runtime_snapshot": len(recent_closed),
        **summary,
    }


def _lab_report(rows: list[Any], venue: str) -> dict[str, Any]:
    evidence_type = f"PAPER_LAB_STATE_{venue}"
    if len(rows) != 1:
        raise PreflightBlocked(
            "LAB_STATE_MISSING" if not rows else "LAB_STATE_ROW_COUNT_INVALID",
            venue=venue,
            evidence_type=evidence_type,
            rows_found=len(rows),
        )

    raw_identity, raw_payload = rows[0]
    identity_key = str(raw_identity or "").strip()
    if identity_key != LAB_RECORD_ID:
        raise PreflightBlocked(
            "LAB_STATE_IDENTITY_MISMATCH",
            venue=venue,
            evidence_type=evidence_type,
        )

    record = _json_object(raw_payload, label=f"{venue} lab state payload")
    if record.get("record_id") != LAB_RECORD_ID:
        raise PreflightBlocked("LAB_STATE_RECORD_ID_MISMATCH", venue=venue)
    if str(record.get("venue") or "").strip().upper() != venue:
        raise PreflightBlocked("LAB_STATE_VENUE_MISMATCH", venue=venue)
    if int(record.get("schema_version", 0) or 0) != PostgresPaperLabState.SCHEMA_VERSION:
        raise PreflightBlocked("LAB_STATE_SCHEMA_UNSUPPORTED", venue=venue)

    try:
        account, positions = PostgresPaperLabState._decode_snapshot_payload(record)
        summary = _validate_portfolio_snapshot(venue, account, positions)
    except Exception as exc:
        raise PreflightBlocked(
            "LAB_STATE_SNAPSHOT_INVALID",
            venue=venue,
            error_type=type(exc).__name__,
        ) from exc
    return {
        "status": "PASS",
        "evidence_type": evidence_type,
        "identity_key": identity_key,
        **summary,
    }


def run_preflight() -> tuple[int, dict[str, Any]]:
    dsn = str(
        os.getenv("PAPER_EVIDENCE_DATABASE_URL")
        or os.getenv("DATABASE_URL")
        or ""
    ).strip()
    state_key = _state_key()
    if not dsn:
        return 3, {
            "status": "BLOCKED",
            "reason": "DATABASE_URL_NOT_CONFIGURED",
            "read_only": True,
        }
    if not state_key:
        return 3, {
            "status": "BLOCKED",
            "reason": "PAPER_RUNTIME_STATE_KEY_EMPTY",
            "read_only": True,
        }

    try:
        import psycopg
    except ImportError:
        return 3, {
            "status": "BLOCKED",
            "reason": "PSYCOPG_NOT_INSTALLED",
            "read_only": True,
        }

    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            # This must be the first SQL statement. No schema or account writes
            # are allowed in this preflight, even if a table is absent.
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
                    "reason": "PAPER_STATE_SCHEMA_INCOMPLETE",
                    "missing_tables": missing_tables,
                    "read_only": True,
                }

            venue_reports: dict[str, Any] = {}
            try:
                venue_reports["MAIN"] = _main_report(conn, state_key)
            except PreflightBlocked as exc:
                venue_reports["MAIN"] = {
                    "status": "BLOCKED",
                    "reason": exc.reason,
                    **exc.details,
                }

            lab_types = [f"PAPER_LAB_STATE_{venue}" for venue in LAB_VENUES]
            lab_rows = conn.execute(
                """
                SELECT evidence_type, identity_key, payload
                FROM paper_evidence
                WHERE evidence_type = ANY(%s::text[])
                ORDER BY evidence_type, identity_key
                """,
                (lab_types,),
            ).fetchall()
            grouped: dict[str, list[Any]] = {venue: [] for venue in LAB_VENUES}
            for raw_type, identity_key, payload in lab_rows:
                evidence_type = str(raw_type or "").strip().upper()
                for venue in LAB_VENUES:
                    if evidence_type == f"PAPER_LAB_STATE_{venue}":
                        grouped[venue].append((identity_key, payload))

            for venue in LAB_VENUES:
                try:
                    venue_reports[venue] = _lab_report(grouped[venue], venue)
                except PreflightBlocked as exc:
                    venue_reports[venue] = {
                        "status": "BLOCKED",
                        "reason": exc.reason,
                        **exc.details,
                    }

            conn.rollback()

        failed = [
            venue for venue, report in venue_reports.items()
            if report.get("status") != "PASS"
        ]
        if failed:
            return 2, {
                "status": "BLOCKED",
                "reason": "ONE_OR_MORE_PAPER_VENUE_STATES_FAILED",
                "failed_venues": failed,
                "venues": venue_reports,
                "read_only": True,
            }
        return 0, {
            "status": "PASS",
            "reason": "ALL_THREE_PAPER_VENUE_STATES_AND_MAIN_HISTORY_VALIDATED",
            "venues": venue_reports,
            "read_only": True,
        }
    except Exception as exc:
        return 3, {
            "status": "BLOCKED",
            "reason": "PAPER_VENUE_RESTORE_PREFLIGHT_FAILED",
            "error_type": type(exc).__name__,
            "read_only": True,
            "credentials_suppressed": True,
        }


if __name__ == "__main__":
    exit_code, report = run_preflight()
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    sys.exit(exit_code)
