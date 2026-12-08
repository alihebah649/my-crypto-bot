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
                    self.last_error = f"{type(exc).__name__}: {exc}"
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
                self.last_error = f"{type(exc).__name__}: {exc}"
                try:
                    if self._conn is not None:
                        self._conn.rollback()
                except Exception:
                    pass
                self._reset_connection()
                self._initialized = False
                return False

    def load_position_history(self) -> list[dict[str, Any]]:
        """Load the complete append-only PositionHistory archive for this service."""
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_schema()
                    rows = self._execute(
                        "load_position_history",
                        """
                        SELECT payload
                        FROM paper_position_history
                        WHERE state_key = %s
                        ORDER BY position_id
                        """,
                        (self.state_key,),
                    ).fetchall()
                    # Close the SELECT transaction before decoding potentially
                    # large JSON archives or waiting for the next Paper event.
                    self._connect().commit()
                    records: list[dict[str, Any]] = []
                    total_bytes = 0
                    for row in rows or []:
                        raw_payload = row[0]
                        if isinstance(raw_payload, str):
                            payload = json.loads(raw_payload)
                        elif isinstance(raw_payload, Mapping):
                            payload = dict(raw_payload)
                        else:
                            raise ValueError("Paper position history payload must be an object")
                        if not isinstance(payload, dict):
                            raise ValueError("Paper position history payload must be an object")
                        position_id = str(payload.get("position_id") or "").strip()
                        if not position_id:
                            raise ValueError("Paper position history record has no position_id")
                        self._validate_json(payload)
                        total_bytes += len(self._json_bytes(payload))
                        records.append(payload)
                    self.last_error = None
                    record_postgres_read(
                        self.EVIDENCE_TYPE,
                        "load_position_history",
                        len(records),
                        total_bytes,
                    )
                    return records
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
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

    def save_position_history_record(self, record: Mapping[str, Any]) -> bool:
        """Durably upsert one closed-position archive record without rewriting history."""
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
                self._connect().commit()
                record_postgres_write(
                    self.EVIDENCE_TYPE,
                    len(encoded.encode("utf-8")),
                )
                self.last_error = None
                return True
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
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
