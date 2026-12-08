from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.trade_manager_composition import EntrySignal, TradeManagerApplicationCoordinator


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("entry_price", float("nan")),
        ("entry_price", float("inf")),
        ("stop_loss", float("nan")),
        ("take_profit", float("inf")),
        ("signal_strength", float("nan")),
    ],
)
def test_entry_signal_rejects_non_finite_inputs(field, value):
    values = {
        "symbol": "BTCUSDT",
        "entry_price": 100.0,
        "stop_loss": 98.0,
        "take_profit": 105.0,
        "signal_strength": 80.0,
    }
    values[field] = value
    with pytest.raises(ValueError, match="finite"):
        EntrySignal(**values)


@pytest.mark.parametrize(
    ("equity", "free_balance"),
    [
        (float("nan"), 1000.0),
        (1000.0, float("inf")),
        (0.0, 1000.0),
    ],
)
def test_composition_blocks_invalid_account_snapshot_before_risk_or_execution(equity, free_balance):
    calls = {"risk": 0, "facade": 0}

    class Account:
        def account_equity(self):
            return equity

        def free_balance(self):
            return free_balance

        def estimated_fee(self, **kwargs):
            return 0.1

    class Risk:
        def approve(self, request):
            calls["risk"] += 1
            return SimpleNamespace(approved=True, quantity=0.5, reason="APPROVED")

    class Facade:
        def open_position(self, **kwargs):
            calls["facade"] += 1
            return object()

    coordinator = TradeManagerApplicationCoordinator(
        facade=Facade(), risk_gateway=Risk(), account_provider=Account()
    )
    result = coordinator.open_from_signal(
        EntrySignal(symbol="BTCUSDT", entry_price=100.0, stop_loss=98.0)
    )
    assert result is None
    assert calls == {"risk": 0, "facade": 0}


@pytest.mark.parametrize("bad_fee", [float("nan"), float("inf"), -0.1])
def test_composition_blocks_invalid_fee_before_facade_execution(bad_fee):
    calls = {"facade": 0}

    class Account:
        def account_equity(self):
            return 1000.0

        def free_balance(self):
            return 1000.0

        def estimated_fee(self, **kwargs):
            return bad_fee

    class Risk:
        def approve(self, request):
            return SimpleNamespace(approved=True, quantity=0.5, reason="APPROVED")

    class Facade:
        def open_position(self, **kwargs):
            calls["facade"] += 1
            return object()

    coordinator = TradeManagerApplicationCoordinator(
        facade=Facade(), risk_gateway=Risk(), account_provider=Account()
    )
    result = coordinator.open_from_signal(
        EntrySignal(symbol="BTCUSDT", entry_price=100.0, stop_loss=98.0)
    )
    assert result is None
    assert calls["facade"] == 0


@pytest.mark.parametrize("bad_quantity", [float("nan"), float("inf"), 0.0])
def test_composition_blocks_invalid_approved_quantity_before_fee_or_execution(bad_quantity):
    calls = {"fee": 0, "facade": 0}

    class Account:
        def account_equity(self):
            return 1000.0

        def free_balance(self):
            return 1000.0

        def estimated_fee(self, **kwargs):
            calls["fee"] += 1
            return 0.1

    class Risk:
        def approve(self, request):
            return SimpleNamespace(approved=True, quantity=bad_quantity, reason="APPROVED")

    class Facade:
        def open_position(self, **kwargs):
            calls["facade"] += 1
            return object()

    coordinator = TradeManagerApplicationCoordinator(
        facade=Facade(), risk_gateway=Risk(), account_provider=Account()
    )
    result = coordinator.open_from_signal(
        EntrySignal(symbol="BTCUSDT", entry_price=100.0, stop_loss=98.0)
    )
    assert result is None
    assert calls == {"fee": 0, "facade": 0}


def test_composition_passes_validated_account_and_fees_to_facade():
    captured = {}

    class Account:
        def account_equity(self):
            return 1000.0

        def free_balance(self):
            return 950.0

        def estimated_fee(self, **kwargs):
            return 0.05

    class Risk:
        def approve(self, request):
            return SimpleNamespace(approved=True, quantity=0.5, reason="APPROVED")

    class Facade:
        def open_position(self, **kwargs):
            captured.update(kwargs)
            return "POSITION"

    coordinator = TradeManagerApplicationCoordinator(
        facade=Facade(), risk_gateway=Risk(), account_provider=Account()
    )
    signal = EntrySignal(
        symbol="btcusdt", entry_price=100.0, stop_loss=98.0, take_profit=105.0
    )
    result = coordinator.open_from_signal(signal)

    assert result == "POSITION"
    assert captured["symbol"] == "BTCUSDT"
    assert captured["quantity"] == pytest.approx(0.5)
    assert captured["estimated_fee"] == pytest.approx(0.05)
    assert captured["account_equity"] == pytest.approx(1000.0)
    assert captured["free_balance"] == pytest.approx(950.0)
