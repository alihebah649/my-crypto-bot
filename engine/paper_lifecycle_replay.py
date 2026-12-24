"""Deterministic market-data and fill primitives for offline Paper lifecycle replay.

This module is research-only. It does not import or start a trading service, connect
to an exchange/database, or change the production Paper execution adapter.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import math
import threading
import time
from typing import Any, Iterable, Iterator, Mapping, Sequence


class ReplayDataError(ValueError):
    """Raised when historical candle input is incomplete or inconsistent."""


def _finite(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ReplayDataError(f"{field} must be numeric, not boolean")
    try:
        normalized = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReplayDataError(f"{field} must be finite numeric data") from exc
    if not math.isfinite(normalized):
        raise ReplayDataError(f"{field} must be finite numeric data")
    return normalized


def _timestamp(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ReplayDataError(f"{field} must be an integer millisecond timestamp")
    try:
        normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReplayDataError(f"{field} must be an integer millisecond timestamp") from exc
    if normalized <= 0 or str(normalized) != str(value).strip():
        # Accept integer values and integer-form strings only. Do not silently
        # truncate fractional milliseconds or accept NaN/Infinity.
        if not isinstance(value, int) or normalized <= 0:
            raise ReplayDataError(f"{field} must be a positive integer millisecond timestamp")
    return normalized


@dataclass(frozen=True, slots=True)
class ReplayCandle:
    symbol: str
    timeframe: str
    open_time_ms: int
    close_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    is_closed: bool

    @classmethod
    def from_mapping(
        cls,
        symbol: str,
        timeframe: str,
        row: Mapping[str, Any],
    ) -> "ReplayCandle":
        if not isinstance(row, Mapping):
            raise ReplayDataError("candle row must be a mapping")
        normalized_symbol = str(symbol or "").strip().upper()
        normalized_timeframe = str(timeframe or "").strip().lower()
        if not normalized_symbol or not normalized_timeframe:
            raise ReplayDataError("symbol and timeframe must not be empty")
        if row.get("is_closed") is not True:
            raise ReplayDataError("historical replay accepts only explicitly closed candles")

        open_time = _timestamp(row.get("open_time"), "open_time")
        close_time = _timestamp(row.get("close_time"), "close_time")
        opening = _finite(row.get("open"), "open")
        high = _finite(row.get("high"), "high")
        low = _finite(row.get("low"), "low")
        close = _finite(row.get("close"), "close")
        volume = _finite(row.get("volume"), "volume")
        if close_time <= open_time:
            raise ReplayDataError("close_time must be greater than open_time")
        if min(opening, high, low, close) <= 0:
            raise ReplayDataError("OHLC prices must be positive")
        if volume < 0:
            raise ReplayDataError("volume must be non-negative")
        if high < max(opening, low, close) or low > min(opening, high, close):
            raise ReplayDataError("OHLC range is inconsistent")
        return cls(
            symbol=normalized_symbol,
            timeframe=normalized_timeframe,
            open_time_ms=open_time,
            close_time_ms=close_time,
            open=opening,
            high=high,
            low=low,
            close=close,
            volume=volume,
            is_closed=True,
        )


def validate_candle_series(candles: Sequence[ReplayCandle]) -> tuple[ReplayCandle, ...]:
    """Validate chronological, non-overlapping candles while allowing data gaps."""
    rows = tuple(candles)
    prior: ReplayCandle | None = None
    for candle in rows:
        if not isinstance(candle, ReplayCandle):
            raise ReplayDataError("candle series must contain ReplayCandle objects")
        if prior is not None:
            if candle.symbol != prior.symbol or candle.timeframe != prior.timeframe:
                raise ReplayDataError("one series cannot mix symbols or timeframes")
            if candle.open_time_ms <= prior.open_time_ms:
                raise ReplayDataError("candle open times must be strictly increasing")
            if candle.open_time_ms <= prior.close_time_ms:
                raise ReplayDataError("candle ranges must not overlap")
        prior = candle
    return rows


class HistoricalCandleBook:
    """Read-only candle index with an explicit no-lookahead as-of operation."""

    def __init__(
        self,
        data: Mapping[str, Mapping[str, Iterable[Mapping[str, Any] | ReplayCandle]]],
    ) -> None:
        if not isinstance(data, Mapping):
            raise ReplayDataError("historical data must be keyed by symbol and timeframe")
        prepared: dict[tuple[str, str], tuple[ReplayCandle, ...]] = {}
        for raw_symbol, by_timeframe in data.items():
            symbol = str(raw_symbol or "").strip().upper()
            if not symbol or not isinstance(by_timeframe, Mapping):
                raise ReplayDataError("each symbol must contain a timeframe mapping")
            for raw_timeframe, raw_rows in by_timeframe.items():
                timeframe = str(raw_timeframe or "").strip().lower()
                if not timeframe:
                    raise ReplayDataError("timeframe must not be empty")
                key = (symbol, timeframe)
                if key in prepared:
                    raise ReplayDataError(
                        f"duplicate normalized symbol/timeframe bucket: {symbol} {timeframe}"
                    )
                try:
                    rows_iterator = iter(raw_rows)
                except TypeError as exc:
                    raise ReplayDataError(
                        f"candle rows must be iterable for {symbol} {timeframe}"
                    ) from exc
                converted = []
                for row in rows_iterator:
                    if isinstance(row, ReplayCandle):
                        if row.symbol != symbol or row.timeframe != timeframe:
                            raise ReplayDataError("candle identity does not match its data bucket")
                        converted.append(row)
                    else:
                        converted.append(ReplayCandle.from_mapping(symbol, timeframe, row))
                prepared[(symbol, timeframe)] = validate_candle_series(converted)
        self._data = prepared

    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted({symbol for symbol, _timeframe in self._data}))

    def timeframes(self, symbol: str) -> tuple[str, ...]:
        normalized = str(symbol or "").strip().upper()
        return tuple(sorted(timeframe for item_symbol, timeframe in self._data if item_symbol == normalized))

    def get(self, symbol: str, timeframe: str) -> tuple[ReplayCandle, ...]:
        key = (str(symbol or "").strip().upper(), str(timeframe or "").strip().lower())
        return self._data.get(key, ())

    def as_of(
        self,
        symbol: str,
        timeframe: str,
        decision_time_ms: int,
    ) -> tuple[ReplayCandle, ...]:
        """Return bars closed strictly before the decision timestamp."""
        cutoff = _timestamp(decision_time_ms, "decision_time_ms")
        return tuple(
            candle for candle in self.get(symbol, timeframe)
            if candle.is_closed and candle.close_time_ms < cutoff
        )


@dataclass(frozen=True, slots=True)
class ReplayFill:
    side: str
    reference_price: float
    fill_price: float
    fee: float
    spread_percent: float
    slippage_percent: float


@dataclass(frozen=True, slots=True)
class ReplayExecutionModel:
    """Transparent quote-currency fee, half-spread and adverse-slippage model."""

    fee_rate: float = 0.001
    slippage_rate: float = 0.0005

    def __post_init__(self) -> None:
        fee = _finite(self.fee_rate, "fee_rate")
        slippage = _finite(self.slippage_rate, "slippage_rate")
        if not 0 <= fee < 1 or not 0 <= slippage < 1:
            raise ValueError("fee_rate and slippage_rate must be in [0, 1)")
        object.__setattr__(self, "fee_rate", fee)
        object.__setattr__(self, "slippage_rate", slippage)

    def fill(
        self,
        *,
        side: str,
        quantity: float,
        reference_price: float,
        spread_percent: float = 0.0,
    ) -> ReplayFill:
        normalized_side = str(side or "").strip().upper()
        if normalized_side not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL")
        qty = _finite(quantity, "quantity")
        reference = _finite(reference_price, "reference_price")
        spread = _finite(spread_percent, "spread_percent")
        if qty <= 0 or reference <= 0 or spread < 0 or spread >= 200:
            raise ValueError("quantity, reference price or spread is outside its valid range")
        adverse_rate = self.slippage_rate + spread / 200.0
        if adverse_rate >= 1:
            raise ValueError("combined half-spread and slippage must be below 100%")
        fill_price = reference * (1.0 + adverse_rate if normalized_side == "BUY" else 1.0 - adverse_rate)
        fee = qty * fill_price * self.fee_rate
        if not all(math.isfinite(value) and value > 0 for value in (fill_price,)) or not math.isfinite(fee):
            raise ValueError("replay fill calculation overflowed")
        return ReplayFill(
            side=normalized_side,
            reference_price=reference,
            fill_price=fill_price,
            fee=fee,
            spread_percent=spread,
            slippage_percent=self.slippage_rate * 100.0,
        )


@dataclass(frozen=True, slots=True)
class LongExitTrigger:
    reason: str
    reference_price: float
    gap_through_stop: bool
    intrabar_ambiguity: bool


def resolve_long_exit(
    candle: ReplayCandle,
    *,
    stop_price: float,
    take_profit_price: float | None = None,
    trailing_stop_price: float | None = None,
) -> LongExitTrigger | None:
    """Resolve a LONG exit conservatively from OHLC.

    A gap below a stop fills from the candle open, not the stale stop level.
    If both stop and target are touched in one candle, stop wins because OHLC
    cannot reveal the true intrabar path. A target gap is filled at the target
    level (no optimistic price improvement).
    """
    if not isinstance(candle, ReplayCandle):
        raise TypeError("candle must be a ReplayCandle")
    stop = _finite(stop_price, "stop_price")
    target = None if take_profit_price is None else _finite(take_profit_price, "take_profit_price")
    trailing = None if trailing_stop_price is None else _finite(trailing_stop_price, "trailing_stop_price")
    if stop <= 0 or (target is not None and target <= 0) or (trailing is not None and trailing <= 0):
        raise ValueError("exit levels must be positive")
    stop_levels = [(stop, "STOP_LOSS")]
    if trailing is not None:
        stop_levels.append((trailing, "TRAILING_STOP"))
    effective_stop, stop_reason = max(stop_levels, key=lambda item: item[0])
    if target is not None and target <= effective_stop:
        raise ValueError("take-profit level must be above the effective long stop")

    if candle.open <= effective_stop:
        return LongExitTrigger(stop_reason, candle.open, True, False)
    if target is not None and candle.open >= target:
        return LongExitTrigger("TAKE_PROFIT", target, False, False)

    stop_touched = candle.low <= effective_stop
    target_touched = target is not None and candle.high >= target
    if stop_touched and target_touched:
        return LongExitTrigger(stop_reason, effective_stop, False, True)
    if stop_touched:
        return LongExitTrigger(stop_reason, effective_stop, False, False)
    if target_touched and target is not None:
        return LongExitTrigger("TAKE_PROFIT", target, False, False)
    return None


class ReplayClock:
    """Single-threaded virtual clock for isolated offline replay processes.

    The Trade Manager uses time.time() for position age, recovery windows and
    lifecycle timestamps. This context manager temporarily virtualizes it.
    Do not activate it inside a running service or a multithreaded application.
    """

    def __init__(self, epoch_seconds: float = 1.0) -> None:
        self._seconds = _finite(epoch_seconds, "epoch_seconds")
        if self._seconds <= 0:
            raise ValueError("epoch_seconds must be positive")
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    def now(self) -> float:
        return self._seconds

    def advance_to(self, epoch_seconds: float) -> float:
        next_value = _finite(epoch_seconds, "epoch_seconds")
        if next_value < self._seconds:
            raise ValueError("ReplayClock cannot move backwards")
        self._seconds = next_value
        return self._seconds

    def advance_to_ms(self, timestamp_ms: int) -> float:
        return self.advance_to(_timestamp(timestamp_ms, "timestamp_ms") / 1000.0)

    @contextmanager
    def activate(self, epoch_seconds: float | None = None) -> Iterator["ReplayClock"]:
        if self._active:
            raise RuntimeError("ReplayClock cannot be activated recursively")
        if epoch_seconds is not None:
            value = _finite(epoch_seconds, "epoch_seconds")
            if value <= 0:
                raise ValueError("epoch_seconds must be positive")
            self._seconds = value
        acquired = _REPLAY_CLOCK_LOCK.acquire(blocking=False)
        if not acquired:
            raise RuntimeError("another ReplayClock is active in this process")
        original = time.time
        self._active = True
        try:
            time.time = self.now
            yield self
        finally:
            time.time = original
            self._active = False
            _REPLAY_CLOCK_LOCK.release()


_REPLAY_CLOCK_LOCK = threading.Lock()
