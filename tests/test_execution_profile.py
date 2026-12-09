from __future__ import annotations

import pytest

from core.account_connection import AccountConnection, ConnectionState, CredentialReference
from core.execution_adapter import ExecutionAdapter
from core.execution_models import ExecutionResult, ExecutionSource, OrderFees, OrderSide, OrderStatus, OrderType, SlippageInfo
from core.execution_profile import AccountScope, ExecutionProfile
from trade_manager.core_execution_gateway import CoreExecutionGateway
from trade_manager.integration_contracts import ExecutionRequest, ExecutionSide


class CaptureAdapter(ExecutionAdapter):
    def __init__(self):
        super().__init__("BINANCE")
        self.live_orders_enabled = True
        self.connected = False
        self.last_request = None

    def connect(self):
        self.connected = True

    def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    def execute(self, request):
        self.last_request = request
        return ExecutionResult(
            request_id=request.request_id,
            client_order_id=request.client_order_id,
            exchange_order_id="TEST-1",
            symbol=request.symbol,
            side=request.side,
            order_type=request.order_type,
            status=OrderStatus.FILLED,
            requested_quantity=request.quantity,
            executed_quantity=request.quantity,
            executed_price=100.0,
            average_price=100.0,
            fees=OrderFees(),
            slippage=SlippageInfo(requested_price=100.0, executed_price=100.0),
            exchange=self.exchange_name,
        )

    def cancel_order(self, symbol, order_id):
        return False

    def get_order(self, symbol, order_id):
        return {}


def test_execution_profile_rejects_live_paper_scope():
    with pytest.raises(ValueError, match="Paper execution profile"):
        ExecutionProfile(
            profile_id="bad",
            exchange="PAPER",
            account_scope=AccountScope.PAPER,
            live_enabled=True,
        )


def test_gateway_carries_non_secret_account_scope_metadata():
    adapter = CaptureAdapter()
    profile = ExecutionProfile(
        profile_id="lead-spot-main",
        exchange="BINANCE",
        account_scope=AccountScope.BINANCE_LEAD_SPOT,
        account_ref="lead-portfolio-001",
        live_enabled=True,
    )
    connection = AccountConnection(
        connection_id="lead-spot-main",
        profile=profile,
        credential=CredentialReference("vault://binance/lead-spot-main"),
        state=ConnectionState.READY,
    )
    gateway = CoreExecutionGateway(
        adapter,
        source=ExecutionSource.LIVE,
        execution_profile=profile,
        account_connection=connection,
    )
    result = gateway.submit(
        ExecutionRequest(
            symbol="BTCUSDT",
            side=ExecutionSide.BUY,
            quantity=0.1,
            order_type="MARKET",
        )
    )

    assert result.success is True
    assert adapter.last_request is not None
    metadata = adapter.last_request.context.metadata
    assert metadata["execution_profile_id"] == "lead-spot-main"
    assert metadata["account_scope"] == "BINANCE_LEAD_SPOT"
    assert metadata["account_ref"] == "lead-portfolio-001"
    assert metadata["live_enabled"] is True


def test_paper_profile_is_still_the_runtime_default():
    profile = ExecutionProfile.paper()

    assert profile.is_paper is True
    assert profile.account_scope is AccountScope.PAPER
    assert profile.exchange == "PAPER"
    assert profile.live_enabled is False



def test_live_gateway_requires_explicit_live_profile_and_ready_account_connection():
    adapter = CaptureAdapter()
    disabled_profile = ExecutionProfile(
        profile_id="lead-disabled",
        exchange="BINANCE",
        account_scope=AccountScope.BINANCE_LEAD_SPOT,
        account_ref="lead-portfolio-001",
        live_enabled=False,
    )
    with pytest.raises(ValueError, match="live-enabled"):
        CoreExecutionGateway(
            adapter, source=ExecutionSource.LIVE,
            execution_profile=disabled_profile,
        )

    enabled_profile = ExecutionProfile(
        profile_id="lead-enabled",
        exchange="BINANCE",
        account_scope=AccountScope.BINANCE_LEAD_SPOT,
        account_ref="lead-portfolio-001",
        live_enabled=True,
    )
    with pytest.raises(ValueError, match="AccountConnection"):
        CoreExecutionGateway(
            adapter, source=ExecutionSource.LIVE,
            execution_profile=enabled_profile,
        )


def test_live_gateway_rejects_account_connection_not_ready():
    adapter = CaptureAdapter()
    profile = ExecutionProfile(
        profile_id="lead-not-ready",
        exchange="BINANCE",
        account_scope=AccountScope.BINANCE_LEAD_SPOT,
        account_ref="lead-portfolio-001",
        live_enabled=True,
    )
    connection = AccountConnection(
        connection_id="lead-not-ready",
        profile=profile,
        credential=CredentialReference("vault://binance/lead-not-ready"),
        state=ConnectionState.DISCONNECTED,
    )
    with pytest.raises(ValueError, match="READY"):
        CoreExecutionGateway(
            adapter, source=ExecutionSource.LIVE,
            execution_profile=profile, account_connection=connection,
        )

@pytest.mark.parametrize("scope", ["PAPER", "BINANCE_LEAD_SPOT", None])
def test_execution_profile_rejects_untyped_account_scope(scope):
    with pytest.raises(ValueError, match="account_scope must be an AccountScope"):
        ExecutionProfile(
            profile_id="untyped-scope",
            exchange="BINANCE",
            account_scope=scope,
            live_enabled=True,
        )


def test_execution_profile_rejects_non_boolean_live_authorization():
    with pytest.raises(ValueError, match="live_enabled must be a boolean"):
        ExecutionProfile(
            profile_id="string-authorization",
            exchange="BINANCE",
            account_scope=AccountScope.BINANCE_LEAD_SPOT,
            live_enabled="false",
        )


def test_account_connection_rejects_untyped_connection_state():
    profile = ExecutionProfile.paper()
    with pytest.raises(ValueError, match="state must be a ConnectionState"):
        AccountConnection(
            connection_id="bad-state",
            profile=profile,
            state="READY",
        )


def test_credential_reference_rejects_non_string_value():
    with pytest.raises(ValueError, match="credential reference must be a non-empty string"):
        CredentialReference(123)
