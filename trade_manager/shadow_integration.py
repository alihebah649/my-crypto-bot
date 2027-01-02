"""Application composition for Shadow Trading Bot -> Trade Manager.

This module owns wiring only. It does not implement strategy, risk formulas,
or exchange execution. Strategy data is supplied by ``update_market`` and
execution is delegated to the existing core execution adapter through
``CoreExecutionGateway``.
"""
from __future__ import annotations
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import sys
import threading
import time
from copy import deepcopy
from typing import Any, Dict, Optional

from core.account_connection import AccountConnection
from core.execution_adapter import ExecutionAdapter
from core.execution_profile import ExecutionProfile
from core.execution_models import ExecutionSource
from core.paper_execution_adapter import PaperExecutionAdapter
from core.postgres_evidence_store import database_url_from_env, safe_database_error
from core.postgres_paper_runtime_state_store import PostgresPaperRuntimeStateStore
from core.brain_market_regime import derive_market_breadth
from core.paper_execution_telemetry import (
    build_entry_execution_telemetry,
    build_exit_execution_telemetry,
    build_market_snapshot,
)

from .calculator import PositionCalculator
from .controller import PositionController
from .core_execution_gateway import CoreExecutionGateway
from .core_risk_gateway import CoreRiskGateway
from .exit_policy import ExitPolicyPositionRiskManager
from .exit_watchdog import ExitWatchdog, ExitWatchdogResult
from .facade import PositionManagementFacade
from .integration_contracts import RiskSizingRequest
from .models import Position, PositionStatus
from .part6_risk import LossTracker, MarketContext, PortfolioSnapshot, PositionSizeCalculator, RiskConfig, RiskController, SymbolExposure
from .repository import PositionRepository
from .risk_periods import period_keys


@dataclass(slots=True)
class ShadowMarketState:
    price: Dict[str, float] = field(default_factory=dict)
    bid: Dict[str, float] = field(default_factory=dict)
    ask: Dict[str, float] = field(default_factory=dict)
    spread_percent: Dict[str, float] = field(default_factory=dict)
    atr: Dict[str, float] = field(default_factory=dict)
    volume_usdt: Dict[str, float] = field(default_factory=dict)
    volatility: Dict[str, float] = field(default_factory=dict)
    ema100: Dict[str, float] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def update(self, symbol: str, *, price: float, bid: Optional[float] = None, ask: Optional[float] = None,
               spread_percent: float = 0.0, atr: float = 0.0, volume_usdt: float = 0.0,
               volatility: float = 0.0, ema100: float = 0.0) -> None:
        symbol = str(symbol).upper().strip()
        if not symbol:
            raise ValueError("market symbol must not be empty")
        values = {
            "price": price,
            "bid": price if bid is None else bid,
            "ask": price if ask is None else ask,
            "spread_percent": spread_percent,
            "atr": atr,
            "volume_usdt": volume_usdt,
            "volatility": volatility,
            "ema100": ema100,
        }
        normalized: dict[str, float] = {}
        for name, raw_value in values.items():
            try:
                value = float(raw_value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} must be a finite number") from exc
            if not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
            normalized[name] = value
        if normalized["price"] <= 0 or normalized["bid"] <= 0 or normalized["ask"] <= 0:
            raise ValueError("market price, bid and ask must be positive")
        if normalized["bid"] > normalized["ask"]:
            raise ValueError("market bid must not exceed ask")
        if (
            normalized["spread_percent"] < 0 or normalized["atr"] < 0
            or normalized["volume_usdt"] < 0 or normalized["volatility"] < 0
            or normalized["ema100"] < 0
        ):
            raise ValueError("spread, ATR, volume, volatility and EMA must be non-negative")
        with self._lock:
            self.price[symbol] = normalized["price"]
            self.bid[symbol] = normalized["bid"]
            self.ask[symbol] = normalized["ask"]
            self.spread_percent[symbol] = normalized["spread_percent"]
            self.atr[symbol] = normalized["atr"]
            self.volume_usdt[symbol] = normalized["volume_usdt"]
            self.volatility[symbol] = normalized["volatility"]
            self.ema100[symbol] = normalized["ema100"]

    def get(self, symbol: str) -> MarketContext:
        symbol = symbol.upper()
        with self._lock:
            price = self.price.get(symbol, 0.0)
            return MarketContext(symbol=symbol, last_price=price, bid=self.bid.get(symbol, price),
                                 ask=self.ask.get(symbol, price), spread_percent=self.spread_percent.get(symbol, 0.0),
                                 atr=self.atr.get(symbol, 0.0), volume=self.volume_usdt.get(symbol, 0.0),
                                 volatility=self.volatility.get(symbol, 0.0), timestamp=time.time())


class _PortfolioProvider:
    def __init__(self, adapter: ExecutionAdapter, repository: PositionRepository, market: ShadowMarketState):
        self.adapter = adapter; self.repository = repository; self.market = market

    def snapshot(self) -> PortfolioSnapshot:
        balance = getattr(self.adapter, "balance", None)
        cash = float(getattr(balance, "cash", 0.0)); assets = dict(getattr(balance, "assets", {}))
        asset_value = sum(quantity * self.market.price.get(symbol, 0.0) for symbol, quantity in assets.items())
        equity = cash + asset_value
        positions = self.repository.get_open_positions()
        cost_basis = sum(p.entry_price * p.quantity for p in positions)
        scalp_open_positions = 0
        swing_open_positions = 0
        for position in positions:
            metadata = position.entry_metadata if isinstance(position.entry_metadata, dict) else {}
            mode = str(metadata.get("trade_mode", "SWING") or "SWING").upper()
            # Unknown/legacy modes follow the runtime's existing SWING fallback;
            # never let an unrecognized label bypass either lane's position cap.
            if mode in {"SCALP", "SCALPING"}:
                scalp_open_positions += 1
            else:
                swing_open_positions += 1
        return PortfolioSnapshot(
            account_balance=equity,
            account_equity=equity,
            used_margin=asset_value,
            free_margin=cash,
            floating_pnl=asset_value - cost_basis,
            daily_pnl=0.0,
            weekly_pnl=0.0,
            monthly_pnl=0.0,
            open_positions=len(positions),
            scalp_open_positions=scalp_open_positions,
            swing_open_positions=swing_open_positions,
        )


class _MarketProvider:
    def __init__(self, state: ShadowMarketState): self.state = state
    def get_context(self, symbol: str) -> MarketContext: return self.state.get(symbol)


class _ExposureProvider:
    def __init__(self, repository: PositionRepository, market: ShadowMarketState, portfolio_provider: Any):
        self.repository = repository
        self.market = market
        self.portfolio_provider = portfolio_provider

    def get_exposure(self, symbol: str) -> SymbolExposure:
        symbol = symbol.upper()
        active = {PositionStatus.OPEN, PositionStatus.HOLD, PositionStatus.REVIEW_REQUIRED, PositionStatus.PARTIALLY_CLOSED}
        positions = [p for p in self.repository.get_by_symbol(symbol) if p.status in active]
        total_value = sum(p.quantity * self.market.price.get(symbol, p.current_price) for p in positions)
        equity = 0.0
        try:
            equity = float(self.portfolio_provider.snapshot().account_equity)
        except Exception:
            equity = 0.0
        exposure_percent = (total_value / equity * 100.0) if equity > 0 else 0.0
        open_trade_modes = tuple(
            str(p.entry_metadata.get("trade_mode", "SWING")).upper()
            for p in positions
        )
        return SymbolExposure(symbol=symbol, exposure_percent=exposure_percent, open_positions=len(positions),
                              total_quantity=sum(p.quantity for p in positions), total_value=total_value,
                              open_trade_modes=open_trade_modes)


class _PaperLossPeriodLedger:
    """Rebuild Part-6 period loss totals from persisted closed positions."""
    def __init__(self, tracker: LossTracker) -> None: self.tracker = tracker; self._lock = threading.RLock()

    def sync(
        self,
        positions: list[Position],
        *,
        now: datetime | None = None,
    ) -> None:
        # Persist timestamps in UTC, but classify risk windows in the same
        # Asia/Aden reporting timezone used by the bot's period policy.
        current = now or datetime.now(timezone.utc)
        day_key, week_key, month_key = period_keys(current)
        daily = weekly = monthly = 0.0
        with self._lock:
            for position in positions:
                if position.status is not PositionStatus.CLOSED:
                    continue
                closed = datetime.fromtimestamp(
                    position.closed_at or position.opened_at,
                    timezone.utc,
                )
                closed_day, closed_week, closed_month = period_keys(closed)
                pnl = float(position.realized_pnl)
                if closed_day == day_key:
                    daily += pnl
                if closed_week == week_key:
                    weekly += pnl
                if closed_month == month_key:
                    monthly += pnl
            self.tracker.update(daily_pnl=daily, weekly_pnl=weekly, monthly_pnl=monthly)


def _current_strategy_score(symbol: str) -> Optional[dict]:
    """Read the score snapshot exposed by the active paper entrypoint."""
    symbol = str(symbol).upper()
    for module_name in ("shadow_main", "shadow_main_base", "shadow_main_legacy"):
        module = sys.modules.get(module_name)
        scores = getattr(module, "latest_scores", None) if module is not None else None
        if isinstance(scores, dict):
            score = scores.get(symbol)
            if isinstance(score, dict) and str(score.get("symbol", symbol)).upper() == symbol:
                return dict(score)
    return None


def _build_entry_context(*, symbol: str, trade_mode: str, requested_entry_price: float,
                         filled_entry_price: float, stop_loss: float,
                         strategy_score: Optional[dict] = None,
                         strategy_snapshot_captured_at: Optional[float] = None) -> dict:
    # Prefer the immutable candidate snapshot supplied by the caller. Falling
    # back to latest_scores is retained only for older/direct callers; the live
    # paper entry path now binds the exact snapshot that triggered execution.
    strategy_snapshot_bound = isinstance(strategy_score, dict) and bool(strategy_score)
    if strategy_snapshot_bound:
        strategy_score = deepcopy(strategy_score)
    else:
        strategy_score = _current_strategy_score(symbol)
        strategy_snapshot_bound = False
    context = {
        "schema_version": 1,
        "captured_at": time.time(),
        "symbol": str(symbol).upper(),
        "trade_mode": str(trade_mode).upper(),
        "requested_entry_price": float(requested_entry_price),
        "filled_entry_price": float(filled_entry_price),
        "stop_loss": float(stop_loss),
        "stop_distance_percent": (
            (float(filled_entry_price) - float(stop_loss)) / float(filled_entry_price) * 100.0
            if filled_entry_price > 0 else 0.0
        ),
        "strategy_context_available": strategy_score is not None,
        "strategy_snapshot_source": "CANDIDATE_CAPTURE" if strategy_snapshot_bound else "LATEST_SCORE_FALLBACK",
        "strategy_snapshot_captured_at": strategy_snapshot_captured_at,
        "strategy_score": strategy_score,
    }
    if strategy_score is not None:
        context.update({
            "score": strategy_score.get("score"),
            "scalp_score": strategy_score.get("scalp_score"),
            "swing_score": strategy_score.get("swing_score"),
            "scalp_signal": strategy_score.get("scalp_signal"),
            "swing_signal": strategy_score.get("swing_signal"),
            "reasons": list(strategy_score.get("reasons", [])),
            "scalp_reasons": list(strategy_score.get("scalp_reasons", [])),
            "swing_reasons": list(strategy_score.get("swing_reasons", [])),
            "scalp_gate": strategy_score.get("scalp_gate"),
            "scalp_gate_reasons": list(strategy_score.get("scalp_gate_reasons", [])),
            "rsi5m": strategy_score.get("rsi5m"),
            "rsi15m": strategy_score.get("rsi"),
            "volume_ratio_5m": strategy_score.get("volume_ratio_5m"),
            "volume_ratio_15m": strategy_score.get("volume_ratio"),
            "atr": strategy_score.get("atr"),
            "atr5m": strategy_score.get("atr5m"),
            "lower_band_15m": strategy_score.get("lower_band"),
            "middle_band_15m": strategy_score.get("middle_band"),
            "upper_band_15m": strategy_score.get("upper_band"),
            "lower_band_5m": strategy_score.get("lower_band_5m"),
            "middle_band_5m": strategy_score.get("middle_band_5m"),
            "upper_band_5m": strategy_score.get("upper_band_5m"),
            "pattern": strategy_score.get("pattern"),
            "pattern_confirmed": strategy_score.get("pattern_confirmed"),
            "scalp_confirmed_reversal": strategy_score.get("scalp_confirmed_reversal"),
            "scalp_recovery_confirmation": strategy_score.get("scalp_recovery_confirmation"),
            "scalp_recovery_trigger_count": strategy_score.get("scalp_recovery_trigger_count"),
            "scalp_recovery_trigger_reasons": list(strategy_score.get("scalp_recovery_trigger_reasons", [])),
            "scalp_high_confidence_recovery": strategy_score.get("scalp_high_confidence_recovery"),
            "scalp_context_only": strategy_score.get("scalp_context_only"),
            "mtf_context_available": strategy_score.get("mtf_context_available"),
            "mtf_bias": strategy_score.get("mtf_bias"),
            "mtf_net": strategy_score.get("mtf_net"),
            "mtf_weighted_bull": strategy_score.get("mtf_weighted_bull"),
            "mtf_weighted_bear": strategy_score.get("mtf_weighted_bear"),
            "mtf_higher_timeframes_bearish": strategy_score.get("mtf_higher_timeframes_bearish"),
            "mtf_higher_timeframes_bullish": strategy_score.get("mtf_higher_timeframes_bullish"),
            "mtf_countertrend_warning": strategy_score.get("mtf_countertrend_warning"),
            "mtf_countertrend_veto": strategy_score.get("mtf_countertrend_veto"),
            "mtf_aligned_bullish": strategy_score.get("mtf_aligned_bullish"),
            "mtf_timeframe_bias": dict(strategy_score.get("mtf_timeframe_bias", {})),
            "mtf_timeframe_strength": dict(strategy_score.get("mtf_timeframe_strength", {})),
            "mtf_patterns": dict(strategy_score.get("mtf_patterns", {})),
        })
    return context


class ShadowTradeManagerRuntime:
    """Fully composed Trade Manager runtime used by ``shadow_main.py``."""
    def __init__(self, *, initial_cash: float = 1000.0, fee_rate: float = 0.001,
                 execution_adapter: Optional[ExecutionAdapter] = None, risk_config: Optional[RiskConfig] = None,
                 persistence_dir: Optional[str] = None,
                 execution_profile: Optional[ExecutionProfile] = None,
                 account_connection: Optional[AccountConnection] = None,
                 correlation_provider: Any = None,
                 position_repository: Optional[PositionRepository] = None,
                 paper_state_store: Any = None,
                 paper_state_store_enabled: bool = True) -> None:
        self.market = ShadowMarketState(); self.persistence_dir = persistence_dir

        if account_connection is not None:
            self.account_connection = account_connection
            self.execution_profile = account_connection.profile
            if execution_profile is not None and execution_profile != self.execution_profile:
                raise ValueError("execution_profile must match account_connection.profile")
        else:
            self.execution_profile = execution_profile or ExecutionProfile.paper()
            self.account_connection = AccountConnection.paper_default()

        # This runtime is the deployed Shadow/Paper application boundary. A
        # future live account must use a distinct, explicitly reviewed runtime;
        # never allow an arbitrary adapter to replace the Paper adapter here.
        if not self.execution_profile.is_paper or self.execution_profile.live_enabled:
            raise ValueError("ShadowTradeManagerRuntime is Paper-only")
        if not self.account_connection.profile.is_paper:
            raise ValueError("ShadowTradeManagerRuntime requires a Paper account connection")
        if execution_adapter is not None and type(execution_adapter) is not PaperExecutionAdapter:
            raise ValueError("ShadowTradeManagerRuntime accepts only PaperExecutionAdapter")
        self.last_entry_diagnostics: Dict[str, dict] = {}
        self.last_exit_watchdog: Dict[str, Any] = {}
        self.correlation_provider = correlation_provider
        position_state = paper_state = None
        if persistence_dir:
            os.makedirs(persistence_dir, exist_ok=True)
            position_state = os.path.join(persistence_dir, "positions.json"); paper_state = os.path.join(persistence_dir, "paper_account.json")
        if position_repository is not None and position_state is not None:
            raise ValueError("position_repository cannot be combined with persistence_dir")
        self.repository = position_repository or PositionRepository(persistence_path=position_state)
        self.execution_adapter = execution_adapter or PaperExecutionAdapter(initial_cash=initial_cash, fee_rate=fee_rate, state_path=paper_state)
        self.loss_tracker = LossTracker(); self.loss_ledger = _PaperLossPeriodLedger(self.loss_tracker)
        self.risk_config = risk_config or RiskConfig(); self.risk_controller = RiskController(self.risk_config, self.loss_tracker)
        self.position_sizer = PositionSizeCalculator(self.risk_config)
        self.portfolio_provider = _PortfolioProvider(self.execution_adapter, self.repository, self.market)
        self.risk_gateway = CoreRiskGateway(controller=self.risk_controller, position_sizer=self.position_sizer,
                                            portfolio_provider=self.portfolio_provider, market_provider=_MarketProvider(self.market),
                                            exposure_provider=_ExposureProvider(self.repository, self.market, self.portfolio_provider),
                                            correlation_provider=self.correlation_provider, quantity_normalizer=None)
        self.execution_gateway = CoreExecutionGateway(
            self.execution_adapter,
            source=ExecutionSource.PAPER if self.execution_profile.is_paper else ExecutionSource.LIVE,
            execution_profile=self.execution_profile,
        ); self.calculator = PositionCalculator()
        self.position_risk = ExitPolicyPositionRiskManager(market_context_provider=self._position_market_context,
                                                           atr_provider=self._atr_percent, ema_provider=self._ema_trend,
                                                           trailing_atr_multiplier=1.5, break_even_trigger_percent=1.5,
                                                           max_holding_days=7.0, min_net_profit_percent=0.30,
                                                           reward_to_risk_ratio=1.0, trailing_take_profit_enabled=True,
                                                           trailing_take_profit_activation_r=2.0, trailing_take_profit_lock_r=1.0)
        self.controller = PositionController(self.position_risk, self.repository, self.execution_gateway)
        self.facade = PositionManagementFacade(repository=self.repository, controller=self.controller, calculator=self.calculator,
                                               risk_manager=self.position_risk, execution_gateway=self.execution_gateway,
                                               risk_gateway=self.risk_gateway, persistence_dir=persistence_dir)
        self.exit_watchdog = ExitWatchdog(
            repository=self.repository,
            risk_manager=self.position_risk,
            facade=self.facade,
            brain_market_regime_provider=self._brain_market_regime,
        )
        self.paper_state_store = paper_state_store
        self._paper_state_store_enabled = bool(paper_state_store_enabled)
        self._paper_state_store_required = False
        self._paper_state_persistence_ready = True
        self._paper_state_bootstrap_complete = not self._paper_state_store_enabled
        self._paper_state_persistence_error: Optional[str] = None
        self._paper_history_persistence_ready = True
        self._paper_history_persistence_error: Optional[str] = None
        self._paper_state_fingerprint_value: Optional[str] = None
        self._paper_state_last_save_at = 0.0
        self._paper_state_transient_dirty = False
        self._paper_state_position_signatures: Dict[str, tuple[str, str]] = {}
        self._paper_state_repository_hooks_installed = False
        self.last_paper_state_reconciliation: Dict[str, Any] = {
            "schema_version": 1,
            "status": "NOT_CHECKED",
            "ready_for_entry": False,
            "state_consistent": False,
            "issues": [],
        }
        # The repository and Paper account are separate atomic files. A process
        # can stop between their writes after an executed fill. Reconcile them
        # at startup and again before every entry; never guess which file won.
        self.reconcile_paper_state()

        original_close_position = self.facade.close_position
        original_execute_decision = self.facade.execute_decision

        def mark_history_write_failure(exc: Exception) -> None:
            message = str(exc)
            if "DURABLE_POSITION_HISTORY_WRITE_FAILED" not in message:
                return
            self._paper_history_persistence_ready = False
            self._paper_history_persistence_error = message
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = message
            self.reconcile_paper_state()

        def market_snapshot_for_position(position: Position | None) -> dict[str, Any] | None:
            if position is None:
                return None
            try:
                market = self.market.get(position.symbol)
                metadata = position.entry_metadata if isinstance(position.entry_metadata, dict) else {}
                entry_snapshot = metadata.get("entry_market_snapshot", {})
                if not isinstance(entry_snapshot, dict):
                    entry_snapshot = {}
                source = (
                    metadata.get("execution_market_data_source")
                    or metadata.get("market_data_source")
                    or entry_snapshot.get("market_data_source")
                    or "UNKNOWN"
                )
                return build_market_snapshot(
                    symbol=position.symbol,
                    last_price=market.last_price,
                    bid_price=market.bid,
                    ask_price=market.ask,
                    market_data_source=str(source),
                    # MAIN's exit transport is not retained by ShadowMarketState.
                    captured_at=time.time(),
                )
            except Exception:
                return None

        def attach_exit_telemetry(
            position: Position | None,
            market_snapshot: dict[str, Any] | None,
            *,
            trigger_price: Any,
            reason: Any,
        ) -> None:
            if position is None or position.status is not PositionStatus.CLOSED:
                return
            try:
                exit_metadata = dict(position.exit_metadata or {})
                fill_price = exit_metadata.get(
                    "exit_price",
                    trigger_price if trigger_price is not None else position.current_price,
                )
                reason_name = getattr(reason, "name", str(reason or "UNKNOWN"))
                exit_metadata["exit_market_snapshot"] = market_snapshot
                exit_metadata["exit_execution_telemetry"] = build_exit_execution_telemetry(
                    market_snapshot=market_snapshot,
                    trigger_price=trigger_price,
                    fill_price=fill_price,
                    stop_price=position.stop_loss,
                    exit_reason=reason_name,
                    commission=exit_metadata.get("commission"),
                    commission_estimated=exit_metadata.get("commission_estimated"),
                    fee_rate=getattr(self.execution_adapter, "fee_rate", None),
                )
                position.exit_metadata = exit_metadata
                self.repository.update(position)
            except Exception:
                # Telemetry is diagnostic-only and must never interrupt a
                # successful Paper close or alter the lifecycle decision.
                return

        def close_position_and_sync(*args: Any, **kwargs: Any) -> Optional[Position]:
            position_id = kwargs.get("position_id") or (args[0] if args else None)
            position_before = self.repository.get(str(position_id)) if position_id else None
            market_snapshot = market_snapshot_for_position(position_before)
            trigger_price = kwargs.get("exit_price", args[1] if len(args) > 1 else None)
            reason = kwargs.get("reason", args[2] if len(args) > 2 else None)
            try:
                result = original_close_position(*args, **kwargs)
            except Exception as exc:
                mark_history_write_failure(exc)
                raise
            attach_exit_telemetry(
                result,
                market_snapshot,
                trigger_price=trigger_price,
                reason=reason,
            )
            self.loss_ledger.sync(self.repository.get_closed_positions())
            return result

        def execute_decision_and_sync(*args: Any, **kwargs: Any) -> Optional[Position]:
            position_id = kwargs.get("position_id") or (args[0] if args else None)
            decision = kwargs.get("decision", args[1] if len(args) > 1 else None)
            position_before = self.repository.get(str(position_id)) if position_id else None
            market_snapshot = market_snapshot_for_position(position_before)
            trigger_price = getattr(decision, "price", None)
            reason = getattr(decision, "reason", None)
            try:
                result = original_execute_decision(*args, **kwargs)
            except Exception as exc:
                mark_history_write_failure(exc)
                raise
            attach_exit_telemetry(
                result,
                market_snapshot,
                trigger_price=trigger_price,
                reason=reason,
            )
            self.loss_ledger.sync(self.repository.get_closed_positions())
            return result

        self.facade.close_position = close_position_and_sync
        self.facade.execute_decision = execute_decision_and_sync

        if hasattr(self.execution_adapter, "connect"): self.execution_adapter.connect()
        self.loss_ledger.sync(self.repository.get_closed_positions())
        self._initialize_paper_state_store()
        self._initialize_paper_history_store()

    def update_market(self, symbol: str, **kwargs: Any) -> None:
        self.market.update(symbol, **kwargs)
        if hasattr(self.execution_adapter, "set_market_price"): self.execution_adapter.set_market_price(symbol, kwargs["price"])
        self.controller.update_market_price(symbol, kwargs["price"]); self.loss_ledger.sync(self.repository.get_closed_positions())

    @staticmethod
    def _paper_state_fingerprint(payload: Dict[str, Any]) -> str:
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _export_durable_paper_state(self) -> Dict[str, Any]:
        # Retain active positions and the rolling risk-ledger window. Older
        # closed outcomes remain in the append-only evidence store.
        positions = self.repository.export_snapshot(
            closed_since_epoch=time.time() - 40.0 * 24.0 * 60.0 * 60.0
        )
        account = self.execution_adapter.export_snapshot()
        # Market prices are transient inputs, not account ownership. The live
        # market-data pipeline repopulates them after startup; omitting them
        # keeps each Neon state write small and avoids persisting stale prices.
        account["market_prices"] = {}
        return {
            "schema_version": 1,
            "position_state": positions,
            "paper_account_state": account,
        }

    @staticmethod
    def _stable_position_restore_projection(position_state: Any) -> dict[str, Any]:
        """Normalize only durable position fields for local/Neon conflict checks."""
        if not isinstance(position_state, dict):
            raise ValueError("Paper position state must be an object")
        raw_positions = position_state.get("positions")
        if not isinstance(raw_positions, list):
            raise ValueError("Paper position state must contain a positions list")

        cutoff = time.time() - 40.0 * 24.0 * 60.0 * 60.0
        transient_fields = {
            "current_price",
            "highest_price",
            "lowest_price",
            "max_profit_percent",
            "max_drawdown_percent",
        }
        positions: list[dict[str, Any]] = []
        for raw in raw_positions:
            if not isinstance(raw, dict):
                raise ValueError("Paper position state contains a non-object record")
            position = dict(raw)
            raw_status = position.get("status")
            if isinstance(raw_status, dict):
                status = str(raw_status.get("__enum__", "")).rsplit(":", 1)[-1].upper()
            else:
                status = str(raw_status or "").rsplit(":", 1)[-1].upper()
            if status == "CLOSED":
                try:
                    closed_at = float(position.get("closed_at") or position.get("opened_at") or 0.0)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError("Closed Paper position has an invalid timestamp") from exc
                if not math.isfinite(closed_at):
                    raise ValueError("Closed Paper position has a non-finite timestamp")
                if closed_at < cutoff:
                    continue
            for field_name in transient_fields:
                position.pop(field_name, None)
            positions.append(position)

        positions.sort(key=lambda item: str(item.get("position_id") or ""))
        return {"version": position_state.get("version"), "positions": positions}

    def _assert_local_snapshot_matches_durable(self, durable_payload: Any) -> None:
        """Never overwrite locally persisted Paper changes with an older Neon row."""
        if not isinstance(durable_payload, dict):
            raise ValueError("Durable Paper state must be an object")
        durable_positions = durable_payload.get("position_state")
        durable_account = durable_payload.get("paper_account_state")
        if not isinstance(durable_positions, dict) or not isinstance(durable_account, dict):
            raise ValueError("Durable Paper state is incomplete")

        repository_path = str(getattr(self.repository, "persistence_path", "") or "").strip()
        account_path = str(getattr(self.execution_adapter, "state_path", "") or "").strip()
        cutoff = time.time() - 40.0 * 24.0 * 60.0 * 60.0

        if repository_path and os.path.isfile(repository_path):
            local_positions = self.repository.export_snapshot(closed_since_epoch=cutoff)
            local_projection = self._stable_position_restore_projection(local_positions)
            durable_projection = self._stable_position_restore_projection(durable_positions)
            if self._paper_state_fingerprint({"position_state": local_projection}) != self._paper_state_fingerprint(
                {"position_state": durable_projection}
            ):
                raise RuntimeError(
                    "LOCAL_POSITION_STATE_CONFLICT_WITH_NEON; REFUSING_TO_OVERWRITE_LOCAL_STATE"
                )

        if account_path and os.path.isfile(account_path):
            local_account = dict(self.execution_adapter.export_snapshot())
            durable_account = dict(durable_account)
            # Market prices are transient and are intentionally reloaded from the market feed.
            local_account["market_prices"] = {}
            durable_account["market_prices"] = {}
            if self._paper_state_fingerprint({"paper_account_state": local_account}) != self._paper_state_fingerprint(
                {"paper_account_state": durable_account}
            ):
                raise RuntimeError(
                    "LOCAL_PAPER_ACCOUNT_CONFLICT_WITH_NEON; REFUSING_TO_OVERWRITE_LOCAL_STATE"
                )

    def _restore_durable_paper_state(self, payload: Dict[str, Any]) -> None:
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ValueError("unsupported durable Paper runtime state version")
        position_state = payload.get("position_state")
        account_state = payload.get("paper_account_state")
        if not isinstance(position_state, dict) or not isinstance(account_state, dict):
            raise ValueError("durable Paper runtime state is incomplete")

        normalized_account = dict(account_state)
        normalized_account["market_prices"] = {}
        # Validate both halves before mutating either live object. This avoids
        # restoring positions while leaving the Paper account on local state.
        temporary_repository = PositionRepository()
        temporary_repository.restore_snapshot(position_state)
        temporary_adapter = PaperExecutionAdapter(
            initial_cash=0.0,
            fee_rate=float(self.execution_adapter.fee_rate),
        )
        temporary_adapter.restore_snapshot(normalized_account)

        self.repository.restore_snapshot(position_state)
        self.execution_adapter.restore_snapshot(normalized_account)

    def _persist_durable_paper_state(self) -> bool:
        if not self._paper_state_store_required:
            return True
        if not self._paper_history_persistence_ready:
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = (
                self._paper_history_persistence_error
                or "DURABLE_POSITION_HISTORY_UNAVAILABLE"
            )
            self.reconcile_paper_state()
            return False
        store = self.paper_state_store
        if store is None or not self._paper_state_bootstrap_complete:
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = (
                self._paper_state_persistence_error or "DURABLE_PAPER_STATE_STORE_UNAVAILABLE"
            )
            self.reconcile_paper_state()
            return False

        current = self.reconcile_paper_state()
        if not current.get("state_consistent", False):
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = "PAPER_POSITION_ASSET_MISMATCH"
            self.reconcile_paper_state()
            return False

        try:
            payload = self._export_durable_paper_state()
            fingerprint = self._paper_state_fingerprint(payload)
        except Exception as exc:
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = safe_database_error(exc)
            self.reconcile_paper_state()
            return False

        if (
            fingerprint == self._paper_state_fingerprint_value
            and getattr(store, "last_error", None) is None
        ):
            self._paper_state_persistence_ready = True
            self._paper_state_persistence_error = None
            self._paper_state_last_save_at = time.time()
            self._paper_state_transient_dirty = False
            self._refresh_paper_state_position_signatures()
            self.reconcile_paper_state()
            return True

        if not store.save(payload):
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = str(
                getattr(store, "last_error", None) or "PAPER_STATE_SAVE_FAILED"
            )
            self.reconcile_paper_state()
            return False

        self._paper_state_fingerprint_value = fingerprint
        self._paper_state_persistence_ready = True
        self._paper_state_persistence_error = None
        self._paper_state_last_save_at = time.time()
        self._paper_state_transient_dirty = False
        self._refresh_paper_state_position_signatures()
        self.reconcile_paper_state()
        return True

    @staticmethod
    def _paper_projection_fingerprint(payload: Any) -> str:
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            default=lambda value: (
                f"{type(value).__name__}:{value.name}"
                if hasattr(value, "name") else str(value)
            ),
            allow_nan=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _refresh_paper_state_position_signatures(self) -> None:
        get_all = getattr(self.repository, "get_all", None)
        if not callable(get_all):
            self._paper_state_position_signatures = {}
            return
        signatures: Dict[str, tuple[str, str]] = {}
        for position in get_all():
            position_id = str(getattr(position, "position_id", "") or "")
            if not position_id:
                continue
            stable = self._paper_position_stable_projection(position)
            high_water = self._paper_position_high_water_projection(position)
            signatures[position_id] = (
                self._paper_projection_fingerprint(stable),
                self._paper_projection_fingerprint(high_water),
            )
        self._paper_state_position_signatures = signatures

    @staticmethod
    def _paper_position_stable_projection(position: Position | None) -> dict[str, Any] | None:
        if position is None:
            return None
        payload = asdict(position)
        # Live price and high-water observations are volatile. The live market
        # feed refreshes them after restart; stop/quantity/status/PnL/metadata
        # remain in the durable projection and trigger immediate writes.
        for field_name in (
            "current_price",
            "highest_price",
            "lowest_price",
            "max_profit_percent",
            "max_drawdown_percent",
        ):
            payload.pop(field_name, None)
        return payload

    @staticmethod
    def _paper_position_high_water_projection(position: Position | None) -> tuple[Any, ...] | None:
        if position is None:
            return None
        return (
            position.highest_price,
            position.lowest_price,
            position.max_profit_percent,
            position.max_drawdown_percent,
        )

    def _persist_paper_state_update(self, *, critical_change: bool, high_water_change: bool) -> None:
        if not self._paper_state_store_required:
            return
        if critical_change:
            # Entries, exits, stop moves, fees, quantities and lifecycle changes
            # are committed immediately to the atomic Neon state row.
            self._persist_durable_paper_state()
            return
        if not high_water_change:
            # A last-price-only tick is transient; the market stream repopulates
            # it after restart and it must not create a database write.
            return

        self._paper_state_transient_dirty = True
        try:
            interval = float(
                os.getenv("PAPER_RUNTIME_STATE_HIGH_WATER_SAVE_INTERVAL_SECONDS", "30")
            )
        except (TypeError, ValueError, OverflowError):
            interval = 30.0
        if not math.isfinite(interval):
            interval = 30.0
        interval = max(5.0, min(300.0, interval))
        now = time.time()
        if now - self._paper_state_last_save_at >= interval:
            self._persist_durable_paper_state()

    def _install_durable_repository_hooks(self) -> None:
        if self._paper_state_repository_hooks_installed or not self._paper_state_store_required:
            return
        for method_name in ("add", "update", "clear", "prune_terminal_positions"):
            original = getattr(self.repository, method_name, None)
            if not callable(original):
                continue

            if method_name == "update":
                def persist_after_update(position: Position, _original=original):
                    # PositionRepository returns mutable Position instances.
                    # Comparing repository.get() here is too late: the caller
                    # often mutates that same object before update(). Compare
                    # against the last successfully persisted signature.
                    position_id = str(getattr(position, "position_id", "") or "")
                    previous = self._paper_state_position_signatures.get(position_id)
                    stable = self._paper_projection_fingerprint(
                        self._paper_position_stable_projection(position)
                    )
                    high_water = self._paper_projection_fingerprint(
                        self._paper_position_high_water_projection(position)
                    )
                    result = _original(position)
                    critical_change = previous is None or previous[0] != stable
                    high_water_change = previous is None or previous[1] != high_water
                    self._persist_paper_state_update(
                        critical_change=critical_change,
                        high_water_change=high_water_change,
                    )
                    return result

                setattr(self.repository, method_name, persist_after_update)
                continue

            def persist_after_change(*args: Any, _original=original, **kwargs: Any):
                result = _original(*args, **kwargs)
                # A failed durable write never rolls back an already completed
                # Paper fill. It marks the runtime not-ready and blocks the
                # next entry until the complete state can be persisted.
                self._persist_durable_paper_state()
                return result

            setattr(self.repository, method_name, persist_after_change)
        self._paper_state_repository_hooks_installed = True

    def _initialize_paper_state_store(self) -> None:
        if self._paper_state_bootstrap_complete:
            return
        if not self._paper_state_store_enabled:
            # Embedded per-venue labs have their own isolated PostgresPaperLabState
            # store and must never attach to the parent Render service's MAIN key.
            self._paper_state_store_required = False
            self._paper_state_persistence_ready = True
            self._paper_state_persistence_error = None
            self._paper_state_bootstrap_complete = True
            self.reconcile_paper_state()
            return
        store = self.paper_state_store
        if store is None:
            database_url = database_url_from_env()
            render_service_id = str(os.getenv("RENDER_SERVICE_ID", "") or "").strip()
            if database_url:
                state_key = (
                    os.getenv("PAPER_RUNTIME_STATE_KEY")
                    or render_service_id
                    or os.getenv("PAPER_VENUE_MODE")
                    or "MAIN"
                )
                try:
                    store = PostgresPaperRuntimeStateStore(
                        database_url,
                        state_key=str(state_key).strip(),
                    )
                    self.paper_state_store = store
                except Exception as exc:
                    self._paper_state_store_required = True
                    self._paper_state_persistence_ready = False
                    self._paper_state_persistence_error = safe_database_error(exc)
                    self.reconcile_paper_state()
                    return
            elif render_service_id:
                # Render Free has no persistent disk. Do not treat its local
                # JSON files as durable account state when Neon is absent.
                self._paper_state_store_required = True
                self._paper_state_persistence_ready = False
                self._paper_state_persistence_error = "NEON_DATABASE_URL_REQUIRED_ON_RENDER"
                self.reconcile_paper_state()
                return
            else:
                # Local test/development runs may intentionally use durable
                # local paths. Production Render instances require Neon.
                self._paper_state_store_required = False
                self._paper_state_persistence_ready = True
                self._paper_state_bootstrap_complete = True
                self.reconcile_paper_state()
                return

        self._paper_state_store_required = True
        self._paper_state_persistence_ready = False
        try:
            payload = store.load()
            if payload is not None:
                # A failed Neon write can leave a newer committed local JSON
                # snapshot. Compare every locally present half before restoring
                # Neon; if either conflicts, preserve it and block entries.
                self._assert_local_snapshot_matches_durable(payload)
                self._restore_durable_paper_state(payload)
                self._paper_state_fingerprint_value = self._paper_state_fingerprint(
                    self._export_durable_paper_state()
                )
            else:
                local_state = self.reconcile_paper_state()
                if not local_state.get("state_consistent", False):
                    raise RuntimeError("LOCAL_PAPER_STATE_MISMATCH_CANNOT_SEED_NEON")

                render_service_id = str(os.getenv("RENDER_SERVICE_ID", "") or "").strip()
                allow_empty_bootstrap_requested = str(
                    os.getenv("PAPER_RUNTIME_STATE_ALLOW_EMPTY_BOOTSTRAP", "0")
                ).strip().lower() in {"1", "true", "yes", "on"}
                allow_empty_bootstrap_key = str(
                    os.getenv("PAPER_RUNTIME_STATE_ALLOW_EMPTY_BOOTSTRAP_KEY", "") or ""
                ).strip()
                allow_empty_bootstrap = allow_empty_bootstrap_requested and (
                    not render_service_id
                    or (
                        allow_empty_bootstrap_key == render_service_id
                        and str(getattr(store, "state_key", "") or "").strip() == render_service_id
                    )
                )
                repository_path = str(
                    getattr(self.repository, "persistence_path", "") or ""
                ).strip()
                account_path = str(
                    getattr(self.execution_adapter, "state_path", "") or ""
                ).strip()
                local_state_files_present = bool(
                    repository_path
                    and account_path
                    and os.path.isfile(repository_path)
                    and os.path.isfile(account_path)
                )
                if (
                    render_service_id
                    and not local_state_files_present
                    and not allow_empty_bootstrap
                ):
                    raise RuntimeError(
                        "NEON_STATE_MISSING_AND_LOCAL_PAPER_FILES_ABSENT; "
                        "REFUSING_SILENT_EMPTY_BOOTSTRAP"
                    )

            # Closed positions within the retained 40-day window rebuild the
            # authoritative daily/weekly/monthly loss totals after a DB restore.
            self.loss_ledger.sync(self.repository.get_closed_positions())
            self._paper_state_bootstrap_complete = True
            self._install_durable_repository_hooks()
            # Seed an empty Neon row or normalize a restored state. This also
            # proves the database accepts a write before entries are enabled.
            if not self._persist_durable_paper_state():
                raise RuntimeError(
                    self._paper_state_persistence_error or "PAPER_STATE_SEED_FAILED"
                )
        except Exception as exc:
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = safe_database_error(exc)
            self.reconcile_paper_state()

    def _initialize_paper_history_store(self) -> None:
        """Restore and attach the full closed-position archive after account restore."""
        if not self._paper_state_store_required or not self._paper_state_bootstrap_complete:
            return
        repository = getattr(self.facade.history_service, "repository", None)
        attach = getattr(repository, "attach_durable_store", None)
        if not callable(attach) or self.paper_state_store is None:
            self._paper_history_persistence_ready = False
            self._paper_history_persistence_error = "DURABLE_POSITION_HISTORY_STORE_UNAVAILABLE"
        else:
            render_service_id = str(os.getenv("RENDER_SERVICE_ID", "") or "").strip()
            bootstrap_requested = str(
                os.getenv("PAPER_RUNTIME_STATE_ALLOW_EMPTY_BOOTSTRAP", "0")
            ).strip().lower() in {"1", "true", "yes", "on"}
            bootstrap_key = str(
                os.getenv("PAPER_RUNTIME_STATE_ALLOW_EMPTY_BOOTSTRAP_KEY", "") or ""
            ).strip()
            store_state_key = str(
                getattr(self.paper_state_store, "state_key", "") or ""
            ).strip()
            allow_empty_history_bootstrap = not bool(render_service_id) or (
                bootstrap_requested
                and bootstrap_key == render_service_id
                and store_state_key == render_service_id
            )
            try:
                attach(
                    self.paper_state_store,
                    # Render bootstrap is temporary and must explicitly name
                    # this exact service's durable state key.
                    allow_empty_bootstrap=allow_empty_history_bootstrap,
                )
                self._paper_history_persistence_ready = True
                self._paper_history_persistence_error = None
                # A process can stop after the combined position/account
                # snapshot commits but before its separate history insert.
                # Rebuild missing recent archive rows from the closed positions
                # retained in the 40-day runtime snapshot.
                archived_ids = {
                    str(record.position_id)
                    for record in repository.get_all_records()
                }
                for closed_position in self.repository.get_closed_positions():
                    position_id = str(
                        getattr(closed_position, "position_id", "") or ""
                    )
                    if position_id and position_id not in archived_ids:
                        self.facade.history_service.record_closed_position(
                            closed_position
                        )
                        archived_ids.add(position_id)
                # Metrics are constructed before the durable archive is
                # attached; refresh them after both restore and backfill.
                self.facade.metrics.refresh()
            except Exception as exc:
                self._paper_history_persistence_ready = False
                self._paper_history_persistence_error = (
                    safe_database_error(exc)
                )

        if not self._paper_history_persistence_ready:
            self._paper_state_persistence_ready = False
            self._paper_state_persistence_error = (
                self._paper_history_persistence_error
                or "DURABLE_POSITION_HISTORY_UNAVAILABLE"
            )
        self.reconcile_paper_state()

    def reconcile_paper_state(self) -> Dict[str, Any]:
        """Compare persisted Paper-owned assets with active Trade Manager positions.

        Paper account balances and position state are atomically written to
        separate files. This check detects a restart between those writes,
        orphaned assets, missing owned quantity, and malformed state. It is
        deliberately a read-only gate: it never manufactures or deletes
        positions/assets to make the two stores agree.
        """
        issues: list[dict[str, Any]] = []
        expected_by_symbol: Dict[str, float] = {}
        positions = self.repository.get_open_positions()
        for position in positions:
            symbol = str(getattr(position, "symbol", "") or "").strip().upper()
            try:
                quantity = float(position.quantity)
            except (TypeError, ValueError, OverflowError):
                quantity = math.nan
            if not symbol or not math.isfinite(quantity) or quantity <= 0:
                issues.append({
                    "code": "INVALID_ACTIVE_POSITION",
                    "position_id": str(getattr(position, "position_id", "") or ""),
                    "symbol": symbol,
                })
                continue
            aggregated = expected_by_symbol.get(symbol, 0.0) + quantity
            if not math.isfinite(aggregated):
                issues.append({
                    "code": "POSITION_QUANTITY_OVERFLOW",
                    "symbol": symbol,
                })
                continue
            expected_by_symbol[symbol] = aggregated

        balance = getattr(self.execution_adapter, "balance", None)
        raw_assets = getattr(balance, "assets", None)
        actual_by_symbol: Dict[str, float] = {}
        if not isinstance(raw_assets, dict):
            issues.append({"code": "INVALID_PAPER_ASSET_LEDGER"})
        else:
            for raw_symbol, raw_quantity in raw_assets.items():
                symbol = str(raw_symbol or "").strip().upper()
                try:
                    quantity = float(raw_quantity)
                except (TypeError, ValueError, OverflowError):
                    quantity = math.nan
                if not symbol or not math.isfinite(quantity) or quantity < 0:
                    issues.append({
                        "code": "INVALID_PAPER_ASSET",
                        "symbol": symbol,
                    })
                    continue
                if symbol in actual_by_symbol:
                    issues.append({
                        "code": "DUPLICATE_NORMALIZED_PAPER_ASSET",
                        "symbol": symbol,
                    })
                    continue
                actual_by_symbol[symbol] = quantity

        mismatches = []
        for symbol in sorted(set(expected_by_symbol) | set(actual_by_symbol)):
            expected = expected_by_symbol.get(symbol, 0.0)
            actual = actual_by_symbol.get(symbol, 0.0)
            tolerance = max(1e-12, max(expected, actual) * 1e-9)
            if abs(expected - actual) > tolerance:
                mismatch = {
                    "code": "PAPER_POSITION_QUANTITY_MISMATCH",
                    "symbol": symbol,
                    "position_quantity": expected,
                    "paper_asset_quantity": actual,
                    "difference": actual - expected,
                }
                mismatches.append(mismatch)
        issues.extend(mismatches)
        state_consistent = not issues
        state_store_required = bool(getattr(self, "_paper_state_store_required", False))
        history_ready = bool(getattr(self, "_paper_history_persistence_ready", True))
        history_error = getattr(self, "_paper_history_persistence_error", None)
        state_persistence_ready = bool(
            getattr(self, "_paper_state_persistence_ready", True)
        )
        history_service = getattr(getattr(self, "facade", None), "history_service", None)
        history_repository = getattr(history_service, "repository", None)
        get_history_records = getattr(history_repository, "get_all_records", None)
        history_record_count = (
            len(get_history_records()) if callable(get_history_records) else 0
        )
        durable_state_ready = (
            state_persistence_ready and history_ready
            if state_store_required
            else True
        )
        status = (
            "MISMATCH"
            if not state_consistent
            else (
                "DURABILITY_UNAVAILABLE"
                if not durable_state_ready
                else "RECONCILED"
            )
        )
        snapshot = {
            "schema_version": 1,
            "status": status,
            "state_consistent": state_consistent,
            "ready_for_entry": state_consistent and durable_state_ready,
            "durable_state_required": state_store_required,
            "durable_state_backend": (
                "NEON_POSTGRES"
                if state_store_required and getattr(self, "paper_state_store", None) is not None
                else ("UNAVAILABLE" if state_store_required else "LOCAL_FILES_ONLY")
            ),
            "durable_state_ready": durable_state_ready,
            "durable_state_error": (
                getattr(self, "_paper_state_persistence_error", None)
                or history_error
            ),
            "position_history_archive_ready": (
                history_ready if state_store_required else None
            ),
            "position_history_record_count": history_record_count,
            "active_position_count": len(positions),
            "position_symbols": len(expected_by_symbol),
            "paper_asset_symbols": len(actual_by_symbol),
            "issues": issues[:100],
            "checked_at": time.time(),
        }
        self.last_paper_state_reconciliation = snapshot
        return dict(snapshot)

    def open_position(self, symbol: str, entry_price: float, stop_loss: float, trade_mode: str = "SWING",
                      *, strategy_snapshot: Optional[dict] = None,
                      strategy_snapshot_captured_at: Optional[float] = None) -> Optional[Position]:
        mode = str(trade_mode or "SWING").upper()
        if mode not in {"SCALP", "SWING"}:
            mode = "SWING"
        # Entry v2 is a shadow observer attached immediately before legacy
        # execution. Preserve its per-candidate evidence when the execution
        # trace is rebuilt here; otherwise this lifecycle boundary would erase
        # the observer result before diagnostics/position reconciliation can
        # consume it. No Legacy decision or execution behavior changes.
        prior_trace = self.last_entry_diagnostics.get(symbol, {})
        prior_v2_shadow = prior_trace.get("entry_v2_shadow") if isinstance(prior_trace, dict) else None
        trace = {"symbol": symbol, "started_at": time.time(), "trade_mode": mode, "risk_gateway": "NOT_RUN", "risk_reason": None,
                 "risk_quantity": 0.0, "risk_position_value": 0.0, "risk_capital_required": 0.0, "risk_metadata": {},
                 "facade": "NOT_RUN", "execution": "NOT_RUN", "execution_outcome": None, "result": "UNKNOWN"}
        if isinstance(prior_v2_shadow, dict):
            trace["entry_v2_shadow"] = dict(prior_v2_shadow)
        self.last_entry_diagnostics[symbol] = trace
        if self._paper_state_store_required:
            if not self._paper_state_bootstrap_complete:
                self._initialize_paper_state_store()
            elif not self._paper_state_persistence_ready:
                self._persist_durable_paper_state()
        paper_state = self.reconcile_paper_state()
        trace["paper_state_reconciliation"] = paper_state
        if not paper_state.get("ready_for_entry", False):
            state_consistent = bool(paper_state.get("state_consistent", False))
            reason = (
                "PAPER_STATE_DURABILITY_UNAVAILABLE"
                if state_consistent
                else "PAPER_POSITION_ASSET_MISMATCH"
            )
            trace.update({
                "result": (
                    "REJECTED_PAPER_STATE_DURABILITY"
                    if state_consistent
                    else "REJECTED_PAPER_STATE_RECONCILIATION"
                ),
                "risk_gateway": "NOT_RUN",
                "risk_reason": reason,
                "execution": "NOT_RUN",
                "finished_at": time.time(),
            })
            return None
        account = self.portfolio_provider.snapshot()
        target = float(self.risk_config.position_sizing.target_position_value)
        risk_percent = float(self.risk_config.position_sizing.risk_per_trade_percent)
        max_exposure_percent = float(self.risk_config.exposure.max_portfolio_exposure_percent)
        trace.update({"account_equity": account.account_equity, "free_balance": account.free_margin,
                      "open_positions": account.open_positions, "entry_price": entry_price, "stop_loss": stop_loss,
                      "risk_config": {"target_position_value": target, "risk_per_trade_percent": risk_percent,
                                      "max_portfolio_exposure_percent": max_exposure_percent}})
        approval = self.risk_gateway.approve(RiskSizingRequest(symbol=symbol, entry_price=entry_price, stop_loss=stop_loss,
                                                              account_equity=account.account_equity, free_balance=account.free_margin,
                                                              leverage=1.0, trade_mode=mode))
        trace.update({"risk_gateway": "PASS" if approval.approved else "REJECT", "risk_reason": approval.reason,
                      "risk_quantity": approval.quantity, "risk_position_value": approval.position_value,
                      "risk_capital_required": approval.capital_required, "risk_metadata": dict(approval.metadata)})
        if not approval.approved:
            trace.update({"result": "REJECTED_AT_RISK_GATE", "finished_at": time.time()}); return None
        trace["facade"] = "CALLED"
        strategy_snapshot_data = strategy_snapshot if isinstance(strategy_snapshot, dict) else {}
        market_state = getattr(self, "market", None)
        market_context = (
            market_state.get(symbol)
            if callable(getattr(market_state, "get", None))
            else None
        )
        market_last_price = (
            getattr(market_context, "last_price", None)
            if market_context is not None else None
        )
        if market_last_price is None:
            market_last_price = strategy_snapshot_data.get("price", entry_price)
        entry_market_snapshot = build_market_snapshot(
            symbol=symbol,
            last_price=market_last_price,
            bid_price=getattr(market_context, "bid", None),
            ask_price=getattr(market_context, "ask", None),
            market_data_source=strategy_snapshot_data.get("market_data_source") or "UNKNOWN",
            market_data_transport=strategy_snapshot_data.get("market_data_transport"),
            captured_at=time.time(),
            received_at=strategy_snapshot_data.get("market_data_received_at"),
        )
        position = self.facade.open_position(symbol=symbol, quantity=approval.quantity, entry_price=entry_price,
                                              stop_loss=stop_loss, account_equity=account.account_equity,
                                              free_balance=account.free_margin, entry_metadata={"trade_mode": mode})
        facade_trace = dict(self.facade.last_entry_diagnostic)
        trace["facade_diagnostic"] = facade_trace
        if position is not None:
            position.entry_metadata["entry_market_snapshot"] = entry_market_snapshot
            position.metadata["entry_market_snapshot"] = entry_market_snapshot
            position.entry_metadata["entry_execution_telemetry"] = build_entry_execution_telemetry(
                market_snapshot=entry_market_snapshot,
                requested_price=entry_price,
                fill_price=position.entry_price,
                quantity=position.quantity,
                commission=position.entry_fee,
                fee_rate=getattr(self.execution_adapter, "fee_rate", None),
            )
            position.metadata["entry_execution_telemetry"] = dict(
                position.entry_metadata["entry_execution_telemetry"]
            )
            entry_context = _build_entry_context(
                symbol=symbol,
                trade_mode=mode,
                requested_entry_price=entry_price,
                filled_entry_price=position.entry_price,
                stop_loss=position.stop_loss,
                strategy_score=strategy_snapshot,
                strategy_snapshot_captured_at=strategy_snapshot_captured_at,
            )
            position.entry_context = dict(entry_context)
            position.entry_metadata["entry_context"] = dict(entry_context)
            position.metadata["entry_context"] = dict(entry_context)
            self.repository.update(position)
            trace["entry_context"] = dict(entry_context)
            trace["paper_state_reconciliation_after_commit"] = self.reconcile_paper_state()
            trace.update({"execution": "FILLED", "execution_outcome": {"quantity": position.quantity,
                         "entry_price": position.entry_price, "exchange_order_id": position.exchange_order_id},
                         "result": "POSITION_OPENED"})
        else:
            trace.update({"execution": facade_trace.get("execution_gateway", "REJECTED_OR_FAILED"),
                          "execution_outcome": facade_trace.get("execution_outcome"),
                          "result": facade_trace.get("result", "REJECTED_AFTER_INITIAL_RISK_PASS")})
        trace["finished_at"] = time.time(); return position

    def evaluate_position(self, symbol: str) -> None:
        for position in self.repository.get_by_symbol(symbol):
            if position.status not in {PositionStatus.OPEN, PositionStatus.HOLD}: continue
            decision = self.position_risk.evaluate(position); self.facade.execute_decision(position.position_id, decision)
        self.loss_ledger.sync(self.repository.get_closed_positions())

    def run_exit_watchdog(self) -> ExitWatchdogResult:
        """Evaluate every active position independently of entry scanning."""
        result = self.exit_watchdog.run()
        self.last_exit_watchdog = {
            "evaluated": result.evaluated,
            "exit_signals": result.exit_signals,
            "closed": result.closed,
            "failed": result.failed,
            "timestamp": time.time(),
            "diagnostics": list(self.exit_watchdog.last_diagnostics),
        }
        self.loss_ledger.sync(self.repository.get_closed_positions())
        return result

    def _brain_market_regime(self, symbol: str) -> str:
        """Read the current universe snapshot and derive the broad Brain regime.
        This provider is advisory-only and never alters PositionRiskManager state.
        """
        for module_name in ("shadow_main", "shadow_main_base", "__main__"):
            module = sys.modules.get(module_name)
            scores = getattr(module, "latest_scores", None) if module is not None else None
            if isinstance(scores, dict):
                btc_guard = getattr(module, "_last_btc_guard", {})
                return derive_market_breadth(
                    scores,
                    btc_crashing=bool(btc_guard.get("crashing")) if isinstance(btc_guard, dict) else False,
                ).regime
        return "NEUTRAL"

    def _position_market_context(self, symbol: str) -> Dict[str, Any]:
        state = self.market.get(symbol); ema = self.market.ema100.get(symbol, 0.0)
        trend = "BULLISH" if ema and state.last_price > ema else "NEUTRAL"
        return {"ema_100": trend, "market": {"overall": trend}, "volatility": "NORMAL"}

    def _atr_percent(self, symbol: str) -> Optional[float]:
        price = self.market.price.get(symbol, 0.0); atr = self.market.atr.get(symbol, 0.0)
        if price <= 0 or atr <= 0: return None
        return atr / price * 100.0

    def _ema_trend(self, symbol: str) -> str:
        ema = self.market.ema100.get(symbol, 0.0); price = self.market.price.get(symbol, 0.0)
        if not ema or not price: return "NEUTRAL"
        return "BULLISH" if price > ema else "NEUTRAL"


__all__ = ["ShadowMarketState", "ShadowTradeManagerRuntime"]
