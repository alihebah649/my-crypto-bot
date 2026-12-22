from __future__ import annotations

import pytest

from core.execution_adapter import BinanceExecutionAdapter
from core.execution_exceptions import ExchangeError
from core.execution_models import ExecutionRequest, OrderSide, OrderType


class FakeBinanceClient:
    def __init__(self, *, min_notional="10.0"):
        self.info_calls = 0
        self.avg_calls = 0
        self.orders = []
        self.min_notional = min_notional

    def get_symbol_info(self, symbol):
        self.info_calls += 1
        return {
            "symbol": symbol,
            "status": "TRADING",
            "filters": [
                {
                    "filterType": "PRICE_FILTER",
                    "minPrice": "0.01",
                    "maxPrice": "1000000.00",
                    "tickSize": "0.01",
                },
                {
                    "filterType": "LOT_SIZE",
                    "minQty": "0.001",
                    "maxQty": "1000.000",
                    "stepSize": "0.001",
                },
                {
                    "filterType": "MARKET_LOT_SIZE",
                    "minQty": "0.001",
                    "maxQty": "1000.000",
                    "stepSize": "0.001",
                },
                {
                    "filterType": "MIN_NOTIONAL",
                    "minNotional": self.min_notional,
                    "applyToMarket": True,
                    "avgPriceMins": 5,
                },
            ],
        }

    def get_avg_price(self, symbol):
        self.avg_calls += 1
        return {"mins": 5, "price": "100.00"}

    def create_order(self, **params):
        self.orders.append(params)
        return {"symbol": params["symbol"], "orderId": 123, "status": "FILLED", "executedQty": params.get("quantity", "0"), "cummulativeQuoteQty": "0", "fills": []}


def _adapter_with_client(client):
    adapter = BinanceExecutionAdapter(
        "test-key",
        "test-secret",
        live_orders_enabled=True,
    )
    adapter._client = client
    return adapter


def test_binance_adapter_rejects_quantity_not_aligned_to_lot_step_before_submit():
    client = FakeBinanceClient()
    adapter = _adapter_with_client(client)
    request = ExecutionRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=0.0015,
        client_order_id="FILTER-TEST-1",
    )

    with pytest.raises(ExchangeError, match="step/tick size"):
        adapter.execute(request)

    assert client.orders == []


def test_binance_adapter_rejects_market_order_below_minimum_notional():
    client = FakeBinanceClient(min_notional="10.0")
    adapter = _adapter_with_client(client)
    request = ExecutionRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=0.001,
        client_order_id="FILTER-TEST-2",
    )

    with pytest.raises(ExchangeError, match="notional"):
        adapter.execute(request)

    assert client.avg_calls == 1
    assert client.orders == []


def test_binance_adapter_caches_validated_symbol_filters():
    client = FakeBinanceClient(min_notional="0.05")
    adapter = _adapter_with_client(client)
    for client_id in ("FILTER-TEST-3", "FILTER-TEST-4"):
        request = ExecutionRequest(
            symbol="BTCUSDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=0.001,
            client_order_id=client_id,
        )
        with pytest.raises(Exception):
            # The mocked response intentionally omits some fill accounting
            # fields required by the production adapter; reaching create_order
            # still proves that exchange filters passed validation.
            adapter.execute(request)

    assert client.info_calls == 1
    assert len(client.orders) == 2


def test_binance_adapter_fails_closed_when_exchange_filters_are_unavailable():
    class BrokenClient(FakeBinanceClient):
        def get_symbol_info(self, symbol):
            raise TimeoutError("exchangeInfo timed out")

    client = BrokenClient()
    adapter = _adapter_with_client(client)
    request = ExecutionRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=0.001,
        client_order_id="FILTER-TEST-5",
    )

    with pytest.raises(ExchangeError, match="Unable to load Binance trading filters"):
        adapter.execute(request)

    assert client.orders == []


def test_binance_adapter_rejects_unsupported_stop_market_type():
    adapter = BinanceExecutionAdapter("test-key", "test-secret", live_orders_enabled=True)

    with pytest.raises(ExchangeError, match="Unsupported order type"):
        adapter._convert_order_type(OrderType.STOP_MARKET)
