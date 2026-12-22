from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.paper_database_rotation import (
    RenderApi,
    RotationError,
    _parse_datetime,
    _venue,
    run_rotation_cycle,
)


class _Response:
    def __init__(self, status=200, payload=None, content=b"data"):
        self.status_code = status
        self._payload = payload or {}
        self.content = content

    def json(self):
        return self._payload


class _Session:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.response


class _FakeRenderApi:
    def __init__(self, expiry, *, deploy_error=False):
        self.expiry = expiry
        self.deploy_error = deploy_error
        self.env_updates = []
        self.deployed = False
        self.created_payload = None

    def get_postgres(self, postgres_id):
        return {
            "id": postgres_id,
            "plan": "free",
            "region": "frankfurt",
            "version": "16",
            "expiresAt": self.expiry.isoformat(),
            "environmentId": "env-example",
            "owner": {"id": "tea-example"},
        }

    def list_postgres(self, *, owner_id, name):
        return []

    def create_postgres(self, payload):
        self.created_payload = payload
        return {
            "id": "dpg-replacement",
            "name": payload["name"],
            "plan": "free",
            "region": payload["region"],
            "status": "available",
            "owner": {"id": payload["ownerId"]},
        }

    def get_connection_info(self, postgres_id):
        return {"internalConnectionString": "postgresql://paper:secret@dpg-new.frankfurt-postgres.render.com/paper"}

    def service_env_keys(self, service_id):
        return {
            "PAPER_EVIDENCE_DATABASE_URL",
            "DATABASE_URL",
            "PAPER_RENDER_POSTGRES_ID",
            "PAPER_ARCHIVE_BOOTSTRAP_ON_START",
        }

    def set_service_env(self, service_id, key, value):
        self.env_updates.append((key, value))

    def trigger_deploy(self, service_id):
        self.deployed = True
        if self.deploy_error:
            raise RuntimeError("fake deploy failure")
        return {"id": "dep-example"}


def _configure(monkeypatch, expiry):
    monkeypatch.setenv("PAPER_DATABASE_ROTATION_ENABLED", "1")
    monkeypatch.setenv("RENDER_API_KEY", "test-key")
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-service01")
    monkeypatch.setenv("PAPER_RENDER_POSTGRES_ID", "dpg-old")
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgresql://paper:old@dpg-old.render.com/paper")
    monkeypatch.setenv("DATABASE_URL", "postgresql://paper:old@dpg-old.render.com/paper")
    monkeypatch.setenv("PAPER_ARCHIVE_DATABASE_URL", "postgresql://archive:secret@ep-example.neon.tech/archive")
    monkeypatch.setenv("PAPER_ARCHIVE_BOOTSTRAP_ON_START", "0")
    monkeypatch.setenv("PAPER_DATABASE_ROTATION_RECEIPT_MAX_AGE_SECONDS", "1200")
    return expiry


def test_feature_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("PAPER_DATABASE_ROTATION_ENABLED", raising=False)
    assert run_rotation_cycle("MAIN") == "DISABLED"


def test_venue_is_allowlisted():
    assert _venue("okx") == "OKX"
    with pytest.raises(RotationError, match="VENUE_INVALID"):
        _venue("BINANCE")


def test_datetime_parser_normalizes_utc():
    parsed = _parse_datetime("2026-12-31T12:30:00Z")
    assert parsed.tzinfo == timezone.utc
    assert parsed.hour == 12


def test_rotation_refuses_neon_as_runtime_database(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(days=2)
    _configure(monkeypatch, expiry)
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", "postgresql://x:y@ep-neon.neon.tech/db")
    api = _FakeRenderApi(expiry)
    with pytest.raises(RotationError, match="RUNTIME_DATABASE_MUST_BE_RENDER_POSTGRES"):
        run_rotation_cycle("MAIN", now=datetime.now(timezone.utc), api=api)


def test_before_expiry_does_not_create_a_database(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(days=2)
    _configure(monkeypatch, expiry)
    api = _FakeRenderApi(expiry)
    assert run_rotation_cycle("MAIN", now=datetime.now(timezone.utc), api=api) == "NOT_DUE"
    assert api.created_payload is None
    assert api.env_updates == []
    assert not api.deployed


def test_final_window_runs_archive_verification(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(minutes=20)
    _configure(monkeypatch, expiry)
    api = _FakeRenderApi(expiry)
    calls = []
    monkeypatch.setattr(
        "core.paper_database_rotation.verify_and_record_final_archive",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"status": "VERIFIED", "evidence_rows": 4},
    )
    assert run_rotation_cycle("OKX", now=expiry - timedelta(minutes=20), api=api) == "ARCHIVE_VERIFIED"
    assert len(calls) == 1
    assert api.created_payload is None


def test_expired_database_rotates_only_with_fresh_archive_receipt(monkeypatch):
    expiry = datetime.now(timezone.utc) - timedelta(minutes=2)
    _configure(monkeypatch, expiry)
    monkeypatch.setattr("core.paper_database_rotation._load_fresh_receipt", lambda *a, **k: True)
    state_changes = []
    monkeypatch.setattr(
        "core.paper_database_rotation._write_rotation_state",
        lambda *a, **kwargs: state_changes.append(kwargs["phase"]),
    )
    api = _FakeRenderApi(expiry)
    now = datetime.now(timezone.utc)

    result = run_rotation_cycle("BYBIT", now=now, api=api)

    assert result == "DEPLOY_TRIGGERED"
    assert api.created_payload["ownerId"] == "tea-example"
    assert api.created_payload["plan"] == "free"
    assert api.created_payload["region"] == "frankfurt"
    assert api.created_payload["version"] == "16"
    assert api.created_payload["environmentId"] == "env-example"
    assert api.deployed
    assert [key for key, _ in api.env_updates] == [
        "PAPER_EVIDENCE_DATABASE_URL",
        "DATABASE_URL",
        "PAPER_RENDER_POSTGRES_ID",
        "PAPER_ARCHIVE_BOOTSTRAP_ON_START",
    ]
    assert api.env_updates[2][1] == "dpg-replacement"
    assert api.env_updates[3][1] == "1"
    assert state_changes == ["CUTOVER_REQUESTED"]


def test_expired_database_fails_closed_without_fresh_archive_receipt(monkeypatch):
    expiry = datetime.now(timezone.utc) - timedelta(minutes=2)
    _configure(monkeypatch, expiry)
    monkeypatch.setattr("core.paper_database_rotation._load_fresh_receipt", lambda *a, **k: False)
    api = _FakeRenderApi(expiry)
    with pytest.raises(RotationError, match="FRESH_ARCHIVE_RECEIPT_REQUIRED"):
        run_rotation_cycle("MAIN", now=datetime.now(timezone.utc), api=api)
    assert api.created_payload is None
    assert api.env_updates == []


def test_failed_deploy_rolls_environment_back(monkeypatch):
    expiry = datetime.now(timezone.utc) - timedelta(minutes=2)
    _configure(monkeypatch, expiry)
    monkeypatch.setattr("core.paper_database_rotation._load_fresh_receipt", lambda *a, **k: True)
    phases = []
    monkeypatch.setattr(
        "core.paper_database_rotation._write_rotation_state",
        lambda *a, **kwargs: phases.append(kwargs["phase"]),
    )
    api = _FakeRenderApi(expiry, deploy_error=True)
    with pytest.raises(RotationError, match="DEPLOY_REQUEST_FAILED"):
        run_rotation_cycle("MAIN", now=datetime.now(timezone.utc), api=api)
    assert api.deployed
    assert phases == ["CUTOVER_REQUESTED", "ROLLED_BACK"]
    assert len(api.env_updates) == 8
    assert api.env_updates[-4:] == [
        ("PAPER_ARCHIVE_BOOTSTRAP_ON_START", "0"),
        ("PAPER_RENDER_POSTGRES_ID", "dpg-old"),
        ("DATABASE_URL", "postgresql://paper:old@dpg-old.render.com/paper"),
        ("PAPER_EVIDENCE_DATABASE_URL", "postgresql://paper:old@dpg-old.render.com/paper"),
    ]


def test_render_api_does_not_expose_response_text_in_errors():
    session = _Session(_Response(status=403, payload={"secret": "never show this"}))
    api = RenderApi("secret-token", session=session)
    with pytest.raises(RotationError) as exc:
        api.get_postgres("dpg-id")
    assert str(exc.value) == "RENDER_API_HTTP_403"
    assert "never show this" not in str(exc.value)
