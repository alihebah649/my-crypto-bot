from __future__ import annotations

import pytest

from core.account_connection import AccountConnection, ConnectionState
from core.execution_adapter import ExecutionAdapter
from core.execution_engine import ExecutionEngine
from core.execution_profile import ExecutionProfile
from core.execution_models import ExecutionRequest, ExecutionResult
from core.paper_execution_adapter import PaperExecutionAdapter


class _NamedAdapter(ExecutionAdapter):
    """Test adapter that can claim an exchange name without being Paper."""

    def __init__(self, exchange_name: str) -> None:
        super().__init__(exchange_name)
        self.live_orders_enabled = True

    def connect(self) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def is_connected(self) -> bool:
        return True

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        raise AssertionError("test adapter must not execute")

    def cancel_order(self, symbol: str, order_id: str) -> bool:
        return False

    def get_order(self, symbol: str, order_id: str) -> dict:
        return {}


def test_low_level_execution_engine_requires_the_concrete_paper_adapter():
    with pytest.raises(
        ValueError,
        match="concrete PaperExecutionAdapter",
    ):
        ExecutionEngine(_NamedAdapter("PAPER"))


def test_low_level_execution_engine_accepts_the_concrete_paper_adapter():
    adapter = PaperExecutionAdapter(initial_cash=1000.0, fee_rate=0.001)

    engine = ExecutionEngine(adapter)

    assert engine.adapter is adapter


def test_low_level_execution_engine_rejects_non_paper_profile_for_paper_adapter():
    adapter = PaperExecutionAdapter(initial_cash=1000.0, fee_rate=0.001)
    mismatched_profile = ExecutionProfile(
        profile_id="not-paper",
        exchange="PAPER",
        account_scope=__import__(
            "core.execution_profile",
            fromlist=["AccountScope"],
        ).AccountScope.USER_SPOT,
        live_enabled=True,
    )

    with pytest.raises(ValueError, match="non-live Paper execution profile"):
        ExecutionEngine(adapter, execution_profile=mismatched_profile)


def test_low_level_execution_engine_requires_explicit_auth_for_non_paper_adapter():
    with pytest.raises(ValueError, match="explicit live profile and AccountConnection"):
        ExecutionEngine(_NamedAdapter("BINANCE"))
