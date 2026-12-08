from __future__ import annotations

import ast
import math
import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load_legacy_guard_helpers():
    source = (ROOT / "shadow_main_legacy.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    names = {
        "_finite_env_float",
        "_finite_market_number",
        "_valid_ticker_row",
        "_normalize_kline_row",
    }
    selected = [
        node for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    assert {node.name for node in selected} == names
    isolated = ast.Module(body=selected, type_ignores=[])
    namespace = {"math": math, "os": os}
    exec(compile(isolated, "shadow_main_legacy.py", "exec"), namespace)
    return namespace


def test_legacy_paper_environment_parser_rejects_non_finite_values(monkeypatch):
    helpers = _load_legacy_guard_helpers()
    parse = helpers["_finite_env_float"]
    for value in ("NaN", "Infinity", "-Infinity", "not-a-number"):
        monkeypatch.setenv("PAPER_TEST_NUMBER", value)
        with pytest.raises(ValueError, match="finite"):
            parse("PAPER_TEST_NUMBER", "30", minimum=0.0)


def test_legacy_paper_environment_parser_keeps_valid_non_negative_values(monkeypatch):
    parse = _load_legacy_guard_helpers()["_finite_env_float"]
    monkeypatch.setenv("PAPER_TEST_NUMBER", "0")
    assert parse("PAPER_TEST_NUMBER", "30", minimum=0.0) == 0.0
    monkeypatch.setenv("PAPER_TEST_NUMBER", "125.5")
    assert parse("PAPER_TEST_NUMBER", "30", minimum=0.0) == 125.5


def test_legacy_ticker_validation_rejects_poisoned_and_crossed_books():
    validate = _load_legacy_guard_helpers()["_valid_ticker_row"]
    base = {
        "symbol": "BTCUSDT",
        "lastPrice": "100",
        "bidPrice": "99",
        "askPrice": "101",
        "quoteVolume": "100000",
        "priceChangePercent": "1",
    }
    assert validate(base, "BTCUSDT")
    assert not validate(dict(base, lastPrice="NaN"), "BTCUSDT")
    assert not validate(dict(base, bidPrice="102", askPrice="101"), "BTCUSDT")
    assert not validate(dict(base, quoteVolume="Infinity"), "BTCUSDT")
    assert not validate(base, "ETHUSDT")


def test_legacy_kline_normalizer_rejects_non_finite_and_inconsistent_bars():
    normalize = _load_legacy_guard_helpers()["_normalize_kline_row"]
    valid = [1_700_000_000_000, "100", "102", "99", "101", "10", 1_700_000_299_999]
    normalized = normalize(valid)
    assert normalized is not None
    assert normalized["high"] == 102.0
    assert normalized["close"] == 101.0

    poisoned = list(valid)
    poisoned[4] = "NaN"
    assert normalize(poisoned) is None

    crossed = list(valid)
    crossed[2] = "100.5"
    assert normalize(crossed) is None

    negative_volume = list(valid)
    negative_volume[5] = "-1"
    assert normalize(negative_volume) is None

    bad_timestamp = list(valid)
    bad_timestamp[6] = float("inf")
    assert normalize(bad_timestamp) is None
