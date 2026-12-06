from __future__ import annotations

from core.paper_price_action_pattern_runtime import advance_pattern_watch, build_pattern_watch


def _event():
    return {
        "event_id": "event-123",
        "symbol": "BTCUSDT",
        "timeframe": "5m",
        "trade_mode": "SCALP",
        "pattern": "DOUBLE_BOTTOM",
        "direction": "BULLISH",
        "pattern_state": "CONFIRMED",
        "confirmation_type": "NECKLINE_BREAK",
        "signal_open_time_ms": 1_800_000,
        "signal_price": 100.0,
        "reference_level": 99.0,
        "pivot_open_times_ms": [600_000, 1_200_000],
        "pivot_levels": [95.0, 95.2],
    }


def _future_rows(count=24, start=2_100_000):
    return [
        {
            "open_time": start + index * 300_000,
            "open": 100.0 + index * 0.1,
            "high": 100.5 + index * 0.1,
            "low": 99.7 + index * 0.1,
            "close": 100.3 + index * 0.1,
            "is_closed": True,
        }
        for index in range(count)
    ]


def test_build_watch_uses_unique_event_identity_and_spot_safe_directional_caveat():
    watch = build_pattern_watch(
        _event(), venue="MAIN", venue_mode="MIXED", fee_rate_per_side=0.001
    )
    assert watch["record_id"] == "PATTERN:event-123"
    assert watch["record_type"] == "WATCH"
    assert watch["max_bars"] == 24
    assert watch["estimated_round_trip_cost_percent"] == 0.2
    assert "short trade is simulated" in watch["measurement_caveat"].lower()


def test_forward_outcome_waits_for_24_new_closed_bars_and_deducts_fee_hurdle():
    watch = build_pattern_watch(
        _event(), venue="MAIN", venue_mode="MIXED", fee_rate_per_side=0.001
    )
    partial, changed = advance_pattern_watch(watch, _future_rows(12))
    assert changed is True
    assert partial["record_type"] == "WATCH"
    assert partial["bars_observed"] == 12

    final, completed = advance_pattern_watch(partial, _future_rows(24)[12:])
    assert completed is True
    assert final["record_type"] == "FINAL"
    assert final["status"] == "COMPLETED"
    assert final["sample_eligible"] is True
    assert final["directional_return_after_estimated_cost_percent"] > 0
    assert final["result_class"] == "DIRECTIONAL_FOLLOW_THROUGH"


def test_bearish_follow_through_is_directional_not_spot_trade_profit():
    event = dict(_event(), event_id="event-bear", direction="BEARISH")
    watch = build_pattern_watch(event, venue="BYBIT", venue_mode="BYBIT_HOSTED_PAPER_LAB", fee_rate_per_side=0.001)
    falling = [
        {
            "open_time": 2_100_000 + index * 300_000,
            "open": 100.0 - index * 0.2,
            "high": 100.2 - index * 0.2,
            "low": 99.5 - index * 0.2,
            "close": 99.8 - index * 0.2,
            "is_closed": True,
        }
        for index in range(24)
    ]
    final, completed = advance_pattern_watch(watch, falling)
    assert completed is True
    assert final["directional_return_percent"] > 0
    assert "No order" in final["measurement_caveat"]


def test_candle_gap_is_excluded_not_counted_as_a_loss():
    watch = build_pattern_watch(_event(), venue="OKX", venue_mode="OKX_HOSTED_PAPER_LAB", fee_rate_per_side=0.001)
    gap = [{
        "open_time": 2_100_000 + 3 * 300_000,
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "is_closed": True,
    }]
    final, changed = advance_pattern_watch(watch, gap)
    assert changed is True
    assert final["record_type"] == "FINAL"
    assert final["status"] == "DATA_GAP"
    assert final["sample_eligible"] is False


def test_neutral_structure_is_catalogued_but_never_a_directional_sample():
    event = dict(_event(), event_id="neutral-1", pattern="RECTANGLE", direction="NEUTRAL")
    record = build_pattern_watch(event, venue="OKX", venue_mode="OKX_HOSTED_PAPER_LAB", fee_rate_per_side=0.001)
    assert record["record_type"] == "STRUCTURE"
    assert record["status"] == "STRUCTURE_ONLY"
    assert record["sample_eligible"] is False
