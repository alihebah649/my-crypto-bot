"""Part-6 risk gateway used by the application composition layer."""
from __future__ import annotations
from dataclasses import dataclass
import math
from typing import Any, Optional, Protocol
from .integration_contracts import RiskSizingApproval, RiskSizingRequest
from .part6_risk import MarketContext, PositionSizeCalculator, RiskController, RiskDecision, RiskRejectReason, SymbolExposure

class PortfolioSnapshotProvider(Protocol):
    def snapshot(self) -> Any: ...
class MarketContextProvider(Protocol):
    def get_context(self, symbol: str) -> MarketContext: ...
class SymbolExposureProvider(Protocol):
    def get_exposure(self, symbol: str) -> Optional[SymbolExposure]: ...

@dataclass(slots=True)
class CoreRiskGateway:
    controller: RiskController
    position_sizer: PositionSizeCalculator
    portfolio_provider: PortfolioSnapshotProvider
    market_provider: MarketContextProvider
    exposure_provider: Optional[SymbolExposureProvider] = None
    correlation_provider: Any = None
    quantity_normalizer: Any = None

    def approve(self, request: RiskSizingRequest) -> RiskSizingApproval:
        try:
            request_values = {
                "leverage": request.leverage,
                "account_equity": request.account_equity,
                "free_balance": request.free_balance,
                "entry_price": request.entry_price,
                "stop_loss": request.stop_loss,
                "estimated_fee": request.estimated_fee,
                "maintenance_margin": request.maintenance_margin,
            }
            normalized_request = {}
            for name, raw_value in request_values.items():
                try:
                    value = float(raw_value)
                except (TypeError, ValueError, OverflowError):
                    return self._reject(f"INVALID_{name.upper()}")
                if not math.isfinite(value):
                    return self._reject(f"INVALID_{name.upper()}")
                if name in {"estimated_fee", "maintenance_margin"} and value < 0:
                    return self._reject(f"INVALID_{name.upper()}")
                normalized_request[name] = value
            leverage = normalized_request["leverage"]
            account_equity = normalized_request["account_equity"]
            free_balance = normalized_request["free_balance"]
            entry_price = normalized_request["entry_price"]
            stop_loss = normalized_request["stop_loss"]
            estimated_fee = normalized_request["estimated_fee"]
            maintenance_margin = normalized_request["maintenance_margin"]
            if leverage != 1.0: return self._reject("LEVERAGE_NOT_ALLOWED_SPOT")
            if account_equity <= 0 or free_balance <= 0: return self._reject("INVALID_ACCOUNT")
            if entry_price <= 0 or stop_loss <= 0: return self._reject("INVALID_MARKET_DATA")
            if entry_price == stop_loss: return self._reject("INVALID_STOP_DISTANCE")
            portfolio = self.portfolio_provider.snapshot()
            market = self.market_provider.get_context(request.symbol)
            portfolio_values = (
                portfolio.account_equity,
                portfolio.free_margin,
                portfolio.used_margin,
                portfolio.account_balance,
            )
            if not all(math.isfinite(float(value)) for value in portfolio_values):
                return self._reject("INVALID_ACCOUNT_SNAPSHOT")
            if (
                float(portfolio.account_equity) <= 0
                or float(portfolio.account_balance) < 0
                or float(portfolio.free_margin) < 0
                or float(portfolio.used_margin) < 0
                or int(getattr(portfolio, "open_positions", 0) or 0) < 0
            ):
                return self._reject("INVALID_ACCOUNT_SNAPSHOT")
            market_values = (
                market.last_price, market.bid, market.ask, market.spread_percent,
                market.atr, market.volume, market.volatility,
            )
            if not all(math.isfinite(float(value)) for value in market_values):
                return self._reject("INVALID_MARKET_DATA")
            if (
                float(market.last_price) <= 0 or float(market.bid) <= 0
                or float(market.ask) <= 0 or float(market.bid) > float(market.ask)
                or float(market.spread_percent) < 0 or float(market.atr) < 0
                or float(market.volume) < 0 or float(market.volatility) < 0
            ):
                return self._reject("INVALID_MARKET_DATA")
            exposure = self.exposure_provider.get_exposure(request.symbol) if self.exposure_provider is not None else None
            if exposure is not None:
                exposure_values = (
                    exposure.exposure_percent,
                    exposure.total_quantity,
                    exposure.total_value,
                )
                if not all(math.isfinite(float(value)) for value in exposure_values):
                    return self._reject("INVALID_SYMBOL_EXPOSURE")
                if any(float(value) < 0 for value in exposure_values):
                    return self._reject("INVALID_SYMBOL_EXPOSURE")
            correlation_score = 0.0
            correlation_unavailable_reason = None
            correlation_enabled = (
                self.controller.config.options.enable_correlation_control
                and self.controller.config.correlation.enabled
            )
            open_positions = int(getattr(portfolio, "open_positions", 0) or 0)
            if correlation_enabled:
                if self.correlation_provider is None:
                    if open_positions > 0:
                        correlation_unavailable_reason = "CORRELATION_DATA_UNAVAILABLE"
                else:
                    raw_correlation = self.correlation_provider.get_score(request.symbol)
                    if raw_correlation is None:
                        if open_positions > 0:
                            correlation_unavailable_reason = "CORRELATION_DATA_UNAVAILABLE"
                    else:
                        try:
                            correlation_score = float(raw_correlation)
                        except (TypeError, ValueError, OverflowError):
                            correlation_unavailable_reason = "CORRELATION_DATA_UNAVAILABLE"
                        else:
                            if not math.isfinite(correlation_score) or abs(correlation_score) > 1.0:
                                correlation_unavailable_reason = "CORRELATION_DATA_UNAVAILABLE"
            gate = self.controller.evaluate(
                account=portfolio,
                symbol=request.symbol,
                signal=request.trade_mode,
                market=market,
                symbol_exposure=exposure,
                correlation_score=correlation_score,
            )
            if gate.decision is not RiskDecision.APPROVED:
                return self._reject(gate.reject_reason.name, metadata={**gate.metadata, "correlation_score": correlation_score})
            # Preserve higher-priority portfolio/position-cap rejections from
            # the risk controller; only reject for missing correlation data if
            # every earlier hard gate would otherwise approve this entry.
            if correlation_unavailable_reason is not None:
                return self._reject(correlation_unavailable_reason)

            config = self.position_sizer.config.position_sizing
            sizing = self.position_sizer.calculate(
                account_equity=account_equity,
                entry_price=entry_price,
                stop_loss=stop_loss,
                leverage=1.0,
                target_position_value=config.target_position_value,
            )
            sizing_values = (
                sizing.quantity,
                sizing.position_value,
                sizing.risk_amount,
                sizing.stop_distance,
            )
            if not all(math.isfinite(float(value)) for value in sizing_values):
                return self._reject("INVALID_POSITION_SIZE")
            try:
                quantity = float(sizing.quantity)
                if self.quantity_normalizer is not None:
                    quantity = float(self.quantity_normalizer.normalize(
                        symbol=request.symbol, quantity=quantity, price=request.entry_price
                    ))
            except (TypeError, ValueError, OverflowError):
                return self._reject("INVALID_POSITION_SIZE")
            if not math.isfinite(quantity) or quantity <= 0:
                return self._reject("INVALID_POSITION_SIZE")
            position_value = quantity * entry_price
            if not math.isfinite(position_value) or position_value <= 0:
                return self._reject("INVALID_POSITION_SIZE")
            if position_value < config.minimum_position_size: return self._reject("POSITION_TOO_SMALL")
            if position_value > config.maximum_position_size: return self._reject("MAX_POSITION_EXCEEDED")
            equity = max(float(portfolio.account_equity), 0.0)
            current_exposure = max(float(portfolio.used_margin), 0.0)
            max_exposure = equity * config_for_exposure(self.position_sizer.config) / 100.0
            prospective_exposure = current_exposure + position_value
            if not all(math.isfinite(value) for value in (equity, current_exposure, max_exposure, prospective_exposure)):
                return self._reject("INVALID_PORTFOLIO_EXPOSURE")
            sizing_metadata = {
                "target_position_value": float(config.target_position_value),
                "risk_position_value": float(sizing.position_value),
                "risk_quantity": float(sizing.quantity),
                "risk_amount": float(sizing.risk_amount),
                "stop_distance": float(sizing.stop_distance),
                "trade_mode": request.trade_mode,
                "correlation_score": correlation_score,
            }
            if prospective_exposure > max_exposure:
                return self._reject(RiskRejectReason.MAX_PORTFOLIO_EXPOSURE.name, metadata={
                    "current_exposure": current_exposure,
                    "position_value": position_value,
                    "prospective_exposure": prospective_exposure,
                    "max_exposure": max_exposure,
                    **sizing_metadata,
                })
            capital_required = position_value
            total_required = capital_required + estimated_fee + maintenance_margin
            if not math.isfinite(total_required):
                return self._reject("INVALID_CAPITAL_REQUIREMENT")
            if total_required > free_balance:
                return self._reject("INSUFFICIENT_BALANCE", metadata={
                    "capital_required": capital_required,
                    "estimated_fee": estimated_fee,
                    "maintenance_margin": maintenance_margin,
                    "free_balance": free_balance,
                    **sizing_metadata,
                })
            return RiskSizingApproval(
                approved=True, reason="APPROVED", quantity=quantity, position_value=position_value,
                capital_required=capital_required, risk_amount=sizing.risk_amount, stop_distance=sizing.stop_distance, leverage=1.0,
                metadata={
                    "risk_percent": config.risk_per_trade_percent,
                    "target_position_value": config.target_position_value,
                    "risk_position_value": sizing.position_value,
                    "source": "TradeManager.Part6",
                    "estimated_fee": estimated_fee,
                    "trade_mode": request.trade_mode,
                    "correlation_score": correlation_score,
                },
            )
        except Exception as exc:
            return self._reject("RISK_GATE_ERROR", metadata={"error": str(exc)})

    @staticmethod
    def _reject(reason: str, metadata: Optional[dict[str, Any]] = None) -> RiskSizingApproval:
        return RiskSizingApproval(approved=False, reason=reason, metadata=dict(metadata or {}))

def config_for_exposure(config) -> float:
    return float(config.exposure.max_portfolio_exposure_percent)

__all__ = ["PortfolioSnapshotProvider", "MarketContextProvider", "SymbolExposureProvider", "CoreRiskGateway"]
