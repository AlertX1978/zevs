"""
Patch 3.0: the pure logic of the multi-deployment engine (`DEPLOYMENT_ENGINE=multi`).

The node watches a folder of per-deployment manifests (`active/<deployment_id>.json`, written by the
platform API, read-only here). This module decides, once per tick, which deployments to remove and
which to add, drives their preparation and keeps one status record per deployment. It never imports
Nautilus: everything that touches the node (building and registering a strategy, stopping it) goes
through the `Host` interface, which the Controller (`deployment_controller.py`) implements on the
node's event-loop thread and the tests implement with fakes.

Rules
-----
* One manifest file = one deployment = one strategy `GraphStrategy-<slot>`; the slot is derived from
  the instrument, so a coin can be used by one deployment only. Two manifests for one slot: the
  newest (`created_at`) wins, the other is reported as superseded and never runs.
* Failures are isolated: a broken manifest, a strategy that fails to load or start, a prerequisite
  the running node lacks, only mark THAT deployment as failed. Nothing else is stopped.
* Patch D63: a deployment found when the node starts is loaded like one that appears while the node
  runs. A mainnet order-placing deployment found at a cold start (restart, crash) runs again by itself;
  there is no "paused until resumed" state (`settings.gate_deployment` ignores `armed`).
* Removals run before additions, so a replacement (flatten, resume: a new manifest on the same slot
  plus the old one removed) never has two strategies with one id.
* Patch 3.1: the unit of the engine is an INSTANCE (one instrument = one slot = one strategy). A
  multi-instrument manifest is expanded into one entry per instrument (`manifest.expand_entries`, key
  `<deployment id>:<slot>`), so every rule above holds per instance unchanged. Two additions: a
  deployment is admitted or refused AS A WHOLE (a conflicting coin or an overflow of the cap refuses all
  its instances, `resolve_entries`), but once admitted its instances fail independently (one that
  cannot start ends in `error`, the others keep running).
* Patch 3.3: a KILL request (`kill/<deployment id>.json`, written by the API) takes ONE deployment
  through: new orders off -> open orders cancelled -> positions closed with reduce-only market orders
  -> strategy stopped and removed -> leftover orders cancelled (D16). The other deployments keep
  running. The deployment then stays in the state `killed` (its coin stays taken) until its manifest
  is removed; the per-step report is in its status record (`kill`). The status record also carries
  the handler timing (`watchdog`), the order budget (`order_budget`) and the risk-cap note.
* Everything here runs on the thread that calls `tick()` (the event loop); worker threads only
  prepare data (`Host.begin_prep`) and never touch a strategy.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import feed_warmup
import isolation
import kronos_feed

import manifest as manifest_lib
import settings

LOG = logging.getLogger("deployment_engine")

STATE_LOADING = "loading"
STATE_LOADED = settings.GATE_LOADED
STATE_PAUSED = settings.GATE_PAUSED
STATE_ERROR = settings.GATE_ERROR
STATE_NEEDS_RESTART = "needs_restart"
STATE_REMOVED = "removed"
STATE_KILL_INCOMPLETE = (
    "kill_incomplete"  # Patch 3.3: the exit did not finish; the strategy stays and retries
)
STATE_KILLED = (
    "killed"  # Patch 3.3: killed by the emergency path; holds its coin until its manifest goes
)

# Patch 3.3: how long a kill waits for the market exit to finish before it removes the strategy anyway,
# how often the watchdog numbers are re-published
KILL_TIMEOUT_SECS = 30.0
STATS_EVERY_SECS = 5.0
# an exit that did not finish in time is re-issued this often, at most this many times
KILL_RETRY_SECS = 10.0
KILL_MAX_RETRIES = 30

# rc9 numbers a strategy's client order ids from 0 at every registration: `O-YYYYMMDD-HHMMSS-<trader>-
# <slot>-<n>`. A re-added slot must start at least a second after the removal so the ids differ.
MIN_READD_SECS = 1.1

# engine-level per-order notional cap: only the instruments known when the node was built have one
RISK_ENGINE_AND_CODE = "engine+code"
RISK_CODE_ONLY = "code-only"
# the instrument has an engine cap from node start, but this deployment's own limit is LARGER: the
# engine denies orders above the old cap (a deployment that replaced a start-up one on the same coin)
RISK_ENGINE_LOWER = "engine-cap-lower"

# Patch 3.3: rc9 has no way to change the RiskEngine's per-instrument notional cap once the node is
# built (`nautilus_trader.risk` exposes only the config and the sizers; the Controller and the node
# handle have no setter), so a coin that was not known at node start has no engine cap.
# Patch D63: every deployment is also limited by the node's own order check (`order_limits`, in the
# order path `isolation.install` puts around the strategy), whenever it was added: the per-order and
# the position limit are enforced before an order reaches the engine, so these notes say what the
# ENGINE adds on top.
RISK_NOTES = {
    RISK_ENGINE_AND_CODE: (
        "the risk engine caps each order of this coin (set when the node started), the node checks "
        "the deployment's size limits itself, and the generated code enforces them as well"
    ),
    RISK_CODE_ONLY: (
        "no engine cap for this coin: it was not known when the node started and rc9 cannot add one "
        "to a running node. The node's own order check enforces the deployment's size limits; a node "
        "restart also gives the coin an engine cap"
    ),
    RISK_ENGINE_LOWER: (
        "the engine cap of this coin (set when the node started) is LOWER than this deployment's "
        "order limit: the engine denies larger orders, so the lower limit applies. A node restart "
        "applies the new limit"
    ),
}


class Host(Protocol):
    """
    What the engine needs from the node (implemented by the Controller; fakes in the tests). Every
    call happens on the engine's thread.
    """

    def build(self, manifest: dict[str, Any]) -> tuple[Any, Any]:
        """
        Build the strategy of a manifest and restore its persisted state: `(strategy, saver)`.
        """

    def begin_prep(self, manifest: dict[str, Any], strategy: Any) -> list[Any]:
        """
        Start the warm-up preparation on worker threads: objects with `done()` and `finish()`.
        """

    def start(self, manifest: dict[str, Any], strategy: Any) -> str:
        """
        Run the pre-start cleanup of the instrument, register the strategy (claiming the
        instrument's external orders) and start it. Raises if any step fails (nothing is left
        registered). Returns the Nautilus strategy id.
        """

    def stop(self, manifest: dict[str, Any], strategy_id: str, saver: Any) -> None:
        """
        Stop the strategy, remove it from the node and write its final state.
        """

    def discard(self, strategy: Any) -> None:
        """
        Drop a strategy that was built but never registered.
        """

    def refusal_reason(self, manifest: dict[str, Any]) -> str | None:
        """
        Why this deployment is refused outright (e.g. a position of its instrument is owned by another
        strategy id), or None.
        """

    def start_failures(self) -> dict[str, str]:
        """
        Start-up deployments whose guarded `on_start` refused or failed: Nautilus strategy id -> reason.
        """

    def node_change_reason(self, manifest: dict[str, Any]) -> str | None:
        """
        Why the running node cannot host this manifest without a restart, or None.
        """

    def risk_cap(self, manifest: dict[str, Any]) -> str:
        """
        `RISK_ENGINE_AND_CODE` when the risk engine caps this instrument's order notional (it was
        known when the node was built), else `RISK_CODE_ONLY`.
        """

    def remember(self, instrument_id: str) -> None:
        """
        Remember an instrument for the next start's order cleanup (D16).
        """

    def publish(
        self, records: list[dict[str, Any]], armed: list[str], restart: dict[str, Any] | None
    ) -> None:
        """
        Publish the per-deployment status (child status file for the supervisor and the API).
        """

    def removed(self, manifest: dict[str, Any], replaced: bool) -> dict[str, Any]:
        """
        Patch 3.3: after a strategy was removed. Drops the coin's paper quote subscription when no
        deployment uses it any more and (unless `replaced`: a new strategy of the slot follows and runs
        the pass itself) cancels the leftover non-reduce-only orders of the coin (D16). Returns
        `{"cleanup_cancels": n}`. Never raises.
        """

    def kill_begin(
        self, manifest: dict[str, Any], strategy_id: str, strategy: Any
    ) -> dict[str, Any]:
        """
        Patch 3.3, kill step 1-3: stop the strategy's new orders, cancel its open orders and start
        closing its positions (reduce-only market orders). Returns `{"steps": [...], "before":
        {"orders_open": n, "positions_open": m}, "settled": bool}`; `settled` means there was nothing to
        exit. Never raises for a failed step: it is recorded in `steps`.
        """

    def kill_poll(
        self, manifest: dict[str, Any], strategy_id: str, strategy: Any
    ) -> dict[str, Any]:
        """
        Patch 3.3: progress of the exit: `{"done": bool, "orders_open": n, "positions_open": m, "notes":
        [...]}`. Sends the next close chunks when the exit is chunked.
        """

    def kill_retry(self, manifest: dict[str, Any], strategy_id: str, strategy: Any) -> None:
        """
        Patch 3.3: the exit did not finish: issue it again (unless the strategy is still exiting).
        """

    def kill_inspect(self, manifest: dict[str, Any], strategy_id: str) -> dict[str, int]:
        """
        Patch 3.3: `{"orders_open": n, "positions_open": m}` of a slot's strategy id, whether or not the
        strategy runs (a paused deployment still owns its positions).
        """


@dataclass
class KillJob:
    """
    The progress of one kill (Patch 3.3), per instance.
    """

    kill_id: str
    requested_at: str
    started: float  # monotonic
    phase: str = "begin"  # begin -> exiting
    steps: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    before: dict[str, int] = field(default_factory=dict)
    attempts: int = 0  # re-issued exits (phase `retry`)
    next_retry: float = 0.0
    notes: list[str] = field(default_factory=list)


@dataclass
class Item:
    """
    One deployment the engine knows: its status record and, while it runs, its strategy.
    """

    deployment_id: str
    sha: str
    manifest: dict[str, Any] | None
    state: str
    error: str | None = None
    warning: str | None = None
    source: str = "runtime"
    slot: str = ""
    instrument_id: str = ""
    strategy_id: str | None = None  # the Nautilus strategy id once registered
    strategy: Any = None
    saver: Any = None
    preps: list[Any] = field(default_factory=list)
    since: float = 0.0
    risk_cap: str = RISK_CODE_ONLY
    stuck: bool = False  # a stop failed: the strategy may still be registered
    # Patch 3.3: the kill request this item has handled (or is handling), its running job and its report
    kill_id: str | None = None
    kill_job: KillJob | None = None
    kill: dict[str, Any] | None = None
    kill_pending: dict[str, Any] | None = (
        None  # a request that arrived while the strategy still loaded
    )
    last_alert: str | None = None
    last_forecast_problem: str | None = (
        None  # Patch 5.3: the Kronos forecaster problem last reported
    )
    # Patch D45c: the stale-stream watch of the strategy's other coins (created with its first tick) and the
    # alert last reported
    feed_watch: feed_warmup.Watch | None = None
    last_feed_alert: str | None = None
    # Patch D45d: the strategy's own refusal to start (`feed_warmup.refusal`) was seen on the previous tick
    feed_refusal_seen: bool = False
    # Patch D45d: why this loading item waits a moment before it starts (its other coins' newest bar is younger than
    # `feed_warmup.SAFETY_S`); None otherwise
    start_wait: str | None = None

    @property
    def guard(self) -> isolation.Guard | None:
        """
        Patch 3.3: the isolation guard attached to the strategy (None for a fake / no strategy).
        """
        guard = getattr(self.strategy, "_isolation", None)
        return guard if isinstance(guard, isolation.Guard) else None

    @property
    def parent_id(self) -> str:
        """
        The deployment (manifest file) this item belongs to: `deployment_id` itself, except for one
        instance of a multi-instrument deployment (Patch 3.1), whose key is `<deployment id>:<slot>`.
        """
        return str((self.manifest or {}).get("deployment_id") or self.deployment_id)

    def record(self) -> dict[str, Any]:
        """
        The status entry the API shows for this deployment.
        """
        manifest = self.manifest or {}
        strategy = manifest.get("strategy") or {}
        orders = (
            bool(strategy.get("places_orders")) and not manifest.get("dry_run")
            if manifest
            else False
        )
        guard = self.guard
        watchdog, budget = guard.status() if guard is not None else (None, None)
        limits = guard.limits.snapshot() if guard is not None and guard.limits is not None else None
        return {
            "id": self.deployment_id,
            # Patch 3.1: the deployment this record belongs to, and whether it is one instance of a
            # multi-instrument deployment (id = "<deployment id>:<slot>")
            "deployment_id": self.parent_id,
            "instance": self.parent_id != self.deployment_id,
            "state": self.state,
            "error": self.error or self.warning,
            "source": self.source,
            "slot": self.slot,
            "nautilus_strategy_id": self.strategy_id
            or (manifest_lib.strategy_id_for_slot(self.slot) if self.slot else None),
            "strategy_id": strategy.get("strategy_id"),
            "strategy_name": strategy.get("name"),
            "strategy_version": strategy.get("version"),
            # Patch 3.2: the deployment's label and the input values it runs with (two deployments of
            # one strategy are told apart by them)
            "label": manifest.get("label"),
            "inputs": manifest.get("inputs") or {},
            "code_sha256": strategy.get("module_sha256"),
            "environment": manifest.get("environment"),
            "instrument_id": self.instrument_id or manifest.get("instrument_id"),
            "places_orders": bool(strategy.get("places_orders")),
            "dry_run": bool(manifest.get("dry_run")),
            "flatten_only": bool(manifest.get("flatten_only", False)),
            "orders_enabled": orders and self.state in (STATE_LOADED, STATE_LOADING),
            "risk_cap": self.risk_cap,
            "risk_cap_note": RISK_NOTES.get(self.risk_cap) if orders else None,
            # Patch 3.3: handler timing, the order budget and the kill report of this instance
            "watchdog": watchdog,
            "order_budget": budget if orders else None,
            # Patch D63: the size limits the node itself enforces for this deployment (None: no limits
            # set, or no orders), what it checked and refused
            "order_limits": limits if orders else None,
            "kill": self.kill,
            # Patch 5.3: the Kronos forecast source of this strategy (None without Kronos blocks)
            "forecast": kronos_feed.feed_status(self.strategy),
            # Patch D45c: the other coins' feed status and stale alert (None without Market bars blocks)
            "feeds": feed_warmup.status(self.strategy, self.feed_watch),
            "start_wait": self.start_wait,
            "since": self.since,
        }


Gate = Callable[[dict[str, Any], bool], "tuple[str, str | None]"]


class Engine:
    """
    Keeps the running strategies equal to the manifest folder.

    `gate(manifest, armed)` is `settings.gate_deployment` bound to the node's mode and keys: it
    returns `(state, notice)`; `max_active` bounds the number of strategies.
    """

    def __init__(
        self,
        directory: str | Path,
        host: Host,
        gate: Gate,
        *,
        armed_shas: Mapping[str, Any] | None = None,
        max_active: int = manifest_lib.MAX_ACTIVE_DEPLOYMENTS,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        min_readd_secs: float = MIN_READD_SECS,
        kill_timeout: float = KILL_TIMEOUT_SECS,
        order_rate: float = isolation.DEFAULT_NODE_ORDER_RATE,
    ) -> None:
        self.directory = directory
        self.host = host
        self.gate = gate
        self.max_active = max_active
        self.clock = clock
        self.mono = mono
        self.min_readd_secs = min_readd_secs
        self.kill_timeout = kill_timeout
        # Patch 3.3: the node's order rate that the order-placing deployments share
        self.order_rate = order_rate
        self._last_stats = mono()
        self._share_n = 0
        # The Controller starts before the strategies registered at start-up: a kill that removed one of
        # them in the Controller's own first tick would make the trader fail to start the rest. The
        # Controller sets this in `on_start` and clears it on its first timer event.
        self.hold_kills = False
        # slot -> monotonic time its strategy was removed (see MIN_READD_SECS)
        self._removed_at: dict[str, float] = {}
        self.items: dict[str, Item] = {}
        # file sha -> True for every manifest that is armed (found armed at start, or published while
        # the node runs); handed to the supervisor so a node restart keeps them armed
        self.armed: dict[str, bool] = dict(armed_shas or {})
        self.restart: dict[str, Any] | None = None
        self._requested_restart: set[str] = set()
        self._cache: dict[str, tuple[tuple[int, int], manifest_lib.DeploymentFile]] = {}
        self._dirty = True
        self.last_scan_failed = False

    # ---- start-up --------------------------------------------------------------------------
    def adopt(
        self,
        entry: manifest_lib.DeploymentFile,
        state: str,
        notice: str | None,
        *,
        strategy: Any = None,
        strategy_id: str | None = None,
        saver: Any = None,
        risk_cap: str = RISK_ENGINE_AND_CODE,
    ) -> None:
        """
        Register a deployment the start-up path handled itself (loaded before the node ran, or
        held back / refused). The folder scan then sees it as already known.
        """
        manifest = entry.manifest or {}
        self.items[entry.deployment_id] = Item(
            deployment_id=entry.deployment_id,
            sha=entry.sha,
            manifest=entry.manifest,
            state=state,
            error=notice,
            source="start",
            slot=manifest.get("slot", ""),
            instrument_id=manifest.get("instrument_id", ""),
            strategy_id=strategy_id,
            strategy=strategy,
            saver=saver,
            since=self.clock(),
            risk_cap=risk_cap,
        )
        self._dirty = True

    # ---- the tick --------------------------------------------------------------------------
    def tick(self) -> None:
        """
        One pass: scan the folder, remove what is gone or replaced, finish preparations, add what is
        new, publish when anything changed. Never raises.
        """
        try:
            entries = self._scan()
            wanted, losers = resolve_entries(
                entries, self.max_active, self._holders(), self._failed(entries)
            )
            self._remove_gone(
                wanted,
                losers,
                {e.deployment_id for e in entries},
                {e.deployment_id for e in entries if e.manifest is None},
            )
            self._note_invalid([e for e in entries if e.manifest is None])
            self._note_losers(entries, losers)
            self._drop_failed_starts()
            self._drop_refused_feed_starts()
            self._finish_preps()
            self._add_new(wanted)
        except Exception:
            LOG.exception("Deployment engine tick failed")
        # Patch 3.3: kill requests, the order budget shares and the watchdog never stop the rest of
        # the tick (each guards itself)
        for step in (
            self._process_kills,
            self._advance_kills,
            self._rebalance,
            self._heal_feeds,
            self._watchdog,
        ):
            try:
                step()
            except Exception:
                LOG.exception("Deployment engine step %s failed", step.__name__)
        if self._dirty:
            self._publish()

    # ---- scanning --------------------------------------------------------------------------
    def _scan(self) -> list[manifest_lib.DeploymentFile]:
        out: list[manifest_lib.DeploymentFile] = []
        seen: set[str] = set()
        for path in manifest_lib.list_deployment_files(self.directory):
            try:
                st = path.stat()
            except OSError:
                continue
            key = (st.st_mtime_ns, st.st_size)
            cached = self._cache.get(path.name)
            if cached is not None and cached[0] == key:
                entry = cached[1]
            else:
                entry = manifest_lib.read_deployment_file(path, path.stem)
                if entry is None:
                    continue
                self._cache[path.name] = (key, entry)
            seen.add(path.name)
            out.append(entry)
        for name in [n for n in self._cache if n not in seen]:
            del self._cache[name]
        if manifest_lib.manifest_path(self.directory).exists():
            # a node started before the API migrated active.json still sees that deployment
            known = {e.deployment_id for e in out}
            out.extend(
                e
                for e in manifest_lib.read_deployments(self.directory)
                if e.legacy and e.deployment_id not in known
            )
        return manifest_lib.expand_entries(out)

    def _failed(self, entries: list[manifest_lib.DeploymentFile]) -> set[str]:
        """
        Deployments already marked as failed or refused for exactly this file: they do not compete for
        a slot again (a changed file has another sha and does).
        """
        out = set()
        for entry in entries:
            item = self.items.get(entry.deployment_id)
            if (
                item is not None
                and item.state == STATE_ERROR
                and item.strategy_id is None
                and item.sha == entry.sha
            ):
                out.add(entry.deployment_id)
        return out

    def _holders(self) -> dict[str, str]:
        return {
            i.slot: i.deployment_id
            for i in self.items.values()
            if i.slot
            and (
                i.strategy_id is not None
                or i.state
                in (
                    STATE_LOADING,
                    STATE_PAUSED,
                    STATE_NEEDS_RESTART,
                    STATE_KILLED,
                    STATE_KILL_INCOMPLETE,
                )
            )
        }

    def _note_invalid(self, invalid: list[manifest_lib.DeploymentFile]) -> None:
        for entry in invalid:
            item = self.items.get(entry.deployment_id)
            message = entry.error or "invalid manifest"
            running = [
                i
                for i in self.items.values()
                if i.parent_id == entry.deployment_id and i.strategy_id is not None
            ]
            if running:
                # a running strategy is never stopped because its file turned unreadable: only the
                # removal of the file stops it (every instance of a multi-instrument deployment)
                warning = f"{message} (the strategy keeps running with the manifest it loaded)"
                for item in running:
                    if item.warning != warning:
                        item.warning = warning
                        LOG.error("Deployment %s: %s", item.deployment_id, warning)
                        self._dirty = True
                continue
            for unit in [
                i
                for i in self.items.values()
                if i.parent_id == entry.deployment_id and i.deployment_id != entry.deployment_id
            ]:
                # instances of a multi-instrument deployment still preparing: drop them
                if unit.strategy is not None:
                    try:
                        self.host.discard(unit.strategy)
                    except Exception:
                        LOG.exception("Discarding the strategy of %s failed", unit.deployment_id)
                del self.items[unit.deployment_id]
                self._dirty = True
            if item is None or item.error != message or item.sha != entry.sha:
                if item is not None and item.strategy is not None and item.strategy_id is None:
                    # a deployment still preparing: drop its strategy and its warm-up workers
                    try:
                        self.host.discard(item.strategy)
                    except Exception:
                        LOG.exception("Discarding the strategy of %s failed", entry.deployment_id)
                self.items[entry.deployment_id] = Item(
                    deployment_id=entry.deployment_id,
                    sha=entry.sha,
                    manifest=None,
                    state=STATE_ERROR,
                    error=message,
                    since=self.clock(),
                )
                LOG.error("Deployment manifest %s is unusable: %s", entry.deployment_id, message)
                self._dirty = True

    def _note_losers(
        self, entries: list[manifest_lib.DeploymentFile], losers: dict[str, str]
    ) -> None:
        for entry in entries:
            note = losers.get(entry.deployment_id)
            if note is None:
                continue
            item = self.items.get(entry.deployment_id)
            if item is None or item.error != note:
                manifest = entry.manifest or {}
                self.items[entry.deployment_id] = Item(
                    deployment_id=entry.deployment_id,
                    sha=entry.sha,
                    manifest=entry.manifest,
                    state=STATE_ERROR,
                    error=note,
                    slot=manifest.get("slot", ""),
                    instrument_id=manifest.get("instrument_id", ""),
                    since=self.clock(),
                )
                LOG.error("Deployment %s refused: %s", entry.deployment_id, note)
                self._dirty = True

    # ---- removal ---------------------------------------------------------------------------
    def _remove_gone(
        self,
        wanted: dict[str, manifest_lib.DeploymentFile],
        losers: dict[str, str],
        present: set[str],
        invalid: set[str],
    ) -> None:
        for deployment_id, item in list(self.items.items()):
            if item.stuck:
                continue
            entry = wanted.get(deployment_id)
            if entry is not None:
                if entry.sha != item.sha:
                    self._remove(item, replaced=True)  # same id, other content: remove, then add
                continue
            if deployment_id in losers:
                if item.strategy_id is not None or item.state == STATE_LOADING:
                    self._remove(item, replaced=True)  # a newer manifest took its slot
                continue
            if deployment_id in present or item.parent_id in invalid:
                continue  # an unusable file: reported by `_note_invalid`, never stops a strategy
            self._remove(item, replaced=False)  # the file is gone: the deployment was stopped

    def _remove(self, item: Item, *, replaced: bool) -> None:
        deployment_id = item.deployment_id
        manifest = item.manifest or {}
        instrument = item.instrument_id or manifest.get("instrument_id", "")
        if item.strategy_id is not None:
            LOG.info(
                "Removing deployment %s (%s): %s",
                deployment_id,
                item.strategy_id,
                "replaced by a newer manifest" if replaced else "its manifest was removed",
            )
            try:
                self.host.stop(manifest, item.strategy_id, item.saver)
            except Exception as exc:
                LOG.exception("Removing deployment %s failed", deployment_id)
                # the strategy may still be registered: keep it listed, never retry in a loop; a new
                # deployment on this slot is refused with a clear message until the node restarts
                item.state = STATE_ERROR
                item.error = f"stop failed: {exc}; restart the node"
                item.stuck = True
                self._dirty = True
                return
            self._remember(instrument)
            if item.slot:
                self._removed_at[item.slot] = self.mono()
            self._after_removal(manifest, replaced)
        elif item.strategy is not None:
            try:
                self.host.discard(item.strategy)
            except Exception:
                LOG.exception("Discarding the strategy of %s failed", deployment_id)
        del self.items[deployment_id]
        self._dirty = True

    def _drop_failed_starts(self) -> None:
        """
        Remove the start-up deployments whose guarded `on_start` refused or failed and report why.
        """
        failed = self.host.start_failures()
        if not failed:
            return
        for item in list(self.items.values()):
            reason = failed.get(item.strategy_id or "")
            if reason is None or item.stuck:
                continue
            LOG.error("Deployment %s did not start: %s", item.deployment_id, reason)
            try:
                self.host.stop(item.manifest or {}, item.strategy_id or "", item.saver)
            except Exception as exc:
                item.state, item.error, item.stuck = (
                    STATE_ERROR,
                    f"{reason}; removal failed: {exc}",
                    True,
                )
                self._dirty = True
                continue
            failed.pop(item.strategy_id or "", None)
            item.strategy = item.saver = item.strategy_id = None
            item.state, item.error = STATE_ERROR, reason
            item.since = self.clock()
            self._dirty = True

    def _drop_refused_feed_starts(self) -> None:
        """
        Patch D45d: a strategy with other coins that refused its own start (`_fd_refused`: it ends STOPPED with
        no evaluation right after `start`) is never left listed as loaded: it is removed and reported as an
        error with the module's reason, like a guarded start that failed. The refusal is acted on at the
        tick AFTER the one that saw it, so the strategy's own one-nanosecond stop has run by then.
        """
        for item in list(self.items.values()):
            if item.strategy is None or item.strategy_id is None or item.stuck:
                continue
            reason = feed_warmup.refusal(item.strategy)
            if reason is None:
                item.feed_refusal_seen = False
                continue
            if not item.feed_refusal_seen:
                item.feed_refusal_seen = True
                continue
            LOG.error("Deployment %s did not start: %s", item.deployment_id, reason)
            try:
                self.host.stop(item.manifest or {}, item.strategy_id or "", item.saver)
            except Exception as exc:
                item.state, item.error, item.stuck = (
                    STATE_ERROR,
                    f"{reason}; removal failed: {exc}",
                    True,
                )
                self._dirty = True
                continue
            item.strategy = item.saver = item.strategy_id = None
            item.state, item.error = STATE_ERROR, reason
            item.since = self.clock()
            self._dirty = True

    # ---- preparation -----------------------------------------------------------------------
    def _finish_preps(self) -> None:
        for item in list(self.items.values()):
            if item.state != STATE_LOADING:
                continue
            if not all(prep.done() for prep in item.preps):
                continue
            # Patch D45d: a strategy that reads other coins starts only when the newest bar of each of them closed at
            # least SAFETY_S ago, so the start top-up finds a FINAL bar and never has to leave one out or wait on the
            # loop. Only THIS item waits (at most SAFETY_S + START_LEAD_S + one tick); every other deployment goes on.
            delay, text = feed_warmup.start_delay_info(item.strategy)
            if delay > 0:
                if item.start_wait != text:
                    item.start_wait = text
                    self._dirty = True
                continue
            if item.start_wait is not None:
                item.start_wait = None
                self._dirty = True
            manifest = item.manifest
            assert manifest is not None
            try:
                for prep in item.preps:
                    outcome = prep.finish()
                    LOG.info("Deployment %s: %s: %s", item.deployment_id, prep.label, outcome)
                item.preps = []
                try:  # Patch D45d: this start is a runtime start (the top-up never sleeps for it); set on the instance, never by generated code
                    item.strategy._fd_runtime_start = True
                except Exception:
                    pass
                item.strategy_id = self.host.start(manifest, item.strategy)
            except Exception as exc:
                LOG.exception("Deployment %s failed to start", item.deployment_id)
                self._fail(item, f"strategy failed to start: {exc}")
                continue
            if item.saver is not None:
                try:
                    item.saver.start()  # the periodic state snapshots (Patch D7)
                except Exception:
                    LOG.exception(
                        "Deployment %s: the state saver did not start", item.deployment_id
                    )
            item.state = STATE_LOADED
            item.error = None
            item.since = self.clock()
            self._remember(item.instrument_id)
            LOG.info(
                "Deployment %s is running as %s on %s",
                item.deployment_id,
                item.strategy_id,
                item.instrument_id,
            )
            self._dirty = True
            if item.kill_pending is not None:
                request, item.kill_pending = item.kill_pending, None
                self._start_kill(item, request)  # a kill that arrived while the strategy loaded

    def _fail(self, item: Item, message: str) -> None:
        if item.strategy is not None and item.strategy_id is None:
            try:
                self.host.discard(item.strategy)
            except Exception:
                LOG.exception("Discarding the strategy of %s failed", item.deployment_id)
        item.strategy = None
        item.saver = None
        item.preps = []
        item.state = STATE_ERROR
        item.error = message
        item.since = self.clock()
        self._dirty = True

    # ---- additions -------------------------------------------------------------------------
    def _add_new(self, wanted: dict[str, manifest_lib.DeploymentFile]) -> None:
        for deployment_id, entry in wanted.items():
            if deployment_id in self.items:
                continue
            manifest = entry.manifest
            assert manifest is not None
            gone = self._removed_at.get(manifest["slot"])
            if gone is not None and self.mono() - gone < self.min_readd_secs:
                continue  # next tick: the previous strategy of this slot was removed a moment ago
            # the same id cannot be added while a removal of an older strategy of this slot failed
            clash = next(
                (
                    i
                    for i in self.items.values()
                    if i.slot == manifest["slot"] and i.strategy_id is not None
                ),
                None,
            )
            item = Item(
                deployment_id=deployment_id,
                sha=entry.sha,
                manifest=manifest,
                state=STATE_LOADING,
                source="runtime",
                slot=manifest["slot"],
                instrument_id=manifest["instrument_id"],
                since=self.clock(),
            )
            self.items[deployment_id] = item
            self._dirty = True
            if clash is not None:
                self._fail(
                    item, f"slot {item.slot} is still held by deployment {clash.deployment_id[:8]}"
                )
                continue
            # published while the node runs (a cold-start manifest is handled by the start-up path)
            self.armed[entry.sha] = True
            state, notice = self.gate(manifest, True)
            if state != STATE_LOADED:
                item.state, item.error = state, notice
                LOG.warning("Deployment %s not loaded: %s", deployment_id, notice)
                continue
            refusal = self.host.refusal_reason(manifest)
            if refusal is not None:
                self._fail(item, refusal)
                LOG.error("Deployment %s refused: %s", deployment_id, refusal)
                continue
            reason = self.host.node_change_reason(manifest)
            if reason is not None:
                item.state = STATE_NEEDS_RESTART
                item.error = reason
                if entry.sha not in self._requested_restart:
                    self._requested_restart.add(entry.sha)
                    shas = (self.restart or {}).get("manifests", [])
                    self.restart = {"reason": reason, "manifests": [*shas, entry.sha]}
                LOG.warning("Deployment %s needs a node restart: %s", deployment_id, reason)
                continue
            try:
                strategy, saver = self.host.build(manifest)
                item.strategy, item.saver = strategy, saver
                item.risk_cap = self.host.risk_cap(manifest)
                item.preps = list(self.host.begin_prep(manifest, strategy))
            except Exception as exc:
                LOG.exception("Deployment %s failed to load", deployment_id)
                self._fail(item, f"strategy failed to load: {exc}")
                continue
            LOG.info("Deployment %s: preparing %s", deployment_id, item.instrument_id)

    # ---- Patch 3.3: removal pass, kill, budget shares, watchdog -----------------------------
    def _after_removal(self, manifest: dict[str, Any], replaced: bool) -> dict[str, Any]:
        """
        The host's post-removal pass (quote subscription, D16 cleanup). Never raises.
        """
        try:
            return self.host.removed(manifest, replaced) or {}
        except Exception:
            LOG.exception("The post-removal pass of %s failed", manifest.get("instrument_id"))
            return {"error": "the post-removal pass failed"}

    def _process_kills(self) -> None:
        """
        Start the kill of every deployment that has a request the engine has not handled yet.
        """
        if self.hold_kills:
            return
        for request in manifest_lib.list_kill_requests(self.directory):
            parent = request["deployment_id"]
            for item in [i for i in self.items.values() if i.parent_id == parent and i.manifest]:
                if item.kill_id == request["kill_id"]:
                    continue
                item.kill_id = request["kill_id"]
                self._start_kill(item, request)

    def _start_kill(self, item: Item, request: dict[str, Any]) -> None:
        kill_id = request["kill_id"]
        requested_at = str(request.get("requested_at") or "")
        LOG.warning("KILL of deployment %s (%s) requested", item.deployment_id, item.instrument_id)
        item.kill = {
            "kill_id": kill_id,
            "state": "running",
            "requested_at": requested_at,
            "started_at": self.clock(),
        }
        self._dirty = True
        if item.stuck:
            self._finish_kill_unrunning(
                item, kill_id, requested_at, "an earlier removal failed: restart the node"
            )
            return
        if item.state == STATE_LOADING:
            # the strategy is still being prepared: its entries are refused from now on and the kill
            # starts as soon as it runs (it cannot trade before that)
            guard = item.guard
            if guard is not None:
                guard.killing = True
            item.kill_pending = request
            return
        if item.strategy_id is None or item.state != STATE_LOADED:
            self._finish_kill_unrunning(item, kill_id, requested_at, None)
            return
        guard = item.guard
        if guard is not None:
            guard.killing = True  # from this moment no entry order leaves the node
        item.kill_job = KillJob(kill_id, requested_at, self.mono())

    def _finish_kill_unrunning(
        self, item: Item, kill_id: str, requested_at: str, error: str | None
    ) -> None:
        """
        Kill of a deployment that holds no running strategy (paused after a restart, failed, waiting
        for a restart): there is nothing to stop; the positions its strategy id owns cannot be closed.
        """
        manifest = item.manifest or {}
        errors = [error] if error else []
        counts = {"orders_open": 0, "positions_open": 0}
        try:
            counts = self.host.kill_inspect(manifest, manifest_lib.strategy_id_for_slot(item.slot))
        except Exception as exc:
            errors.append(f"could not read the open orders and positions: {exc}")
        if item.strategy is not None and item.strategy_id is None:
            try:
                self.host.discard(item.strategy)
            except Exception:
                LOG.exception("Discarding the strategy of %s failed", item.deployment_id)
        item.strategy = item.saver = None
        item.preps = []
        steps = [
            {
                "step": "disable_new_orders",
                "ok": True,
                "detail": f"the deployment is {item.state}: it runs no strategy and places no orders",
            }
        ]
        if counts["orders_open"] or counts["positions_open"]:
            errors.append(
                f"no running strategy: {counts['orders_open']} open order(s) and "
                f"{counts['positions_open']} position(s) of {item.instrument_id} were not touched; "
                "close them on Bybit, then Stop this deployment"
            )
        self._conclude_kill(
            item,
            steps,
            errors,
            before=counts,
            after=counts,
            kill_id=kill_id,
            requested_at=requested_at,
            removed=True,
            incomplete=bool(counts["orders_open"] or counts["positions_open"]),
        )

    def _advance_kills(self) -> None:
        if self.hold_kills:
            return
        for item in list(self.items.values()):
            job = item.kill_job
            if job is None:
                continue
            try:
                self._advance_kill(item, job)
            except Exception as exc:
                LOG.exception("Kill of %s failed", item.deployment_id)
                job.errors.append(f"kill step failed: {exc}")
                if job.phase != "retry":
                    # the strategy stays (new orders refused) and the exit is tried again
                    job.phase = "retry"
                    job.next_retry = self.mono()
                    self._publish_incomplete(item, job, {})

    def _advance_kill(self, item: Item, job: KillJob) -> None:
        manifest = item.manifest or {}
        strategy_id = item.strategy_id or ""
        if job.phase == "begin":
            info = self.host.kill_begin(manifest, strategy_id, item.strategy)
            job.steps.extend(info.get("steps") or [])
            job.before = dict(info.get("before") or {})
            job.phase = "exiting"
            if info.get("settled"):
                self._finish_kill(item, job, {"done": True, "orders_open": 0, "positions_open": 0})
            return  # the exit takes at least a few hundred ms: look at it on the next tick
        progress = self.host.kill_poll(manifest, strategy_id, item.strategy)
        job.notes = [str(n) for n in progress.get("notes") or ()]
        if progress.get("done"):
            self._finish_kill(item, job, progress)
            return
        if job.phase == "exiting":
            if self.mono() - job.started > self.kill_timeout:
                job.errors.append(
                    f"the exit did not finish within {self.kill_timeout:.0f} s "
                    f"({progress.get('positions_open', '?')} position(s), "
                    f"{progress.get('orders_open', '?')} order(s) still open)"
                )
                job.phase = "retry"
                job.next_retry = self.mono()
                self._publish_incomplete(item, job, progress)
            return
        # phase retry: the strategy stays registered with its new orders refused; the exit is re-issued
        if self.mono() >= job.next_retry and job.attempts < KILL_MAX_RETRIES:
            job.attempts += 1
            job.next_retry = self.mono() + KILL_RETRY_SECS
            try:
                self.host.kill_retry(manifest, strategy_id, item.strategy)
            except Exception as exc:
                LOG.exception("Kill retry of %s failed", item.deployment_id)
                job.errors.append(f"retry {job.attempts} failed: {exc}")
            self._publish_incomplete(item, job, progress)

    def _publish_incomplete(self, item: Item, job: KillJob, progress: dict[str, Any]) -> None:
        """
        The exit is not finished: say so in the status (state `kill_incomplete`, report `incomplete`).
        """
        orders = int(progress.get("orders_open", job.before.get("orders_open", 0)))
        positions = int(progress.get("positions_open", job.before.get("positions_open", 0)))
        errors = [*job.errors, *job.notes]
        if job.attempts >= KILL_MAX_RETRIES:
            errors.append(f"{KILL_MAX_RETRIES} retries used: close the rest on Bybit")
        text = (
            f"KILL INCOMPLETE: {positions} position(s) and {orders} order(s) of "
            f"{item.instrument_id} still open ({item.strategy_id}): the strategy keeps trying "
            "to close them; if it cannot, close them on Bybit"
        )
        item.state = STATE_KILL_INCOMPLETE
        item.error = text
        item.kill = {
            "kill_id": job.kill_id,
            "state": "incomplete",
            "ok": False,
            "requested_at": job.requested_at,
            "attempts": job.attempts,
            "steps": list(job.steps),
            "orders_cancelled": max(0, int(job.before.get("orders_open", 0)) - orders),
            "orders_remaining": orders,
            "positions_closed": max(0, int(job.before.get("positions_open", 0)) - positions),
            "positions_remaining": positions,
            "errors": errors,
            "alert": text,
        }
        self._dirty = True

    def _finish_kill(self, item: Item, job: KillJob, progress: dict[str, Any]) -> None:
        """
        Kill step 4-5: stop and remove the strategy, run the leftover-order pass, report.
        """
        manifest = item.manifest or {}
        after = {
            "orders_open": int(progress.get("orders_open", job.before.get("orders_open", 0))),
            "positions_open": int(
                progress.get("positions_open", job.before.get("positions_open", 0))
            ),
        }
        for note in progress.get("notes") or ():
            job.steps.append({"step": "note", "ok": True, "detail": str(note)})
        removed = False
        try:
            self.host.stop(manifest, item.strategy_id or "", item.saver)
            removed = True
        except Exception as exc:
            LOG.exception("Removing the killed deployment %s failed", item.deployment_id)
            job.errors.append(f"the strategy could not be removed: {exc}; restart the node")
            item.stuck = True
        if removed:
            self._remember(item.instrument_id)
            if item.slot:
                self._removed_at[item.slot] = self.mono()
            cleanup = self._after_removal(manifest, False)
            job.steps.append(
                {
                    "step": "cleanup_orders",
                    "ok": "error" not in cleanup,
                    "detail": f"{cleanup.get('cleanup_cancels', 0)} leftover order cancel(s) sent",
                    "cancel_requests": int(cleanup.get("cleanup_cancels", 0)),
                }
            )
        self._conclude_kill(
            item,
            job.steps,
            job.errors,
            before=job.before,
            after=after,
            kill_id=job.kill_id,
            requested_at=job.requested_at,
            removed=removed,
        )

    def _conclude_kill(
        self,
        item: Item,
        steps: list[dict[str, Any]],
        errors: list[str],
        *,
        before: dict[str, int],
        after: dict[str, int],
        kill_id: str,
        requested_at: str,
        removed: bool,
        incomplete: bool = False,
    ) -> None:
        orders_before = int(before.get("orders_open", 0))
        positions_before = int(before.get("positions_open", 0))
        orders_left = int(after.get("orders_open", 0))
        positions_left = int(after.get("positions_open", 0))
        steps = [s for s in steps if s.get("step") not in ("cancel_orders", "close_positions")]
        steps.append(
            {
                "step": "cancel_orders",
                "ok": orders_left == 0,
                "opened": orders_before,
                "cancelled": max(0, orders_before - orders_left),
                "remaining": orders_left,
            }
        )
        steps.append(
            {
                "step": "close_positions",
                "ok": positions_left == 0,
                "opened": positions_before,
                "closed": max(0, positions_before - positions_left),
                "remaining": positions_left,
            }
        )
        steps.append({"step": "remove_strategy", "ok": removed})
        all_errors = list(errors)
        if orders_left and not any("order(s)" in e for e in all_errors):
            all_errors.append(f"{orders_left} order(s) still open after the kill")
        if positions_left and not any("position(s)" in e for e in all_errors):
            all_errors.append(f"{positions_left} position(s) still open after the kill: close them")
        report = {
            "kill_id": kill_id,
            "state": "done",
            "ok": not all_errors and removed,
            "requested_at": requested_at,
            "finished_at": self.clock(),
            "steps": steps,
            "orders_cancelled": max(0, orders_before - orders_left),
            "orders_remaining": orders_left,
            "positions_closed": max(0, positions_before - positions_left),
            "positions_remaining": positions_left,
            "errors": all_errors,
        }
        if incomplete:
            # nothing could be done for what its strategy id still owns: stay visible, do not finish
            report["state"] = "incomplete"
            report["ok"] = False
            report["alert"] = (
                f"KILL INCOMPLETE: {positions_left} position(s) and {orders_left} order(s) of "
                f"{item.instrument_id} ({manifest_lib.strategy_id_for_slot(item.slot)}) are still open "
                "and no strategy runs them: close them on Bybit, then Stop this deployment"
            )
            item.error = report["alert"]
        elif removed:
            item.strategy = item.saver = None
            item.strategy_id = None
            item.preps = []
            item.state = STATE_KILLED
            item.error = None if report["ok"] else "; ".join(all_errors)
        else:
            item.state = STATE_ERROR
            item.error = "; ".join(all_errors) or "kill failed"
        item.kill = report
        item.kill_job = None
        item.since = self.clock()
        self._dirty = True
        (LOG.warning if report["ok"] else LOG.error)(
            "KILL of deployment %s finished: %s orders cancelled, %s positions closed, errors: %s",
            item.deployment_id,
            report["orders_cancelled"],
            report["positions_closed"],
            all_errors or "none",
        )

    def _ordering(self, item: Item) -> bool:
        manifest = item.manifest or {}
        strategy = manifest.get("strategy") or {}
        return (
            item.strategy_id is not None
            and bool(strategy.get("places_orders"))
            and not manifest.get("dry_run")
            and item.kill_job is None
        )

    def _rebalance(self) -> None:
        """
        Share the node's order rate equally between the order-placing deployments that run.
        """
        count = sum(1 for i in self.items.values() if self._ordering(i))
        for item in self.items.values():
            guard = item.guard
            if guard is None or item.strategy_id is None:
                continue
            want = guard.budget.node_rate / max(1, count)
            if abs(guard.budget.share - want) > 1e-9:
                guard.budget.set_share(max(1, count))
                self._dirty = True
        if count != self._share_n:
            LOG.info(
                "Order budget: %d order-placing deployment(s) share %.1f new orders per second",
                count,
                self.order_rate,
            )
            self._share_n = count

    def _heal_feeds(self) -> None:
        """
        Patch D47: a runtime start that crossed a boundary left a one-bar hole in another coin's history; every tick
        looks at the bars still to be added (`feed_warmup.heal_tick`: polls a request that runs off the loop and
        hands the bar to the strategy here, on the loop). A bar that went in changes the published status.
        """
        for item in self.items.values():
            if item.strategy is None or item.state != STATE_LOADED:
                continue
            if feed_warmup.heal_tick(item.strategy):
                self._dirty = True

    def _watchdog(self) -> None:
        """
        Every few seconds: refresh the handler numbers, log alert changes and, when the node setting
        is on, stop the NEW orders of a deployment that blocks the loop. Never closes a position.
        """
        now = self.mono()
        if now - self._last_stats < STATS_EVERY_SECS:
            return
        self._last_stats = now
        seen = False
        for (
            item
        ) in self.items.values():  # Patch 5.3: a Kronos forecaster problem appears / goes away
            forecast = kronos_feed.feed_status(item.strategy)
            problem = forecast["message"] if forecast and forecast["state"] != "ok" else None
            if problem != item.last_forecast_problem:
                (LOG.warning if problem else LOG.info)(
                    "Deployment %s (%s): %s",
                    item.deployment_id,
                    item.instrument_id,
                    problem or "the Kronos forecaster answers again",
                )
                item.last_forecast_problem = problem
                self._dirty = True
        # Patch D45c: another coin's stream goes stale / flows again
        for item in self.items.values():
            if item.strategy is None or item.state != STATE_LOADED:
                continue
            if item.feed_watch is None:
                if not callable(getattr(item.strategy, "feeds_plan", None)):
                    continue
                item.feed_watch = feed_warmup.Watch()
            alert = item.feed_watch.update(item.strategy, self.clock())
            if alert != item.last_feed_alert:
                (LOG.warning if alert else LOG.info)(
                    "Deployment %s (%s): other coins: %s",
                    item.deployment_id,
                    item.instrument_id,
                    alert or "bars flow again",
                )
                item.last_feed_alert = alert
                self._dirty = True
        for item in self.items.values():
            guard = item.guard
            if guard is None or item.strategy_id is None:
                continue
            seen = True
            watchdog, budget = guard.status()
            limits_alert = guard.limits.snapshot()["alert"] if guard.limits is not None else None
            alert = watchdog["alert"] or budget["alert"] or limits_alert
            if alert != item.last_alert:
                (LOG.error if alert else LOG.info)(
                    "Deployment %s (%s): %s",
                    item.deployment_id,
                    item.instrument_id,
                    alert or "watchdog alert cleared",
                )
                item.last_alert = alert
            if watchdog["alert"] and guard.auto_pause and guard.pause(watchdog["alert"]):
                LOG.error(
                    "Deployment %s (%s): NEW orders paused by the watchdog (positions untouched): %s",
                    item.deployment_id,
                    item.instrument_id,
                    watchdog["alert"],
                )
        if seen:
            self._dirty = True

    # ---- helpers ---------------------------------------------------------------------------
    def _remember(self, instrument: str) -> None:
        if not instrument:
            return
        try:
            self.host.remember(instrument)
        except Exception:
            LOG.exception("Could not remember %s for the next start's cleanup", instrument)

    def records(self) -> list[dict[str, Any]]:
        """
        The per-deployment status entries, oldest first.
        """
        return [
            i.record()
            for i in sorted(self.items.values(), key=lambda i: (i.since, i.deployment_id))
        ]

    def _publish(self) -> None:
        self._dirty = False
        # a restart request lives only while a deployment still waits for it; the armed fingerprints
        # are those of the manifests that exist now (the supervisor carries them to the next process)
        if self.restart is not None and not any(
            i.state == STATE_NEEDS_RESTART for i in self.items.values()
        ):
            self.restart = None
        live = {i.sha for i in self.items.values()}
        try:
            self.host.publish(
                self.records(), sorted(sha for sha in self.armed if sha in live), self.restart
            )
        except Exception:
            LOG.exception("Could not publish the deployment status")
            self._dirty = True

    def shutdown(self) -> list[Item]:
        """
        The items with a running strategy (the node stops them itself on shutdown); used to write the
        final state.
        """
        return [i for i in self.items.values() if i.strategy_id is not None]


def _parent(entry: manifest_lib.DeploymentFile) -> str:
    return entry.parent_id or entry.deployment_id


def _age_key(entry: manifest_lib.DeploymentFile) -> tuple[str, str, str]:
    assert entry.manifest is not None
    return entry.manifest["created_at"], _parent(entry), entry.deployment_id


def resolve_entries(
    entries: list[manifest_lib.DeploymentFile],
    max_active: int,
    holders: Mapping[str, str] | None = None,
    skip: set[str] | None = None,
) -> tuple[dict[str, manifest_lib.DeploymentFile], dict[str, str]]:
    """
    The entries that may run (valid, one per slot, at most `max_active`) and the valid ones that may
    not, with the reason. An entry is one instance (Patch 3.1; a single-instrument deployment is one
    instance), see `manifest.expand_entries`.

    A coin is used by ONE deployment: the one that holds the slot keeps it (`holders`: slot ->
    key of a loaded, loading, paused or restart-pending instance). A newer manifest takes the slot
    only when it names the holder in `replaces` (flatten, resume); any other newer manifest on an
    occupied slot is refused and the holder is not touched. With no holder (node start) a manifest
    that `replaces` another one of the slot wins, otherwise the oldest is kept and the newer refused.

    Patch 3.1: a multi-instrument deployment is admitted or refused AS A WHOLE. When any of its
    instances loses its coin to another deployment, or does not fit under `max_active`, all its
    instances are refused (one note naming every conflicting coin and the deployment that holds it);
    the instances it would have taken then free their coins for other deployments, so the pass repeats
    until nothing changes.
    """
    siblings: dict[str, list[str]] = {}
    for entry in entries:
        if entry.manifest is not None:
            siblings.setdefault(_parent(entry), []).append(entry.deployment_id)
    refused: dict[str, str] = {}
    for _ in range(len(siblings) + 1):
        wanted, losers, conflicts = _resolve_once(
            entries, max_active, holders, set(skip or ()) | set(refused)
        )
        whole = {
            _parent(e): []
            for e in entries
            if e.deployment_id in conflicts
            if len(siblings.get(_parent(e), ())) > 1
        }
        if not whole:
            break
        for entry in entries:
            if entry.deployment_id in conflicts and _parent(entry) in whole:
                whole[_parent(entry)].append(conflicts[entry.deployment_id])
        for parent, reasons in whole.items():
            note = (
                "refused as a whole (an instrument cannot be used, so none of this deployment's "
                f"instruments run): {'; '.join(sorted(reasons))}"
            )
            for unit in siblings[parent]:
                refused[unit] = note
    for unit, note in refused.items():
        wanted.pop(unit, None)
        losers[unit] = note
    return wanted, losers


def _resolve_once(
    entries: list[manifest_lib.DeploymentFile],
    max_active: int,
    holders: Mapping[str, str] | None,
    skip: set[str],
) -> tuple[dict[str, manifest_lib.DeploymentFile], dict[str, str], dict[str, str]]:
    """
    One pass of `resolve_entries`: (wanted, losers, conflicts), where `conflicts` are the losers that
    lost to another deployment or to the cap, with a short reason (not the replaced ones).
    """
    wanted: dict[str, manifest_lib.DeploymentFile] = {}
    losers: dict[str, str] = {}
    conflicts: dict[str, str] = {}
    by_slot: dict[str, list[manifest_lib.DeploymentFile]] = {}
    for entry in entries:
        if entry.manifest is not None and entry.deployment_id not in skip:
            by_slot.setdefault(entry.manifest["slot"], []).append(entry)
    for slot, group in by_slot.items():
        group.sort(key=_age_key)
        ids = {e.deployment_id for e in group}
        holder = (holders or {}).get(slot)
        takers = [
            e
            for e in group
            if (e.manifest or {}).get("replaces") in ids and e.deployment_id != holder
        ]
        if holder in ids:
            # only a manifest that names the holder takes the slot over
            takers = [e for e in takers if e.manifest["replaces"] == holder]  # type: ignore[index]
            winner = takers[-1] if takers else next(e for e in group if e.deployment_id == holder)
        else:
            winner = takers[-1] if takers else group[0]
        wanted[winner.deployment_id] = winner
        instrument = winner.manifest["instrument_id"]  # type: ignore[index]
        owner = str(winner.manifest["deployment_id"])[:8]  # type: ignore[index]
        for loser in group:
            if loser is winner:
                continue
            replaced = winner.manifest.get("replaces") == loser.deployment_id  # type: ignore[union-attr]
            if replaced:
                losers[loser.deployment_id] = (
                    f"replaced by deployment {owner} (same coin, slot {slot})"
                )
            else:
                losers[loser.deployment_id] = (
                    f"{instrument} is already used by deployment {owner}: "
                    "a coin can be used by one deployment only"
                )
                conflicts[loser.deployment_id] = (
                    f"{instrument} is already used by deployment {owner}"
                )
    if len(wanted) > max_active:
        # keep the oldest deployments running: an overflow never displaces a running strategy
        ordered = sorted(wanted.values(), key=_age_key)
        for extra in ordered[max_active:]:
            del wanted[extra.deployment_id]
            losers[extra.deployment_id] = f"more than {max_active} deployments: this one is not run"
            conflicts[extra.deployment_id] = f"more than {max_active} instances in total"
    return wanted, losers, conflicts
