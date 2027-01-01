import core.paper_entry_outcome_forensics as forensics
from core.paper_entry_outcome_forensics import build_compact_stop_loss_entry_diagnostics


def _capture(
    capture_id: str,
    *,
    mode: str = "SCALP",
    approved: bool = False,
    failed_gate: str = "NO_RECLAIM",
):
    return {
        "capture_id": capture_id,
        "position_id": f"POS-{capture_id}",
        "symbol": "BTCUSDT",
        "candidate": {
            "symbol": "BTCUSDT",
            "trade_mode": mode,
            "score": 68 if mode == "SCALP" else 82,
            "entry_price": 100.0,
            "stop_loss": 99.0,
            "pattern": "BULLISH_ENGULFING",
            "pattern_confirmed": True,
            "mtf_timeframe_bias": {
                "5m": "BULLISH",
                "15m": "BEARISH",
                "1h": "NEUTRAL",
                "4h": "BEARISH",
            },
            "volume_ratio_5m": 1.2,
            "rsi5m": 42.0,
        },
        "entry_scenario": {"trade_mode": mode, "setup_type": "REVERSAL"},
        "v2_decision": {
            "approved": approved,
            "failed_gate": None if approved else failed_gate,
            "decision": "APPROVED" if approved else "REJECT",
        },
    }


def _outcome(
    position_id: str,
    capture_id: str,
    close_reason: str,
    net_pnl: float,
    *,
    mode: str = "SCALP",
):
    return {
        "position_id": position_id,
        "opened_at_utc": "2026-12-10T08:00:00+00:00",
        "closed_at_utc": "2026-12-10T08:30:00+00:00",
        "status": "CLOSED",
        "symbol": "BTCUSDT",
        "trade_mode": mode,
        "entry_price": 100.0,
        "entry_stop_loss": 99.0,
        "quantity": 1.0,
        "gross_pnl": net_pnl + 0.1,
        "realized_pnl": net_pnl,
        "fees": 0.1,
        "close_reason": close_reason,
        "entry_v2": {"capture_id": capture_id},
        "entry_forensics": {"stop_distance_source": "ENTRY_METADATA"},
    }


def test_compact_diagnostics_compare_stop_loss_and_trailing_by_entry_features():
    captures = [
        _capture("C1"),
        _capture("C2"),
        _capture("C3", approved=True),
        _capture("C4", approved=True),
    ]
    outcomes = [
        _outcome("POS-C1", "C1", "STOP_LOSS", -0.7),
        _outcome("POS-C2", "C2", "TRAILING_STOP", 0.4),
        _outcome("POS-C3", "C3", "TRAILING_STOP", 0.5),
        _outcome("POS-C4", "C4", "STOP_LOSS", -0.6),
    ]

    report = build_compact_stop_loss_entry_diagnostics("MAIN", outcomes, captures)

    assert report["available"] is True
    assert report["window_basis"] == "PAPER_OUTCOME.closed_at_utc"
    assert report["coverage"]["matched_entry_captures"] == 4
    scalp = report["by_trade_mode"]["SCALP"]
    assert scalp["n"] == 4
    assert scalp["by_close_reason"]["STOP_LOSS"]["n"] == 2
    assert scalp["by_close_reason"]["TRAILING_STOP"]["n"] == 2
    assert scalp["sl_pct"] == 50.0
    assert scalp["features"]["entry_v2_shadow_gate"]["V2_SHADOW_FAILED:NO_RECLAIM"]["sl"] == 1
    assert scalp["features"]["entry_v2_shadow_gate"]["V2_SHADOW_FAILED:NO_RECLAIM"]["trail"] == 1
    assert scalp["features"]["entry_v2_shadow_gate"]["V2_SHADOW_APPROVED"]["sl"] == 1
    assert scalp["features"]["entry_v2_shadow_gate"]["V2_SHADOW_APPROVED"]["trail"] == 1
    assert scalp["features"]["volume_and_rsi_band"]["VOL=1_00_TO_1_49|RSI=40_TO_49"]["n"] == 4
    assert report["raw_trade_rows_exported"] is False
    assert report["raw_candle_rows_exported"] is False
    serialized = str(report)
    assert "POS-C1" not in serialized
    assert "C1" not in serialized


def test_compact_diagnostics_keep_unmatched_outcome_in_unknown_groups_and_ignore_other_exits():
    unknown_stop = _outcome("POS-UNKNOWN", "", "STOP_LOSS", -0.5)
    unknown_stop.pop("entry_price", None)
    unknown_stop.pop("entry_stop_loss", None)
    unknown_stop.pop("entry_forensics", None)
    unknown_stop.pop("entry_v2", None)
    other_exit = _outcome("POS-TP", "", "TAKE_PROFIT", 0.8)
    other_exit.pop("entry_price", None)
    other_exit.pop("entry_stop_loss", None)
    other_exit.pop("entry_forensics", None)
    other_exit.pop("entry_v2", None)
    outcomes = [unknown_stop, other_exit]

    report = build_compact_stop_loss_entry_diagnostics("BYBIT", outcomes, [])

    assert report["coverage"]["outcomes_with_entry_context"] == 0
    assert report["coverage"]["other_close_reasons_excluded"] == 1
    scalp = report["by_trade_mode"]["SCALP"]
    assert scalp["n"] == 1
    assert scalp["features"]["entry_v2_shadow_gate"]["UNKNOWN"]["sl"] == 1
    assert scalp["features"]["setup_and_entry_pattern"]["UNKNOWN|UNKNOWN"]["n"] == 1
    assert "position_id" not in str(report)


def test_compact_diagnostics_report_entry_context_and_reward_risk_provenance():
    captures = [_capture("C1"), _capture("C2"), _capture("C3")]
    captures[1]["entry_scenario"]["risk"] = {"reward_risk": 1.7}

    outcomes = [
        _outcome("POS-C1", "C1", "STOP_LOSS", -0.7),
        _outcome("POS-C2", "C2", "TRAILING_STOP", 0.4),
        _outcome("POS-C3", "C3", "STOP_LOSS", -0.6),
        _outcome("POS-C4", "C4", "TRAILING_STOP", 0.3),
        _outcome("POS-C5", "", "STOP_LOSS", -0.5),
    ]
    outcomes[0]["entry_economics"] = {"reward_risk": 2.1}
    outcomes[2]["entry_v2"]["reward_risk"] = 1.3
    outcomes[3]["entry_v2"]["setup_type"] = "REVERSAL"
    outcomes[3]["strategy"] = {
        "pattern": "BULLISH_ENGULFING",
        "pattern_confirmed": True,
        "mtf_timeframe_bias": {
            "15m": "BEARISH",
            "1h": "NEUTRAL",
            "4h": "BEARISH",
        },
        "volume_ratio_5m": 1.2,
        "rsi5m": 42.0,
    }
    outcomes[4].pop("entry_stop_loss", None)
    outcomes[4].pop("entry_v2", None)

    report = build_compact_stop_loss_entry_diagnostics("MAIN", outcomes, captures)

    quality = report["data_quality"]["SCALP"]
    assert quality["entry_context"] == [3, 1, 1]
    assert quality["rr"] == [3, 1, 1, 1]
    assert quality["pattern_known"] == 4
    assert quality["htf_3of3"] == 4
    assert quality["volume_rsi_2of2"] == 4
    assert "POS-C1" not in str(report)
    assert "C1" not in str(report)




def test_compact_diagnostics_reduce_group_count_when_report_exceeds_soft_budget(monkeypatch):
    monkeypatch.setattr(
        forensics,
        "_STOP_LOSS_ENTRY_DIAGNOSTICS_SOFT_BUDGET_BYTES",
        1,
    )
    captures = [
        _capture("C1"),
        _capture("C2"),
        _capture("C3", approved=True),
        _capture("C4", approved=True),
    ]
    outcomes = [
        _outcome("POS-C1", "C1", "STOP_LOSS", -0.7),
        _outcome("POS-C2", "C2", "TRAILING_STOP", 0.4),
        _outcome("POS-C3", "C3", "TRAILING_STOP", 0.5),
        _outcome("POS-C4", "C4", "STOP_LOSS", -0.6),
    ]

    report = build_compact_stop_loss_entry_diagnostics("MAIN", outcomes, captures)

    assert report["feature_groups_per_dimension"] == 1
    for mode_report in report["by_trade_mode"].values():
        for groups in mode_report["features"].values():
            assert len(groups) <= 1
    assert report["data_quality"]["SCALP"]["entry_context"] == [4, 0, 0]
    assert report["trading_logic_changed"] is False
    quality = report["data_quality"]["SCALP"]
    assert quality["entry_context"] == [3, 1, 1]
    assert quality["rr"] == [3, 1, 1, 1]
    assert quality["pattern_known"] == 4
    assert quality["htf_3of3"] == 4
    assert quality["volume_rsi_2of2"] == 4