"""Read-only aggregation of venue-scoped Structural Stop evidence stores.

This module only reads the existing append-only evidence namespaces. It does
not advance counterfactual paths, mutate Paper positions, or change execution
authority.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _read_store_records(label: str, store: Any) -> list[dict[str, Any]]:
    reader = getattr(store, "read_all", None)
    if not callable(reader):
        raise RuntimeError(f"STRUCTURAL_STOP_COMPARISON_STORE_UNAVAILABLE:{label}")
    rows = reader()
    error = getattr(store, "last_error", None)
    if error:
        raise RuntimeError(f"STRUCTURAL_STOP_COMPARISON_STORE_READ_FAILED:{label}")
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def read_structural_stop_comparison_sources(
    *,
    main_store: Any,
    hosted_coordinator: Any,
    venue_stores: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Read MAIN, legacy hosted contexts, and standalone BYBIT/OKX namespaces.

    Each namespace is read once per report request. The returned counts make
    missing or disconnected venue sources visible rather than silently
    presenting a partial multi-venue report as complete.
    """
    records: list[dict[str, Any]] = []
    counts: dict[str, int] = {}

    main_rows = _read_store_records("MAIN", main_store)
    records.extend(main_rows)
    counts["MAIN"] = len(main_rows)

    coordinator_reader = getattr(hosted_coordinator, "read_all_records", None)
    if not callable(coordinator_reader):
        raise RuntimeError("STRUCTURAL_STOP_COMPARISON_HOSTED_COORDINATOR_UNAVAILABLE")
    hosted_rows = coordinator_reader()
    if not isinstance(hosted_rows, (list, tuple)):
        raise RuntimeError("STRUCTURAL_STOP_COMPARISON_HOSTED_COORDINATOR_INVALID_RESPONSE")
    normalized_hosted = [
        dict(row) for row in hosted_rows if isinstance(row, Mapping)
    ]
    records.extend(normalized_hosted)
    counts["LEGACY_HOSTED_CONTEXTS"] = len(normalized_hosted)

    for raw_venue in ("BYBIT", "OKX"):
        store = venue_stores.get(raw_venue)
        if store is None:
            raise RuntimeError(f"STRUCTURAL_STOP_COMPARISON_STORE_UNAVAILABLE:{raw_venue}")
        venue_rows = _read_store_records(raw_venue, store)
        records.extend(venue_rows)
        counts[raw_venue] = len(venue_rows)

    return records, counts


__all__ = ["read_structural_stop_comparison_sources"]
