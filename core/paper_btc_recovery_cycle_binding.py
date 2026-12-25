"""Explicit, disabled-by-default cycle binding for MAIN BTC Recovery observation.

This adapter defines where the existing read-only observer belongs in the
MAIN Paper lifecycle. It deliberately does not construct an observer, ledger,
or evidence store and performs no environment/database discovery.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.paper_btc_recovery_runtime_observer import (
    PaperBtcRecoveryRuntimeObserver,
)


class PaperBtcRecoveryCycleBinding:
    """Gate calls from MAIN's exit-protection pass to the BTC observer.

    Two independent switches must be enabled before any repository or evidence
    access can happen:
      1. this cycle binding's `enabled` flag;
      2. the injected observer's own `enabled` flag.

    Keep one binding and one observer instance across cycles so the observer
    can detect transitions between consecutive PositionRepository snapshots.
    The `protect_then_observe_then_continue_exit_watchdog` entrypoint provides
    the full callback order: existing Paper protection, optional observation,
    then original exit watchdog. The lower-level observation methods remain
    available for callers that already execute protection separately.
    This class is not wired into shadow_main.py.
    """

    def __init__(
        self,
        observer: PaperBtcRecoveryRuntimeObserver | None = None,
        *,
        enabled: bool = False,
    ) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("BTC Recovery cycle binding enabled must be boolean")
        if observer is not None and not isinstance(
            observer, PaperBtcRecoveryRuntimeObserver
        ):
            raise ValueError("an injected PaperBtcRecoveryRuntimeObserver is required")
        if enabled and observer is None:
            raise ValueError(
                "an observer must be injected before enabling BTC Recovery cycle binding"
            )
        self.observer = observer
        self.enabled = enabled

    def observe_after_exit_protection(
        self,
        *,
        repository: Any,
        score_by_symbol: Mapping[str, Any],
        btc_crashing: bool,
        observed_at: Any,
    ) -> dict[str, Any]:
        """Observe the post-overlay Paper state; never changes trading state."""
        if not self.enabled or self.observer is None:
            return {
                "status": "DISABLED",
                "reason": "CYCLE_BINDING_DISABLED",
                "observed_positions": 0,
                "events_recorded": 0,
                "results": [],
            }

        # The observer has a second independent enable switch. Its disabled
        # path returns before calling repository.get_all() or touching storage.
        try:
            return self.observer.observe_cycle(
                repository=repository,
                score_by_symbol=score_by_symbol,
                btc_crashing=btc_crashing,
                observed_at=observed_at,
            )
        except Exception as exc:
            # Evidence is advisory only: storage/observer failures must never
            # interrupt the caller's original Paper exit-watchdog path.
            return {
                "status": "OBSERVER_ERROR",
                "reason": "BTC_RECOVERY_OBSERVATION_FAILED",
                "error_type": type(exc).__name__,
                "observed_positions": 0,
                "events_recorded": 0,
                "results": [],
            }

    def observe_then_continue_exit_watchdog(
        self,
        *,
        exit_watchdog: Any,
        repository: Any,
        score_by_symbol: Mapping[str, Any],
        btc_crashing: bool,
        observed_at: Any,
    ) -> dict[str, Any]:
        """Run optional observation, then always call the original watchdog.

        The caller must invoke this only after MAIN's existing
        _apply_paper_exit_protection() has completed. Observer errors are
        converted to an advisory result; exceptions raised by the original
        exit watchdog itself are intentionally not swallowed.
        """
        if not callable(exit_watchdog):
            raise ValueError("original exit watchdog callback must be callable")
        observation = self.observe_after_exit_protection(
            repository=repository,
            score_by_symbol=score_by_symbol,
            btc_crashing=btc_crashing,
            observed_at=observed_at,
        )
        watchdog_result = exit_watchdog()
        return {
            "observation": observation,
            "exit_watchdog_result": watchdog_result,
        }


    def protect_then_observe_then_continue_exit_watchdog(
        self,
        *,
        exit_protection: Any,
        exit_watchdog: Any,
        repository: Any,
        score_by_symbol: Mapping[str, Any],
        btc_crashing: bool,
        observed_at: Any,
    ) -> dict[str, Any]:
        """Run the existing Paper protection, advisory observation, then watchdog.

        This helper defines the required call order without wiring itself into
        shadow_main.py. Protection errors propagate and prevent both observation
        and watchdog invocation; observer errors remain advisory and do not
        prevent the original watchdog; watchdog errors continue to propagate.
        """
        if not callable(exit_protection):
            raise ValueError("existing Paper exit protection callback must be callable")
        if not callable(exit_watchdog):
            raise ValueError("original exit watchdog callback must be callable")

        protection_result = exit_protection()
        observation = self.observe_after_exit_protection(
            repository=repository,
            score_by_symbol=score_by_symbol,
            btc_crashing=btc_crashing,
            observed_at=observed_at,
        )
        watchdog_result = exit_watchdog()
        return {
            "exit_protection_result": protection_result,
            "observation": observation,
            "exit_watchdog_result": watchdog_result,
        }



__all__ = ["PaperBtcRecoveryCycleBinding"]
