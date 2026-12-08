"""Independent single-venue Paper bot runtime for Bybit and OKX."""

from __future__ import annotations

import logging
import math
import os
import time
from typing import Any, Callable, Mapping

from core.bybit_market_data import BybitMarketDataClient
from core.bybit_market_stream import BybitMarketStream
from core.hosted_paper_labs import HostedPaperLabRunner
from core.okx_market_data import OKXMarketDataClient
from core.okx_market_stream import OKXMarketStream
from core.paper_structural_stop_comparison_runtime import (
    PaperStructuralStopComparisonCoordinator,
)
from core.paper_price_action_pattern_runtime import PaperPriceActionPatternRuntime
from core.postgres_evidence_store import PostgresEvidenceStore
from core.venue_universe import TRADING_SYMBOLS

logger = logging.getLogger("ShadowMain.SingleVenuePaperBot")

VENUE_INTERVALS = ("5m", "15m", "1h", "4h")
SUPPORTED_STANDALONE_VENUES = ("BYBIT", "OKX")


def normalize_venue(value: str | None) -> str:
    venue = str(value or "").strip().upper()
    if venue not in SUPPORTED_STANDALONE_VENUES:
        raise ValueError(
            "PAPER_VENUE must be exactly BYBIT or OKX for the standalone venue entrypoint"
        )
    return venue


def apply_low_egress_defaults(environ: Mapping[str, str] | None = None) -> None:
    """Force the previously validated 30-second REST ticker transport."""
    target = os.environ if environ is None else environ
    target["PAPER_HOSTED_LAB_TICKER_TRANSPORT"] = "REST_POLL"
    target["PAPER_HOSTED_LAB_TICKER_POLL_INTERVAL_SECONDS"] = "30"
    if "PAPER_HOSTED_LAB_SCAN_BATCH" not in target:
        target["PAPER_HOSTED_LAB_SCAN_BATCH"] = "4"


def create_venue_components(
    venue: str,
    symbols: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Create only the public market-data client and stream for one venue."""
    selected = normalize_venue(venue)
    requested_symbols = list(symbols or TRADING_SYMBOLS)

    if selected == "BYBIT":
        return {
            "bybit_stream": BybitMarketStream(
                requested_symbols,
                intervals=VENUE_INTERVALS,
                base_url=os.getenv(
                    "BYBIT_MARKET_DATA_WS_URL",
                    "wss://stream.bybit.com/v5/public/spot",
                ).strip(),
                stale_after_seconds=30.0,
            ),
            "bybit_client": BybitMarketDataClient(
                base_url=os.getenv(
                    "BYBIT_MARKET_DATA_REST_URL",
                    "https://api.bybit.com",
                ).strip(),
            ),
        }

    return {
        "okx_stream": OKXMarketStream(
            requested_symbols,
            intervals=VENUE_INTERVALS,
            base_url=os.getenv(
                "OKX_MARKET_DATA_WS_PUBLIC_URL",
                "wss://ws.okx.com/ws/v5/public",
            ).strip(),
            business_base_url=os.getenv(
                "OKX_MARKET_DATA_WS_BUSINESS_URL",
                "wss://ws.okx.com/ws/v5/business",
            ).strip(),
            stale_after_seconds=30.0,
        ),
        "okx_client": OKXMarketDataClient(
            base_url=os.getenv(
                "OKX_MARKET_DATA_REST_URL",
                "https://openapi.okx.com",
            ).strip(),
        ),
    }


def _float_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) and value > 0 else float(default)


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = int(default)
    return max(minimum, min(maximum, value))


class SingleVenuePaperBotRuntime:
    """One exchange, one Paper account, one venue-specific evidence namespace."""

    def __init__(
        self,
        *,
        venue: str,
        database_url: str | None,
        telegram_notifier: Callable[[str], Any] | None = None,
        monitor_only: bool = False,
        connect_factory: Any = None,
        components: Mapping[str, Any] | None = None,
        symbols: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.venue = normalize_venue(venue)
        if not database_url and not monitor_only:
            raise ValueError("PAPER_EVIDENCE_DATABASE_URL (or DATABASE_URL) is required outside monitor-only mode")
        self.symbols = tuple(str(symbol).upper() for symbol in (symbols or TRADING_SYMBOLS))
        feeds = dict(components or create_venue_components(self.venue, self.symbols))
        expected = (
            {"bybit_stream", "bybit_client"}
            if self.venue == "BYBIT"
            else {"okx_stream", "okx_client"}
        )
        if not expected.issubset(feeds):
            raise ValueError(f"missing {self.venue} market-data components")

        scan_batch_size = _int_env(
            "PAPER_HOSTED_LAB_SCAN_BATCH", 4, minimum=1, maximum=8
        )
        self.runner = HostedPaperLabRunner(
            symbols=list(self.symbols),
            binance_stream=None,
            bybit_stream=feeds.get("bybit_stream"),
            okx_stream=feeds.get("okx_stream"),
            database_url=database_url,
            bybit_client=feeds.get("bybit_client"),
            okx_client=feeds.get("okx_client"),
            initial_cash=_float_env("PAPER_INITIAL_CASH", 1000.0),
            fee_rate=_float_env("PAPER_FEE_RATE", 0.001),
            scan_batch_size=scan_batch_size,
            enabled_venues=[self.venue],
            monitor_only=bool(monitor_only),
            connect_factory=connect_factory,
            telegram_notifier=telegram_notifier,
        )
        if not self.runner.enabled:
            raise RuntimeError(
                f"{self.venue} Paper runner initialization failed: "
                f"{self.runner.start_error or 'UNKNOWN'}"
            )

        self.lab = self.runner.labs[self.venue]
        self.coordinator: PaperStructuralStopComparisonCoordinator | None = None
        self._structural_store: PostgresEvidenceStore | None = None
        self._pattern_store: PostgresEvidenceStore | None = None
        self.pattern_runtime: PaperPriceActionPatternRuntime | None = None
        self._existing_positions_seeded = False
        self._last_cycle_at: float | None = None
        self._started = False

        if not monitor_only:
            self._attach_structural_stop_comparison(
                database_url=database_url,
                connect_factory=connect_factory,
            )
            self._attach_price_action_pattern_runtime(
                database_url=database_url,
                connect_factory=connect_factory,
            )

    def _attach_structural_stop_comparison(
        self,
        *,
        database_url: str,
        connect_factory: Any = None,
    ) -> None:
        context_key = f"HOSTED_{self.venue}"
        self._structural_store = PostgresEvidenceStore(
            database_url,
            evidence_type=f"PAPER_STRUCTURAL_STOP_COMPARISON_{self.venue}_HOSTED_LAB",
            max_records=20_000,
            connect_factory=connect_factory,
        )
        coordinator = PaperStructuralStopComparisonCoordinator(logger=logger)
        coordinator.add_context(
            context_key=context_key,
            venue=self.venue,
            venue_mode=f"{self.venue}_HOSTED_PAPER_LAB",
            repository=self.lab.repository,
            stream=self.lab.stream,
            runtime=self.lab.runtime,
            evidence_store=self._structural_store,
            entry_capture_store=self.lab.entry_captures,
            restore=True,
        )
        self.coordinator = coordinator

        original_persist = self.lab._persist_candidate_capture

        def _persist_candidate_capture_with_stop_shadow(
            capture: Any,
            *,
            _original=original_persist,
            _lab=self.lab,
            _context_key=context_key,
            **kwargs: Any,
        ) -> Any:
            result = _original(capture, **kwargs)
            if str(kwargs.get("decision") or "").upper() == "PAPER_POSITION_OPENED":
                position_id = str(kwargs.get("position_id") or "").strip()
                getter = getattr(_lab.repository, "get", None)
                position = getter(position_id) if position_id and callable(getter) else None
                if position is not None and self.coordinator is not None:
                    try:
                        self.coordinator.register_start(
                            _context_key,
                            position,
                            capture.to_dict(),
                        )
                    except Exception:
                        logger.exception(
                            "[PAPER-STRUCTURAL-STOP-COMPARISON] standalone START observer failed "
                            "venue=%s position_id=%s",
                            _lab.venue,
                            position_id,
                        )
            return result

        self.lab._persist_candidate_capture = _persist_candidate_capture_with_stop_shadow

    def _attach_price_action_pattern_runtime(
        self,
        *,
        database_url: str,
        connect_factory: Any = None,
    ) -> None:
        """Attach read-only pattern research to this venue's local candle cache."""
        self._pattern_store = PostgresEvidenceStore(
            database_url,
            evidence_type=f"PAPER_PRICE_ACTION_PATTERNS_{self.venue}_HOSTED_LAB",
            max_records=10_000,
            connect_factory=connect_factory,
        )
        self.pattern_runtime = PaperPriceActionPatternRuntime(
            venue=self.venue,
            venue_mode=f"{self.venue}_HOSTED_PAPER_LAB",
            stream=self.lab.stream,
            symbols=self.symbols,
            evidence_store=self._pattern_store,
            fee_rate_per_side=float(getattr(self.lab.adapter, "fee_rate", 0.001) or 0.001),
            logger=logger,
        )

    def start(self) -> None:
        if self._started:
            return
        self.runner.start()
        self._started = True
        logger.info(
            "[SINGLE-VENUE-PAPER-BOT] started venue=%s symbols=%d mode=%s ticker_transport=%s "
            "ticker_interval_seconds=%s",
            self.venue,
            len(self.symbols),
            "MONITOR_ONLY" if self.runner.monitor_only else "PAPER_ONLY",
            self.lab.ticker_transport,
            getattr(self.lab._ticker_poller, "interval_seconds", None),
        )

    def process_cycle(self) -> None:
        if not self._started:
            return
        self.runner.process_cycle()
        if self.pattern_runtime is not None:
            try:
                pattern_result = self.pattern_runtime.process_cycle()
                if pattern_result.get("detected") or pattern_result.get("completed"):
                    logger.info(
                        "[PAPER-PRICE-ACTION-CYCLE] venue=%s detected=%d completed=%d",
                        self.venue,
                        int(pattern_result.get("detected") or 0),
                        int(pattern_result.get("completed") or 0),
                    )
            except Exception:
                logger.exception("[PAPER-PRICE-ACTION] standalone observer failed venue=%s", self.venue)
        if (
            self.coordinator is not None
            and not self._existing_positions_seeded
            and self.lab.universe_ready
        ):
            result = self.coordinator.seed_existing_open_positions(f"HOSTED_{self.venue}")
            self._existing_positions_seeded = True
            logger.info(
                "[PAPER-STRUCTURAL-STOP-COMPARISON] standalone existing-position seed "
                "venue=%s result=%s",
                self.venue,
                result,
            )
        if self.coordinator is not None:
            self.coordinator.advance()
        self._last_cycle_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        payload = self.runner.snapshot()
        payload["service"] = "SINGLE_VENUE_PAPER_BOT"
        payload["venue"] = self.venue
        payload["last_cycle_at"] = self._last_cycle_at
        payload["structural_stop_comparison"] = (
            self.coordinator.snapshot()
            if self.coordinator is not None
            else {
                "available": False,
                "mode": "MONITOR_ONLY",
                "active_positions": 0,
                "trading_logic_changed": False,
            }
        )
        payload["price_action_patterns"] = (
            self.pattern_runtime.snapshot()
            if self.pattern_runtime is not None
            else {"available": False, "mode": "MONITOR_ONLY", "trading_logic_changed": False}
        )
        return payload

    def close(self) -> None:
        try:
            self.runner.close()
        finally:
            if self._structural_store is not None:
                self._structural_store.close()
                self._structural_store = None
            if self._pattern_store is not None:
                self._pattern_store.close()
                self._pattern_store = None


__all__ = [
    "SUPPORTED_STANDALONE_VENUES",
    "SingleVenuePaperBotRuntime",
    "apply_low_egress_defaults",
    "create_venue_components",
    "normalize_venue",
]
