from __future__ import annotations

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
