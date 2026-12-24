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

class HistoricalCandleView:
    """Callback-safe view that returns only bars closed before its decision time."""

    def __init__(self, book: HistoricalCandleBook, decision_time_ms: int) -> None:
        self._book = book
        self.decision_time_ms = _timestamp(decision_time_ms, "decision_time_ms")

    def symbols(self) -> tuple[str, ...]:
        return self._book.symbols()

    def timeframes(self, symbol: str) -> tuple[str, ...]:
        return self._book.timeframes(symbol)

    def get(self, symbol: str, timeframe: str) -> tuple[ReplayCandle, ...]:
        return self._book.as_of(symbol, timeframe, self.decision_time_ms)


@dataclass(frozen=True, slots=True)
class ReplayMarketConditions:
    """Point-in-time quote/risk context; volume is quote-currency turnover."""

    atr: float = 0.0
    quote_volume_usdt: float = 0.0
    spread_percent: float = 0.0
    ema100: float = 0.0
    volatility: float = 0.0

    def __post_init__(self) -> None:
        for field_name in (
            "atr", "quote_volume_usdt", "spread_percent", "ema100", "volatility"
        ):
            value = _finite(getattr(self, field_name), field_name)
            if value < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, value)
        if self.spread_percent >= 200:
            raise ValueError("spread_percent must be below 200")


@dataclass(frozen=True, slots=True)
class ReplayDecisionSnapshot:
    """Point-in-time ticker / feed evidence used to reconstruct a scan decision."""

    symbol: str
    decision_time_ms: int
    snapshot_captured_at_ms: int
    price: float
    bid: float
    ask: float
    quote_volume_usdt: float
    spread_percent: float
    market_data_source: str
    feed_received_at_ms: Mapping[str, int] | None = None
    market_breadth_snapshot: Mapping[str, Any] | None = None
    market_data_alignment: Mapping[str, Any] | None = None
    reference_position_id: str | None = None

    def __post_init__(self) -> None:
        symbol = str(self.symbol or "").strip().upper()
        if not symbol:
            raise ReplayDataError("decision snapshot symbol must not be empty")
        decision = _timestamp(self.decision_time_ms, "decision_time_ms")
        captured = _timestamp(
            self.snapshot_captured_at_ms,
            "snapshot_captured_at_ms",
        )
        if captured > decision:
            raise ReplayDataError(
                "decision snapshot cannot be captured after decision_time_ms"
            )
        numeric = {
            "price": _finite(self.price, "decision_snapshot.price"),
            "bid": _finite(self.bid, "decision_snapshot.bid"),
            "ask": _finite(self.ask, "decision_snapshot.ask"),
            "quote_volume_usdt": _finite(
                self.quote_volume_usdt, "decision_snapshot.quote_volume_usdt"
            ),
            "spread_percent": _finite(
                self.spread_percent, "decision_snapshot.spread_percent"
            ),
        }
        if (
            numeric["price"] <= 0
            or numeric["bid"] <= 0
            or numeric["ask"] <= 0
            or numeric["bid"] > numeric["ask"]
            or numeric["quote_volume_usdt"] < 0
            or numeric["spread_percent"] < 0
            or numeric["spread_percent"] >= 200
        ):
            raise ReplayDataError("decision snapshot quote fields are outside their valid ranges")
        source = str(self.market_data_source or "").strip().upper()
        if source not in {"BINANCE", "BYBIT", "OKX"}:
            raise ReplayDataError("decision snapshot requires BINANCE, BYBIT or OKX source")
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "decision_time_ms", decision)
        object.__setattr__(self, "snapshot_captured_at_ms", captured)
        for field_name, value in numeric.items():
            object.__setattr__(self, field_name, value)
        object.__setattr__(self, "market_data_source", source)

        if self.feed_received_at_ms is not None:
            if not isinstance(self.feed_received_at_ms, Mapping):
                raise ReplayDataError("feed_received_at_ms must be a mapping")
            receipts: dict[str, int] = {}
            for raw_name, raw_time in self.feed_received_at_ms.items():
                name = str(raw_name or "").strip().lower()
                if not name:
                    raise ReplayDataError("feed receipt name must not be empty")
                received = _timestamp(raw_time, f"feed receipt {name}")
                if received > decision:
                    raise ReplayDataError(
                        f"feed receipt {name} cannot be after decision_time_ms"
                    )
                receipts[name] = received
            object.__setattr__(self, "feed_received_at_ms", receipts)

        if self.market_breadth_snapshot is not None and not isinstance(
            self.market_breadth_snapshot, Mapping
        ):
            raise ReplayDataError("market_breadth_snapshot must be a mapping")
        if self.market_data_alignment is not None and not isinstance(
            self.market_data_alignment, Mapping
        ):
            raise ReplayDataError("market_data_alignment must be a mapping")
        if self.reference_position_id is not None:
            reference = str(self.reference_position_id).strip()
            if not reference:
                raise ReplayDataError("reference_position_id must not be empty when supplied")
            object.__setattr__(self, "reference_position_id", reference)


@dataclass(frozen=True, slots=True)
class ReplayEntryIntent:
    """Candidate decision plus a later, explicit next-bar execution timestamp."""

    decision_time_ms: int
    execution_time_ms: int
    symbol: str
    trade_mode: str
    score: float
    stop_loss: float
    decision_snapshot_captured_at_ms: int
    market: ReplayMarketConditions
    strategy_snapshot: Mapping[str, Any] | None = None
    decision_feed_received_at_ms: Mapping[str, int] | None = None
    market_breadth_snapshot: Mapping[str, Any] | None = None
    reference_position_id: str | None = None

    def __post_init__(self) -> None:
        decision = _timestamp(self.decision_time_ms, "decision_time_ms")
        execution = _timestamp(self.execution_time_ms, "execution_time_ms")
        captured = _timestamp(
            self.decision_snapshot_captured_at_ms,
            "decision_snapshot_captured_at_ms",
        )
        if captured > decision:
            raise ReplayDataError(
                "decision snapshot cannot be captured after decision_time_ms"
            )
        receipt_times = self.decision_feed_received_at_ms
        if receipt_times is not None:
            if not isinstance(receipt_times, Mapping):
                raise ReplayDataError("decision_feed_received_at_ms must be a mapping")
            normalized_receipts: dict[str, int] = {}
            for raw_name, raw_timestamp in receipt_times.items():
                name = str(raw_name or "").strip().lower()
                if not name:
                    raise ReplayDataError("decision feed receipt names must not be empty")
                received_at = _timestamp(raw_timestamp, f"feed receipt {name}")
                if received_at > decision:
                    raise ReplayDataError(
                        f"decision feed receipt {name} cannot be after decision_time_ms"
                    )
                normalized_receipts[name] = received_at
            object.__setattr__(self, "decision_feed_received_at_ms", normalized_receipts)
        breadth_snapshot = self.market_breadth_snapshot
        if breadth_snapshot is not None:
            if not isinstance(breadth_snapshot, Mapping):
                raise ReplayDataError("market_breadth_snapshot must be a mapping")
            breadth_capture = _timestamp(
                breadth_snapshot.get("captured_at_ms"),
                "market_breadth_snapshot.captured_at_ms",
            )
            if breadth_capture > decision:
                raise ReplayDataError(
                    "market breadth snapshot cannot be captured after decision_time_ms"
                )
            if not isinstance(breadth_snapshot.get("strategies"), Mapping):
                raise ReplayDataError("market breadth snapshot requires a strategies mapping")
            if not isinstance(breadth_snapshot.get("expected_symbols"), (list, tuple)):
                raise ReplayDataError("market breadth snapshot requires expected_symbols")
        if execution <= decision:
            raise ReplayDataError("execution_time_ms must be later than decision_time_ms")
        reference_position_id = (
            str(self.reference_position_id or "").strip()
            if self.reference_position_id is not None else None
        )
        if reference_position_id == "":
            raise ReplayDataError("reference_position_id must not be empty when supplied")
        object.__setattr__(self, "reference_position_id", reference_position_id)
        symbol = str(self.symbol or "").strip().upper()
        mode = str(self.trade_mode or "").strip().upper()
        if not symbol or mode not in {"SCALP", "SWING"}:
            raise ReplayDataError("entry intent requires a symbol and SCALP or SWING mode")
        score = _finite(self.score, "score")
        stop = _finite(self.stop_loss, "stop_loss")
        if score < 0 or stop <= 0:
            raise ReplayDataError("score must be non-negative and stop_loss must be positive")
        if not isinstance(self.market, ReplayMarketConditions):
            raise ReplayDataError("entry intent requires point-in-time ReplayMarketConditions")
        if self.strategy_snapshot is not None and not isinstance(self.strategy_snapshot, Mapping):
            raise ReplayDataError("strategy_snapshot must be a mapping when supplied")
        object.__setattr__(self, "decision_time_ms", decision)
        object.__setattr__(self, "execution_time_ms", execution)
        object.__setattr__(self, "decision_snapshot_captured_at_ms", captured)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "trade_mode", mode)
        object.__setattr__(self, "score", score)
        object.__setattr__(self, "stop_loss", stop)




def generate_replay_entry_intents(
    book: HistoricalCandleBook,
    *,
    venue: str,
    decision_snapshots: Sequence[ReplayDecisionSnapshot],
    execution_market_conditions: Mapping[tuple[str, int], ReplayMarketConditions],
    minimum_history: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Scan point-in-time decisions and build next-bar Paper replay intents.

    The generator performs no execution and no database/network I/O. Each
    decision snapshot is paired only with candles already closed before its
    decision timestamp. An intent is emitted only for a BUY lane selected by
    the existing strategy. A later next-5m-open market context is required
    separately for Part-6/execution.
    """
    from dual_mode_strategy import score_symbol

    normalized_venue = str(venue or "").strip().upper()
    if normalized_venue not in {"MAIN", "BINANCE", "BYBIT", "OKX"}:
        raise ReplayDataError("venue must be MAIN, BINANCE, BYBIT or OKX")
    expected_source = "BINANCE" if normalized_venue in {"MAIN", "BINANCE"} else normalized_venue
    if not isinstance(book, HistoricalCandleBook):
        raise TypeError("book must be a HistoricalCandleBook")
    if not isinstance(decision_snapshots, Sequence):
        raise TypeError("decision_snapshots must be a sequence")
    if not isinstance(execution_market_conditions, Mapping):
        raise TypeError("execution_market_conditions must be a mapping")

    default_5m_history = 4 if normalized_venue in {"MAIN", "BINANCE"} else 20
    required = dict(
        minimum_history
        if minimum_history is not None
        else {"5m": default_5m_history, "15m": 100, "1h": 30, "4h": 30}
    )
    if set(required) != {"5m", "15m", "1h", "4h"}:
        raise ReplayDataError("minimum_history must specify 5m, 15m, 1h and 4h")
    for timeframe, amount in required.items():
        if isinstance(amount, bool) or int(amount) < 1:
            raise ReplayDataError(f"minimum history for {timeframe} must be positive")
        required[timeframe] = int(amount)

    ordered = sorted(
        decision_snapshots,
        key=lambda snap: (
            getattr(snap, "decision_time_ms", 0),
            str(getattr(snap, "symbol", "")).upper(),
        ),
    )
    if any(not isinstance(snap, ReplayDecisionSnapshot) for snap in ordered):
        raise TypeError("all decision_snapshots must be ReplayDecisionSnapshot instances")
    identities = [(snap.symbol, snap.decision_time_ms) for snap in ordered]
    if len(identities) != len(set(identities)):
        raise ReplayDataError("duplicate symbol/decision-time snapshot identity")

    counts: dict[str, int] = {
        "snapshots_seen": len(ordered),
        "source_mismatch": 0,
        "insufficient_history": 0,
        "strategy_errors": 0,
        "invalid_strategy_result": 0,
        "no_buy_signal": 0,
        "invalid_lane_score": 0,
        "invalid_atr_or_stop": 0,
        "no_next_5m_bar": 0,
        "execution_market_context_missing": 0,
        "intents_created": 0,
    }
    intents: list[ReplayEntryIntent] = []
    for snapshot in ordered:
        if snapshot.market_data_source != expected_source:
            counts["source_mismatch"] += 1
            continue
        view = HistoricalCandleView(book, snapshot.decision_time_ms)
        # Keep the production strategy's timeframe ordering explicit.
        candles = {
            timeframe: [
                {
                    "open_time": candle.open_time_ms,
                    "close_time": candle.close_time_ms,
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                    "volume": candle.volume,
                    "is_closed": True,
                }
                for candle in view.get(snapshot.symbol, timeframe)
            ]
            for timeframe in ("5m", "15m", "1h", "4h")
        }
        if any(len(candles[timeframe]) < required[timeframe] for timeframe in required):
            counts["insufficient_history"] += 1
            continue

        ticker = {
            "lastPrice": snapshot.price,
            "bidPrice": snapshot.bid,
            "askPrice": snapshot.ask,
            "quoteVolume": snapshot.quote_volume_usdt,
            "volume": snapshot.quote_volume_usdt,
            "market_data_source": snapshot.market_data_source,
        }
        try:
            score = score_symbol(
                snapshot.symbol,
                ticker,
                candles["15m"],
                candles["5m"],
                candles["1h"],
                candles["4h"],
                captured_at=snapshot.decision_time_ms / 1000.0,
            )
        except Exception:
            counts["strategy_errors"] += 1
            continue
        if not isinstance(score, dict):
            counts["invalid_strategy_result"] += 1
            continue

        score = dict(score)
        score["market_data_source"] = snapshot.market_data_source
        score["market_data_alignment"] = (
            dict(snapshot.market_data_alignment)
            if snapshot.market_data_alignment is not None else None
        )
        score["price"] = snapshot.price
        score["decision_spread_percent"] = snapshot.spread_percent
        score["snapshot_captured_at_ms"] = snapshot.snapshot_captured_at_ms

        scalp_buy = str(score.get("scalp_signal") or "").upper() == "BUY"
        swing_buy = str(score.get("swing_signal") or "").upper() == "BUY"
        if not scalp_buy and not swing_buy:
            counts["no_buy_signal"] += 1
            continue
        if scalp_buy and swing_buy:
            selected = str(score.get("trade_mode") or "").upper()
            if selected not in {"SCALP", "SWING"}:
                scalp_score = _finite(score.get("scalp_score"), "scalp_score")
                swing_score = _finite(score.get("swing_score"), "swing_score")
                if scalp_score is None or swing_score is None:
                    counts["invalid_lane_score"] += 1
                    continue
                selected = "SCALP" if scalp_score >= swing_score else "SWING"
        else:
            selected = "SCALP" if scalp_buy else "SWING"
        lane_score = _finite(
            score.get("scalp_score") if selected == "SCALP" else score.get("swing_score"),
            f"{selected.lower()}_score",
        )
        if lane_score is None:
            counts["invalid_lane_score"] += 1
            continue

        atr = _finite(score.get("atr"), "atr")
        if atr is None or atr <= 0:
            counts["invalid_atr_or_stop"] += 1
            continue
        stop_loss = snapshot.price - 2.0 * atr
        if stop_loss <= 0 or stop_loss >= snapshot.price:
            counts["invalid_atr_or_stop"] += 1
            continue

        next_bar = next(
            (
                candle
                for candle in book.get(snapshot.symbol, "5m")
                if candle.open_time_ms > snapshot.decision_time_ms
            ),
            None,
        )
        if next_bar is None:
            counts["no_next_5m_bar"] += 1
            continue
        market = execution_market_conditions.get(
            (snapshot.symbol, next_bar.open_time_ms)
        )
        if not isinstance(market, ReplayMarketConditions):
            counts["execution_market_context_missing"] += 1
            continue

        intents.append(ReplayEntryIntent(
            decision_time_ms=snapshot.decision_time_ms,
            execution_time_ms=next_bar.open_time_ms,
            symbol=snapshot.symbol,
            trade_mode=selected,
            score=lane_score,
            stop_loss=stop_loss,
            decision_snapshot_captured_at_ms=snapshot.snapshot_captured_at_ms,
            market=market,
            strategy_snapshot=score,
            decision_feed_received_at_ms=snapshot.feed_received_at_ms,
            market_breadth_snapshot=snapshot.market_breadth_snapshot,
            reference_position_id=snapshot.reference_position_id,
        ))
        counts["intents_created"] += 1

    return {
        "venue": normalized_venue,
        "expected_market_data_source": expected_source,
        "counts": counts,
        "intents": tuple(intents),
    }


@dataclass(frozen=True, slots=True)
class ReplayAuthorizationCandidate:
    """Only decision-time fields exposed to the strategy / Brain authorizer."""

    decision_time_ms: int
    symbol: str
    trade_mode: str
    score: float
    stop_loss: float
    snapshot_captured_at_ms: int
    strategy_snapshot: Mapping[str, Any] | None = None
    decision_feed_received_at_ms: Mapping[str, int] | None = None
    market_breadth_snapshot: Mapping[str, Any] | None = None
    active_positions: tuple[Mapping[str, Any], ...] = ()
    closed_positions: tuple[Mapping[str, Any], ...] = ()


class PaperLifecycleReplay:
    """Offline, single-venue replay through the real Trade Manager and Paper adapter.

    Strategy, Brain and Entry-v2 authorization are supplied by an explicit
    callback. It receives only HistoricalCandleView, restricted to bars closed
    strictly before the candidate decision time. Part-6, the Trade Manager,
    accounting and the Paper adapter remain authoritative after that boundary.

    Instantiate one runner per portfolio/venue. No service, database, or
    exchange execution adapter is started or accepted.
    """

    SCALP_SCORE_THRESHOLD = 65.0
    SWING_SCORE_THRESHOLD = 80.0

    def __init__(
        self,
        book: HistoricalCandleBook,
        *,
        venue: str,
        entry_authorizer: Any,
        initial_cash: float = 1000.0,
        fee_rate: float = 0.001,
        slippage_rate: float = 0.0005,
        risk_config: Any = None,
        market_conditions: Mapping[tuple[str, int], ReplayMarketConditions] | None = None,
    ) -> None:
        if not isinstance(book, HistoricalCandleBook):
            raise TypeError("book must be a HistoricalCandleBook")
        if not callable(entry_authorizer):
            raise ValueError("entry_authorizer is required; replay entries fail closed without it")
        normalized_venue = str(venue or "").strip().upper()
        if normalized_venue not in {"MAIN", "BINANCE", "BYBIT", "OKX"}:
            raise ValueError("venue must be MAIN, BINANCE, BYBIT or OKX")

        from core.paper_execution_adapter import PaperExecutionAdapter
        from trade_manager.correlation_provider import KlineCorrelationProvider
        from trade_manager.part6_risk import RiskConfig
        from trade_manager.shadow_integration import ShadowTradeManagerRuntime

        normalized_cash = _finite(initial_cash, "initial_cash")
        normalized_fee = _finite(fee_rate, "fee_rate")
        if normalized_cash < 0 or not 0 <= normalized_fee < 1:
            raise ValueError("initial_cash must be non-negative and fee_rate must be in [0, 1)")
        self.book = book
        self.venue = normalized_venue
        self.entry_authorizer = entry_authorizer
        self.initial_cash = normalized_cash
        self.execution_model = ReplayExecutionModel(
            fee_rate=normalized_fee,
            slippage_rate=slippage_rate,
        )
        self._market_conditions: dict[tuple[str, int], ReplayMarketConditions] = {}
        for (raw_symbol, raw_time), conditions in (market_conditions or {}).items():
            symbol = str(raw_symbol or "").strip().upper()
            timestamp = _timestamp(raw_time, "market_conditions timestamp")
            if not symbol or not isinstance(conditions, ReplayMarketConditions):
                raise ReplayDataError(
                    "market_conditions require (symbol, timestamp) and ReplayMarketConditions"
                )
            key = (symbol, timestamp)
            if key in self._market_conditions:
                raise ReplayDataError(f"duplicate normalized market_conditions key: {key}")
            self._market_conditions[key] = conditions

        self.adapter = PaperExecutionAdapter(
            initial_cash=normalized_cash,
            fee_rate=normalized_fee,
            state_path=None,
        )
        self.runtime = ShadowTradeManagerRuntime(
            initial_cash=normalized_cash,
            fee_rate=normalized_fee,
            execution_adapter=self.adapter,
            risk_config=risk_config if risk_config is not None else RiskConfig(),
            paper_state_store_enabled=False,
            persistence_dir=None,
        )
        self._assert_paper_composition()
        self._assert_fee_parity()

        # Use the same correlation provider as the production Part-6 gate,
        # sourced exclusively from this venue's historical closed 5m candles.
        def load_correlation_candles(symbol: str) -> list[dict[str, Any]]:
            return [
                {
                    "open_time": candle.open_time_ms,
                    "close_time": candle.close_time_ms,
                    "close": candle.close,
                    "is_closed": True,
                }
                for candle in self.book.get(symbol, "5m")
            ]

        self.correlation_provider = KlineCorrelationProvider(
            repository=self.runtime.repository,
            candle_loader=load_correlation_candles,
            lookback_candles=self.runtime.risk_config.correlation.lookback_candles,
            minimum_observations=30,
            maximum_latest_candle_age_seconds=330.0,
        )
        self.runtime.correlation_provider = self.correlation_provider
        self.runtime.risk_gateway.correlation_provider = self.correlation_provider

        all_times = [
            timestamp
            for symbol in self.book.symbols()
            for candle in self.book.get(symbol, "5m")
            for timestamp in (candle.open_time_ms, candle.close_time_ms)
        ]
        if not all_times:
            raise ReplayDataError("at least one 5m candle is required for lifecycle replay")
        self.clock = ReplayClock(min(all_times) / 1000.0)
        self._used = False
        self._events: list[dict[str, Any]] = []
        self._latest_market: dict[str, ReplayMarketConditions] = {}
        self._pending_authorizations: dict[tuple[str, int, str], bool] = {}
        self._gap_exit_count = 0
        self._ambiguous_exit_count = 0
        self._market_context_carry_forward_count = 0

    @staticmethod
    def _intent_key(intent: ReplayEntryIntent) -> tuple[str, int, str]:
        return (intent.symbol, intent.execution_time_ms, intent.trade_mode)

    def _assert_paper_composition(self) -> None:
        from core.paper_execution_adapter import PaperExecutionAdapter
        from core.execution_models import ExecutionSource

        if type(self.runtime.execution_adapter) is not PaperExecutionAdapter:
            raise RuntimeError("replay requires the concrete PaperExecutionAdapter")
        if not self.runtime.execution_profile.is_paper or self.runtime.execution_profile.live_enabled:
            raise RuntimeError("replay refuses a non-Paper execution profile")
        if self.runtime.execution_gateway.source is not ExecutionSource.PAPER:
            raise RuntimeError("replay refuses a non-Paper execution gateway")
        if self.runtime.paper_state_store is not None or self.runtime._paper_state_store_required:
            raise RuntimeError("replay must not attach a durable runtime database")
        if self.adapter.state_path is not None:
            raise RuntimeError("replay Paper adapter must be memory-only")

    def _assert_fee_parity(self) -> None:
        calculator = self.runtime.facade.calculator
        if (
            not math.isclose(calculator.entry_fee_rate, self.execution_model.fee_rate, abs_tol=1e-12)
            or not math.isclose(calculator.exit_fee_rate, self.execution_model.fee_rate, abs_tol=1e-12)
            or not math.isclose(self.adapter.fee_rate, self.execution_model.fee_rate, abs_tol=1e-12)
        ):
            raise ValueError(
                "replay fee must match Paper adapter and Trade Manager calculator fee rates"
            )

    @staticmethod
    def _market_bid_ask(price: float, spread_percent: float) -> tuple[float, float]:
        half_spread = spread_percent / 200.0
        return price * (1.0 - half_spread), price * (1.0 + half_spread)

    def _apply_market(
        self,
        symbol: str,
        price: float,
        conditions: ReplayMarketConditions,
    ) -> None:
        bid, ask = self._market_bid_ask(price, conditions.spread_percent)
        self.runtime.update_market(
            symbol,
            price=price,
            bid=bid,
            ask=ask,
            spread_percent=conditions.spread_percent,
            atr=conditions.atr,
            volume_usdt=conditions.quote_volume_usdt,
            volatility=conditions.volatility,
            ema100=conditions.ema100,
        )
        self._latest_market[symbol] = conditions

    def _conditions_at_close(
        self,
        symbol: str,
        close_time_ms: int,
    ) -> ReplayMarketConditions:
        exact = self._market_conditions.get((symbol, close_time_ms))
        if exact is not None:
            return exact
        carried = self._latest_market.get(symbol)
        if carried is not None:
            return carried
        return ReplayMarketConditions()

    def _authorize(self, intent: ReplayEntryIntent) -> None:
        threshold = (
            self.SCALP_SCORE_THRESHOLD
            if intent.trade_mode == "SCALP"
            else self.SWING_SCORE_THRESHOLD
        )
        key = self._intent_key(intent)
        if intent.score < threshold:
            self._pending_authorizations[key] = False
            self._events.append({
                "event": "ENTRY_BLOCKED",
                "venue": self.venue,
                "symbol": intent.symbol,
                "trade_mode": intent.trade_mode,
                "decision_time_ms": intent.decision_time_ms,
                "execution_time_ms": intent.execution_time_ms,
                "reference_position_id": intent.reference_position_id,
                "reason": "SCORE_BELOW_FIXED_LANE_THRESHOLD",
                "score": intent.score,
                "required_score": threshold,
            })
            return

        view = HistoricalCandleView(self.book, intent.decision_time_ms)
        active_positions = tuple(
            {
                "position_id": str(position.position_id),
                "symbol": str(position.symbol).upper(),
                "trade_mode": str(
                    position.entry_metadata.get("trade_mode", "SWING")
                ).upper(),
                "status": str(position.status.name),
            }
            for position in self.runtime.repository.get_open_positions()
        )
        closed_positions = tuple(
            {
                "position_id": str(position.position_id),
                "symbol": str(position.symbol).upper(),
                "trade_mode": str(
                    position.entry_metadata.get("trade_mode", "SWING")
                ).upper(),
                "realized_pnl": float(position.realized_pnl),
                "closed_at": float(position.closed_at or 0.0),
            }
            for position in self.runtime.repository.get_closed_positions()
        )
        candidate = ReplayAuthorizationCandidate(
            decision_time_ms=intent.decision_time_ms,
            symbol=intent.symbol,
            trade_mode=intent.trade_mode,
            score=intent.score,
            stop_loss=intent.stop_loss,
            snapshot_captured_at_ms=intent.decision_snapshot_captured_at_ms,
            strategy_snapshot=intent.strategy_snapshot,
            decision_feed_received_at_ms=intent.decision_feed_received_at_ms,
            market_breadth_snapshot=intent.market_breadth_snapshot,
            active_positions=active_positions,
            closed_positions=closed_positions,
        )
        try:
            # Never expose execution-time spread/quote conditions to the
            # authorizer. Only candidate fields known at decision time cross
            # this boundary; HistoricalCandleView independently caps history.
            decision = self.entry_authorizer(candidate, view)
            if isinstance(decision, Mapping):
                allowed = decision.get("allowed") is True
                reason = str(
                    decision.get("reason")
                    or ("AUTHORIZED" if allowed else "ENTRY_AUTHORIZER_REJECTED")
                )
                evidence = dict(decision)
            else:
                allowed = decision is True
                reason = "AUTHORIZED" if allowed else "ENTRY_AUTHORIZER_REJECTED"
                evidence = {}
        except Exception as exc:
            allowed = False
            reason = f"ENTRY_AUTHORIZER_ERROR:{type(exc).__name__}"
            evidence = {"error": str(exc)[:300]}
        self._pending_authorizations[key] = allowed
        self._events.append({
            "event": "ENTRY_AUTHORIZATION",
            "venue": self.venue,
            "symbol": intent.symbol,
            "trade_mode": intent.trade_mode,
            "decision_time_ms": intent.decision_time_ms,
            "execution_time_ms": intent.execution_time_ms,
            "reference_position_id": intent.reference_position_id,
            "allowed": allowed,
            "reason": reason,
            "score": intent.score,
            "evidence": evidence,
        })

    def _execute_entry(
        self,
        intent: ReplayEntryIntent,
        execution_candle: ReplayCandle,
    ) -> None:
        if not self._pending_authorizations.pop(self._intent_key(intent), False):
            self._events.append({
                "event": "ENTRY_SKIPPED",
                "venue": self.venue,
                "symbol": intent.symbol,
                "trade_mode": intent.trade_mode,
                "execution_time_ms": intent.execution_time_ms,
                "reference_position_id": intent.reference_position_id,
                "reason": "ENTRY_NOT_AUTHORIZED",
            })
            return
        if execution_candle.open_time_ms != intent.execution_time_ms:
            raise ReplayDataError("entry execution must align with the next 5m candle open")
        reference_price = execution_candle.open
        if intent.stop_loss >= reference_price:
            self._events.append({
                "event": "ENTRY_BLOCKED",
                "venue": self.venue,
                "symbol": intent.symbol,
                "trade_mode": intent.trade_mode,
                "execution_time_ms": intent.execution_time_ms,
                "reference_position_id": intent.reference_position_id,
                "reason": "STOP_NOT_BELOW_NEXT_BAR_OPEN",
                "reference_price": reference_price,
                "stop_loss": intent.stop_loss,
            })
            return

        # Part-6 sees the point-in-time quote context at the next-bar open.
        # The Paper adapter then receives the explicit adverse historical fill.
        self._apply_market(intent.symbol, reference_price, intent.market)
        fill = self.execution_model.fill(
            side="BUY",
            quantity=1.0,
            reference_price=reference_price,
            spread_percent=intent.market.spread_percent,
        )
        self.adapter.set_market_price(intent.symbol, fill.fill_price)
        candidate_snapshot = dict(intent.strategy_snapshot or {})
        candidate_snapshot.setdefault("signal", "BUY")
        candidate_snapshot.setdefault("score", intent.score)
        candidate_snapshot.setdefault("trade_mode", intent.trade_mode)
        candidate_snapshot["replay_snapshot_source"] = (
            "CALLER_SUPPLIED"
            if intent.strategy_snapshot
            else "REPLAY_INTENT_MINIMAL"
        )
        position = self.runtime.open_position(
            intent.symbol,
            fill.fill_price,
            intent.stop_loss,
            trade_mode=intent.trade_mode,
            strategy_snapshot=candidate_snapshot,
            strategy_snapshot_captured_at=(
                intent.decision_snapshot_captured_at_ms / 1000.0
            ),
        )
        if position is None:
            diagnostic = dict(self.runtime.last_entry_diagnostics.get(intent.symbol, {}) or {})
            self._events.append({
                "event": "ENTRY_RISK_OR_EXECUTION_REJECTED",
                "venue": self.venue,
                "symbol": intent.symbol,
                "trade_mode": intent.trade_mode,
                "execution_time_ms": intent.execution_time_ms,
                "reason": diagnostic.get("risk_reason") or diagnostic.get("result") or "TRADE_MANAGER_REJECTED",
                "diagnostics": diagnostic,
            })
            return

        # Position.opened_at uses a dataclass default_factory captured
        # when trade_manager.models is imported. Replacing time.time during
        # replay cannot change that already-captured callable, so explicitly
        # anchor the lifecycle timestamp to the historical execution event.
        position.opened_at = intent.execution_time_ms / 1000.0
        position.entry_metadata["entry_time"] = position.opened_at
        position.entry_metadata.update({
            "replay_profile": self.venue,
            "reference_position_id": intent.reference_position_id,
            "replay_decision_time_ms": intent.decision_time_ms,
            "replay_execution_time_ms": intent.execution_time_ms,
            "replay_entry_score": intent.score,
            "replay_entry_fill": {
                "reference_price": fill.reference_price,
                "fill_price": fill.fill_price,
                "fee": position.entry_fee,
                "spread_percent": fill.spread_percent,
                "slippage_percent": fill.slippage_percent,
            },
        })
        position.metadata.update({
            "replay_profile": self.venue,
            "replay_entry_fill": dict(position.entry_metadata["replay_entry_fill"]),
        })
        self.runtime.repository.update(position)
        self._events.append({
            "event": "POSITION_OPENED",
            "venue": self.venue,
            "symbol": intent.symbol,
            "trade_mode": intent.trade_mode,
            "position_id": position.position_id,
            "reference_position_id": intent.reference_position_id,
            "execution_time_ms": intent.execution_time_ms,
            "reference_price": fill.reference_price,
            "fill_price": fill.fill_price,
            "quantity": position.quantity,
            "entry_fee": position.entry_fee,
            "stop_loss": position.stop_loss,
        })

    def _trailing_stop_level(self, position: Any) -> float | None:
        risk = self.runtime.position_risk
        if not risk.trailing_take_profit_enabled or not risk._is_profitable(position):
            return None
        required_net = risk._required_net_profit_percent(position)
        current_net = risk.calculator.calculate(position).net_pnl_percent
        # Part-8 does not arm the trailing stop until the current position
        # already clears its fee-aware net-profit requirement.
        if current_net < required_net:
            return None
        minimum_price = risk._minimum_profitable_exit_price(position)
        atr_percent = risk._get_atr_percent(position.symbol)
        if atr_percent is None or atr_percent <= 0:
            atr_percent = 0.40
        distance = atr_percent * risk.trailing_atr_multiplier
        raw_trailing_price = position.highest_price * (1.0 - distance / 100.0)
        trailing_net = risk._trailing_take_profit_floor_percent(position, required_net)
        trailing_target_price = risk._price_for_net_profit_percent(position, trailing_net)
        if trailing_net > required_net:
            level = max(minimum_price, min(raw_trailing_price, trailing_target_price))
        else:
            level = max(raw_trailing_price, minimum_price)
        return level if math.isfinite(level) and level > 0 else None

    def _close_position(
        self,
        position: Any,
        *,
        reason: Any,
        reference_price: float,
        conditions: ReplayMarketConditions,
        gap_through_stop: bool = False,
        intrabar_ambiguity: bool = False,
        protected_stop: bool = False,
        profit_protection_detail: Mapping[str, Any] | None = None,
    ) -> None:
        from trade_manager.risk_manager import PositionExitDecision

        fill = self.execution_model.fill(
            side="SELL",
            quantity=position.quantity,
            reference_price=reference_price,
            spread_percent=conditions.spread_percent,
        )
        original_stop = position.stop_loss
        gateway = self.runtime.execution_gateway
        original_close_spot = gateway.close_spot
        if protected_stop:
            # Preserve the actual protected stop level so Part-8 / Controller
            # can validate Break-Even against its fee-aware floor. Only the
            # final Paper fill is replaced with the adverse historical fill.
            # This override exists only on this isolated replay runtime and is
            # restored immediately after the synchronous Paper close attempt.
            position.metadata["replay_triggered_stop_level"] = original_stop

            def close_at_historical_fill(**kwargs: Any):
                return original_close_spot(
                    **{
                        **kwargs,
                        "execution_price": fill.fill_price,
                    }
                )

            gateway.close_spot = close_at_historical_fill
        else:
            self.adapter.set_market_price(position.symbol, fill.fill_price)

        decision = PositionExitDecision(
            should_exit=True,
            reason=reason,
            exit_price=reference_price,
            message="Historical Paper lifecycle replay",
        )
        try:
            closed = self.runtime.facade.execute_decision(position.position_id, decision)
        finally:
            if protected_stop:
                gateway.close_spot = original_close_spot
        if closed is None or getattr(closed.status, "name", "") != "CLOSED":
            self.runtime.repository.update(position)
            self._events.append({
                "event": "EXIT_EXECUTION_FAILED",
                "venue": self.venue,
                "symbol": position.symbol,
                "position_id": position.position_id,
                "reason": getattr(reason, "name", str(reason)),
                "reference_price": reference_price,
            })
            return
        if gap_through_stop:
            self._gap_exit_count += 1
        if intrabar_ambiguity:
            self._ambiguous_exit_count += 1
        closed.exit_metadata["replay_exit_fill"] = {
            "reference_price": reference_price,
            "fill_price": fill.fill_price,
            "fee": closed.exit_fee,
            "spread_percent": fill.spread_percent,
            "slippage_percent": fill.slippage_percent,
            "gap_through_stop": gap_through_stop,
            "intrabar_ambiguity": intrabar_ambiguity,
        }
        closed.exit_metadata["replay_profile"] = self.venue
        if profit_protection_detail is not None:
            closed.exit_metadata["paper_profit_protection"] = True
            closed.exit_metadata["paper_profit_protection_detail"] = dict(
                profit_protection_detail
            )
        self.runtime.repository.update(closed)
        self._events.append({
            "event": "POSITION_CLOSED",
            "venue": self.venue,
            "symbol": closed.symbol,
            "trade_mode": str(closed.entry_metadata.get("trade_mode", "UNKNOWN")).upper(),
            "position_id": closed.position_id,
            "reference_position_id": closed.entry_metadata.get("reference_position_id"),
            "reason": getattr(closed.close_reason, "name", str(closed.close_reason)),
            "reference_price": reference_price,
            "fill_price": fill.fill_price,
            "gross_pnl": closed.gross_pnl,
            "fees": closed.total_fees,
            "net_pnl": closed.realized_pnl,
            "gap_through_stop": gap_through_stop,
            "intrabar_ambiguity": intrabar_ambiguity,
        })

    def _mark_and_manage(self, candle: ReplayCandle) -> None:
        from trade_manager.models import PositionStatus
        from trade_manager.risk_manager import PositionExitReason

        had_active_position = any(
            position.status.name in {
                "OPEN", "PARTIALLY_CLOSED", "HOLD", "REVIEW_REQUIRED"
            }
            for position in self.runtime.repository.get_by_symbol(candle.symbol)
        )
        if (
            had_active_position
            and (candle.symbol, candle.close_time_ms) not in self._market_conditions
        ):
            self._market_context_carry_forward_count += 1
            self._events.append({
                "event": "MARKET_CONTEXT_CARRIED_FORWARD",
                "venue": self.venue,
                "symbol": candle.symbol,
                "close_time_ms": candle.close_time_ms,
                "reason": "NO_EXACT_MARKET_CONDITIONS_FOR_THIS_BAR",
            })
        conditions = self._conditions_at_close(candle.symbol, candle.close_time_ms)
        self._apply_market(candle.symbol, candle.close, conditions)
        active = [
            position for position in self.runtime.repository.get_by_symbol(candle.symbol)
            if position.status in {
                PositionStatus.OPEN,
                PositionStatus.PARTIALLY_CLOSED,
                PositionStatus.HOLD,
                PositionStatus.REVIEW_REQUIRED,
            }
        ]
        for position in active:
            # Resolve the already-active hard stop before this bar's high can
            # activate break-even/trailing state. OHLC path ambiguity is resolved stop-first.
            initial_trigger = resolve_long_exit(
                candle,
                stop_price=position.stop_loss,
                take_profit_price=(
                    position.take_profit
                    if not self.runtime.position_risk.trailing_take_profit_enabled
                    else None
                ),
            )
            if initial_trigger is not None:
                if initial_trigger.reason == "TAKE_PROFIT":
                    reason = PositionExitReason.TAKE_PROFIT
                    protected = False
                else:
                    reason = (
                        PositionExitReason.BREAK_EVEN
                        if position.metadata.get("break_even_activated")
                        else PositionExitReason.STOP_LOSS
                    )
                    protected = True
                self._close_position(
                    position,
                    reason=reason,
                    reference_price=initial_trigger.reference_price,
                    conditions=conditions,
                    gap_through_stop=initial_trigger.gap_through_stop,
                    protected_stop=protected,
                )
                continue

            prior_highest = float(position.highest_price)
            prior_trailing = self._trailing_stop_level(position)
            position.update_highest_price(candle.high)
            position.update_lowest_price(candle.low)
            position.update_max_profit(candle.high)
            position.update_max_drawdown(candle.low)

            # Match the active MAIN / hosted Paper profit-protection overlay:
            # evaluate its fee-aware market-price retracement before Part-8.
            # The candle high supplies the maximum observed peak; close remains
            # the mark at which a polling-based Paper overlay could act.
            from core.paper_risk_overlay import profit_protection_snapshot
            protection = profit_protection_snapshot(
                entry_price=position.entry_price,
                current_price=position.current_price,
                highest_price=position.highest_price,
                max_profit_percent=position.max_profit_percent,
            )
            if protection.get("triggered"):
                protection_detail = {
                    "position_id": str(position.position_id),
                    "symbol": str(position.symbol).upper(),
                    "trade_mode": str(
                        position.entry_metadata.get("trade_mode", "UNKNOWN")
                    ).upper(),
                    **protection,
                }
                self._close_position(
                    position,
                    reason=PositionExitReason.TRAILING_STOP,
                    reference_price=candle.close,
                    conditions=conditions,
                    profit_protection_detail=protection_detail,
                )
                continue

            decision = self.runtime.position_risk.evaluate(position)
            self.runtime.repository.update(position)

            if decision.review_required:
                self.runtime.facade.execute_decision(position.position_id, decision)
                continue
            if decision.should_exit:
                if decision.reason in {
                    PositionExitReason.STOP_LOSS,
                    PositionExitReason.BREAK_EVEN,
                }:
                    trigger = resolve_long_exit(candle, stop_price=position.stop_loss)
                    if trigger is not None:
                        self._close_position(
                            position,
                            reason=decision.reason,
                            reference_price=trigger.reference_price,
                            conditions=conditions,
                            gap_through_stop=trigger.gap_through_stop,
                            protected_stop=True,
                        )
                    else:
                        self._close_position(
                            position,
                            reason=decision.reason,
                            reference_price=candle.close,
                            conditions=conditions,
                            protected_stop=True,
                        )
                else:
                    self._close_position(
                        position,
                        reason=decision.reason,
                        reference_price=decision.exit_price or candle.close,
                        conditions=conditions,
                    )
                continue

            if position.status.name in {"OPEN", "HOLD"}:
                trailing = self._trailing_stop_level(position)
                if trailing is not None:
                    trigger = resolve_long_exit(
                        candle,
                        stop_price=position.stop_loss,
                        trailing_stop_price=trailing,
                    )
                    if trigger is not None:
                        if trigger.reason == "TRAILING_STOP":
                            exit_reason = PositionExitReason.TRAILING_STOP
                            protected = False
                        else:
                            exit_reason = (
                                PositionExitReason.BREAK_EVEN
                                if position.metadata.get("break_even_activated")
                                else PositionExitReason.STOP_LOSS
                            )
                            protected = True
                        # If this bar itself raised the high-water mark and its
                        # low also crossed the newly raised stop, OHLC cannot
                        # prove that the peak came first. Keep the stop-first
                        # fill and disclose the intrabar ambiguity.
                        raised_trailing_in_bar = (
                            candle.high > prior_highest
                            and trailing is not None
                            and (prior_trailing is None or trailing > prior_trailing)
                            and candle.low <= trailing
                        )
                        self._close_position(
                            position,
                            reason=exit_reason,
                            reference_price=trigger.reference_price,
                            conditions=conditions,
                            gap_through_stop=trigger.gap_through_stop,
                            intrabar_ambiguity=raised_trailing_in_bar,
                            protected_stop=protected,
                        )
                        continue
            self.runtime.repository.update(position)

    def run(self, intents: Sequence[ReplayEntryIntent]) -> dict[str, Any]:
        if self._used:
            raise RuntimeError("a PaperLifecycleReplay instance can be run only once")
        self._used = True
        if not isinstance(intents, Sequence):
            raise TypeError("intents must be a sequence of ReplayEntryIntent")
        prepared_intents = list(intents)
        if any(not isinstance(intent, ReplayEntryIntent) for intent in prepared_intents):
            raise TypeError("all replay intents must be ReplayEntryIntent instances")
        intent_keys = [self._intent_key(intent) for intent in prepared_intents]
        if len(intent_keys) != len(set(intent_keys)):
            raise ReplayDataError(
                "duplicate symbol/execution-time/trade-mode intent would overwrite authorization"
            )
        prepared_intents.sort(key=lambda item: (item.decision_time_ms, item.execution_time_ms))
        for intent in prepared_intents:
            execution_bars = [
                candle for candle in self.book.get(intent.symbol, "5m")
                if candle.open_time_ms == intent.execution_time_ms
            ]
            if len(execution_bars) != 1:
                raise ReplayDataError(
                    f"intent must match exactly one 5m candle open: {intent.symbol} {intent.execution_time_ms}"
                )
            if not self.book.as_of(intent.symbol, "5m", intent.decision_time_ms):
                raise ReplayDataError(
                    f"intent has no closed 5m history at decision time: {intent.symbol}"
                )

        timeline: list[tuple[int, int, str, Any]] = []
        for symbol in self.book.symbols():
            for candle in self.book.get(symbol, "5m"):
                timeline.append((candle.close_time_ms, 0, "CLOSE", candle))
        for index, intent in enumerate(prepared_intents):
            timeline.append((intent.decision_time_ms, 1, "DECISION", (index, intent)))
            timeline.append((intent.execution_time_ms, 2, "EXECUTION", (index, intent)))
        timeline.sort(key=lambda item: (item[0], item[1]))

        with self.clock.activate():
            for timestamp_ms, _priority, event_type, payload in timeline:
                self.clock.advance_to_ms(timestamp_ms)
                if event_type == "DECISION":
                    _index, intent = payload
                    self._authorize(intent)
                elif event_type == "EXECUTION":
                    _index, intent = payload
                    candle = next(
                        candle for candle in self.book.get(intent.symbol, "5m")
                        if candle.open_time_ms == intent.execution_time_ms
                    )
                    self._execute_entry(intent, candle)
                else:
                    self._mark_and_manage(payload)

        closed_positions = self.runtime.repository.get_closed_positions()
        open_positions = self.runtime.repository.get_open_positions()
        closed_by_mode: dict[str, dict[str, float]] = {}
        for position in closed_positions:
            mode = str(position.entry_metadata.get("trade_mode", "UNKNOWN")).upper()
            group = closed_by_mode.setdefault(
                mode,
                {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "fees": 0.0},
            )
            group["trades"] += 1
            group["wins"] += int(position.realized_pnl > 0)
            group["losses"] += int(position.realized_pnl < 0)
            group["net_pnl"] += float(position.realized_pnl)
            group["fees"] += float(position.total_fees)
        open_by_mode: dict[str, int] = {}
        for position in open_positions:
            mode = str(position.entry_metadata.get("trade_mode", "UNKNOWN")).upper()
            open_by_mode[mode] = open_by_mode.get(mode, 0) + 1
        portfolio = self.runtime.portfolio_provider.snapshot()
        event_counts: dict[str, int] = {}
        for event in self._events:
            event_name = str(event.get("event") or "UNKNOWN")
            event_counts[event_name] = event_counts.get(event_name, 0) + 1
        authorization_rejection_reasons: dict[str, int] = {}
        entry_block_reasons: dict[str, int] = {}
        execution_failure_reasons: dict[str, int] = {}
        for event in self._events:
            event_type = str(event.get("event") or "")
            reason = str(event.get("reason") or "UNKNOWN")
            if event_type == "ENTRY_AUTHORIZATION" and event.get("allowed") is False:
                authorization_rejection_reasons[reason] = (
                    authorization_rejection_reasons.get(reason, 0) + 1
                )
            elif event_type == "ENTRY_BLOCKED":
                entry_block_reasons[reason] = entry_block_reasons.get(reason, 0) + 1
            elif event_type == "ENTRY_EXECUTION_FAILED":
                execution_failure_reasons[reason] = (
                    execution_failure_reasons.get(reason, 0) + 1
                )
        return {
            "schema_version": 1,
            "venue": self.venue,
            "event_counts": dict(sorted(event_counts.items())),
            "entry_authorizations": event_counts.get("ENTRY_AUTHORIZATION", 0),
            "entry_authorized": sum(
                1 for event in self._events
                if event.get("event") == "ENTRY_AUTHORIZATION" and event.get("allowed") is True
            ),
            "entry_authorization_rejected": sum(
                1 for event in self._events
                if event.get("event") == "ENTRY_AUTHORIZATION" and event.get("allowed") is False
            ),
            "authorization_rejection_reasons": dict(sorted(authorization_rejection_reasons.items())),
            "entry_block_reasons": dict(sorted(entry_block_reasons.items())),
            "execution_failure_reasons": dict(sorted(execution_failure_reasons.items())),
            "execution_profile": "PAPER_ONLY",
            "entry_thresholds": {
                "SCALP": self.SCALP_SCORE_THRESHOLD,
                "SWING": self.SWING_SCORE_THRESHOLD,
            },
            "initial_cash": self.initial_cash,
            "cash": float(self.adapter.balance.cash),
            "equity": float(portfolio.account_equity),
            "closed_trades": len(closed_positions),
            "open_positions": len(open_positions),
            "open_by_mode": open_by_mode,
            "closed_by_mode": closed_by_mode,
            "realized_net_pnl": math.fsum(float(p.realized_pnl) for p in closed_positions),
            "realized_fees": math.fsum(float(p.total_fees) for p in closed_positions),
            "gap_through_stop_exits": self._gap_exit_count,
            "intrabar_ambiguous_exits": self._ambiguous_exit_count,
            "market_context_carry_forward_count": self._market_context_carry_forward_count,
            "events": list(self._events),
            "positions": [
                {
                    "position_id": position.position_id,
                    "reference_position_id": position.entry_metadata.get("reference_position_id"),
                    "symbol": position.symbol,
                    "trade_mode": str(position.entry_metadata.get("trade_mode", "UNKNOWN")).upper(),
                    "status": position.status.name,
                    "quantity": float(position.quantity),
                    "entry_price": float(position.entry_price),
                    "current_price": float(position.current_price),
                    "gross_pnl": float(position.gross_pnl),
                    "fees": float(position.total_fees),
                    "realized_net_pnl": float(position.realized_pnl),
                    "opened_at": float(position.opened_at),
                    "closed_at": position.closed_at,
                    "exit_reason": getattr(position.close_reason, "name", str(position.close_reason)),
                }
                for position in self.runtime.repository.get_all()
            ],
        }


def run_historical_paper_replay(
    book: HistoricalCandleBook,
    *,
    venue: str,
    decision_snapshots: Sequence[ReplayDecisionSnapshot],
    execution_market_conditions: Mapping[tuple[str, int], ReplayMarketConditions],
    entry_authorizer: Any,
    bar_market_conditions: Mapping[tuple[str, int], ReplayMarketConditions] | None = None,
    initial_cash: float = 1000.0,
    fee_rate: float = 0.001,
    slippage_rate: float = 0.0005,
    risk_config: Any = None,
    minimum_history: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Run candidate discovery and Paper lifecycle replay as one offline job."""
    generated = generate_replay_entry_intents(
        book,
        venue=venue,
        decision_snapshots=decision_snapshots,
        execution_market_conditions=execution_market_conditions,
        minimum_history=minimum_history,
    )
    if not isinstance(execution_market_conditions, Mapping):
        raise TypeError("execution_market_conditions must be a mapping")
    if bar_market_conditions is not None and not isinstance(bar_market_conditions, Mapping):
        raise TypeError("bar_market_conditions must be a mapping when supplied")
    combined_market_conditions = dict(execution_market_conditions)
    for key, context in (bar_market_conditions or {}).items():
        if key in combined_market_conditions and combined_market_conditions[key] != context:
            raise ReplayDataError(
                f"conflicting execution/bar market context for {key}"
            )
        combined_market_conditions[key] = context
    replay = PaperLifecycleReplay(
        book,
        venue=venue,
        entry_authorizer=entry_authorizer,
        initial_cash=initial_cash,
        fee_rate=fee_rate,
        slippage_rate=slippage_rate,
        risk_config=risk_config,
        market_conditions=combined_market_conditions,
    )
    report = replay.run(generated["intents"])
    report["candidate_scan"] = {
        "expected_market_data_source": generated["expected_market_data_source"],
        **dict(generated["counts"]),
    }
    return report


def compare_replay_to_actual_paper_outcomes(
    replay_report: Mapping[str, Any],
    actual_outcomes: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare replay closes to actual Paper outcomes by explicit position ID only.

    No symbol/time proximity matching is attempted. Replay intents must carry
    reference_position_id from immutable Paper evidence if the two runs are
    to be joined. Ambiguous or duplicate identities fail closed.
    """
    if not isinstance(replay_report, Mapping):
        raise TypeError("replay_report must be a mapping")
    if not isinstance(actual_outcomes, Sequence) or isinstance(actual_outcomes, (str, bytes)):
        raise TypeError("actual_outcomes must be a sequence of mappings")

    replay_positions = replay_report.get("positions")
    if not isinstance(replay_positions, Sequence):
        raise ReplayDataError("replay report has no positions sequence")

    replay_by_reference: dict[str, Mapping[str, Any]] = {}
    replay_without_reference = 0
    for position in replay_positions:
        if not isinstance(position, Mapping):
            raise ReplayDataError("replay report contains an invalid position record")
        if str(position.get("status") or "").upper() != "CLOSED":
            continue
        reference = str(position.get("reference_position_id") or "").strip()
        if not reference:
            replay_without_reference += 1
            continue
        if reference in replay_by_reference:
            raise ReplayDataError(
                f"duplicate replay reference_position_id: {reference}"
            )
        replay_by_reference[reference] = position

    actual_by_id: dict[str, Mapping[str, Any]] = {}
    for outcome in actual_outcomes:
        if not isinstance(outcome, Mapping):
            raise ReplayDataError("actual outcome must be a mapping")
        identity = str(outcome.get("position_id") or "").strip()
        if not identity:
            raise ReplayDataError("actual outcome has no explicit position_id")
        if identity in actual_by_id:
            raise ReplayDataError(f"duplicate actual Paper position_id: {identity}")
        actual_by_id[identity] = outcome

    matches: list[dict[str, Any]] = []
    for identity, replay_position in replay_by_reference.items():
        actual = actual_by_id.get(identity)
        if actual is None:
            continue
        replay_net = _finite(
            replay_position.get("realized_net_pnl"), "replay.realized_net_pnl"
        )
        replay_fees = _finite(replay_position.get("fees"), "replay.fees")
        actual_net = _finite(
            actual.get("realized_net_pnl", actual.get("realized_pnl")),
            "actual.realized_net_pnl",
        )
        actual_fees = _finite(
            actual.get("fees", actual.get("total_fees")),
            "actual.fees",
        )
        if None in (replay_net, replay_fees, actual_net, actual_fees):
            raise ReplayDataError(
                f"non-finite or missing PnL/fee data for Paper position_id {identity}"
            )
        matches.append({
            "position_id": identity,
            "symbol": str(replay_position.get("symbol") or actual.get("symbol") or "").upper(),
            "trade_mode": str(
                replay_position.get("trade_mode") or actual.get("trade_mode") or "UNKNOWN"
            ).upper(),
            "replay_net_pnl": replay_net,
            "actual_net_pnl": actual_net,
            "net_pnl_delta": replay_net - actual_net,
            "replay_fees": replay_fees,
            "actual_fees": actual_fees,
            "fee_delta": replay_fees - actual_fees,
            "replay_exit_reason": str(replay_position.get("exit_reason") or ""),
            "actual_exit_reason": str(
                actual.get("exit_reason") or actual.get("close_reason") or ""
            ),
        })

    matched_ids = {match["position_id"] for match in matches}
    unmatched_replay = sorted(set(replay_by_reference) - matched_ids)
    unmatched_actual = sorted(set(actual_by_id) - matched_ids)
    replay_total = math.fsum(match["replay_net_pnl"] for match in matches)
    actual_total = math.fsum(match["actual_net_pnl"] for match in matches)
    replay_fees_total = math.fsum(match["replay_fees"] for match in matches)
    actual_fees_total = math.fsum(match["actual_fees"] for match in matches)
    return {
        "schema_version": 1,
        "match_key": "EXPLICIT_PAPER_POSITION_ID",
        "matched_count": len(matches),
        "replay_closed_without_reference_count": replay_without_reference,
        "unmatched_replay_reference_ids": unmatched_replay,
        "unmatched_actual_position_ids": unmatched_actual,
        "matched_replay_net_pnl": replay_total,
        "matched_actual_net_pnl": actual_total,
        "matched_net_pnl_delta": replay_total - actual_total,
        "matched_replay_fees": replay_fees_total,
        "matched_actual_fees": actual_fees_total,
        "matched_fee_delta": replay_fees_total - actual_fees_total,
        "matches": matches,
    }
