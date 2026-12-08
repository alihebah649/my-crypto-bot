from __future__ import annotations

import time

import pytest

from scripts.neon_paper_state_preflight import _closed_positions, _state_key, run_preflight


def test_state_key_matches_runtime_precedence(monkeypatch):
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "explicit-main-key")
    monkeypatch.setenv("RENDER_SERVICE_ID", "render-service")
    monkeypatch.setenv("PAPER_VENUE_MODE", "MAIN")
    assert _state_key() == "explicit-main-key"

    monkeypatch.delenv("PAPER_RUNTIME_STATE_KEY")
    assert _state_key() == "render-service"


def test_closed_positions_only_returns_closed_positions_within_runtime_window():
    now = time.time()
    payload = {
        "position_state": {
            "positions": [
                {"position_id": "closed-recent", "status": "CLOSED", "closed_at": now - 60},
                {"position_id": "open", "status": "OPEN", "opened_at": now - 60},
                {"position_id": "closed-old", "status": "CLOSED", "closed_at": now - 50 * 86400},
            ]
        }
    }
    assert [item["position_id"] for item in _closed_positions(payload)] == ["closed-recent"]


def test_closed_positions_rejects_missing_identity_for_recent_closed_record():
    payload = {
        "position_state": {
            "positions": [{"status": "CLOSED", "closed_at": time.time()}]
        }
    }
    with pytest.raises(ValueError, match="no identity"):
        _closed_positions(payload)


def test_preflight_does_not_attempt_connection_without_database_url(monkeypatch):
    monkeypatch.delenv("PAPER_EVIDENCE_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    code, report = run_preflight()
    assert code == 3
    assert report["reason"] == "DATABASE_URL_NOT_CONFIGURED"
    assert report["read_only"] is not True
