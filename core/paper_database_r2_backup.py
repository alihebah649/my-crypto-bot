"""Verified, versioned database snapshots in Cloudflare R2.

R2 is an independent recovery copy. It is not on the trading decision path and
a missing R2 credential or temporary R2 outage never changes Paper execution.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from core.paper_database_archive_sync import _connect, _json_text
from core.postgres_evidence_store import safe_database_error


LOGGER = logging.getLogger("PaperR2Backup")
FORMAT_VERSION = 1
DEFAULT_INTERVAL_SECONDS = 12 * 60 * 60
MIN_INTERVAL_SECONDS = 6 * 60 * 60
MAX_INTERVAL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_KEEP_SNAPSHOTS = 2
DEFAULT_MAX_STORED_BYTES = 8 * 1024 * 1024 * 1024
BATCH_SIZE = 500

# Explicit allow-list: no credentials, connection metadata, or strategy files.
TABLE_SPECS: dict[str, tuple[str, ...]] = {
    "paper_evidence": (
        "id", "evidence_type", "identity_key", "recorded_at", "payload",
    ),
    "paper_runtime_state": (
        "state_key", "schema_version", "payload", "updated_at",
    ),
    "paper_position_history": (
        "state_key", "position_id", "payload", "updated_at",
    ),
    "paper_position_history_meta": (
        "state_key", "complete", "record_count", "updated_at",
    ),
    "paper_archive_bootstrap": (
        "source_id", "venue", "state_key", "status",
        "evidence_rows", "runtime_rows", "history_rows", "updated_at",
    ),
}


@dataclass(slots=True)
class TableBackup:
    table: str
    key: str
    rows: int
    compressed_bytes: int
    sha256: str


@dataclass(slots=True)
class R2BackupResult:
    status: str
    source_id: str
    snapshot_id: str | None = None
    manifest_key: str | None = None
    tables: dict[str, int] | None = None
    total_bytes: int = 0
    reason: str | None = None


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _config() -> dict[str, str] | None:
    values = {
        "account_id": str(os.getenv("PAPER_R2_ACCOUNT_ID") or "").strip(),
        "access_key_id": str(os.getenv("PAPER_R2_ACCESS_KEY_ID") or "").strip(),
        "secret_access_key": str(os.getenv("PAPER_R2_SECRET_ACCESS_KEY") or "").strip(),
        "bucket": str(os.getenv("PAPER_R2_BUCKET") or "").strip(),
        "prefix": str(os.getenv("PAPER_R2_PREFIX") or "my-halal-trading-bot").strip("/"),
    }
    if not all(values[key] for key in ("account_id", "access_key_id", "secret_access_key", "bucket")):
        return None
    if not values["prefix"]:
        values["prefix"] = "my-halal-trading-bot"
    return values


def _interval_seconds() -> int:
    raw = os.getenv("PAPER_R2_BACKUP_INTERVAL_SECONDS")
    try:
        value = int(raw) if raw is not None else DEFAULT_INTERVAL_SECONDS
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_INTERVAL_SECONDS
    return max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, value))


def _keep_snapshots() -> int:
    raw = os.getenv("PAPER_R2_KEEP_SNAPSHOTS")
    try:
        value = int(raw) if raw is not None else DEFAULT_KEEP_SNAPSHOTS
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_KEEP_SNAPSHOTS
    return max(2, min(4, value))


def _max_stored_bytes() -> int:
    raw = os.getenv("PAPER_R2_MAX_STORED_BYTES")
    try:
        value = int(raw) if raw is not None else DEFAULT_MAX_STORED_BYTES
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_MAX_STORED_BYTES
    return max(512 * 1024 * 1024, min(9 * 1024 * 1024 * 1024, value))


def _client(config: dict[str, str] | None = None):
    settings = config or _config()
    if settings is None:
        raise RuntimeError("PAPER_R2_CREDENTIALS_NOT_CONFIGURED")
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:  # pragma: no cover - covered by deployment deps
        raise RuntimeError("boto3 is required for Cloudflare R2 backups") from exc
    return boto3.client(
        "s3",
        endpoint_url=f"https://{settings['account_id']}.r2.cloudflarestorage.com",
        aws_access_key_id=settings["access_key_id"],
        aws_secret_access_key=settings["secret_access_key"],
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            retries={"max_attempts": 5, "mode": "standard"},
            connect_timeout=8,
            read_timeout=60,
            s3={"addressing_style": "path"},
        ),
    )


def _json_default(value: Any):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "hex") and value.__class__.__name__ == "UUID":
        return str(value)
    raise TypeError(f"Unsupported backup value type: {type(value).__name__}")


def _table_exists(connection: Any, table: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", (f"public.{table}",))
        row = cursor.fetchone()
    return bool(row and row[0])


def _verify_service_account_state(connection: Any, source_id: str, venue: str) -> None:
    """Confirm a backup contains the real durable account state, not only tables."""
    if venue in {"OKX", "BYBIT"}:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM paper_evidence
                WHERE evidence_type = %s
                  AND identity_key = %s
                """,
                (f"PAPER_LAB_STATE_{venue}", "paper_venue_lab_runtime_v1"),
            )
            count = int(cursor.fetchone()[0])
        if count != 1:
            raise RuntimeError(f"{venue}_PAPER_ACCOUNT_STATE_MISSING")
        return

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT state_key
            FROM paper_archive_bootstrap
            WHERE source_id = %s AND venue = 'MAIN' AND status = 'COMPLETE'
            """,
            (source_id,),
        )
        marker = cursor.fetchone()
    if not marker or not str(marker[0] or "").strip():
        raise RuntimeError("MAIN_PAPER_BOOTSTRAP_STATE_KEY_MISSING")
    state_key = str(marker[0]).strip()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM paper_runtime_state WHERE state_key = %s",
            (state_key,),
        )
        runtime_count = int(cursor.fetchone()[0])
        cursor.execute(
            """
            SELECT complete, record_count
            FROM paper_position_history_meta
            WHERE state_key = %s
            """,
            (state_key,),
        )
        manifest = cursor.fetchone()
        cursor.execute(
            "SELECT COUNT(*) FROM paper_position_history WHERE state_key = %s",
            (state_key,),
        )
        actual_history_count = int(cursor.fetchone()[0])
    if runtime_count != 1:
        raise RuntimeError("MAIN_PAPER_RUNTIME_STATE_MISSING")
    if (
        not manifest
        or not bool(manifest[0])
        or int(manifest[1]) != actual_history_count
    ):
        raise RuntimeError("MAIN_PAPER_POSITION_HISTORY_INCOMPLETE")


def _table_rows(connection: Any, table: str, columns: tuple[str, ...], batch_size: int):
    column_sql = ", ".join(f'"{column}"' for column in columns)
    order_by = {
        "paper_evidence": "id",
        "paper_runtime_state": "state_key",
        "paper_position_history": "state_key, position_id",
        "paper_position_history_meta": "state_key",
        "paper_archive_bootstrap": "source_id, venue",
    }[table]
    with connection.cursor(name=f"r2_backup_{table}_{threading.get_ident()}") as cursor:
        cursor.itersize = batch_size
        cursor.execute(f'SELECT {column_sql} FROM "{table}" ORDER BY {order_by}')
        while True:
            rows = cursor.fetchmany(batch_size)
            if not rows:
                break
            for row in rows:
                yield dict(zip(columns, row))


def _export_table(
    connection: Any,
    table: str,
    columns: tuple[str, ...],
    path: Path,
) -> tuple[int, int, str]:
    digest = hashlib.sha256()
    row_count = 0
    with path.open("wb") as raw:
        class _HashingWriter:
            def write(self, data: bytes):
                digest.update(data)
                return raw.write(data)

            def flush(self):
                return raw.flush()

        with gzip.GzipFile(
            fileobj=_HashingWriter(),
            mode="wb",
            compresslevel=6,
            mtime=0,
        ) as compressed:
            for row in _table_rows(connection, table, columns, BATCH_SIZE):
                encoded = json.dumps(
                    row,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                    default=_json_default,
                ).encode("utf-8")
                compressed.write(encoded + b"\n")
                row_count += 1
    return row_count, path.stat().st_size, digest.hexdigest()


def _list_objects(client: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    paginator = client.get_paginator("list_objects_v2")
    objects: list[dict[str, Any]] = []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects.extend(page.get("Contents", []))
    return objects


def _manifest_candidates(
    client: Any,
    bucket: str,
    service_prefix: str,
) -> list[tuple[datetime, str]]:
    candidates = []
    for item in _list_objects(client, bucket, service_prefix):
        key = str(item.get("Key") or "")
        if not key.endswith("/manifest.json"):
            continue
        modified = item.get("LastModified")
        if not isinstance(modified, datetime):
            continue
        candidates.append((modified, key))
    return sorted(candidates, reverse=True)


def _download_json(client: Any, bucket: str, key: str) -> dict[str, Any]:
    response = client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    try:
        data = body.read()
    finally:
        body.close()
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("R2 manifest must be a JSON object")
    return payload


def _verify_object(
    client: Any,
    bucket: str,
    key: str,
    expected_sha256: str,
    expected_bytes: int,
) -> None:
    response = client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    digest = hashlib.sha256()
    byte_count = 0
    try:
        while True:
            chunk = body.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            byte_count += len(chunk)
    finally:
        body.close()
    if byte_count != int(expected_bytes) or digest.hexdigest() != expected_sha256:
        raise RuntimeError(f"R2_OBJECT_INTEGRITY_CHECK_FAILED:{key.rsplit('/', 1)[-1]}")


def _read_recent_manifest(
    client: Any,
    bucket: str,
    service_prefix: str,
    interval_seconds: int,
) -> dict[str, Any] | None:
    manifests = _manifest_candidates(client, bucket, service_prefix)
    if not manifests:
        return None
    modified, key = manifests[0]
    age = (datetime.now(timezone.utc) - modified.astimezone(timezone.utc)).total_seconds()
    if age < interval_seconds:
        return _download_json(client, bucket, key)
    return None


def _prune_snapshots(
    client: Any,
    bucket: str,
    service_prefix: str,
    keep: int,
    max_stored_bytes: int,
) -> None:
    manifests = _manifest_candidates(client, bucket, service_prefix)
    keep_keys = {key for _modified, key in manifests[:keep]}
    # Each complete manifest describes every table object belonging to it.
    retained_objects: set[str] = set()
    for manifest_key in keep_keys:
        manifest = _download_json(client, bucket, manifest_key)
        for item in manifest.get("tables", []):
            key = str(item.get("object_key") or "")
            if key:
                retained_objects.add(key)
        retained_objects.add(manifest_key)

    all_objects = _list_objects(client, bucket, service_prefix)
    for item in all_objects:
        key = str(item.get("Key") or "")
        if key and key not in retained_objects:
            client.delete_object(Bucket=bucket, Key=key)

    project_prefix = service_prefix.split("/", 1)[0] + "/"
    current_total = sum(
        int(item.get("Size") or 0)
        for item in _list_objects(client, bucket, project_prefix)
    )
    if current_total > max_stored_bytes:
        # Never delete the newest two complete checkpoints to force a backup
        # under a quota. Refuse and emit a warning instead.
        raise RuntimeError("R2_PREFIX_STORAGE_BUDGET_EXCEEDED")


def create_r2_database_backup(
    source_url: str,
    *,
    source_id: str,
    venue: str,
    force: bool = False,
    connect_factory: Callable[..., Any] | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> R2BackupResult:
    """Create and verify an immutable full logical snapshot of a Render DB."""
    service_id = str(source_id or "").strip()
    venue_name = str(venue or "").strip().upper()
    if not service_id:
        raise ValueError("source_id is required")
    if venue_name not in {"MAIN", "OKX", "BYBIT"}:
        raise ValueError("venue must be MAIN, OKX, or BYBIT")
    if not source_url:
        raise ValueError("source_url is required")
    config = _config()
    if config is None:
        return R2BackupResult(
            status="DISABLED",
            source_id=service_id,
            reason="PAPER_R2_CREDENTIALS_NOT_CONFIGURED",
        )
    client = (client_factory or _client)(config)
    bucket = config["bucket"]
    service_prefix = f"{config['prefix']}/{venue_name}/{service_id}/"
    interval = _interval_seconds()
    if not force:
        recent = _read_recent_manifest(client, bucket, service_prefix, interval)
        if recent:
            return R2BackupResult(
                status="SKIPPED_RECENT",
                source_id=service_id,
                snapshot_id=str(recent.get("snapshot_id") or ""),
                manifest_key=str(recent.get("manifest_key") or ""),
                tables={
                    str(item["table"]): int(item["rows"])
                    for item in recent.get("tables", [])
                    if isinstance(item, dict) and "table" in item
                },
                total_bytes=sum(
                    int(item.get("compressed_bytes") or 0)
                    for item in recent.get("tables", [])
                    if isinstance(item, dict)
                ),
            )

    snapshot_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:10]
    snapshot_prefix = f"{service_prefix}{snapshot_id}/"
    local = None
    table_results: list[TableBackup] = []
    total_bytes = 0
    try:
        local = _connect(source_url, connect_factory)
        with local.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if not _table_exists(local, "paper_archive_bootstrap"):
            raise RuntimeError("PAPER_ARCHIVE_BOOTSTRAP_NOT_COMPLETE")
        with local.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1 FROM paper_archive_bootstrap
                WHERE source_id = %s AND venue = %s AND status = 'COMPLETE'
                """,
                (service_id, venue_name),
            )
            if cursor.fetchone() is None:
                raise RuntimeError("PAPER_ARCHIVE_BOOTSTRAP_NOT_COMPLETE")
        _verify_service_account_state(local, service_id, venue_name)
        for table, columns in TABLE_SPECS.items():
            if not _table_exists(local, table):
                continue
            with tempfile.TemporaryDirectory(prefix="paper-r2-backup-") as directory:
                path = Path(directory) / f"{table}.jsonl.gz"
                row_count, compressed_bytes, sha256 = _export_table(
                    local, table, columns, path
                )
                object_key = f"{snapshot_prefix}{table}.jsonl.gz"
                client.upload_file(
                    str(path),
                    bucket,
                    object_key,
                    ExtraArgs={
                        "ContentType": "application/gzip",
                        "Metadata": {
                            "sha256": sha256,
                            "source-id": service_id,
                            "table": table,
                            "format-version": str(FORMAT_VERSION),
                        },
                    },
                )
                _verify_object(
                    client,
                    bucket,
                    object_key,
                    sha256,
                    compressed_bytes,
                )
                table_results.append(
                    TableBackup(
                        table=table,
                        key=object_key,
                        rows=row_count,
                        compressed_bytes=compressed_bytes,
                        sha256=sha256,
                    )
                )
                total_bytes += compressed_bytes

        if not any(item.table == "paper_evidence" for item in table_results):
            raise RuntimeError("PAPER_EVIDENCE_TABLE_MISSING")

        manifest_key = f"{snapshot_prefix}manifest.json"
        manifest = {
            "format_version": FORMAT_VERSION,
            "manifest_key": manifest_key,
            "source_id": service_id,
            "venue": venue_name,
            "snapshot_id": snapshot_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "COMPLETE",
            "tables": [
                {
                    "table": item.table,
                    "object_key": item.key,
                    "rows": item.rows,
                    "compressed_bytes": item.compressed_bytes,
                    "sha256": item.sha256,
                }
                for item in table_results
            ],
            "total_compressed_bytes": total_bytes,
        }
        encoded_manifest = json.dumps(
            manifest, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        client.put_object(
            Bucket=bucket,
            Key=manifest_key,
            Body=encoded_manifest,
            ContentType="application/json",
            Metadata={
                "source-id": service_id,
                "snapshot-id": snapshot_id,
                "status": "complete",
            },
        )
        # The manifest is the commit marker. Re-read it and check all referenced
        # objects before pruning older complete snapshots.
        verified_manifest = _download_json(client, bucket, manifest_key)
        if (
            verified_manifest.get("snapshot_id") != snapshot_id
            or verified_manifest.get("status") != "COMPLETE"
            or len(verified_manifest.get("tables", [])) != len(table_results)
        ):
            raise RuntimeError("R2_MANIFEST_VERIFICATION_FAILED")
        _prune_snapshots(
            client,
            bucket,
            service_prefix,
            _keep_snapshots(),
            _max_stored_bytes(),
        )
        return R2BackupResult(
            status="BACKED_UP",
            source_id=service_id,
            snapshot_id=snapshot_id,
            manifest_key=manifest_key,
            tables={item.table: item.rows for item in table_results},
            total_bytes=total_bytes,
        )
    except Exception as exc:
        raise RuntimeError(
            f"R2 backup failed: {safe_database_error(exc)}"
        ) from None
    finally:
        if local is not None:
            try:
                local.close()
            except Exception:
                pass


def _insert_rows(connection: Any, table: str, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    if table == "paper_evidence":
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO paper_evidence
                    (id, evidence_type, identity_key, recorded_at, payload)
                VALUES (%s, %s, %s, %s::timestamptz, %s::jsonb)
                ON CONFLICT (evidence_type, identity_key) DO UPDATE SET
                    recorded_at = EXCLUDED.recorded_at,
                    payload = EXCLUDED.payload
                WHERE EXCLUDED.recorded_at > paper_evidence.recorded_at
                """,
                [
                    (
                        row["id"], row["evidence_type"], row["identity_key"],
                        row["recorded_at"], _json_text(row["payload"]),
                    )
                    for row in records
                ],
            )
    elif table == "paper_runtime_state":
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO paper_runtime_state
                    (state_key, schema_version, payload, updated_at)
                VALUES (%s, %s, %s::jsonb, %s::timestamptz)
                ON CONFLICT (state_key) DO UPDATE SET
                    schema_version = EXCLUDED.schema_version,
                    payload = EXCLUDED.payload,
                    updated_at = EXCLUDED.updated_at
                WHERE EXCLUDED.updated_at > paper_runtime_state.updated_at
                """,
                [
                    (
                        row["state_key"], row["schema_version"],
                        _json_text(row["payload"]), row["updated_at"],
                    )
                    for row in records
                ],
            )
    elif table == "paper_position_history":
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO paper_position_history
                    (state_key, position_id, payload, updated_at)
                VALUES (%s, %s, %s::jsonb, %s::timestamptz)
                ON CONFLICT (state_key, position_id) DO UPDATE SET
                    payload = EXCLUDED.payload,
                    updated_at = EXCLUDED.updated_at
                WHERE EXCLUDED.updated_at > paper_position_history.updated_at
                """,
                [
                    (
                        row["state_key"], row["position_id"],
                        _json_text(row["payload"]), row["updated_at"],
                    )
                    for row in records
                ],
            )
    elif table == "paper_position_history_meta":
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO paper_position_history_meta
                    (state_key, complete, record_count, updated_at)
                VALUES (%s, %s, %s, %s::timestamptz)
                ON CONFLICT (state_key) DO UPDATE SET
                    complete = EXCLUDED.complete,
                    record_count = EXCLUDED.record_count,
                    updated_at = EXCLUDED.updated_at
                """,
                [
                    (
                        row["state_key"], row["complete"], row["record_count"],
                        row["updated_at"],
                    )
                    for row in records
                ],
            )
    elif table == "paper_archive_bootstrap":
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO paper_archive_bootstrap
                    (source_id, venue, state_key, status,
                     evidence_rows, runtime_rows, history_rows, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::timestamptz)
                ON CONFLICT (source_id, venue) DO UPDATE SET
                    state_key = EXCLUDED.state_key,
                    status = EXCLUDED.status,
                    evidence_rows = EXCLUDED.evidence_rows,
                    runtime_rows = EXCLUDED.runtime_rows,
                    history_rows = EXCLUDED.history_rows,
                    updated_at = EXCLUDED.updated_at
                """,
                [
                    (
                        row["source_id"], row["venue"], row["state_key"],
                        row["status"], row["evidence_rows"], row["runtime_rows"],
                        row["history_rows"], row["updated_at"],
                    )
                    for row in records
                ],
            )
    else:
        raise ValueError(f"Unsupported R2 restore table: {table}")


def _ensure_restore_state_table(connection: Any) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_archive_bootstrap (
                source_id TEXT NOT NULL,
                venue TEXT NOT NULL,
                state_key TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                evidence_rows BIGINT NOT NULL DEFAULT 0,
                runtime_rows BIGINT NOT NULL DEFAULT 0,
                history_rows BIGINT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (source_id, venue)
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_r2_restore_state (
                source_id TEXT PRIMARY KEY,
                snapshot_id TEXT NOT NULL,
                status TEXT NOT NULL,
                restored_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    connection.commit()


def restore_latest_r2_backup(
    local_url: str,
    *,
    source_id: str,
    venue: str,
    connect_factory: Callable[..., Any] | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Restore and validate the newest complete R2 snapshot into an empty DB."""
    service_id = str(source_id or "").strip()
    venue_name = str(venue or "").strip().upper()
    if not service_id or venue_name not in {"MAIN", "OKX", "BYBIT"}:
        raise ValueError("valid source_id and venue are required")
    config = _config()
    if config is None:
        raise RuntimeError("PAPER_R2_CREDENTIALS_NOT_CONFIGURED")
    client = (client_factory or _client)(config)
    service_prefix = (
        f"{config['prefix']}/{venue_name}/{service_id}/"
    )
    manifests = _manifest_candidates(client, config["bucket"], service_prefix)
    if not manifests:
        raise RuntimeError("NO_COMPLETE_R2_BACKUP_FOUND")
    manifest = None
    manifest_key = ""
    last_candidate_error = "R2_BACKUP_MANIFEST_INVALID"
    for _modified, candidate_key in manifests:
        try:
            candidate = _download_json(client, config["bucket"], candidate_key)
            if (
                candidate.get("format_version") != FORMAT_VERSION
                or candidate.get("source_id") != service_id
                or candidate.get("venue") != venue_name
                or candidate.get("status") != "COMPLETE"
            ):
                raise RuntimeError("R2_BACKUP_MANIFEST_INVALID")
            candidate_items = candidate.get("tables", [])
            if not isinstance(candidate_items, list) or not any(
                isinstance(item, dict) and item.get("table") == "paper_evidence"
                for item in candidate_items
            ):
                raise RuntimeError("R2_BACKUP_MANIFEST_HAS_NO_EVIDENCE_TABLE")
            for item in candidate_items:
                if not isinstance(item, dict):
                    raise RuntimeError("R2_BACKUP_TABLE_MANIFEST_INVALID")
                table = str(item.get("table") or "")
                key = str(item.get("object_key") or "")
                if table not in TABLE_SPECS or not key.startswith(service_prefix):
                    raise RuntimeError("R2_BACKUP_TABLE_REFERENCE_INVALID")
                _verify_object(
                    client,
                    config["bucket"],
                    key,
                    str(item.get("sha256") or ""),
                    int(item.get("compressed_bytes") or 0),
                )
            manifest = candidate
            manifest_key = candidate_key
            break
        except Exception as exc:
            last_candidate_error = type(exc).__name__
            continue
    if manifest is None:
        raise RuntimeError(f"NO_VERIFIED_R2_BACKUP_FOUND:{last_candidate_error}")

    local = None
    try:
        local = _connect(local_url, connect_factory)
        # Shared schema helper comes from the Render-to-Neon archive module.
        from core.paper_database_archive_sync import _target_schema
        _target_schema(local)
        _ensure_restore_state_table(local)
        with local.cursor() as cursor:
            cursor.execute(
                """
                SELECT snapshot_id, status
                FROM paper_r2_restore_state
                WHERE source_id = %s
                """,
                (service_id,),
            )
            prior = cursor.fetchone()
        if prior and str(prior[1]).upper() == "COMPLETE":
            return {
                "status": "ALREADY_RESTORED",
                "source_id": service_id,
                "snapshot_id": str(prior[0]),
                "manifest_key": manifest_key,
            }
        if prior is None:
            with local.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM paper_evidence),
                        (SELECT COUNT(*) FROM paper_runtime_state),
                        (SELECT COUNT(*) FROM paper_position_history),
                        (SELECT COUNT(*) FROM paper_position_history_meta)
                    """
                )
                counts = cursor.fetchone()
            if any(int(value or 0) for value in counts or ()):
                raise RuntimeError("R2_RESTORE_DESTINATION_NOT_EMPTY")
            with local.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO paper_r2_restore_state
                        (source_id, snapshot_id, status, restored_at)
                    VALUES (%s, %s, 'IN_PROGRESS', NOW())
                    ON CONFLICT (source_id) DO UPDATE SET
                        snapshot_id = EXCLUDED.snapshot_id,
                        status = 'IN_PROGRESS',
                        restored_at = NOW()
                    """,
                    (service_id, str(manifest["snapshot_id"])),
                )
            local.commit()

        table_items = manifest.get("tables", [])
        expected_counts: dict[str, int] = {}
        for item in table_items:
            if not isinstance(item, dict):
                raise RuntimeError("R2_BACKUP_TABLE_MANIFEST_INVALID")
            table = str(item.get("table") or "")
            key = str(item.get("object_key") or "")
            if table not in TABLE_SPECS or not key.startswith(service_prefix):
                raise RuntimeError("R2_BACKUP_TABLE_REFERENCE_INVALID")
            expected_hash = str(item.get("sha256") or "")
            expected_bytes = int(item.get("compressed_bytes") or 0)
            response = client.get_object(Bucket=config["bucket"], Key=key)
            body = response["Body"]
            row_count = 0
            batch: list[dict[str, Any]] = []
            try:
                with gzip.GzipFile(fileobj=body, mode="rb") as source:
                    for raw_line in source:
                        if not raw_line.strip():
                            continue
                        row = json.loads(raw_line.decode("utf-8"))
                        if not isinstance(row, dict):
                            raise RuntimeError("R2_BACKUP_ROW_INVALID")
                        batch.append(row)
                        if len(batch) >= BATCH_SIZE:
                            _insert_rows(local, table, batch)
                            local.commit()
                            row_count += len(batch)
                            batch.clear()
                    if batch:
                        _insert_rows(local, table, batch)
                        local.commit()
                        row_count += len(batch)
                        batch.clear()
            finally:
                body.close()
            if row_count != int(item.get("rows") or 0):
                raise RuntimeError(f"R2_RESTORE_ROW_COUNT_MISMATCH:{table}")
            expected_counts[table] = row_count

        with local.cursor() as cursor:
            for table, columns in TABLE_SPECS.items():
                if table not in expected_counts:
                    continue
                cursor.execute(f'SELECT COUNT(*) FROM "{table}"')
                actual = int(cursor.fetchone()[0])
                if actual != expected_counts[table]:
                    raise RuntimeError(f"R2_RESTORE_TABLE_COUNT_MISMATCH:{table}")
            if "paper_evidence" in expected_counts:
                cursor.execute(
                    """
                    SELECT setval(
                        pg_get_serial_sequence('paper_evidence', 'id'),
                        GREATEST(COALESCE(MAX(id), 1), 1),
                        COUNT(*) > 0
                    )
                    FROM paper_evidence
                    """
                )
        local.commit()
        _verify_service_account_state(local, service_id, venue_name)
        with local.cursor() as cursor:
            cursor.execute(
                """
                UPDATE paper_r2_restore_state
                SET snapshot_id = %s, status = 'COMPLETE', restored_at = NOW()
                WHERE source_id = %s
                """,
                (str(manifest["snapshot_id"]), service_id),
            )
        local.commit()
        return {
            "status": "RESTORED",
            "source_id": service_id,
            "snapshot_id": str(manifest["snapshot_id"]),
            "manifest_key": manifest_key,
            "tables": expected_counts,
        }
    except Exception as exc:
        if local is not None:
            try:
                local.rollback()
            except Exception:
                pass
        raise RuntimeError(
            f"R2 restore failed: {safe_database_error(exc)}"
        ) from None
    finally:
        if local is not None:
            try:
                local.close()
            except Exception:
                pass


def start_r2_backup_worker(
    *,
    source_url: str | None = None,
    source_id: str | None = None,
    venue: str | None = None,
    logger: logging.Logger | None = None,
    stop_event: threading.Event | None = None,
) -> threading.Thread | None:
    """Start a 24-hour backup worker. Missing R2 credentials keep it disabled."""
    local_url = str(source_url or "").strip()
    service_id = str(source_id or os.getenv("RENDER_SERVICE_ID") or "").strip()
    venue_name = str(
        venue
        or os.getenv("PAPER_VENUE")
        or ("MAIN" if os.getenv("PAPER_VENUE_MODE", "MIXED").upper() == "MIXED" else "")
    ).strip().upper()
    log = logger or LOGGER
    if not _config():
        log.warning("[PAPER-R2] backups disabled: credentials are not configured")
        return None
    if not local_url or not service_id or venue_name not in {"MAIN", "OKX", "BYBIT"}:
        log.warning(
            "[PAPER-R2] backups disabled: source URL, service ID or venue is missing"
        )
        return None
    interval = _interval_seconds()
    stop = stop_event or threading.Event()

    def run() -> None:
        log.info(
            "[PAPER-R2] backup worker started source_id=%s venue=%s interval_seconds=%s",
            service_id, venue_name, interval,
        )
        while not stop.is_set():
            try:
                result = create_r2_database_backup(
                    local_url, source_id=service_id, venue=venue_name
                )
                log.info(
                    "[PAPER-R2] backup status=%s source_id=%s snapshot_id=%s bytes=%s tables=%s",
                    result.status, service_id, result.snapshot_id,
                    result.total_bytes, result.tables,
                )
            except Exception as exc:
                log.error(
                    "[PAPER-R2] backup failed source_id=%s error=%s",
                    service_id, str(exc)[:240],
                )
            stop.wait(interval)

    thread = threading.Thread(
        target=run,
        daemon=True,
        name=f"paper-r2-backup-{service_id[-8:]}",
    )
    thread.start()
    return thread


__all__ = [
    "R2BackupResult",
    "create_r2_database_backup",
    "restore_latest_r2_backup",
    "start_r2_backup_worker",
]
