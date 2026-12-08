from __future__ import annotations

import ast
import math
import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load_base_market_guards():
    source = (ROOT / "shadow_main_base.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    names = {"_finite_seconds_env", "_valid_kline_history"}
    selected = [
        node for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    assert {node.name for node in selected} == names
    isolated = ast.Module(body=selected, type_ignores=[])
    namespace = {"math": math, "os": os}
    exec(compile(isolated, "shadow_main_base.py", "exec"), namespace)
    return namespace


def _bar(open_time: int, *, open_price=100.0, high=102.0, low=99.0, close=101.0, volume=10.0):
    return {
        "open_time": open_time,
        "close_time": open_time + 299_999,
        "open": open_price,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity", "bad", "1e999"])
def test_main_snapshot_age_parser_rejects_non_finite_values(monkeypatch, raw):
    parse = _load_base_market_guards()["_finite_seconds_env"]
    monkeypatch.setenv("MAIN_TEST_SECONDS", raw)
    with pytest.raises(ValueError, match="finite"):
        parse("MAIN_TEST_SECONDS", 900.0, 60.0)


def test_main_snapshot_age_parser_preserves_existing_minimum(monkeypatch):
    parse = _load_base_market_guards()["_finite_seconds_env"]
    monkeypatch.setenv("MAIN_TEST_SECONDS", "30")
    with pytest.raises(ValueError, match=">= 60"):
        parse("MAIN_TEST_SECONDS", 900.0, 60.0)
    monkeypatch.setenv("MAIN_TEST_SECONDS", "1200.5")
    assert parse("MAIN_TEST_SECONDS", 900.0, 60.0) == 1200.5


def test_main_kline_history_rejects_non_finite_and_crossed_ohlc():
    validate = _load_base_market_guards()["_valid_kline_history"]
    assert validate([_bar(1_700_000_000_000), _bar(1_700_000_300_000)])

    assert not validate([_bar(1_700_000_000_000, close=float("nan"))])
    assert not validate([_bar(1_700_000_000_000, high=100.5)])
    assert not validate([_bar(1_700_000_000_000, low=101.5)])
    assert not validate([_bar(1_700_000_000_000, volume=float("inf"))])


def test_main_kline_history_rejects_duplicate_or_regressing_timestamps():
    validate = _load_base_market_guards()["_valid_kline_history"]
    first = _bar(1_700_000_300_000)
    duplicate = _bar(1_700_000_300_000)
    regressing = _bar(1_700_000_000_000)
    assert not validate([first, duplicate])
    assert not validate([first, regressing])
