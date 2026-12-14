from scripts.paper_candle_pattern_capture_replay import (
    _capture_id,
    _cluster_count,
    build_report,
)


def test_capture_id_uses_actual_brain_capture_reference():
    assert _capture_id({"brain": {"capture_id": "cap-1"}}) == "cap-1"
    assert _capture_id({
        "brain": {},
        "brain_authority": {"context": {"entry_v2_shadow": {"capture_id": "cap-2"}}},
    }) == "cap-2"


def test_cross_venue_cluster_groups_same_symbol_mode_within_ten_minutes():
    rows = [
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1000, "venue": "MAIN"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1100, "venue": "OKX"},
        {"symbol": "ETHUSDT", "trade_mode": "SWING", "opened_at": 1100, "venue": "BYBIT"},
        {"symbol": "BTCUSDT", "trade_mode": "SCALP", "opened_at": 1100, "venue": "BYBIT"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1800, "venue": "OKX"},
    ]
    assert _cluster_count(rows) == 4


def test_empty_report_is_read_only_and_has_all_venue_buckets():
    report = build_report([], [])
    assert report["analyzed_actual_outcomes"] == 0
    assert set(report["coverage_by_venue"]) == {"MAIN", "BYBIT", "OKX"}
    assert "READ_ONLY" in report["safety"]
