from __future__ import annotations

from pathlib import Path
import time

from core.market_data_manager import CachePolicy, MarketDataManager, PersistentMarketDataCache


def test_ticker_groups_split_into_eleven_and_eleven(tmp_path: Path):
    symbols = [f"S{i}USDT" for i in range(22)]
    manager = MarketDataManager(
        PersistentMarketDataCache(tmp_path / "market_cache.json"),
        ticker_symbols=symbols,
        ticker_batch_size=11,
        ticker_group_interval_seconds=30,
    )

    groups = manager.ticker_groups()

    assert [len(group) for group in groups] == [11, 11]
    assert groups[0] == symbols[:11]
    assert groups[1] == symbols[11:]


def test_only_one_ticker_group_refreshes_per_interval(tmp_path: Path):
    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")
    manager = MarketDataManager(
        cache,
        ticker_symbols=[f"S{i}USDT" for i in range(22)],
        ticker_batch_size=11,
        ticker_group_interval_seconds=30,
    )
    calls: list[list[str]] = []

    def fetch(batch: list[str]):
        calls.append(batch)
        return {symbol: {"lastPrice": "1"} for symbol in batch}

    assert manager.refresh_ticker_group(fetch, now=1000.0)
    assert manager.refresh_ticker_group(fetch, now=1000.0) == {}
    assert manager.refresh_ticker_group(fetch, now=1029.9) == {}
    assert manager.refresh_ticker_group(fetch, now=1030.0)

    assert len(calls) == 2
    assert calls[0] != calls[1]
    # The refresh scheduler is the concern of this test. The merged snapshot
    # uses wall-clock time and therefore correctly treats synthetic timestamps
    # such as 1000.0 as stale; verify the persisted payloads directly instead.
    assert all(cache.get(f"ticker:S{i}USDT") is not None for i in range(22))


def test_cache_survives_reload_and_stale_data_is_not_entry_safe(tmp_path: Path):
    path = tmp_path / "market_cache.json"
    cache = PersistentMarketDataCache(path)
    cache.put("ticker:BTCUSDT", {"lastPrice": "100"}, fetched_at=1000.0)
    cache.put("1h:BTCUSDT", [{"close": 100}], fetched_at=1000.0)

    reloaded = PersistentMarketDataCache(path)
    manager = MarketDataManager(
        reloaded,
        ticker_symbols=["BTCUSDT"],
        policies={
            "ticker": CachePolicy(fresh_ttl_seconds=75.0, stale_max_age_seconds=300.0),
            "1h": CachePolicy(fresh_ttl_seconds=3610.0, stale_max_age_seconds=7200.0),
        },
    )

    assert reloaded.get("ticker:BTCUSDT").payload["lastPrice"] == "100"
    assert manager.get_for_analysis("ticker", "ticker:BTCUSDT", now=1250.0) is not None
    assert not manager.entry_data_is_fresh("ticker", "ticker:BTCUSDT", now=1250.0)
    assert manager.entry_data_is_fresh("ticker", "ticker:BTCUSDT", now=1050.0)
    assert manager.entry_data_is_fresh("1h", "1h:BTCUSDT", now=1500.0)


def test_cache_deferred_persistence_flushes_on_demand(tmp_path: Path):
    path = tmp_path / "market_cache.json"
    cache = PersistentMarketDataCache(path)

    cache.put("5m:BTCUSDT:60", [{"close": 100}], fetched_at=1000.0, persist=False)

    assert not path.exists()
    assert cache.get("5m:BTCUSDT:60").payload[0]["close"] == 100

    cache.flush()

    assert path.exists()
    reloaded = PersistentMarketDataCache(path)
    assert reloaded.get("5m:BTCUSDT:60").payload[0]["close"] == 100

def test_cache_rejects_non_finite_timestamps_and_payloads(tmp_path: Path):
    import pytest

    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")
    with pytest.raises(ValueError, match="finite"):
        cache.put("ticker:BAD", {"lastPrice": 100.0}, fetched_at=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        cache.put("ticker:BAD", {"nested": [{"lastPrice": float("inf")}]}, fetched_at=1000.0)
    assert cache.get("ticker:BAD") is None


def test_cache_load_skips_bad_rows_without_discarding_valid_rows(tmp_path: Path):
    import json

    path = tmp_path / "market_cache.json"
    path.write_text(json.dumps({
        "ticker:GOOD": {"fetched_at": 1000.0, "payload": {"lastPrice": 100.0}},
        "ticker:NAN_TIME": {"fetched_at": float("nan"), "payload": {"lastPrice": 100.0}},
        "ticker:INF_VALUE": {"fetched_at": 1000.0, "payload": {"lastPrice": float("inf")}},
    }), encoding="utf-8")

    cache = PersistentMarketDataCache(path)
    assert cache.get("ticker:GOOD") is not None
    assert cache.get("ticker:NAN_TIME") is None
    assert cache.get("ticker:INF_VALUE") is None
    assert cache.keys() == ["ticker:GOOD"]


def test_market_data_freshness_rejects_non_finite_clock(tmp_path: Path):
    import pytest

    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")
    cache.put("ticker:BTCUSDT", {"lastPrice": 100.0}, fetched_at=1000.0)
    manager = MarketDataManager(
        cache,
        ticker_symbols=["BTCUSDT"],
        policies={"ticker": CachePolicy(75.0, 300.0)},
    )

    with pytest.raises(ValueError, match="finite"):
        manager.entry_data_is_fresh("ticker", "ticker:BTCUSDT", now=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        manager.get_for_analysis("ticker", "ticker:BTCUSDT", now=float("inf"))


def test_cache_policy_rejects_non_finite_or_inverted_windows():
    import pytest

    with pytest.raises(ValueError, match="finite"):
        CachePolicy(float("inf"), 300.0)
    with pytest.raises(ValueError, match=">="):
        CachePolicy(300.0, 75.0)


def test_cache_policy_normalizes_numeric_strings_and_rejects_overflow():
    import pytest

    policy = CachePolicy("75", "300")
    assert policy.fresh_ttl_seconds == 75.0
    assert policy.stale_max_age_seconds == 300.0
    with pytest.raises(ValueError, match="finite"):
        CachePolicy(10**1000, 20.0)


def test_cache_payload_isolated_from_mutation_by_caller(tmp_path: Path):
    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")
    payload = {"lastPrice": 100.0, "nested": [{"close": 99.0}]}
    cache.put("ticker:BTCUSDT", payload, fetched_at=1000.0, persist=False)

    payload["lastPrice"] = float("nan")
    payload["nested"][0]["close"] = float("inf")
    first_read = cache.get("ticker:BTCUSDT")
    assert first_read is not None
    assert first_read.payload == {"lastPrice": 100.0, "nested": [{"close": 99.0}]}

    first_read.payload["lastPrice"] = float("nan")
    second_read = cache.get("ticker:BTCUSDT")
    assert second_read is not None
    assert second_read.payload["lastPrice"] == 100.0


def test_future_dated_cache_is_not_analysis_or_entry_safe(tmp_path: Path):
    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")
    now = time.time()
    fetched_at = now + 100.0
    cache.put("ticker:BTCUSDT", {"lastPrice": 100.0}, fetched_at=fetched_at)
    manager = MarketDataManager(
        cache,
        ticker_symbols=["BTCUSDT"],
        policies={"ticker": CachePolicy(75.0, 300.0)},
    )

    assert manager.get_for_analysis("ticker", "ticker:BTCUSDT", now=now) is None
    assert manager.entry_data_is_fresh("ticker", "ticker:BTCUSDT", now=now) is False
    assert manager.should_refresh("ticker", "ticker:BTCUSDT", now=now) is True
    report = manager.freshness_report()["ticker"]["entries"][0]
    assert report["future_timestamp"] is True
    assert report["analysis_available"] is False
    assert report["entry_safe"] is False

def test_cache_put_rolls_back_memory_when_persistence_fails(monkeypatch, tmp_path):
    import pytest

    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")
    cache.put(
        "ticker:BTCUSDT",
        {"lastPrice": 100.0},
        fetched_at=1000.0,
        persist=False,
    )

    def fail_save():
        raise OSError("simulated cache disk failure")

    monkeypatch.setattr(cache, "_save", fail_save)
    with pytest.raises(OSError, match="cache disk failure"):
        cache.put(
            "ticker:BTCUSDT",
            {"lastPrice": 110.0},
            fetched_at=1100.0,
            persist=True,
        )

    restored = cache.get("ticker:BTCUSDT")
    assert restored is not None
    assert restored.fetched_at == 1000.0
    assert restored.payload == {"lastPrice": 100.0}


def test_cache_put_removes_uncommitted_key_when_persistence_fails(monkeypatch, tmp_path):
    import pytest

    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")

    def fail_save():
        raise OSError("simulated cache disk failure")

    monkeypatch.setattr(cache, "_save", fail_save)
    with pytest.raises(OSError, match="cache disk failure"):
        cache.put(
            "ticker:NEW",
            {"lastPrice": 110.0},
            fetched_at=1100.0,
            persist=True,
        )

    assert cache.get("ticker:NEW") is None

def test_cache_flush_rolls_back_all_deferred_updates_when_persistence_fails(
    monkeypatch, tmp_path
):
    import pytest

    cache = PersistentMarketDataCache(tmp_path / "market_cache.json")
    cache.put(
        "ticker:BTCUSDT",
        {"lastPrice": 100.0},
        fetched_at=1000.0,
    )
    cache.put(
        "ticker:BTCUSDT",
        {"lastPrice": 110.0},
        fetched_at=1100.0,
        persist=False,
    )
    cache.put(
        "ticker:ETHUSDT",
        {"lastPrice": 200.0},
        fetched_at=1100.0,
        persist=False,
    )

    def fail_save():
        raise OSError("simulated cache flush failure")

    monkeypatch.setattr(cache, "_save", fail_save)
    with pytest.raises(OSError, match="cache flush failure"):
        cache.flush()

    btc = cache.get("ticker:BTCUSDT")
    assert btc is not None
    assert btc.fetched_at == 1000.0
    assert btc.payload == {"lastPrice": 100.0}
    assert cache.get("ticker:ETHUSDT") is None


def test_cache_successful_flush_commits_deferred_batch(tmp_path):
    path = tmp_path / "market_cache.json"
    cache = PersistentMarketDataCache(path)
    cache.put(
        "ticker:BTCUSDT",
        {"lastPrice": 100.0},
        fetched_at=1000.0,
        persist=False,
    )

    cache.flush()

    restored = PersistentMarketDataCache(path)
    assert restored.get("ticker:BTCUSDT").payload == {"lastPrice": 100.0}

