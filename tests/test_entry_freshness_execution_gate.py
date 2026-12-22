from core.entry_freshness_audit import entry_execution_freshness_allowed


def test_fresh_and_recent_data_allow_both_entry_lanes():
    for mode in ("SCALP", "SWING"):
        assert entry_execution_freshness_allowed({"state": "FRESH"}, mode) is True
        assert entry_execution_freshness_allowed({"state": "RECENT"}, mode) is True


def test_stale_data_blocks_both_entry_lanes():
    for mode in ("SCALP", "SWING"):
        assert entry_execution_freshness_allowed({"state": "STALE"}, mode) is False


def test_missing_or_unknown_freshness_blocks_both_entry_lanes():
    for mode in ("SCALP", "SWING"):
        assert entry_execution_freshness_allowed(None, mode) is False
        assert entry_execution_freshness_allowed({}, mode) is False
        assert entry_execution_freshness_allowed({"state": "UNKNOWN"}, mode) is False


def test_unsupported_trade_mode_fails_closed():
    assert entry_execution_freshness_allowed({"state": "FRESH"}, "UNKNOWN") is False
