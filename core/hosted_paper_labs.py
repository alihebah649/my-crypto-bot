"""One-process, isolated Paper labs for Binance, Bybit and OKX.

The runner reuses MAIN's Binance public stream and owns Bybit/OKX candle
WebSockets; their ticker snapshots can be updated through controlled REST polling.
Each venue has its own Paper account,
Trade Manager repository, Brain authority, state snapshot and outcome namespace.
It never shares or mutates MAIN's portfolio, strategy runtime or entry function.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
import logging
import math
import os
import threading
import time
from typing import Any, Callable, Mapping

from core.brain_authority import GuardedBrainAuthority
from core.brain_market_regime import derive_market_breadth
from core.entry_freshness_audit import (
    audit_5m_entry_freshness,
    hosted_paper_entry_freshness_allowed,
)
from core.paper_execution_adapter import PaperExecutionAdapter
from core.paper_lab_state import PostgresPaperLabState
from core.paper_outcome_evidence import build_paper_outcome_evidence
from core.paper_risk_overlay import (
    BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
    REENTRY_COOLDOWN_SECONDS,
    btc_recovery_eligible,
    btc_recovery_stop,
    loss_cooldown_remaining,
    paper_entry_economics,
    profit_protection_snapshot,
    record_profit_protection_net_floor_shadow,
    strong_bullish_btc_exception,
)
from core.postgres_evidence_store import PostgresEvidenceStore, safe_database_error
from core.venue_ticker_poller import VenueTickerPoller
from dual_mode_strategy import score_symbol
from engine.entry_v2_adapter import EntryV2MarketFacts
from engine.entry_v2_capture import capture_entry_v2
from engine.entry_target_rr import calculate_target_rr
from trade_manager.models import PositionStatus
from trade_manager.repository import PositionRepository
from trade_manager.risk_manager import PositionExitDecision, PositionExitReason
from trade_manager.correlation_provider import KlineCorrelationProvider
from trade_manager.shadow_integration import ShadowTradeManagerRuntime

logger = logging.getLogger("ShadowMain.HostedPaperLabs")

_INTERVALS = ("5m", "15m", "1h", "4h")
# Cold-start 5m history now matches the structural-stop observer horizon.
_HISTORY_LIMITS = {"5m": 300, "15m": 150, "1h": 60, "4h": 60}
_REQUIRED_HISTORY = {"5m": 20, "15m": 100, "1h": 30, "4h": 30}
_SUPPORTED_VENUES = ("BINANCE", "BYBIT", "OKX")
_CPU_GUARD_BUDGET_CORES = 0.10
_RENDER_FREE_CPU_LIMIT_CORES = 0.15
# Persist live research snapshots in a shared UTC slot. Material Paper
# transitions still force an immediate durable write.
_PAPER_LAB_STATE_CHECKPOINT_INTERVAL_SECONDS = 900.0


class _DisabledEvidenceStore:
    """No-I/O evidence sink used by monitor-only resource tests."""

    def __init__(self, *, max_records: int) -> None:
        self.max_records = int(max_records)
        self.last_error = None

    def append(self, _record: Mapping[str, Any]) -> bool:
        return False

    def append_many(self, _records: Any) -> int:
        return 0

    def close(self) -> None:
        return None


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _entry_modes(score: Mapping[str, Any]) -> list[str]:
    scalp = str(score.get("scalp_signal") or "").upper() == "BUY"
    swing = str(score.get("swing_signal") or "").upper() == "BUY"
    if not scalp and not swing:
        return []
    if scalp and swing:
        selected = str(score.get("trade_mode") or "").upper()
        if selected not in {"SCALP", "SWING"}:
            selected = (
                "SCALP"
                if float(score.get("scalp_score", 0.0) or 0.0)
                >= float(score.get("swing_score", 0.0) or 0.0)
                else "SWING"
            )
        return [selected]
    return ["SCALP" if scalp else "SWING"]


def _lane_context_missing(score: Mapping[str, Any], mode: str) -> list[str]:
    """Fail closed when the selected strategy lane has incomplete source context."""
    lane = str(mode or "").upper()
    source_mode = str(score.get("trade_mode") or "").upper()
    missing: list[str] = []
    if lane == "SCALP":
        lane_score = score.get("scalp_score")
        if lane_score is None and not (
            source_mode == "SCALP" and score.get("score") is not None
        ):
            missing.append("scalp_score")
        if not (
            "scalp_confirmed_reversal" in score
            or "scalp_recovery_confirmation" in score
        ):
            missing.append("scalp_reversal_or_recovery_confirmation")
    elif lane == "SWING":
        lane_score = score.get("swing_score")
        if lane_score is None and not (
            source_mode == "SWING" and score.get("score") is not None
        ):
            missing.append("swing_score")
        if "swing_signal" not in score and source_mode != "SWING":
            missing.append("swing_signal")
    else:
        missing.append("supported_trade_mode")
    return missing


def _spread_percent(ticker: Mapping[str, Any]) -> float:
    price = float(ticker.get("lastPrice") or 0.0)
    bid = float(ticker.get("bidPrice") or price)
    ask = float(ticker.get("askPrice") or price)
    if price <= 0.0:
        return 0.0
    return max(0.0, (ask - bid) / price * 100.0)


def _entry_v2_shadow(capture: Any) -> dict[str, Any]:
    scenario = capture.entry_scenario
    decision = capture.v2_decision
    structure = scenario.get("structure", {}) if isinstance(scenario, Mapping) else {}
    by_timeframe = structure.get("multi_candle_by_timeframe", {}) if isinstance(structure, Mapping) else {}
    five = by_timeframe.get("5m", {}) if isinstance(by_timeframe, Mapping) else {}
    fifteen = by_timeframe.get("15m", {}) if isinstance(by_timeframe, Mapping) else {}
    failed_gate = str(decision.get("failed_gate") or "").upper()
    risk = scenario.get("risk", {}) if isinstance(scenario, Mapping) else {}
    return {
        "capture_id": capture.capture_id,
        "failed_gate": failed_gate,
        "v2_failed_gate": failed_gate,
        "approved": bool(decision.get("approved")),
        "decision": decision.get("decision"),
        "trade_mode": decision.get("trade_mode"),
        "stop_distance_percent": risk.get("stop_distance_percent"),
        "adaptive_scalp_shadow": dict(capture.adaptive_scalp_shadow or {}),
        "candle_patterns_5m": list(five.get("patterns", []) or []),
        "candle_patterns_15m": list(fifteen.get("patterns", []) or []),
    }


class _VenueLab:
    def __init__(
        self,
        *,
        venue: str,
        stream: Any,
        symbols: list[str],
        database_url: str,
        owns_stream: bool = True,
        initial_cash: float,
        fee_rate: float,
        warmup_client: Any = None,
        scan_batch_size: int = 8,
        monitor_only: bool = False,
        state_connect_factory: Any = None,
        outcome_connect_factory: Any = None,
        telegram_notifier: Callable[[str], Any] | None = None,
    ) -> None:
        self.venue = venue
        self.telegram_notifier = telegram_notifier
        self.monitor_only = bool(monitor_only)
        self.monitor_candidates = 0
        self.stream = stream
        self.owns_stream = bool(owns_stream)
        self.requested_symbols = tuple(str(s).upper() for s in symbols)
        self.ticker_supported_symbols = self.requested_symbols if warmup_client is None else ()
        self.symbols = self.requested_symbols
        self.unsupported_symbols: tuple[str, ...] = ()
        self.warmup_incomplete_symbols: tuple[str, ...] = ()
        self.universe_ready = warmup_client is None
        self.warmup_error: str | None = None
        self.warmup_seeded_series = 0
        self.warmup_expected_series = len(self.symbols) * len(_INTERVALS)
        self.scan_batch_size = max(1, int(scan_batch_size))
        self.configured_scan_batch_size = self.scan_batch_size
        self.scan_cursor = 0
        self.latest_scores: dict[str, dict[str, Any]] = {}
        self.latest_score_observed_at: dict[str, float] = {}
        self._scan_event_sequence = 0
        self.cycles = 0
        self.scored_symbols = 0
        self.entry_candidates = 0
        self.entry_allowed = 0
        self.entry_blocked: dict[str, int] = {}
        self.pause_new_entries = False
        self.last_cycle_at: float | None = None
        self.last_cycle_seconds = 0.0
        self.last_error: str | None = None
        self.persistence_error: str | None = None
        self.outcome_persistence_error: str | None = None
        self.warmup_client = warmup_client
        self.ticker_transport = "WEBSOCKET"
        self._ticker_poller: VenueTickerPoller | None = None
        ticker_mode = str(os.getenv("PAPER_HOSTED_LAB_TICKER_TRANSPORT", "rest_poll")).strip().upper()
        ticker_fetcher = getattr(self.warmup_client, "fetch_ticker", None)
        ticker_mode_setter = getattr(self.stream, "set_ticker_websocket_enabled", None)
        ticker_publisher = getattr(self.stream, "publish_ticker", None)
        if (
            self.venue in {"BYBIT", "OKX"}
            and ticker_mode in {"REST", "REST_POLL"}
            and callable(ticker_fetcher)
            and callable(ticker_mode_setter)
            and callable(ticker_publisher)
        ):
            try:
                # MAIN-hosted BYBIT/OKX labs run beside the authoritative bot
                # on Render. Keep this REST fallback aligned with the validated
                # 30-second low-egress cadence; ticker freshness accepts <=60s.
                ticker_poll_interval = float(
                    os.getenv("PAPER_HOSTED_LAB_TICKER_POLL_INTERVAL_SECONDS", "30")
                )
            except (TypeError, ValueError):
                ticker_poll_interval = 30.0
            ticker_poll_interval = max(5.0, min(30.0, ticker_poll_interval))
            ticker_mode_setter(False)
            self._ticker_poller = VenueTickerPoller(
                venue=self.venue,
                client=self.warmup_client,
                stream=self.stream,
                symbols=self.requested_symbols,
                interval_seconds=ticker_poll_interval,
            )
            self.ticker_transport = "REST_POLL"
        self._warmup_started = False
        self._warmup_stop = threading.Event()
        self._warmup_cancelled = False
        self._warmup_thread: threading.Thread | None = None
        self._last_state_save_attempt_slot = int(
            time.time() // _PAPER_LAB_STATE_CHECKPOINT_INTERVAL_SECONDS
        )
        self._last_state_save_attempt_at = 0.0
        self._reported_closed_ids: set[str] = set()
        self._lock = threading.RLock()

        self.adapter = PaperExecutionAdapter(initial_cash=initial_cash, fee_rate=fee_rate)
        self.repository = PositionRepository()
        self.state = None
        if self.monitor_only:
            # Resource measurement must not create or modify evidence rows.
            # Start with an empty, transient Paper account and keep all stores
            # disconnected until a separately approved Paper phase.
            restored = False
            self.outcomes = _DisabledEvidenceStore(max_records=10_000)
            self.entry_captures = _DisabledEvidenceStore(max_records=2_000)
            self.scan_events = _DisabledEvidenceStore(max_records=50_000)
        else:
            if not database_url:
                raise ValueError("database_url is required outside monitor-only mode")
            self.state = PostgresPaperLabState(
                database_url,
                venue=venue,
                connect_factory=state_connect_factory,
            )
            restored = self.state.load_into(
                self.adapter,
                self.repository,
                require_existing=_bool_env(
                    "PAPER_HOSTED_LAB_REQUIRE_EXISTING_STATE", False
                ),
            )
            self.outcomes = PostgresEvidenceStore(
                database_url,
                evidence_type=f"PAPER_OUTCOME_{venue}_HOSTED_LAB",
                max_records=10_000,
                connect_factory=outcome_connect_factory,
                compress_fields=(
                    "market_data_alignment",
                    "exit_protection",
                    "entry_decision_chain",
                    "entry_economics",
                    "entry_v2",
                    "brain",
                    "strategy",
                    "regime",
                    "freshness_5m",
                    "entry_forensics",
                ),
            )
            self.entry_captures = PostgresEvidenceStore(
                database_url,
                evidence_type=f"ENTRY_V2_CAPTURE_{venue}_HOSTED_LAB",
                max_records=2_000,
                connect_factory=outcome_connect_factory,
                compress_fields=(
                    "legacy_result",
                    "entry_scenario",
                    "adaptive_scalp_shadow",
                    "closed_candle_windows",
                ),
            )
            # Keep ordered BTC Recovery inputs independently from entry and
            # outcome evidence. This audit stream never influences trading.
            self.scan_events = PostgresEvidenceStore(
                database_url,
                evidence_type=f"PAPER_LAB_SCAN_EVENT_{venue}_HOSTED_LAB",
                max_records=50_000,
                connect_factory=outcome_connect_factory,
                compress_fields=("btc_1h_closed_candles", "btc_score_snapshot"),
            )
        self.runtime = ShadowTradeManagerRuntime(
            initial_cash=initial_cash,
            fee_rate=fee_rate,
            execution_adapter=self.adapter,
            position_repository=self.repository,
            # This lab already owns a venue-specific PostgresPaperLabState.
            # Do not attach it to MAIN's RENDER_SERVICE_ID runtime-state key.
            paper_state_store_enabled=False,
        )
        # Each hosted lab must evaluate correlation from its own venue's
        # closed 5m candles. Never borrow MAIN, Binance, or another venue's
        # market history for this gate.
        self.correlation_provider = KlineCorrelationProvider(
            repository=self.repository,
            candle_loader=self._load_correlation_candles,
            lookback_candles=self.runtime.risk_config.correlation.lookback_candles,
        )
        self.runtime.correlation_provider = self.correlation_provider
        self.runtime.risk_gateway.correlation_provider = self.correlation_provider
        logger.info(
            "[HOSTED-PAPER-CORRELATION] venue=%s enabled=%s threshold=%.2f lookback=%d provider=%s",
            self.venue,
            self.runtime.risk_config.options.enable_correlation_control
            and self.runtime.risk_config.correlation.enabled,
            self.runtime.risk_config.correlation.maximum_correlation,
            self.runtime.risk_config.correlation.lookback_candles,
            type(self.correlation_provider).__name__,
        )
        # The MAIN runtime installs this lane-aware account view so Part-6
        # enforces the separate 15-SCALP / 10-SWING ceilings correctly.
        # Mirror that composition independently for each venue portfolio.
        original_portfolio_snapshot = self.runtime.portfolio_provider.snapshot

        def lane_aware_portfolio_snapshot():
            snapshot = original_portfolio_snapshot()
            active = self.repository.get_open_positions()
            scalp_count = sum(
                1
                for position in active
                if str(position.entry_metadata.get("trade_mode", "SWING")).upper() == "SCALP"
            )
            swing_count = sum(
                1
                for position in active
                if str(position.entry_metadata.get("trade_mode", "SWING")).upper() == "SWING"
            )
            return replace(
                snapshot,
                scalp_open_positions=scalp_count,
                swing_open_positions=swing_count,
            )

        self.runtime.portfolio_provider.snapshot = lane_aware_portfolio_snapshot
        self.brain = GuardedBrainAuthority()
        original_execute_decision = self.runtime.facade.execute_decision
        self.runtime.facade.execute_decision = (
            lambda position_id, decision: self._execute_decision_with_stop_fill(
                original_execute_decision, position_id, decision
            )
        )
        # Exit-watchdog regime observations must use this venue's own scored
        # breadth; they must never read MAIN's Binance market snapshot.
        self.runtime.exit_watchdog.brain_market_regime_provider = (
            lambda _symbol: derive_market_breadth(self.latest_scores).regime
            if self.latest_scores else "TRANSITION"
        )
        # Outcome writes are idempotent by position_id in Postgres. Do not
        # load the full historical outcome table into RAM during startup.
        # A duplicate append returns False without last_error and is treated
        # as already persisted by _persist_new_outcomes().
        self._reported_closed_ids: set[str] = set()
        # In Paper mode, initialize the durable account state before exposing the lab.
        if not restored:
            self._save_state(force=True)
        logger.info(
            "[HOSTED-PAPER-LAB] initialized venue=%s restored=%s cash=%.2f positions=%d",
            venue,
            restored,
            self.adapter.balance.cash,
            self.repository.count(),
        )

    def start(self, *, start_warmup: bool = True) -> None:
        # The Binance feed is owned by MAIN and is shared read-only with this
        # lab. Bybit and OKX streams are owned by their respective lab objects.
        if self.stream is not None and self.owns_stream:
            self.stream.start()
        if start_warmup:
            self._start_cold_warmup()

    def _start_cold_warmup(self) -> None:
        if self.warmup_client is None or self._warmup_started:
            return
        self._warmup_started = True
        self._warmup_thread = threading.Thread(
            target=self._seed_history,
            daemon=True,
            name=f"{self.venue.lower()}-paper-lab-warmup",
        )
        self._warmup_thread.start()

    def _mark_warmup_cancelled(self) -> None:
        self._warmup_cancelled = True
        self.universe_ready = False
        self.warmup_error = "WARMUP_CANCELLED"
        self.last_error = self.warmup_error
        logger.info(
            "[HOSTED-PAPER-LAB-WARMUP] cancelled venue=%s; no further REST history is seeded",
            self.venue,
        )

    def _seed_history(self) -> None:
        seeded = 0
        failed = 0
        if self._warmup_stop.is_set():
            self._mark_warmup_cancelled()
            return
        # Check the exchange's current public Spot ticker universe once. This
        # prevents one unsupported or delisted symbol from blocking breadth
        # readiness for the entire venue. No trading/private API is involved.
        try:
            listing = self.warmup_client.fetch_tickers(self.requested_symbols)
            if self._warmup_stop.is_set():
                self._mark_warmup_cancelled()
                return
            supported = tuple(
                symbol
                for symbol in self.requested_symbols
                if isinstance(listing, Mapping)
                and isinstance(listing.get(symbol), Mapping)
                and float(listing[symbol].get("lastPrice") or 0.0) > 0.0
            )
        except Exception as exc:
            if self._warmup_stop.is_set():
                self._mark_warmup_cancelled()
                return
            self.warmup_error = f"SYMBOL_PREFLIGHT_{type(exc).__name__}"
            self.last_error = self.warmup_error
            self.universe_ready = False
            logger.error(
                "[HOSTED-PAPER-LAB-PREFLIGHT] venue=%s failed=%s; new entries disabled",
                self.venue,
                self.warmup_error,
            )
            return

        self.ticker_supported_symbols = supported
        self.unsupported_symbols = tuple(
            symbol for symbol in self.requested_symbols if symbol not in set(supported)
        )
        self.warmup_expected_series = len(supported) * len(_INTERVALS)
        if not supported or "BTCUSDT" not in supported:
            self.symbols = ()
            self.warmup_error = "BTCUSDT_OR_SPOT_UNIVERSE_UNAVAILABLE"
            self.last_error = self.warmup_error
            self.universe_ready = False
            logger.error(
                "[HOSTED-PAPER-LAB-PREFLIGHT] venue=%s supported=%d/%d btc_available=%s; "
                "new entries disabled unsupported=%s",
                self.venue,
                len(supported),
                len(self.requested_symbols),
                "BTCUSDT" in supported,
                ",".join(self.unsupported_symbols),
            )
            return

        if self._ticker_poller is not None:
            # Seed immediate prices from the one-time preflight response, then
            # refresh each supported symbol through its targeted REST endpoint.
            for symbol in supported:
                ticker = listing.get(symbol)
                if isinstance(ticker, Mapping):
                    self.stream.publish_ticker(ticker, transport="REST_PREFLIGHT")
            self._ticker_poller.set_symbols(supported)
            self._ticker_poller.start()
            logger.info(
                "[HOSTED-PAPER-LAB-TICKER] venue=%s transport=REST_POLL symbols=%d "
                "interval_seconds=%.1f websocket_ticker_topics=0",
                self.venue,
                len(supported),
                self._ticker_poller.interval_seconds,
            )

        self.universe_ready = False
        if self.unsupported_symbols:
            logger.warning(
                "[HOSTED-PAPER-LAB-PREFLIGHT] venue=%s supported=%d/%d unsupported=%s",
                self.venue,
                len(supported),
                len(self.requested_symbols),
                ",".join(self.unsupported_symbols),
            )
        # One bounded cold-start seed per venue. Candle WebSockets own ongoing
        # OHLC updates; REST-poll mode refreshes only symbol-scoped ticker snapshots.
        warm_symbols: list[str] = []
        incomplete_symbols: list[str] = []
        for symbol in self.ticker_supported_symbols:
            if self._warmup_stop.is_set():
                self._mark_warmup_cancelled()
                return
            symbol_ready = True
            for interval in _INTERVALS:
                if self._warmup_stop.is_set():
                    self._mark_warmup_cancelled()
                    return
                try:
                    rows = self.warmup_client.fetch_klines(
                        symbol, interval, _HISTORY_LIMITS[interval]
                    )
                    # Shutdown may have been requested while the public REST
                    # request was in flight. Never seed its response into a
                    # stream that is being closed.
                    if self._warmup_stop.is_set():
                        self._mark_warmup_cancelled()
                        return
                    count = self.stream.seed_kline_history(symbol, interval, rows or [])
                    if count >= _REQUIRED_HISTORY[interval]:
                        seeded += 1
                    else:
                        failed += 1
                        symbol_ready = False
                except Exception as exc:
                    if self._warmup_stop.is_set():
                        self._mark_warmup_cancelled()
                        return
                    failed += 1
                    symbol_ready = False
                    logger.warning(
                        "[HOSTED-PAPER-LAB-WARMUP] venue=%s symbol=%s interval=%s error=%s",
                        self.venue,
                        symbol,
                        interval,
                        type(exc).__name__,
                    )
                if self._warmup_stop.wait(0.15):
                    self._mark_warmup_cancelled()
                    return
            if symbol_ready:
                warm_symbols.append(symbol)
            else:
                incomplete_symbols.append(symbol)

        self.symbols = tuple(warm_symbols)
        self.warmup_incomplete_symbols = tuple(incomplete_symbols)
        self.warmup_seeded_series = seeded
        self.warmup_expected_series = len(self.ticker_supported_symbols) * len(_INTERVALS)
        if failed:
            self.warmup_error = f"INCOMPLETE_COLD_START_HISTORY_{failed}_SERIES"
        self.universe_ready = bool(self.symbols) and "BTCUSDT" in self.symbols
        if not self.universe_ready:
            self.last_error = "BTCUSDT_HISTORY_NOT_READY"
            self.warmup_error = self.warmup_error or self.last_error
        logger.info(
            "[HOSTED-PAPER-LAB-WARMUP] venue=%s seeded_series=%d/%d incomplete=%d "
            "scoring_symbols=%d/%d unsupported=%s incomplete_symbols=%s",
            self.venue,
            seeded,
            self.warmup_expected_series,
            failed,
            len(self.symbols),
            len(self.ticker_supported_symbols),
            ",".join(self.unsupported_symbols) or "NONE",
            ",".join(self.warmup_incomplete_symbols) or "NONE",
        )

    def _load_correlation_candles(self, symbol: str) -> list[dict[str, Any]]:
        """Load correlation history only from this lab's own venue stream."""
        if self.stream is None:
            return []
        lookback = int(self.runtime.risk_config.correlation.lookback_candles)
        limit = max(_HISTORY_LIMITS["5m"], lookback + 2)
        return self.stream.get_kline_history(str(symbol).upper(), "5m", limit)

    def _frames(self, symbol: str) -> dict[str, list[dict[str, Any]]]:
        return {
            interval: self.stream.get_kline_history(
                symbol, interval, _HISTORY_LIMITS[interval]
            )
            for interval in _INTERVALS
        }

    def _ticker_is_fresh(self, ticker: Mapping[str, Any], now: float) -> bool:
        try:
            received = float(ticker.get("received_at") or 0.0)
        except (TypeError, ValueError):
            return False
        return received > 0.0 and max(0.0, now - received) <= 60.0

    def _frames_are_ready(self, frames: Mapping[str, list[dict[str, Any]]], now: float) -> bool:
        for interval, minimum in _REQUIRED_HISTORY.items():
            rows = frames.get(interval) or []
            if len(rows) < minimum:
                return False
            latest = rows[-1]
            try:
                received = float(latest.get("received_at") or 0.0)
            except (TypeError, ValueError):
                return False
            if received <= 0.0 or max(0.0, now - received) > 180.0:
                return False
        return True

    def _btc_crash_state(self, now: float) -> tuple[bool, bool, float | None]:
        """Return (context_ready, crashing, drop_percent) from this venue's BTC feed."""
        rows = self.stream.get_kline_history("BTCUSDT", "1h", 60)
        if not rows:
            return False, False, None
        try:
            current_time = float(now)
            received = float(rows[-1].get("received_at") or 0.0)
        except (TypeError, ValueError, OverflowError, AttributeError):
            return False, False, None
        if (
            not math.isfinite(current_time)
            or current_time <= 0.0
            or not math.isfinite(received)
            or received <= 0.0
            or max(0.0, current_time - received) > 180.0
        ):
            return False, False, None

        now_ms = current_time * 1000.0
        closed: list[Mapping[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            # Explicit exchange confirmation takes precedence over row order.
            # This also removes stale unconfirmed candles left behind after a
            # WebSocket reconnect missed their final confirmation event.
            if (
                ("is_closed" in row and not isinstance(row.get("is_closed"), bool))
                or row.get("is_closed") is False
            ):
                continue
            try:
                close_time = float(row.get("close_time"))
                close_price = float(row.get("close"))
            except (TypeError, ValueError, OverflowError):
                continue
            if (
                not math.isfinite(close_time)
                or close_time <= 0.0
                or close_time >= now_ms
                or not math.isfinite(close_price)
                or close_price <= 0.0
            ):
                continue
            closed.append(row)

        if len(closed) < 3:
            return False, False, None
        recent = closed[-3:]
        recent_high = max(float(row["close"]) for row in recent)
        current = float(recent[-1]["close"])
        drop_percent = (current - recent_high) / recent_high * 100.0
        return True, drop_percent <= -3.0, drop_percent

    @staticmethod
    def _event_float(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    def _closed_btc_1h_event_candles(self, now: float) -> list[dict[str, Any]]:
        """Return the exact last three confirmed BTC 1h closes for audit."""
        if self.stream is None:
            return []
        rows = self.stream.get_kline_history("BTCUSDT", "1h", 60)
        now_ms = float(now) * 1000.0
        closed: list[dict[str, Any]] = []
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            if (
                ("is_closed" in row and not isinstance(row.get("is_closed"), bool))
                or row.get("is_closed") is False
            ):
                continue
            close_time = self._event_float(row.get("close_time"))
            close_price = self._event_float(row.get("close"))
            if (
                close_time is None
                or close_time <= 0.0
                or close_time >= now_ms
                or close_price is None
                or close_price <= 0.0
            ):
                continue
            closed.append({
                "open_time": self._event_float(row.get("open_time")),
                "close_time": close_time,
                "close": close_price,
                "received_at": self._event_float(row.get("received_at")),
                "is_closed": True,
            })
        return closed[-3:]

    def _build_btc_recovery_scan_event(
        self,
        position: Any,
        *,
        now: float,
        ticker: Mapping[str, Any] | None,
        btc_ready: bool,
        btc_crashing: bool,
        btc_drop_percent: float | None,
        protection: Mapping[str, Any] | None,
        evaluation_status: str = "EVALUATED",
        block_reason: str | None = None,
    ) -> dict[str, Any]:
        """Capture venue-local decision inputs without influencing trading."""
        self._scan_event_sequence += 1
        position_id = str(position.position_id)
        current = self._event_float(position.current_price)
        entry = self._event_float(position.entry_price)
        stop = self._event_float(position.stop_loss)
        pnl_percent = (
            (current - entry) / entry * 100.0
            if current is not None and entry is not None and entry > 0.0
            else None
        )
        score = self.latest_scores.get("BTCUSDT", {})
        score = score if isinstance(score, Mapping) else {}
        score_observed_at = self._event_float(
            self.latest_score_observed_at.get("BTCUSDT")
        )
        score_age = float(now) - score_observed_at if score_observed_at is not None else None
        score_snapshot = {
            "swing_score": self._event_float(score.get("swing_score")),
            "swing_signal": str(score.get("swing_signal") or "").upper(),
            "rsi5m": self._event_float(score.get("rsi5m")),
            "swing_reasons": [
                str(reason) for reason in (score.get("swing_reasons") or [])
            ] if isinstance(score.get("swing_reasons") or [], (list, tuple)) else [],
            "mtf_aligned_bullish": bool(score.get("mtf_aligned_bullish")),
        }
        protection_snapshot = dict(protection or {})
        # A fresh venue mark is not enough to evaluate BTC Recovery: the
        # venue-local BTC crash context must also be ready. Keep this as an
        # explicit skipped event rather than mislabeling it as evaluated.
        if evaluation_status == "EVALUATED" and not btc_ready:
            evaluation_status = "SKIPPED_BTC_CONTEXT_UNAVAILABLE"
            block_reason = block_reason or "BTC_CONTEXT_UNAVAILABLE"
        recovery_evaluated = evaluation_status == "EVALUATED"
        recovery_eligible = bool(
            recovery_evaluated
            and btc_ready
            and entry is not None
            and pnl_percent is not None
            and btc_recovery_eligible(
                score_snapshot,
                btc_crashing=btc_crashing,
                pnl_percent=pnl_percent,
                max_drawdown_percent=BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
            )
        )
        stop_condition = bool(
            current is not None and stop is not None and current <= stop
        )
        protection_triggered = bool(protection_snapshot.get("triggered", False))
        ticker_snapshot = None
        if isinstance(ticker, Mapping):
            ticker_snapshot = {
                "lastPrice": self._event_float(ticker.get("lastPrice")),
                "bidPrice": self._event_float(ticker.get("bidPrice")),
                "askPrice": self._event_float(ticker.get("askPrice")),
                "quoteVolume": self._event_float(ticker.get("quoteVolume")),
                "received_at": self._event_float(ticker.get("received_at")),
            }
        event_id = (
            f"{self.venue}:{position_id}:{self.cycles}:"
            f"{self._scan_event_sequence}:{int(float(now) * 1000)}"
        )
        return {
            "schema_version": 1,
            "evidence_type": "PAPER_LAB_SCAN_EVENT",
            "event_kind": "BTC_RECOVERY_SCAN",
            # capture_id takes precedence over position_id in the generic
            # evidence store identity selector, so every scan cycle is kept.
            "capture_id": event_id,
            "record_id": event_id,
            "venue": self.venue,
            "venue_mode": f"{self.venue}_HOSTED_PAPER_LAB",
            "market_data_policy": f"ISOLATED_{self.venue}_WEBSOCKET",
            "cycle_number": int(self.cycles),
            "scan_observed_at": float(now),
            "evaluation_status": str(evaluation_status),
            "block_reason": block_reason,
            "decision_order": [
                "PAPER_PROFIT_PROTECTION",
                "BTC_RECOVERY",
                "PART8_EXIT_WATCHDOG",
            ],
            "position_id": position_id,
            "symbol": str(position.symbol).upper(),
            "position_before_overlays": {
                "status": str(getattr(position.status, "name", position.status)),
                "trade_mode": str(
                    position.entry_metadata.get(
                        "trade_mode", position.metadata.get("trade_mode", "UNKNOWN")
                    )
                ).upper(),
                "entry_price": entry,
                "mark_price": current,
                "stop_loss_before_overlay": stop,
                "highest_price": self._event_float(position.highest_price),
                "max_profit_percent": self._event_float(position.max_profit_percent),
                "pnl_percent": pnl_percent,
                "hold_reason": str(position.hold_reason or ""),
            },
            "venue_ticker_snapshot": ticker_snapshot,
            "btc_feed": {
                "context_ready": bool(btc_ready),
                "crashing": bool(btc_crashing),
                "drop_percent": self._event_float(btc_drop_percent),
                "btc_1h_closed_candles": self._closed_btc_1h_event_candles(now),
            },
            "btc_score_snapshot": score_snapshot,
            "btc_score_observed_at": score_observed_at,
            "btc_score_age_seconds": self._event_float(score_age),
            "paper_profit_protection": {
                **protection_snapshot,
                "triggered": protection_triggered,
                "applied": False,
                "closed_position": False,
            },
            "btc_recovery": {
                "evaluated": recovery_evaluated,
                "eligible": recovery_eligible,
                "current_at_or_below_existing_stop": stop_condition,
                "would_apply_before_part8": bool(
                    recovery_eligible and stop_condition and not protection_triggered
                ),
                "max_drawdown_percent": BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
                "applied": False,
                "emergency_stop": None,
                "skipped_due_profit_protection": False,
            },
            "part8_exit_watchdog": {
                "evaluated": False,
                "position_status_after": None,
                "closed": False,
                "exit_reason": None,
                "exit_price": None,
                "closed_at": None,
                "paper_stop_fill": False,
                "paper_stop_price": None,
                "paper_observed_price_at_trigger": None,
                "paper_stop_reason": None,
                "partial_exit_count": 0,
                "last_partial_exit": None,
                "skip_reason": "PENDING_WATCHDOG_RESULT",
            },
        }

    def _persist_scan_events(self, records: list[dict[str, Any]]) -> None:
        """Append audit events after lifecycle decisions; failures are non-fatal."""
        if not records:
            return
        try:
            append_many = getattr(self.scan_events, "append_many", None)
            if callable(append_many):
                append_many(records)
            else:
                for record in records:
                    self.scan_events.append(record)
            if self.scan_events.last_error:
                logger.warning(
                    "[HOSTED-PAPER-LAB] scan-event persistence failed venue=%s error=%s",
                    self.venue,
                    self.scan_events.last_error,
                )
        except Exception as exc:
            logger.exception(
                "[HOSTED-PAPER-LAB] scan-event writer raised venue=%s error=%s",
                self.venue,
                type(exc).__name__,
            )

    def _attach_part8_exit_results(
        self,
        records: list[dict[str, Any]],
        watchdog_position_ids: set[str],
        *,
        fallback_skip_reason: str | None = None,
    ) -> None:
        """Attach the actual post-watchdog BTC position result to its scan event."""
        for record in records:
            position_id = str(record.get("position_id") or "")
            position = self.repository.get(position_id) if position_id else None
            status_value = getattr(position, "status", None)
            status_name = (
                str(getattr(status_value, "name", status_value))
                if status_value is not None else "MISSING"
            )
            protection = record.get("paper_profit_protection", {})
            protection_closed = bool(
                isinstance(protection, Mapping) and protection.get("closed_position")
            )
            evaluated = bool(position_id in watchdog_position_ids and not protection_closed)
            skip_reason = None
            if not evaluated:
                if protection_closed:
                    skip_reason = "CLOSED_BY_PAPER_PROFIT_PROTECTION"
                else:
                    skip_reason = (
                        fallback_skip_reason or "POSITION_NOT_INCLUDED_IN_PART8_WATCHDOG"
                    )

            raw_exit_metadata = getattr(position, "exit_metadata", None)
            exit_metadata = (
                raw_exit_metadata if isinstance(raw_exit_metadata, Mapping) else {}
            )
            raw_partial_exits = exit_metadata.get("partial_exit_records")
            partial_exits = (
                raw_partial_exits
                if isinstance(raw_partial_exits, list) else []
            )
            last_partial = partial_exits[-1] if partial_exits and isinstance(
                partial_exits[-1], Mapping
            ) else None
            closed_by_watchdog = bool(
                evaluated and status_name == PositionStatus.CLOSED.name
            )
            close_reason = getattr(position, "close_reason", None)
            close_reason_name = str(
                getattr(close_reason, "name", close_reason) or ""
            ).upper()
            record["part8_exit_watchdog"] = {
                "evaluated": evaluated,
                "position_status_after": status_name,
                "closed": closed_by_watchdog,
                "exit_reason": (
                    str(exit_metadata.get("exit_reason") or close_reason_name or "")
                    or None
                ) if closed_by_watchdog else None,
                "exit_price": self._event_float(
                    exit_metadata.get("exit_price")
                ) if closed_by_watchdog else None,
                "closed_at": self._event_float(
                    getattr(position, "closed_at", None)
                ) if closed_by_watchdog else None,
                "paper_stop_fill": bool(
                    evaluated and exit_metadata.get("paper_stop_fill", False)
                ),
                "paper_stop_price": self._event_float(
                    exit_metadata.get("paper_stop_price")
                ) if evaluated else None,
                "paper_observed_price_at_trigger": self._event_float(
                    exit_metadata.get("paper_observed_price_at_trigger")
                ) if evaluated else None,
                "paper_stop_reason": (
                    str(exit_metadata.get("paper_stop_reason") or "") or None
                ) if evaluated else None,
                "partial_exit_count": len(partial_exits) if evaluated else 0,
                "last_partial_exit": ({
                    "quantity": self._event_float(last_partial.get("quantity")),
                    "price": self._event_float(last_partial.get("price")),
                    "closed_at": self._event_float(last_partial.get("closed_at")),
                } if evaluated and last_partial is not None else None),
                "skip_reason": skip_reason,
            }

    def _active_trade_modes(self, symbol: str) -> set[str]:
        active_statuses = {
            PositionStatus.OPEN,
            PositionStatus.HOLD,
            PositionStatus.REVIEW_REQUIRED,
            PositionStatus.PARTIALLY_CLOSED,
        }
        return {
            str(
                position.entry_metadata.get(
                    "trade_mode",
                    position.metadata.get("trade_mode", "SWING"),
                )
            ).upper()
            for position in self.repository.get_by_symbol(symbol)
            if position.status in active_statuses
        }

    def _has_active_lane_position(self, symbol: str, mode: str) -> bool:
        """Mirror MAIN's one-position-per-lane rule."""
        return str(mode or "").upper() in self._active_trade_modes(symbol)

    def _execute_decision_with_stop_fill(
        self,
        original_execute,
        position_id: str,
        decision: PositionExitDecision,
    ):
        """Preserve MAIN's stop/break-even Paper fill attribution per venue."""
        protected_reasons = {
            PositionExitReason.STOP_LOSS,
            PositionExitReason.BREAK_EVEN,
        }
        if decision.reason not in protected_reasons:
            return original_execute(position_id, decision)
        position = self.repository.get(position_id)
        if position is None:
            return original_execute(position_id, decision)
        observed_price = float(position.current_price)
        protected_price = float(position.stop_loss)
        result = original_execute(position_id, decision)
        if result is not None and result.status is PositionStatus.CLOSED:
            result.exit_metadata["paper_stop_fill"] = True
            result.exit_metadata["paper_stop_price"] = protected_price
            result.exit_metadata["paper_observed_price_at_trigger"] = observed_price
            result.exit_metadata["paper_stop_reason"] = decision.reason.name
            self.repository.update(result)
        return result

    def _record_block(self, reason: str) -> None:
        self.entry_blocked[reason] = int(self.entry_blocked.get(reason, 0)) + 1

    def _notify_telegram(self, message: str) -> None:
        """Deliver Paper-lab alerts off the trading cycle; notification failures are non-fatal."""
        notifier = self.telegram_notifier
        if not callable(notifier):
            return

        def deliver() -> None:
            try:
                delivered = notifier(message)
                if delivered is False:
                    logger.warning(
                        "[HOSTED-PAPER-LAB] Telegram notification not delivered venue=%s",
                        self.venue,
                    )
            except Exception:
                logger.exception(
                    "[HOSTED-PAPER-LAB] Telegram notification failed venue=%s",
                    self.venue,
                )

        try:
            threading.Thread(
                target=deliver,
                daemon=True,
                name=f"hosted-paper-lab-telegram-{self.venue.lower()}",
            ).start()
        except Exception:
            logger.exception(
                "[HOSTED-PAPER-LAB] Telegram notification dispatch failed venue=%s",
                self.venue,
            )

    def _notify_paper_open(
        self,
        position: Any,
        *,
        mode: str,
        score: Mapping[str, Any],
    ) -> None:
        score_value = (
            score.get("scalp_score") if mode == "SCALP" else score.get("swing_score")
        )
        message = (
            f"🤖 BOT: {self.venue} PAPER LAB\n"
            f"🏷️ VENUE: {self.venue} SPOT ONLY\n"
            "=== PAPER BUY ===\n"
            f"Symbol: {position.symbol}\n"
            f"Trade Type: {mode}\n"
            f"Score: {float(score_value or 0.0):.0f}/100\n"
            f"Quantity: {float(position.quantity):.12g}\n"
            f"Entry: {float(position.entry_price):.8f}\n"
            f"Stop: {float(position.stop_loss):.8f}\n"
            f"Paper cash: ${float(self.adapter.balance.cash):.2f}\n"
            "PAPER ONLY"
        )
        self._notify_telegram(message)

    def _notify_paper_close(self, evidence: Mapping[str, Any]) -> None:
        message = (
            f"🤖 BOT: {self.venue} PAPER LAB\n"
            f"🏷️ VENUE: {self.venue} SPOT ONLY\n"
            "=== PAPER SELL ===\n"
            f"Symbol: {str(evidence.get('symbol') or 'UNKNOWN')}\n"
            f"Position ID: {str(evidence.get('position_id') or 'UNKNOWN')}\n"
            f"Trade Type: {str(evidence.get('trade_mode') or 'UNKNOWN')}\n"
            f"Reason: {str(evidence.get('close_reason') or 'UNKNOWN')}\n"
            f"Quantity: {float(evidence.get('quantity') or 0.0):.12g}\n"
            f"Entry: {float(evidence.get('entry_price') or 0.0):.8f}\n"
            f"Exit: {float(evidence.get('exit_price') or 0.0):.8f}\n"
            f"Gross P&L: {float(evidence.get('gross_pnl') or 0.0):+.4f}$\n"
            f"Fees: {float(evidence.get('fees') or 0.0):.4f}$\n"
            f"Net P&L: {float(evidence.get('realized_pnl') or 0.0):+.4f}$\n"
            f"Paper cash: ${float(self.adapter.balance.cash):.2f}\n"
            "PAPER ONLY"
        )
        self._notify_telegram(message)

    def _persist_candidate_capture(
        self,
        capture: Any,
        *,
        score: Mapping[str, Any],
        mode: str,
        entry_price: float,
        stop_loss: float,
        economics: Mapping[str, Any],
        decision: str,
        failed_gate: str | None = None,
        brain_record: Any = None,
        position_id: str | None = None,
        market_regime: str | None = None,
    ) -> None:
        """Persist the candidate's exact Entry v2 and final Paper gate evidence."""
        brain = None
        if brain_record is not None:
            brain = {
                "allowed": bool(getattr(brain_record, "allowed", False)),
                "action": str(getattr(brain_record, "brain_action", "") or ""),
                "reason": str(getattr(brain_record, "brain_reason", "") or ""),
                "confidence": float(getattr(brain_record, "brain_confidence", 0.0) or 0.0),
            }
        record = capture.to_dict()
        record.update({
            "venue": self.venue,
            "venue_mode": f"{self.venue}_HOSTED_PAPER_LAB",
            "market_data_policy": f"ISOLATED_{self.venue}_WEBSOCKET",
            "observed_at": time.time(),
            "market_regime": str(market_regime or "UNKNOWN").upper(),
            "candidate": {
                "symbol": str(capture.symbol).upper(),
                "trade_mode": str(mode).upper(),
                "signal": "BUY",
                "score": (
                    score.get("scalp_score")
                    if str(mode).upper() == "SCALP"
                    else score.get("swing_score")
                ),
                "entry_price": float(entry_price),
                "stop_loss": float(stop_loss),
                "market_data_source": self.venue,
                "market_data_transport": (
                    "REST_TICKER_WEBSOCKET_CANDLES"
                    if self.ticker_transport == "REST_POLL"
                    else "WEBSOCKET"
                ),
                "market_regime": str(market_regime or "UNKNOWN").upper(),
            },
            "entry_economics": dict(economics),
            "brain_authority": brain,
            "final_decision": str(decision),
            "failed_gate": failed_gate,
            "position_id": position_id,
        })
        try:
            inserted = self.entry_captures.append(record)
            if not inserted and self.entry_captures.last_error:
                logger.warning(
                    "[HOSTED-PAPER-LAB] entry evidence persistence failed venue=%s "
                    "symbol=%s error=%s",
                    self.venue,
                    capture.symbol,
                    self.entry_captures.last_error,
                )
        except Exception as exc:
            # Candidate evidence is diagnostic-only. It must never bypass or
            # change the Paper entry decision, Risk or execution outcome.
            logger.exception(
                "[HOSTED-PAPER-LAB] entry evidence writer raised venue=%s symbol=%s error=%s",
                self.venue,
                capture.symbol,
                type(exc).__name__,
            )

    def _try_entry(
        self,
        symbol: str,
        ticker: Mapping[str, Any],
        frames: Mapping[str, list[dict[str, Any]]],
        score: dict[str, Any],
        market_regime: str,
    ) -> None:
        modes = _entry_modes(score)
        if not modes:
            return
        self.entry_candidates += 1
        mode = modes[0]
        missing_context = _lane_context_missing(score, mode)
        freshness = audit_5m_entry_freshness(
            candles_5m=list(frames.get("5m") or []),
            captured_at=time.time(),
        )
        if not hosted_paper_entry_freshness_allowed(freshness, mode):
            self._record_block("STALE_ENTRY_DATA")
            logger.info(
                "[HOSTED-PAPER-LAB] entry blocked venue=%s symbol=%s mode=%s "
                "reason=STALE_ENTRY_DATA age_seconds=%s",
                self.venue,
                symbol,
                mode,
                freshness.get("decision_candle_age_seconds"),
            )
            return
        if missing_context:
            self._record_block("BRAIN_CONTEXT_INCOMPLETE")
            logger.warning(
                "[HOSTED-PAPER-LAB] entry blocked venue=%s symbol=%s mode=%s missing=%s",
                self.venue,
                symbol,
                mode,
                ",".join(missing_context),
            )
            return
        price = float(ticker.get("lastPrice") or score.get("price") or 0.0)
        atr = float(score.get("atr") or 0.0)
        if price <= 0.0 or atr <= 0.0:
            self._record_block("INVALID_PRICE_OR_ATR")
            return
        if self._has_active_lane_position(symbol, mode):
            self._record_block(f"EXISTING_VENUE_{mode}_POSITION")
            return
        cooldown_remaining = loss_cooldown_remaining(
            self.repository.get_closed_positions(),
            symbol,
            now=time.time(),
            cooldown_seconds=REENTRY_COOLDOWN_SECONDS,
        )
        if cooldown_remaining > 0.0:
            self._record_block("LOSS_COOLDOWN")
            return

        stop_loss = price - 2.0 * atr
        if stop_loss <= 0.0 or stop_loss >= price:
            self._record_block("INVALID_STOP")
            return

        btc_ready, btc_crashing, btc_drop_percent = self._btc_crash_state(time.time())
        if not btc_ready:
            self._record_block("BTC_GUARD_CONTEXT_UNAVAILABLE")
            return
        if btc_crashing and not (
            mode == "SWING" and strong_bullish_btc_exception(score)
        ):
            self._record_block("BTC_CRASH_GUARD")
            return

        # Risk sizing consumes this venue's own price/ATR snapshot. The
        # runtime is never allowed to size an entry from another exchange.
        self.runtime.update_market(
            symbol,
            price=price,
            bid=float(ticker.get("bidPrice") or price),
            ask=float(ticker.get("askPrice") or price),
            spread_percent=_spread_percent(ticker),
            atr=atr,
            volume_usdt=float(ticker.get("quoteVolume") or 0.0),
            ema100=float(score.get("ema100") or 0.0),
        )

        candidate = dict(score)
        candidate["trade_mode"] = mode
        candidate["signal"] = "BUY"
        candidate["score"] = (
            score.get("scalp_score") if mode == "SCALP" else score.get("swing_score")
        )
        target_rr = calculate_target_rr(
            trade_mode=mode,
            entry_price=price,
            stop_loss=stop_loss,
            candles_by_timeframe=frames,
        )
        stop_distance = (price - stop_loss) / price * 100.0
        spread = _spread_percent(ticker)
        facts = EntryV2MarketFacts(
            legacy_result=candidate,
            candles_5m=frames["5m"],
            candles_15m=frames["15m"],
            candles_1h=frames["1h"],
            candles_4h=frames["4h"],
            stop_distance_percent=stop_distance,
            reward_risk=target_rr.reward_risk,
            spread_percent=spread,
            target_price=target_rr.target_price,
            target_source=target_rr.target_source,
            target_status=target_rr.status,
            btc_guard="PASS",
        )
        capture = capture_entry_v2(symbol, facts)
        v2_shadow = _entry_v2_shadow(capture)
        economics = paper_entry_economics(
            trade_mode=mode,
            entry_price=price,
            stop_loss=stop_loss,
            target_price=target_rr.target_price,
            target_status=target_rr.status,
            reward_risk=target_rr.reward_risk,
            fee_rate=self.adapter.fee_rate,
        )
        if not economics.get("approved", False):
            failed_gate = str(economics.get("reason") or "ENTRY_ECONOMICS_REJECTED")
            self._persist_candidate_capture(
                capture,
                score=score,
                mode=mode,
                entry_price=price,
                stop_loss=stop_loss,
                economics=economics,
                decision="REJECTED_ENTRY_ECONOMICS",
                failed_gate=failed_gate,
                market_regime=market_regime,
            )
            self._record_block(failed_gate)
            return

        brain_record = self.brain.evaluate_entry(
            symbol,
            candidate,
            trade_mode=mode,
            market_regime=market_regime,
            existing_position=False,
            capture_id=capture.capture_id,
            entry_v2_shadow=v2_shadow,
        )
        if not brain_record.allowed:
            failed_gate = str(brain_record.brain_reason or "BRAIN_REJECTED")
            self._persist_candidate_capture(
                capture,
                score=score,
                mode=mode,
                entry_price=price,
                stop_loss=stop_loss,
                economics=economics,
                decision="REJECTED_BRAIN_AUTHORITY",
                failed_gate=failed_gate,
                brain_record=brain_record,
                market_regime=market_regime,
            )
            self._record_block(failed_gate)
            return

        # Preserve the exact Entry v2 capture through the Trade Manager
        # lifecycle boundary so the closed Paper outcome can be joined to its
        # immutable candidate decision without relying on a later lookup.
        self.runtime.last_entry_diagnostics.setdefault(symbol, {})[
            "entry_v2_shadow"
        ] = v2_shadow
        # Keep a pre-entry rollback point. Paper Execution is synchronous;
        # a position is only counted as opened after the account and repository
        # snapshot is durably committed for this venue.
        pre_entry_account = self.adapter.export_snapshot()
        pre_entry_positions = self.repository.export_snapshot()
        pre_entry_orders = dict(getattr(self.adapter, "orders", {}) or {})
        position = self.runtime.open_position(
            symbol,
            price,
            stop_loss,
            trade_mode=mode,
            strategy_snapshot=deepcopy(score),
            strategy_snapshot_captured_at=time.time(),
        )
        if position is None:
            trace = self.runtime.last_entry_diagnostics.get(symbol, {}) or {}
            failed_gate = str(trace.get("result") or "TRADE_MANAGER_REJECTED")
            self._persist_candidate_capture(
                capture,
                score=score,
                mode=mode,
                entry_price=price,
                stop_loss=stop_loss,
                economics=economics,
                decision="REJECTED_TRADE_MANAGER",
                failed_gate=failed_gate,
                brain_record=brain_record,
                market_regime=market_regime,
            )
            self._record_block(failed_gate)
            return

        metadata = {
            "trade_mode": mode,
            "venue_mode": f"{self.venue}_HOSTED_PAPER_LAB",
            "market_data_policy": f"ISOLATED_{self.venue}_WEBSOCKET",
            "market_data_source": self.venue,
            "execution_market_data_source": self.venue,
            "entry_v2_capture_id": capture.capture_id,
            "brain_reason": brain_record.brain_reason,
            "entry_reward_risk": target_rr.reward_risk,
            "entry_target_price": target_rr.target_price,
            "entry_target_status": target_rr.status,
        }
        position.entry_metadata.update(metadata)
        position.metadata.update(metadata)
        position.entry_metadata["brain_authority"] = {
            "allowed": brain_record.allowed,
            "reason": brain_record.brain_reason,
            "confidence": brain_record.brain_confidence,
        }
        self.repository.update(position)
        if not self._save_state(force=True):
            # Roll back the synchronous Paper fill if the account/position
            # state cannot be committed. Retry writing the pre-entry snapshot
            # to reconcile an uncertain commit result, and pause future entries
            # if even the rollback snapshot cannot be persisted.
            rollback_saved = self._rollback_unpersisted_entry(
                pre_entry_account,
                pre_entry_positions,
                pre_entry_orders,
            )
            if not rollback_saved:
                self.pause_new_entries = True
            self._persist_candidate_capture(
                capture,
                score=score,
                mode=mode,
                entry_price=price,
                stop_loss=stop_loss,
                economics=economics,
                decision="REJECTED_STATE_PERSISTENCE",
                failed_gate="PAPER_LAB_STATE_NOT_DURABLE",
                brain_record=brain_record,
                market_regime=market_regime,
            )
            self._record_block("PAPER_LAB_STATE_NOT_DURABLE")
            return

        self._persist_candidate_capture(
            capture,
            score=score,
            mode=mode,
            entry_price=price,
            stop_loss=stop_loss,
            economics=economics,
            decision="PAPER_POSITION_OPENED",
            brain_record=brain_record,
            position_id=str(position.position_id),
            market_regime=market_regime,
        )
        self.entry_allowed += 1
        logger.info(
            "[HOSTED-PAPER-LAB] OPEN venue=%s symbol=%s mode=%s score=%s price=%.8f stop=%.8f",
            self.venue,
            symbol,
            mode,
            score.get("scalp_score") if mode == "SCALP" else score.get("swing_score"),
            price,
            stop_loss,
        )
        self._notify_paper_open(position, mode=mode, score=score)

    def _update_positions(self, now: float) -> None:
        # Positions are marked only with this venue's own ticker. No Binance
        # price is ever passed into a Bybit/OKX Trade Manager runtime.
        active_positions = list(self.repository.get_open_positions())
        all_position_prices_fresh = True
        ticker_snapshots: dict[str, Mapping[str, Any] | None] = {}
        for position in active_positions:
            position_key = str(position.position_id)
            ticker = self.stream.get_latest_ticker(position.symbol)
            if not isinstance(ticker, Mapping) or not self._ticker_is_fresh(ticker, now):
                ticker_snapshots[position_key] = (
                    dict(ticker) if isinstance(ticker, Mapping) else None
                )
                all_position_prices_fresh = False
                continue
            price = float(ticker.get("lastPrice") or 0.0)
            ticker_snapshots[position_key] = dict(ticker)
            if price <= 0.0:
                all_position_prices_fresh = False
                continue
            score = self.latest_scores.get(position.symbol, {})
            self.runtime.update_market(
                position.symbol,
                price=price,
                bid=float(ticker.get("bidPrice") or price),
                ask=float(ticker.get("askPrice") or price),
                spread_percent=_spread_percent(ticker),
                atr=float(score.get("atr") or 0.0),
                volume_usdt=float(ticker.get("quoteVolume") or 0.0),
                ema100=float(score.get("ema100") or 0.0),
            )
        scan_events: list[dict[str, Any]] = []
        if active_positions and all_position_prices_fresh:
            changed_by_overlay = False
            btc_ready, btc_crashing, btc_drop = self._btc_crash_state(now)

            # Mirror MAIN's profit-protection overlay before the Part-8
            # watchdog. Each decision uses this lab's own venue mark price.
            for position in list(self.repository.get_open_positions()):
                current = float(position.current_price)
                if current <= 0.0 or position.entry_price <= 0.0:
                    continue
                if record_profit_protection_net_floor_shadow(
                    position, self.runtime.facade.calculator
                ):
                    self.repository.update(position)
                    shadow_trial = position.metadata.get("paper_profit_protection_shadow", {})
                    logger.info(
                        "[PAPER-PROFIT-PROTECTION-SHADOW] %s",
                        json.dumps(
                            {
                                "venue": self.venue,
                                "position_id": str(position.position_id),
                                "symbol": str(position.symbol).upper(),
                                "trade_mode": str(position.entry_metadata.get("trade_mode", "UNKNOWN")).upper(),
                                "status": shadow_trial.get("status"),
                                "triggered": shadow_trial.get("triggered"),
                                "current_gain_percent": shadow_trial.get("current_gain_percent"),
                                "peak_gain_percent": shadow_trial.get("peak_gain_percent"),
                                "retrace_percent": shadow_trial.get("retrace_percent"),
                                "net_pnl_estimate_after_fees": shadow_trial.get("net_pnl_estimate_after_fees"),
                                "exit_price": shadow_trial.get("exit_price"),
                                "reason": shadow_trial.get("reason"),
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    )
                    changed_by_overlay = True
                protection = profit_protection_snapshot(
                    entry_price=position.entry_price,
                    current_price=current,
                    highest_price=position.highest_price,
                    max_profit_percent=position.max_profit_percent,
                )
                scan_event = None
                if str(position.symbol).upper() == "BTCUSDT":
                    scan_event = self._build_btc_recovery_scan_event(
                        position,
                        now=now,
                        ticker=ticker_snapshots.get(str(position.position_id)),
                        btc_ready=btc_ready,
                        btc_crashing=btc_crashing,
                        btc_drop_percent=btc_drop,
                        protection=protection,
                    )
                if protection.get("triggered"):
                    detail = {
                        "position_id": str(position.position_id),
                        "symbol": str(position.symbol).upper(),
                        "trade_mode": str(
                            position.entry_metadata.get("trade_mode", "UNKNOWN")
                        ).upper(),
                        **protection,
                    }
                    position.metadata["paper_profit_protection_detail"] = detail
                    decision = PositionExitDecision(
                        True,
                        PositionExitReason.TRAILING_STOP,
                        current,
                        "Paper Protection: calibrated profitable retracement before TP",
                    )
                    result = self.runtime.facade.execute_decision(
                        position.position_id, decision
                    )
                    closed_by_protection = bool(
                        result is not None and result.status is PositionStatus.CLOSED
                    )
                    if closed_by_protection:
                        result.exit_metadata["paper_profit_protection"] = True
                        result.exit_metadata["paper_profit_protection_detail"] = detail
                        self.repository.update(result)
                        changed_by_overlay = True
                    if scan_event is not None:
                        scan_event["paper_profit_protection"]["applied"] = True
                        scan_event["paper_profit_protection"]["closed_position"] = (
                            closed_by_protection
                        )
                        scan_event["btc_recovery"]["skipped_due_profit_protection"] = True
                        scan_events.append(scan_event)
                    continue

                # MAIN's BTC recovery overlay is restricted to BTCUSDT and is
                # evaluated only with this lab's own fresh BTC signal/price.
                if str(position.symbol).upper() != "BTCUSDT" or not btc_ready:
                    if scan_event is not None:
                        scan_events.append(scan_event)
                    continue
                score = self.latest_scores.get("BTCUSDT", {})
                pnl_percent = (
                    (current - position.entry_price) / position.entry_price * 100.0
                )
                eligible = btc_recovery_eligible(
                    score,
                    btc_crashing=btc_crashing,
                    pnl_percent=pnl_percent,
                    max_drawdown_percent=BTC_RECOVERY_MAX_DRAWDOWN_PERCENT,
                )
                if not eligible or current > position.stop_loss:
                    if scan_event is not None:
                        scan_events.append(scan_event)
                    continue
                emergency_stop = btc_recovery_stop(position.entry_price)
                position.metadata["initial_stop_loss"] = float(
                    position.metadata.get("initial_stop_loss", position.stop_loss)
                )
                position.stop_loss = emergency_stop
                position.status = PositionStatus.HOLD
                position.entered_hold_at = position.entered_hold_at or time.time()
                position.hold_reason = "BTC_RECOVERY_OVERLAY"
                position.metadata["paper_risk_overlay"] = "BTC_RECOVERY"
                position.metadata["btc_recovery_emergency_stop"] = emergency_stop
                self.repository.update(position)
                if scan_event is not None:
                    scan_event["btc_recovery"]["applied"] = True
                    scan_event["btc_recovery"]["emergency_stop"] = emergency_stop
                    scan_events.append(scan_event)
                changed_by_overlay = True

            watchdog_positions = list(self.repository.get_open_positions())
            watchdog_position_ids = {
                str(position.position_id) for position in watchdog_positions
            }
            result = self.runtime.run_exit_watchdog() if watchdog_positions else None
            # Attach the actual Part-8 result only after the watchdog has run.
            # This is diagnostic enrichment; it does not feed a later decision.
            self._attach_part8_exit_results(scan_events, watchdog_position_ids)
            # Persist after exit handling so evidence I/O never delays a stop decision.
            self._persist_scan_events(scan_events)
            if (
                changed_by_overlay
                or int(getattr(result, "closed", 0) or 0) > 0
                or int(getattr(result, "exit_signals", 0) or 0) > 0
            ):
                # Persist close, profit protection and recovery transitions
                # immediately; a restart must not restore an older lifecycle.
                self._save_state(force=True)
        elif active_positions:
            # Never execute an exit decision using a stale mark from a prior
            # venue event. Keep the position open until all of this lab's
            # active symbols have fresh prices again.
            self._record_block("EXIT_WATCHDOG_VENUE_PRICE_STALE")
            for position in active_positions:
                if str(position.symbol).upper() != "BTCUSDT":
                    continue
                scan_events.append(self._build_btc_recovery_scan_event(
                    position,
                    now=now,
                    ticker=ticker_snapshots.get(str(position.position_id)),
                    btc_ready=False,
                    btc_crashing=False,
                    btc_drop_percent=None,
                    protection=None,
                    evaluation_status="SKIPPED_STALE_VENUE_MARK",
                    block_reason="EXIT_WATCHDOG_VENUE_PRICE_STALE",
                ))
            self._attach_part8_exit_results(
                scan_events,
                set(),
                fallback_skip_reason="EXIT_WATCHDOG_VENUE_PRICE_STALE",
            )
            self._persist_scan_events(scan_events)

    def _persist_new_outcomes(self) -> None:
        unresolved_error: str | None = None
        closed_positions = list(self.repository.get_closed_positions())
        pending_positions = [
            position
            for position in closed_positions
            if str(position.position_id) not in self._reported_closed_ids
        ]

        # A restored Paper account can contain many closed positions whose
        # outcomes are already durable. Check their compact identity keys in
        # one indexed query before sending full outcome payloads again. This
        # avoids duplicate INSERT attempts and one retention-count query per
        # historical position on every process restart.
        existing_identity_lookup = getattr(self.outcomes, "existing_identity_keys", None)
        if pending_positions and callable(existing_identity_lookup):
            pending_ids = [str(position.position_id) for position in pending_positions]
            existing_ids = existing_identity_lookup(pending_ids)
            if getattr(self.outcomes, "last_error", None) is None:
                self._reported_closed_ids.update(existing_ids)

        for position in pending_positions:
            position_id = str(position.position_id)
            if position_id in self._reported_closed_ids:
                continue
            evidence = build_paper_outcome_evidence(position)
            evidence["venue"] = self.venue
            evidence["venue_mode"] = f"{self.venue}_HOSTED_PAPER_LAB"
            evidence["market_data_policy"] = f"ISOLATED_{self.venue}_WEBSOCKET"
            if self.outcomes.append(evidence):
                self._reported_closed_ids.add(position_id)
                self._notify_paper_close(evidence)
            elif self.outcomes.last_error:
                unresolved_error = str(self.outcomes.last_error)
                logger.error(
                    "[HOSTED-PAPER-LAB] outcome persistence failed venue=%s position=%s error=%s",
                    self.venue,
                    position_id,
                    unresolved_error,
                )
            else:
                # A prior append may have committed before a connection reset.
                self._reported_closed_ids.add(position_id)
        self.outcome_persistence_error = unresolved_error

        cutoff = time.time() - 40.0 * 24.0 * 60.0 * 60.0
        removed = self.repository.prune_terminal_positions(
            older_than_epoch=cutoff,
            persisted_closed_ids=self._reported_closed_ids,
        )
        if removed:
            # Keep the Part-6 daily/weekly/monthly counters aligned with the
            # retained 40-day closed-position window, and bound the id set.
            recent_closed_ids = {
                str(position.position_id)
                for position in self.repository.get_closed_positions()
            }
            self._reported_closed_ids.intersection_update(recent_closed_ids)
            self.runtime.loss_ledger.sync(self.repository.get_closed_positions())
            self._save_state(force=True)
            logger.info(
                "[HOSTED-PAPER-LAB] pruned old terminal positions venue=%s count=%d",
                self.venue,
                len(removed),
            )

    def _compact_order_history(self, *, keep: int = 1000) -> int:
        """Bound the in-memory synchronous Paper order cache.

        Filled/rejected Paper requests are complete at their execution
        boundary; active position and outcome records retain their own order
        identifiers, so old adapter response objects need not accumulate
        forever in this long-running hosted process.
        """
        orders = getattr(self.adapter, "orders", None)
        if not isinstance(orders, dict) or len(orders) <= keep:
            return 0
        retained = dict(list(orders.items())[-max(1, int(keep)):])
        removed = len(orders) - len(retained)
        orders.clear()
        orders.update(retained)
        return removed

    def _rollback_unpersisted_entry(
        self,
        account_snapshot: Mapping[str, Any],
        position_snapshot: Mapping[str, Any],
        order_snapshot: Mapping[str, Any],
    ) -> bool:
        """Restore the pre-entry Paper state when the entry snapshot cannot commit."""
        self.adapter.restore_snapshot(dict(account_snapshot))
        self.adapter.orders = dict(order_snapshot)
        self.repository.restore_snapshot(dict(position_snapshot))
        self.runtime.loss_ledger.sync(self.repository.get_closed_positions())
        return self._save_state(force=True)

    def _save_state(self, *, force: bool = False) -> bool:
        if self.monitor_only:
            return True
        self._compact_order_history()
        now = time.time()
        slot = int(now // _PAPER_LAB_STATE_CHECKPOINT_INTERVAL_SECONDS)
        if not force:
            if self.persistence_error is not None:
                # A failed durable state write is a safety condition, not a
                # routine checkpoint. Retry it at the old 60-second cadence
                # so an open/closed Paper position cannot remain stale for
                # an entire 15-minute checkpoint window.
                if now - self._last_state_save_attempt_at < 60.0:
                    return False
            elif slot <= self._last_state_save_attempt_slot:
                return True
        # Mark attempts before I/O. Forced material Paper transitions still
        # bypass the scheduled cadence and commit immediately.
        self._last_state_save_attempt_slot = max(self._last_state_save_attempt_slot, slot)
        self._last_state_save_attempt_at = now
        try:
            # A False return means the content hash was unchanged, not a
            # persistence error. A successful no-op is still durable.
            self.state.save(self.adapter, self.repository)
            self.persistence_error = None
            return True
        except Exception as exc:
            self.persistence_error = safe_database_error(exc)
            logger.error(
                "[HOSTED-PAPER-LAB] state persistence blocked venue=%s error=%s",
                self.venue,
                self.persistence_error,
            )
            return False

    def process_cycle(
        self,
        now: float | None = None,
        *,
        scan_new_entries: bool = True,
    ) -> None:
        started = time.monotonic()
        current = time.time() if now is None else float(now)
        with self._lock:
            self.cycles += 1
            self.last_cycle_at = current
            stream_state = self.stream.snapshot(now=current) if self.stream else {}
            if not stream_state.get("connected", False):
                self.last_error = str(stream_state.get("last_error") or "WEBSOCKET_NOT_CONNECTED")
            else:
                self.last_error = None

            # Refresh all already-open positions every cycle; only a small
            # rotating slice of the universe is rescored for new entries.
            self._update_positions(current)
            # Reconcile any position closed by this cycle's exit overlays or
            # watchdog before considering another entry. A failed outcome
            # write must block a same-cycle replacement trade.
            self._persist_new_outcomes()
            if not scan_new_entries or not self.universe_ready or not self.symbols:
                if not self.universe_ready:
                    self._record_block("VENUE_SPOT_UNIVERSE_NOT_READY")
                self._save_state()
                self.last_cycle_seconds = round(time.monotonic() - started, 4)
                return

            start = self.scan_cursor
            batch = [
                self.symbols[(start + offset) % len(self.symbols)]
                for offset in range(min(self.scan_batch_size, len(self.symbols)))
            ]
            self.scan_cursor = (start + len(batch)) % max(1, len(self.symbols))
            for symbol in batch:
                ticker = self.stream.get_latest_ticker(symbol) if self.stream else None
                if not isinstance(ticker, Mapping) or not self._ticker_is_fresh(ticker, current):
                    self._record_block("STALE_OR_MISSING_TICKER")
                    continue
                frames = self._frames(symbol)
                if not self._frames_are_ready(frames, current):
                    self._record_block("VENUE_CANDLE_HISTORY_NOT_READY")
                    continue
                score = score_symbol(
                    symbol,
                    ticker,
                    frames["15m"],
                    frames["5m"],
                    frames["1h"],
                    frames["4h"],
                )
                score["market_data_source"] = self.venue
                score["market_data_transport"] = (
                    "REST_TICKER_WEBSOCKET_CANDLES"
                    if self.ticker_transport == "REST_POLL"
                    else "WEBSOCKET"
                )
                self.latest_scores[symbol] = score
                self.latest_score_observed_at[symbol] = current
                self.scored_symbols += 1

            if batch and self.latest_scores:
                breadth_ready = len(self.latest_scores) >= len(self.symbols)
                regime = (
                    derive_market_breadth(self.latest_scores).regime
                    if breadth_ready else "TRANSITION"
                )
                for symbol in batch:
                    score = self.latest_scores.get(symbol)
                    if not isinstance(score, dict):
                        continue
                    ticker = self.stream.get_latest_ticker(symbol) if self.stream else None
                    if not isinstance(ticker, Mapping):
                        continue
                    if _entry_modes(score):
                        if not breadth_ready:
                            self._record_block("VENUE_MARKET_BREADTH_WARMING")
                            continue
                        if self.monitor_only:
                            self.monitor_candidates += 1
                            self._record_block("MONITOR_ONLY_ENTRIES_DISABLED")
                            continue
                        if self.persistence_error:
                            self._record_block("PAPER_LAB_STATE_NOT_DURABLE")
                            continue
                        if self.outcome_persistence_error:
                            self._record_block("PAPER_OUTCOME_NOT_DURABLE")
                            continue
                        if self.pause_new_entries:
                            self._record_block("HOSTED_LAB_RESOURCE_GUARD")
                            continue
                        if not self._ticker_is_fresh(ticker, current):
                            self._record_block("STALE_OR_MISSING_TICKER")
                            continue
                        if not self._frames_are_ready(self._frames(symbol), current):
                            self._record_block("VENUE_CANDLE_HISTORY_NOT_READY")
                            continue
                        self._try_entry(
                            symbol,
                            ticker,
                            self._frames(symbol),
                            score,
                            regime,
                        )

            self._save_state()
            self.last_cycle_seconds = round(time.monotonic() - started, 4)

    def snapshot(self) -> dict[str, Any]:
        stream = self.stream.snapshot() if self.stream else {"available": False}
        account = self.runtime.portfolio_provider.snapshot()
        exposure = self.runtime.risk_config.exposure
        return {
            "venue": self.venue,
            "enabled": True,
            "stream": stream,
            "ticker_transport": self.ticker_transport,
            "ticker_poller": self._ticker_poller.snapshot() if self._ticker_poller is not None else {"enabled": False},
            "requested_symbols": len(self.requested_symbols),
            "ticker_supported_symbols": list(self.ticker_supported_symbols),
            "supported_symbol_count": len(self.ticker_supported_symbols),
            "scoring_symbols": list(self.symbols),
            "scoring_symbol_count": len(self.symbols),
            "unsupported_symbols": list(self.unsupported_symbols),
            "warmup_incomplete_symbols": list(self.warmup_incomplete_symbols),
            "universe_ready": self.universe_ready,
            "warmup_seeded_series": self.warmup_seeded_series,
            "warmup_expected_series": self.warmup_expected_series,
            "warmup_error": self.warmup_error,
            "warmup_cancelled": self._warmup_cancelled,
            "monitor_only": self.monitor_only,
            "monitor_candidates": self.monitor_candidates,
            "cycles": self.cycles,
            "scored_symbols_total": self.scored_symbols,
            "entry_candidates": self.entry_candidates,
            "entry_allowed": self.entry_allowed,
            "new_entries_paused": self.pause_new_entries,
            "entry_blocked": dict(self.entry_blocked),
            "open_positions": int(account.open_positions),
            "open_scalp_positions": int(account.scalp_open_positions),
            "open_swing_positions": int(account.swing_open_positions),
            "closed_positions": len(self.repository.get_closed_positions()),
            "risk_limits": {
                "max_open_positions": int(exposure.max_open_positions),
                "max_scalp_positions": int(exposure.max_scalp_positions),
                "max_swing_positions": int(exposure.max_swing_positions),
            },
            "paper_cash": round(float(self.adapter.balance.cash), 4),
            "last_cycle_seconds": self.last_cycle_seconds,
            "last_error": self.last_error,
            "persistence_error": self.persistence_error,
            "outcome_persistence_error": self.outcome_persistence_error,
            "entry_capture_retention_limit": self.entry_captures.max_records,
            "scan_event_retention_limit": self.scan_events.max_records,
        }

    def cancel_warmup(self) -> None:
        """Stop only the cold-start history worker.

        The venue ticker poller remains active while an existing Paper
        portfolio still needs current prices for position management.
        """
        self._warmup_stop.set()

    def close(self) -> None:
        # Startup can be aborted by the Render memory guard while the cold
        # history worker is inside a public REST call. Signal cancellation
        # first, then let it return before closing the stream/state stores.
        self.cancel_warmup()
        thread = self._warmup_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
            if thread.is_alive():
                logger.warning(
                    "[HOSTED-PAPER-LAB-WARMUP] shutdown wait expired venue=%s; "
                    "the worker will exit after its in-flight REST call",
                    self.venue,
                )
        if self._ticker_poller is not None:
            poller_stopped = self._ticker_poller.stop(join_timeout=2.0)
            if poller_stopped:
                closer = getattr(self.warmup_client, "close", None)
                if callable(closer):
                    closer()
        if self.stream is not None and self.owns_stream:
            self.stream.stop()
        if self.state is not None:
            self.state.close()
        self.outcomes.close()
        self.entry_captures.close()
        self.scan_events.close()


class HostedPaperLabRunner:
    """Optional Paper-only venue lab runner hosted by the MAIN Render process."""

    def __init__(
        self,
        *,
        symbols: list[str],
        binance_stream: Any,
        bybit_stream: Any = None,
        okx_stream: Any = None,
        database_url: str | None = None,
        bybit_client: Any = None,
        okx_client: Any = None,
        initial_cash: float = 1000.0,
        fee_rate: float = 0.001,
        scan_batch_size: int = 4,
        enabled_venues: list[str] | tuple[str, ...] | None = None,
        monitor_only: bool = False,
        connect_factory: Any = None,
        telegram_notifier: Callable[[str], Any] | None = None,
    ) -> None:
        requested_venues = _SUPPORTED_VENUES if enabled_venues is None else tuple(
            str(venue).strip().upper() for venue in enabled_venues
        )
        invalid_venues = sorted(set(requested_venues) - set(_SUPPORTED_VENUES))
        if invalid_venues or not requested_venues:
            raise ValueError(f"invalid hosted Paper lab venues: {invalid_venues or 'EMPTY'}")
        self.enabled_venues = tuple(
            venue for venue in _SUPPORTED_VENUES if venue in set(requested_venues)
        )
        self.monitor_only = bool(monitor_only)
        self.telegram_notifier = telegram_notifier
        if not self.monitor_only and not database_url:
            raise ValueError("PAPER_EVIDENCE_DATABASE_URL is required outside monitor-only mode")
        required_streams = {
            "BINANCE": binance_stream,
            "BYBIT": bybit_stream,
            "OKX": okx_stream,
        }
        missing_streams = [
            venue for venue in self.enabled_venues if required_streams.get(venue) is None
        ]
        if missing_streams:
            raise ValueError(f"missing hosted Paper lab streams: {','.join(missing_streams)}")
        self.enabled = True
        self.start_error: str | None = None
        self._lock = threading.RLock()
        self._last_cycle_seconds = 0.0
        self._cycles = 0
        self._max_memory_mb = 0.0
        self._last_warning = None
        self._cpu_time_last = time.process_time()
        self._wall_time_last = time.monotonic()
        self._cpu_load_percent = 0.0
        self._cpu_usage_cores = 0.0
        self._cpu_hot_cycles = 0
        self._cpu_cool_cycles = 0
        self._cpu_guard_paused = False
        self._cpu_scan_throttled = False
        self.started_venues: list[str] | None = None
        self._monitor_streams_stopped = False
        self._warmup_sequence_stop = threading.Event()
        self._warmup_sequence_thread: threading.Thread | None = None
        self._warmup_sequence_status = "NOT_STARTED"
        self._warmup_sequence_current: str | None = None
        self._warmup_sequence_completed: list[str] = []
        self.labs: dict[str, _VenueLab] = {}
        try:
            if "BINANCE" in self.enabled_venues:
                self.labs["BINANCE"] = _VenueLab(
                    venue="BINANCE",
                    stream=binance_stream,
                    symbols=symbols,
                    database_url=database_url,
                    owns_stream=False,
                    initial_cash=initial_cash,
                    fee_rate=fee_rate,
                    scan_batch_size=scan_batch_size,
                    monitor_only=self.monitor_only,
                    state_connect_factory=connect_factory,
                    outcome_connect_factory=connect_factory,
                    telegram_notifier=self.telegram_notifier,
                )
                self._sample_startup_memory("BINANCE")
            if "BYBIT" in self.enabled_venues:
                self.labs["BYBIT"] = _VenueLab(
                    venue="BYBIT",
                    stream=bybit_stream,
                    symbols=symbols,
                    database_url=database_url,
                    initial_cash=initial_cash,
                    fee_rate=fee_rate,
                    warmup_client=bybit_client,
                    scan_batch_size=scan_batch_size,
                    monitor_only=self.monitor_only,
                    state_connect_factory=connect_factory,
                    outcome_connect_factory=connect_factory,
                    telegram_notifier=self.telegram_notifier,
                )
                self._sample_startup_memory("BYBIT")
            if "OKX" in self.enabled_venues:
                self.labs["OKX"] = _VenueLab(
                    venue="OKX",
                    stream=okx_stream,
                    symbols=symbols,
                    database_url=database_url,
                    initial_cash=initial_cash,
                    fee_rate=fee_rate,
                    warmup_client=okx_client,
                    scan_batch_size=scan_batch_size,
                    monitor_only=self.monitor_only,
                    state_connect_factory=connect_factory,
                    outcome_connect_factory=connect_factory,
                    telegram_notifier=self.telegram_notifier,
                )
                self._sample_startup_memory("OKX")
        except Exception as exc:
            for lab in self.labs.values():
                try:
                    lab.close()
                except Exception:
                    pass
            self.labs.clear()
            self.enabled = False
            self.start_error = safe_database_error(exc)
            logger.error("[HOSTED-PAPER-LABS] disabled during restore: %s", self.start_error)

    def _sample_startup_memory(self, venue: str) -> None:
        self._max_memory_mb = max(self._max_memory_mb, self._memory_mb())
        if self._max_memory_mb >= 400.0:
            raise RuntimeError(
                f"hosted labs startup memory guard after {venue}: "
                f"{self._max_memory_mb:.1f} MB"
            )

    def _apply_resource_shutdown(self, *, status: str = "CANCELLED") -> None:
        """Stop cold-start REST; stop monitor feeds when no positions need management."""
        if status in {"RESOURCE_GUARD", "CPU_GUARD", "ERROR"}:
            self._warmup_sequence_status = status
        elif self._warmup_sequence_status not in {"RESOURCE_GUARD", "CPU_GUARD", "ERROR"}:
            self._warmup_sequence_status = status
        self._warmup_sequence_stop.set()
        for lab in self.labs.values():
            lab.cancel_warmup()
            if self.monitor_only:
                if lab._ticker_poller is not None:
                    lab._ticker_poller.stop()
                if lab.stream is not None and lab.owns_stream:
                    try:
                        lab.stream.stop()
                    except Exception:
                        logger.exception(
                            "[HOSTED-PAPER-LABS] monitor feed shutdown failed venue=%s",
                            lab.venue,
                        )
        if self.monitor_only:
            self._monitor_streams_stopped = True

    def start(self) -> None:
        if not self.enabled or self.started_venues is not None:
            return
        self.started_venues = []
        for venue in self.enabled_venues:
            # Open selected venue feeds first, but do not launch their REST
            # history requests yet. Cold-start warmups are serialized below
            # so two venues cannot spike the small Render CPU quota together.
            self.labs[venue].start(start_warmup=False)
            self.started_venues.append(venue)
            try:
                self._sample_startup_memory(f"{venue}_WEBSOCKET_START")
            except RuntimeError as exc:
                self.start_error = str(exc)
                for lab in self.labs.values():
                    lab.pause_new_entries = True
                self._apply_resource_shutdown(status="RESOURCE_GUARD")
                logger.error("[HOSTED-PAPER-LABS] startup aborted: %s", self.start_error)
                raise
            if self._last_memory_guard():
                for lab in self.labs.values():
                    lab.pause_new_entries = True
                self._apply_resource_shutdown(status="RESOURCE_GUARD")
                self.start_error = (
                    f"startup memory guard after {venue}: "
                    f"{self._max_memory_mb:.1f} MB; later venues were not started"
                )
                logger.error("[HOSTED-PAPER-LABS] %s", self.start_error)
                break

        if not self._warmup_sequence_stop.is_set():
            self._warmup_sequence_status = "RUNNING"
            self._warmup_sequence_thread = threading.Thread(
                target=self._run_sequential_warmups,
                daemon=True,
                name="hosted-paper-lab-warmup-sequencer",
            )
            self._warmup_sequence_thread.start()
        else:
            self._warmup_sequence_status = "CANCELLED"
        logger.warning(
            "[HOSTED-PAPER-LABS] started in MAIN process "
            "mode=%s venues=%s batch_per_venue=%d",
            "MONITOR_ONLY" if self.monitor_only else "PAPER_ONLY",
            ",".join(self.enabled_venues),
            next(iter(self.labs.values())).scan_batch_size,
        )

    def _run_sequential_warmups(self) -> None:
        """Run public REST cold starts one venue at a time to bound CPU peaks."""
        try:
            for venue in self.started_venues or ():
                if self._warmup_sequence_stop.is_set():
                    if self._warmup_sequence_status not in {"RESOURCE_GUARD", "CPU_GUARD", "ERROR"}:
                        self._warmup_sequence_status = "CANCELLED"
                    self._warmup_sequence_current = None
                    return
                if self._last_memory_guard() or self._cpu_guard_paused:
                    self._apply_resource_shutdown(
                        status="RESOURCE_GUARD" if self._last_memory_guard() else "CPU_GUARD"
                    )
                    self._warmup_sequence_current = None
                    return

                lab = self.labs[venue]
                self._warmup_sequence_current = venue
                logger.info(
                    "[HOSTED-PAPER-LABS] sequential warmup start venue=%s index=%d/%d",
                    venue,
                    len(self._warmup_sequence_completed) + 1,
                    len(self.started_venues or ()),
                )
                lab._start_cold_warmup()
                worker = lab._warmup_thread
                while worker is not None and worker.is_alive():
                    worker.join(timeout=0.25)
                    if self._warmup_sequence_stop.is_set():
                        lab.cancel_warmup()
                        worker.join(timeout=2.0)
                        if self._warmup_sequence_status not in {"RESOURCE_GUARD", "CPU_GUARD", "ERROR"}:
                            self._warmup_sequence_status = "CANCELLED"
                        self._warmup_sequence_current = None
                        return
                    if self._last_memory_guard() or self._cpu_guard_paused:
                        self._apply_resource_shutdown(
                            status="RESOURCE_GUARD" if self._last_memory_guard() else "CPU_GUARD"
                        )
                        worker.join(timeout=2.0)
                        self._warmup_sequence_current = None
                        return
                try:
                    self._sample_startup_memory(f"{venue}_WARMUP_COMPLETE")
                except RuntimeError as exc:
                    self.start_error = str(exc)
                    self._apply_resource_shutdown(status="RESOURCE_GUARD")
                    self._warmup_sequence_current = None
                    logger.error("[HOSTED-PAPER-LABS] warmup aborted: %s", self.start_error)
                    return
                if self._last_memory_guard():
                    self._apply_resource_shutdown(status="RESOURCE_GUARD")
                    self._warmup_sequence_current = None
                    return
                if lab._warmup_cancelled:
                    if self._warmup_sequence_status not in {"RESOURCE_GUARD", "CPU_GUARD", "ERROR"}:
                        self._warmup_sequence_status = "CANCELLED"
                    self._warmup_sequence_current = None
                    return
                if not lab.universe_ready:
                    self._warmup_sequence_status = "WARMUP_FAILED"
                    self._warmup_sequence_current = None
                    logger.error(
                        "[HOSTED-PAPER-LABS] warmup failed venue=%s error=%s; "
                        "later venues will not start",
                        venue,
                        lab.warmup_error or lab.last_error or "UNIVERSE_NOT_READY",
                    )
                    return
                self._warmup_sequence_completed.append(venue)
                self._warmup_sequence_current = None
            self._warmup_sequence_status = "COMPLETE"
            logger.info(
                "[HOSTED-PAPER-LABS] sequential warmups complete venues=%s",
                ",".join(self._warmup_sequence_completed) or "NONE",
            )
        except Exception as exc:
            self._warmup_sequence_status = "ERROR"
            self.start_error = safe_database_error(exc)
            self._apply_resource_shutdown(status="ERROR")
            self._warmup_sequence_current = None
            logger.error("[HOSTED-PAPER-LABS] sequential warmup failed error=%s", safe_database_error(exc))

    def process_cycle(self) -> None:
        if not self.enabled:
            return
        started = time.monotonic()
        with self._lock:
            # Manage open positions and rescore a small rotating symbol
            # batch on every venue each MAIN cycle. With the normal 30-second
            # MAIN loop and four symbols per venue, the full 22-symbol universe
            # is revisited about every three minutes per venue.
            scan_enabled = not self._cpu_guard_paused and not self._last_memory_guard()
            cycle_venues = self.started_venues if self.started_venues is not None else list(self.enabled_venues)
            for venue in cycle_venues:
                lab = self.labs[venue]
                try:
                    lab.process_cycle(scan_new_entries=scan_enabled)
                except Exception as exc:
                    lab.last_error = safe_database_error(exc)
                    logger.error("[HOSTED-PAPER-LAB] cycle failed venue=%s error=%s", venue, safe_database_error(exc))
            self._cycles += 1
            self._last_cycle_seconds = round(time.monotonic() - started, 4)
            self._max_memory_mb = max(self._max_memory_mb, self._memory_mb())

            # Render Free provides a small shared CPU allowance. Throttle
            # shadow scoring before it can starve the authoritative MAIN loop.
            cpu_now = time.process_time()
            wall_now = time.monotonic()
            wall_delta = max(0.001, wall_now - self._wall_time_last)
            cpu_delta = max(0.0, cpu_now - self._cpu_time_last)
            self._cpu_time_last = cpu_now
            self._wall_time_last = wall_now
            self._cpu_usage_cores = cpu_delta / wall_delta
            self._cpu_load_percent = round(
                (self._cpu_usage_cores / _CPU_GUARD_BUDGET_CORES) * 100.0,
                2,
            )
            if self._cpu_load_percent >= 80.0:
                self._cpu_hot_cycles += 1
                self._cpu_cool_cycles = 0
            elif self._cpu_load_percent <= 55.0:
                self._cpu_cool_cycles += 1
                self._cpu_hot_cycles = 0
            else:
                self._cpu_hot_cycles = 0
                self._cpu_cool_cycles = 0

            if self._cpu_hot_cycles >= 3 and not self._cpu_scan_throttled:
                self._cpu_scan_throttled = True
                for lab in self.labs.values():
                    lab.scan_batch_size = 1
                logger.error(
                    "[HOSTED-PAPER-LABS] CPU guard throttled scan batch to 1 load=%.1f%%",
                    self._cpu_load_percent,
                )
            if self._cpu_hot_cycles >= 6 and not self._cpu_guard_paused:
                self._cpu_guard_paused = True
                for lab in self.labs.values():
                    lab.pause_new_entries = True
                self._apply_resource_shutdown(status="CPU_GUARD")
                logger.error(
                    "[HOSTED-PAPER-LABS] CPU guard paused new lab entries load=%.1f%%",
                    self._cpu_load_percent,
                )
            if self._cpu_cool_cycles >= 8 and not self._last_memory_guard() and not self._monitor_streams_stopped:
                if self._cpu_scan_throttled:
                    for lab in self.labs.values():
                        lab.scan_batch_size = lab.configured_scan_batch_size
                    self._cpu_scan_throttled = False
                if self._cpu_guard_paused:
                    for lab in self.labs.values():
                        lab.pause_new_entries = False
                    self._cpu_guard_paused = False

            # The memory circuit stops new lab entries, but keeps WebSockets
            # alive so existing Paper positions can still be managed safely.
            if self._max_memory_mb >= 400.0 and self._last_warning is None:
                self._last_warning = "MEMORY_GUARD_NEW_ENTRIES_PAUSED"
                logger.error(
                    "[HOSTED-PAPER-LABS] resource guard activated rss_mb=%.1f; "
                    "new lab entries paused, existing positions remain managed",
                    self._max_memory_mb,
                )
            if self._last_memory_guard():
                for lab in self.labs.values():
                    lab.pause_new_entries = True
                self._apply_resource_shutdown(status="RESOURCE_GUARD")

    def _last_memory_guard(self) -> bool:
        return self._max_memory_mb >= 400.0

    @staticmethod
    def _memory_mb() -> float:
        try:
            import resource
            value = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            # Linux reports KB; macOS reports bytes.
            return value / 1024.0 if value > 10_000 else value / (1024.0 * 1024.0)
        except Exception:
            return 0.0

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "start_error": self.start_error,
            "cycles": self._cycles,
            "last_cycle_seconds": self._last_cycle_seconds,
            "process_max_rss_mb": self._max_memory_mb,
            "memory_guard": self._last_memory_guard(),
            "cpu_usage_cores": round(self._cpu_usage_cores, 4),
            "cpu_plan_limit_cores": _RENDER_FREE_CPU_LIMIT_CORES,
            "cpu_usage_percent_of_plan_limit": round(
                self._cpu_usage_cores / _RENDER_FREE_CPU_LIMIT_CORES * 100.0, 2
            ),
            "cpu_guard_budget_cores": _CPU_GUARD_BUDGET_CORES,
            "cpu_guard_budget_used_percent": self._cpu_load_percent,
            "cpu_scan_throttled": self._cpu_scan_throttled,
            "cpu_guard_paused": self._cpu_guard_paused,
            "mode": "MONITOR_ONLY" if self.monitor_only else "PAPER_ONLY",
            "monitor_only": self.monitor_only,
            "enabled_venues": list(self.enabled_venues),
            "started_venues": list(self.started_venues) if self.started_venues is not None else None,
            "monitor_streams_stopped_by_guard": self._monitor_streams_stopped,
            "warmup_sequence_status": self._warmup_sequence_status,
            "warmup_sequence_current": self._warmup_sequence_current,
            "warmup_sequence_completed": list(self._warmup_sequence_completed),
            "warmup_sequence_order": list(self.started_venues or ()),
            "entry_scan_venues": (
                list(self.started_venues if self.started_venues is not None else self.enabled_venues)
                if self._cycles else []
            ),
            "venues": {
                venue: lab.snapshot()
                for venue, lab in self.labs.items()
            },
        }

    def close(self) -> None:
        self._warmup_sequence_stop.set()
        for lab in self.labs.values():
            lab.cancel_warmup()
        sequence = self._warmup_sequence_thread
        if sequence is not None and sequence is not threading.current_thread():
            sequence.join(timeout=2.0)
            if sequence.is_alive():
                logger.warning(
                    "[HOSTED-PAPER-LABS] warmup sequencer shutdown wait expired"
                )
        for lab in self.labs.values():
            lab.close()


def create_hosted_paper_lab_runner(**kwargs) -> HostedPaperLabRunner | None:
    """Construct only when explicitly enabled; the default MAIN path is unchanged."""
    if not _bool_env("PAPER_HOSTED_VENUE_LABS", False):
        return None
    # A newly enabled hosted experiment is monitor-only unless the separate
    # Paper-entry opt-in is explicitly set after resource capacity is proven.
    kwargs.setdefault(
        "monitor_only",
        not _bool_env("PAPER_HOSTED_LAB_ALLOW_ENTRIES", False),
    )
    try:
        return HostedPaperLabRunner(**kwargs)
    except Exception as exc:
        logger.error("[HOSTED-PAPER-LABS] initialization failed error=%s", safe_database_error(exc))
        # A lab integration failure must never prevent the MAIN Paper bot boot.
        return None


__all__ = ["HostedPaperLabRunner", "create_hosted_paper_lab_runner"]
