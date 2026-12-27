"""
Patch 3.0: the node's Controller for the multi-deployment engine (`DEPLOYMENT_ENGINE=multi`).

rc9 ships `nautilus_trader.trading.Controller`: a `DataActor` that can create, start, stop and remove
strategies of a RUNNING node (`LiveNode.add_strategy` refuses once the node runs, the Controller's
`create_strategy_from_config` / `remove_strategy` do not). The node registers `DeploymentController`
with `LiveNodeBuilder.with_controller`; its timer drives `deployment_engine.Engine`, which keeps the
running strategies equal to the manifest folder. All of this runs on the node's event-loop thread,
the only thread that may touch a Strategy (rc9's `Strategy` is `unsendable`); worker threads only
fetch warm-up data.

How a prebuilt strategy gets in: `create_strategy_from_config` imports a class from a path and calls
it with its config. The path names `make_strategy`, whose config (`PendingConfig`) carries a token;
the function returns the strategy the engine built earlier (`PENDING`), so the strategy keeps its own
`GraphStrategyConfig` (strategy id `GraphStrategy-<slot>`, order id tag, instrument claim).

Patch 3.3 adds, on the same thread: the per-deployment isolation guard (handler timing, order budget,
see `isolation.py`), the kill switch (`NodeHost.kill_*`, driven by the engine's tick), the post-removal
pass (D16 cleanup, paper quote unsubscription) and a single writer for the D16 memory.

Differences from a strategy registered before the node runs (`LiveNode.add_strategy`, used for the
deployments present at start): the Controller path does not register the config's
`external_order_instrument_ids`, so `NodeHost.start` claims them with
`Strategy.set_external_order_instrument_ids` right after registration. A second claim on the same
instrument is an error in the cache: the node itself refuses a second strategy on a coin.
"""

from __future__ import annotations

import itertools
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any

import catalog_warmup
import deployment_engine
import feed_warmup
import isolation
import order_limits
import startup_cleanup
import strategy_state
from nautilus_trader.model import (
    AggregationSource,
    InstrumentId,
    OrderSide,
    PriceType,
    StrategyId,
)
from nautilus_trader.trading import Controller, ImportableStrategyConfig

import deployment as platform_deployment
import manifest as manifest_lib
import native_warmup
import settings
import volume_prewarm

LOG = logging.getLogger("deployment_controller")

TIMER_NAME = "deployment-scan"
POLL_SECS = 1.0
# paths the importable strategy config names (this module is importable: /app is on sys.path)
STRATEGY_PATH = "deployment_controller:make_strategy"
CONFIG_PATH = "deployment_controller:PendingConfig"
CONTROLLER_PATH = "deployment_controller:DeploymentController"
CONTROLLER_CONFIG_PATH = "nautilus_trader.common:DataActorConfig"

# strategies built by the engine, waiting for `create_strategy_from_config` to pick them up
PENDING: dict[str, Any] = {}
_TOKENS = itertools.count(1)


class PendingConfig:
    """
    The config `create_strategy_from_config` builds for `make_strategy`: only a token.
    """

    def __init__(self, token: str = "") -> None:
        self.token = token


def make_strategy(config: PendingConfig) -> Any:
    """
    The "strategy class" of the importable config: hands over the strategy the engine prepared.
    """
    try:
        return PENDING.pop(config.token)
    except KeyError:
        raise RuntimeError("no prepared strategy for this controller request") from None


@dataclass
class Context:
    """
    What `run_node` hands to the Controller (set before `LiveNode.run`; one node per process).
    """

    cfg: Any  # settings.Settings of the running node
    deploy_dir: str
    gate: Callable[[dict[str, Any], bool], tuple[str, str | None]]
    publish: Callable[[list[dict[str, Any]], list[str], dict[str, Any] | None], None]
    # the entries the start-up path already handled: (DeploymentFile, state, notice, strategy,
    # nautilus strategy id, state saver)
    startup: list[tuple[Any, str, str | None, Any, str | None, Any]] = field(default_factory=list)
    armed: dict[str, bool] = field(default_factory=dict)
    cleaner: Any = None  # the StartupCleaner strategy (None: no execution client)
    memory: startup_cleanup.Memory | None = None
    remembered: list[str] = field(default_factory=list)
    risk_instruments: frozenset[str] = frozenset()
    # instrument -> the per-order notional cap the risk engine was built with
    risk_caps: dict[str, float] = field(default_factory=dict)
    poll_secs: float = POLL_SECS
    # Patch 3.3: the order-rate / watchdog settings of the node (NODE_ORDER_RATE, NODE_WATCHDOG_*)
    isolation: isolation.IsolationConfig = field(default_factory=isolation.IsolationConfig)
    # refuse a deployment whose instrument the node does not know (typo, delisted, product type not
    # loaded): its strategy would fail inside on_start with a cryptic error
    require_instrument: bool = True
    engine: deployment_engine.Engine | None = None


CONTEXT: Context | None = None


def install(context: Context | None) -> None:
    """
    Set (or clear) the context the Controller reads when the node starts it.
    """
    global CONTEXT
    CONTEXT = context


class StrategyCacheView:
    """
    Patch D63: what the node's size check reads, taken from the cache of a running strategy (rc9). The
    position is the coin's open position on this node (every strategy, the basis the generated code
    uses), the pending entries are its open and in-flight orders that are not reduce-only. Runs on the
    event-loop thread only.
    """

    def __init__(self, strategy: Any) -> None:
        self.strategy = strategy

    def net_position(self, instrument_id: str) -> Decimal:
        iid = InstrumentId.from_str(instrument_id)
        return sum(
            (
                Decimal(str(pos.signed_qty))
                for pos in self.strategy.cache.positions_open(instrument_id=iid)
            ),
            Decimal(0),
        )

    def pending_entries(self, instrument_id: str) -> tuple[Decimal, Decimal]:
        iid = InstrumentId.from_str(instrument_id)
        cache = self.strategy.cache
        seen: dict[str, Any] = {}
        for order in (
            *cache.orders_open(instrument_id=iid),
            *cache.orders_inflight(instrument_id=iid),
        ):
            if getattr(order, "is_closed", False) or getattr(order, "is_reduce_only", False):
                continue
            seen[str(order.client_order_id)] = order
        buys = sells = Decimal(0)
        for order in seen.values():
            if order.side == OrderSide.BUY:
                buys += order.leaves_qty.as_decimal()
            else:
                sells += order.leaves_qty.as_decimal()
        return buys, sells

    def price(self, instrument_id: str, side: int) -> Decimal | None:
        iid = InstrumentId.from_str(instrument_id)
        cache = self.strategy.cache
        first = PriceType.ASK if side > 0 else PriceType.BID
        for price_type in (first, PriceType.MID, PriceType.LAST):
            try:
                found = cache.price(iid, price_type)
            except Exception:
                found = None
            if found is not None and float(found) > 0:
                return Decimal(str(found.as_decimal() if hasattr(found, "as_decimal") else found))
        # the strategy trades on bars: the close of the latest bar the node holds for the coin
        for source in (AggregationSource.EXTERNAL, AggregationSource.INTERNAL):
            try:
                bar_types = cache.bar_types(source, instrument_id=iid)
            except Exception:
                bar_types = []
            for bar_type in bar_types or []:
                try:
                    bar = cache.bar(bar_type)
                except Exception:
                    bar = None
                if bar is not None and float(bar.close) > 0:
                    return Decimal(str(bar.close.as_decimal()))
        return None


def attach_guard(
    strategy: Any, manifest: dict[str, Any], config: isolation.IsolationConfig
) -> isolation.Guard:
    """
    Patch 3.3: give a freshly built strategy its isolation guard (handler timing, order budget) and
    instrument its class. Used for strategies built at start-up and by the Controller. Drops are logged
    through the strategy's own logger, at most one line per few seconds.

    Patch D63: the guard also carries the deployment's size limits (per-order notional, position
    quantity, from its manifest) and reads the node's cache through `StrategyCacheView`, so every
    deployment is limited by the node itself however and whenever it was added.
    """
    risk = manifest.get("risk") or {}
    limits = order_limits.OrderLimits.from_manifest(manifest)
    guard = isolation.new_guard(
        str(manifest.get("deployment_id")),
        risk.get("max_order_submit_rate") or "10/00:00:01",
        config,
        log_error=lambda text: strategy.log.error(text),
        limits=limits,
        view_of=StrategyCacheView if limits is not None else None,
    )
    isolation.install(strategy, guard)
    return guard


class NodeHost:
    """
    The engine's `Host` on a running node: every method runs on the event-loop thread.
    """

    def __init__(self, controller: Controller, context: Context) -> None:
        self.controller = controller
        self.ctx = context
        self._lock = threading.Lock()
        # Patch 3.3: instruments whose quotes THIS controller subscribed (paper), by holder, and the
        # strategy ids whose kill closes in chunks instead of one market order
        self._quote_holders: dict[str, set[str]] = {}
        self._chunked: set[str] = set()
        # quantity per strategy id that the chunked exit could not send (below the venue's minimum)
        self._unsent: dict[str, Decimal] = {}

    # ---- build / prepare -------------------------------------------------------------------
    def build(self, manifest: dict[str, Any]) -> tuple[Any, Any]:
        cfg = self.ctx.cfg
        strategy = platform_deployment.create_strategy(
            manifest,
            paper_leverage=cfg.paper_leverage if cfg.paper else None,
            use_slot=True,
        )
        attach_guard(strategy, manifest, self.ctx.isolation)
        # Patch D7: this deployment's persisted state (keyed by its state id); never raises
        saver = strategy_state.attach(
            manifest,
            strategy,
            trader_id=cfg.trader_id,
            host=cfg.redis_host,
            port=cfg.redis_port,
            password=cfg.redis_password,
        )
        return strategy, saver

    def begin_prep(self, manifest: dict[str, Any], strategy: Any) -> list[Any]:
        cfg = self.ctx.cfg
        ok = bool(cfg.paper or cfg.environment == "mainnet")
        instrument = manifest["instrument_id"]
        pending = [
            volume_prewarm.begin(strategy, environment_ok=ok, instrument_id=instrument),
            native_warmup.begin(strategy, environment_ok=ok, instrument_id=instrument),
            catalog_warmup.begin(strategy, environment_ok=ok, instrument_id=instrument),
            # Patch D45c: the history of the strategy's other coins; its `finish()` REFUSES the start (raises)
            # when a coin is unknown to the node or its history cannot be had
            feed_warmup.begin(
                strategy,
                environment_ok=ok,
                instrument_id=instrument,
                flatten_only=bool(manifest.get("flatten_only")),
                instrument_of=lambda text: self.controller.cache.instrument(
                    InstrumentId.from_str(text)
                ),
            ),
        ]
        return [p for p in pending if not isinstance(p, str)]

    # ---- start / stop ----------------------------------------------------------------------
    def start(self, manifest: dict[str, Any], strategy: Any) -> str:
        ctx = self.ctx
        instrument = manifest["instrument_id"]
        if (
            ctx.require_instrument
            and self.controller.cache.instrument(InstrumentId.from_str(instrument)) is None
        ):
            raise RuntimeError(
                f"{instrument} is not in the node's instrument cache (unknown or delisted symbol, "
                "or its product type is not loaded)"
            )
        # Patch D45c: nothing in the node assumes that every subscribed instrument has a deployment; the
        # strategy's other coins only have to be known
        feed_problem = platform_deployment.feed_instrument_problem(strategy, self.controller.cache)
        if feed_problem is not None:
            raise RuntimeError(feed_problem)
        if ctx.cleaner is not None:
            # Patch D16 for the added deployment's instrument, before its strategy acts
            unchecked = startup_cleanup.unloaded_instruments(
                (instrument,), ctx.cfg.product_types, settings.instrument_product
            )
            ctx.cleaner.cleanup_more((instrument,), unchecked=unchecked)
        token = f"{manifest['deployment_id']}-{next(_TOKENS)}"
        PENDING[token] = strategy
        try:
            strategy_id = self.controller.create_strategy_from_config(
                ImportableStrategyConfig(
                    strategy_path=STRATEGY_PATH,
                    config_path=CONFIG_PATH,
                    config={"token": token},
                ),
                start=False,
            )
        finally:
            PENDING.pop(token, None)
        try:
            # a runtime registration does not register the config's external-order claim
            strategy.set_external_order_instrument_ids([InstrumentId.from_str(instrument)])
            if ctx.cfg.paper:
                # the sandbox matches against live quotes: keep the instrument streamed (dropped
                # again by `removed` when the last deployment on the coin goes)
                holders = self._quote_holders.setdefault(instrument, set())
                if not holders:
                    self.controller.subscribe_quotes(InstrumentId.from_str(instrument))
                holders.add(str(manifest["deployment_id"]))
            self.controller.start_strategy(strategy_id)
        except Exception:
            self._release_quotes(manifest)
            self._rollback(strategy_id)
            raise
        return str(strategy_id)

    def _release_quotes(self, manifest: dict[str, Any]) -> bool:
        """
        Patch 3.3: forget this deployment's hold on its coin's quote subscription and unsubscribe when
        it was the last one. Returns True when an unsubscribe was sent. Never raises.
        """
        instrument = manifest["instrument_id"]
        holders = self._quote_holders.get(instrument)
        if holders is None:
            return False
        holders.discard(str(manifest["deployment_id"]))
        if holders:
            return False
        del self._quote_holders[instrument]
        try:
            self.controller.unsubscribe_quotes(InstrumentId.from_str(instrument))
        except Exception:
            LOG.exception("Could not unsubscribe the quotes of %s", instrument)
            return False
        return True

    def _rollback(self, strategy_id: StrategyId) -> None:
        try:
            self.controller.remove_strategy(strategy_id)
        except Exception:
            LOG.exception("Could not remove the strategy %s after a failed start", strategy_id)

    def stop(self, manifest: dict[str, Any], strategy_id: str, saver: Any) -> None:
        # `remove_strategy` stops the strategy first (its on_stop runs: close_positions_on_stop is
        # False for platform strategies, exactly as when the single engine stops the node), disposes
        # it and clears its external-order claim
        try:
            self.controller.remove_strategy(StrategyId(strategy_id))
        finally:
            if saver is not None:
                try:
                    saver.stop()  # the final state snapshot; never raises
                except BaseException:
                    LOG.exception("Final strategy state save failed")

    def discard(self, strategy: Any) -> None:
        del strategy  # nothing was registered; the object is garbage-collected

    # ---- Patch 3.3: after a removal ----------------------------------------------------------
    def removed(self, manifest: dict[str, Any], replaced: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"cleanup_cancels": 0}
        self._release_quotes(manifest)
        ctx = self.ctx
        if replaced or ctx.cleaner is None:
            return out  # a replacement runs its own D16 pass when it is added
        instrument = manifest["instrument_id"]
        try:
            unchecked = startup_cleanup.unloaded_instruments(
                (instrument,), ctx.cfg.product_types, settings.instrument_product
            )
            out["cleanup_cancels"] = int(
                ctx.cleaner.cleanup_more((instrument,), unchecked=unchecked) or 0
            )
        except Exception as exc:
            LOG.exception("The order cleanup of %s after its removal failed", instrument)
            out["error"] = str(exc)
        return out

    # ---- Patch 3.3: the kill switch --------------------------------------------------------
    def _slot_orders_positions(
        self, instrument: str, strategy_id: str
    ) -> tuple[list[Any], list[Any]]:
        cache = self.controller.cache
        iid, sid = InstrumentId.from_str(instrument), StrategyId(strategy_id)
        orders: dict[str, Any] = {}
        for order in (
            *cache.orders_open(instrument_id=iid, strategy_id=sid),
            *cache.orders_inflight(instrument_id=iid, strategy_id=sid),
        ):
            if not getattr(order, "is_closed", False):
                orders[str(order.client_order_id)] = order
        return list(orders.values()), list(cache.positions_open(instrument_id=iid, strategy_id=sid))

    def kill_inspect(self, manifest: dict[str, Any], strategy_id: str) -> dict[str, int]:
        orders, positions = self._slot_orders_positions(manifest["instrument_id"], strategy_id)
        return {"orders_open": len(orders), "positions_open": len(positions)}

    def _known_price(self, instrument: str, positions: list[Any]) -> float:
        iid = InstrumentId.from_str(instrument)
        for price_type in (PriceType.LAST, PriceType.MID):
            try:
                price = self.controller.cache.price(iid, price_type)
            except Exception:
                price = None
            if price is not None:
                return float(price)
        for pos in positions:
            try:
                return float(pos.avg_px_open)
            except Exception:
                continue
        return 0.0

    def _oversized(self, manifest: dict[str, Any], positions: list[Any]) -> bool:
        """
        Whether one plain reduce-only market order for a position would exceed the risk engine's
        per-order notional cap of this coin (the engine denies such an order). Only coins that were
        known when the node started have an engine cap.
        """
        cap = self.ctx.risk_caps.get(manifest["instrument_id"])
        if cap is None or cap <= 0:
            return False
        price = self._known_price(manifest["instrument_id"], positions)
        if price <= 0:
            return False
        return any(abs(float(pos.signed_qty)) * price > 0.95 * cap for pos in positions)

    def _chunk_close(self, manifest: dict[str, Any], strategy: Any, strategy_id: str) -> int:
        """
        Send the next reduce-only market chunks (each at most 95 % of the engine cap) for the quantity
        that has no close order yet. Returns the number of orders sent.
        """
        instrument = manifest["instrument_id"]
        iid = InstrumentId.from_str(instrument)
        orders, positions = self._slot_orders_positions(instrument, strategy_id)
        details = self.controller.cache.instrument(iid)
        if details is None:
            raise RuntimeError(f"{instrument} is not in the instrument cache")
        pending = sum(
            (o.leaves_qty.as_decimal() for o in orders if getattr(o, "is_reduce_only", False)),
            Decimal(0),
        )
        price = self._known_price(instrument, positions)
        cap = self.ctx.risk_caps.get(instrument)
        mq = getattr(details, "min_quantity", None)
        min_qty = mq.as_decimal() if mq is not None else Decimal(0)
        sent = 0
        self._unsent.pop(strategy_id, None)
        for pos in positions:
            remaining = abs(Decimal(str(pos.signed_qty)))
            covered = min(pending, remaining)
            pending -= covered
            side = OrderSide.SELL if pos.signed_qty > 0 else OrderSide.BUY
            chunks, unsent = isolation.plan_close(
                remaining, covered, price, cap, details.size_increment.as_decimal(), min_qty=min_qty
            )
            if unsent > 0:
                self._unsent[strategy_id] = self._unsent.get(strategy_id, Decimal(0)) + unsent
            for qty in chunks:
                order = strategy.order_factory.market(
                    iid, side, details.make_qty(qty), reduce_only=True
                )
                strategy.submit_order(order, position_id=pos.id)
                sent += 1
        return sent

    def kill_begin(
        self, manifest: dict[str, Any], strategy_id: str, strategy: Any
    ) -> dict[str, Any]:
        """
        Kill, on the loop thread. (1) No new orders: the guard drops every entry from now on and the
        generated strategy's own order switch is turned off (best effort: its exits go quiet so they do
        not race the exit below). (2)+(3) rc9's own exit: `market_exit` cancels the strategy's orders and
        closes its positions with reduce-only market orders; when a position is larger than the risk
        engine's per-order cap the exit is sent in chunks instead.
        """
        steps: list[dict[str, Any]] = []
        guard = getattr(strategy, "_isolation", None)
        if guard is not None:
            guard.killing = True
        detail = "entry orders are refused by the node's guard"
        try:
            if hasattr(strategy, "_enable_orders"):
                strategy._enable_orders = False
                detail += "; the strategy's own order switch is off"
        except Exception as exc:
            detail += f"; the strategy's own switch could not be set ({exc})"
        steps.append({"step": "disable_new_orders", "ok": True, "detail": detail})
        before = self.kill_inspect(manifest, strategy_id)
        if not before["orders_open"] and not before["positions_open"]:
            return {"steps": steps, "before": before, "settled": True}
        _orders, positions = self._slot_orders_positions(manifest["instrument_id"], strategy_id)
        iid = InstrumentId.from_str(manifest["instrument_id"])
        chunk_text = "chunked reduce-only market orders"
        method = "market_exit"
        try:
            if self._oversized(manifest, positions):
                method = f"{chunk_text} (a position exceeds the engine's per-order cap)"
                self._chunked.add(strategy_id)
                strategy.cancel_all_orders(iid)
                self._chunk_close(manifest, strategy, strategy_id)
            else:
                self.controller.market_exit_strategy(StrategyId(strategy_id))
        except Exception as exc:
            LOG.exception("Kill: the exit of %s could not start with %s", strategy_id, method)
            steps.append({"step": "start_exit", "ok": False, "detail": f"{method} failed: {exc}"})
            try:  # fall back to the other way of closing
                if strategy_id in self._chunked:
                    self._chunked.discard(strategy_id)
                    self.controller.market_exit_strategy(StrategyId(strategy_id))
                    method = "market_exit (fallback)"
                else:
                    self._chunked.add(strategy_id)
                    strategy.cancel_all_orders(iid)
                    self._chunk_close(manifest, strategy, strategy_id)
                    method = f"{chunk_text} (fallback)"
            except Exception as exc2:
                LOG.exception("Kill: the fallback exit of %s failed too", strategy_id)
                steps.append(
                    {"step": "start_exit", "ok": False, "detail": f"fallback failed: {exc2}"}
                )
                return {"steps": steps, "before": before, "settled": False}
        steps.append(
            {
                "step": "start_exit",
                "ok": True,
                "detail": f"{before['orders_open']} open order(s) to cancel, "
                f"{before['positions_open']} position(s) to close with {method}",
            }
        )
        return {"steps": steps, "before": before, "settled": False}

    def kill_retry(self, manifest: dict[str, Any], strategy_id: str, strategy: Any) -> None:
        """
        The exit did not finish: issue it again. A strategy that is still exiting is left alone.
        """
        if strategy_id in self._chunked:
            self._chunk_close(manifest, strategy, strategy_id)
            return
        try:
            if strategy.is_exiting():
                return
        except Exception:
            pass
        try:
            self.controller.market_exit_strategy(StrategyId(strategy_id))
        except Exception:
            LOG.exception("Kill retry: market_exit of %s failed, closing in chunks", strategy_id)
            self._chunked.add(strategy_id)
            strategy.cancel_all_orders(InstrumentId.from_str(manifest["instrument_id"]))
            self._chunk_close(manifest, strategy, strategy_id)

    def kill_poll(
        self, manifest: dict[str, Any], strategy_id: str, strategy: Any
    ) -> dict[str, Any]:
        notes: list[str] = []
        info = self.kill_inspect(manifest, strategy_id)
        exiting = False
        if strategy_id in self._chunked:
            if info["positions_open"]:
                try:
                    sent = self._chunk_close(manifest, strategy, strategy_id)
                    if sent:
                        notes.append(f"{sent} more reduce-only chunk(s) sent")
                except Exception as exc:
                    notes.append(f"chunk close failed: {exc}")
        else:
            try:
                exiting = bool(strategy.is_exiting())
            except Exception:
                exiting = False
        if self._unsent.get(strategy_id):
            notes.append(
                f"{self._unsent[strategy_id]} left of the position is below the venue's minimum "
                "order quantity and was not sent: close it on Bybit"
            )
        done = not exiting and not info["orders_open"] and not info["positions_open"]
        if done:
            self._chunked.discard(strategy_id)
        return {"done": done, "notes": notes, **info}

    # ---- node facts ------------------------------------------------------------------------
    def node_change_reason(self, manifest: dict[str, Any]) -> str | None:
        cfg = self.ctx.cfg
        instrument = manifest["instrument_id"]
        product = settings.instrument_product(instrument)
        if product not in cfg.product_types or product not in cfg.data_product_types:
            return (
                f"the {product} product type is not loaded by the running node: "
                "it restarts once to load it"
            )
        if "-SECOND-" in manifest["bar_type"] and instrument not in cfg.second_instruments:
            return (
                f"second candles of {instrument} are not built by the running node: "
                "it restarts once to start them"
            )
        return None

    def refusal_reason(self, manifest: dict[str, Any]) -> str | None:
        """
        A deployment is refused (never hosted, never restarted for) while a position of its instrument
        is owned by another strategy id: a claim made now does not re-assign it, and a node restart
        does not either (the cache loads persisted positions with their original strategies), so the new
        strategy would trade next to an unmanaged position on the same netted venue position.
        """
        instrument = manifest["instrument_id"]
        own = manifest_lib.strategy_id_for_slot(manifest["slot"])
        try:
            positions = self.controller.cache.positions_open(
                instrument_id=InstrumentId.from_str(instrument)
            )
        except Exception as exc:
            LOG.exception("Could not read the open positions of %s", instrument)
            return f"the open positions of {instrument} cannot be read ({exc}): not deployed"
        foreign = sorted({str(p.strategy_id) for p in positions} - {own})
        if foreign:
            return (
                f"{instrument} has an open position owned by {', '.join(foreign)}: close it, or "
                "flatten it with the deployment/engine that owns it, then deploy again"
            )
        return None

    def start_failures(self) -> dict[str, str]:
        return platform_deployment.START_FAILURES

    def risk_cap(self, manifest: dict[str, Any]) -> str:
        instrument = manifest["instrument_id"]
        if instrument not in self.ctx.risk_instruments:
            return deployment_engine.RISK_CODE_ONLY
        cap = self.ctx.risk_caps.get(instrument)
        wanted = (manifest.get("risk") or {}).get("max_order_notional")
        if cap is not None and wanted is not None and float(wanted) > cap:
            return deployment_engine.RISK_ENGINE_LOWER
        return deployment_engine.RISK_ENGINE_AND_CODE

    def remember(self, instrument_id: str) -> None:
        memory = self.ctx.memory
        if memory is None:
            return
        # Patch 3.3: the Memory keeps the list and ONE writer thread stores the newest version in
        # Redis (the event loop never waits for it; no Strategy is touched by that thread)
        with self._lock:
            known = memory.remember(instrument_id)
            self.ctx.remembered[:] = known

    def publish(
        self, records: list[dict[str, Any]], armed: list[str], restart: dict[str, Any] | None
    ) -> None:
        self.ctx.publish(records, armed, restart)


class DeploymentController(Controller):
    """
    Keeps the node's strategies equal to the manifest folder while the node runs.
    """

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        self._engine: deployment_engine.Engine | None = None

    def on_start(self) -> None:
        ctx = CONTEXT
        if ctx is None:
            self.log.error("Deployment controller has no context: no runtime deployments")
            return
        engine = deployment_engine.Engine(
            ctx.deploy_dir,
            NodeHost(self, ctx),
            ctx.gate,
            armed_shas=ctx.armed,
            order_rate=ctx.isolation.node_order_rate,
        )
        for entry, state, notice, strategy, strategy_id, saver in ctx.startup:
            engine.adopt(
                entry,
                state,
                notice,
                strategy=strategy,
                strategy_id=strategy_id,
                saver=saver,
                risk_cap=(
                    NodeHost(self, ctx).risk_cap(entry.manifest)
                    if entry.manifest
                    else deployment_engine.RISK_CODE_ONLY
                ),
            )
        self._engine = engine
        ctx.engine = engine
        self.clock.set_timer(TIMER_NAME, timedelta(seconds=ctx.poll_secs))
        # no kill in this first tick: the strategies registered at start-up have not been started by
        # the trader yet, and removing one of them now would fail the start of the whole node
        engine.hold_kills = True
        engine.tick()  # manifests published between the node build and now
        self.log.info(
            f"Deployment controller started: {len(engine.items)} deployment(s) known, "
            f"watching {ctx.deploy_dir}/{manifest_lib.ACTIVE_DIR}"
        )

    def on_time_event(self, event: Any) -> None:
        if self._engine is not None:
            self._engine.hold_kills = False
            self._engine.tick()

    def on_stop(self) -> None:
        try:
            self.clock.cancel_timer(TIMER_NAME)
        except Exception as exc:
            self.log.warning(f"Deployment controller: timer not cancelled: {exc}")
