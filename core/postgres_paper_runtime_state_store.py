"""Small durable Neon/Postgres snapshot store for the Paper runtime.

This store contains only the mutable Paper account + Trade Manager position
snapshot. Immutable completed-trade evidence remains owned by
PostgresEvidenceStore. The combined row makes restart restoration atomic across
the two otherwise separate local JSON files.
"""
from __future__ import annotations

import json
import math
import threading
from typing import Any, Callable, Mapping

from core.render_egress_metrics import (
    record_postgres_query,
    record_postgres_read,
    record_postgres_write,
)
from core.postgres_evidence_store import safe_database_error


class PostgresPaperRuntimeStateStore:
    SCHEMA_VERSION = 1
    EVIDENCE_TYPE = "PAPER_RUNTIME_STATE"

    def __init__(
        self,
        database_url: str,
        *,
        state_key: str,
        connect_factory: Callable[..., Any] | None = None,
    ) -> None:
        url = str(database_url or "").strip()
        key = str(state_key or "").strip()
        if not url:
            raise ValueError("database_url is required")
        if not key or len(key) > 200:
            raise ValueError("state_key must contain 1..200 characters")
        self.database_url = url
        self.state_key = key
        self._connect_factory = connect_factory
        self._conn: Any | None = None
        self._initialized = False
        self._lock = threading.RLock()
        self.last_error: str | None = None

    @staticmethod
    def _validate_json(value: Any, path: str = "$") -> None:
        if value is None or isinstance(value, (str, bool, int)):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"{path} contains a non-finite number")
            return
        if isinstance(value, Mapping):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError(f"{path} contains a non-string object key")
                PostgresPaperRuntimeStateStore._validate_json(item, f"{path}.{key}")
            return
        if isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                PostgresPaperRuntimeStateStore._validate_json(item, f"{path}[{index}]")
            return
        raise ValueError(f"{path} contains a non-JSON value")

    @staticmethod
    def _json_bytes(value: Any) -> bytes:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")

    def _connect(self) -> Any:
        if self._conn is not None and not getattr(self._conn, "closed", False):
            return self._conn
        if self._connect_factory is not None:
            self._conn = self._connect_factory(self.database_url)
            return self._conn
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - exercised by deployment
            raise RuntimeError("psycopg is required for Paper runtime state storage") from exc
        self._conn = psycopg.connect(self.database_url, connect_timeout=5)
        return self._conn

    def _reset_connection(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _execute(self, operation: str, sql: str, params: Any = ()) -> Any:
        sql_bytes = len(sql.encode("utf-8"))
        parameter_bytes = (
            len(self._json_bytes(params))
            if params not in (None, ())
            else 0
        )
        record_postgres_query(self.EVIDENCE_TYPE, operation, sql_bytes, parameter_bytes)
        return self._connect().execute(sql, params)

    def _ensure_schema(self) -> None:
        if self._initialized:
            return
        self._execute(
            "create_table",
            """
            CREATE TABLE IF NOT EXISTS paper_runtime_state (
                state_key TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                payload JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
        )
        self._execute(
            "create_position_history_table",
            """
            CREATE TABLE IF NOT EXISTS paper_position_history (
                state_key TEXT NOT NULL,
                position_id TEXT NOT NULL,
                payload JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (state_key, position_id)
            )
            """,
        )
        self._execute(
            "create_position_history_meta_table",
            """
            CREATE TABLE IF NOT EXISTS paper_position_history_meta (
                state_key TEXT PRIMARY KEY,
                complete BOOLEAN NOT NULL DEFAULT FALSE,
                record_count BIGINT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
        )
        self._connect().commit()
        self._initialized = True

    def load(self) -> dict[str, Any] | None:
        """Load the one authoritative snapshot for this Render service."""
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    row = self._execute(
                        "load",
                        """
                        SELECT schema_version, payload
                        FROM paper_runtime_state
                        WHERE state_key = %s
                        """,
                        (self.state_key,),
                    ).fetchone()
                    # psycopg opens a transaction for SELECT too. Commit the
                    # read immediately so an idle bot never holds an
                    # idle-in-transaction session open between state writes.
                    self._connect().commit()
                    if not row:
                        self.last_error = None
                        record_postgres_read(self.EVIDENCE_TYPE, "load", 0, 0)
                        return None
                    version, raw_payload = row[0], row[1]
                    if int(version) != self.SCHEMA_VERSION:
                        raise ValueError("unsupported Paper runtime state schema version")
                    if isinstance(raw_payload, str):
                        payload = json.loads(raw_payload)
                    elif isinstance(raw_payload, Mapping):
                        payload = dict(raw_payload)
                    else:
                        raise ValueError("Paper runtime state payload must be a JSON object")
                    if not isinstance(payload, dict):
                        raise ValueError("Paper runtime state payload must be a JSON object")
                    self._validate_json(payload)
                    self.last_error = None
                    record_postgres_read(
                        self.EVIDENCE_TYPE,
                        "load",
                        1,
                        len(self._json_bytes(payload)),
                    )
                    return payload
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
                    try:
                        if self._conn is not None:
                            self._conn.rollback()
                    except Exception:
                        pass
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        raise RuntimeError(
                            f"Unable to load durable Paper runtime state: {self.last_error}"
                        ) from exc
            raise RuntimeError("Unable to load durable Paper runtime state")

    def save(self, payload: Mapping[str, Any]) -> bool:
        """Atomically replace the complete mutable Paper runtime snapshot."""
        with self._lock:
            try:
                normalized = dict(payload)
                self._validate_json(normalized)
                encoded = self._json_bytes(normalized).decode("utf-8")
                self._ensure_schema()
                self._execute(
                    "save",
                    """
                    INSERT INTO paper_runtime_state (state_key, schema_version, payload, updated_at)
                    VALUES (%s, %s, %s::jsonb, NOW())
                    ON CONFLICT (state_key) DO UPDATE SET
                        schema_version = EXCLUDED.schema_version,
                        payload = EXCLUDED.payload,
                        updated_at = NOW()
                    """,
                    (self.state_key, self.SCHEMA_VERSION, encoded),
                )
                self._connect().commit()
                record_postgres_write(self.EVIDENCE_TYPE, len(encoded.encode("utf-8")))
                self.last_error = None
                return True
            except Exception as exc:
                self.last_error = safe_database_error(exc)
                try:
                    if self._conn is not None:
                        self._conn.rollback()
                except Exception:
                    pass
                self._reset_connection()
                self._initialized = False
                return False

    def load_position_history_state(self) -> dict[str, Any]:
        """Load archive rows and their completeness manifest in one locked transaction."""
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    manifest = self._execute(
                        "load_position_history_manifest",
                        """
                        SELECT complete, record_count
                        FROM paper_position_history_meta
                        WHERE state_key = %s
                        FOR SHARE
                        """,
                        (self.state_key,),
                    ).fetchone()
                    rows = self._execute(
                        "load_position_history",
                        """
                        SELECT position_id, payload
                        FROM paper_position_history
                        WHERE state_key = %s
                        ORDER BY position_id
                        """,
                        (self.state_key,),
                    ).fetchall()
                    self._connect().commit()

                    records: list[dict[str, Any]] = []
                    total_bytes = 0
                    seen_ids: set[str] = set()
                    for row in rows or []:
                        position_id = str(row[0] or "").strip()
                        raw_payload = row[1]
                        if isinstance(raw_payload, str):
                            payload = json.loads(raw_payload)
                        elif isinstance(raw_payload, Mapping):
                            payload = dict(raw_payload)
                        else:
                            raise ValueError("Paper position history payload must be an object")
                        if not isinstance(payload, dict):
                            raise ValueError("Paper position history payload must be an object")
                        payload_position_id = str(payload.get("position_id") or "").strip()
                        if not position_id or payload_position_id != position_id:
                            raise ValueError("Paper position history row identity mismatch")
                        if position_id in seen_ids:
                            raise ValueError("Paper position history contains duplicate position_id")
                        seen_ids.add(position_id)
                        self._validate_json(payload)
                        total_bytes += len(self._json_bytes(payload))
                        records.append(payload)

                    complete = bool(manifest and manifest[0])
                    expected_count = int(manifest[1]) if manifest else 0
                    actual_count = len(records)
                    state = {
                        "manifest_exists": manifest is not None,
                        "complete": complete,
                        "expected_record_count": expected_count,
                        "actual_record_count": actual_count,
                        "records": records,
                    }
                    self.last_error = None
                    record_postgres_read(
                        self.EVIDENCE_TYPE,
                        "load_position_history",
                        actual_count,
                        total_bytes,
                    )
                    return state
                except Exception as exc:
                    self.last_error = safe_database_error(exc)
                    try:
                        if self._conn is not None:
                            self._conn.rollback()
                    except Exception:
                        pass
                    self._reset_connection()
                    self._initialized = False
                    if attempt == 1:
                        raise RuntimeError(
                            f"Unable to load durable Paper position history: {self.last_error}"
                        ) from exc
            raise RuntimeError("Unable to load durable Paper position history")

    def initialize_empty_position_history_archive(self) -> bool:
        """Create a complete zero-record manifest only when no archive exists."""
        with self._lock:
            try:
                self._ensure_schema()
                manifest = self._execute(
                    "lock_empty_position_history_manifest",
                    """
                    SELECT complete, record_count
                    FROM paper_position_history_meta
                    WHERE state_key = %s
                    FOR UPDATE
                    """,
                    (self.state_key,),
                ).fetchone()
                count_row = self._execute(
                    "count_empty_position_history_records",
                    """
                    SELECT COUNT(*)
                    FROM paper_position_history
                    WHERE state_key = %s
                    """,
                    (self.state_key,),
                ).fetchone()
                actual_count = int(count_row[0]) if count_row else 0

                if manifest is not None:
                    if bool(manifest[0]) and int(manifest[1]) == 0 and actual_count == 0:
                        self._connect().commit()
                        self.last_error = None
                        return True
                    raise RuntimeError(
                        "DURABLE_POSITION_HISTORY_EMPTY_BOOTSTRAP_REFUSED_EXISTING_MANIFEST"
                    )
                if actual_count != 0:
                    raise RuntimeError(
                        "DURABLE_POSITION_HISTORY_EMPTY_BOOTSTRAP_REFUSED_EXISTING_RECORDS"
                    )

                # The unique state_key plus DO NOTHING makes concurrent first
                # initializers safe without replacing a manifest another writer created.
                self._execute(
                    "initialize_empty_position_history_archive",
                    """
                    INSERT INTO paper_position_history_meta
                        (state_key, complete, record_count, updated_at)
                    VALUES (%s, TRUE, 0, NOW())
                    ON CONFLICT (state_key) DO NOTHING
                    """,
                    (self.state_key,),
                )
                verified_manifest = self._execute(
                    "verify_empty_position_history_manifest",
                    """
                    SELECT complete, record_count
                    FROM paper_position_history_meta
                    WHERE state_key = %s
                    FOR SHARE
                    """,
                    (self.state_key,),
                ).fetchone()
                verified_count_row = self._execute(
                    "verify_empty_position_history_records",
                    """
                    SELECT COUNT(*)
                    FROM paper_position_history
                    WHERE state_key = %s
                    """,
                    (self.state_key,),
                ).fetchone()
                verified_count = int(verified_count_row[0]) if verified_count_row else 0
                if (
                    not verified_manifest
                    or not bool(verified_manifest[0])
                    or int(verified_manifest[1]) != 0
                    or verified_count != 0
                ):
                    raise RuntimeError(
                        "DURABLE_POSITION_HISTORY_EMPTY_BOOTSTRAP_VERIFICATION_FAILED"
                    )

                self._connect().commit()
                record_postgres_write(self.EVIDENCE_TYPE, 0)
                self.last_error = None
                return True
            except Exception as exc:
                self.last_error = safe_database_error(exc)
                try:
                    if self._conn is not None:
                        self._conn.rollback()
                except Exception:
                    pass
                self._reset_connection()
                self._initialized = False
                return False

    def load_position_history(self) -> list[dict[str, Any]]:
        """Compatibility helper that refuses to return a partial or unverified archive."""
        state = self.load_position_history_state()
        if (
            not state["complete"]
            or state["expected_record_count"] != state["actual_record_count"]
        ):
            raise RuntimeError("DURABLE_POSITION_HISTORY_ARCHIVE_INCOMPLETE")
        return list(state["records"])

    def seed_position_history_archive(self, records: list[Mapping[str, Any]]) -> bool:
        """Atomically replace an archive and publish its complete/count manifest."""
        with self._lock:
            try:
                normalized_records: list[dict[str, Any]] = []
                seen_ids: set[str] = set()
                for record in records:
                    normalized = dict(record)
                    position_id = str(normalized.get("position_id") or "").strip()
                    if not position_id or len(position_id) > 200:
                        raise ValueError("position_id must contain 1..200 characters")
                    if position_id in seen_ids:
                        raise ValueError("duplicate position_id in Paper history seed")
                    normalized["position_id"] = position_id
                    self._validate_json(normalized)
                    seen_ids.add(position_id)
                    normalized_records.append(normalized)

                encoded_records = [
                    (self.state_key, record["position_id"], self._json_bytes(record).decode("utf-8"))
                    for record in normalized_records
                ]
                self._ensure_schema()
                self._execute(
                    "clear_position_history_archive",
                    "DELETE FROM paper_position_history WHERE state_key = %s",
                    (self.state_key,),
                )
                for state_key, position_id, encoded in encoded_records:
                    self._execute(
                        "seed_position_history_record",
                        """
                        INSERT INTO paper_position_history
                            (state_key, position_id, payload, updated_at)
                        VALUES (%s, %s, %s::jsonb, NOW())
                        """,
                        (state_key, position_id, encoded),
                    )
                self._execute(
                    "mark_position_history_archive_complete",
                    """
                    INSERT INTO paper_position_history_meta
                        (state_key, complete, record_count, updated_at)
                    VALUES (%s, TRUE, %s, NOW())
                    ON CONFLICT (state_key) DO UPDATE SET
                        complete = TRUE,
                        record_count = EXCLUDED.record_count,
                        updated_at = NOW()
                    """,
                    (self.state_key, len(encoded_records)),
                )
                self._connect().commit()
                total_bytes = sum(len(encoded.encode("utf-8")) for _, _, encoded in encoded_records)
                record_postgres_write(self.EVIDENCE_TYPE, total_bytes)
                self.last_error = None
                return True
            except Exception as exc:
                self.last_error = safe_database_error(exc)
                try:
                    if self._conn is not None:
                        self._conn.rollback()
                except Exception:
                    pass
                self._reset_connection()
                self._initialized = False
                return False

    def save_position_history_record(self, record: Mapping[str, Any]) -> bool:
        """Durably upsert one record only when the archive completeness manifest is valid."""
        with self._lock:
            try:
                normalized = dict(record)
                self._validate_json(normalized)
                position_id = str(normalized.get("position_id") or "").strip()
                if not position_id or len(position_id) > 200:
                    raise ValueError("position_id must contain 1..200 characters")
                normalized["position_id"] = position_id
                encoded = self._json_bytes(normalized).decode("utf-8")
                self._ensure_schema()

                manifest = self._execute(
                    "lock_position_history_manifest",
                    """
                    SELECT complete, record_count
                    FROM paper_position_history_meta
                    WHERE state_key = %s
                    FOR UPDATE
                    """,
                    (self.state_key,),
                ).fetchone()
                if not manifest or not bool(manifest[0]):
                    raise RuntimeError("DURABLE_POSITION_HISTORY_ARCHIVE_NOT_INITIALIZED")

                actual_count_row = self._execute(
                    "count_position_history_records",
                    """
                    SELECT COUNT(*)
                    FROM paper_position_history
                    WHERE state_key = %s
                    """,
                    (self.state_key,),
                ).fetchone()
                actual_count = int(actual_count_row[0]) if actual_count_row else 0
                expected_count = int(manifest[1])
                if actual_count != expected_count:
                    raise RuntimeError("DURABLE_POSITION_HISTORY_ARCHIVE_COUNT_MISMATCH")

                existing = self._execute(
                    "check_position_history_record",
                    """
                    SELECT 1
                    FROM paper_position_history
                    WHERE state_key = %s AND position_id = %s
                    """,
                    (self.state_key, position_id),
                ).fetchone()
                self._execute(
                    "save_position_history_record",
                    """
                    INSERT INTO paper_position_history
                        (state_key, position_id, payload, updated_at)
                    VALUES (%s, %s, %s::jsonb, NOW())
                    ON CONFLICT (state_key, position_id) DO UPDATE SET
                        payload = EXCLUDED.payload,
                        updated_at = NOW()
                    """,
                    (self.state_key, position_id, encoded),
                )
                if not existing:
                    self._execute(
                        "increment_position_history_manifest",
                        """
                        UPDATE paper_position_history_meta
                        SET record_count = record_count + 1, updated_at = NOW()
                        WHERE state_key = %s AND complete = TRUE
                        """,
                        (self.state_key,),
                    )
                self._connect().commit()
                record_postgres_write(
                    self.EVIDENCE_TYPE,
                    len(encoded.encode("utf-8")),
                )
                self.last_error = None
                return True
            except Exception as exc:
                self.last_error = safe_database_error(exc)
                try:
                    if self._conn is not None:
                        self._conn.rollback()
                except Exception:
                    pass
                self._reset_connection()
                self._initialized = False
                return False

    def close(self) -> None:
        with self._lock:
            self._reset_connection()
            self._initialized = False


__all__ = ["PostgresPaperRuntimeStateStore"]
