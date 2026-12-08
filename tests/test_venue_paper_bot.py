from __future__ import annotations

import logging
from types import SimpleNamespace

import venue_paper_bot


class _ReadOnlyCoordinator:
    def __init__(self, records=None, error=None):
        self.records = list(records or [])
        self.error = error
        self.read_calls = 0
        self.snapshot_calls = 0

    def read_all_records(self):
        self.read_calls += 1
        if self.error is not None:
            raise self.error
        return list(self.records)

    def snapshot(self):
        self.snapshot_calls += 1
        return {
            "available": True,
            "mode": "PAPER_ONLY",
            "contexts": {},
        }


def test_structural_stop_report_reads_only_the_selected_venue_store(monkeypatch):
    coordinator = _ReadOnlyCoordinator()
    runtime = SimpleNamespace(
        runner=SimpleNamespace(monitor_only=False),
        coordinator=coordinator,
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "BYBIT")

    response = venue_paper_bot.app.test_client().get(
        "/paper/structural-stop-comparison"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["mode"] == "PAPER_ONLY"
    assert payload["current_service_venue"] == "BYBIT"
    assert payload["trial_name"] == "PAPER_STRUCTURAL_STOP_COMPARISON"
    assert coordinator.read_calls == 1
    assert coordinator.snapshot_calls == 1


def test_structural_stop_report_is_unavailable_in_monitor_only_mode(monkeypatch):
    runtime = SimpleNamespace(
        runner=SimpleNamespace(monitor_only=True),
        coordinator=None,
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "OKX")

    response = venue_paper_bot.app.test_client().get(
        "/paper/structural-stop-comparison"
    )

    assert response.status_code == 503
    payload = response.get_json()
    assert payload["available"] is False
    assert payload["venue"] == "OKX"
    assert payload["reason"] == (
        "STRUCTURAL_STOP_COMPARISON_DISABLED_IN_MONITOR_ONLY_MODE"
    )


def test_structural_stop_report_returns_safe_error_when_store_read_fails(monkeypatch):
    coordinator = _ReadOnlyCoordinator(error=RuntimeError("database unavailable"))
    runtime = SimpleNamespace(
        runner=SimpleNamespace(monitor_only=False),
        coordinator=coordinator,
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "BYBIT")

    response = venue_paper_bot.app.test_client().get(
        "/paper/structural-stop-comparison"
    )

    assert response.status_code == 503
    payload = response.get_json()
    assert payload["available"] is False
    assert payload["reason"] == "STRUCTURAL_STOP_COMPARISON_READ_FAILED"
    assert payload["error"] == "RuntimeError"
    assert coordinator.read_calls == 1
    assert coordinator.snapshot_calls == 0


def test_structural_stop_report_is_unavailable_before_runtime_is_ready(monkeypatch):
    monkeypatch.setattr(venue_paper_bot, "_runtime", None)
    monkeypatch.setattr(venue_paper_bot, "_venue", "BYBIT")

    response = venue_paper_bot.app.test_client().get(
        "/paper/structural-stop-comparison"
    )

    assert response.status_code == 503
    payload = response.get_json()
    assert payload["available"] is False
    assert payload["reason"] == "PAPER_BOT_NOT_READY"


def test_daily_structural_stop_audit_logs_pending_position_ids(monkeypatch, caplog):
    coordinator = _ReadOnlyCoordinator()
    runtime = SimpleNamespace(
        runner=SimpleNamespace(monitor_only=False),
        coordinator=coordinator,
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "BYBIT")
    monkeypatch.setattr(
        venue_paper_bot,
        "build_structural_stop_comparison_report",
        lambda records: {
            "available": True,
            "mode": "PAPER_ONLY",
            "trial_name": "PAPER_STRUCTURAL_STOP_COMPARISON",
            "coverage": {
                "unique_positions_started": 1,
                "positions_completed": 0,
                "positions_active": 1,
            },
            "comparison": {
                "paired_decisive_positions": 0,
                "structural_better": 0,
                "structural_worse": 0,
                "equal": 0,
            },
            "sample_progress_by_venue_and_trade_mode": {
                "BYBIT|SWING": {
                    "completed": 1,
                    "remaining": 49,
                    "samples": [
                        {
                            "position_id": "POS-COMPLETED-1",
                            "source_capture_id": "CAPTURE-1",
                            "symbol": "XLMUSDT",
                            "venue": "BYBIT",
                            "venue_mode": "BYBIT_HOSTED_PAPER_LAB",
                            "trade_mode": "SWING",
                            "entry_capture_at_utc": "2026-12-01T07:31:34+00:00",
                            "completed_at_utc": "2026-12-02T07:31:34+00:00",
                            "classification": "STRUCTURAL_TIGHTER",
                            "atr_status": "STOP_HIT",
                            "structural_status": "TARGET_HIT",
                            "atr_net_return_percent_after_estimated_fees": -0.99,
                            "structural_net_return_percent_after_estimated_fees": 1.5,
                            "structural_minus_atr_net_return_percent": 2.49,
                            "actual_paper_status": "CLOSED",
                            "actual_paper_exit_price": 0.1251,
                            "actual_paper_exit_reason": "STOP_LOSS",
                            "actual_paper_net_pnl_after_fees": 0.03,
                            "actual_paper_fees": 0.02,
                        }
                    ],
                }
            },
            "active_positions": [
                {
                    "position_id": "POS-76f89287180c",
                    "symbol": "XLMUSDT",
                    "venue": "BYBIT",
                    "trade_mode": "SWING",
                    "atr_status": "STOP_HIT",
                    "structural_status": "STOP_HIT",
                }
            ],
        },
    )
    caplog.set_level(logging.WARNING)

    venue_paper_bot._emit_structural_stop_comparison_progress()

    assert "[PAPER-STRUCTURAL-STOP-DAILY-AUDIT]" in caplog.text
    assert "POS-76f89287180c" in caplog.text
    assert "XLMUSDT" in caplog.text
    assert "POS-COMPLETED-1" in caplog.text
    assert "CAPTURE-1" in caplog.text
    assert "STOP_LOSS" in caplog.text
    assert "structural_minus_atr_net_return_percent" in caplog.text
    assert coordinator.read_calls == 1
    assert coordinator.snapshot_calls == 1


def test_standalone_paper_loop_interval_falls_back_for_non_finite_config(monkeypatch):
    for value in ("NaN", "Infinity", "-Infinity", "not-a-number"):
        monkeypatch.setenv("PAPER_LOOP_SECONDS", value)
        assert venue_paper_bot._paper_loop_interval_seconds() == 30.0


def test_standalone_paper_loop_interval_preserves_existing_minimum(monkeypatch):
    monkeypatch.setenv("PAPER_LOOP_SECONDS", "1")
    assert venue_paper_bot._paper_loop_interval_seconds() == 5.0
    monkeypatch.setenv("PAPER_LOOP_SECONDS", "42.5")
    assert venue_paper_bot._paper_loop_interval_seconds() == 42.5
