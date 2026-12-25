#!/usr/bin/env python3
"""Strict read-only preflight for isolated Paper venue-lab snapshots.

MAIN uses paper_runtime_state and is checked by neon_paper_state_preflight.py.
BYBIT/OKX (and the isolated BINANCE lab) use PAPER_LAB_STATE_* rows in
paper_evidence, so they must be checked through PostgresEvidenceStore's
read_all_readonly() path. This command never initializes schema or writes.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Mapping
from typing import Any, Callable

from core.paper_lab_state import PostgresPaperLabState
from core.postgres_evidence_store import PostgresEvidenceStore


SUPPORTED_VENUES = ("BINANCE", "BYBIT", "OKX")
STATE_RECORD_ID = "paper_venue_lab_runtime_v1"
SCHEMA_VERSION = 1


def _report(status: str, reason: str, venue: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "venue": venue,
        "evidence_type": f"PAPER_LAB_STATE_{venue}",
        "read_only": True,
        "credentials_suppressed": True,
        **extra,
    }


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def analyze_paper_lab_state_records(records: Any, venue: str) -> dict[str, Any]:
    """Validate one already-read lab snapshot without opening a database."""
    normalized_venue = str(venue or "").strip().upper()
    if normalized_venue not in SUPPORTED_VENUES:
        return _report("BLOCKED", "UNSUPPORTED_PAPER_LAB_VENUE", normalized_venue)

    if not isinstance(records, (list, tuple)):
        return _report("BLOCKED", "INVALID_PAPER_LAB_READ_RESULT", normalized_venue)
    if len(records) == 0:
        return _report("BLOCKED", "PAPER_LAB_STATE_SNAPSHOT_MISSING", normalized_venue,
                       records_found=0)
    if len(records) != 1:
        return _report("BLOCKED", "PAPER_LAB_STATE_RECORD_COUNT_INVALID", normalized_venue,
                       records_found=len(records))

    record = records[0]
    if not isinstance(record, Mapping):
        return _report("BLOCKED", "PAPER_LAB_STATE_RECORD_INVALID", normalized_venue)
    if record.get("record_id") != STATE_RECORD_ID:
        return _report("BLOCKED", "PAPER_LAB_STATE_RECORD_ID_MISMATCH", normalized_venue)
    if record.get("venue") != normalized_venue:
        return _report("BLOCKED", "PAPER_LAB_STATE_VENUE_MISMATCH", normalized_venue)
    raw_version = record.get("schema_version")
    version = (
        raw_version
        if isinstance(raw_version, int) and not isinstance(raw_version, bool)
        else 0
    )
    if version != SCHEMA_VERSION:
        return _report("BLOCKED", "PAPER_LAB_STATE_SCHEMA_UNSUPPORTED", normalized_venue)

    try:
        account, positions = PostgresPaperLabState._decode_snapshot_payload(dict(record))
        cash = _finite_number(account.get("cash"), "account.cash")
        reserved = _finite_number(account.get("reserved"), "account.reserved")
        fee_rate = _finite_number(account.get("fee_rate"), "account.fee_rate")
        if cash < 0 or reserved < 0 or fee_rate < 0:
            raise ValueError("account contains a negative cash, reserve, or fee value")

        assets = account.get("assets")
        if not isinstance(assets, Mapping):
            raise ValueError("account.assets must be an object")
        for asset, amount in assets.items():
            if not isinstance(asset, str) or not asset.strip():
                raise ValueError("account asset key is invalid")
            _finite_number(amount, f"account.assets.{asset}")

        raw_positions = positions.get("positions")
        if not isinstance(raw_positions, list):
            raise ValueError("positions.positions must be a list")
        seen_position_ids: set[str] = set()
        active_positions = 0
        closed_positions = 0
        for position in raw_positions:
            if not isinstance(position, Mapping):
                raise ValueError("position record must be an object")
            position_id = str(position.get("position_id") or "").strip()
            if not position_id or position_id in seen_position_ids:
                raise ValueError("position identity is missing or duplicated")
            seen_position_ids.add(position_id)
            status = position.get("status")
            if isinstance(status, Mapping):
                status = str(status.get("__enum__", "")).rsplit(":", 1)[-1]
            status = str(status or "").rsplit(":", 1)[-1].upper()
            if not status:
                raise ValueError("position status is missing")
            if status in {"CLOSED", "CANCELLED", "FAILED"}:
                if status == "CLOSED":
                    closed_positions += 1
            else:
                active_positions += 1
    except Exception as exc:
        return _report(
            "BLOCKED",
            "PAPER_LAB_STATE_SNAPSHOT_INVALID",
            normalized_venue,
            error_type=type(exc).__name__,
        )

    return _report(
        "PASS",
        "PAPER_LAB_STATE_READ_ONLY_CHECKS_PASSED",
        normalized_venue,
        records_found=1,
        schema_version=version,
        cash_present=True,
        reserved_present=True,
        asset_count=len(assets),
        active_positions=active_positions,
        closed_positions_in_snapshot=closed_positions,
        snapshot_compression=str(record.get("state_compression") or "legacy-uncompressed"),
    )


def run_preflight(
    *,
    venue: str,
    store_factory: Callable[..., Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    normalized_venue = str(venue or "").strip().upper()
    if normalized_venue not in SUPPORTED_VENUES:
        return 2, _report("BLOCKED", "UNSUPPORTED_PAPER_LAB_VENUE", normalized_venue)

    dsn = str(os.getenv("PAPER_EVIDENCE_DATABASE_URL") or "").strip()
    if not dsn:
        return 3, _report(
            "BLOCKED", "PAPER_EVIDENCE_DATABASE_URL_NOT_CONFIGURED", normalized_venue
        )

    if store_factory is None:
        try:
            import psycopg  # noqa: F401
        except ImportError:
            return 3, _report("BLOCKED", "PSYCOPG_NOT_INSTALLED", normalized_venue)
        factory = PostgresEvidenceStore
    else:
        factory = store_factory

    store = None
    try:
        store = factory(
            dsn,
            evidence_type=f"PAPER_LAB_STATE_{normalized_venue}",
            max_records=1,
        )
        records = store.read_all_readonly()
        if getattr(store, "last_error", None):
            raise RuntimeError("read-only Paper lab evidence read failed")
        report = analyze_paper_lab_state_records(records, normalized_venue)
        return (0 if report["status"] == "PASS" else 2), report
    except Exception as exc:
        return 3, _report(
            "READ_ERROR",
            "PAPER_LAB_STATE_READ_ONLY_PREFLIGHT_FAILED",
            normalized_venue,
            error_type=type(exc).__name__,
        )
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Read-only check of one isolated Paper venue-lab snapshot."
    )
    parser.add_argument("--venue", required=True, choices=SUPPORTED_VENUES)
    args = parser.parse_args()
    exit_code, report = run_preflight(venue=args.venue)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    sys.exit(exit_code)
