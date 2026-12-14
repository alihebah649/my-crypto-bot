from __future__ import annotations

from core.paper_price_action_pattern_runtime import (
    PaperPriceActionPatternRuntime,
    advance_pattern_watch,
    build_pattern_watch,
)


def _event(event_id="event-123", signal_time=1_800_000):
    return {
        "event_id": event_id,
        "symbol": "BTCUSDT",
        "timeframe": "5m",
        "trade_mode": "SCALP",
        "pattern": "DOUBLE_BOTTOM",
        "direction": "BULLISH",
        "pattern_state": "CONFIRMED",
        "confirmation_type": "NECKLINE_BREAK",
        "signal_open_time_ms": signal_time,
        "signal_price": 100.0,
        "reference_level": 99.0,
        "pivot_open_times_ms": [600_000, 1_200_000],
        "pivot_levels": [95.0, 95.2],
    }


def _history_rows(count=40, *, start=0, interval=300_000):
    return [
        {
            "open_time": start + index * interval,
            "open": 100.0 + index * 0.1,
            "high": 100.5 + index * 0.1,
            "low": 99.7 + index * 0.1,
            "close": 100.3 + index * 0.1,
            "volume": 100.0,
            "is_closed": True,
        }
        for index in range(count)
    ]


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
    watch = build_pattern_watch(
        event, venue="BYBIT", venue_mode="BYBIT_HOSTED_PAPER_LAB", fee_rate_per_side=0.001
    )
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
    watch = build_pattern_watch(
        _event(), venue="OKX", venue_mode="OKX_HOSTED_PAPER_LAB", fee_rate_per_side=0.001
    )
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
    record = build_pattern_watch(
        event, venue="OKX", venue_mode="OKX_HOSTED_PAPER_LAB", fee_rate_per_side=0.001
    )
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
        self.last_error = None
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


def test_observe_batches_events_and_initial_scan_cursors(monkeypatch):
    import core.paper_price_action_pattern_runtime as runtime_module

    events = [
        _event(),
        dict(_event("event-456"), pattern="TRIPLE_BOTTOM"),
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
        stream=_FakePatternStream(_history_rows()),
        symbols=["BTCUSDT"],
        evidence_store=store,
    )

    assert runtime.observe() == 2
    assert store.identity_lookups == 1
    assert store.upsert_many_calls == 1
    assert store.upsert_calls == 0
    event_rows = [row for row in store.rows.values() if row.get("record_type") in {"WATCH", "STRUCTURE", "FINAL"}]
    cursor_rows = [row for row in store.rows.values() if row.get("record_type") == "CURSOR_STATE"]
    assert len(event_rows) == 2
    assert len(cursor_rows) == 1
    assert len(cursor_rows[0]["scan_cursors"]) == 4
    assert runtime.snapshot()["detected_events"] == 2
    assert runtime.snapshot()["active_watches"] == 2


def test_incremental_scan_catches_each_new_candle_and_batches_at_checkpoint(monkeypatch):
    import core.paper_price_action_pattern_runtime as runtime_module

    stream = _FakePatternStream(_history_rows())
    store = _FakePatternStore()
    event_times = {40 * 300_000, 41 * 300_000}

    def analyze(rows, *, symbol, timeframe):
        if timeframe != "5m" or not rows or int(rows[-1]["open_time"]) not in event_times:
            return {"patterns": []}
        open_time = int(rows[-1]["open_time"])
        event = dict(
            _event(f"event-{open_time}", signal_time=open_time),
            symbol=symbol,
        )
        return {"patterns": [event]}

    monkeypatch.setattr(runtime_module, "analyze_price_action_patterns", analyze)
    runtime = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=stream,
        symbols=["BTCUSDT"],
        evidence_store=store,
    )
    runtime.observe()
    assert store.upsert_many_calls == 1  # first cursor checkpoint

    stream.candles = _history_rows(42)
    assert runtime.observe() == 2
    assert store.upsert_many_calls == 1  # the two new events are buffered, not written yet
    assert runtime.snapshot()["pending_persistence_records"] >= 3
    assert runtime.snapshot()["active_watches"] == 2

    # Simulate a process restart before the next checkpoint. Only the previous
    # committed cursors are restored, so the same new candles must be replayed.
    restarted = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=stream,
        symbols=["BTCUSDT"],
        evidence_store=store,
    )
    assert restarted.observe() == 2
    assert store.upsert_many_calls == 1

    current_time = runtime_module.time.time()
    monkeypatch.setattr(runtime_module.time, "time", lambda: current_time + 901.0)
    assert restarted.observe() == 0
    assert store.upsert_many_calls == 2
    persisted_events = {
        row.get("event_id")
        for row in store.rows.values()
        if row.get("record_type") == "WATCH"
    }
    assert {f"event-{40 * 300_000}", f"event-{41 * 300_000}"} <= persisted_events


def test_advance_batches_final_pattern_updates_and_preserves_sample_eligibility():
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


def test_replay_keeps_first_signal_candle_for_repeated_structure_identity(monkeypatch):
    import core.paper_price_action_pattern_runtime as runtime_module

    stream = _FakePatternStream(_history_rows())
    store = _FakePatternStore()
    event_times = {40 * 300_000, 41 * 300_000}

    def analyze(rows, *, symbol, timeframe):
        if timeframe != "5m" or not rows or int(rows[-1]["open_time"]) not in event_times:
            return {"patterns": []}
        open_time = int(rows[-1]["open_time"])
        return {
            "patterns": [
                dict(_event("stable-structure", signal_time=open_time), symbol=symbol)
            ]
        }

    monkeypatch.setattr(runtime_module, "analyze_price_action_patterns", analyze)
    runtime = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=stream,
        symbols=["BTCUSDT"],
        evidence_store=store,
    )
    runtime.observe()
    stream.candles = _history_rows(42)

    assert runtime.observe() == 1
    pending = runtime._pending_records["PATTERN:stable-structure"]
    assert pending["signal_open_time_ms"] == 40 * 300_000


def test_restore_retries_after_transient_database_read_failure(monkeypatch):
    class _FailOnceReadStore(_FakePatternStore):
        def __init__(self, records):
            super().__init__(records)
            self.read_attempts = 0

        def read_by_payload_values(self, field, values):
            self.read_attempts += 1
            if self.read_attempts == 1:
                self.last_error = "TEMPORARY_READ_FAILURE"
                return []
            return super().read_by_payload_values(field, values)

    watch = build_pattern_watch(
        _event(), venue="MAIN", venue_mode="MIXED", fee_rate_per_side=0.001
    )
    cursor = {
        "schema_version": 1,
        "trial_name": "PAPER_PRICE_ACTION_PATTERN",
        "record_type": "CURSOR_STATE",
        "record_id": "PATTERN_CURSOR_STATE:MAIN",
        "venue": "MAIN",
        "scan_cursors": {
            f"BTCUSDT|{timeframe}": 0
            for timeframe in ("5m", "15m", "1h", "4h")
        },
    }
    store = _FailOnceReadStore([watch, cursor])
    runtime = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=_FakePatternStream(_history_rows(5)),
        symbols=["BTCUSDT"],
        evidence_store=store,
    )
    assert runtime._restored is False
    assert runtime.snapshot()["active_watches"] == 0

    import core.paper_price_action_pattern_runtime as runtime_module
    monkeypatch.setattr(
        runtime_module,
        "analyze_price_action_patterns",
        lambda *_args, **_kwargs: {"patterns": []},
    )
    runtime.observe()

    assert store.read_attempts == 2
    assert runtime._restored is True
    assert runtime.snapshot()["active_watches"] == 1
    assert "event-123" in runtime._active


def test_pattern_analysis_restarts_context_after_missing_candle(monkeypatch):
    import core.paper_price_action_pattern_runtime as runtime_module

    candles = [
        {
            "open_time": open_time,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 100.0,
            "is_closed": True,
        }
        for open_time in (0, 300_000, 900_000, 1_200_000)
    ]
    seen_prefixes = []

    def analyze(rows, *, symbol, timeframe):
        if timeframe == "5m":
            seen_prefixes.append([int(row["open_time"]) for row in rows])
        return {"patterns": []}

    monkeypatch.setattr(runtime_module, "analyze_price_action_patterns", analyze)
    runtime = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=_FakePatternStream(candles),
        symbols=["BTCUSDT"],
        evidence_store=_FakePatternStore(),
    )
    runtime._last_processed_open_time = {
        ("BTCUSDT", timeframe): 300_000
        for timeframe in ("5m", "15m", "1h", "4h")
    }
    runtime.observe()

    assert seen_prefixes == [[900_000], [900_000, 1_200_000]]
    assert runtime.snapshot()["scan_gap_count"] == 1


def test_failed_atomic_checkpoint_is_replayed_after_restart(monkeypatch):
    class _FailOnceWriteStore(_FakePatternStore):
        def __init__(self):
            super().__init__()
            self.fail_next_write = True

        def upsert_many(self, records):
            if self.fail_next_write:
                self.fail_next_write = False
                self.last_error = "TEMPORARY_WRITE_FAILURE"
                return 0
            return super().upsert_many(records)

    import core.paper_price_action_pattern_runtime as runtime_module

    stream = _FakePatternStream(_history_rows(40))
    store = _FailOnceWriteStore()

    def analyze(rows, *, symbol, timeframe):
        if timeframe != "5m":
            return {"patterns": []}
        return {"patterns": [dict(_event(), symbol=symbol)]}

    monkeypatch.setattr(runtime_module, "analyze_price_action_patterns", analyze)
    first = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=stream,
        symbols=["BTCUSDT"],
        evidence_store=store,
    )
    assert first.observe() == 1
    assert store.rows == {}
    assert first.snapshot()["pending_persistence_records"] > 0

    # No cursor or event record was committed: a new process must replay from
    # its current candle cache and persist both together.
    restarted = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=stream,
        symbols=["BTCUSDT"],
        evidence_store=store,
    )
    assert restarted.observe() == 1
    assert any(row.get("record_type") == "CURSOR_STATE" for row in store.rows.values())
    assert any(row.get("event_id") == "event-123" for row in store.rows.values())


def test_initial_scan_uses_only_latest_contiguous_candle_segment(monkeypatch):
    import core.paper_price_action_pattern_runtime as runtime_module

    candles = [
        {
            "open_time": open_time,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 100.0,
            "is_closed": True,
        }
        for open_time in (0, 300_000, 900_000, 1_200_000)
    ]
    seen = []

    def analyze(rows, *, symbol, timeframe):
        if timeframe == "5m":
            seen.append([int(row["open_time"]) for row in rows])
        return {"patterns": []}

    monkeypatch.setattr(runtime_module, "analyze_price_action_patterns", analyze)
    runtime = PaperPriceActionPatternRuntime(
        venue="MAIN",
        venue_mode="MIXED",
        stream=_FakePatternStream(candles),
        symbols=["BTCUSDT"],
        evidence_store=_FakePatternStore(),
    )

    runtime.observe()

    assert seen == [[900_000, 1_200_000]]
    assert runtime.snapshot()["scan_gap_count"] == 1
