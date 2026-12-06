from __future__ import annotations

import pytest

from core.paper_structural_stop_comparison_reporting import (
    read_structural_stop_comparison_sources,
)


class FakeStore:
    def __init__(self, rows=None, error=None):
        self.rows = list(rows or [])
        self.last_error = error
        self.read_calls = 0

    def read_all(self):
        self.read_calls += 1
        return list(self.rows)


class FakeCoordinator:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.read_calls = 0

    def read_all_records(self):
        self.read_calls += 1
        return list(self.rows)


def _row(position_id, venue):
    return {
        "trial_name": "PAPER_STRUCTURAL_STOP_COMPARISON",
        "record_type": "FINAL",
        "position_id": position_id,
        "venue": venue,
    }


def test_reads_main_legacy_hosted_and_each_standalone_venue_once():
    main = FakeStore([_row("MAIN-1", "BINANCE")])
    hosted = FakeCoordinator([_row("OLD-BYBIT-1", "BYBIT")])
    bybit = FakeStore([_row("BYBIT-1", "BYBIT")])
    okx = FakeStore([_row("OKX-1", "OKX")])

    records, counts = read_structural_stop_comparison_sources(
        main_store=main,
        hosted_coordinator=hosted,
        venue_stores={"BYBIT": bybit, "OKX": okx},
    )

    assert {row["position_id"] for row in records} == {
        "MAIN-1",
        "OLD-BYBIT-1",
        "BYBIT-1",
        "OKX-1",
    }
    assert counts == {
        "MAIN": 1,
        "LEGACY_HOSTED_CONTEXTS": 1,
        "BYBIT": 1,
        "OKX": 1,
    }
    assert main.read_calls == 1
    assert hosted.read_calls == 1
    assert bybit.read_calls == 1
    assert okx.read_calls == 1


def test_fails_closed_when_one_venue_store_reports_read_error():
    main = FakeStore([_row("MAIN-1", "BINANCE")])
    hosted = FakeCoordinator()
    bybit = FakeStore([_row("BYBIT-1", "BYBIT")])
    okx = FakeStore(error="database unavailable")

    with pytest.raises(RuntimeError, match="READ_FAILED:OKX"):
        read_structural_stop_comparison_sources(
            main_store=main,
            hosted_coordinator=hosted,
            venue_stores={"BYBIT": bybit, "OKX": okx},
        )


def test_fails_closed_when_standalone_venue_store_is_not_configured():
    with pytest.raises(RuntimeError, match="STORE_UNAVAILABLE:OKX"):
        read_structural_stop_comparison_sources(
            main_store=FakeStore(),
            hosted_coordinator=FakeCoordinator(),
            venue_stores={"BYBIT": FakeStore()},
        )


def test_ignores_non_mapping_payloads_without_counting_them():
    main = FakeStore([_row("MAIN-1", "BINANCE"), None, "invalid"])
    hosted = FakeCoordinator([_row("LEGACY-1", "BYBIT"), None])
    bybit = FakeStore([_row("BYBIT-1", "BYBIT")])
    okx = FakeStore([_row("OKX-1", "OKX")])

    records, counts = read_structural_stop_comparison_sources(
        main_store=main,
        hosted_coordinator=hosted,
        venue_stores={"BYBIT": bybit, "OKX": okx},
    )

    assert len(records) == 4
    assert counts["MAIN"] == 1
    assert counts["LEGACY_HOSTED_CONTEXTS"] == 1
