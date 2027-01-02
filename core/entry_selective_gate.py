"""Selective Paper entry veto derived from the current Entry v2 evidence.

Entry v2 remains advisory. This helper promotes only the small subset of its
signals that showed a clean loss/no-winner separation in the current Paper
sample into a Brain-level Paper veto. It does not change Legacy score
thresholds or any Risk/Trade Manager authority.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

RSI_PRESSURE_THRESHOLD = 49.0
BEAR_SCALP_MIN_VOLUME_RATIO = 1.0
BEAR_RECOVERY_MIN_TRIGGERS = 3
BEAR_RECOVERY_CLASSIFICATIONS = {"BEAR_RECOVERY", "BEAR_RECOVERY_CAUTION"}
BEAR_DEEP_MTF_NET = -20.0
BEAR_DEEP_STOP_MAX_PERCENT = 1.2
BEAR_RECLAIM_NET_FLOOR = -8.0
BEAR_RECLAIM_STOP_MAX_PERCENT = 1.0
BEAR_RECLAIM_MIN_SCORE = 70.0
BEAR_RECLAIM_MAX_RSI = 49.0
BEAR_NO_TARGET_NET_FLOOR = -10.0
BEAR_NO_TARGET_STOP_MAX_PERCENT = 1.0
BEAR_HIGH_SCORE_NO_SELLER_MIN_SCORE = 80.0


def _finite_optional_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def selective_entry_veto(
    strategy: Mapping[str, Any],
    entry_v2_shadow: Mapping[str, Any] | None,
    *,
    trade_mode: str,
    paper_trial_seller_pressure_veto: bool = False,
) -> str | None:
    """Return a Brain veto reason for the highest-risk V2 combinations.

    Current calibration evidence (2026-09-26, 23 closed Paper outcomes):
    - SCALP + STRUCTURAL_RECLAIM_NOT_CONFIRMED + 5m RSI >= 49.0: 3 losses,
      0 wins.
    - SCALP + SELLER_PRESSURE_NOT_INVALIDATED + 5m RSI >= 49.0: 1 loss,
      0 wins.
    - SWING + SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING + 5m RSI >= 49.0:
      1 loss, 0 wins.

    Additional targeted evidence (2026-09-30 to 2026-10-01):
    - HBARUSDT SCALP loss: Entry v2 rejected SELLER_PRESSURE_NOT_INVALIDATED,
      adaptive SCALP regime was BEAR, 5m bias was BEARISH, and 5m volume was
      0.918 (< the existing Entry v2 SCALP minimum of 1.0). Brain's symbol
      regime simultaneously resolved to BULL from higher-timeframe evidence,
      so the local-Bear Brain branch did not apply.
    - A contemporaneous ALGOUSDT SCALP winner had adaptive BEAR classification
      but 5m bias NEUTRAL and volume 1.638, so it does not match this veto.

    The targeted rules below are deliberately narrow. They promote only
    structurally bearish combinations that were responsible for the observed
    loss patterns into Paper Brain vetoes. They do not raise SCALP's 65-point
    threshold and do not make Entry v2 a full gate.
    - A BEAR recovery with >=3 recovery triggers but no higher-low on either
      5m or 15m remains a recovery, not a confirmed structural reversal.
    - Seller-pressure rejection plus persistent lower-high structure on both
      5m and 15m is treated as unresolved supply pressure.
    - A 15m higher-low explicitly exempts the first rule, preserving the
      RENDER-style winner where Entry v2 previously missed valid structure.
    """
    if not isinstance(strategy, Mapping) or not isinstance(entry_v2_shadow, Mapping):
        return None

    lane = str(trade_mode or entry_v2_shadow.get("trade_mode", "NONE")).upper()
    # Entry v2 captures have used both the direct field name (`failed_gate`)
    # and the persisted/candidate-capture field name (`v2_failed_gate`).
    # Accept both forms so the selective veto cannot silently become advisory
    # merely because the capture schema uses its prefixed form.
    failed_gate = str(
        entry_v2_shadow.get("failed_gate")
        or entry_v2_shadow.get("v2_failed_gate")
        or ""
    ).upper()

    # Controlled MAIN-only Paper experiment. The caller must explicitly enable
    # this flag; hosted Bybit/OKX labs and every SWING entry keep the baseline
    # behavior. The historical MAIN/SCALP cohort had 38 trades, 12 wins,
    # 26 losses, and -$8.39 net after fees for this exact Entry-v2 failed gate.
    if (
        paper_trial_seller_pressure_veto
        and lane == "SCALP"
        and failed_gate == "SELLER_PRESSURE_NOT_INVALIDATED"
    ):
        return "PAPER_TRIAL_MAIN_SCALP_SELLER_PRESSURE"

    # A SWING entry is not authorized when Entry v2 identifies both 1h and 4h
    # as bearish. This failure reason is stronger than RSI oversold: the
    # latest paper candidates included low-RSI SWING BUYs that were explicitly
    # rejected as SWING_HIGHER_TIMEFRAMES_BEARISH, while the prior selective
    # veto checked the separate missing-structure gate only when RSI >= 49.
    # Promote this exact, lane-specific structural veto to Brain regardless of
    # RSI. SCALP remains unaffected, and all other V2 failures remain advisory.
    if lane == "SWING" and failed_gate == "SWING_HIGHER_TIMEFRAMES_BEARISH":
        return "V2_SWING_HIGHER_TIMEFRAMES_BEARISH"

    # Missing optional metrics preserve the existing advisory behavior, but
    # explicitly supplied malformed/non-finite values make this candidate
    # unusable. Do not let NaN comparisons silently bypass a safety veto.
    raw_rsi = strategy.get("rsi5m")
    rsi5m = None if raw_rsi is None else _finite_optional_number(raw_rsi)
    if raw_rsi is not None and rsi5m is None:
        return "INVALID_ENTRY_V2_RSI_METRIC"

    # Recent clean Paper cohort (post 2027-01-01 fleet deployment):
    # all 6 losing SWING entries had 15m BEARISH + 1h NEUTRAL/BEARISH while
    # 4h remained BULLISH; none of the 3 SWING winners had this combination.
    # A bullish 4h backdrop and positive aggregate MTF net could therefore
    # mask a deteriorating 15m/1h swing setup. Keep the promotion narrow:
    # require all three known timeframe labels and do not alter SCALP,
    # score thresholds, risk, exits, or execution.
    timeframe_bias = strategy.get("mtf_timeframe_bias")
    if lane == "SWING" and isinstance(timeframe_bias, Mapping):
        bias_15m = str(timeframe_bias.get("15m") or "").strip().upper()
        bias_1h = str(timeframe_bias.get("1h") or "").strip().upper()
        bias_4h = str(timeframe_bias.get("4h") or "").strip().upper()
        if (
            bias_15m in {"BEAR", "BEARISH"}
            and bias_1h in {"BEAR", "BEARISH", "NEUTRAL"}
            and bias_4h in {"BULL", "BULLISH"}
        ):
            return "V2_SWING_15M_BEAR_1H_NOT_BULLISH"

    # Preserve the previously calibrated RSI-pressure vetoes.
    if rsi5m is not None and rsi5m >= RSI_PRESSURE_THRESHOLD:
        if lane == "SCALP":
            if failed_gate == "STRUCTURAL_RECLAIM_NOT_CONFIRMED":
                return "V2_STRUCTURAL_RECLAIM_RSI_PRESSURE"
            if failed_gate == "SELLER_PRESSURE_NOT_INVALIDATED":
                return "V2_SELLER_PRESSURE_RSI_PRESSURE"

        if lane == "SWING":
            if failed_gate == "SWING_STRUCTURE_OR_HTF_ALIGNMENT_MISSING":
                return "V2_SWING_STRUCTURE_RSI_PRESSURE"

    adaptive = entry_v2_shadow.get("adaptive_scalp_shadow")
    if isinstance(adaptive, Mapping):
        adaptive_regime = str(adaptive.get("regime") or "").upper()
        classification = str(adaptive.get("classification") or "").upper()
        five_m_bias = str(adaptive.get("five_m_bias") or "").upper()
        raw_volume_ratio = adaptive.get("volume_ratio_5m")
        volume_ratio_5m = (
            None
            if raw_volume_ratio is None
            else _finite_optional_number(raw_volume_ratio)
        )
        if raw_volume_ratio is not None and volume_ratio_5m is None:
            return "INVALID_ENTRY_V2_VOLUME_METRIC"
        raw_recovery_count = adaptive.get("recovery_trigger_count", 0)
        try:
            recovery_number = float(raw_recovery_count or 0)
        except (TypeError, ValueError, OverflowError):
            return "INVALID_ENTRY_V2_RECOVERY_COUNT"
        if (
            not math.isfinite(recovery_number)
            or recovery_number < 0
            or not recovery_number.is_integer()
        ):
            return "INVALID_ENTRY_V2_RECOVERY_COUNT"
        recovery_trigger_count = int(recovery_number)

        five_m_patterns = {
            str(item).upper()
            for item in (entry_v2_shadow.get("candle_patterns_5m") or ())
        }
        fifteen_m_patterns = {
            str(item).upper()
            for item in (entry_v2_shadow.get("candle_patterns_15m") or ())
        }
        higher_low = (
            "7C_HIGHER_LOW_STRUCTURE" in five_m_patterns
            or "7C_HIGHER_LOW_STRUCTURE" in fifteen_m_patterns
        )
        persistent_lower_high = (
            "7C_LOWER_HIGH_STRUCTURE" in five_m_patterns
            and "7C_LOWER_HIGH_STRUCTURE" in fifteen_m_patterns
        )

        raw_mtf_net = strategy.get("mtf_net")
        mtf_net = 0.0 if raw_mtf_net is None else _finite_optional_number(raw_mtf_net)
        if raw_mtf_net is not None and mtf_net is None:
            return "INVALID_ENTRY_V2_MTF_METRIC"
        mtf_bias = str(strategy.get("mtf_bias") or "").upper()
        raw_stop_distance = entry_v2_shadow.get("stop_distance_percent")
        stop_distance_percent = (
            None
            if raw_stop_distance is None
            else _finite_optional_number(raw_stop_distance)
        )
        if raw_stop_distance is not None and stop_distance_percent is None:
            return "INVALID_ENTRY_V2_STOP_DISTANCE"
        raw_scalp_score = strategy.get("scalp_score")
        if raw_scalp_score is None:
            raw_scalp_score = strategy.get("score")
        scalp_score = 0.0 if raw_scalp_score is None else _finite_optional_number(raw_scalp_score)
        if raw_scalp_score is not None and scalp_score is None:
            return "INVALID_ENTRY_V2_SCALP_SCORE"

        if (
            lane == "SCALP"
            and adaptive_regime == "BEAR"
            and mtf_net <= BEAR_DEEP_MTF_NET
            and stop_distance_percent is not None
            and stop_distance_percent < BEAR_DEEP_STOP_MAX_PERCENT
            and not higher_low
        ):
            return "BEAR_DEEP_COUNTERTREND_TIGHT_STOP"

        if (
            lane == "SCALP"
            and failed_gate == "NO_TARGET_MEETS_RR"
            and adaptive_regime == "BEAR"
            and mtf_net <= BEAR_NO_TARGET_NET_FLOOR
            and stop_distance_percent is not None
            and stop_distance_percent < BEAR_NO_TARGET_STOP_MAX_PERCENT
        ):
            return "BEAR_NO_TARGET_TIGHT_STOP"

        if (
            lane == "SCALP"
            and failed_gate == "STRUCTURAL_RECLAIM_NOT_CONFIRMED"
            and adaptive_regime == "BEAR"
            and mtf_net <= BEAR_RECLAIM_NET_FLOOR
            and stop_distance_percent is not None
            and stop_distance_percent < BEAR_RECLAIM_STOP_MAX_PERCENT
            and scalp_score >= BEAR_RECLAIM_MIN_SCORE
            and rsi5m is not None
            and rsi5m < BEAR_RECLAIM_MAX_RSI
            and not higher_low
        ):
            return "BEAR_RECLAIM_WEAK_COUNTERTREND"

        if (
            lane == "SCALP"
            and failed_gate == "SELLER_PRESSURE_NOT_INVALIDATED"
            and adaptive_regime == "BEAR"
            and scalp_score >= BEAR_HIGH_SCORE_NO_SELLER_MIN_SCORE
            and five_m_bias == "BEARISH"
            and classification == "BEAR_RECOVERY"
            and not higher_low
        ):
            return "BEAR_HIGH_SCORE_NO_SELLER_FAILURE"

        # Structural no-reclaim veto: this catches the observed NEAR/ETH class
        # where Legacy/Brain saw a high score plus recovery, while Entry v2 saw
        # no structural reclaim. The higher-low check is intentionally inclusive
        # of 15m so a RENDER-style valid reversal is not blocked.
        if (
            lane == "SCALP"
            and failed_gate == "STRUCTURAL_RECLAIM_NOT_CONFIRMED"
            and adaptive_regime == "BEAR"
            and classification in BEAR_RECOVERY_CLASSIFICATIONS
            and recovery_trigger_count >= BEAR_RECOVERY_MIN_TRIGGERS
            and not higher_low
        ):
            return "V2_BEAR_RECOVERY_NO_STRUCTURAL_RECLAIM"

        # Narrow Paper-only promotion for the HBAR class: seller pressure is
        # still active while the adaptive SCALP shadow is bearish on 5m and
        # volume is below Entry v2's existing 1.0 boundary.
        if (
            lane == "SCALP"
            and failed_gate == "SELLER_PRESSURE_NOT_INVALIDATED"
            and adaptive_regime == "BEAR"
            and five_m_bias == "BEARISH"
            and volume_ratio_5m is not None
            and volume_ratio_5m < BEAR_SCALP_MIN_VOLUME_RATIO
        ):
            return "V2_BEAR_SCALP_5M_PRESSURE_LOW_VOLUME"

        # FET-like persistent supply: high volume alone is not enough to call a
        # reversal when both 5m and 15m still print lower-high structure. Requiring
        # both timeframes keeps the veto narrower than a generic BEAR filter and
        # avoids the contemporaneous ALGO winner profile (no persistent dual-TF
        # lower-high evidence).
        if (
            lane == "SCALP"
            and failed_gate == "SELLER_PRESSURE_NOT_INVALIDATED"
            and adaptive_regime == "BEAR"
            and persistent_lower_high
            and not higher_low
        ):
            return "V2_BEAR_SELLER_PRESSURE_DUAL_TF_LOWER_HIGH"

    return None


__all__ = [
    "BEAR_RECOVERY_CLASSIFICATIONS",
    "BEAR_RECOVERY_MIN_TRIGGERS",
    "BEAR_SCALP_MIN_VOLUME_RATIO",
    "RSI_PRESSURE_THRESHOLD",
    "selective_entry_veto",
]
