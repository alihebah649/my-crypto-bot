"""One-time, evidence-only backfill of historical MAIN records into Render Postgres.

This path deliberately writes only to paper_evidence and its own import receipt.
It never restores or updates account runtime state or position history.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

from core.paper_database_archive_bootstrap import _venue_filter
from core.paper_database_archive_sync import _connect, _json_text, _same_database
from core.postgres_evidence_store import database_url_from_env, safe_database_error


EXPECTED_MAIN_SERVICE_ID = "srv-d8ohreho3t8c73dmssl0"
EXPECTED_MAIN_POSTGRES_ID = "dpg-dcrjvgijnfac7392girg-a"
DEFAULT_BATCH_SIZE = 500
MAX_BATCH_SIZE = 2_000
LOGGER = logging.getLogger("PaperMainEvidenceOnlyImport")


def _enabled(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _canonical_payload(value: Any) -> str:
    decoded = json.loads(value) if isinstance(value, str) else value
    return json.dumps(
        decoded,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _update_digest(digest: Any, row: Sequence[Any]) -> None:
    evidence_type, identity_key, recorded_at, payload = row
    timestamp = recorded_at.isoformat() if hasattr(recorded_at, "isoformat") else str(recorded_at)
    for value in (evidence_type, identity_key, timestamp, _canonical_payload(payload)):
        digest.update(str(value).encode("utf-8"))
        digest.update(b"\\x1f")
    digest.update(b"\\n")


def _ensure_import_tables(local: Any) -> None:
    # Create only the evidence table (if absent) and the import receipt.
    # No runtime-account or position-history schema is read or written here.
    with local.cursor() as cursor:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_evidence (
                id BIGSERIAL PRIMARY KEY,
                evidence_type TEXT NOT NULL,
                identity_key TEXT NOT NULL,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                payload JSONB NOT NULL,
                UNIQUE (evidence_type, identity_key)
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_main_evidence_import (
                source_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                evidence_rows BIGINT NOT NULL DEFAULT 0,
                verified_rows BIGINT NOT NULL DEFAULT 0,
                target_newer_preserved_rows BIGINT NOT NULL DEFAULT 0,
                source_digest TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cursor.execute(
            """
            ALTER TABLE paper_main_evidence_import
            ADD COLUMN IF NOT EXISTS target_newer_preserved_rows BIGINT NOT NULL DEFAULT 0
            """
        )
    local.commit()


def _read_import_marker(local: Any, source_id: str):
    with local.cursor() as cursor:
        cursor.execute(
            """
            SELECT status, evidence_rows, verified_rows, source_digest,
                   target_newer_preserved_rows
            FROM paper_main_evidence_import
            WHERE source_id = %s
            """,
            (source_id,),
        )
        return cursor.fetchone()


def _write_import_marker(
    local: Any,
    source_id: str,
    *,
    status: str,
    evidence_rows: int,
    verified_rows: int,
    source_digest: str,
    target_newer_preserved_rows: int = 0,
) -> None:
    with local.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO paper_main_evidence_import
                (source_id, status, evidence_rows, verified_rows,
                 source_digest, target_newer_preserved_rows, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (source_id) DO UPDATE SET
                status = EXCLUDED.status,
                evidence_rows = EXCLUDED.evidence_rows,
                verified_rows = EXCLUDED.verified_rows,
                source_digest = EXCLUDED.source_digest,
                target_newer_preserved_rows = EXCLUDED.target_newer_preserved_rows,
                updated_at = NOW()
            """,
            (
                source_id,
                status,
                int(evidence_rows),
                int(verified_rows),
                str(source_digest or ""),
                int(target_newer_preserved_rows),
            ),
        )
    local.commit()


def _copy_and_verify_batch(
    local: Any,
    rows: Sequence[Sequence[Any]],
) -> tuple[int, int]:
    """Keep the newest evidence version, then verify every source identity is covered.

    A newer source row replaces an older destination row. A newer destination row
    is preserved. Equal timestamps with different JSONB payloads remain an
    explicit conflict and stop the import rather than choosing arbitrarily.
    """
    if not rows:
        return 0, 0
    prepared = [
        (row[0], row[1], row[2], _json_text(row[3]))
        for row in rows
    ]
    with local.cursor() as writer:
        writer.executemany(
            """
            INSERT INTO paper_evidence
                (evidence_type, identity_key, recorded_at, payload)
            VALUES (%s, %s, %s, %s::jsonb)
            ON CONFLICT (evidence_type, identity_key) DO UPDATE SET
                recorded_at = EXCLUDED.recorded_at,
                payload = EXCLUDED.payload
            WHERE EXCLUDED.recorded_at > paper_evidence.recorded_at
            """,
            prepared,
        )
    local.commit()

    values_sql = ", ".join(["(%s, %s, %s, %s::jsonb)"] * len(prepared))
    parameters: list[Any] = []
    for row in prepared:
        parameters.extend(row)
    expected_cte = f"""
        WITH expected(evidence_type, identity_key, recorded_at, payload) AS (
            VALUES {values_sql}
        )
    """
    join_sql = """
        FROM expected AS source
        LEFT JOIN paper_evidence AS target
          ON target.evidence_type = source.evidence_type
         AND target.identity_key = source.identity_key
    """
    covered_sql = """
        target.recorded_at > source.recorded_at
        OR (
            target.recorded_at = source.recorded_at
            AND target.payload = source.payload
        )
    """
    with local.cursor() as verifier:
        verifier.execute(
            expected_cte
            + f"""
            SELECT
                COUNT(*) FILTER (WHERE {covered_sql}),
                COUNT(*) FILTER (
                    WHERE target.recorded_at > source.recorded_at
                )
            """
            + join_sql,
            tuple(parameters),
        )
        verification = verifier.fetchone()
        verified = int(verification[0] or 0)
        target_newer = int(verification[1] or 0)
    local.commit()

    if verified != len(prepared):
        with local.cursor() as diagnostic:
            diagnostic.execute(
                expected_cte
                + f"""
                SELECT
                    source.evidence_type,
                    source.identity_key,
                    source.recorded_at::text,
                    target.recorded_at::text
                """
                + join_sql
                + f"""
                WHERE target.evidence_type IS NULL
                   OR NOT ({covered_sql})
                ORDER BY source.evidence_type, source.identity_key
                LIMIT 10
                """,
                tuple(parameters),
            )
            conflicts = diagnostic.fetchall()
        local.commit()
        details = "; ".join(
            (
                f"type={item[0]} identity={str(item[1])[:120]} "
                f"source_at={item[2]} target_at={item[3]}"
            )
            for item in conflicts
        )
        raise RuntimeError(
            "MAIN_EVIDENCE_SAME_TIMESTAMP_PAYLOAD_CONFLICT:"
            + (details or "unresolved_identity")
        )
    return verified, target_newer


def import_main_evidence_only_from_archive(
    archive_url: str,
    local_url: str,
    *,
    source_id: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
    connect_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Copy MAIN-scoped paper_evidence from Neon to Render, with resumable batches."""
    normalized_source_id = str(source_id or "").strip()
    if not normalized_source_id:
        raise ValueError("source_id is required")
    if not archive_url or not local_url:
        raise ValueError("archive_url and local_url are required")
    if _same_database(archive_url, local_url):
        raise ValueError("archive and Render databases must be different")
    if "neon.tech" not in (urlsplit(archive_url).hostname or "").lower():
        raise ValueError("archive source must be the configured Neon database")
    if "neon.tech" in (urlsplit(local_url).hostname or "").lower():
        raise ValueError("destination must not be Neon")
    limit = max(1, min(MAX_BATCH_SIZE, int(batch_size)))

    archive = local = None
    try:
        local = _connect(local_url, connect_factory)
        _ensure_import_tables(local)
        prior = _read_import_marker(local, normalized_source_id)
        if prior and str(prior[0]).upper() == "COMPLETE":
            return {
                "status": "ALREADY_IMPORTED",
                "source_id": normalized_source_id,
                "evidence_rows": int(prior[1]),
                "verified_rows": int(prior[2]),
                "source_digest": str(prior[3] or ""),
                "target_newer_preserved_rows": int(prior[4] or 0),
            }

        _write_import_marker(
            local,
            normalized_source_id,
            status="IN_PROGRESS",
            evidence_rows=0,
            verified_rows=0,
            source_digest="",
            target_newer_preserved_rows=0,
        )
        archive = _connect(archive_url, connect_factory)
        with archive.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")

        predicate, params = _venue_filter("MAIN")
        source_rows = verified_rows = target_newer_preserved_rows = 0
        digest = hashlib.sha256()
        with archive.cursor(
            name=f"paper_main_evidence_only_{threading.get_ident()}"
        ) as reader:
            reader.itersize = limit
            reader.execute(
                f"""
                SELECT evidence_type, identity_key, recorded_at, payload
                FROM paper_evidence
                WHERE {predicate}
                ORDER BY evidence_type, identity_key
                """,
                params,
            )
            while True:
                batch = reader.fetchmany(limit)
                if not batch:
                    break
                for row in batch:
                    _update_digest(digest, row)
                batch_verified, batch_target_newer = _copy_and_verify_batch(local, batch)
                source_rows += len(batch)
                verified_rows += batch_verified
                target_newer_preserved_rows += batch_target_newer
                _write_import_marker(
                    local,
                    normalized_source_id,
                    status="IN_PROGRESS",
                    evidence_rows=source_rows,
                    verified_rows=verified_rows,
                    source_digest=digest.hexdigest(),
                    target_newer_preserved_rows=target_newer_preserved_rows,
                )

        archive.commit()
        if source_rows <= 0 or verified_rows != source_rows:
            raise RuntimeError("MAIN_ARCHIVE_EVIDENCE_EMPTY_OR_INCOMPLETE")
        final_digest = digest.hexdigest()
        _write_import_marker(
            local,
            normalized_source_id,
            status="COMPLETE",
            evidence_rows=source_rows,
            verified_rows=verified_rows,
            source_digest=final_digest,
            target_newer_preserved_rows=target_newer_preserved_rows,
        )
        return {
            "status": "IMPORTED",
            "source_id": normalized_source_id,
            "evidence_rows": source_rows,
            "verified_rows": verified_rows,
            "source_digest": final_digest,
            "target_newer_preserved_rows": target_newer_preserved_rows,
            "scope": "MAIN_ONLY",
            "destination": "RENDER_POSTGRES",
        }
    except Exception as exc:
        if archive is not None:
            try:
                archive.rollback()
            except Exception:
                pass
        if local is not None:
            try:
                local.rollback()
            except Exception:
                pass
        raise RuntimeError(
            f"MAIN_EVIDENCE_ONLY_IMPORT_FAILED: {safe_database_error(exc)}"
        ) from None
    finally:
        for connection in (archive, local):
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


def run_main_evidence_only_import_from_environment(*, logger=None) -> dict[str, Any] | None:
    """Run the guarded one-time import only on the known MAIN Render service."""
    if not _enabled(os.getenv("PAPER_MAIN_EVIDENCE_ONLY_IMPORT_ON_START")):
        return None

    log = logger or LOGGER
    source_id = str(os.getenv("RENDER_SERVICE_ID") or "").strip()
    target_postgres_id = str(os.getenv("PAPER_RENDER_POSTGRES_ID") or "").strip()
    if source_id != EXPECTED_MAIN_SERVICE_ID:
        raise RuntimeError("MAIN_EVIDENCE_IMPORT_WRONG_RENDER_SERVICE")
    if target_postgres_id != EXPECTED_MAIN_POSTGRES_ID:
        raise RuntimeError("MAIN_EVIDENCE_IMPORT_WRONG_RENDER_DATABASE")
    if _enabled(os.getenv("PAPER_ARCHIVE_BOOTSTRAP_ON_START")):
        raise RuntimeError("MAIN_EVIDENCE_IMPORT_BLOCKED_WHILE_FULL_BOOTSTRAP_ENABLED")

    archive_url = str(os.getenv("PAPER_ARCHIVE_DATABASE_URL") or "").strip()
    local_url = str(database_url_from_env() or "").strip()
    try:
        result = import_main_evidence_only_from_archive(
            archive_url,
            local_url,
            source_id=source_id,
        )
    except Exception as exc:
        log.error(
            "[PAPER-MAIN-EVIDENCE-ONLY-IMPORT] failed source_id=%s error=%s",
            source_id,
            safe_database_error(exc),
        )
        raise RuntimeError("MAIN_EVIDENCE_ONLY_IMPORT_FAILED") from None
    print(
        "[PAPER-MAIN-EVIDENCE-ONLY-IMPORT] "
        + json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        flush=True,
    )
    return result


__all__ = [
    "import_main_evidence_only_from_archive",
    "run_main_evidence_only_import_from_environment",
]
