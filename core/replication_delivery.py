"""Idempotent delivery ledger for replicated trade intents.

A shared master intent may be retried after a process restart, network timeout,
or worker retry. This module creates one deterministic delivery key per
(intent, follower, action) so the orchestration layer can safely retry without
creating duplicate execution instructions.

This is not an exactly-once exchange guarantee; exchange execution still needs
client-order-id/idempotency handling and reconciliation at the execution layer.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import threading


class DeliveryState(str, Enum):
    NEW = "NEW"
    DISPATCHED = "DISPATCHED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class DeliveryRecord:
    delivery_key: str
    intent_id: str
    connection_id: str
    action: str
    state: DeliveryState = DeliveryState.NEW


class ReplicationDeliveryLedger:
    """In-memory idempotency boundary; durable storage comes later."""

    def __init__(self) -> None:
        self._records: dict[str, DeliveryRecord] = {}
        self._lock = threading.RLock()

    @staticmethod
    def make_key(
        *,
        intent_id: str,
        connection_id: str,
        action: str,
    ) -> str:
        intent = str(intent_id).strip()
        connection = str(connection_id).strip()
        normalized_action = str(action).strip().upper()

        if not intent:
            raise ValueError("intent_id must not be empty")
        if not connection:
            raise ValueError("connection_id must not be empty")
        if not normalized_action:
            raise ValueError("action must not be empty")

        return f"{intent}:{connection}:{normalized_action}"

    def register_new(
        self,
        *,
        intent_id: str,
        connection_id: str,
        action: str,
    ) -> DeliveryRecord:
        key = self.make_key(
            intent_id=intent_id,
            connection_id=connection_id,
            action=action,
        )
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                return existing

            record = DeliveryRecord(
                delivery_key=key,
                intent_id=intent_id,
                connection_id=connection_id,
                action=str(action).strip().upper(),
            )
            self._records[key] = record
            return record

    def claim_for_dispatch(
        self,
        *,
        intent_id: str,
        connection_id: str,
        action: str,
    ) -> tuple[DeliveryRecord, bool]:
        """Atomically reserve one delivery for exactly one in-process worker.

        FAILED records may be retried. NEW, DISPATCHED and COMPLETED records
        are not claimable, preventing concurrent dispatchers from both
        observing NEW and executing the same instruction.
        """
        key = self.make_key(
            intent_id=intent_id,
            connection_id=connection_id,
            action=action,
        )
        normalized_action = str(action).strip().upper()
        with self._lock:
            current = self._records.get(key)
            if current is not None:
                if current.state is not DeliveryState.FAILED:
                    return current, False
                updated = DeliveryRecord(
                    delivery_key=current.delivery_key,
                    intent_id=current.intent_id,
                    connection_id=current.connection_id,
                    action=current.action,
                    state=DeliveryState.DISPATCHED,
                )
                self._records[key] = updated
                return updated, True

            claimed = DeliveryRecord(
                delivery_key=key,
                intent_id=str(intent_id).strip(),
                connection_id=str(connection_id).strip(),
                action=normalized_action,
                state=DeliveryState.DISPATCHED,
            )
            self._records[key] = claimed
            return claimed, True

    def transition(
        self,
        delivery_key: str,
        state: DeliveryState,
    ) -> DeliveryRecord:
        with self._lock:
            try:
                current = self._records[delivery_key]
            except KeyError as exc:
                raise KeyError(f"delivery not registered: {delivery_key}") from exc

            updated = DeliveryRecord(
                delivery_key=current.delivery_key,
                intent_id=current.intent_id,
                connection_id=current.connection_id,
                action=current.action,
                state=state,
            )
            self._records[delivery_key] = updated
            return updated

    def get(self, delivery_key: str) -> DeliveryRecord | None:
        with self._lock:
            return self._records.get(delivery_key)

    def contains(self, delivery_key: str) -> bool:
        with self._lock:
            return delivery_key in self._records

    def all(self) -> tuple[DeliveryRecord, ...]:
        with self._lock:
            return tuple(self._records.values())


__all__ = [
    "DeliveryRecord",
    "DeliveryState",
    "ReplicationDeliveryLedger",
]
