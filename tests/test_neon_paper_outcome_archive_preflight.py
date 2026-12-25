from __future__ import annotations

from scripts.neon_paper_outcome_archive_preflight import run_preflight


def test_preflight_requires_explicit_evidence_database_url_and_never_falls_back(monkeypatch):
    monkeypatch.delenv("PAPER_EVIDENCE_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://invalid-fallback.invalid/db")

    code, report = run_preflight(state_key="main-key")

    assert code == 3
    assert report["status"] == "READ_ERROR"
    assert report["reason"] == "PAPER_EVIDENCE_DATABASE_URL_NOT_CONFIGURED"
    assert report["read_only"] is True


def test_preflight_rejects_invalid_window_before_connecting(monkeypatch):
    monkeypatch.setenv(
        "PAPER_EVIDENCE_DATABASE_URL",
        "postgresql://not-contacted.invalid/db",
    )

    code, report = run_preflight(state_key="main-key", window_days=0)

    assert code == 3
    assert report["status"] == "READ_ERROR"
    assert report["reason"] == "WINDOW_DAYS_OUT_OF_RANGE"
