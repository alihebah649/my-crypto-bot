from __future__ import annotations

from core.paper_outcome_archive_preflight import (
    analyze_paper_outcome_archive_reconciliation,
)


NOW = 1_900_000_000.0


def _archive(position_id="pos-1"):
    return {
        "position_id": position_id,
        "symbol": "BTCUSDT",
        "quantity": 0.25,
        "entry_price": 100.0,
        "highest_price": 106.0,
        "max_profit_percent": 6.0,
        "exit_price": 105.0,
        "stop_loss": 98.0,
        "take_profit": 108.0,
        "opened_at": NOW - 3600,
        "closed_at": NOW - 60,
        "gross_pnl": 1.25,
        "realized_pnl": 1.20,
        "total_fees": 0.05,
        "close_reason": "TAKE_PROFIT",
    }


def _outcome(position_id="pos-1", **changes):
    record = {
        "position_id": position_id,
        "symbol": "BTCUSDT",
        "quantity": 0.25,
        "entry_price": 100.0,
        "highest_price": 106.0,
        "max_profit_percent": 6.0,
        # Outcome exit_price can reflect the last tranche while the history
        # archive stores a weighted average for reconciled partial fills.
        "exit_price": 110.0,
        "stop_loss": 98.0,
        "take_profit": 108.0,
        "opened_at": NOW - 3600,
        "closed_at": NOW - 60,
        "gross_pnl": 1.25,
        "realized_pnl": 1.20,
        "fees": 0.05,
        "close_reason": "TAKE_PROFIT",
        "venue": "BYBIT",
        "venue_mode": "BYBIT_HOSTED_PAPER_LAB",
    }
    record.update(changes)
    return {"identity_key": position_id, "payload": record}


def test_matching_bybit_outcome_and_closed_position_passes():
    report = analyze_paper_outcome_archive_reconciliation(
        "BYBIT",
        [_archive()],
        [_outcome()],
        now_epoch=NOW,
    )

    assert report["status"] == "PASS"
    assert report["matched_recent_positions"] == 1
    assert report["records_with_field_mismatches"] == 0
    assert report["read_only"] is True


def test_main_outcome_does_not_require_a_hosted_lab_venue_label():
    outcome = _outcome(
        venue=None,
        venue_mode="MIXED",
    )
    report = analyze_paper_outcome_archive_reconciliation(
        "MAIN",
        [_archive()],
        [outcome],
        now_epoch=NOW,
    )

    assert report["status"] == "PASS"
    assert report["wrong_venue_outcome_records"] == 0


def test_missing_outcome_and_outcome_without_archive_both_block():
    report = analyze_paper_outcome_archive_reconciliation(
        "BYBIT",
        [_archive("archive-only")],
        [_outcome("outcome-only")],
        now_epoch=NOW,
    )

    assert report["status"] == "BLOCKED"
    assert report["archive_positions_missing_outcomes"] == 1
    assert report["outcomes_without_archive_positions"] == 1


def test_realized_pnl_mismatch_is_reported_without_emitting_position_ids():
    report = analyze_paper_outcome_archive_reconciliation(
        "OKX",
        [_archive()],
        [_outcome(venue="OKX", venue_mode="OKX_HOSTED_PAPER_LAB", realized_pnl=0.9)],
        now_epoch=NOW,
    )

    assert report["status"] == "BLOCKED"
    assert report["records_with_field_mismatches"] == 1
    assert report["mismatch_field_counts"] == {"realized_pnl": 1}
    assert "pos-1" not in repr(report)


def test_wrong_venue_and_identity_mismatch_fail_closed():
    wrong_venue = _outcome(venue="BYBIT", venue_mode="BYBIT_HOSTED_PAPER_LAB")
    wrong_identity = {"identity_key": "different-id", "payload": _outcome()["payload"]}
    report = analyze_paper_outcome_archive_reconciliation(
        "OKX",
        [_archive()],
        [wrong_venue, wrong_identity],
        now_epoch=NOW,
    )

    assert report["status"] == "BLOCKED"
    assert report["wrong_venue_outcome_records"] == 1
    assert report["invalid_outcome_records"] == 1


def test_duplicate_archive_and_outcome_position_ids_are_counted():
    report = analyze_paper_outcome_archive_reconciliation(
        "MAIN",
        [_archive(), _archive()],
        [
            {"identity_key": "pos-1", "payload": _outcome(venue=None, venue_mode="MIXED")["payload"]},
            {"identity_key": "pos-1", "payload": _outcome(venue=None, venue_mode="MIXED")["payload"]},
        ],
        now_epoch=NOW,
    )

    assert report["status"] == "BLOCKED"
    assert report["duplicate_archive_position_ids"] == 1
    assert report["duplicate_outcome_position_ids"] == 1


def test_records_outside_the_recent_window_are_not_cross_compared():
    old = NOW - 60 * 86400
    archive = {**_archive(), "closed_at": old}
    outcome = _outcome(closed_at=old, venue=None, venue_mode="MIXED")
    report = analyze_paper_outcome_archive_reconciliation(
        "MAIN",
        [archive],
        [outcome],
        now_epoch=NOW,
        window_days=40,
    )

    assert report["status"] == "PASS"
    assert report["recent_closed_archive_records"] == 0
    assert report["recent_outcome_records"] == 0


def test_peak_price_and_max_profit_are_reconciled():
    changed = _outcome(
        venue=None,
        venue_mode="MIXED",
        highest_price=105.0,
        max_profit_percent=5.0,
    )
    report = analyze_paper_outcome_archive_reconciliation(
        "MAIN",
        [_archive()],
        [changed],
        now_epoch=NOW,
    )

    assert report["status"] == "BLOCKED"
    assert report["records_with_field_mismatches"] == 1
    assert report["mismatch_field_counts"] == {
        "highest_price": 1,
        "max_profit_percent": 1,
    }
