from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.paper_database_rotation import (
    RenderApi,
    RotationDeployTriggered,
    RotationError,
    _parse_datetime,
    _venue,
    _final_sync_poll_delay,
    prepare_database_rotation_before_bootstrap,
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
        self.expired_connection_unavailable = False
        self.provisioning_reads_remaining = 0

    def get_postgres(self, postgres_id):
        if postgres_id == "dpg-replacement":
            status = "available"
            if self.provisioning_reads_remaining > 0:
                self.provisioning_reads_remaining -= 1
                status = "creating"
            return {
                "id": postgres_id,
                "name": self.created_payload["name"],
                "plan": "free",
                "region": "frankfurt",
                "version": "16",
                "status": status,
                "environmentId": "env-example",
                "owner": {"id": "tea-example"},
            }
        return {
            "id": postgres_id,
            "name": "paper-current",
            "plan": "free",
            "region": "frankfurt",
            "version": "16",
            "expiresAt": self.expiry.isoformat(),
            "environmentId": "env-example",
            "owner": {"id": "tea-example"},
        }

    def list_postgres(self, *, owner_id, name):
        if self.created_payload:
            return [{"id": "dpg-replacement", "name": name}]
        return []

    def create_postgres(self, payload):
        self.created_payload = payload
        return {
            "id": "dpg-replacement",
            "name": payload["name"],
            "plan": "free",
            "region": payload["region"],
            "version": payload["version"],
            "environmentId": payload.get("environmentId"),
            "status": "available",
            "owner": {"id": payload["ownerId"]},
        }

    def get_connection_info(self, postgres_id):
        if self.expired_connection_unavailable and postgres_id == "dpg-old":
            raise AssertionError("expired Postgres connection info must not be requested")
        host = "dpg-old.render.com" if postgres_id == "dpg-old" else "dpg-new.frankfurt-postgres.render.com"
        return {"internalConnectionString": f"postgresql://paper:secret@{host}/paper"}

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


@pytest.mark.parametrize(
    ("remaining_seconds", "expected_delay"),
    [
        (1_200, 300),
        (600, 300),
        (240, 60),
        (180, 1),
        (60, 1),
    ],
)
def test_final_sync_poll_wakes_before_fingerprint_window(
    remaining_seconds, expected_delay
):
    assert _final_sync_poll_delay(remaining_seconds) == expected_delay


def test_rotation_refuses_neon_as_runtime_database(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(days=2)
    _configure(monkeypatch, expiry)
    neon_dsn = "postgresql://x:y@ep-neon.neon.tech/db"
    monkeypatch.setenv("PAPER_EVIDENCE_DATABASE_URL", neon_dsn)
    monkeypatch.setenv("DATABASE_URL", neon_dsn)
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
    assert run_rotation_cycle("OKX", now=expiry - timedelta(minutes=2), api=api) == "ARCHIVE_VERIFIED"
    assert len(calls) == 1
    assert api.created_payload is None


def test_final_sync_returns_remaining_time_for_safe_worker_wakeup(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(minutes=20)
    _configure(monkeypatch, expiry)
    api = _FakeRenderApi(expiry)
    monkeypatch.setattr(
        "core.paper_database_rotation.sync_render_database_to_archive",
        lambda *args, **kwargs: None,
    )

    result = run_rotation_cycle(
        "MAIN",
        now=expiry - timedelta(minutes=4),
        api=api,
    )

    assert result == "FINAL_SYNC:240"
    assert _final_sync_poll_delay(int(result.partition(":")[2])) == 60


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
    api.expired_connection_unavailable = True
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
    api.expired_connection_unavailable = True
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
    api.expired_connection_unavailable = True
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


class _ReceiptCursor:
    def __init__(self, receipt):
        self.receipt = receipt
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params=None):
        if "SELECT verified_at, expires_at, venue" in sql:
            self.row = self.receipt

    def fetchone(self):
        return self.row


class _ReceiptConnection:
    def __init__(self, receipt):
        self.receipt = receipt

    def cursor(self):
        return _ReceiptCursor(self.receipt)

    def commit(self):
        return None

    def close(self):
        return None


def test_verified_final_receipt_remains_valid_after_expiry(monkeypatch):
    from core.paper_database_rotation import _load_fresh_receipt

    expiry = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    verified = expiry - timedelta(minutes=10)
    receipt = (verified, expiry, "MAIN")
    connection = _ReceiptConnection(receipt)
    monkeypatch.setattr(
        "core.paper_database_rotation._connect",
        lambda *args, **kwargs: connection,
    )

    # Once the Free Postgres has expired it is inaccessible, so a successful
    # receipt made in the final pre-expiry window remains authoritative.
    assert _load_fresh_receipt(
        "postgresql://archive/db",
        source_id="srv-main",
        venue="MAIN",
        postgres_id="dpg-old",
        expires_at=expiry,
        max_age_seconds=20 * 60,
        now=expiry + timedelta(days=3),
    )


def test_final_receipt_must_be_inside_pre_expiry_window():
    from core.paper_database_rotation import _load_fresh_receipt

    expiry = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    connection = _ReceiptConnection(
        (expiry - timedelta(minutes=45), expiry, "OKX")
    )

    assert not _load_fresh_receipt(
        "postgresql://archive/db",
        source_id="srv-okx",
        venue="OKX",
        postgres_id="dpg-old",
        expires_at=expiry,
        max_age_seconds=20 * 60,
        now=expiry + timedelta(minutes=2),
        connect_factory=lambda *_: connection,
    )


def test_final_receipt_rejects_future_timestamp_and_wrong_venue():
    from core.paper_database_rotation import _load_fresh_receipt

    expiry = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    now = expiry + timedelta(minutes=1)
    future_receipt = _ReceiptConnection(
        (expiry + timedelta(seconds=1), expiry, "BYBIT")
    )
    assert not _load_fresh_receipt(
        "postgresql://archive/db",
        source_id="srv-bybit",
        venue="BYBIT",
        postgres_id="dpg-old",
        expires_at=expiry,
        max_age_seconds=20 * 60,
        now=now,
        connect_factory=lambda *_: future_receipt,
    )
    wrong_venue_receipt = _ReceiptConnection(
        (expiry - timedelta(minutes=5), expiry, "OKX")
    )
    assert not _load_fresh_receipt(
        "postgresql://archive/db",
        source_id="srv-bybit",
        venue="BYBIT",
        postgres_id="dpg-old",
        expires_at=expiry,
        max_age_seconds=20 * 60,
        now=now,
        connect_factory=lambda *_: wrong_venue_receipt,
    )


def test_rotation_refuses_runtime_dsn_for_different_render_database(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(days=2)
    _configure(monkeypatch, expiry)
    monkeypatch.setenv(
        "PAPER_EVIDENCE_DATABASE_URL",
        "postgresql://paper:old@dpg-another.render.com/paper",
    )
    api = _FakeRenderApi(expiry)
    with pytest.raises(RotationError, match="RUNTIME_DSN_MISMATCH"):
        run_rotation_cycle("MAIN", now=datetime.now(timezone.utc), api=api)
    assert api.created_payload is None


def test_missing_direct_environment_variable_blocks_cutover(monkeypatch):
    expiry = datetime.now(timezone.utc) - timedelta(minutes=2)
    _configure(monkeypatch, expiry)
    monkeypatch.setattr("core.paper_database_rotation._load_fresh_receipt", lambda *a, **k: True)
    api = _FakeRenderApi(expiry)
    api.expired_connection_unavailable = True
    api.service_env_keys = lambda service_id: {"PAPER_EVIDENCE_DATABASE_URL"}
    with pytest.raises(RotationError, match="DIRECT_SERVICE_ENV_MISSING"):
        run_rotation_cycle("MAIN", now=datetime.now(timezone.utc), api=api)
    assert api.created_payload is None


def test_startup_waits_for_replacement_to_be_available(monkeypatch):
    expiry = datetime.now(timezone.utc) - timedelta(minutes=2)
    _configure(monkeypatch, expiry)
    monkeypatch.setattr("core.paper_database_rotation._load_fresh_receipt", lambda *a, **k: True)
    monkeypatch.setattr("core.paper_database_rotation._write_rotation_state", lambda *a, **k: None)
    monkeypatch.setattr("core.paper_database_rotation.time.sleep", lambda *_: None)
    monkeypatch.setenv("PAPER_DATABASE_ROTATION_PROVISIONING_POLL_SECONDS", "2")
    results = iter(["REPLACEMENT_PROVISIONING", "DEPLOY_TRIGGERED"])
    calls = []
    monkeypatch.setattr(
        "core.paper_database_rotation.run_rotation_cycle",
        lambda venue: calls.append(venue) or next(results),
    )

    with pytest.raises(RotationDeployTriggered):
        prepare_database_rotation_before_bootstrap("BYBIT")

    assert calls == ["BYBIT", "BYBIT"]


def test_final_archive_catchup_failure_is_retried_quickly(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(minutes=20)
    _configure(monkeypatch, expiry)
    api = _FakeRenderApi(expiry)

    def fail_sync(*args, **kwargs):
        raise RuntimeError("temporary Neon outage")

    monkeypatch.setattr("core.paper_database_rotation.sync_render_database_to_archive", fail_sync)
    assert run_rotation_cycle(
        "MAIN",
        now=expiry - timedelta(minutes=20),
        api=api,
    ) == "FINAL_SYNC_FAILED"


def test_final_fingerprint_failure_is_retried_quickly(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(minutes=2)
    _configure(monkeypatch, expiry)
    api = _FakeRenderApi(expiry)

    def fail_verification(*args, **kwargs):
        raise RuntimeError("temporary database mismatch")

    monkeypatch.setattr(
        "core.paper_database_rotation.verify_and_record_final_archive",
        fail_verification,
    )
    assert run_rotation_cycle(
        "MAIN",
        now=expiry - timedelta(minutes=2),
        api=api,
    ) == "FINAL_VERIFY_FAILED"
