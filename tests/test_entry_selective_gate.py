from core.entry_selective_gate import (
    BEAR_RECOVERY_MIN_TRIGGERS,
    BEAR_SCALP_MIN_VOLUME_RATIO,
    RSI_PRESSURE_THRESHOLD,
    selective_entry_veto,
)


def _shadow(failed_gate="SELLER_PRESSURE_NOT_INVALIDATED", **adaptive_overrides):
    adaptive = {
        "regime": "BEAR",
        "five_m_bias": "BEARISH",
        "volume_ratio_5m": 0.918,
        "classification": "BEAR_RECOVERY",
    }
    adaptive.update(adaptive_overrides)
    return {
        "trade_mode": "SCALP",
        "failed_gate": failed_gate,
        "adaptive_scalp_shadow": adaptive,
    }


def test_hbar_bear_scalp_pressure_combination_is_vetoed():
    strategy = {
        "trade_mode": "SCALP",
        "scalp_confirmed_reversal": True,
        "scalp_recovery_confirmation": True,
        "rsi5m": 39.8644,
    }
    assert selective_entry_veto(
        strategy,
        _shadow(),
        trade_mode="SCALP",
    ) == "V2_BEAR_SCALP_5M_PRESSURE_LOW_VOLUME"


def test_bear_scalp_veto_reuses_existing_v2_volume_boundary():
    strategy = {"rsi5m": 39.8644}
    assert BEAR_SCALP_MIN_VOLUME_RATIO == 1.0
    assert selective_entry_veto(
        strategy,
        _shadow(volume_ratio_5m=1.0),
        trade_mode="SCALP",
    ) is None


def test_bear_scalp_veto_requires_bearish_5m_bias():
    strategy = {"rsi5m": 39.8644}
    assert selective_entry_veto(
        strategy,
        _shadow(five_m_bias="NEUTRAL"),
        trade_mode="SCALP",
    ) is None


def test_bear_scalp_veto_requires_adaptive_bear_regime():
    strategy = {"rsi5m": 39.8644}
    assert selective_entry_veto(
        strategy,
        _shadow(regime="BULL"),
        trade_mode="SCALP",
    ) is None


def test_bear_scalp_veto_is_limited_to_seller_pressure_rejection():
    strategy = {"rsi5m": 39.8644}
    assert selective_entry_veto(
        strategy,
        _shadow(failed_gate="STRUCTURAL_RECLAIM_NOT_CONFIRMED"),
        trade_mode="SCALP",
    ) is None


def test_bear_scalp_veto_does_not_match_the_recent_algo_winner_profile():
    strategy = {"rsi5m": 48.2830}
    assert selective_entry_veto(
        strategy,
        _shadow(five_m_bias="NEUTRAL", volume_ratio_5m=1.6383),
        trade_mode="SCALP",
    ) is None


def test_existing_rsi_pressure_vetoes_remain_unchanged():
    strategy = {"rsi5m": RSI_PRESSURE_THRESHOLD}
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SELLER_PRESSURE_NOT_INVALIDATED"},
        trade_mode="SCALP",
    ) == "V2_SELLER_PRESSURE_RSI_PRESSURE"
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "STRUCTURAL_RECLAIM_NOT_CONFIRMED"},
        trade_mode="SCALP",
    ) == "V2_STRUCTURAL_RECLAIM_RSI_PRESSURE"
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING"},
        trade_mode="SWING",
    ) == "V2_SWING_STRUCTURE_RSI_PRESSURE"


def test_non_matching_low_rsi_seller_rejection_stays_advisory():
    strategy = {"rsi5m": 39.0}
    shadow = _shadow(regime="TRANSITION")
    assert selective_entry_veto(strategy, shadow, trade_mode="SCALP") is None


def test_bear_recovery_without_higher_low_is_vetoed():
    strategy = {"rsi5m": 43.0}
    shadow = _shadow(
        failed_gate="STRUCTURAL_RECLAIM_NOT_CONFIRMED",
        regime="BEAR",
        classification="BEAR_RECOVERY_CAUTION",
        recovery_trigger_count=BEAR_RECOVERY_MIN_TRIGGERS,
        five_m_bias="NEUTRAL",
        volume_ratio_5m=1.936,
    )
    shadow["candle_patterns_5m"] = ("7C_LOWER_HIGH_STRUCTURE",)
    shadow["candle_patterns_15m"] = ("7C_LOWER_HIGH_STRUCTURE",)
    assert selective_entry_veto(
        strategy,
        shadow,
        trade_mode="SCALP",
    ) == "V2_BEAR_RECOVERY_NO_STRUCTURAL_RECLAIM"


def test_fifteen_minute_higher_low_exempts_bear_recovery_structural_veto():
    strategy = {"rsi5m": 43.0}
    shadow = _shadow(
        failed_gate="STRUCTURAL_RECLAIM_NOT_CONFIRMED",
        regime="BEAR",
        classification="BEAR_RECOVERY_CAUTION",
        recovery_trigger_count=BEAR_RECOVERY_MIN_TRIGGERS,
        five_m_bias="NEUTRAL",
        volume_ratio_5m=3.03,
    )
    shadow["candle_patterns_5m"] = (
        "FOUR_C_BEAR_TO_BULL_REVERSAL",
        "7C_LOWER_HIGH_STRUCTURE",
    )
    shadow["candle_patterns_15m"] = (
        "7C_HIGHER_LOW_STRUCTURE",
        "7C_LOWER_HIGH_STRUCTURE",
    )
    assert selective_entry_veto(
        strategy,
        shadow,
        trade_mode="SCALP",
    ) is None


def test_fet_like_dual_timeframe_lower_high_keeps_seller_pressure_blocked():
    strategy = {"rsi5m": 42.0}
    shadow = _shadow(
        failed_gate="SELLER_PRESSURE_NOT_INVALIDATED",
        regime="BEAR",
        classification="BEAR_RECOVERY_CAUTION",
        recovery_trigger_count=3,
        five_m_bias="NEUTRAL",
        volume_ratio_5m=4.31,
    )
    shadow["candle_patterns_5m"] = (
        "FOUR_BEARISH_SEQUENCE",
        "7C_LOWER_HIGH_STRUCTURE",
    )
    shadow["candle_patterns_15m"] = ("7C_LOWER_HIGH_STRUCTURE",)
    assert selective_entry_veto(
        strategy,
        shadow,
        trade_mode="SCALP",
    ) == "V2_BEAR_SELLER_PRESSURE_DUAL_TF_LOWER_HIGH"


def test_seller_pressure_winner_without_persistent_dual_lower_high_stays_advisory():
    strategy = {"rsi5m": 42.0}
    shadow = _shadow(
        failed_gate="SELLER_PRESSURE_NOT_INVALIDATED",
        regime="BEAR",
        classification="BEAR_RECOVERY_CAUTION",
        recovery_trigger_count=3,
        five_m_bias="NEUTRAL",
        volume_ratio_5m=1.6383,
    )
    shadow["candle_patterns_5m"] = ("7C_LOWER_HIGH_STRUCTURE",)
    shadow["candle_patterns_15m"] = ("NEUTRAL",)
    assert selective_entry_veto(
        strategy,
        shadow,
        trade_mode="SCALP",
    ) is None


def test_swing_higher_timeframe_bearish_veto_applies_even_when_rsi_is_oversold():
    # Observed SWING entries were explicitly rejected by Entry v2 because both
    # 1h/4h context was bearish, but the previous selective veto only applied
    # the missing-structure rule when RSI >= 49.
    strategy = {"rsi5m": 26.03, "swing_score": 80, "swing_signal": "BUY"}
    assert selective_entry_veto(
        strategy,
        {
            "trade_mode": "SWING",
            "approved": False,
            "failed_gate": "SWING_HIGHER_TIMEFRAMES_BEARISH",
        },
        trade_mode="SWING",
    ) == "V2_SWING_HIGHER_TIMEFRAMES_BEARISH"


def test_swing_higher_timeframe_veto_does_not_block_scalp_lane():
    strategy = {"rsi5m": 26.03, "scalp_score": 65, "scalp_signal": "BUY"}
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_HIGHER_TIMEFRAMES_BEARISH"},
        trade_mode="SCALP",
    ) is None


def test_unrelated_swing_structure_failure_keeps_existing_rsi_calibration():
    strategy = {"rsi5m": 26.03, "swing_score": 80, "swing_signal": "BUY"}
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING"},
        trade_mode="SWING",
    ) is None



def test_main_paper_trial_veto_is_opt_in_and_only_matches_scalp_seller_pressure():
    strategy = {"rsi5m": 39.0}
    shadow = _shadow(
        regime="BULL",
        five_m_bias="NEUTRAL",
        volume_ratio_5m=1.40,
        classification="NO_RECOVERY",
    )

    # Baseline remains advisory when the experiment flag is absent or false.
    assert selective_entry_veto(strategy, shadow, trade_mode="SCALP") is None
    assert selective_entry_veto(
        strategy,
        shadow,
        trade_mode="SCALP",
        paper_trial_seller_pressure_veto=False,
    ) is None

    assert selective_entry_veto(
        strategy,
        shadow,
        trade_mode="SCALP",
        paper_trial_seller_pressure_veto=True,
    ) == "PAPER_TRIAL_MAIN_SCALP_SELLER_PRESSURE"


def test_main_paper_trial_veto_never_applies_to_swing_or_other_failed_gates():
    strategy = {"rsi5m": 39.0}
    seller_reject = _shadow(
        regime="BULL",
        five_m_bias="NEUTRAL",
        volume_ratio_5m=1.40,
        classification="NO_RECOVERY",
    )
    structural_reject = _shadow(
        failed_gate="STRUCTURAL_RECLAIM_NOT_CONFIRMED",
        regime="BULL",
        five_m_bias="NEUTRAL",
        volume_ratio_5m=1.40,
        classification="NO_RECOVERY",
    )

    assert selective_entry_veto(
        strategy,
        seller_reject,
        trade_mode="SWING",
        paper_trial_seller_pressure_veto=True,
    ) is None
    assert selective_entry_veto(
        strategy,
        structural_reject,
        trade_mode="SCALP",
        paper_trial_seller_pressure_veto=True,
    ) is None


def test_selective_gate_rejects_non_finite_rsi_evidence():
    for value in (float("nan"), float("inf"), -float("inf"), "not-a-number"):
        assert selective_entry_veto(
            {"rsi5m": value},
            {"failed_gate": "SELLER_PRESSURE_NOT_INVALIDATED"},
            trade_mode="SCALP",
        ) == "INVALID_ENTRY_V2_RSI_METRIC"


def test_selective_gate_rejects_non_finite_adaptive_volume_evidence():
    for value in (float("nan"), float("inf"), "invalid"):
        assert selective_entry_veto(
            {"rsi5m": 39.0},
            _shadow(volume_ratio_5m=value),
            trade_mode="SCALP",
        ) == "INVALID_ENTRY_V2_VOLUME_METRIC"


def test_selective_gate_rejects_non_finite_recovery_trigger_count():
    for value in (float("nan"), float("inf"), -1, 1.5):
        assert selective_entry_veto(
            {"rsi5m": 39.0},
            _shadow(recovery_trigger_count=value),
            trade_mode="SCALP",
        ) == "INVALID_ENTRY_V2_RECOVERY_COUNT"


def test_selective_gate_rejects_non_finite_mtf_stop_and_score_metrics():
    assert selective_entry_veto(
        {"rsi5m": 39.0, "mtf_net": float("nan")},
        _shadow(),
        trade_mode="SCALP",
    ) == "INVALID_ENTRY_V2_MTF_METRIC"

    assert selective_entry_veto(
        {"rsi5m": 39.0},
        dict(_shadow(), stop_distance_percent=float("inf")),
        trade_mode="SCALP",
    ) == "INVALID_ENTRY_V2_STOP_DISTANCE"

    assert selective_entry_veto(
        {"rsi5m": 39.0, "scalp_score": float("nan")},
        _shadow(),
        trade_mode="SCALP",
    ) == "INVALID_ENTRY_V2_SCALP_SCORE"


def test_missing_optional_rsi_keeps_bear_reclaim_candidate_advisory():
    strategy = {
        "mtf_net": -10.0,
        "scalp_score": 75.0,
    }
    shadow = _shadow(
        failed_gate="STRUCTURAL_RECLAIM_NOT_CONFIRMED",
        regime="BEAR",
        classification="BEAR_RECOVERY",
        five_m_bias="BEARISH",
        volume_ratio_5m=1.25,
    )
    shadow["stop_distance_percent"] = 0.8

    # RSI is documented as optional. Missing it must not raise TypeError or
    # silently promote this condition into a new veto.
    assert selective_entry_veto(strategy, shadow, trade_mode="SCALP") is None



def test_swing_mid_timeframe_conflict_is_vetoed_even_with_oversold_rsi():
    strategy = {
        "rsi5m": 35.0,
        "swing_score": 80,
        "mtf_timeframe_bias": {
            "15m": "BEARISH",
            "1h": "NEUTRAL",
            "4h": "BULLISH",
        },
    }
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING"},
        trade_mode="SWING",
    ) == "V2_SWING_15M_BEAR_1H_NOT_BULLISH"


def test_swing_mid_timeframe_conflict_veto_covers_bearish_one_hour():
    strategy = {
        "rsi5m": 35.0,
        "mtf_timeframe_bias": {
            "15m": "BEARISH",
            "1h": "BEARISH",
            "4h": "BULLISH",
        },
    }
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "VOLUME_NOT_CONFIRMING"},
        trade_mode="SWING",
    ) == "V2_SWING_15M_BEAR_1H_NOT_BULLISH"


def test_swing_mid_timeframe_conflict_preserves_bullish_one_hour_winners():
    strategy = {
        "rsi5m": 39.0,
        "mtf_timeframe_bias": {
            "15m": "BEARISH",
            "1h": "BULLISH",
            "4h": "BULLISH",
        },
    }
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING"},
        trade_mode="SWING",
    ) is None


def test_swing_mid_timeframe_conflict_preserves_neutral_fifteen_minute_winners():
    strategy = {
        "rsi5m": 48.0,
        "mtf_timeframe_bias": {
            "15m": "NEUTRAL",
            "1h": "NEUTRAL",
            "4h": "BULLISH",
        },
    }
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING"},
        trade_mode="SWING",
    ) is None


def test_swing_mid_timeframe_conflict_needs_known_bullish_four_hour_context():
    strategy = {
        "rsi5m": 35.0,
        "mtf_timeframe_bias": {
            "15m": "BEARISH",
            "1h": "NEUTRAL",
            "4h": "NEUTRAL",
        },
    }
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING"},
        trade_mode="SWING",
    ) is None


def test_swing_mid_timeframe_conflict_never_applies_to_scalp():
    strategy = {
        "rsi5m": 35.0,
        "scalp_score": 65,
        "mtf_timeframe_bias": {
            "15m": "BEARISH",
            "1h": "NEUTRAL",
            "4h": "BULLISH",
        },
    }
    assert selective_entry_veto(
        strategy,
        {"failed_gate": "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING"},
        trade_mode="SCALP",
    ) is None
