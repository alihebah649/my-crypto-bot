from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.paper_venue_forensic_report import (
    build_linked_venue_paper_report,
    build_venue_shadow_experiment_report,
)


class FakeOutcomeStore:
    def __init__(self, rows, error=None):
        self.rows = list(rows)
        self.last_error = error
        self.requested_range = None

    def read_time_range(self, field, start_utc, end_utc):
        self.requested_range = (field, start_utc, end_utc)
        return list(self.rows)


class FakeCaptureStore:
    def __init__(self, rows, error=None):
        self.rows = list(rows)
        self.last_error = error
        self.requested_values = None

    def read_by_payload_values(self, field, values):
        self.requested_values = (field, set(values))
        return [
            row for row in self.rows
            if str(row.get(field) or "") in set(values)
        ]


def _sample_records():
    outcome = {
        "position_id": "POS-BYBIT-1",
        "symbol": "BTCUSDT",
        "trade_mode": "SCALP",
        "status": "CLOSED",
        "closed_at_utc": "2026-12-05T10:00:00+00:00",
        "entry_price": 100.0,
        "entry_stop_loss": 98.0,
        "quantity": 1.0,
        "realized_pnl": -0.2,
        "gross_pnl": -0.1,
        "fees": 0.1,
        "close_reason": "STOP_LOSS",
        "entry_v2": {"capture_id": "CAP-BYBIT-1"},
    }
    capture = {
        "capture_id": "CAP-BYBIT-1",
        "position_id": "POS-BYBIT-1",
        "symbol": "BTCUSDT",
        "candidate": {
            "symbol": "BTCUSDT",
            "trade_mode": "SCALP",
            "score": 66,
            "entry_price": 100.0,
            "stop_loss": 98.0,
        },
        "legacy_result": {"trade_mode": "SCALP", "score": 66, "atr": 1.0},
        "entry_scenario": {
            "trade_mode": "SCALP",
            "risk": {"target_price": 104.0, "reward_risk": 2.0},
        },
        "v2_decision": {"approved": True, "decision": "APPROVE"},
    }
    return outcome, capture


def test_linked_venue_report_reads_only_captures_for_windowed_closed_outcomes():
    outcome, capture = _sample_records()
    unrelated_capture = {
        "capture_id": "CAP-OTHER",
        "position_id": "POS-OTHER",
        "symbol": "ETHUSDT",
    }
    outcomes = FakeOutcomeStore([outcome])
    captures = FakeCaptureStore([capture, unrelated_capture])

    report = build_linked_venue_paper_report(
        "BYBIT",
        outcomes,
        captures,
        start_utc="2026-12-01T00:00:00+00:00",
        end_utc="2026-12-06T00:00:00+00:00",
    )

    assert outcomes.requested_range == (
        "closed_at_utc",
        "2026-12-01T00:00:00+00:00",
        "2026-12-06T00:00:00+00:00",
    )
    assert captures.requested_values == ("position_id", {"POS-BYBIT-1"})
    assert report["coverage"]["outcome_records_read"] == 1
    assert report["coverage"]["entry_captures_read"] == 1
    assert report["coverage"]["matched_closed_trades"] == 1
    assert report["overall"]["losses"] == 1
    assert report["overall"]["net_pnl_after_fees"] == -0.2
    assert report["classification_shadow"]["rules"]["adaptive_scalp"]["by_trade_mode"]["SCALP"]["remaining"] == 50
    assert report["net_floor_sample_progress"]["cohorts"]["SCALP"]["remaining"] == 50
    assert report["capture_read_policy"] == "ONLY_ENTRY_CAPTURES_REFERENCED_BY_WINDOWED_CLOSED_OUTCOMES"


def test_linked_venue_report_fails_closed_on_outcome_or_capture_read_errors():
    outcome, capture = _sample_records()
    outcome_store = FakeOutcomeStore([outcome], error="database unavailable")
    capture_store = FakeCaptureStore([capture])

    with pytest.raises(RuntimeError, match="PAPER_OUTCOME_READ_FAILED"):
        build_linked_venue_paper_report(
            "BYBIT",
            outcome_store,
            capture_store,
            start_utc="2026-12-01T00:00:00+00:00",
            end_utc="2026-12-06T00:00:00+00:00",
        )

    outcome_store.last_error = None
    capture_store.last_error = "database unavailable"
    with pytest.raises(RuntimeError, match="ENTRY_CAPTURE_READ_FAILED"):
        build_linked_venue_paper_report(
            "OKX",
            outcome_store,
            capture_store,
            start_utc="2026-12-01T00:00:00+00:00",
            end_utc="2026-12-06T00:00:00+00:00",
        )


def test_single_venue_shadow_report_preserves_five_experiment_progress_and_utc_window():
    outcome, capture = _sample_records()
    outcomes = FakeOutcomeStore([outcome])
    captures = FakeCaptureStore([capture])
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

    payload = build_venue_shadow_experiment_report(
        "OKX",
        outcomes,
        captures,
        window_days=90,
        now=now,
    )

    assert payload["available"] is True
    assert payload["venue"] == "OKX"
    assert payload["window_start_utc"] == "2026-09-07T12:00:00+00:00"
    assert payload["window_end_utc"] == "2026-12-06T12:00:00+00:00"
    assert set(payload["classification_shadow"]["by_venue"]["OKX"]["rules"]) == {
        "adaptive_scalp",
        "neutral_low_score",
        "maturity",
        "recovery_follow_through",
    }
    assert payload["net_floor_sample_progress"]["by_venue"]["OKX"]["cohorts"]["SCALP"]["sample_target"] == 50
    assert payload["safety"] == "READ_ONLY_DIAGNOSTICS_NO_STRATEGY_OR_EXECUTION_CHANGES"


def test_shadow_report_rejects_non_positive_window():
    outcomes = FakeOutcomeStore([])
    captures = FakeCaptureStore([])
    with pytest.raises(ValueError, match="WINDOW_DAYS_MUST_BE_POSITIVE"):
        build_venue_shadow_experiment_report(
            "BYBIT",
            outcomes,
            captures,
            window_days=0,
        )
