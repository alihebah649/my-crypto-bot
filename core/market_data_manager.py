"""Persistent, rate-aware market-data cache primitives for Paper Trading.

This module deliberately contains no strategy or execution logic. It provides
one place to store market snapshots with per-dataset freshness, staggered
symbol groups, and a safe distinction between data that may be analyzed and
data that may be used for a new paper entry.
"""
from __future__ import annotations

import json
import math
import os
from copy import deepcopy
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


@dataclass(frozen=True)
class CachePolicy:
    """Freshness policy for one market-data dataset."""

    fresh_ttl_seconds: float
    stale_max_age_seconds: float

    def __post_init__(self) -> None:
        try:
            fresh = float(self.fresh_ttl_seconds)
            stale = float(self.stale_max_age_seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("cache freshness windows must be finite and positive") from exc
        if not math.isfinite(fresh) or fresh <= 0:
            raise ValueError("fresh_ttl_seconds must be finite and positive")
        if not math.isfinite(stale) or stale <= 0:
            raise ValueError("stale_max_age_seconds must be finite and positive")
        if stale < fresh:
            raise ValueError("stale_max_age_seconds must be >= fresh_ttl_seconds")
        object.__setattr__(self, "fresh_ttl_seconds", fresh)
        object.__setattr__(self, "stale_max_age_seconds", stale)


@dataclass(frozen=True)
class CacheSnapshot:
    """A stored payload plus its acquisition timestamp."""

    fetched_at: float
    payload: Any

    def __post_init__(self) -> None:
        try:
            fetched_at = float(self.fetched_at)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("cache fetched_at must be finite") from exc
        if not math.isfinite(fetched_at) or not _contains_only_finite_numbers(self.payload):
            raise ValueError("cache timestamp and payload must contain only finite numbers")
        object.__setattr__(self, "fetched_at", fetched_at)

    @property
    def age_seconds(self) -> float:
        age = time.time() - self.fetched_at
        if not math.isfinite(age):
            raise ValueError("cache age is not finite")
        return max(0.0, age)


def _contains_only_finite_numbers(value: Any) -> bool:
    """Validate JSON-shaped cache data without accepting NaN/Infinity/overflow."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            return False
    if isinstance(value, Mapping):
        return all(
            isinstance(key, (str, int, float, bool))
            and _contains_only_finite_numbers(key)
            and _contains_only_finite_numbers(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return all(_contains_only_finite_numbers(item) for item in value)
    return True


def _validated_now(now: float | None) -> float:
    try:
        current = float(time.time() if now is None else now)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("market-data clock must be finite") from exc
    if not math.isfinite(current):
        raise ValueError("market-data clock must be finite")
    return current


class PersistentMarketDataCache:
    """Small atomic JSON-backed cache intended for the Paper state directory."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._data: dict[str, dict[str, Any]] = {}
        self._persisted_data: dict[str, dict[str, Any]] = {}
        self._load()
        self._persisted_data = deepcopy(self._data)

    def _load(self) -> None:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                raw = json.load(handle)
            if not isinstance(raw, dict):
                self._data = {}
                return
            valid: dict[str, dict[str, Any]] = {}
            for key, row in raw.items():
                if not isinstance(row, dict) or "fetched_at" not in row:
                    continue
                try:
                    fetched_at = float(row["fetched_at"])
                except (TypeError, ValueError, OverflowError):
                    continue
                payload = row.get("payload")
                if math.isfinite(fetched_at) and _contains_only_finite_numbers(payload):
                    valid[str(key)] = {"fetched_at": fetched_at, "payload": payload}
            self._data = valid
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            self._data = {}

    def _save(self) -> None:
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(self._data, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        os.replace(temporary, self.path)
        self._persisted_data = deepcopy(self._data)

    def put(
        self,
        key: str,
        payload: Any,
        *,
        fetched_at: float | None = None,
        persist: bool = True,
    ) -> None:
        timestamp = _validated_now(fetched_at)
        if not _contains_only_finite_numbers(payload):
            raise ValueError("cache payload must contain only finite numbers")
        normalized_key = str(key)
        with self._lock:
            existed = normalized_key in self._data
            previous = self._data.get(normalized_key)
            self._data[normalized_key] = {
                "fetched_at": timestamp,
                "payload": deepcopy(payload),
            }
            if persist:
                try:
                    self._save()
                except Exception:
                    # Keep the in-memory view aligned with the last durable
                    # snapshot. A failed write must not expose an uncommitted
                    # cache value that disappears after process restart.
                    if existed:
                        self._data[normalized_key] = previous
                    else:
                        self._data.pop(normalized_key, None)
                    raise

    def flush(self) -> None:
        """Persist the current in-memory cache snapshot atomically."""
        with self._lock:
            try:
                self._save()
            except Exception:
                # Deferred puts are a batch. If the durable flush fails,
                # restore the last fully committed cache rather than leaving
                # an unpersisted batch visible only until the next restart.
                self._data = deepcopy(self._persisted_data)
                raise

    def get(self, key: str) -> CacheSnapshot | None:
        with self._lock:
            row = self._data.get(str(key))
            if not isinstance(row, dict) or "fetched_at" not in row:
                return None
            try:
                return CacheSnapshot(float(row["fetched_at"]), deepcopy(row.get("payload")))
            except (TypeError, ValueError):
                return None

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._data)


class MarketDataManager:
    """Coordinates cache reads and staggered REST refreshes.

    The manager never decides whether a trade is profitable or halal; it only
    answers whether a cached market snapshot is fresh enough for a purpose.
    """

    def __init__(
        self,
        cache: PersistentMarketDataCache,
        *,
        ticker_symbols: Iterable[str],
        ticker_batch_size: int = 11,
        ticker_group_interval_seconds: float = 65.0,
        kline_wave_count: int = 3,
        kline_wave_interval_seconds: float = 30.0,
        policies: Mapping[str, CachePolicy] | None = None,
    ):
        symbols = [str(symbol).upper() for symbol in ticker_symbols]
        if int(ticker_batch_size) <= 0:
            raise ValueError("ticker_batch_size must be positive")
        if not math.isfinite(float(ticker_group_interval_seconds)) or ticker_group_interval_seconds <= 0:
            raise ValueError("ticker_group_interval_seconds must be finite and positive")
        self.cache = cache
        self.symbols = symbols
        self.ticker_batch_size = int(ticker_batch_size)
        self.ticker_group_interval_seconds = float(ticker_group_interval_seconds)
        self.kline_wave_count = min(int(kline_wave_count), len(symbols)) if symbols else int(kline_wave_count)
        self.kline_wave_interval_seconds = float(kline_wave_interval_seconds)
        if self.kline_wave_count <= 0:
            raise ValueError("kline_wave_count must be positive")
        if not math.isfinite(self.kline_wave_interval_seconds) or self.kline_wave_interval_seconds <= 0:
            raise ValueError("kline_wave_interval_seconds must be finite and positive")
        self.policies = dict(policies or {
            "ticker": CachePolicy(fresh_ttl_seconds=75.0, stale_max_age_seconds=300.0),
            "5m": CachePolicy(fresh_ttl_seconds=310.0, stale_max_age_seconds=900.0),
            "15m": CachePolicy(fresh_ttl_seconds=910.0, stale_max_age_seconds=1800.0),
            "1h": CachePolicy(fresh_ttl_seconds=3610.0, stale_max_age_seconds=7200.0),
            "4h": CachePolicy(fresh_ttl_seconds=14410.0, stale_max_age_seconds=28800.0),
        })
        self._lock = threading.RLock()
        self._next_ticker_group = 0
        self._next_ticker_refresh_at = 0.0
        self._next_kline_wave = 0
        self._next_kline_wave_at = 0.0
        self._last_kline_wave: dict[str, Any] = {
            "wave_index": None,
            "symbols": [],
            "claimed_at": None,
            "next_wave_at": None,
        }

    def ticker_groups(self) -> list[list[str]]:
        """Return deterministic ticker groups (22 -> 11 + 11)."""
        return [
            self.symbols[start : start + self.ticker_batch_size]
            for start in range(0, len(self.symbols), self.ticker_batch_size)
        ]

    def kline_wave_groups(self) -> list[list[str]]:
        """Return deterministic round-robin symbol waves for staggered kline refreshes."""
        groups = [[] for _ in range(self.kline_wave_count)]
        for index, symbol in enumerate(self.symbols):
            groups[index % self.kline_wave_count].append(symbol)
        return [group for group in groups if group]

    def claim_kline_refresh_wave(self, *, now: float | None = None) -> dict[str, Any]:
        """Claim at most one kline refresh wave for the current scheduler slot.

        Only symbols in the claimed wave may make a network refresh for stale or
        missing klines during the current market cycle. Other symbols may still
        use bounded-stale cache data for analysis; entry freshness remains a
        separate safety gate.
        """
        current = _validated_now(now)
        with self._lock:
            if current < self._next_kline_wave_at:
                return dict(self._last_kline_wave, claimed=False)

            groups = self.kline_wave_groups()
            if not groups:
                result = {
                    "wave_index": None,
                    "symbols": [],
                    "claimed_at": current,
                    "next_wave_at": current + self.kline_wave_interval_seconds,
                    "claimed": False,
                }
                self._last_kline_wave = dict(result)
                return result

            wave_index = self._next_kline_wave % len(groups)
            symbols = list(groups[wave_index])
            next_wave_at = current + self.kline_wave_interval_seconds
            result = {
                "wave_index": wave_index,
                "symbols": symbols,
                "claimed_at": current,
                "next_wave_at": next_wave_at,
                "claimed": True,
            }
            self._next_kline_wave = (wave_index + 1) % len(groups)
            self._next_kline_wave_at = next_wave_at
            self._last_kline_wave = dict(result)
            return result

    def kline_wave_snapshot(self) -> dict[str, Any]:
        """Return scheduler state for runtime diagnostics."""
        with self._lock:
            result = dict(self._last_kline_wave)
            result["wave_count"] = self.kline_wave_count
            result["wave_interval_seconds"] = self.kline_wave_interval_seconds
            result["groups"] = self.kline_wave_groups()
            result["next_wave_at"] = self._next_kline_wave_at
            result["next_wave_in_seconds"] = max(0.0, self._next_kline_wave_at - time.time())
            return result

    def should_refresh(self, dataset: str, key: str, *, now: float | None = None) -> bool:
        policy = self.policies[dataset]
        snapshot = self.cache.get(key)
        if snapshot is None:
            return True
        current = _validated_now(now)
        if snapshot.fetched_at - current > 30.0:
            return True
        return current - snapshot.fetched_at >= policy.fresh_ttl_seconds

    def get_for_analysis(self, dataset: str, key: str, *, now: float | None = None) -> CacheSnapshot | None:
        """Return fresh or bounded-stale data for diagnostics/analysis."""
        policy = self.policies[dataset]
        snapshot = self.cache.get(key)
        if snapshot is None:
            return None
        current = _validated_now(now)
        if snapshot.fetched_at - current > 30.0:
            return None
        age = max(0.0, current - snapshot.fetched_at)
        if age <= policy.stale_max_age_seconds:
            return snapshot
        return None

    def entry_data_is_fresh(self, dataset: str, key: str, *, now: float | None = None) -> bool:
        """Return True only when data is inside its fresh TTL."""
        policy = self.policies[dataset]
        snapshot = self.cache.get(key)
        if snapshot is None:
            return False
        current = _validated_now(now)
        if snapshot.fetched_at - current > 30.0:
            return False
        return max(0.0, current - snapshot.fetched_at) < policy.fresh_ttl_seconds

    def refresh_ticker_group(
        self,
        fetch_batch: Callable[[list[str]], Mapping[str, Any]],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Fetch at most one ticker group and merge it into the persistent cache."""
        current = _validated_now(now)
        with self._lock:
            if current < self._next_ticker_refresh_at:
                return {}
            groups = self.ticker_groups()
            if not groups:
                return {}
            group = groups[self._next_ticker_group % len(groups)]
            fetched = dict(fetch_batch(group))
            for symbol in group:
                if symbol in fetched:
                    self.cache.put(f"ticker:{symbol}", fetched[symbol], fetched_at=current)
            self._next_ticker_group = (self._next_ticker_group + 1) % len(groups)
            self._next_ticker_refresh_at = current + self.ticker_group_interval_seconds
            return {symbol: fetched[symbol] for symbol in group if symbol in fetched}

    def merged_ticker_snapshot(self) -> dict[str, Any]:
        """Return all symbols whose ticker snapshot is still bounded-stale."""
        result: dict[str, Any] = {}
        for symbol in self.symbols:
            snapshot = self.get_for_analysis("ticker", f"ticker:{symbol}")
            if snapshot is not None:
                result[symbol] = snapshot.payload
        return result

    def freshness_report(self) -> dict[str, Any]:
        report: dict[str, Any] = {}
        now = time.time()
        for dataset, policy in self.policies.items():
            entries: list[dict[str, Any]] = []
            prefix = f"{dataset}:"
            for key in self.cache.keys():
                if key != dataset and not key.startswith(prefix):
                    continue
                snapshot = self.cache.get(key)
                if snapshot is None:
                    continue
                clock_skew = snapshot.fetched_at - now
                age = max(0.0, now - snapshot.fetched_at)
                future_timestamp = clock_skew > 30.0
                entries.append({
                    "key": key,
                    "age_seconds": round(age, 3),
                    "fresh": not future_timestamp and age < policy.fresh_ttl_seconds,
                    "analysis_available": not future_timestamp and age <= policy.stale_max_age_seconds,
                    "entry_safe": not future_timestamp and age < policy.fresh_ttl_seconds,
                    "future_timestamp": future_timestamp,
                })
            report[dataset] = {
                "fresh_ttl_seconds": policy.fresh_ttl_seconds,
                "stale_max_age_seconds": policy.stale_max_age_seconds,
                "entries": entries,
            }
        return report
