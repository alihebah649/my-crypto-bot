from core.entry_freshness_audit import (
    entry_execution_freshness_allowed,
    hosted_paper_entry_freshness_allowed,
)


def test_legacy_gate_preserves_fresh_and_recent_behavior():
    for mode in ("SCALP", "SWING"):
        assert entry_execution_freshness_allowed({"state": "FRESH"}, mode) is True
        assert entry_execution_freshness_allowed({"state": "RECENT"}, mode) is True


def test_legacy_gate_preserves_scalp_only_stale_veto():
    assert entry_execution_freshness_allowed({"state": "STALE"}, "SCALP") is False
    assert entry_execution_freshness_allowed({"state": "STALE"}, "SWING") is True


def test_legacy_gate_preserves_unknown_and_missing_behavior():
    assert entry_execution_freshness_allowed(None, "SCALP") is True
    assert entry_execution_freshness_allowed({"state": "UNKNOWN"}, "SCALP") is True


def test_hosted_gate_allows_fresh_and_recent_data_for_both_lanes():
    for mode in ("SCALP", "SWING"):
        assert hosted_paper_entry_freshness_allowed({"state": "FRESH"}, mode) is True
        assert hosted_paper_entry_freshness_allowed({"state": "RECENT"}, mode) is True


def test_hosted_gate_blocks_stale_data_for_both_lanes():
    for mode in ("SCALP", "SWING"):
        assert hosted_paper_entry_freshness_allowed({"state": "STALE"}, mode) is False


def test_hosted_gate_fails_closed_for_unknown_or_missing_data():
    for mode in ("SCALP", "SWING"):
        assert hosted_paper_entry_freshness_allowed(None, mode) is False
        assert hosted_paper_entry_freshness_allowed({}, mode) is False
        assert hosted_paper_entry_freshness_allowed({"state": "UNKNOWN"}, mode) is False


def test_hosted_gate_fails_closed_for_unsupported_mode():
    assert hosted_paper_entry_freshness_allowed({"state": "FRESH"}, "UNKNOWN") is False
