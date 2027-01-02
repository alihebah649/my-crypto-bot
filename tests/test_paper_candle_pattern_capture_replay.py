from datetime import datetime, timezone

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



def test_selected_cohort_excludes_missing_timeframe_from_absence():
    rows = [
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": 1000,
            "realized_pnl": -0.9,
            "symbol": "BTCUSDT",
            "seven_candle_structure_by_timeframe": {
                "1h": {"candidate_higher_low": False},
            },
        },
        {
            "venue": "BYBIT",
            "trade_mode": "SCALP",
            "opened_at": 3000,
            "realized_pnl": -0.2,
            "symbol": "ETHUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": False},
            },
        },
        {
            "venue": "OKX",
            "trade_mode": "SCALP",
            "opened_at": 5000,
            "realized_pnl": 0.6,
            "symbol": "SOLUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        },
    ]

    result = replay._seven_candle_structure_diagnostic(rows)
    scalp = next(
        row for row in result["sample_targets"]
        if row["target_id"] == "HIGHER_LOW_5M_SCALP"
    )

    assert scalp["sample_count"] == 1
    assert scalp["observed_absent_count"] == 1
    assert scalp["excluded_missing_frame_or_candidate"] == 1
    assert scalp["actual_pnl_when_present"]["positions"] == 1
    assert scalp["actual_pnl_when_present"]["net_pnl_after_fees"] == 0.6
    assert scalp["actual_pnl_when_absent"]["positions"] == 1
    assert scalp["actual_pnl_when_absent"]["net_pnl_after_fees"] == -0.2



def test_load_evidence_fetches_exact_capture_even_when_older_than_outcome_window(monkeypatch):
    import sys
    import types

    outcome_rows = [{
        "evidence_type": "PAPER_OUTCOME",
        "payload": {
            "position_id": "main-position",
            "symbol": "BTCUSDT",
            "brain": {"capture_id": "capture-from-older-than-30-days"},
        },
    }]
    capture_rows = [{
        "evidence_type": "ENTRY_V2_CAPTURE",
        "payload": {
            "capture_id": "capture-from-older-than-30-days",
            "closed_candle_windows": {"5m": [{}] * 8},
            # This row may predate the 30-day outcome window.
        },
    }]
    authority_rows = [{
        "evidence_type": "BRAIN_AUTHORITY",
        "payload": {
            "capture_id": "capture-from-older-than-30-days",
            "context": {
                "entry_v2_shadow": {
                    f"candle_patterns_{timeframe}": ["8C_SELL_OFF_TO_RECOVERY"]
                    for timeframe in replay.PROJECT_TIMEFRAMES
                }
            },
        },
    }]
    calls = []

    class FakeCursor:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, params=None):
            calls.append((query, params))
            if query.startswith("SET TRANSACTION"):
                return FakeCursor([])
            if "WHERE evidence_type = ANY(%s)" in query:
                return FakeCursor(outcome_rows)
            if "ENTRY_V2_CAPTURE" in query:
                return FakeCursor(capture_rows)
            if "evidence_type = 'BRAIN_AUTHORITY'" in query:
                return FakeCursor(authority_rows)
            raise AssertionError(f"Unexpected SQL query: {query}")

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = lambda *_args, **_kwargs: FakeConnection()
    fake_rows = types.ModuleType("psycopg.rows")
    fake_rows.dict_row = object()
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(sys.modules, "psycopg.rows", fake_rows)

    outcomes, captures, authority_records = replay.load_evidence("postgresql://test", days=30)

    assert len(outcomes) == 1
    assert len(captures) == 1
    assert len(authority_records) == 1
    assert authority_records[0]["capture_id"] == "capture-from-older-than-30-days"
    assert authority_records[0]["_evidence_type"] == "BRAIN_AUTHORITY"
    capture_query, capture_params = next(
        (query, params) for query, params in calls
        if "ENTRY_V2_CAPTURE" in query
    )
    assert "recorded_at >=" not in capture_query
    assert capture_params == (["capture-from-older-than-30-days"], [], [])
    assert captures[0]["capture_id"] == "capture-from-older-than-30-days"
    authority_query, authority_params = next(
        (query, params) for query, params in calls
        if "evidence_type = 'BRAIN_AUTHORITY'" in query
    )
    assert "recorded_at >=" not in authority_query
    assert authority_params == (["capture-from-older-than-30-days"],)

def test_load_evidence_from_sources_reads_each_venue_from_its_own_database(monkeypatch):
    calls = []
    evidence_types = {
        "MAIN": "PAPER_OUTCOME",
        "BYBIT": "PAPER_OUTCOME_BYBIT_HOSTED_LAB",
        "OKX": "PAPER_OUTCOME_OKX_HOSTED_LAB",
    }

    def fake_load(database_url, days, *, venues):
        calls.append((database_url, days, venues))
        venue = venues[0]
        return ([{"_evidence_type": evidence_types[venue]}], [], [])

    monkeypatch.setattr(replay, "load_evidence", fake_load)

    outcomes, captures, authority = replay.load_evidence_from_sources(
        {"MAIN": "main-render-db", "BYBIT": "bybit-render-db", "OKX": "okx-render-db"},
        days=45,
    )

    assert calls == [
        ("main-render-db", 45, ("MAIN",)),
        ("bybit-render-db", 45, ("BYBIT",)),
        ("okx-render-db", 45, ("OKX",)),
    ]
    assert [row["_evidence_type"] for row in outcomes] == list(evidence_types.values())
    assert captures == []
    assert authority == []


def test_cli_refuses_external_render_reads_without_explicit_bandwidth_opt_in(monkeypatch, tmp_path):
    import sys

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "paper_candle_pattern_capture_replay.py",
            "--output",
            str(tmp_path / "report.json"),
        ],
    )

    try:
        replay.main()
    except SystemExit as exc:
        assert "Refusing external Render database reads" in str(exc)
    else:
        raise AssertionError("CLI must fail closed without explicit outbound-egress opt-in")


def test_load_evidence_from_sources_fails_closed_when_any_venue_database_is_missing(monkeypatch):
    def unexpected_load(*_args, **_kwargs):
        raise AssertionError("A partial source set must not start database reads")

    monkeypatch.setattr(replay, "load_evidence", unexpected_load)

    try:
        replay.load_evidence_from_sources(
            {"MAIN": "main-render-db", "BYBIT": "bybit-render-db"},
            days=30,
        )
    except ValueError as exc:
        assert "exactly MAIN, BYBIT and OKX" in str(exc)
    else:
        raise AssertionError("Missing venue database must fail closed")


def test_7c_comparison_and_presence_rollups_exclude_unknown_detector_values():
    rows = [
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": 1000,
            "realized_pnl": -0.8,
            "symbol": "BTCUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {
                    "legacy_higher_low": True,
                    # Candidate key is absent: it must not be counted as False.
                },
            },
        },
        {
            "venue": "BYBIT",
            "trade_mode": "SCALP",
            "opened_at": 3000,
            "realized_pnl": 0.4,
            "symbol": "ETHUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {
                    "legacy_higher_low": False,
                    "candidate_higher_low": False,
                },
            },
        },
    ]

    result = replay._seven_candle_structure_diagnostic(rows)

    candidate_absent = next(
        row for row in result["actual_pnl_by_presence"]
        if row["sample_set"] == "RAW_REPLAYED_OUTCOMES"
        and row["venue"] == "ALL" and row["trade_mode"] == "ALL"
        and row["timeframe"] == "5m" and row["structure"] == "HIGHER_LOW"
        and row["detector"] == "CONFIRMED_SWING_CANDIDATE"
        and row["presence"] == "ABSENT"
    )
    assert candidate_absent["positions"] == 1
    assert candidate_absent["net_pnl_after_fees"] == 0.4
    assert not any(
        row["sample_set"] == "RAW_REPLAYED_OUTCOMES"
        and row["venue"] == "ALL" and row["trade_mode"] == "ALL"
        and row["timeframe"] == "5m" and row["structure"] == "HIGHER_LOW"
        and row["detector"] == "CONFIRMED_SWING_CANDIDATE"
        and row["presence"] == "PRESENT"
        for row in result["actual_pnl_by_presence"]
    )

    unknown = {
        (row["detector"], row["unknown_positions"])
        for row in result["unknown_coverage"]
        if row["sample_set"] == "RAW_REPLAYED_OUTCOMES"
        and row["venue"] == "ALL" and row["trade_mode"] == "ALL"
        and row["timeframe"] == "5m" and row["structure"] == "HIGHER_LOW"
    }
    assert unknown == {("CONFIRMED_SWING_CANDIDATE", 1), ("PAIR_COMPARISON", 1)}

def test_wilson_interval_is_bounded_and_reports_uncertainty_for_small_samples():
    interval = replay._wilson_interval_95(7, 9)
    assert interval is not None
    assert interval["lower_pct"] < (7 / 9) * 100 < interval["upper_pct"]
    assert interval["lower_pct"] >= 0
    assert interval["upper_pct"] <= 100
    assert replay._wilson_interval_95(0, 0) is None
    assert replay._wilson_interval_95(4, 3) is None


def test_fisher_exact_two_sided_handles_equal_and_strongly_different_cohorts():
    assert replay._fisher_exact_two_sided(1, 9, 1, 9) == 1.0
    strong_difference = replay._fisher_exact_two_sided(8, 2, 1, 9)
    assert strong_difference is not None
    assert 0 < strong_difference < 0.01
    assert replay._fisher_exact_two_sided(0, 0, 2, 3) is None


def test_cohort_statistics_exclude_flat_and_missing_pnl_from_fisher_counts():
    present = [
        {"realized_pnl": 1.0},
        {"realized_pnl": -1.0},
        {"realized_pnl": 0.0},
        {"realized_pnl": None},
    ]
    absent = [
        {"realized_pnl": 2.0},
        {"realized_pnl": -2.0},
        {"realized_pnl": -0.5},
    ]

    result = replay._cohort_comparison_statistics(present, absent)

    assert result["present_decisive_n"] == 2
    assert result["present_wins"] == 1
    assert result["present_losses"] == 1
    assert result["present_flats"] == 1
    assert result["absent_decisive_n"] == 3
    assert result["absent_wins"] == 1
    assert result["absent_losses"] == 2
    assert result["fisher_exact_two_sided_p_exploratory"] == 1.0
    assert result["present_win_rate_wilson_95"] is not None


def test_selected_cohort_reports_present_absent_statistics_and_venue_splits():
    rows = [
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": 1000,
            "realized_pnl": 0.4,
            "symbol": "BTCUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        },
        {
            "venue": "BYBIT",
            "trade_mode": "SCALP",
            "opened_at": 3000,
            "realized_pnl": -0.2,
            "symbol": "ETHUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": False},
            },
        },
        {
            "venue": "OKX",
            "trade_mode": "SCALP",
            "opened_at": 5000,
            "realized_pnl": 0.6,
            "symbol": "SOLUSDT",
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        },
    ]

    result = replay._seven_candle_structure_diagnostic(rows)
    scalp = next(
        row for row in result["sample_targets"]
        if row["target_id"] == "HIGHER_LOW_5M_SCALP"
    )

    stats = scalp["present_vs_absent_statistics"]
    assert stats["present_decisive_n"] == 2
    assert stats["present_wins"] == 2
    assert stats["absent_decisive_n"] == 1
    assert stats["absent_losses"] == 1
    assert stats["fisher_exact_two_sided_p_exploratory"] is not None
    assert stats["present_mean_net_pnl_per_position"] == 0.5
    assert stats["present_median_net_pnl_per_position"] == 0.5
    assert stats["absent_mean_net_pnl_per_position"] == -0.2
    assert stats["absent_median_net_pnl_per_position"] == -0.2
    assert stats["mean_net_pnl_difference_present_minus_absent"] == 0.7
    assert set(scalp["representative_sample_breakdown_by_venue"]) == {"MAIN", "BYBIT", "OKX"}
    assert "comparison" in scalp["representative_sample_breakdown_by_venue"]["MAIN"]

def test_prospective_7c_holdout_splits_by_fixed_open_time_and_venue():
    cutoff = replay.PROSPECTIVE_7C_HOLDOUT_START_EPOCH
    rows = [
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": cutoff - 100,
            "realized_pnl": 0.25,
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        },
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": cutoff + 100,
            "realized_pnl": 0.7,
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        },
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": cutoff + 200,
            "realized_pnl": -0.2,
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": False},
            },
        },
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": cutoff + 300,
            "realized_pnl": 0.5,
            "seven_candle_structure_by_timeframe": {
                "5m": {},
            },
        },
        {
            "venue": "BYBIT",
            "trade_mode": "SCALP",
            "opened_at": cutoff + 400,
            "realized_pnl": 0.1,
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        },
        {
            "venue": "OKX",
            "trade_mode": "SWING",
            "opened_at": cutoff + 500,
            "realized_pnl": -0.3,
            "seven_candle_structure_by_timeframe": {
                "1h": {"candidate_higher_low": False},
            },
        },
        {
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": None,
            "realized_pnl": 0.4,
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        },
    ]

    result = replay._prospective_7c_holdout_diagnostic(
        rows, cutoff_epoch=cutoff, now_epoch=cutoff + 1000
    )

    assert result["status"] == "COLLECTING_POST_CUTOFF_OUTCOMES"
    assert result["cutoff_utc"] == "2027-01-02T00:00:00Z"
    scalp = next(
        row for row in result["hypotheses"]
        if row["target_id"] == "HIGHER_LOW_5M_SCALP"
    )
    main = scalp["venue_results"]["MAIN"]
    assert main["DEVELOPMENT_BEFORE_CUTOFF"]["candidate_present"]["positions"] == 1
    holdout = main["PROSPECTIVE_HOLDOUT"]
    assert holdout["candidate_present"]["positions"] == 1
    assert holdout["candidate_present"]["net_pnl_after_fees"] == 0.7
    assert holdout["candidate_absent"]["positions"] == 1
    assert holdout["candidate_absent"]["net_pnl_after_fees"] == -0.2
    assert holdout["unknown_pattern_rows"] == 1
    assert holdout["missing_open_timestamp_rows"] == 1

    # BYBIT stays its own sample; it is not pooled with MAIN.
    bybit = scalp["venue_results"]["BYBIT"]["PROSPECTIVE_HOLDOUT"]
    assert bybit["candidate_present"]["positions"] == 1
    assert bybit["candidate_absent"]["positions"] == 0


def test_prospective_7c_holdout_is_not_started_before_preregistered_cutoff():
    cutoff = replay.PROSPECTIVE_7C_HOLDOUT_START_EPOCH
    result = replay._prospective_7c_holdout_diagnostic(
        [], cutoff_epoch=cutoff, now_epoch=cutoff - 1
    )
    assert result["status"] == "NOT_STARTED_CUTOFF_IN_FUTURE"
    assert all(
        not venue["PROSPECTIVE_HOLDOUT"]["eligible_for_review"]
        for target in result["hypotheses"]
        for venue in target["venue_results"].values()
    )


def test_prospective_7c_review_eligibility_requires_50_present_and_absent_per_venue():
    cutoff = replay.PROSPECTIVE_7C_HOLDOUT_START_EPOCH
    rows = []
    for index in range(50):
        rows.append({
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": cutoff + index,
            "realized_pnl": 0.1,
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": True},
            },
        })
        rows.append({
            "venue": "MAIN",
            "trade_mode": "SCALP",
            "opened_at": cutoff + 1000 + index,
            "realized_pnl": -0.1,
            "seven_candle_structure_by_timeframe": {
                "5m": {"candidate_higher_low": False},
            },
        })
    # BYBIT + OKX samples must not be pooled to reach MAIN's threshold.
    for venue in ("BYBIT", "OKX"):
        rows.extend([
            {
                "venue": venue,
                "trade_mode": "SCALP",
                "opened_at": cutoff + 3000,
                "realized_pnl": 0.1,
                "seven_candle_structure_by_timeframe": {
                    "5m": {"candidate_higher_low": True},
                },
            },
            {
                "venue": venue,
                "trade_mode": "SCALP",
                "opened_at": cutoff + 4000,
                "realized_pnl": -0.1,
                "seven_candle_structure_by_timeframe": {
                    "5m": {"candidate_higher_low": False},
                },
            },
        ])

    result = replay._prospective_7c_holdout_diagnostic(
        rows, cutoff_epoch=cutoff, now_epoch=cutoff + 5000
    )

    scalp = next(
        row for row in result["hypotheses"]
        if row["target_id"] == "HIGHER_LOW_5M_SCALP"
    )
    main = scalp["venue_results"]["MAIN"]["PROSPECTIVE_HOLDOUT"]
    assert main["candidate_present"]["positions"] == 50
    assert main["candidate_absent"]["positions"] == 50
    assert main["eligible_for_review"] is True
    assert scalp["venue_results"]["BYBIT"]["PROSPECTIVE_HOLDOUT"]["eligible_for_review"] is False
    assert result["status"] == "REVIEW_ELIGIBLE_AT_LEAST_ONE_VENUE"

def test_build_report_includes_preregistered_holdout_without_database_access():
    report = replay.build_report([], [], window_days=90)

    assert report["schema_version"] == 6
    assert report["window_days"] == 90
    holdout = report["prospective_7c_validation"]
    expected_status = (
        "NOT_STARTED_CUTOFF_IN_FUTURE"
        if datetime.now(timezone.utc).timestamp() < replay.PROSPECTIVE_7C_HOLDOUT_START_EPOCH
        else "AWAITING_POST_CUTOFF_CLOSED_OUTCOMES"
    )
    assert holdout["status"] == expected_status
    assert holdout["cutoff_utc"] == "2027-01-02T00:00:00Z"
    assert len(holdout["hypotheses"]) == 2
    for hypothesis in holdout["hypotheses"]:
        assert set(hypothesis["venue_results"]) == {"MAIN", "BYBIT", "OKX"}



def _main_authority_snapshot(capture_id, patterns_by_timeframe=None):
    patterns_by_timeframe = patterns_by_timeframe or {
        timeframe: ["8C_SELL_OFF_TO_RECOVERY"]
        for timeframe in replay.PROJECT_TIMEFRAMES
    }
    return {
        "_evidence_type": "BRAIN_AUTHORITY",
        "capture_id": capture_id,
        "context": {
            "entry_v2_shadow": {
                f"candle_patterns_{timeframe}": list(patterns_by_timeframe[timeframe])
                for timeframe in replay.PROJECT_TIMEFRAMES
            }
        },
    }


def test_main_authority_snapshot_fallback_restores_patterns_without_claiming_raw_replay():
    outcome = {
        "_evidence_type": "PAPER_OUTCOME",
        "position_id": "main-early-1",
        "symbol": "BTCUSDT",
        "trade_mode": "SCALP",
        "opened_at": 1_798_000_000,
        "realized_pnl": 0.35,
        "close_reason": "TRAILING_STOP",
        "brain": {"capture_id": "main-early-capture"},
    }
    snapshot = _main_authority_snapshot("main-early-capture")

    report = replay.build_report([outcome], [], authority_records=[snapshot])

    assert report["actual_outcomes_total"] == 1
    assert report["analyzed_actual_outcomes"] == 0
    assert report["coverage_by_venue"]["MAIN"]["unmatched"] == 1
    fallback = report["authority_snapshot_fallback_coverage"]["MAIN"]
    assert fallback["unmatched_outcomes_considered"] == 1
    assert fallback["unique_authority_snapshot_links"] == 1
    assert fallback["usable_four_frame_pattern_summaries"] == 1
    assert fallback["pattern_frames_available"] == 4

    recovered = next(
        row for row in report["pattern_presence_vs_absence_authority_snapshot_only"]
        if row["trade_mode"] == "SCALP"
        and row["timeframe"] == "5m"
        and row["pattern"] == "8C_SELL_OFF_TO_RECOVERY"
        and row["presence"] == "PRESENT"
    )
    assert recovered["positions"] == 1
    assert recovered["net_pnl_after_fees"] == 0.35

    combined = next(
        row for row in report["pattern_presence_vs_absence_with_authority_snapshot_fallback"]
        if row["venue"] == "MAIN"
        and row["trade_mode"] == "SCALP"
        and row["timeframe"] == "5m"
        and row["pattern"] == "8C_SELL_OFF_TO_RECOVERY"
        and row["presence"] == "PRESENT"
    )
    assert combined["source_counts"] == {
        "exact_capture_replay_positions": 0,
        "authority_snapshot_only_positions": 1,
    }
    window_coverage = report["seven_candle_structure_window_coverage"]
    assert window_coverage["raw_candle_replay_positions"] == 0
    assert window_coverage["authority_summary_only_positions"] == 1
    assert window_coverage["authority_summary_only_excluded_from_confirmed_swing_candidate"] == 1
    assert report["seven_candle_structure_diagnostic"]["sample_sizes"]["raw_replayed_outcomes"] == 0
    assert report["prospective_7c_validation"]["hypotheses"]


def test_main_authority_snapshot_fallback_requires_unique_exact_capture_id():
    outcome = {
        "_evidence_type": "PAPER_OUTCOME",
        "position_id": "main-early-ambiguous",
        "symbol": "ETHUSDT",
        "trade_mode": "SWING",
        "opened_at": 1_798_000_000,
        "realized_pnl": -0.2,
        "brain": {"capture_id": "main-ambiguous-capture"},
    }
    snapshots = [
        _main_authority_snapshot("main-ambiguous-capture"),
        _main_authority_snapshot("main-ambiguous-capture"),
    ]

    report = replay.build_report([outcome], [], authority_records=snapshots)

    fallback = report["authority_snapshot_fallback_coverage"]["MAIN"]
    assert fallback["ambiguous_authority_snapshot_links"] == 1
    assert fallback["usable_four_frame_pattern_summaries"] == 0
    assert report["pattern_presence_vs_absence_authority_snapshot_only"] == []


def test_main_authority_snapshot_patterns_match_exact_capture_replay(monkeypatch):
    expected_patterns = ["8C_SELL_OFF_TO_RECOVERY", "8C_RALLY_TO_PULLBACK"]
    monkeypatch.setattr(
        replay,
        "analyze_multi_candle_context",
        lambda candles: {"patterns": expected_patterns, "bias": "BULLISH"},
    )
    outcome = {
        "_evidence_type": "PAPER_OUTCOME",
        "position_id": "main-position-1",
        "symbol": "BTCUSDT",
        "trade_mode": "SCALP",
        "opened_at": 1_798_000_000,
        "realized_pnl": 0.5,
        "brain": {"capture_id": "main-capture-1"},
    }
    capture = {
        "_evidence_type": "ENTRY_V2_CAPTURE",
        "capture_id": "main-capture-1",
        "closed_candle_windows": {
            timeframe: [{} for _ in range(8)]
            for timeframe in replay.PROJECT_TIMEFRAMES
        },
    }
    snapshot = _main_authority_snapshot(
        "main-capture-1",
        {
            timeframe: list(expected_patterns)
            for timeframe in replay.PROJECT_TIMEFRAMES
        },
    )

    report = replay.build_report([outcome], [capture], authority_records=[snapshot])

    parity = report["authority_snapshot_parity_validation"]
    assert parity["matched_capture_rows_with_unique_authority_snapshot"] == 1
    assert parity["frames_compared"] == 4
    assert parity["frames_matching"] == 4
    assert parity["frames_mismatching"] == 0
    assert report["analyzed_actual_outcomes"] == 1
    assert report["authority_snapshot_fallback_coverage"]["MAIN"]["unmatched_outcomes_considered"] == 0

