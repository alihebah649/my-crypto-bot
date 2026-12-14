from __future__ import annotations

from core.paper_price_action_pattern_reporting import build_price_action_pattern_report


def _record(event_id, *, kind, venue="MAIN", mode="SCALP", timeframe="5m", pattern="DOUBLE_BOTTOM", status=None, value=None):
    return {
        "event_id": event_id,
        "record_id": f"PATTERN:{event_id}",
        "record_type": kind,
        "venue": venue,
        "trade_mode": mode,
        "timeframe": timeframe,
        "pattern": pattern,
        "direction": "BULLISH",
        "status": status or ("COMPLETED" if kind == "FINAL" else "OBSERVING"),
        "sample_eligible": kind == "FINAL" and status != "DATA_GAP",
        "directional_outcome_measured": kind == "FINAL" and status != "DATA_GAP",
        "directional_return_after_estimated_cost_percent": value,
        "max_favorable_directional_percent": 0.8 if kind == "FINAL" else None,
        "max_adverse_directional_percent": 0.3 if kind == "FINAL" else None,
    }


def test_report_deduplicates_repeated_cycle_records_and_only_counts_final_samples():
    records = [
        _record("a", kind="WATCH"),
        _record("a", kind="FINAL", value=0.4),
        _record("b", kind="FINAL", venue="BYBIT", pattern="RISING_WEDGE", value=-0.2),
        _record("c", kind="STRUCTURE", venue="OKX", pattern="RECTANGLE", mode="CONTEXT", timeframe="1h"),
        _record("d", kind="FINAL", status="DATA_GAP", value=None),
    ]
    result = build_price_action_pattern_report(records, sample_target=50)
    assert result["unique_pattern_events"] == 4
    assert result["completed_directional_samples"] == 2
    assert result["pending_watches"] == 0
    main = next(row for row in result["cohorts"] if row["venue"] == "MAIN")
    assert main["directional_samples"] == 1
    assert main["remaining_to_target"] == 49
    assert main["approval"] == "NOT_APPROVED_SHADOW_REVIEW_ONLY"
    okx = result["venues"]["OKX"]
    assert okx["structure_only"] == 1


def test_fifty_samples_only_means_ready_for_review_never_automatic_approval():
    records = [
        _record(f"e-{index}", kind="FINAL", value=0.1)
        for index in range(50)
    ]
    result = build_price_action_pattern_report(records)
    cohort = result["cohorts"][0]
    assert cohort["sample_target_reached"] is True
    assert cohort["remaining_to_target"] == 0
    assert cohort["approval"] == "NOT_APPROVED_SHADOW_REVIEW_ONLY"
    assert result["interpretation"]["trading_logic_changed"] is False


def test_report_scopes_deduplication_to_venue_and_keeps_same_venue_final_update():
    records = [
        _record("shared", kind="WATCH", venue="MAIN"),
        _record("shared", kind="FINAL", venue="MAIN", value=0.4),
        _record("shared", kind="WATCH", venue="BYBIT"),
        _record("shared", kind="FINAL", venue="BYBIT", pattern="RISING_WEDGE", value=0.2),
        _record("shared", kind="STRUCTURE", venue="OKX", mode="CONTEXT", timeframe="1h", pattern="RECTANGLE"),
    ]

    result = build_price_action_pattern_report(records)

    # Same event ID on three venues means three separate events.
    assert result["unique_pattern_events"] == 3
    assert result["record_types"] == {"FINAL": 2, "STRUCTURE": 1}
    assert result["pending_watches"] == 0
    assert result["structure_only_events"] == 1

    assert result["venues"]["MAIN"]["unique_events"] == 1
    assert result["venues"]["MAIN"]["completed_directional_samples"] == 1
    assert result["venues"]["BYBIT"]["unique_events"] == 1
    assert result["venues"]["BYBIT"]["completed_directional_samples"] == 1
    assert result["venues"]["OKX"]["unique_events"] == 1
    assert result["venues"]["OKX"]["structure_only"] == 1

    cohort_returns = {
        row["venue"]: row["samples"][0]["directional_return_after_estimated_cost_percent"]
        for row in result["cohorts"]
    }
    assert cohort_returns == {"BYBIT": 0.2, "MAIN": 0.4}


def test_report_ignores_internal_scan_cursor_checkpoints():
    records = [
        _record("sample-1", kind="FINAL", value=0.25),
        {
            "record_type": "CURSOR_STATE",
            "record_id": "PATTERN_CURSOR:BTCUSDT:5m",
            "venue": "MAIN",
            "symbol": "BTCUSDT",
            "timeframe": "5m",
            "last_processed_open_time_ms": 1_800_000,
        },
    ]

    result = build_price_action_pattern_report(records)

    assert result["unique_pattern_events"] == 1
    assert result["record_types"] == {"FINAL": 1}
    assert result["completed_directional_samples"] == 1
