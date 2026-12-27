"""
The node-level strategy that runs the start-up order cleanup (Patch D16, rule in `startup_cleanup.py`).

A `DataActor` has no order API, so the cleanup is a tiny `Strategy` that never creates an order: it
only sends cancel requests. `LiveNode.run()` reconciles the venue's open orders into the cache and
only then starts the trader, so this strategy's `on_start` sees them. It is registered BEFORE the
platform strategy, so it also starts first; it needs no deployment and runs when the deployment is
paused, refused or absent. It claims no external orders (that stays the platform strategy's job).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import startup_cleanup
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import InstrumentId, StrategyId
from nautilus_trader.trading import Strategy

STRATEGY_ID = "STARTUP_CLEANUP-D16"
TIMER_NAME = "startup-cleanup-verify"


class StartupCleanerConfig(StrategyConfig):
    """
    Configuration of `StartupCleaner`; the custom fields travel on the config object (the pattern of
    `reporter.ReporterConfig` and the generated strategies).
    """

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        return super().__new__(cls, strategy_id=StrategyId(STRATEGY_ID))

    def __init__(
        self,
        *,
        instruments: tuple[str, ...] = (),
        verify_secs: float = startup_cleanup.VERIFY_AFTER_SECS,
        unchecked: tuple[str, ...] = (),
        on_done: Callable[[set[str]], Any] | None = None,
    ) -> None:
        super().__init__()
        self.instruments = tuple(instruments)
        self.unchecked = tuple(unchecked)
        self.on_done = on_done
        self.verify_secs = float(verify_secs)


class StartupCleaner(Strategy):
    """
    Cancels the leftover non-reduce-only orders of the configured instruments when the node starts.
    """

    def __init__(self, config: StartupCleanerConfig) -> None:
        super().__init__(config)
        self._instruments = tuple(config.instruments)
        self._verify_secs = config.verify_secs
        self._unchecked = tuple(config.unchecked)
        self._on_done = config.on_done
        self._cleanup: startup_cleanup.Cleanup | None = None
        # Patch 3.0: passes for instruments of deployments added while the node runs, by timer name
        self._extra: dict[str, startup_cleanup.Cleanup] = {}
        self._extra_seq = 0

    def cleanup(self) -> int:
        """
        Run the cleanup now and schedule the check of its result; returns the number of cancel
        requests sent. Never raises.
        """
        try:
            self._cleanup = startup_cleanup.Cleanup(
                cache=self.cache,
                cancel=lambda order: self.cancel_order(order.client_order_id),
                log=self.log,
                instruments=self._instruments,
                to_id=InstrumentId.from_str,
                unchecked=self._unchecked,
                verify_secs=self._verify_secs,
            )
            sent = self._cleanup.run()
        except Exception as exc:  # never take the node down
            self.log.warning(f"Start-up order cleanup failed: {type(exc).__name__}: {exc}")
            return 0
        self._report_done(self._cleanup.checked)
        if sent > 0:  # nothing waits for the answer: the check runs on a timer
            try:
                self.clock.set_timer(TIMER_NAME, timedelta(seconds=self._verify_secs))
            except Exception as exc:
                self.log.warning(f"Start-up order cleanup: cannot schedule the check: {exc}")
        return sent

    def cleanup_more(
        self,
        instruments: tuple[str, ...],
        unchecked: tuple[str, ...] = (),
        on_done: Callable[[set[str]], Any] | None = None,
    ) -> int:
        """
        Patch 3.0: run one more cleanup pass, for the instruments of a deployment the multi engine's
        Controller adds while the node runs (call on the event-loop thread, after the strategy of the
        deployment was NOT yet started). Same rule and the same verification as the start-up pass.
        Returns the number of cancel requests sent. Never raises.
        """
        try:
            cleanup = startup_cleanup.Cleanup(
                cache=self.cache,
                cancel=lambda order: self.cancel_order(order.client_order_id),
                log=self.log,
                instruments=tuple(instruments),
                to_id=InstrumentId.from_str,
                unchecked=tuple(unchecked),
                verify_secs=self._verify_secs,
            )
            sent = cleanup.run()
        except Exception as exc:  # never take the node down
            self.log.warning(f"Start-up order cleanup failed: {type(exc).__name__}: {exc}")
            return 0
        if on_done is not None:
            self._report_to(on_done, cleanup.checked)
        if sent > 0:
            self._extra_seq += 1
            name = f"{TIMER_NAME}-{self._extra_seq}"
            try:
                self.clock.set_timer(name, timedelta(seconds=self._verify_secs))
                self._extra[name] = cleanup
            except Exception as exc:
                self.log.warning(f"Start-up order cleanup: cannot schedule the check: {exc}")
        return sent

    def _report_done(self, checked: set[str]) -> None:
        """
        Tell the owner which instruments were checked (see `_report_to`). Never raises.
        """
        if self._on_done is not None:
            self._report_to(self._on_done, checked)

    def _report_to(self, callback: Callable[[set[str]], Any], checked: set[str]) -> None:
        """
        Tell the owner which instruments were checked, from a daemon thread (the event loop never
        waits for Redis). Never raises.
        """
        snapshot = set(checked)  # copied here, on the event-loop thread
        try:
            # The thread body gets only the callback and the copy: rc9's Strategy is `unsendable`,
            # touching `self` (self.log included) from another thread is a Rust panic (process dies).
            threading.Thread(
                target=startup_cleanup.run_callback,
                args=(callback, snapshot),
                name="startup-cleanup-done",
                daemon=True,
            ).start()
        except Exception as exc:  # still on the event-loop thread
            self.log.warning(f"Start-up order cleanup: could not record the pass: {exc}")

    def on_start(self) -> None:
        self.cleanup()

    def on_time_event(self, event: Any) -> None:
        name = str(getattr(event, "name", "") or TIMER_NAME)
        try:
            self.clock.cancel_timer(name)
            if name in self._extra:
                self._extra.pop(name).verify()
            elif self._cleanup is not None:
                self._cleanup.verify()
        except Exception as exc:
            self.log.warning(f"Start-up order cleanup: check failed: {exc}")
