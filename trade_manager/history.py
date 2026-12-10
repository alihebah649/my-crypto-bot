"""8.8 - Closed-position history and archival."""
from dataclasses import asdict
import math
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional
from .models import Position, PositionCloseReason, PositionSide, PositionStatus
from trade_manager_history_record import PositionHistoryRecord


class PositionHistoryRepository:
    def __init__(self, path: Optional[str] = None):
        self._records: Dict[str, PositionHistoryRecord] = {}
        self._lock = threading.RLock()
        self.path = path or os.path.join("data", "position_history.json")
        self._local_file_present = os.path.isfile(self.path)
        self._load_error: Optional[str] = None
        self._durable_store = None
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self._local_file_present:
                return
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                if not isinstance(payload, list):
                    raise ValueError("position history archive must contain a JSON list")
                for item in payload:
                    if not isinstance(item, dict):
                        raise ValueError("position history archive contains a non-object record")
                    normalized = dict(item)
                    normalized.setdefault(
                        "entry_context",
                        dict(normalized.get("entry_metadata", {}).get("entry_context", {})),
                    )
                    record = PositionHistoryRecord(**normalized)
                    if not record.position_id:
                        raise ValueError("position history archive contains an empty position_id")
                    if record.position_id in self._records:
                        raise ValueError("position history archive contains duplicate position_id")
                    self._records[record.position_id] = record
            except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
                self._load_error = f"{type(exc).__name__}: {exc}"

    def attach_durable_store(self, store: Any, *, allow_empty_bootstrap: bool = False) -> None:
        """Attach a complete archive, atomically repairing it from trusted local records."""
        with self._lock:
            if self._load_error:
                raise RuntimeError(f"LOCAL_POSITION_HISTORY_INVALID: {self._load_error}")
            loader = getattr(store, "load_position_history_state", None)
            seeder = getattr(store, "seed_position_history_archive", None)
            saver = getattr(store, "save_position_history_record", None)
            empty_initializer = getattr(store, "initialize_empty_position_history_archive", None)
            if not callable(loader) or not callable(seeder) or not callable(saver):
                raise RuntimeError("DURABLE_POSITION_HISTORY_STORE_UNSUPPORTED")

            state = loader()
            if not isinstance(state, dict):
                raise RuntimeError("DURABLE_POSITION_HISTORY_INVALID_RESPONSE")
            raw_records = state.get("records")
            if not isinstance(raw_records, list):
                raise RuntimeError("DURABLE_POSITION_HISTORY_INVALID_RECORDS")
            archive_complete = (
                bool(state.get("complete"))
                and int(state.get("expected_record_count", -1))
                == int(state.get("actual_record_count", -2))
                == len(raw_records)
            )

            durable_records: Dict[str, PositionHistoryRecord] = {}
            for item in raw_records:
                if not isinstance(item, dict):
                    raise RuntimeError("DURABLE_POSITION_HISTORY_INVALID_RECORD")
                normalized = dict(item)
                normalized.setdefault(
                    "entry_context",
                    dict(normalized.get("entry_metadata", {}).get("entry_context", {})),
                )
                record = PositionHistoryRecord(**normalized)
                if not record.position_id or record.position_id in durable_records:
                    raise RuntimeError("DURABLE_POSITION_HISTORY_DUPLICATE_OR_EMPTY_ID")
                durable_records[record.position_id] = record

            local_records = dict(self._records)
            # Existence alone is not proof of a complete archive: an empty JSON
            # list can be recreated after an ephemeral-filesystem restart or
            # truncated independently of the original history. On Render, only
            # a non-empty parsed local archive can repair an absent/incomplete
            # durable manifest unless an explicit empty bootstrap is approved.
            has_trusted_local_archive = self._local_file_present and bool(local_records)
            empty_bootstrap_eligible = (
                allow_empty_bootstrap
                and state.get("manifest_exists") is False
                and not durable_records
                and not local_records
                and not self._local_file_present
            )
            if (
                not archive_complete
                and not has_trusted_local_archive
                and not empty_bootstrap_eligible
            ):
                raise RuntimeError("DURABLE_POSITION_HISTORY_ARCHIVE_INCOMPLETE_OR_ABSENT")

            merged_records = dict(durable_records)
            for position_id, local_record in local_records.items():
                durable_record = merged_records.get(position_id)
                if durable_record is not None and durable_record != local_record:
                    raise RuntimeError(f"POSITION_HISTORY_CONFLICT:{position_id}")
                merged_records[position_id] = local_record

            # If the database manifest is absent/incomplete or the local file
            # has additional identities, replace rows and completeness marker
            # in one DB transaction. A crash cannot leave a partial archive
            # advertised as complete.
            if empty_bootstrap_eligible:
                if not callable(empty_initializer):
                    raise RuntimeError("DURABLE_POSITION_HISTORY_EMPTY_BOOTSTRAP_UNSUPPORTED")
                if not empty_initializer():
                    raise RuntimeError(
                        "DURABLE_POSITION_HISTORY_EMPTY_BOOTSTRAP_FAILED:"
                        + str(getattr(store, "last_error", None) or "unknown")
                    )
            else:
                needs_seed = (
                    not archive_complete
                    or len(merged_records) != len(durable_records)
                )
                if needs_seed:
                    serialized = [asdict(record) for record in merged_records.values()]
                    if not seeder(serialized):
                        raise RuntimeError(
                            "DURABLE_POSITION_HISTORY_SEED_FAILED:"
                            + str(getattr(store, "last_error", None) or "unknown")
                        )

            verified_state = loader()
            verified_records = verified_state.get("records") if isinstance(verified_state, dict) else None
            if (
                not isinstance(verified_records, list)
                or verified_state.get("manifest_exists") is not True
                or not verified_state.get("complete")
                or int(verified_state.get("expected_record_count", -1))
                != int(verified_state.get("actual_record_count", -2))
                or int(verified_state.get("actual_record_count", -1)) != len(merged_records)
            ):
                raise RuntimeError("DURABLE_POSITION_HISTORY_ARCHIVE_VERIFICATION_FAILED")

            verified_by_id: Dict[str, PositionHistoryRecord] = {}
            for item in verified_records:
                normalized = dict(item)
                normalized.setdefault(
                    "entry_context",
                    dict(normalized.get("entry_metadata", {}).get("entry_context", {})),
                )
                record = PositionHistoryRecord(**normalized)
                verified_by_id[record.position_id] = record
            if verified_by_id != merged_records:
                raise RuntimeError("DURABLE_POSITION_HISTORY_ARCHIVE_CONTENT_MISMATCH")

            self._records = verified_by_id
            self._durable_store = store

    def _persist(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        payload = [asdict(record) for record in self._records.values()]
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(tmp, self.path)

    def add_record(self, record: PositionHistoryRecord) -> None:
        with self._lock:
            if not isinstance(record, PositionHistoryRecord):
                raise TypeError("record must be a PositionHistoryRecord")
            # Records are mutable for compatibility, so re-check invariants at
            # every persistence boundary, not only during initial construction.
            record.__post_init__()
            if self._durable_store is not None:
                saver = getattr(self._durable_store, "save_position_history_record", None)
                if not callable(saver) or not saver(asdict(record)):
                    raise RuntimeError(
                        "DURABLE_POSITION_HISTORY_WRITE_FAILED:"
                        + str(getattr(self._durable_store, "last_error", None) or "unknown")
                    )
                self._records[record.position_id] = record
                # Neon is authoritative once attached; local JSON remains a
                # best-effort recovery copy and cannot invalidate a committed DB write.
                try:
                    self._persist()
                except OSError:
                    pass
                return
            self._records[record.position_id] = record
            self._persist()

    def get_all_records(self) -> List[PositionHistoryRecord]:
        with self._lock:
            return list(self._records.values())


class PositionHistoryService:
    def __init__(self, calculator=None, repository=None):
        self.repository = repository or PositionHistoryRepository()

    def record_closed_position(self, position: Position) -> PositionHistoryRecord:
        if position.status != PositionStatus.CLOSED:
            raise ValueError("only CLOSED positions can be archived")
        closed_at = position.closed_at or time.time()
        cost = position.entry_price * position.quantity
        exit_metadata = (
            dict(position.exit_metadata)
            if isinstance(position.exit_metadata, dict) else {}
        )
        exit_price = float(position.current_price)
        if exit_metadata.get("exit_fill_history_complete") is True:
            try:
                weighted_exit = float(exit_metadata["weighted_average_exit_price"])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "complete exit fill history requires a finite weighted average exit price"
                ) from exc
            if not math.isfinite(weighted_exit) or weighted_exit <= 0:
                raise ValueError(
                    "complete exit fill history requires a finite positive weighted average exit price"
                )
            exit_price = weighted_exit
        record = PositionHistoryRecord(
            position_id=position.position_id, symbol=position.symbol, side=position.side.name,
            quantity=position.quantity, entry_price=position.entry_price,
            exit_price=exit_price, stop_loss=position.stop_loss,
            take_profit=position.take_profit, highest_price=position.highest_price,
            lowest_price=position.lowest_price, max_profit_percent=position.max_profit_percent,
            max_drawdown_percent=position.max_drawdown_percent, opened_at=position.opened_at,
            closed_at=closed_at, close_reason=position.close_reason.name,
            gross_pnl=position.gross_pnl, realized_pnl=position.realized_pnl,
            total_fees=position.total_fees, entry_fee=position.entry_fee,
            exit_fee=position.exit_fee, holding_hours=(closed_at-position.opened_at)/3600.0,
            roi_percent=(position.realized_pnl/cost*100.0 if cost else 0.0),
            entry_metadata=dict(position.entry_metadata),
            entry_context=dict(position.entry_context),
            exit_metadata=dict(position.exit_metadata),
            metadata=dict(position.metadata))
        self.repository.add_record(record)
        return record

    def get_all_closed_positions(self) -> List[Position]:
        result = []
        for r in self.repository.get_all_records():
            result.append(Position(
                position_id=r.position_id, symbol=r.symbol, side=PositionSide.LONG,
                status=PositionStatus.CLOSED, quantity=r.quantity, entry_price=r.entry_price,
                current_price=r.exit_price, stop_loss=r.stop_loss, take_profit=r.take_profit,
                highest_price=r.highest_price, lowest_price=r.lowest_price,
                max_profit_percent=r.max_profit_percent, max_drawdown_percent=r.max_drawdown_percent,
                opened_at=r.opened_at, closed_at=r.closed_at,
                close_reason=PositionCloseReason[r.close_reason],
                gross_pnl=r.gross_pnl, realized_pnl=r.realized_pnl, total_fees=r.total_fees,
                entry_fee=r.entry_fee, exit_fee=r.exit_fee,
                entry_metadata=dict(r.entry_metadata), entry_context=dict(r.entry_context),
                exit_metadata=dict(r.exit_metadata), metadata=dict(r.metadata)))
        return result
