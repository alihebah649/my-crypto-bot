#!/usr/bin/env python3
"""Strict read-only preflight for MAIN BTC Recovery evidence in Neon/Postgres.

Requires PAPER_EVIDENCE_DATABASE_URL explicitly. It never falls back to
DATABASE_URL, initializes schemas, creates indexes, writes rows, or prints DSNs.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable

from core.paper_btc_recovery_events import EVIDENCE_TYPE
from core.paper_btc_recovery_preflight import (
    READY_FOR_INDEX,
    READ_ERROR,
    analyze_btc_recovery_sequence_preflight,
)
from core.postgres_evidence_store import PostgresEvidenceStore


def _empty_report(status: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "evidence_type": EVIDENCE_TYPE,
        "read_only": True,
        "credentials_suppressed": True,
        **extra,
    }


def run_preflight(
    *,
    store_factory: Callable[..., Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Read and validate BTC Recovery history using the explicit evidence DSN."""
    dsn = str(os.getenv("PAPER_EVIDENCE_DATABASE_URL") or "").strip()
    if not dsn:
        return 3, _empty_report(
            "BLOCKED",
            "PAPER_EVIDENCE_DATABASE_URL_NOT_CONFIGURED",
        )

    try:
        import psycopg  # noqa: F401
    except ImportError:
        return 3, _empty_report("BLOCKED", "PSYCOPG_NOT_INSTALLED")

    factory = store_factory or PostgresEvidenceStore
    store = None
    try:
        store = factory(
            dsn,
            evidence_type=EVIDENCE_TYPE,
        )
        result = analyze_btc_recovery_sequence_preflight(store)
        report = _empty_report(
            result["status"],
            (
                "BTC_RECOVERY_EVENT_HISTORY_READ_ONLY_CHECKS_PASSED"
                if result["status"] == READY_FOR_INDEX
                else "BTC_RECOVERY_EVENT_HISTORY_PREFLIGHT_BLOCKED"
            ),
            row_count=int(result.get("row_count", 0)),
            duplicate_sequences=result.get("duplicate_sequences", []),
            invalid_sequence_rows=int(result.get("invalid_sequence_rows", 0)),
            missing_sequences=int(result.get("missing_sequences", 0)),
            sequence_gap_count=int(result.get("sequence_gap_count", 0)),
            sequence_gaps_truncated=bool(
                result.get("sequence_gaps_truncated", False)
            ),
            duplicate_event_ids=int(result.get("duplicate_event_ids", 0)),
            duplicate_capture_ids=int(result.get("duplicate_capture_ids", 0)),
            history_errors=list(result.get("history_errors", [])),
        )
        if result["status"] == READY_FOR_INDEX:
            return 0, report
        if result["status"] == READ_ERROR:
            return 3, report
        return 2, report
    except Exception as exc:
        # Driver exceptions may contain the DSN; expose only the exception type.
        return 3, _empty_report(
            "BLOCKED",
            "BTC_RECOVERY_EVENT_PREFLIGHT_FAILED",
            error_type=type(exc).__name__,
        )
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


if __name__ == "__main__":
    exit_code, report = run_preflight()
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    sys.exit(exit_code)
