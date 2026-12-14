from scripts import paper_candle_pattern_capture_replay as replay


def swing_candle(low, high, close_shift=0.0):
    midpoint = (low + high) / 2
    return {
        "open": midpoint,
        "high": high,
        "low": low,
        "close": midpoint + close_shift,
        "volume": 100.0,
    }


def test_capture_id_accepts_all_exact_outcome_locations():
    assert replay._capture_id({"brain": {"capture_id": "cap-1"}}) == "cap-1"
    assert replay._capture_id({"entry_v2": {"capture_id": "cap-2"}}) == "cap-2"
    assert replay._capture_id({
        "brain": {},
        "brain_authority": {"context": {"entry_v2_shadow": {"capture_id": "cap-3"}}},
    }) == "cap-3"
    assert replay._capture_id({
        "entry_decision_chain": {"brain_authority": {"capture_id": "cap-4"}},
    }) == "cap-4"


def test_cross_venue_cluster_summary_counts_only_distinct_venue_groups():
    rows = [
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1000, "venue": "MAIN"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1050, "venue": "MAIN"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1100, "venue": "OKX"},
        {"symbol": "ETHUSDT", "trade_mode": "SWING", "opened_at": 1100, "venue": "BYBIT"},
        {"symbol": "BTCUSDT", "trade_mode": "SCALP", "opened_at": 1100, "venue": "BYBIT"},
        {"symbol": "BTCUSDT", "trade_mode": "SWING", "opened_at": 1800, "venue": "OKX"},
    ]
    assert replay._cross_venue_cluster_summary(rows) == {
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

    report = replay.build_report(outcomes, [])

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


def test_hosted_lab_capture_joins_exactly_by_position_id(monkeypatch):
    monkeypatch.setattr(
        replay,
        "analyze_multi_candle_context",
        lambda candles: {"patterns": ["8C_SELL_OFF_TO_RECOVERY"], "bias": "BULLISH"},
    )
    outcomes = [{
        "_evidence_type": "PAPER_OUTCOME_BYBIT_HOSTED_LAB",
        "position_id": "POS-BYBIT-1",
        "symbol": "BTCUSDT",
        "trade_mode": "SWING",
        "opened_at": 1000,
        "realized_pnl": 0.75,
        "close_reason": "TRAILING_STOP",
        "brain": {"capture_id": None},
        "entry_v2": {"capture_id": None},
    }]
    captures = [{
        "_evidence_type": "ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB",
        "position_id": "POS-BYBIT-1",
        "capture_id": "capture-bybit-1",
        "closed_candle_windows": {
            timeframe: [{} for _ in range(8)]
            for timeframe in replay.PROJECT_TIMEFRAMES
        },
    }]

    report = replay.build_report(outcomes, captures)

    assert report["coverage_by_venue"]["BYBIT"]["exact_position_id_match"] == 1
    assert report["coverage_by_venue"]["BYBIT"]["full_four_frame_replay"] == 1
    assert report["coverage_by_venue"]["BYBIT"]["unmatched"] == 0
    assert report["replayed_outcomes_by_venue"]["BYBIT"]["positions"] == 1
    assert report["replayed_trade_rows"][0]["capture_id"] == "capture-bybit-1"
    assert report["replayed_trade_rows"][0]["capture_link_method"] == "POSITION_ID"
    assert {
        row["timeframe"]: row["presence"]
        for row in report["pattern_presence_vs_absence"]
        if row["pattern"] == "8C_SELL_OFF_TO_RECOVERY"
    } == {timeframe: "PRESENT" for timeframe in replay.PROJECT_TIMEFRAMES}


def test_ambiguous_position_id_capture_is_not_replayed():
    outcome = {
        "_evidence_type": "PAPER_OUTCOME_OKX_HOSTED_LAB",
        "position_id": "POS-OKX-DUP",
        "symbol": "ETHUSDT",
        "trade_mode": "SCALP",
        "opened_at": 1000,
        "realized_pnl": -0.4,
        "close_reason": "STOP_LOSS",
    }
    windows = {timeframe: [{} for _ in range(8)] for timeframe in replay.PROJECT_TIMEFRAMES}
    captures = [
        {
            "_evidence_type": "ENTRY_V2_CAPTURE_OKX_HOSTED_LAB",
            "position_id": "POS-OKX-DUP",
            "capture_id": f"capture-{index}",
            "closed_candle_windows": windows,
        }
        for index in range(2)
    ]

    report = replay.build_report([outcome], captures)

    assert report["coverage_by_venue"]["OKX"]["ambiguous_capture_link"] == 1
    assert report["replayed_outcomes_by_venue"]["OKX"]["positions"] == 0
    assert report["outcomes_by_venue"]["OKX"]["positions"] == 1


def test_empty_report_is_read_only_and_has_all_venue_buckets():
    report = replay.build_report([], [])
    assert report["actual_outcomes_total"] == 0
    assert report["analyzed_actual_outcomes"] == 0
    assert set(report["coverage_by_venue"]) == {"MAIN", "BYBIT", "OKX"}
    assert set(report["outcomes_by_venue"]) == {"MAIN", "BYBIT", "OKX"}
    assert "READ_ONLY" in report["safety"]


def test_confirmed_swing_candidate_requires_two_higher_confirmed_swing_lows():
    lows = [9, 8, 10, 7, 9, 8, 11]
    highs = [11, 12, 13, 14, 15, 16, 17]
    candles = [
        swing_candle(low, high, 0.1)
        for low, high in zip(lows, highs)
    ]

    result = replay._confirmed_swing_structure(candles)

    assert result["candidate_higher_low"] is True
    assert result["candidate_lower_high"] is False
    assert result["confirmed_swing_low_count"] == 3
    assert result["confirmed_swing_high_count"] == 0


def test_confirmed_swing_candidate_requires_two_lower_confirmed_swing_highs():
    highs = [14, 15, 13, 16, 12, 14, 13]
    lows = [1, 2, 3, 4, 5, 6, 7]
    candles = [
        swing_candle(low, high, -0.1)
        for low, high in zip(lows, highs)
    ]

    result = replay._confirmed_swing_structure(candles)

    assert result["candidate_lower_high"] is True
    assert result["candidate_higher_low"] is False
    assert result["confirmed_swing_high_count"] == 3
    assert result["confirmed_swing_low_count"] == 0


def test_latest_bar_cannot_be_counted_as_an_unconfirmed_swing_pivot():
    lows = [9, 10, 8, 10, 9, 8, 7]
    highs = [20, 21, 22, 23, 24, 25, 26]
    candles = [
        swing_candle(low, high)
        for low, high in zip(lows, highs)
    ]

    result = replay._confirmed_swing_structure(candles)

    assert result["candidate_higher_low"] is False
    assert result["confirmed_swing_low_count"] == 1


def test_malformed_or_short_swing_windows_fail_closed():
    assert replay._confirmed_swing_structure([{}] * 7)["candidate_higher_low"] is False
    assert replay._confirmed_swing_structure([{}] * 6)["candidate_lower_high"] is False


def test_7c_diagnostic_keeps_legacy_and_candidate_separate_and_reports_actual_pnl():
    rows = [{
        "venue": "MAIN",
        "trade_mode": "SCALP",
        "opened_at": 1000,
        "realized_pnl": 0.75,
        "symbol": "BTCUSDT",
        "seven_candle_structure_by_timeframe": {
            "5m": {
                "legacy_higher_low": True,
                "candidate_higher_low": False,
                "legacy_lower_high": True,
                "candidate_lower_high": True,
            }
        },
    }]

    result = replay._seven_candle_structure_diagnostic(rows)

    assert result["sample_sizes"]["raw_replayed_outcomes"] == 1
    assert result["sample_sizes"]["approx_cross_venue_deduplicated_representatives"] == 1
    higher_low = next(
        row for row in result["legacy_vs_candidate"]
        if row["venue"] == "ALL" and row["trade_mode"] == "ALL"
        and row["timeframe"] == "5m" and row["structure"] == "HIGHER_LOW"
    )
    assert higher_low["legacy_only"] == 1
    assert higher_low["candidate_only"] == 0
    candidate_present = next(
        row for row in result["actual_pnl_by_presence"]
        if row["venue"] == "ALL" and row["trade_mode"] == "ALL"
        and row["structure"] == "LOWER_HIGH"
        and row["detector"] == "CONFIRMED_SWING_CANDIDATE"
        and row["presence"] == "PRESENT"
    )
    assert candidate_present["positions"] == 1
    assert candidate_present["net_pnl_after_fees"] == 0.75


def test_7c_selected_cohorts_report_rolling_progress_toward_50():
    rows = [
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": 1000,
            "realized_pnl": 0.4,
            "symbol": "BTCUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
                "1h": {"candidate_higher_low": False},
            },
        },
        {
            "venue": "BYBIT",
            "trade_mode": "SCALP",
            "opened_at": 3000,
            "realized_pnl": -0.1,
            "symbol": "ETHUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
                "1h": {"candidate_higher_low": False},
            },
        },
        {
            "venue": "OKX",
            "trade_mode": "SWING",
            "opened_at": 5000,
            "realized_pnl": 0.7,
            "symbol": "SOLUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": False},
                "1h": {"candidate_higher_low": True},
            },
        },
    ]

    result = replay._seven_candle_structure_diagnostic(rows)
    targets = {row["target_id"]: row for row in result["sample_targets"]}

    scalp = targets["HIGHER_LOW_5M_SCALP"]
    assert scalp["sample_count"] == 2
    assert scalp["target_sample_count"] == 50
    assert scalp["remaining_to_eligibility"] == 48
    assert scalp["eligible_for_review"] is False
    assert scalp["actual_pnl_when_present"]["wins"] == 1
    assert scalp["actual_pnl_when_present"]["losses"] == 1
    assert scalp["representative_sample_breakdown_by_venue"]["MAIN"]["positions"] == 1
    assert scalp["representative_sample_breakdown_by_venue"]["BYBIT"]["positions"] == 1

    swing = targets["HIGHER_LOW_1H_SWING"]
    assert swing["sample_count"] == 1
    assert swing["remaining_to_eligibility"] == 49
    assert swing["actual_pnl_when_present"]["net_pnl_after_fees"] == 0.7

