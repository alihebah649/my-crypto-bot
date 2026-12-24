"""Production-profile entry authorization for offline Paper replay.

The strategy/Brain/Entry-v2 path is re-evaluated from closed historical bars.
The module contains no exchange client, database, Render, or order execution
code. Each authorizer represents one production orchestration profile.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from types import SimpleNamespace
from typing import Any, Callable, Mapping

from core.brain_authority import GuardedBrainAuthority
from core.brain_market_regime import derive_market_breadth
from core.entry_freshness_audit import (
    audit_5m_entry_freshness,
    entry_execution_freshness_allowed,
    hosted_paper_entry_freshness_allowed,
)
from core.paper_risk_overlay import (
    REENTRY_COOLDOWN_SECONDS,
    loss_cooldown_remaining,
    paper_entry_economics,
    strong_bullish_btc_exception,
)
from engine.entry_target_rr import calculate_target_rr
from engine.entry_v2_adapter import EntryV2MarketFacts
from engine.entry_v2_capture import capture_entry_v2


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _rows(view: Any, symbol: str, timeframe: str) -> list[dict[str, Any]]:
    """Convert verified ReplayCandle objects to the production strategy shape."""
    converted: list[dict[str, Any]] = []
    for candle in view.get(symbol, timeframe):
        converted.append({
            "open_time": candle.open_time_ms,
            "close_time": candle.close_time_ms,
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
            "volume": candle.volume,
            "is_closed": True,
        })
    return converted


def historical_btc_crash_guard(
    candidate: Any,
    view: Any,
    *,
    require_ready: bool,
) -> dict[str, Any]:
    """Replay the existing 3-closed-1h-close / -3% BTC crash rule."""
    del candidate  # The guard uses only the time-aligned BTC history.
    rows = view.get("BTCUSDT", "1h")
    if len(rows) < 3:
        return {
            "ready": not require_ready,
            "crashing": False,
            "drop_percent": None,
            "reason": "BTC_1H_HISTORY_INSUFFICIENT",
            "closed_bars": len(rows),
        }
    recent = rows[-3:]
    closes = [float(row.close) for row in recent]
    recent_high = max(closes)
    if recent_high <= 0:
        return {
            "ready": False,
            "crashing": False,
            "drop_percent": None,
            "reason": "BTC_1H_HISTORY_INVALID",
            "closed_bars": len(rows),
        }
    drop_percent = (closes[-1] - recent_high) / recent_high * 100.0
    return {
        "ready": True,
        "crashing": drop_percent <= -3.0,
        "drop_percent": drop_percent,
        "reason": "BTC_CLOSE_DROP_3_PERCENT" if drop_percent <= -3.0 else "PASS",
        "closed_bars": len(rows),
    }


@dataclass(frozen=True, slots=True)
class _ProfileConfig:
    name: str
    expected_source: str
    hosted: bool
    minimum_rows: Mapping[str, int]
    allow_main_seller_pressure_trial: bool = False


class _ProfileReplayAuthorizer:
    """Shared deterministic strategy -> Entry-v2 -> Brain profile boundary."""

    def __init__(
        self,
        *,
        config: _ProfileConfig,
        market_regime_provider: Callable[[Any, Any, Mapping[str, Any]], str] | None,
        btc_guard_provider: Callable[[Any, Any], Mapping[str, Any]] | None,
        fee_rate: float,
        brain: GuardedBrainAuthority | None = None,
    ) -> None:
        if market_regime_provider is not None and not callable(market_regime_provider):
            raise ValueError("market_regime_provider must be callable when supplied")
        normalized_fee = _finite(fee_rate)
        if normalized_fee is None or normalized_fee < 0 or normalized_fee >= 0.5:
            raise ValueError("fee_rate must be finite and in [0, 0.5)")
        self.config = config
        self.market_regime_provider = market_regime_provider
        self.btc_guard_provider = btc_guard_provider
        self.fee_rate = normalized_fee
        self.brain = brain or GuardedBrainAuthority()

    @staticmethod
    def _block(reason: str, **details: Any) -> dict[str, Any]:
        return {"allowed": False, "reason": reason, **details}

    @staticmethod
    def _lane_score(score: Mapping[str, Any], mode: str) -> float | None:
        return _finite(
            score.get("scalp_score") if mode == "SCALP" else score.get("swing_score")
        )

    @staticmethod
    def _hosted_feed_receipts(candidate: Any) -> dict[str, Any] | None:
        receipts = candidate.decision_feed_received_at_ms
        required_limits = {
            "ticker": 60_000,
            "5m": 180_000,
            "15m": 180_000,
            "1h": 180_000,
            "4h": 180_000,
            "btc_ticker": 60_000,
            "btc_1h": 180_000,
        }
        if not isinstance(receipts, Mapping):
            return {
                "reason": "DECISION_FEED_RECEIPT_TIMESTAMPS_REQUIRED",
                "missing": sorted(required_limits),
            }
        ages: dict[str, int] = {}
        for name, maximum_age in required_limits.items():
            received_at = _finite(receipts.get(name))
            if received_at is None or not received_at.is_integer():
                return {
                    "reason": "DECISION_FEED_RECEIPT_TIMESTAMP_INVALID",
                    "feed": name,
                }
            received_ms = int(received_at)
            age_ms = int(candidate.decision_time_ms) - received_ms
            if age_ms < 0:
                return {
                    "reason": "DECISION_FEED_RECEIPT_FROM_FUTURE",
                    "feed": name,
                }
            if age_ms > maximum_age:
                return {
                    "reason": "DECISION_FEED_RECEIPT_STALE",
                    "feed": name,
                    "age_ms": age_ms,
                    "maximum_age_ms": maximum_age,
                }
            ages[name] = age_ms
        return {"ages_ms": ages, "ready": True}

    @staticmethod
    def _active_modes(candidate: Any) -> set[str]:
        return {
            str(item.get("trade_mode") or "SWING").upper()
            for item in candidate.active_positions
            if str(item.get("symbol") or "").upper() == candidate.symbol
            and str(item.get("status") or "").upper()
            in {"OPEN", "HOLD", "REVIEW_REQUIRED", "PARTIALLY_CLOSED"}
        }

    @staticmethod
    def _closed_position_views(candidate: Any) -> list[Any]:
        result = []
        for item in candidate.closed_positions:
            result.append(SimpleNamespace(
                symbol=str(item.get("symbol") or "").upper(),
                realized_pnl=item.get("realized_pnl", 0.0),
                closed_at=item.get("closed_at", 0.0),
            ))
        return result

    def _market_rows(self, candidate: Any, view: Any) -> dict[str, list[dict[str, Any]]]:
        return {
            timeframe: _rows(view, candidate.symbol, timeframe)
            for timeframe in ("5m", "15m", "1h", "4h")
        }

    def _freshness(
        self,
        candidate: Any,
        frames: Mapping[str, list[dict[str, Any]]],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        captured_at = candidate.decision_time_ms / 1000.0
        trigger = audit_5m_entry_freshness(
            candles_5m=list(frames.get("5m") or []),
            captured_at=captured_at,
        )
        setup = audit_5m_entry_freshness(
            candles_5m=list(frames.get("15m") or []),
            captured_at=captured_at,
        )
        return trigger, setup

    def _score(
        self,
        candidate: Any,
        frames: Mapping[str, list[dict[str, Any]]],
    ) -> tuple[dict[str, Any] | None, str | None]:
        from dual_mode_strategy import score_symbol

        snapshot = candidate.strategy_snapshot
        snapshot = dict(snapshot) if isinstance(snapshot, Mapping) else {}
        captured_at_ms = int(candidate.snapshot_captured_at_ms)
        if captured_at_ms > int(candidate.decision_time_ms):
            return None, "STRATEGY_SNAPSHOT_FROM_FUTURE"

        source = str(snapshot.get("market_data_source") or "").strip().upper()
        if not source or source != self.config.expected_source:
            return None, "MARKET_DATA_SOURCE_MISMATCH"

        price = _finite(snapshot.get("price"))
        if price is None:
            # A missing captured ticker price can only be approximated by the
            # last known closed 5m close. The report exposes this provenance.
            rows_5m = frames.get("5m") or []
            price = _finite(rows_5m[-1].get("close")) if rows_5m else None
            if price is None:
                return None, "DECISION_PRICE_UNAVAILABLE"
            price_source = "LAST_CLOSED_5M_CLOSE_APPROXIMATION"
        else:
            price_source = "TIMESTAMPED_STRATEGY_SNAPSHOT"

        if price <= 0:
            return None, "INVALID_DECISION_PRICE"

        try:
            scored = score_symbol(
                candidate.symbol,
                {
                    "lastPrice": price,
                    "market_data_source": source,
                },
                list(frames.get("15m") or []),
                list(frames.get("5m") or []),
                list(frames.get("1h") or []),
                list(frames.get("4h") or []),
                captured_at=candidate.decision_time_ms / 1000.0,
            )
        except Exception as exc:
            return None, f"STRATEGY_EVALUATION_ERROR:{type(exc).__name__}"

        if not isinstance(scored, dict):
            return None, "INVALID_STRATEGY_RESULT"
        if str(scored.get("data_status") or "").upper() in {
            "INVALID_MARKET_DATA", "INSUFFICIENT_DATA"
        }:
            return None, str(scored.get("data_status"))

        scored["market_data_source"] = source
        scored["replay_decision_price_source"] = price_source
        scored["replay_snapshot_captured_at_ms"] = captured_at_ms

        lane_score = self._lane_score(scored, candidate.trade_mode)
        if lane_score is None:
            return None, "LANE_SCORE_UNAVAILABLE"
        if not math.isclose(
            lane_score,
            float(candidate.score),
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            return None, "STRATEGY_SCORE_SNAPSHOT_MISMATCH"

        # The existing strategy itself decides whether SCALP or SWING is the
        # selected lane when both signals are BUY. Never manufacture dual-lane
        # selection inside the replay authorizer.
        if str(scored.get(f"{candidate.trade_mode.lower()}_signal") or "").upper() != "BUY":
            return None, "SELECTED_LANE_SIGNAL_NOT_BUY"
        selected_mode = str(scored.get("trade_mode") or "").upper()
        if selected_mode in {"SCALP", "SWING"} and selected_mode != candidate.trade_mode:
            return None, "STRATEGY_SELECTED_DIFFERENT_LANE"

        return scored, None

    def _btc_guard(self, candidate: Any, view: Any) -> dict[str, Any]:
        try:
            value = (
                self.btc_guard_provider(candidate, view)
                if callable(self.btc_guard_provider)
                else historical_btc_crash_guard(
                    candidate,
                    view,
                    require_ready=True,
                )
            )
        except Exception as exc:
            return {
                "ready": False,
                "crashing": False,
                "reason": f"BTC_GUARD_ERROR:{type(exc).__name__}",
            }
        if isinstance(value, Mapping):
            return {
                "ready": value.get("ready") is True,
                "crashing": value.get("crashing") is True,
                "drop_percent": value.get("drop_percent"),
                "reason": str(value.get("reason") or "BTC_GUARD"),
            }
        return {"ready": False, "crashing": False, "reason": "BTC_GUARD_INVALID_RESULT"}

    def _brain_decision(
        self,
        candidate: Any,
        scored: Mapping[str, Any],
        *,
        mode: str,
        market_regime: str,
        active_modes: set[str],
        capture: Any,
        entry_v2_shadow: Mapping[str, Any],
    ) -> Any:
        return self.brain.evaluate_entry(
            candidate.symbol,
            {
                **dict(scored),
                "trade_mode": mode,
                "signal": "BUY",
                "score": candidate.score,
            },
            trade_mode=mode,
            market_regime=market_regime,
            existing_position=mode in active_modes,
            capture_id=capture.capture_id,
            entry_v2_shadow=entry_v2_shadow,
            paper_trial_seller_pressure_veto=bool(
                self.config.allow_main_seller_pressure_trial
                and self.config.name == "MAIN"
                and mode == "SCALP"
            ),
        )

    def _authorize(self, candidate: Any, view: Any) -> dict[str, Any]:
        if candidate.trade_mode not in {"SCALP", "SWING"}:
            return self._block("UNSUPPORTED_TRADE_MODE")
        if self.config.hosted:
            receipt_audit = self._hosted_feed_receipts(candidate)
            if receipt_audit is None or receipt_audit.get("ready") is not True:
                return self._block(
                    str((receipt_audit or {}).get("reason") or "DECISION_FEED_RECEIPT_INVALID"),
                    feed_receipt_audit=receipt_audit,
                )
        threshold = 65.0 if candidate.trade_mode == "SCALP" else 80.0
        if candidate.score < threshold:
            return self._block(
                "SCORE_BELOW_FIXED_LANE_THRESHOLD",
                score=candidate.score,
                required_score=threshold,
            )

        frames = self._market_rows(candidate, view)
        for timeframe, minimum in self.config.minimum_rows.items():
            if len(frames.get(timeframe) or []) < minimum:
                return self._block(
                    "INSUFFICIENT_CLOSED_HISTORY",
                    timeframe=timeframe,
                    available=len(frames.get(timeframe) or []),
                    required=minimum,
                )

        scored, score_error = self._score(candidate, frames)
        if score_error:
            return self._block(score_error)
        assert scored is not None
        mode = candidate.trade_mode
        brain_context_incomplete = (
            mode == "SCALP"
            and not (
                "scalp_confirmed_reversal" in scored
                or "scalp_recovery_confirmation" in scored
            )
        ) or (
            mode == "SWING"
            and ("swing_score" not in scored or "swing_signal" not in scored)
        )
        # MAIN's production Brain gate deliberately bypasses incomplete context
        # and records BYPASS_INCOMPLETE_CONTEXT. Hosted labs instead reject
        # missing selected-lane context before reaching their Brain call.
        main_brain_context_bypass = bool(
            not self.config.hosted and brain_context_incomplete
        )
        if self.config.hosted and brain_context_incomplete:
            return self._block("BRAIN_CONTEXT_INCOMPLETE")

        # Reapply the production duplicate-position/cooldown boundary using
        # only positions closed/opened before this historical decision.
        active_modes = self._active_modes(candidate)
        active_any = bool(active_modes)
        if mode in active_modes:
            return self._block("EXISTING_SAME_LANE_POSITION", active_modes=sorted(active_modes))
        if not self.config.hosted:
            both_buy = (
                str(scored.get("scalp_signal") or "").upper() == "BUY"
                and str(scored.get("swing_signal") or "").upper() == "BUY"
            )
            if both_buy and active_any:
                return self._block(
                    "SAME_UNDERLYING_SIGNAL_ALREADY_ACTIVE",
                    active_modes=sorted(active_modes),
                )

        cooldown = loss_cooldown_remaining(
            self._closed_position_views(candidate),
            candidate.symbol,
            now=candidate.decision_time_ms / 1000.0,
            cooldown_seconds=REENTRY_COOLDOWN_SECONDS,
        )
        if cooldown > 0:
            return self._block("LOSS_COOLDOWN", remaining_seconds=round(cooldown, 3))

        trigger_freshness, setup_freshness = self._freshness(candidate, frames)
        if self.config.hosted:
            if not hosted_paper_entry_freshness_allowed(trigger_freshness, mode):
                return self._block(
                    "STALE_ENTRY_DATA",
                    freshness=trigger_freshness,
                )
        else:
            trigger_fresh = trigger_freshness.get("state") in {"FRESH", "RECENT"}
            setup_age = _finite(setup_freshness.get("decision_candle_age_seconds"))
            setup_close_ms = _finite(setup_freshness.get("decision_candle_close_time_ms"))
            setup_fresh = (
                setup_age is not None
                and 0.0 <= setup_age <= 930.0
                and setup_close_ms is not None
                and setup_close_ms <= candidate.decision_time_ms
            )
            main_freshness_allowed = bool(
                trigger_fresh and setup_fresh
            )
            if not main_freshness_allowed:
                return self._block(
                    "MAIN_ENTRY_FRESHNESS_REJECTED",
                    trigger_freshness=trigger_freshness,
                    setup_freshness=setup_freshness,
                )
            if not entry_execution_freshness_allowed(trigger_freshness, mode):
                return self._block("STALE_ENTRY_DATA", freshness=trigger_freshness)

        price = _finite(scored.get("price"))
        atr = _finite(scored.get("atr"))
        if price is None or atr is None or price <= 0 or atr <= 0:
            return self._block("INVALID_PRICE_OR_ATR")
        expected_stop = price - 2.0 * atr
        if expected_stop <= 0 or not math.isclose(
            expected_stop,
            float(candidate.stop_loss),
            rel_tol=1e-8,
            abs_tol=max(1e-8, price * 1e-8),
        ):
            return self._block(
                "ENTRY_STOP_SNAPSHOT_MISMATCH",
                expected_stop=expected_stop,
                candidate_stop=candidate.stop_loss,
            )

        btc_guard = self._btc_guard(candidate, view)
        if not btc_guard["ready"]:
            return self._block("BTC_GUARD_CONTEXT_UNAVAILABLE", btc_guard=btc_guard)
        if btc_guard["crashing"] and not (
            mode == "SWING" and strong_bullish_btc_exception(scored)
        ):
            return self._block("BTC_CRASH_GUARD", btc_guard=btc_guard)

        market_breadth_evidence: dict[str, Any] | None = None
        if main_brain_context_bypass:
            market_regime = "UNKNOWN"
            market_regime_source = "BRAIN_CONTEXT_BYPASS"
            market_breadth_evidence = {
                "available": False,
                "reason": "BRAIN_CONTEXT_INCOMPLETE",
                "decision": "BYPASS_INCOMPLETE_CONTEXT",
            }
        else:
            try:
                if callable(self.market_regime_provider):
                    market_regime = self.market_regime_provider(candidate, view, scored)
                    market_regime_source = "EXTERNAL_TIMESTAMP_ALIGNED_PROVIDER"
                else:
                    breadth = candidate.market_breadth_snapshot
                    if not isinstance(breadth, Mapping):
                        return self._block(
                            "MARKET_BREADTH_UNAVAILABLE",
                            reason_detail="TIMESTAMPED_MARKET_BREADTH_SNAPSHOT_REQUIRED",
                        )
                    captured_at = _finite(breadth.get("captured_at_ms"))
                    if captured_at is None or not captured_at.is_integer():
                        return self._block("MARKET_BREADTH_CAPTURE_TIME_INVALID")
                    age_ms = int(candidate.decision_time_ms) - int(captured_at)
                    if age_ms < 0 or age_ms > 180_000:
                        return self._block(
                            "MARKET_BREADTH_SNAPSHOT_STALE_OR_FUTURE",
                            age_ms=age_ms,
                            maximum_age_ms=180_000,
                        )
                    strategies = breadth.get("strategies")
                    expected_symbols_raw = breadth.get("expected_symbols")
                    if not isinstance(strategies, Mapping) or not isinstance(
                        expected_symbols_raw, (list, tuple)
                    ):
                        return self._block("MARKET_BREADTH_SNAPSHOT_INVALID")
                    expected_symbols = [
                        str(symbol or "").strip().upper()
                        for symbol in expected_symbols_raw
                    ]
                    if (
                        not expected_symbols
                        or "BTCUSDT" not in expected_symbols
                        or any(not symbol for symbol in expected_symbols)
                        or len(expected_symbols) != len(set(expected_symbols))
                    ):
                        return self._block("MARKET_BREADTH_EXPECTED_UNIVERSE_INVALID")
                    normalized_strategies = {
                        str(symbol or "").strip().upper(): record
                        for symbol, record in strategies.items()
                    }
                    if set(normalized_strategies) != set(expected_symbols):
                        return self._block(
                            "MARKET_BREADTH_UNIVERSE_INCOMPLETE",
                            expected_symbols=len(expected_symbols),
                            received_symbols=len(normalized_strategies),
                        )
                    for symbol in expected_symbols:
                        record = normalized_strategies.get(symbol)
                        if not isinstance(record, Mapping):
                            return self._block(
                                "MARKET_BREADTH_SYMBOL_CONTEXT_INVALID",
                                symbol=symbol,
                            )
                        record_captured_at = _finite(record.get("captured_at_ms"))
                        if record_captured_at is None or not record_captured_at.is_integer():
                            return self._block(
                                "MARKET_BREADTH_SYMBOL_CAPTURE_TIME_INVALID",
                                symbol=symbol,
                            )
                        record_age_ms = int(candidate.decision_time_ms) - int(record_captured_at)
                        if record_age_ms < 0 or record_age_ms > 180_000:
                            return self._block(
                                "MARKET_BREADTH_SYMBOL_SNAPSHOT_STALE_OR_FUTURE",
                                symbol=symbol,
                                age_ms=record_age_ms,
                                maximum_age_ms=180_000,
                            )
                        if str(record.get("market_data_source") or "").upper() != self.config.expected_source:
                            return self._block(
                                "MARKET_BREADTH_SOURCE_MISMATCH",
                                symbol=symbol,
                            )
                        bull = _finite(record.get("mtf_weighted_bull"))
                        bear = _finite(record.get("mtf_weighted_bear"))
                        if (
                            bull is None or bear is None
                            or bull < 0 or bear < 0
                            or not str(record.get("mtf_bias") or "").strip()
                        ):
                            return self._block(
                                "MARKET_BREADTH_SYMBOL_CONTEXT_INVALID",
                                symbol=symbol,
                            )
                    snapshot_btc_crashing = breadth.get("btc_crashing")
                    if not isinstance(snapshot_btc_crashing, bool):
                        return self._block("MARKET_BREADTH_BTC_GUARD_MISSING")
                    if snapshot_btc_crashing != bool(btc_guard["crashing"]):
                        return self._block("MARKET_BREADTH_BTC_GUARD_MISMATCH")
                    derived = derive_market_breadth(
                        normalized_strategies,
                        btc_crashing=bool(btc_guard["crashing"]),
                    )
                    market_regime = derived.regime
                    market_regime_source = "DERIVED_TIMESTAMPED_FULL_UNIVERSE"
                    market_breadth_evidence = {
                        **derived.to_dict(),
                        "captured_at_ms": int(captured_at),
                        "age_ms": age_ms,
                        "symbols": len(expected_symbols),
                        "source": market_regime_source,
                    }
            except Exception as exc:
                return self._block(
                    "MARKET_BREADTH_UNAVAILABLE",
                    reason_detail=f"{type(exc).__name__}:{str(exc)[:200]}",
                )
    
        market_regime = str(market_regime or "").strip().upper()
        if (
            not main_brain_context_bypass
            and market_regime not in {"BULL", "BEAR", "NEUTRAL", "TRANSITION"}
        ):
            return self._block("MARKET_REGIME_UNAVAILABLE")

        target_rr = calculate_target_rr(
            trade_mode=mode,
            entry_price=price,
            stop_loss=float(candidate.stop_loss),
            candles_by_timeframe=frames,
            candles_are_closed=True,
        )
        decision_spread = _finite(
            (candidate.strategy_snapshot or {}).get("decision_spread_percent")
            if isinstance(candidate.strategy_snapshot, Mapping)
            else None
        )
        if decision_spread is None:
            decision_spread = 0.0
        facts = EntryV2MarketFacts(
            legacy_result={
                **scored,
                "trade_mode": mode,
                "signal": "BUY",
                "score": candidate.score,
            },
            candles_5m=frames["5m"],
            candles_15m=frames["15m"],
            candles_1h=frames["1h"],
            candles_4h=frames["4h"],
            stop_distance_percent=(price - float(candidate.stop_loss)) / price * 100.0,
            reward_risk=target_rr.reward_risk,
            spread_percent=decision_spread,
            target_price=target_rr.target_price,
            target_source=target_rr.target_source,
            target_status=target_rr.status,
            btc_guard="CRASH_GUARD_PASS",
            candles_are_closed=True,
        )
        captured_at = datetime.fromtimestamp(
            candidate.decision_time_ms / 1000.0, tz=timezone.utc
        ).isoformat()
        capture = capture_entry_v2(
            candidate.symbol,
            facts,
            captured_at=captured_at,
        )
        scenario = capture.entry_scenario
        decision = capture.v2_decision
        structure = scenario.get("structure", {})
        by_tf = (
            structure.get("multi_candle_by_timeframe", {})
            if isinstance(structure, Mapping) else {}
        )
        five = by_tf.get("5m", {}) if isinstance(by_tf, Mapping) else {}
        fifteen = by_tf.get("15m", {}) if isinstance(by_tf, Mapping) else {}
        risk = scenario.get("risk", {})
        entry_v2_shadow = {
            "capture_id": capture.capture_id,
            "failed_gate": decision.get("failed_gate"),
            "v2_failed_gate": decision.get("failed_gate"),
            "approved": bool(decision.get("approved")),
            "decision": decision.get("decision"),
            "trade_mode": decision.get("trade_mode"),
            "stop_distance_percent": risk.get("stop_distance_percent"),
            "adaptive_scalp_shadow": dict(capture.adaptive_scalp_shadow or {}),
            "candle_patterns_5m": list(five.get("patterns", []) or []),
            "candle_patterns_15m": list(fifteen.get("patterns", []) or []),
        }
        brain_record = None
        brain_bypass_evidence: dict[str, Any] | None = None
        # MAIN invokes the Guarded Brain before its economics/source checks.
        # When the production context contract is incomplete, MAIN explicitly
        # bypasses Brain and continues downstream; hosted labs fail closed.
        if not self.config.hosted and main_brain_context_bypass:
            brain_bypass_evidence = {
                "authority_version": GuardedBrainAuthority.VERSION,
                "symbol": candidate.symbol,
                "trade_mode": mode,
                "stage": "ENTRY_GATE",
                "decision_state": "BYPASS_INCOMPLETE_CONTEXT",
                "reason": "BRAIN_CONTEXT_INCOMPLETE",
                "allowed": True,
            }
        elif not self.config.hosted:
            brain_record = self._brain_decision(
                candidate,
                scored,
                mode=mode,
                market_regime=market_regime,
                active_modes=active_modes,
                capture=capture,
                entry_v2_shadow=entry_v2_shadow,
            )
            if not brain_record.allowed:
                return self._block(
                    "BRAIN_AUTHORITY_REJECTED",
                    brain_reason=brain_record.brain_reason,
                    brain=brain_record.to_dict(),
                    entry_v2=entry_v2_shadow,
                    target_rr=target_rr.to_dict(),
                )

        economics = paper_entry_economics(
            trade_mode=mode,
            entry_price=price,
            stop_loss=float(candidate.stop_loss),
            target_price=target_rr.target_price,
            target_status=target_rr.status,
            reward_risk=target_rr.reward_risk,
            fee_rate=self.fee_rate,
        )
        if not economics.get("approved", False):
            return self._block(
                "ENTRY_ECONOMICS_REJECTED",
                reason_detail=economics.get("reason"),
                economics=economics,
                target_rr=target_rr.to_dict(),
                entry_v2=entry_v2_shadow,
            )

        if self.config.hosted:
            brain_record = self._brain_decision(
                candidate,
                scored,
                mode=mode,
                market_regime=market_regime,
                active_modes=active_modes,
                capture=capture,
                entry_v2_shadow=entry_v2_shadow,
            )
            if not brain_record.allowed:
                return self._block(
                    "BRAIN_AUTHORITY_REJECTED",
                    brain_reason=brain_record.brain_reason,
                    brain=brain_record.to_dict(),
                    entry_v2=entry_v2_shadow,
                    economics=economics,
                    target_rr=target_rr.to_dict(),
                )
        if brain_record is None and brain_bypass_evidence is None:
            return self._block("BRAIN_AUTHORITY_CONTEXT_UNRESOLVED")

        return {
            "allowed": True,
            "reason": "MAIN_AUTHORIZED" if self.config.name == "MAIN" else f"{self.config.name}_AUTHORIZED",
            "venue_profile": self.config.name,
            "score": candidate.score,
            "stop_loss": candidate.stop_loss,
            "market_regime": market_regime,
            "market_regime_source": market_regime_source,
            "market_breadth_evidence": market_breadth_evidence,
            "btc_guard": btc_guard,
            "freshness": {
                "trigger": trigger_freshness,
                "setup": setup_freshness,
            },
            "entry_v2": entry_v2_shadow,
            "economics": economics,
            "target_rr": target_rr.to_dict(),
            "brain": (
                brain_record.to_dict()
                if brain_record is not None else brain_bypass_evidence
            ),
            "brain_bypassed_incomplete_context": brain_bypass_evidence is not None,
            "strategy_recomputed": True,
            "decision_price_source": scored.get("replay_decision_price_source"),
        }


class MainPaperReplayAuthorizer(_ProfileReplayAuthorizer):
    """MAIN profile: dual-lane resolution, MAIN freshness and Binance reference."""

    def __init__(
        self,
        *,
        market_regime_provider: Callable[[Any, Any, Mapping[str, Any]], str] | None = None,
        btc_guard_provider: Callable[[Any, Any], Mapping[str, Any]] | None = None,
        fee_rate: float = 0.001,
        allow_main_seller_pressure_trial: bool = False,
        brain: GuardedBrainAuthority | None = None,
    ) -> None:
        super().__init__(
            config=_ProfileConfig(
                name="MAIN",
                expected_source="BINANCE",
                hosted=False,
                minimum_rows={"5m": 4, "15m": 100, "1h": 30, "4h": 30},
                allow_main_seller_pressure_trial=allow_main_seller_pressure_trial,
            ),
            market_regime_provider=market_regime_provider,
            btc_guard_provider=btc_guard_provider,
            fee_rate=fee_rate,
            brain=brain,
        )

    def __call__(self, candidate: Any, view: Any) -> dict[str, Any]:
        return self._authorize(candidate, view)


class HostedPaperReplayAuthorizer(_ProfileReplayAuthorizer):
    """BYBIT / OKX hosted profile: one selected lane, isolated venue context."""

    def __init__(
        self,
        venue: str,
        *,
        market_regime_provider: Callable[[Any, Any, Mapping[str, Any]], str] | None = None,
        btc_guard_provider: Callable[[Any, Any], Mapping[str, Any]] | None = None,
        fee_rate: float = 0.001,
        brain: GuardedBrainAuthority | None = None,
    ) -> None:
        normalized = str(venue or "").strip().upper()
        if normalized not in {"BYBIT", "OKX"}:
            raise ValueError("hosted replay venue must be BYBIT or OKX")
        super().__init__(
            config=_ProfileConfig(
                name=normalized,
                expected_source=normalized,
                hosted=True,
                minimum_rows={"5m": 20, "15m": 100, "1h": 30, "4h": 30},
            ),
            market_regime_provider=market_regime_provider,
            btc_guard_provider=btc_guard_provider,
            fee_rate=fee_rate,
            brain=brain,
        )

    def __call__(self, candidate: Any, view: Any) -> dict[str, Any]:
        return self._authorize(candidate, view)


__all__ = [
    "MainPaperReplayAuthorizer",
    "HostedPaperReplayAuthorizer",
    "historical_btc_crash_guard",
]
