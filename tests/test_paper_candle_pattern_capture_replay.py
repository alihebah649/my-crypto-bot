from scripts.paper_candle_pattern_capture_replay import (
    _capture_id,
    _cross_venue_cluster_summary,
    build_report,
)


def test_capture_id_uses_actual_brain_capture_reference():
    assert _capture_id({"brain": {"capture_id": "cap-1"}}) == "cap-1"
    assert _capture_id({
        "brain": {},
        "brain_authority": {"context": {"entry_v2_shadow": {"capture_id": "cap-2"}}},
    }) == "cap-2"


def test_cross_venue_cluster_summary_counts_only_distinct_venue_groups():
    rows = [
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1000, "venue": "MAIN"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1050, "venue": "MAIN"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1100, "venue": "OKX"},
        {"symbol": "ETHUSDT", "trade_mode": "SWING", "opened_at": 1100, "venue": "BYBIT"},
        {"symbol": "BTCUSDT", "trade_mode": "SCALP", "opened_at": 1100, "venue": "BYBIT"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1800, "venue": "OKX"},
    ]
    assert _cross_venue_cluster_summary(rows) == {
        "clusters": 1,
        "outcomes": 3,
        "venue_combinations": {"MAIN+OKX": 1},
    }


def test_unmatched_lab_outcomes_remain_in_actual_venue_rollups():
    outcomes = [
        {
            "_evidence_type": "PAPER_OUTCOME",
            "position_id": "main-1",
            "symbol": "BTCUSDT",
            "trade_mode": "SWING",
            "opened_at": 1000,
            "realized_pnl": -1.0,
            "close_reason": "STOP_LOSS",
            "brain": {"capture_id": "main-capture"},
        },
        {
            "_evidence_type": "PAPER_OUTCOME_BYBIT_HOSTED_LAB",
            "position_id": "bybit-1",
            "symbol": "BTCUSDT",
            "trade_mode": "SWING",
            "opened_at": 1100,
            "realized_pnl": -0.5,
            "close_reason": "STOP_LOSS",
            "brain": {"capture_id": None},
        },
        {
            "_evidence_type": "PAPER_OUTCOME_OKX_HOSTED_LAB",
            "position_id": "okx-1",
            "symbol": "ETHUSDT",
            "trade_mode": "SCALP",
            "opened_at": 1300,
            "realized_pnl": 0.25,
            "close_reason": "TRAILING_STOP",
            "brain": {"capture_id": None},
        },
    ]

    report = build_report(outcomes, [])

    assert report["actual_outcomes_total"] == 3
    assert report["outcomes_by_venue"]["MAIN"]["positions"] == 1
    assert report["outcomes_by_venue"]["BYBIT"]["positions"] == 1
    assert report["outcomes_by_venue"]["OKX"]["positions"] == 1
    assert report["outcomes_by_venue"]["BYBIT"]["net_pnl_after_fees"] == -0.5
    assert report["replayed_outcomes_by_venue"]["BYBIT"]["positions"] == 0
    assert report["coverage_by_venue"]["BYBIT"]["unmatched"] == 1
    assert report["cross_venue_signal_clusters_approx_10m"] == 1
    assert report["outcomes_in_cross_venue_clusters_approx_10m"] == 2
    assert report["cross_venue_cluster_venue_combinations"] == {"BYBIT+MAIN": 1}


def test_empty_report_is_read_only_and_has_all_venue_buckets():
    report = build_report([], [])
    assert report["actual_outcomes_total"] == 0
    assert report["analyzed_actual_outcomes"] == 0
    assert set(report["coverage_by_venue"]) == {"MAIN", "BYBIT", "OKX"}
    assert set(report["outcomes_by_venue"]) == {"MAIN", "BYBIT", "OKX"}
    assert "READ_ONLY" in report["safety"]
