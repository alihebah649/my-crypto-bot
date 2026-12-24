from __future__ import annotations

from core.paper_opportunity_shadow import (
    DEFAULT_FINALIZATION_GRACE_MS,
    INTERVAL_MS,
    build_due_forward_markouts,
    build_near_threshold_opportunity,
    build_opportunity_markout_comparison,
)


BASE = 1_800_000_000_000


def _closed_candle(open_time: int, *, high: float, low: float, close: float) -> dict:
    return {
        "open_time": open_time,
        "close_time": open_time + INTERVAL_MS,
        "is_closed": True,
        "high": high,
        "low": low,
        "close": close,
    }


def _opportunity(
    *,
    venue: str = "MAIN",
    mode: str = "SCALP",
    signal: str = "HOLD",
    score: float = 60.0,
    captured_at: int = BASE + INTERVAL_MS + 1_000,
    candle: dict | None = None,
    **kwargs,
):
    decision_candle = candle or _closed_candle(
        BASE, high=101.0, low=99.0, close=100.0
    )
    return build_near_threshold_opportunity(
        venue=venue,
        symbol="BTCUSDT",
        trade_mode=mode,
        signal=signal,
        score=score,
        price=100.0,
        atr=1.2,
        captured_at=captured_at,
        decision_5m_candle=decision_candle,
        **kwargs,
    )


def test_scoring_band_uses_existing_thresholds_without_changing_them():
    assert _opportunity(mode="SCALP", score=54.99) is None
    scalp = _opportunity(mode="SCALP", score=55.0)
    assert scalp is not None
    assert scalp["entry_threshold"] == 65.0
    assert scalp["score_margin_points"] == 10.0
    assert scalp["score_gap_to_threshold"] == -10.0
    assert scalp["score_band"] == "WITHIN_NEAR_MISS_MARGIN"

    assert _opportunity(mode="SWING", score=69.99) is None
    swing = _opportunity(mode="SWING", score=70.0)
    assert swing is not None
    assert swing["entry_threshold"] == 80.0
    assert swing["score_gap_to_threshold"] == -10.0


def test_non_buy_at_or_above_threshold_is_still_observed_as_not_selected():
    record = _opportunity(mode="SCALP", signal="HOLD", score=67.0)
    assert record is not None
    assert record["selection_status"] == "NOT_SELECTED_BY_LEGACY_SIGNAL"
    assert record["score_band"] == "AT_OR_ABOVE_THRESHOLD_NON_BUY"
    assert record["legacy_signal"] == "HOLD"


def test_buy_and_non_buy_near_threshold_samples_share_markout_model_but_keep_selection_state():
    selected = _opportunity(signal="BUY", score=75.0)
    rejected = _opportunity(signal="HOLD", score=75.0)
    assert selected is not None
    assert rejected is not None
    assert selected["selection_status"] == "SELECTED_BY_LEGACY_SIGNAL"
    assert rejected["selection_status"] == "NOT_SELECTED_BY_LEGACY_SIGNAL"
    assert selected["score_band"] == "LEGACY_BUY_CANDIDATE"
    assert selected["capture_id"] != rejected["capture_id"]


def test_capture_requires_a_closed_5m_candle_and_never_uses_future_candle():
    opened = _closed_candle(BASE, high=101.0, low=99.0, close=100.0)
    assert _opportunity(candle=dict(opened, is_closed=False)) is None
    assert _opportunity(captured_at=BASE + INTERVAL_MS - 1) is None
    future = _closed_candle(BASE + INTERVAL_MS, high=102.0, low=99.0, close=101.0)
    assert _opportunity(candle=future, captured_at=BASE + INTERVAL_MS + 1) is None


def test_capture_rejects_cross_venue_market_data_source():
    assert _opportunity(
        venue="BYBIT",
        market_data_source="BINANCE",
    ) is None
    assert _opportunity(
        venue="OKX",
        market_data_source="BYBIT",
    ) is None
    assert _opportunity(
        venue="BYBIT",
        market_data_source="BYBIT",
    )["market_data_source"] == "BYBIT"


def test_capture_identity_is_stable_within_one_venue_symbol_lane_5m_window():
    first = _opportunity(captured_at=BASE + INTERVAL_MS + 1_000, score=58.0)
    second = _opportunity(captured_at=BASE + INTERVAL_MS + 20_000, score=61.0)
    assert first["capture_id"] == second["capture_id"]
    assert first["capture_id"] != _opportunity(
        signal="BUY", captured_at=BASE + INTERVAL_MS + 1_000
    )["capture_id"]
    assert first["capture_id"] != _opportunity(
        venue="BYBIT", captured_at=BASE + INTERVAL_MS + 1_000
    )["capture_id"]
    assert first["capture_id"] != _opportunity(
        mode="SWING", score=75.0
    )["capture_id"]
    assert first["capture_id"] != _opportunity(
        captured_at=BASE + 2 * INTERVAL_MS + 1_000,
        candle=_closed_candle(
            BASE + INTERVAL_MS, high=101.0, low=99.0, close=100.0
        ),
    )["capture_id"]


def test_capture_is_compact_and_marks_fee_adjustment_as_estimate_only():
    record = _opportunity(
        rejection_reasons=["VOLUME_NOT_CONFIRMING", "volume_not_confirming", "RSI_PENDING"]
    )
    assert record["rejection_reasons"] == ["VOLUME_NOT_CONFIRMING", "RSI_PENDING"]
    assert record["fee_rate_per_side"] == 0.001
    assert record["estimated_round_trip_fee_percent"] == 0.2
    assert record["atr_percent_at_observation"] == 1.2
    assert record["related_entry_capture_id"] is None
    assert record["record_type"] == "OPPORTUNITY_OBSERVATION"
    assert "not a trade" in record["interpretation"].lower()


def test_scalp_markouts_use_only_the_expected_closed_future_bars_and_estimated_fees():
    opportunity = _opportunity(score=60.0)
    candles = [
        _closed_candle(BASE - INTERVAL_MS, high=120.0, low=80.0, close=119.0),
    ]
    # 12 closed future bars provide 15m, 30m and 60m markouts.
    for index in range(1, 13):
        candles.append(
            _closed_candle(
                BASE + index * INTERVAL_MS,
                high=100.0 + index,
                low=100.0 - index / 2,
                close=100.0 + index / 2,
            )
        )

    records = build_due_forward_markouts(
        opportunity,
        candles,
        as_of_ms=BASE + 13 * INTERVAL_MS,
    )

    assert [row["horizon"] for row in records] == ["5M", "15M", "30M"]
    fifteen = next(row for row in records if row["horizon"] == "15M")
    assert fifteen["status"] == "COMPLETE"
    assert fifteen["bars_required"] == 3
    assert fifteen["bars_observed"] == 3
    assert fifteen["forward_close_price"] == 101.5
    assert fifteen["forward_return_percent"] == 1.5
    assert fifteen["forward_return_percent_after_estimated_fees"] == 1.3
    assert fifteen["max_favorable_excursion_percent"] == 3.0
    assert fifteen["max_adverse_excursion_percent"] == -1.5
    assert fifteen["is_trade_outcome"] is False
    assert fifteen["order_fill_simulated"] is False
    assert fifteen["selection_status"] == "NOT_SELECTED_BY_LEGACY_SIGNAL"
    assert fifteen["score"] == opportunity["score"]
    assert fifteen["entry_threshold"] == 65.0
    assert fifteen["score_gap_to_threshold"] == -5.0
    assert fifteen["capture_id"] != opportunity["capture_id"]
    assert fifteen["source_capture_id"] == opportunity["capture_id"]


def test_markout_horizon_is_not_finalized_before_its_last_bar_closes():
    opportunity = _opportunity(score=60.0)
    candles = [
        _closed_candle(
            BASE + index * INTERVAL_MS,
            high=101.0,
            low=99.0,
            close=100.5,
        )
        for index in range(1, 4)
    ]
    records = build_due_forward_markouts(
        opportunity,
        candles,
        as_of_ms=BASE + 4 * INTERVAL_MS - 1,
    )
    assert all(row["horizon"] != "15M" for row in records)
    assert any(row["horizon"] == "5M" for row in records)


def test_missing_future_bar_waits_for_grace_then_becomes_data_gap():
    opportunity = _opportunity(score=60.0)
    candles = [
        _closed_candle(BASE + INTERVAL_MS, high=101.0, low=99.0, close=100.5),
        # The second expected bar is missing.
        _closed_candle(BASE + 3 * INTERVAL_MS, high=102.0, low=99.0, close=101.0),
    ]
    horizon_end = BASE + 4 * INTERVAL_MS
    early = build_due_forward_markouts(
        opportunity,
        candles,
        as_of_ms=horizon_end,
    )
    assert any(row["horizon"] == "5M" for row in early)
    assert all(row["horizon"] != "15M" for row in early)

    late = build_due_forward_markouts(
        opportunity,
        candles,
        as_of_ms=horizon_end + DEFAULT_FINALIZATION_GRACE_MS,
    )
    fifteen = next(row for row in late if row["horizon"] == "15M")
    assert fifteen["status"] == "DATA_GAP"
    assert fifteen["bars_observed"] == 2
    assert fifteen["forward_return_percent"] is None
    assert fifteen["data_gap_detected"] is True


def test_duplicate_conflicting_future_bar_is_data_quality_error_after_grace():
    opportunity = _opportunity(score=60.0)
    candles = [
        _closed_candle(BASE + index * INTERVAL_MS, high=101.0, low=99.0, close=100.2)
        for index in range(1, 4)
    ]
    candles.append(
        _closed_candle(BASE + 2 * INTERVAL_MS, high=110.0, low=90.0, close=105.0)
    )
    records = build_due_forward_markouts(
        opportunity,
        candles,
        as_of_ms=BASE + 4 * INTERVAL_MS + DEFAULT_FINALIZATION_GRACE_MS,
    )
    fifteen = next(row for row in records if row["horizon"] == "15M")
    assert fifteen["status"] == "DATA_QUALITY_ERROR"
    assert fifteen["forward_return_percent"] is None


def test_swing_horizons_are_1h_2h_and_4h_not_scalp_horizons():
    opportunity = _opportunity(mode="SWING", score=75.0)
    candles = [
        _closed_candle(
            BASE + index * INTERVAL_MS,
            high=101.0,
            low=99.0,
            close=100.1,
        )
        for index in range(1, 49)
    ]
    records = build_due_forward_markouts(
        opportunity,
        candles,
        as_of_ms=BASE + 49 * INTERVAL_MS,
    )
    assert [row["horizon"] for row in records] == ["60M", "120M", "240M"]
    assert all(row["status"] == "COMPLETE" for row in records)


def test_markout_capture_ids_are_venue_and_source_observation_scoped():
    main = _opportunity(venue="MAIN", score=60.0)
    bybit = _opportunity(venue="BYBIT", score=60.0)
    candles = [
        _closed_candle(
            BASE + index * INTERVAL_MS,
            high=101.0,
            low=99.0,
            close=100.1,
        )
        for index in range(1, 4)
    ]
    main_markout = build_due_forward_markouts(
        main, candles, as_of_ms=BASE + 4 * INTERVAL_MS
    )[0]
    bybit_markout = build_due_forward_markouts(
        bybit, candles, as_of_ms=BASE + 4 * INTERVAL_MS
    )[0]
    assert main_markout["source_capture_id"] != bybit_markout["source_capture_id"]
    assert main_markout["capture_id"] != bybit_markout["capture_id"]


def test_invalid_or_unavailable_candles_never_produce_trade_outcomes():
    opportunity = _opportunity(score=60.0)
    records = build_due_forward_markouts(
        opportunity,
        [
            {"open_time": BASE + INTERVAL_MS, "high": 0, "low": 0, "close": 0},
            {"open_time": BASE + 2 * INTERVAL_MS, "high": 101, "low": 99, "close": 100},
            {"open_time": BASE + 3 * INTERVAL_MS, "high": 101, "low": 99, "close": 100},
        ],
        as_of_ms=BASE + 4 * INTERVAL_MS + DEFAULT_FINALIZATION_GRACE_MS,
    )
    fifteen = next(row for row in records if row["horizon"] == "15M")
    assert fifteen["status"] == "DATA_GAP"
    assert fifteen["is_trade_outcome"] is False

def test_selected_buy_markout_carries_selected_state_separately_from_near_miss():
    selected = _opportunity(signal="BUY", score=65.0)
    candles = [
        _closed_candle(BASE + INTERVAL_MS, high=101.0, low=99.0, close=100.5),
    ]
    markout = build_due_forward_markouts(
        selected,
        candles,
        as_of_ms=BASE + 2 * INTERVAL_MS,
    )
    assert len(markout) == 1
    assert markout[0]["selection_status"] == "SELECTED_BY_LEGACY_SIGNAL"
    assert markout[0]["score_band"] == "LEGACY_BUY_CANDIDATE"
    assert markout[0]["score"] == 65.0


def test_future_markout_rejects_close_outside_high_low_range():
    opportunity = _opportunity(score=60.0)
    candles = [
        _closed_candle(BASE + INTERVAL_MS, high=101.0, low=99.0, close=102.0),
        _closed_candle(BASE + 2 * INTERVAL_MS, high=101.0, low=99.0, close=100.2),
        _closed_candle(BASE + 3 * INTERVAL_MS, high=101.0, low=99.0, close=100.3),
    ]
    records = build_due_forward_markouts(
        opportunity,
        candles,
        as_of_ms=BASE + 4 * INTERVAL_MS + DEFAULT_FINALIZATION_GRACE_MS,
    )
    fifteen = next(row for row in records if row["horizon"] == "15M")
    assert fifteen["status"] == "DATA_GAP"
    assert fifteen["bars_observed"] == 2
    assert fifteen["forward_return_percent"] is None

def test_opportunity_json_schema_accepts_observation_and_all_scalp_markouts():
    import json
    from pathlib import Path

    import pytest

    jsonschema = pytest.importorskip(
        "jsonschema",
        reason="The dedicated opportunity-shadow workflow installs JSON Schema validation.",
    )
    Draft202012Validator = jsonschema.Draft202012Validator

    schema = json.loads(
        Path("schemas/paper_opportunity_shadow.v1.schema.json").read_text(encoding="utf-8")
    )
    validator = Draft202012Validator(schema)
    opportunity = _opportunity(score=60.0)
    validator.validate(opportunity)

    future_candles = [
        _closed_candle(
            BASE + index * INTERVAL_MS,
            high=101.0 + index,
            low=99.0 - index / 2,
            close=100.0 + index / 2,
        )
        for index in range(1, 7)
    ]
    markouts = build_due_forward_markouts(
        opportunity,
        future_candles,
        as_of_ms=BASE + 7 * INTERVAL_MS,
    )
    assert [row["horizon"] for row in markouts] == ["5M", "15M", "30M"]
    for markout in markouts:
        validator.validate(markout)


def test_decision_candle_rejects_invalid_ohlc_or_unaligned_open_time():
    invalid_close = _closed_candle(BASE, high=101.0, low=99.0, close=102.0)
    assert _opportunity(candle=invalid_close) is None
    unaligned = _closed_candle(BASE + 1, high=101.0, low=99.0, close=100.0)
    assert _opportunity(candle=unaligned, captured_at=BASE + INTERVAL_MS + 2) is None

def _markout_row(
    *,
    venue="MAIN",
    symbol="BTCUSDT",
    mode="SCALP",
    selection="SELECTED_BY_LEGACY_SIGNAL",
    source_id="source-1",
    status="COMPLETE",
    result=1.0,
    mfe=2.0,
    mae=-1.0,
):
    return {
        "record_type": "OPPORTUNITY_FORWARD_MARKOUT",
        "venue": venue,
        "symbol": symbol,
        "trade_mode": mode,
        "horizon": "15M",
        "selection_status": selection,
        "source_capture_id": source_id,
        "status": status,
        "forward_return_percent_after_estimated_fees": result if status == "COMPLETE" else None,
        "max_favorable_excursion_percent": mfe if status == "COMPLETE" else None,
        "max_adverse_excursion_percent": mae if status == "COMPLETE" else None,
    }


def test_comparison_is_isolated_by_venue_symbol_lane_and_horizon():
    rows = [
        _markout_row(source_id="main-selected", result=1.0),
        _markout_row(source_id="main-not-selected", selection="NOT_SELECTED_BY_LEGACY_SIGNAL", result=-0.5),
        _markout_row(venue="BYBIT", source_id="bybit-selected", result=0.4),
        _markout_row(symbol="ETHUSDT", source_id="eth-selected", result=0.8),
        _markout_row(mode="SWING", source_id="swing-selected", result=0.2),
    ]

    report = build_opportunity_markout_comparison(rows)

    assert len(report["groups"]) == 4
    main = next(
        row for row in report["groups"]
        if row["venue"] == "MAIN" and row["symbol"] == "BTCUSDT"
        and row["trade_mode"] == "SCALP"
    )
    assert main["selected"]["complete_n"] == 1
    assert main["selected"]["mean_forward_return_after_estimated_fees_pct"] == 1.0
    assert main["not_selected"]["complete_n"] == 1
    assert main["not_selected"]["mean_forward_return_after_estimated_fees_pct"] == -0.5
    assert main["mean_return_difference_selected_minus_not_selected_pct"] == 1.5
    assert not any(
        row["venue"] == "BYBIT" and row["not_selected"]["complete_n"] > 0
        for row in report["groups"]
    )


def test_comparison_ignores_exact_duplicates_and_excludes_conflicting_duplicate_sources():
    rows = [
        _markout_row(source_id="same", result=0.7),
        _markout_row(source_id="same", result=0.7),
        _markout_row(source_id="conflict", result=1.0),
        _markout_row(source_id="conflict", result=-1.0),
        _markout_row(
            source_id="gap",
            selection="NOT_SELECTED_BY_LEGACY_SIGNAL",
            status="DATA_GAP",
        ),
    ]

    report = build_opportunity_markout_comparison(rows)
    assert report["duplicate_identical_rows_ignored"] == 1
    assert report["conflicting_source_observations_excluded"] == 1
    group = report["groups"][0]
    assert group["selected"]["complete_n"] == 1
    assert group["selected"]["mean_forward_return_after_estimated_fees_pct"] == 0.7
    assert group["selected"]["data_gap_n"] == 0
    assert group["not_selected"]["complete_n"] == 0
    assert group["not_selected"]["data_gap_n"] == 1
    assert group["conflicting_source_observations"] == 1


def test_comparison_never_counts_incomplete_or_invalid_markout_as_a_win():
    rows = [
        _markout_row(source_id="complete", result=0.4),
        _markout_row(
            source_id="quality",
            selection="NOT_SELECTED_BY_LEGACY_SIGNAL",
            status="DATA_QUALITY_ERROR",
        ),
        {"venue": "MIXED", "source_capture_id": "invalid"},
    ]
    report = build_opportunity_markout_comparison(rows)
    group = report["groups"][0]
    assert group["selected"]["wins"] == 1
    assert group["not_selected"]["complete_n"] == 0
    assert group["not_selected"]["data_quality_error_n"] == 1
    assert report["invalid_rows_ignored"] == 1

def test_comparison_excludes_source_id_reused_across_selection_states():
    rows = [
        _markout_row(
            source_id="identity-collision",
            selection="SELECTED_BY_LEGACY_SIGNAL",
            result=0.6,
        ),
        _markout_row(
            source_id="identity-collision",
            selection="NOT_SELECTED_BY_LEGACY_SIGNAL",
            result=-0.2,
        ),
    ]
    report = build_opportunity_markout_comparison(rows)
    assert report["conflicting_source_observations_excluded"] == 1
    assert len(report["groups"]) == 1
    group = report["groups"][0]
    assert group["selected"]["complete_n"] == 0
    assert group["not_selected"]["complete_n"] == 0
    assert group["conflicting_source_observations"] == 1

