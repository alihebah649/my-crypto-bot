from __future__ import annotations

from core.paper_price_action_pattern_runtime import (
    PaperPriceActionPatternRuntime,
    advance_pattern_watch,
    build_pattern_watch,
)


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

class _FakePatternStore:
    def __init__(self, records=None):
        self.rows = {
            str(row.get("record_id")): dict(row)
            for row in (records or [])
        }
        self.last_error = None
        self.upsert_calls = 0
        self.upsert_many_calls = 0
        self.identity_lookups = 0

    def read_by_payload_values(self, field, values):
        allowed = set(values)
        self.last_error = None
        return [
            dict(row) for row in self.rows.values()
            if row.get(field) in allowed
        ]

    def existing_identity_keys(self, identity_keys):
        self.identity_lookups += 1
        return {key for key in identity_keys if key in self.rows}

    def upsert(self, record):
        self.upsert_calls += 1
        self.rows[str(record["record_id"])] = dict(record)
        self.last_error = None
        return True

    def upsert_many(self, records):
        self.upsert_many_calls += 1
        for record in records:
            self.rows[str(record["record_id"])] = dict(record)
        self.last_error = None
        return len(records)


class _FakePatternStream:
    def __init__(self, candles=None):
        self.candles = list(candles or [])
        self.calls = []

    def get_kline_history(self, symbol, timeframe, limit):
        self.calls.append((symbol, timeframe, limit))
        return list(self.candles)


def test_observe_batches_new_pattern_watch_upserts(monkeypatch):
    import core.paper_price_action_pattern_runtime as runtime_module

    events = [
        _event(),
        dict(_event(), event_id="event-456", pattern="TRIPLE_BOTTOM"),
    ]

    def analyze(_rows, *, symbol, timeframe):
        if timeframe != "5m":
            return {"patterns": []}
        return {"patterns": [dict(event, symbol=symbol) for event in events]}

    monkeypatch.setattr(runtime_module, "analyze_price_action_patterns", analyze)
    store = _FakePatternStore()
    runtime = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=_FakePatternStream(),
        symbols=["BTCUSDT"],
        evidence_store=store,
    )

    assert runtime.observe() == 2
    assert store.identity_lookups == 1
    assert store.upsert_many_calls == 1
    assert store.upsert_calls == 0
    assert len(store.rows) == 2
    assert runtime.snapshot()["detected_events"] == 2
    assert runtime.snapshot()["active_watches"] == 2


def test_advance_batches_final_pattern_watch_upserts():
    watch = build_pattern_watch(
        _event(), venue="MAIN", venue_mode="MIXED", fee_rate_per_side=0.001
    )
    store = _FakePatternStore([watch])
    stream = _FakePatternStream(_future_rows(24))
    runtime = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=stream,
        symbols=["BTCUSDT"],
        evidence_store=store,
    )

    assert runtime.snapshot()["active_watches"] == 1
    assert runtime.advance() == 1
    assert store.upsert_many_calls == 1
    assert store.upsert_calls == 0
    assert store.rows[watch["record_id"]]["record_type"] == "FINAL"
    assert runtime.snapshot()["active_watches"] == 0
    assert runtime.snapshot()["completed_samples"] == 1

