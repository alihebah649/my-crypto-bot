"""Compact PostgreSQL persistence for independent Paper venue-lab runtimes.

Each lab owns one mutable runtime snapshot in the existing paper_evidence table.
The snapshot is keyed by venue, updated in place, and never shares the MAIN
portfolio. Closed outcomes remain append-only in their own evidence types.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import gzip
import hashlib
import json
import time
from typing import Any

from core.postgres_evidence_store import PostgresEvidenceStore
from trade_manager.repository import PositionRepository


_SUPPORTED_VENUES = {"BINANCE", "BYBIT", "OKX"}
_STATE_RECORD_ID = "paper_venue_lab_runtime_v1"
_STATE_COMPRESSION = "gzip+base64+json"


class PostgresPaperLabState:
    """Persist one venue's Paper account and Trade Manager positions atomically."""

    SCHEMA_VERSION = 1

    def __init__(
        self,
        database_url: str,
        *,
        venue: str,
        connect_factory=None,
    ) -> None:
        normalized = str(venue or "").strip().upper()
        if normalized not in _SUPPORTED_VENUES:
            raise ValueError(f"unsupported Paper lab venue: {venue!r}")
        if not database_url:
            raise ValueError("database_url is required")
        self.venue = normalized
        self.store = PostgresEvidenceStore(
            database_url,
            evidence_type=f"PAPER_LAB_STATE_{normalized}",
            max_records=1,
            connect_factory=connect_factory,
        )
        self._last_state_hash: str | None = None

    @property
    def last_error(self) -> str | None:
        return self.store.last_error

    def load_into(
        self,
        execution_adapter,
        position_repository: PositionRepository,
        *,
        require_existing: bool = False,
    ) -> bool:
        """Restore state or fail closed when the caller requires an existing account."""
        records = self.store.read_all()
        if self.store.last_error:
            error = self.store.last_error
            self.close()
            raise RuntimeError(
                f"Unable to read {self.venue} Paper lab state: {error}"
            )
        if not records:
            self._last_state_hash = None
            if require_existing:
                self.close()
                raise RuntimeError(
                    f"Required {self.venue} Paper lab state is missing; "
                    "refusing to start with an empty account"
                )
            return False

        record = records[-1]
        if record.get("record_id") != _STATE_RECORD_ID:
            raise RuntimeError(f"invalid {self.venue} Paper lab state record identity")
        if int(record.get("schema_version", 0) or 0) != self.SCHEMA_VERSION:
            raise RuntimeError(f"unsupported {self.venue} Paper lab state schema")

        account, positions = self._decode_snapshot_payload(record)
        if not isinstance(account, dict) or not isinstance(positions, dict):
            raise RuntimeError(f"incomplete {self.venue} Paper lab state snapshot")
        execution_adapter.restore_snapshot(account)
        position_repository.restore_snapshot(positions)
        self._restore_compatibility_entry_contexts(position_repository)
        # Normalize newly introduced optional account fields after reading an
        # older uncompressed row. This keeps a no-change save idempotent while
        # retaining the original compatibility snapshot semantics.
        normalized_account = execution_adapter.export_snapshot()
        normalized_account["market_prices"] = {}
        normalized_positions = position_repository.export_snapshot(
            closed_since_epoch=time.time() - 40.0 * 24.0 * 60.0 * 60.0
        )
        self._compact_duplicate_entry_contexts(normalized_positions)
        self._last_state_hash = self._snapshot_hash(
            normalized_account,
            normalized_positions,
        )
        return True

    def save(self, execution_adapter, position_repository: PositionRepository) -> bool:
        """Write only when account or position state changed.

        Market prices are live observations and are intentionally omitted: they
        are repopulated from the venue WebSocket after restart, avoiding a DB
        write every market cycle.
        """
        account = execution_adapter.export_snapshot()
        account["market_prices"] = {}
        # Part-6 rebuilds only the current daily, weekly and monthly loss
        # windows. Keep all active positions plus 40 days of closed positions
        # in the mutable state row; the complete trade history remains in the
        # separate append-only PAPER_OUTCOME evidence stream.
        positions = position_repository.export_snapshot(
            closed_since_epoch=time.time() - 40.0 * 24.0 * 60.0 * 60.0
        )
        self._compact_duplicate_entry_contexts(positions)
        state_hash = self._snapshot_hash(account, positions)
        if state_hash == self._last_state_hash:
            return False

        canonical_payload = json.dumps(
            {"account": account, "positions": positions},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        compressed_payload = gzip.compress(
            canonical_payload,
            compresslevel=6,
            mtime=0,
        )
        record = {
            "record_id": _STATE_RECORD_ID,
            "schema_version": self.SCHEMA_VERSION,
            "venue": self.venue,
            "state_compression": _STATE_COMPRESSION,
            "state_payload": base64.b64encode(compressed_payload).decode("ascii"),
        }
        if not self.store.upsert(record):
            raise RuntimeError(
                f"Unable to persist {self.venue} Paper lab state: "
                f"{self.store.last_error or 'upsert returned false'}"
            )
        self._last_state_hash = state_hash
        return True

    @staticmethod
    def _decode_snapshot_payload(record: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Decode current compressed snapshots and retain compatibility with legacy rows."""
        compression = record.get("state_compression")
        if compression is None:
            # Existing rows written before compression remain readable until
            # the next state change replaces them in the compressed format.
            account = record.get("account")
            positions = record.get("positions")
        elif compression == _STATE_COMPRESSION:
            encoded = record.get("state_payload")
            if not isinstance(encoded, str) or not encoded:
                raise ValueError("compressed Paper lab state payload is missing")
            try:
                compressed = base64.b64decode(encoded, validate=True)
                payload = json.loads(gzip.decompress(compressed).decode("utf-8"))
            except Exception as exc:
                raise ValueError(
                    f"unable to decode compressed Paper lab state: {type(exc).__name__}"
                ) from exc
            if not isinstance(payload, dict):
                raise ValueError("compressed Paper lab state payload must be an object")
            account = payload.get("account")
            positions = payload.get("positions")
        else:
            raise ValueError(f"unsupported Paper lab state compression: {compression!r}")
        if not isinstance(account, dict) or not isinstance(positions, dict):
            raise ValueError("incomplete Paper lab state snapshot")
        return account, positions

    @staticmethod
    def _compact_duplicate_entry_contexts(positions: dict[str, Any]) -> None:
        """Keep one durable copy of the immutable entry context per position.

        ShadowTradeManagerRuntime mirrors the same context into three Position
        fields for in-memory compatibility. PositionRepository.export_snapshot()
        serializes all three copies, so rewriting the lab state row every minute
        otherwise transmits the same potentially large strategy snapshot three
        times. The canonical copy is Position.entry_context; outcome evidence
        continues to read it unchanged.
        """
        rows = positions.get("positions", [])
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            canonical = row.get("entry_context")
            if not isinstance(canonical, dict):
                continue
            for metadata_key in ("entry_metadata", "metadata"):
                metadata = row.get(metadata_key)
                if (
                    isinstance(metadata, dict)
                    and metadata.get("entry_context") == canonical
                ):
                    metadata.pop("entry_context", None)

    @staticmethod
    def _restore_compatibility_entry_contexts(position_repository: PositionRepository) -> None:
        """Rebuild the in-memory mirrors omitted from compact durable snapshots."""
        for position in position_repository.get_all():
            canonical = getattr(position, "entry_context", None)
            if not isinstance(canonical, dict):
                continue
            if isinstance(position.entry_metadata, dict):
                position.entry_metadata.setdefault(
                    "entry_context", deepcopy(canonical)
                )
            if isinstance(position.metadata, dict):
                position.metadata.setdefault(
                    "entry_context", deepcopy(canonical)
                )

    @staticmethod
    def _snapshot_hash(account: dict[str, Any], positions: dict[str, Any]) -> str:
        canonical = json.dumps(
            {"account": account, "positions": positions},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def close(self) -> None:
        self.store.close()


__all__ = ["PostgresPaperLabState"]
