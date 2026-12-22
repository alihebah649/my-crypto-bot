"""Opt-in Render Free Postgres rotation guarded by a verified Neon archive.

This controller is deliberately outside the trading decision path. It is
disabled unless PAPER_DATABASE_ROTATION_ENABLED=1 and requires a workspace-
scoped Render API key plus direct service environment variables.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from core.paper_database_archive_sync import (
    _connect,
    _same_database,
    archive_database_url_from_env,
    sync_render_database_to_archive,
)
from core.postgres_evidence_store import database_url_from_env

LOGGER = logging.getLogger("PaperDatabaseRotation")
RENDER_API_BASE = "https://api.render.com/v1"
DEFAULT_FINAL_WINDOW_SECONDS = 30 * 60
DEFAULT_RECEIPT_MAX_AGE_SECONDS = 20 * 60
DEFAULT_POLL_SECONDS = 15 * 60
FINAL_SYNC_POLL_SECONDS = 5 * 60
FINAL_VERIFY_WINDOW_SECONDS = 3 * 60
FINAL_POLL_SECONDS = 60
DEFAULT_PROVISIONING_TIMEOUT_SECONDS = 120
DEFAULT_PROVISIONING_POLL_SECONDS = 5
REQUIRED_DIRECT_ENV_KEYS = (
    "PAPER_EVIDENCE_DATABASE_URL",
    "DATABASE_URL",
    "PAPER_RENDER_POSTGRES_ID",
    "PAPER_ARCHIVE_BOOTSTRAP_ON_START",
)


class RotationError(RuntimeError):
    """A safe, non-secret error raised by the rotation controller."""


class RotationDeployTriggered(RotationError):
    """The new database is configured and a Render deploy was requested."""


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def rotation_enabled() -> bool:
    return _truthy(os.getenv("PAPER_DATABASE_ROTATION_ENABLED", "0"))


def _bounded_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(low, min(high, value))


def _final_sync_poll_delay(remaining_seconds: int) -> int:
    """Schedule the next archive pass at or before the final fingerprint window."""
    seconds_until_verification = int(remaining_seconds) - FINAL_VERIFY_WINDOW_SECONDS
    return max(1, min(FINAL_SYNC_POLL_SECONDS, seconds_until_verification))


def _parse_datetime(value: Any) -> datetime:
    raw = str(value or "").strip()
    if not raw:
        raise RotationError("RENDER_POSTGRES_EXPIRY_MISSING")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RotationError("RENDER_POSTGRES_EXPIRY_INVALID") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _venue(value: str) -> str:
    normalized = str(value or "").strip().upper()
    if normalized not in {"MAIN", "OKX", "BYBIT"}:
        raise RotationError("PAPER_DATABASE_VENUE_INVALID")
    return normalized


def _unwrap_postgres(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict) and isinstance(payload.get("postgres"), dict):
        return payload["postgres"]
    return payload if isinstance(payload, dict) else {}


class RenderApi:
    """Small Render API client; never logs request bodies or credentials."""

    def __init__(self, api_key: str, session: Any = None) -> None:
        if not str(api_key or "").strip():
            raise RotationError("RENDER_API_KEY_NOT_CONFIGURED")
        self._api_key = str(api_key).strip()
        self._session = session or requests

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        try:
            response = self._session.request(
                method,
                f"{RENDER_API_BASE}{path}",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                params=params,
                json=body,
                timeout=(5, 20),
            )
        except requests.RequestException as exc:
            raise RotationError("RENDER_API_CONNECTION_FAILED") from exc
        if response.status_code >= 400:
            # Deliberately omit response text: API errors can contain resource data.
            raise RotationError(f"RENDER_API_HTTP_{response.status_code}")
        if response.status_code == 204 or not getattr(response, "content", b""):
            return {}
        try:
            return response.json()
        except (ValueError, AttributeError) as exc:
            raise RotationError("RENDER_API_RESPONSE_INVALID") from exc

    def get_postgres(self, postgres_id: str) -> dict[str, Any]:
        payload = self._request("GET", f"/postgres/{postgres_id}")
        return _unwrap_postgres(payload)

    def list_postgres(self, *, owner_id: str, name: str) -> list[dict[str, Any]]:
        payload = self._request(
            "GET",
            "/postgres",
            params={"ownerId": owner_id, "name": name, "limit": 100},
        )
        if not isinstance(payload, list):
            raise RotationError("RENDER_POSTGRES_LIST_INVALID")
        results: list[dict[str, Any]] = []
        for item in payload:
            candidate = _unwrap_postgres(item)
            if candidate:
                results.append(candidate)
        return results

    def create_postgres(self, payload: dict[str, Any]) -> dict[str, Any]:
        return _unwrap_postgres(self._request("POST", "/postgres", body=payload))

    def get_connection_info(self, postgres_id: str) -> dict[str, Any]:
        payload = self._request("GET", f"/postgres/{postgres_id}/connection-info")
        return payload if isinstance(payload, dict) else {}

    def service_env_keys(self, service_id: str) -> set[str]:
        payload = self._request(
            "GET",
            f"/services/{service_id}/env-vars",
            params={"limit": 100},
        )
        if not isinstance(payload, list):
            raise RotationError("RENDER_SERVICE_ENV_LIST_INVALID")
        keys: set[str] = set()
        for item in payload:
            if not isinstance(item, dict):
                continue
            env_var = item.get("envVar") if isinstance(item.get("envVar"), dict) else item
            key = str(env_var.get("key") or "").strip()
            if key:
                keys.add(key)
        return keys

    def set_service_env(self, service_id: str, key: str, value: str) -> None:
        self._request(
            "PUT",
            f"/services/{service_id}/env-vars/{key}",
            body={"value": str(value)},
        )

    def trigger_deploy(self, service_id: str) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/services/{service_id}/deploys",
            body={"clearCache": "do_not_clear", "deployMode": "build_and_deploy"},
        )
        return payload if isinstance(payload, dict) else {}


def _ensure_rotation_tables(archive: Any) -> None:
    with archive.cursor() as cursor:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_database_rotation_receipt (
                source_id TEXT NOT NULL,
                venue TEXT NOT NULL,
                source_postgres_id TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                evidence_rows BIGINT NOT NULL,
                evidence_digest TEXT NOT NULL,
                runtime_rows BIGINT NOT NULL DEFAULT 0,
                runtime_digest TEXT NOT NULL DEFAULT '',
                history_rows BIGINT NOT NULL DEFAULT 0,
                history_digest TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (source_id, source_postgres_id)
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_database_rotation_state (
                source_id TEXT PRIMARY KEY,
                venue TEXT NOT NULL,
                source_postgres_id TEXT NOT NULL,
                target_postgres_id TEXT NOT NULL DEFAULT '',
                expires_at TIMESTAMPTZ NOT NULL,
                phase TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    archive.commit()


def _evidence_signature(connection: Any, venue: str) -> tuple[int, str]:
    from core.paper_database_archive_bootstrap import _venue_filter

    predicate, params = _venue_filter(venue)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT COUNT(*), COALESCE(
                MD5(STRING_AGG(
                    evidence_type || CHR(31) || identity_key || CHR(31) ||
                    recorded_at::text || CHR(31) || MD5(payload::text),
                    E'\\n' ORDER BY evidence_type, identity_key
                )), MD5('')
            )
            FROM paper_evidence
            WHERE {predicate}
            """,
            params,
        )
        row = cursor.fetchone()
    return int(row[0]), str(row[1])


def _state_signature(connection: Any, table: str, state_key: str) -> tuple[int, str]:
    if table == "paper_runtime_state":
        sql = """
            SELECT COUNT(*), COALESCE(
                MD5(STRING_AGG(
                    state_key || CHR(31) || schema_version::text || CHR(31) ||
                    updated_at::text || CHR(31) || MD5(payload::text),
                    E'\\n' ORDER BY state_key
                )), MD5('')
            )
            FROM paper_runtime_state WHERE state_key = %s
        """
    elif table == "paper_position_history":
        sql = """
            SELECT COUNT(*), COALESCE(
                MD5(STRING_AGG(
                    state_key || CHR(31) || position_id || CHR(31) ||
                    updated_at::text || CHR(31) || MD5(payload::text),
                    E'\\n' ORDER BY state_key, position_id
                )), MD5('')
            )
            FROM paper_position_history WHERE state_key = %s
        """
    else:  # pragma: no cover - internal allow-list
        raise ValueError("unsupported rotation signature table")
    with connection.cursor() as cursor:
        cursor.execute(sql, (state_key,))
        row = cursor.fetchone()
    return int(row[0]), str(row[1])


def verify_and_record_final_archive(
    source_url: str,
    archive_url: str,
    *,
    source_id: str,
    venue: str,
    source_postgres_id: str,
    expires_at: datetime,
    connect_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Sync, fingerprint, and durably receipt a platform-isolated final snapshot."""
    normalized_venue = _venue(venue)
    service_id = str(source_id or "").strip()
    postgres_id = str(source_postgres_id or "").strip()
    if not service_id or not postgres_id:
        raise RotationError("ROTATION_SOURCE_IDENTITY_MISSING")
    if not source_url or not archive_url or _same_database(source_url, archive_url):
        raise RotationError("ROTATION_DATABASE_URLS_INVALID")
    if "neon.tech" in (urlsplit(source_url).hostname or "").lower():
        raise RotationError("RUNTIME_DATABASE_MUST_BE_RENDER_POSTGRES")

    sync_render_database_to_archive(
        source_url,
        archive_url,
        source_id=service_id,
        connect_factory=connect_factory,
    )
    source = archive = None
    try:
        source = _connect(source_url, connect_factory)
        archive = _connect(archive_url, connect_factory)
        with source.cursor() as cursor:
            cursor.execute(
                """
                SELECT venue, state_key
                FROM paper_archive_bootstrap
                WHERE source_id = %s AND status = 'COMPLETE'
                ORDER BY updated_at DESC LIMIT 1
                """,
                (service_id,),
            )
            bootstrap = cursor.fetchone()
        if not bootstrap or str(bootstrap[0]).upper() != normalized_venue:
            raise RotationError("ROTATION_BOOTSTRAP_MARKER_MISSING")
        state_key = str(bootstrap[1] or "").strip()

        source_evidence = _evidence_signature(source, normalized_venue)
        archive_evidence = _evidence_signature(archive, normalized_venue)
        if source_evidence != archive_evidence:
            raise RotationError("ROTATION_EVIDENCE_ARCHIVE_MISMATCH")

        runtime_rows = history_rows = 0
        runtime_digest = history_digest = ""
        if normalized_venue == "MAIN":
            if not state_key:
                raise RotationError("ROTATION_MAIN_STATE_KEY_MISSING")
            source_runtime = _state_signature(source, "paper_runtime_state", state_key)
            archive_runtime = _state_signature(archive, "paper_runtime_state", state_key)
            source_history = _state_signature(source, "paper_position_history", state_key)
            archive_history = _state_signature(archive, "paper_position_history", state_key)
            if source_runtime != archive_runtime or source_runtime[0] != 1:
                raise RotationError("ROTATION_RUNTIME_ARCHIVE_MISMATCH")
            if source_history != archive_history:
                raise RotationError("ROTATION_HISTORY_ARCHIVE_MISMATCH")
            with source.cursor() as cursor:
                cursor.execute(
                    "SELECT complete, record_count FROM paper_position_history_meta WHERE state_key = %s",
                    (state_key,),
                )
                source_manifest = cursor.fetchone()
            with archive.cursor() as cursor:
                cursor.execute(
                    "SELECT complete, record_count FROM paper_position_history_meta WHERE state_key = %s",
                    (state_key,),
                )
                archive_manifest = cursor.fetchone()
            if (
                not source_manifest
                or not bool(source_manifest[0])
                or int(source_manifest[1]) != source_history[0]
                or not archive_manifest
                or not bool(archive_manifest[0])
                or int(archive_manifest[1]) != archive_history[0]
            ):
                raise RotationError("ROTATION_HISTORY_MANIFEST_INCOMPLETE")
            runtime_rows, runtime_digest = source_runtime
            history_rows, history_digest = source_history
        else:
            state_type = f"PAPER_LAB_STATE_{normalized_venue}"
            with source.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM paper_evidence WHERE evidence_type = %s AND identity_key = %s",
                    (state_type, "paper_venue_lab_runtime_v1"),
                )
                local_state_count = int(cursor.fetchone()[0])
            with archive.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM paper_evidence WHERE evidence_type = %s AND identity_key = %s",
                    (state_type, "paper_venue_lab_runtime_v1"),
                )
                archive_state_count = int(cursor.fetchone()[0])
            if local_state_count != 1 or archive_state_count != 1:
                raise RotationError("ROTATION_VENUE_STATE_ARCHIVE_MISSING")

        _ensure_rotation_tables(archive)
        with archive.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO paper_database_rotation_receipt
                    (source_id, venue, source_postgres_id, expires_at, verified_at,
                     evidence_rows, evidence_digest, runtime_rows, runtime_digest,
                     history_rows, history_digest)
                VALUES (%s, %s, %s, %s, NOW(), %s, %s, %s, %s, %s, %s)
                ON CONFLICT (source_id, source_postgres_id) DO UPDATE SET
                    venue = EXCLUDED.venue,
                    expires_at = EXCLUDED.expires_at,
                    verified_at = NOW(),
                    evidence_rows = EXCLUDED.evidence_rows,
                    evidence_digest = EXCLUDED.evidence_digest,
                    runtime_rows = EXCLUDED.runtime_rows,
                    runtime_digest = EXCLUDED.runtime_digest,
                    history_rows = EXCLUDED.history_rows,
                    history_digest = EXCLUDED.history_digest
                """,
                (
                    service_id, normalized_venue, postgres_id, expires_at,
                    source_evidence[0], source_evidence[1],
                    runtime_rows, runtime_digest, history_rows, history_digest,
                ),
            )
        archive.commit()
        return {
            "status": "VERIFIED",
            "venue": normalized_venue,
            "source_id": service_id,
            "source_postgres_id": postgres_id,
            "evidence_rows": source_evidence[0],
            "runtime_rows": runtime_rows,
            "history_rows": history_rows,
        }
    finally:
        for connection in (source, archive):
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


def _load_fresh_receipt(
    archive_url: str,
    *,
    source_id: str,
    venue: str,
    postgres_id: str,
    expires_at: datetime,
    max_age_seconds: int,
    now: datetime | None = None,
    connect_factory: Callable[..., Any] | None = None,
) -> bool:
    archive = None
    try:
        archive = _connect(archive_url, connect_factory)
        _ensure_rotation_tables(archive)
        with archive.cursor() as cursor:
            cursor.execute(
                """
                SELECT verified_at, expires_at, venue
                FROM paper_database_rotation_receipt
                WHERE source_id = %s AND source_postgres_id = %s
                """,
                (source_id, postgres_id),
            )
            row = cursor.fetchone()
        if not row or str(row[2]).upper() != venue:
            return False
        verified_at = _parse_datetime(row[0])
        receipt_expiry = _parse_datetime(row[1])
        now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return (
            receipt_expiry == expires_at
            and verified_at >= expires_at - timedelta(seconds=max_age_seconds)
            and verified_at <= expires_at
            and now_utc >= expires_at
        )
    finally:
        if archive is not None:
            try:
                archive.close()
            except Exception:
                pass


def _write_rotation_state(
    archive_url: str,
    *,
    source_id: str,
    venue: str,
    source_postgres_id: str,
    target_postgres_id: str,
    expires_at: datetime,
    phase: str,
    connect_factory: Callable[..., Any] | None = None,
) -> None:
    archive = None
    try:
        archive = _connect(archive_url, connect_factory)
        _ensure_rotation_tables(archive)
        with archive.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO paper_database_rotation_state
                    (source_id, venue, source_postgres_id, target_postgres_id,
                     expires_at, phase, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (source_id) DO UPDATE SET
                    venue = EXCLUDED.venue,
                    source_postgres_id = EXCLUDED.source_postgres_id,
                    target_postgres_id = EXCLUDED.target_postgres_id,
                    expires_at = EXCLUDED.expires_at,
                    phase = EXCLUDED.phase,
                    updated_at = NOW()
                """,
                (
                    source_id, venue, source_postgres_id, target_postgres_id,
                    expires_at, phase,
                ),
            )
        archive.commit()
    finally:
        if archive is not None:
            try:
                archive.close()
            except Exception:
                pass


def mark_rotation_bootstrap_complete(
    *,
    archive_url: str,
    source_id: str,
    venue: str,
    target_postgres_id: str,
    connect_factory: Callable[..., Any] | None = None,
) -> bool:
    """Mark cutover complete only after the target DB has its COMPLETE marker."""
    archive = None
    try:
        archive = _connect(archive_url, connect_factory)
        _ensure_rotation_tables(archive)
        with archive.cursor() as cursor:
            cursor.execute(
                """
                UPDATE paper_database_rotation_state
                SET phase = 'COMPLETE', updated_at = NOW()
                WHERE source_id = %s AND venue = %s
                  AND target_postgres_id = %s
                  AND phase = 'CUTOVER_REQUESTED'
                """,
                (source_id, _venue(venue), target_postgres_id),
            )
            changed = cursor.rowcount > 0
        archive.commit()
        return changed
    finally:
        if archive is not None:
            try:
                archive.close()
            except Exception:
                pass


def _direct_env_keys(api: RenderApi, service_id: str) -> set[str]:
    keys = api.service_env_keys(service_id)
    missing = sorted(set(REQUIRED_DIRECT_ENV_KEYS) - keys)
    if missing:
        raise RotationError("ROTATION_DIRECT_SERVICE_ENV_MISSING:" + ",".join(missing))
    return keys


def _restore_env_values(api: RenderApi, service_id: str, old_values: dict[str, str]) -> None:
    failures = 0
    for key, value in reversed(list(old_values.items())):
        try:
            api.set_service_env(service_id, key, value)
        except Exception:
            failures += 1
    if failures:
        raise RotationError("ROTATION_ENV_ROLLBACK_INCOMPLETE")


def run_rotation_cycle(
    venue: str,
    *,
    now: datetime | None = None,
    connect_factory: Callable[..., Any] | None = None,
    api: RenderApi | None = None,
) -> str:
    """Run one guarded cycle. All destructive API operations are excluded."""
    if not rotation_enabled():
        return "DISABLED"
    normalized_venue = _venue(venue)
    service_id = str(os.getenv("RENDER_SERVICE_ID") or "").strip()
    postgres_id = str(os.getenv("PAPER_RENDER_POSTGRES_ID") or "").strip()
    source_url = str(database_url_from_env() or "").strip()
    evidence_env_url = str(os.getenv("PAPER_EVIDENCE_DATABASE_URL") or "").strip()
    database_env_url = str(os.getenv("DATABASE_URL") or "").strip()
    archive_url = str(archive_database_url_from_env() or "").strip()
    api_key = str(os.getenv("RENDER_API_KEY") or "").strip()
    if not all((
        service_id, postgres_id, source_url, evidence_env_url,
        database_env_url, archive_url, api_key,
    )):
        raise RotationError("ROTATION_REQUIRED_ENVIRONMENT_MISSING")
    if not _same_database(evidence_env_url, database_env_url):
        raise RotationError("ROTATION_RUNTIME_DSN_MISMATCH")
    if not _same_database(source_url, evidence_env_url):
        raise RotationError("ROTATION_RUNTIME_DSN_MISMATCH")
    source_host = (urlsplit(source_url).hostname or "").lower()
    if "neon.tech" in source_host or _same_database(source_url, archive_url):
        raise RotationError("RUNTIME_DATABASE_MUST_BE_RENDER_POSTGRES")
    render = api or RenderApi(api_key)
    current_db = render.get_postgres(postgres_id)
    if str(current_db.get("id") or postgres_id) != postgres_id:
        raise RotationError("ROTATION_CURRENT_DATABASE_ID_MISMATCH")
    owner = current_db.get("owner") if isinstance(current_db.get("owner"), dict) else {}
    owner_id = str(owner.get("id") or "").strip()
    if not owner_id:
        raise RotationError("ROTATION_WORKSPACE_ID_MISSING")
    plan = str(current_db.get("plan") or "").strip().lower()
    if plan != "free":
        raise RotationError("ROTATION_ONLY_SUPPORTS_FREE_POSTGRES")
    expiry = _parse_datetime(current_db.get("expiresAt"))
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    final_window = _bounded_int(
        "PAPER_DATABASE_ROTATION_FINAL_WINDOW_SECONDS",
        DEFAULT_FINAL_WINDOW_SECONDS,
        60,
        6 * 60 * 60,
    )
    receipt_max_age = _bounded_int(
        "PAPER_DATABASE_ROTATION_RECEIPT_MAX_AGE_SECONDS",
        DEFAULT_RECEIPT_MAX_AGE_SECONDS,
        60,
        60 * 60,
    )

    if now_utc < expiry:
        # Before expiry, bind the configured runtime DSN to the exact Render
        # resource. Once expired, Render may stop returning connection info;
        # the immutable final Neon receipt is the authorization to rotate.
        current_connection_info = render.get_connection_info(postgres_id)
        current_internal_dsn = str(
            current_connection_info.get("internalConnectionString") or ""
        ).strip()
        if not current_internal_dsn or not _same_database(source_url, current_internal_dsn):
            raise RotationError("ROTATION_RUNTIME_DSN_DOES_NOT_MATCH_POSTGRES_RESOURCE")
        remaining = expiry - now_utc
        if remaining > timedelta(seconds=final_window):
            return "NOT_DUE"
        if remaining > timedelta(seconds=FINAL_VERIFY_WINDOW_SECONDS):
            # Keep the incremental Neon cursor current during the final window.
            # Reserve the full fingerprint pass for the last three minutes.
            try:
                sync_render_database_to_archive(
                    source_url,
                    archive_url,
                    source_id=service_id,
                    connect_factory=connect_factory,
                )
            except Exception as exc:
                LOGGER.warning(
                    "[PAPER-DB-ROTATION] final catch-up deferred venue=%s reason=%s",
                    normalized_venue,
                    type(exc).__name__,
                )
                return "FINAL_SYNC_FAILED"
            # Carry the remaining time to the worker so a five-minute archive
            # cadence cannot sleep past the final fingerprint-verification window.
            return f"FINAL_SYNC:{max(0, int(remaining.total_seconds()))}"
        try:
            result = verify_and_record_final_archive(
                source_url,
                archive_url,
                source_id=service_id,
                venue=normalized_venue,
                source_postgres_id=postgres_id,
                expires_at=expiry,
                connect_factory=connect_factory,
            )
        except Exception as exc:
            LOGGER.warning(
                "[PAPER-DB-ROTATION] final verification deferred venue=%s reason=%s",
                normalized_venue,
                type(exc).__name__,
            )
            return "FINAL_VERIFY_FAILED"
        LOGGER.info(
            "[PAPER-DB-ROTATION] final archive verified venue=%s evidence_rows=%s",
            normalized_venue,
            result["evidence_rows"],
        )
        return "ARCHIVE_VERIFIED"
    if not _load_fresh_receipt(
        archive_url,
        source_id=service_id,
        venue=normalized_venue,
        postgres_id=postgres_id,
        expires_at=expiry,
        max_age_seconds=receipt_max_age,
        now=now_utc,
        connect_factory=connect_factory,
    ):
        raise RotationError("ROTATION_FRESH_ARCHIVE_RECEIPT_REQUIRED")

    # Fail before creating a database if direct service variables cannot be
    # inspected; environment groups are intentionally not mutated here.
    _direct_env_keys(render, service_id)

    region = str(current_db.get("region") or "").strip().lower()
    version = str(current_db.get("version") or "").strip()
    if not region or not version:
        raise RotationError("ROTATION_DATABASE_METADATA_INCOMPLETE")
    environment_id = str(current_db.get("environmentId") or "").strip()
    suffix = expiry.strftime("%Y%m%d")
    replacement_name = f"paper-{normalized_venue.lower()}-{service_id[-8:]}-{suffix}"
    candidates = render.list_postgres(owner_id=owner_id, name=replacement_name)
    replacement = next(
        (item for item in candidates if str(item.get("name") or "") == replacement_name),
        None,
    )
    if replacement is None:
        create_payload: dict[str, Any] = {
            "name": replacement_name,
            "ownerId": owner_id,
            "plan": "free",
            "region": region,
            "version": version,
            "enableHighAvailability": False,
            "connectionPool": "none",
        }
        if environment_id:
            create_payload["environmentId"] = environment_id
        replacement = render.create_postgres(create_payload)
    target_id = str(replacement.get("id") or "").strip()
    if not target_id:
        raise RotationError("ROTATION_REPLACEMENT_ID_MISSING")
    replacement = render.get_postgres(target_id)
    replacement_owner = replacement.get("owner") if isinstance(replacement.get("owner"), dict) else {}
    replacement_environment = str(replacement.get("environmentId") or "").strip()
    if (
        str(replacement.get("id") or "") != target_id
        or str(replacement.get("name") or "") != replacement_name
        or str(replacement_owner.get("id") or "") != owner_id
        or str(replacement.get("plan") or "").lower() != "free"
        or str(replacement.get("region") or "").lower() != region
        or str(replacement.get("version") or "") != version
        or (environment_id and replacement_environment != environment_id)
    ):
        raise RotationError("ROTATION_REPLACEMENT_METADATA_MISMATCH")
    target_state = str(replacement.get("status") or "").lower()
    if target_state != "available":
        return "REPLACEMENT_PROVISIONING"

    connection_info = render.get_connection_info(target_id)
    new_dsn = str(connection_info.get("internalConnectionString") or "").strip()
    if (
        not new_dsn
        or "neon.tech" in (urlsplit(new_dsn).hostname or "").lower()
        or _same_database(source_url, new_dsn)
    ):
        raise RotationError("ROTATION_REPLACEMENT_CONNECTION_INVALID")

    old_values = {
        "PAPER_EVIDENCE_DATABASE_URL": evidence_env_url,
        "DATABASE_URL": database_env_url,
        "PAPER_RENDER_POSTGRES_ID": postgres_id,
        "PAPER_ARCHIVE_BOOTSTRAP_ON_START": str(os.getenv("PAPER_ARCHIVE_BOOTSTRAP_ON_START") or "0"),
    }

    _write_rotation_state(
        archive_url,
        source_id=service_id,
        venue=normalized_venue,
        source_postgres_id=postgres_id,
        target_postgres_id=target_id,
        expires_at=expiry,
        phase="CUTOVER_REQUESTED",
        connect_factory=connect_factory,
    )
    new_values = {
        "PAPER_EVIDENCE_DATABASE_URL": new_dsn,
        "DATABASE_URL": new_dsn,
        "PAPER_RENDER_POSTGRES_ID": target_id,
        "PAPER_ARCHIVE_BOOTSTRAP_ON_START": "1",
    }
    updated: dict[str, str] = {}
    try:
        for key, value in new_values.items():
            render.set_service_env(service_id, key, value)
            updated[key] = old_values[key]
        render.trigger_deploy(service_id)
    except Exception as exc:
        error_code = str(exc)
        if (
            error_code == "RENDER_API_CONNECTION_FAILED"
            or error_code == "RENDER_API_RESPONSE_INVALID"
            or error_code.startswith("RENDER_API_HTTP_5")
        ):
            # The remote operation may have succeeded before the response was
            # lost. Keep the target values so a queued deploy cannot boot back
            # onto an expired database; require operator inspection/retry.
            raise RotationError(
                "ROTATION_API_OUTCOME_UNCERTAIN_CONFIGURATION_RETAINED"
            ) from exc
        if updated:
            try:
                _restore_env_values(render, service_id, old_values)
            except Exception as rollback_exc:
                raise RotationError("ROTATION_ENV_ROLLBACK_INCOMPLETE") from rollback_exc
        _write_rotation_state(
            archive_url,
            source_id=service_id,
            venue=normalized_venue,
            source_postgres_id=postgres_id,
            target_postgres_id=target_id,
            expires_at=expiry,
            phase="ROLLED_BACK",
            connect_factory=connect_factory,
        )
        if isinstance(exc, RotationError):
            raise
        raise RotationError("ROTATION_DEPLOY_REQUEST_FAILED") from exc

    LOGGER.warning(
        "[PAPER-DB-ROTATION] deploy triggered venue=%s new_postgres_id=%s; old database retained",
        normalized_venue,
        target_id,
    )
    return "DEPLOY_TRIGGERED"


def prepare_database_rotation_before_bootstrap(venue: str) -> str:
    """Preflight before bootstrap; never seed from the expired source database."""
    result = run_rotation_cycle(venue)
    if result == "REPLACEMENT_PROVISIONING":
        timeout_seconds = _bounded_int(
            "PAPER_DATABASE_ROTATION_PROVISIONING_TIMEOUT_SECONDS",
            DEFAULT_PROVISIONING_TIMEOUT_SECONDS,
            10,
            5 * 60,
        )
        poll_seconds = _bounded_int(
            "PAPER_DATABASE_ROTATION_PROVISIONING_POLL_SECONDS",
            DEFAULT_PROVISIONING_POLL_SECONDS,
            2,
            30,
        )
        deadline = time.monotonic() + timeout_seconds
        while result == "REPLACEMENT_PROVISIONING" and time.monotonic() < deadline:
            time.sleep(poll_seconds)
            result = run_rotation_cycle(venue)
        if result == "REPLACEMENT_PROVISIONING":
            raise RotationError("ROTATION_REPLACEMENT_PROVISIONING_TIMEOUT")
    if result == "DEPLOY_TRIGGERED":
        raise RotationDeployTriggered("PAPER_DATABASE_ROTATION_DEPLOY_TRIGGERED")
    return result


def start_paper_database_rotation_worker(
    venue: str,
    *,
    logger: logging.Logger | None = None,
    stop_event: threading.Event | None = None,
) -> threading.Thread | None:
    """Start a low-frequency, opt-in lifecycle monitor for this service only."""
    if not rotation_enabled():
        return None
    log = logger or LOGGER
    stop = stop_event or threading.Event()

    def run() -> None:
        log.info("[PAPER-DB-ROTATION] monitor started venue=%s", _venue(venue))
        while not stop.is_set():
            delay = _bounded_int(
                "PAPER_DATABASE_ROTATION_POLL_SECONDS",
                DEFAULT_POLL_SECONDS,
                60,
                60 * 60,
            )
            try:
                result = run_rotation_cycle(venue)
                if result == "DEPLOY_TRIGGERED":
                    log.warning("[PAPER-DB-ROTATION] cutover deploy requested venue=%s", venue)
                    return
                if result in {"ARCHIVE_VERIFIED", "REPLACEMENT_PROVISIONING"}:
                    delay = FINAL_POLL_SECONDS
                elif result.startswith("FINAL_SYNC:"):
                    try:
                        remaining_seconds = int(result.partition(":")[2])
                    except (TypeError, ValueError):
                        delay = FINAL_SYNC_POLL_SECONDS
                    else:
                        delay = _final_sync_poll_delay(remaining_seconds)
                elif result in {"FINAL_SYNC_FAILED", "FINAL_VERIFY_FAILED"}:
                    delay = FINAL_POLL_SECONDS
            except RotationDeployTriggered:
                return
            except Exception as exc:
                if str(exc) == "ROTATION_API_OUTCOME_UNCERTAIN_CONFIGURATION_RETAINED":
                    log.error(
                        "[PAPER-DB-ROTATION] API result uncertain; stopping monitor for manual Render inspection venue=%s",
                        venue,
                    )
                    return
                delay = FINAL_SYNC_POLL_SECONDS
                log.warning(
                    "[PAPER-DB-ROTATION] cycle deferred venue=%s reason=%s",
                    venue,
                    str(exc)[:160],
                )
            stop.wait(delay)

    thread = threading.Thread(
        target=run,
        daemon=True,
        name=f"paper-db-rotation-{str(venue).lower()}",
    )
    thread.start()
    return thread


__all__ = [
    "RenderApi",
    "RotationDeployTriggered",
    "RotationError",
    "mark_rotation_bootstrap_complete",
    "prepare_database_rotation_before_bootstrap",
    "rotation_enabled",
    "run_rotation_cycle",
    "start_paper_database_rotation_worker",
    "verify_and_record_final_archive",
]
