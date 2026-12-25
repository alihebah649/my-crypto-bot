from __future__ import annotations

import time
import subprocess
import sys

import pytest

from scripts.neon_paper_state_preflight import (
    _closed_positions,
    _state_key,
    _validate_history_rows,
    run_preflight,
)


def test_state_key_matches_runtime_precedence(monkeypatch):
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "explicit-main-key")
    monkeypatch.setenv("RENDER_SERVICE_ID", "render-service")
    monkeypatch.setenv("PAPER_VENUE_MODE", "MAIN")
    assert _state_key() == "explicit-main-key"

    monkeypatch.delenv("PAPER_RUNTIME_STATE_KEY")
    assert _state_key() == "render-service"


def test_explicit_state_key_overrides_environment_without_mutating_it(monkeypatch):
    monkeypatch.setenv("PAPER_RUNTIME_STATE_KEY", "main-runtime-key")
    monkeypatch.setenv("RENDER_SERVICE_ID", "main-render-service")
    assert _state_key("bybit-runtime-key") == "bybit-runtime-key"
    assert _state_key("okx-runtime-key") == "okx-runtime-key"
    assert _state_key() == "main-runtime-key"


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
    assert report["read_only"] is True


class _FakeCursor:
    def __init__(self, rows, batch_sizes=None):
        self.rows = list(rows)
        self.batch_sizes = batch_sizes if batch_sizes is not None else []

    def fetchmany(self, size):
        self.batch_sizes.append(size)
        batch, self.rows = self.rows[:size], self.rows[size:]
        return batch


class _FakeRecord:
    def __init__(self, **values):
        self.position_id = values["position_id"]


def test_history_validation_reads_in_bounded_batches_and_tracks_only_recent_ids():
    cursor = _FakeCursor(
        [
            ("a", {"position_id": "a"}),
            ("b", {"position_id": "b"}),
            ("c", {"position_id": "c"}),
        ]
    )
    actual_count, missing = _validate_history_rows(
        cursor,
        {"b", "missing"},
        _FakeRecord,
        batch_size=2,
    )
    assert actual_count == 3
    assert missing == ["missing"]
    assert cursor.batch_sizes == [2, 2, 2]


def test_history_validation_rejects_identity_mismatch():
    cursor = _FakeCursor([("row-id", {"position_id": "different"})])
    with pytest.raises(ValueError, match="identity mismatch"):
        _validate_history_rows(cursor, set(), _FakeRecord, batch_size=1)


def test_history_validation_rejects_duplicate_ordered_identity():
    cursor = _FakeCursor(
        [
            ("duplicate", {"position_id": "duplicate"}),
            ("duplicate", {"position_id": "duplicate"}),
        ]
    )
    with pytest.raises(ValueError, match="duplicate history identity"):
        _validate_history_rows(cursor, set(), _FakeRecord, batch_size=1)


def test_preflight_history_model_import_does_not_load_exchange_adapters():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from scripts.neon_paper_state_preflight import run_preflight; "
            "from trade_manager_history_record import PositionHistoryRecord; "
            "import sys; assert 'binance' not in sys.modules; "
            "assert PositionHistoryRecord.__name__ == 'PositionHistoryRecord'",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
