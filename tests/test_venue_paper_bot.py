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



def test_venue_daily_report_reads_only_selected_service_store_for_aden_day(monkeypatch):
    from types import SimpleNamespace

    class _OutcomeStore:
        last_error = None

        def __init__(self):
            self.query = None

        def read_time_range(self, field, start, end):
            self.query = (field, start, end)
            return [{
                "symbol": "HBARUSDT",
                "trade_mode": "SWING",
                "realized_pnl": -0.3752,
                "gross_pnl": -0.2755,
                "fees": 0.0997,
                "close_reason": "STOP_LOSS",
            }]

    store = _OutcomeStore()
    lab = SimpleNamespace(
        outcomes=store,
        adapter=SimpleNamespace(balance=SimpleNamespace(cash=991.93)),
        repository=SimpleNamespace(get_open_positions=lambda: []),
    )
    runtime = SimpleNamespace(
        venue="BYBIT",
        runner=SimpleNamespace(monitor_only=False),
        lab=lab,
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "BYBIT")

    report = venue_paper_bot._venue_daily_report_for_date("2026-12-12")

    assert store.query == (
        "closed_at_utc",
        "2026-12-11T21:00:00+00:00",
        "2026-12-12T21:00:00+00:00",
    )
    assert "BOT: BYBIT PAPER LAB" in report
    assert "HBAR" in report
    assert "صافي بعد الرسوم: -0.38$" in report
    assert "رصيد Paper الحالي: $991.93" in report


def test_venue_daily_report_build_rejects_unready_or_monitor_only_runtime(monkeypatch):
    monkeypatch.setattr(venue_paper_bot, "_runtime", None)
    try:
        venue_paper_bot._venue_daily_report_for_date("2026-12-12")
    except RuntimeError as exc:
        assert "PAPER_BOT_NOT_READY" in str(exc)
    else:
        raise AssertionError("unready venue runtime must fail closed")

    runtime = SimpleNamespace(runner=SimpleNamespace(monitor_only=True))
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    try:
        venue_paper_bot._venue_daily_report_for_date("2026-12-12")
    except RuntimeError as exc:
        assert "PAPER_VENUE_EVIDENCE_UNAVAILABLE" in str(exc)
    else:
        raise AssertionError("monitor-only venue runtime must not build durable report")


def test_venue_daily_report_endpoint_is_read_only_and_date_validated(monkeypatch):
    monkeypatch.setattr(venue_paper_bot, "_venue", "OKX")
    monkeypatch.setattr(
        venue_paper_bot,
        "_venue_daily_report_for_date",
        lambda date_key: f"OKX report {date_key}",
    )

    client = venue_paper_bot.app.test_client()
    response = client.get("/paper/daily-report/2026-12-12")
    assert response.status_code == 200
    assert response.get_json() == {
        "available": True,
        "mode": "PAPER_ONLY",
        "venue": "OKX",
        "date": "2026-12-12",
        "report": "OKX report 2026-12-12",
    }

    invalid = client.get("/paper/daily-report/not-a-date")
    assert invalid.status_code == 400
    assert invalid.get_json()["reason"] == "INVALID_DATE"


def test_venue_daily_report_build_surfaces_outcome_store_errors(monkeypatch):
    from types import SimpleNamespace

    class _OutcomeStore:
        last_error = "database unavailable"

        def read_time_range(self, _field, _start, _end):
            return []

    runtime = SimpleNamespace(
        venue="OKX",
        runner=SimpleNamespace(monitor_only=False),
        lab=SimpleNamespace(
            outcomes=_OutcomeStore(),
            adapter=SimpleNamespace(balance=SimpleNamespace(cash=1000.0)),
            repository=SimpleNamespace(get_open_positions=lambda: []),
        ),
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "OKX")

    try:
        venue_paper_bot._venue_daily_report_for_date("2026-12-12")
    except RuntimeError as exc:
        assert "PAPER_VENUE_OUTCOME_READ_FAILED" in str(exc)
    else:
        raise AssertionError("store errors must not produce empty success reports")



class _AggregateOutcomeStore:
    def __init__(self, result=None, error=None):
        self.result = result or {
            "window_days": 7,
            "window_basis": "paper_evidence.recorded_at",
            "total": {"records": 3, "wins": 2, "losses": 1, "net_pnl": 1.54},
            "by_trade_mode": {"SCALP": {"records": 2}, "SWING": {"records": 1}},
            "by_close_reason": {"STOP_LOSS": {"records": 1}},
        }
        self.error = error
        self.calls = []

    @property
    def last_error(self):
        return self.error

    def aggregate_outcomes_window(self, days=7):
        self.calls.append(days)
        return self.result


def test_compact_analytics_endpoint_returns_only_local_aggregates(monkeypatch):
    store = _AggregateOutcomeStore()
    runtime = SimpleNamespace(
        venue="BYBIT",
        runner=SimpleNamespace(monitor_only=False),
        lab=SimpleNamespace(outcomes=store),
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "BYBIT")

    response = venue_paper_bot.app.test_client().get("/paper/analytics/summary/30")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["venue"] == "BYBIT"
    assert payload["window_days"] == 30
    assert payload["raw_trade_rows_exported"] is False
    assert payload["raw_candle_rows_exported"] is False
    assert payload["summary"]["total"]["net_pnl"] == 1.54
    assert "trades" not in payload
    assert "captures" not in payload
    assert len(response.data) < 4096
    assert response.headers["Cache-Control"] == "no-store"
    assert store.calls == [30]


def test_compact_analytics_endpoint_uses_seven_day_default(monkeypatch):
    store = _AggregateOutcomeStore()
    runtime = SimpleNamespace(
        venue="OKX",
        runner=SimpleNamespace(monitor_only=False),
        lab=SimpleNamespace(outcomes=store),
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)
    monkeypatch.setattr(venue_paper_bot, "_venue", "OKX")

    response = venue_paper_bot.app.test_client().get("/paper/analytics/summary")

    assert response.status_code == 200
    assert response.get_json()["window_days"] == 7
    assert store.calls == [7]


def test_compact_analytics_endpoint_refuses_monitor_only_or_failed_storage(monkeypatch):
    monitor_store = _AggregateOutcomeStore()
    monitor_runtime = SimpleNamespace(
        venue="BYBIT",
        runner=SimpleNamespace(monitor_only=True),
        lab=SimpleNamespace(outcomes=monitor_store),
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", monitor_runtime)
    response = venue_paper_bot.app.test_client().get("/paper/analytics/summary")
    assert response.status_code == 503
    assert response.get_json()["reason"] == "PAPER_VENUE_EVIDENCE_UNAVAILABLE"
    assert monitor_store.calls == []

    failed_store = _AggregateOutcomeStore(error="database unavailable")
    failed_runtime = SimpleNamespace(
        venue="BYBIT",
        runner=SimpleNamespace(monitor_only=False),
        lab=SimpleNamespace(outcomes=failed_store),
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", failed_runtime)
    response = venue_paper_bot.app.test_client().get("/paper/analytics/summary")
    assert response.status_code == 503
    assert response.get_json()["reason"] == "PAPER_OUTCOME_AGGREGATE_READ_FAILED"
    assert failed_store.calls == [7]


def test_compact_analytics_endpoint_rejects_windows_over_ninety_days(monkeypatch):
    store = _AggregateOutcomeStore()
    runtime = SimpleNamespace(
        venue="BYBIT",
        runner=SimpleNamespace(monitor_only=False),
        lab=SimpleNamespace(outcomes=store),
    )
    monkeypatch.setattr(venue_paper_bot, "_runtime", runtime)

    response = venue_paper_bot.app.test_client().get("/paper/analytics/summary/91")

    assert response.status_code == 400
    assert response.get_json()["reason"] == "INVALID_ANALYTICS_WINDOW"
    assert store.calls == []
