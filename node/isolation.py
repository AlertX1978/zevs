"""
Patch 3.3: isolation of the deployments that share one node. Standard library only.

All strategies of the multi engine live in one process, on one event loop, behind one RiskEngine. This
module holds the pure parts of what keeps one deployment from hurting the others; the rc9 binding is in
`deployment_controller.py` and the engine's use of it in `deployment_engine.py`.

What rc9 offers (checked on the 2.0.0rc9 image)
-----------------------------------------------
* `LiveRiskEngineConfig(max_order_submit_rate, max_order_modify_rate, max_notional_per_order, ...)`:
  ONE submit throttle for the whole node, fixed when the node is built. There is no per-strategy throttle
  and no setter at runtime (`nautilus_trader.risk` exposes only the config and the position sizers).
* No handler timing: rc9 does not measure how long a strategy callback takes.
* `Strategy.market_exit()` / `Controller.market_exit_strategy()`: cancel the strategy's orders and close
  its positions with reduce-only market orders (see `deployment_controller.NodeHost.kill_*`).

What is built here
------------------
* `HandlerWatch`: the time of every handler call of one strategy (`on_bar`, `on_quote`, timers, ...),
  measured on the loop thread with `perf_counter_ns` around the strategy's own methods, kept for a window
  of one minute and published as p50 / p99 / max with an alert.
* `OrderBudget`: a per-deployment token bucket for NEW (non reduce-only) orders. Its rate is the smaller
  of the deployment's own `max_order_submit_rate` and an equal share of the node's order rate
  (`NODE_ORDER_RATE`), recomputed whenever a deployment is added or removed. Exits (reduce-only orders)
  are never dropped: they are counted only.
* `Guard`: both of them plus the per-deployment switches (kill mode, watchdog pause), and `install`, which
  wraps the handlers and `submit_order` of ONE strategy class (every deployment loads its own module, so a
  class belongs to exactly one deployment).
* Patch D63: the guard also carries the deployment's size limits (`order_limits.OrderLimits`: per-order
  notional and position quantity). `install` routes `submit_order`, `submit_order_list` and
  `modify_order` through `Guard.admit(orders=..., strategy=...)`, which refuses an entry order above a
  limit BEFORE it reaches the risk engine and the exchange client. This is the node's own check, outside
  the generated strategy code, for every deployment however and whenever it was added.

Everything here runs on the event-loop thread; nothing touches a Strategy from another thread.
"""

from __future__ import annotations

import logging
import math
import time
import types
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any

import order_limits

LOG = logging.getLogger("isolation")

DEFAULT_NODE_ORDER_RATE = (
    20.0  # new orders per second for the whole node (split between deployments)
)
DEFAULT_P99_MS = 200.0
DEFAULT_CALL_MS = 2000.0
WINDOW_SECS = 60.0
MIN_SAMPLES = 20  # a p99 over fewer calls than this is not an alert
SLOW_CALL_MEMORY_SECS = 300.0  # a single slow call stays in the status for five minutes
MAX_SAMPLES = 20_000
MIN_ENTRY_RATE = 1.0  # a deployment always keeps at least one new order per second
DROP_ALERT_SECS = 60.0
KILL_CHUNKS_PER_TICK = 5
LOG_EVERY_SECS = 5.0
BUSY_WINDOW_SECS = 10.0  # the window of the busy-share alert
BUSY_SHARE = 0.5  # handlers using more than this share of it alert, however few the calls

# lifecycle callbacks legitimately take long (warm-up, state restore): never timed
UNTIMED_HANDLERS = frozenset(
    {
        "on_start",
        "on_stop",
        "on_load",
        "on_save",
        "on_dispose",
        "on_reset",
        "on_resume",
        "on_degrade",
        "on_fault",
        "on_market_exit",
        "on_historical_data",
        "on_historical_bars",
        "on_data_response",
    }
)
INSTALLED = "_isolation_installed"


class IsolationError(ValueError):
    """
    A setting that cannot be used.
    """


def _env_float(env: Mapping[str, str], name: str, default: float, low: float, high: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        LOG.warning("%s=%r is not a number: using %g", name, raw, default)
        return default
    if not math.isfinite(value) or value < low or value > high:
        LOG.warning("%s=%r is outside %g..%g: using %g", name, raw, low, high, default)
        return default
    return value


class IsolationConfig:
    """
    The node's isolation settings, from the environment (`NODE_*`, passed by the supervisor):

    * `NODE_ORDER_RATE` - new orders per second for the whole node (default 20), divided between the
      order-placing deployments; also the floor of the RiskEngine's submit rate.
    * `NODE_WATCHDOG_P99_MS` (200), `NODE_WATCHDOG_CALL_MS` (2000) - the alert thresholds.
    * `NODE_WATCHDOG_AUTO_PAUSE` (default OFF): when a deployment raises a watchdog alert, stop its NEW
      orders. Positions are never closed by it.
    """

    def __init__(
        self,
        node_order_rate: float = DEFAULT_NODE_ORDER_RATE,
        p99_ms: float = DEFAULT_P99_MS,
        call_ms: float = DEFAULT_CALL_MS,
        auto_pause: bool = False,
        window_secs: float = WINDOW_SECS,
    ) -> None:
        self.node_order_rate = float(node_order_rate)
        self.p99_ms = float(p99_ms)
        self.call_ms = float(call_ms)
        self.auto_pause = bool(auto_pause)
        self.window_secs = float(window_secs)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> IsolationConfig:
        flag = (env.get("NODE_WATCHDOG_AUTO_PAUSE") or "").strip().lower()
        return cls(
            node_order_rate=_env_float(
                env, "NODE_ORDER_RATE", DEFAULT_NODE_ORDER_RATE, 1.0, 1000.0
            ),
            p99_ms=_env_float(env, "NODE_WATCHDOG_P99_MS", DEFAULT_P99_MS, 1.0, 600_000.0),
            call_ms=_env_float(env, "NODE_WATCHDOG_CALL_MS", DEFAULT_CALL_MS, 1.0, 600_000.0),
            auto_pause=flag in ("1", "true", "yes", "on"),
        )

    def node_rate_text(self) -> str:
        """
        The RiskEngine submit-rate string for the node: `<n>/00:00:01`.
        """
        return f"{max(1, math.ceil(self.node_order_rate))}/00:00:01"


def rate_per_second(rate: str) -> float:
    """
    `10/00:00:01` -> orders per second (the manifest format; the API validated it).
    """
    count, _, interval = rate.partition("/")
    h, m, s = (int(x) for x in interval.split(":"))
    seconds = h * 3600 + m * 60 + s
    if seconds <= 0:
        raise IsolationError(f"rate interval of {rate!r} is zero")
    return int(count) / seconds


def node_submit_rate(config: IsolationConfig, deployment_rates: Iterable[str]) -> str:
    """
    The RiskEngine's submit rate (fixed when the node is built): never below the configured node rate,
    and never below the most permissive start-up deployment (that deployment keeps what it asked for).
    The per-deployment budget (not this engine cap) is what keeps one strategy from starving the rest.
    """
    best = config.node_order_rate
    for rate in deployment_rates:
        try:
            best = max(best, rate_per_second(rate))
        except (ValueError, IsolationError):
            continue
    return f"{max(1, math.ceil(best))}/00:00:01"


# ---- handler timing --------------------------------------------------------------------------
class HandlerWatch:
    """
    Handler times of one strategy. `record` is called after every handler call (loop thread);
    `snapshot` summarises the last `window` seconds.
    """

    def __init__(
        self,
        p99_ms: float = DEFAULT_P99_MS,
        call_ms: float = DEFAULT_CALL_MS,
        window_secs: float = WINDOW_SECS,
        clock: Callable[[], float] = time.monotonic,
        busy_share: float = BUSY_SHARE,
    ) -> None:
        self.busy_share = busy_share
        self.p99_ms = p99_ms
        self.call_ms = call_ms
        self.window = window_secs
        self.clock = clock
        self._samples: deque[tuple[float, float, str]] = deque(maxlen=MAX_SAMPLES)
        self.calls_total = 0
        self.slow_total = 0
        self.max_ever_ms = 0.0
        self._slow: tuple[float, float, str] | None = (
            None  # (when, ms, handler) of the last slow call
        )

    def record(self, name: str, ms: float) -> None:
        now = self.clock()
        self._samples.append((now, ms, name))
        self.calls_total += 1
        if ms > self.max_ever_ms:
            self.max_ever_ms = ms
        if ms > self.call_ms:
            self.slow_total += 1
            self._slow = (now, ms, name)

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = self.clock() if now is None else now
        cutoff = now - self.window
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()
        values = sorted(ms for _, ms, _ in self._samples)
        n = len(values)
        p50 = _nearest_rank(values, 0.50)
        p99 = _nearest_rank(values, 0.99)
        worst = max(self._samples, key=lambda s: s[1])[2] if n else None
        busy_since = now - min(BUSY_WINDOW_SECS, self.window)
        busy_ms = sum(ms for t, ms, _ in self._samples if t >= busy_since)
        busy = busy_ms / (min(BUSY_WINDOW_SECS, self.window) * 1000.0)
        alert = None
        if self._slow is not None and now - self._slow[0] <= SLOW_CALL_MEMORY_SECS:
            when, ms, handler = self._slow
            alert = (
                f"{handler} took {ms:.0f} ms in one call (limit {self.call_ms:.0f} ms), "
                f"{max(0, round(now - when))} s ago: it blocks every deployment on this node"
            )
        elif n >= MIN_SAMPLES and p99 > self.p99_ms:
            alert = (
                f"p99 handler time {p99:.0f} ms over the last {self.window:.0f} s "
                f"(limit {self.p99_ms:.0f} ms; slowest: {worst}): it delays every deployment"
            )
        if alert is None and busy > self.busy_share:
            alert = (
                f"handlers used {busy * 100:.0f} % of the last {min(BUSY_WINDOW_SECS, self.window):.0f} s "
                f"(slowest: {worst}): it takes the event loop from every deployment"
            )
        return {
            "busy_share": round(busy, 3),
            "calls": n,
            "calls_total": self.calls_total,
            "p50_ms": round(p50, 3),
            "p99_ms": round(p99, 3),
            "max_ms": round(max(values) if values else 0.0, 3),
            "max_ever_ms": round(self.max_ever_ms, 3),
            "window_secs": self.window,
            "slow_calls": self.slow_total,
            "worst_handler": worst,
            "alert": alert,
            "limit_p99_ms": self.p99_ms,
            "limit_call_ms": self.call_ms,
        }


def _nearest_rank(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    index = max(0, min(len(sorted_values) - 1, math.ceil(q * len(sorted_values)) - 1))
    return sorted_values[index]


# ---- order budget ----------------------------------------------------------------------------
class OrderBudget:
    """
    A token bucket for the NEW orders of one deployment. The refill rate is
    `max(1, min(own rate, node share))`; the bucket holds about a second of orders (at least 3), so a
    normal entry never waits. `allow(reduce_only=True)` is always True (exits are not budgeted).
    """

    def __init__(
        self,
        own_rate: float,
        node_rate: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.own_rate = float(own_rate)
        self.node_rate = float(node_rate)
        self.share = float(node_rate)
        self.clock = clock
        self._tokens = self.capacity
        self._last = clock()
        self.submitted = 0
        self.exits = 0
        self.dropped = 0
        self._drops: deque[float] = deque(maxlen=1000)

    @property
    def rate(self) -> float:
        return max(MIN_ENTRY_RATE, min(self.own_rate, self.share))

    @property
    def capacity(self) -> float:
        return max(3.0, math.ceil(self.rate))

    def set_share(self, active_order_deployments: int) -> None:
        """
        Called whenever the number of order-placing deployments changes.
        """
        self._refill()
        self.share = self.node_rate / max(1, int(active_order_deployments))
        self._tokens = min(self._tokens, self.capacity)

    def _refill(self) -> None:
        now = self.clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
        self._last = now

    def allow(self, reduce_only: bool) -> bool:
        if reduce_only:
            self.exits += 1
            return True
        self._refill()
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            self.submitted += 1
            return True
        self.dropped += 1
        self._drops.append(self.clock())
        return False

    def snapshot(self) -> dict[str, Any]:
        now = self.clock()
        while self._drops and self._drops[0] < now - DROP_ALERT_SECS:
            self._drops.popleft()
        recent = len(self._drops)
        alert = None
        if recent:
            alert = (
                f"{recent} new order(s) dropped in the last {DROP_ALERT_SECS:.0f} s: this deployment "
                f"exceeded its budget of {self.rate:.1f} orders per second"
            )
        return {
            "rate_per_sec": round(self.rate, 3),
            "own_rate_per_sec": round(self.own_rate, 3),
            "node_rate_per_sec": round(self.node_rate, 3),
            "share_per_sec": round(self.share, 3),
            "capacity": self.capacity,
            "submitted": self.submitted,
            "exit_orders": self.exits,
            "dropped": self.dropped,
            "dropped_recent": recent,
            "alert": alert,
        }


# ---- the per-deployment guard ----------------------------------------------------------------
class Guard:
    """
    The isolation state of ONE deployment instance: handler timing, order budget and the switches that
    stop its new orders (kill, watchdog pause). Reduce-only orders always pass.
    """

    def __init__(
        self,
        key: str,
        watch: HandlerWatch,
        budget: OrderBudget,
        *,
        auto_pause: bool = False,
        log_error: Callable[[str], object] | None = None,
        limits: order_limits.OrderLimits | None = None,
        view_of: Callable[[Any], order_limits.MarketView] | None = None,
    ) -> None:
        self.key = key
        self.watch = watch
        self.budget = budget
        self.auto_pause = auto_pause
        # Patch D63: the deployment's size limits and the reader of the node's cache (set by
        # `deployment_controller.attach_guard`; None = this guard checks no size)
        self.limits = limits
        self.view_of = view_of
        self.killing = False
        self.paused: str | None = None  # why the new orders are stopped by the watchdog
        self._log_error = log_error or (lambda text: LOG.error("%s", text))
        self._said: dict[str, float] = {}

    def _say(self, kind: str, text: str) -> None:
        """
        Log a dropped order, at most once every few seconds per reason (a runaway strategy would
        otherwise flood the log).
        """
        now = self.budget.clock()
        if now - self._said.get(kind, -1e9) >= LOG_EVERY_SECS:
            self._said[kind] = now
            self._log_error(text)

    def admit(
        self,
        reduce_only: bool,
        orders: list[order_limits.OrderFacts] | None = None,
        strategy: Any = None,
        unreadable: str | None = None,
    ) -> bool:
        """
        Whether this order may be submitted. Entries are refused while the deployment is being
        killed, after a watchdog pause, above a size limit (Patch D63; `orders` are the facts of the
        order(s) of this call, `unreadable` says why they could not be read), and when the budget is
        empty; exits are always admitted.
        """
        if reduce_only:
            self.budget.allow(True)
            if self.limits is not None:
                if orders:
                    self.limits.check(orders, _NoView())  # counts the exit; reads nothing
                else:
                    self.limits.exits += 1
            return True
        if self.killing:
            self._say("kill", "Order dropped: this deployment is being killed (no new orders)")
            return False
        if self.paused:
            self._say(
                "pause", f"Order dropped: new orders are paused by the watchdog ({self.paused})"
            )
            return False
        if self.limits is not None and (orders or unreadable):
            if unreadable:
                verdict = self.limits.unreadable(unreadable)
            else:
                try:
                    verdict = self.limits.check(orders or [], self._view(strategy))
                except Exception as exc:  # the node's cache could not be read: never let it through
                    verdict = self.limits.unreadable(f"the node's cache could not be read: {exc}")
            if not verdict.ok:
                self._say("limit-" + str(verdict.reason), str(verdict.text))
                return False
        if not self.budget.allow(False):
            self._say(
                "budget",
                f"Order dropped: over the order budget of {self.budget.rate:.1f} orders per second",
            )
            return False
        return True

    def _view(self, strategy: Any) -> order_limits.MarketView:
        if self.view_of is None:
            return _NoView()
        return self.view_of(strategy)

    def pause(self, reason: str) -> bool:
        """
        Stop the NEW orders of this deployment (never closes anything). True when it changed.
        """
        if self.paused:
            return False
        self.paused = reason
        return True

    def status(self, now: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """
        `(watchdog, order_budget)` for the status record.
        """
        watchdog = self.watch.snapshot(now)
        watchdog["auto_pause"] = self.auto_pause
        watchdog["paused"] = self.paused
        budget = self.budget.snapshot()
        budget["blocked"] = "kill" if self.killing else None
        return watchdog, budget


class _NoView:
    """
    A market view that knows nothing: a guard with size limits but no reader of the cache refuses an
    order it cannot size (the check raises, `Guard.admit` turns that into a refusal), never lets it
    through unchecked. Nothing reads it for an exit.
    """

    def net_position(self, instrument_id: str) -> Decimal:
        raise RuntimeError("no reader of the node's cache")

    def pending_entries(self, instrument_id: str) -> tuple[Decimal, Decimal]:
        raise RuntimeError("no reader of the node's cache")

    def price(self, instrument_id: str, side: int) -> Decimal | None:
        return None


def _timed(fn: Callable[..., Any], name: str, guard: Guard) -> Callable[..., Any]:
    perf = time.perf_counter_ns

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        start = perf()
        try:
            return fn(*args, **kwargs)
        finally:
            guard.watch.record(name, (perf() - start) / 1e6)

    wrapper.__name__ = getattr(fn, "__name__", name)
    wrapper.__qualname__ = getattr(fn, "__qualname__", name)
    wrapper.__wrapped__ = fn  # type: ignore[attr-defined]
    return wrapper


def _is_reduce_only(order: Any) -> bool:
    try:
        return bool(getattr(order, "is_reduce_only", False))
    except Exception:
        return False


def _base_method(cls: type, name: str) -> Callable[..., Any] | None:
    for klass in cls.__mro__[1:]:
        found = vars(klass).get(name)
        if found is not None:
            return found  # type: ignore[no-any-return]
    return None


def install(strategy: Any, guard: Guard) -> bool:
    """
    Instrument ONE strategy: time its handlers and route `submit_order` / `submit_order_list` through
    the guard. The strategy's class is patched; every deployment executes its own copy of the compiled
    module, so the class is never shared with another deployment. Returns False when the class was
    already instrumented. The guard is also stored on the instance as `_isolation`.
    """
    cls = type(strategy)
    try:
        strategy._isolation = guard
    except Exception:
        LOG.warning("Could not attach the isolation guard to %s", cls.__name__)
    if cls.__dict__.get(INSTALLED):
        return False
    for name, member in list(vars(cls).items()):
        if (
            isinstance(member, types.FunctionType)
            and (name.startswith("on_") or name.startswith("_on_"))
            and name not in UNTIMED_HANDLERS
        ):
            setattr(cls, name, _timed(member, name, guard))
    base_submit = _base_method(cls, "submit_order")
    base_list = _base_method(cls, "submit_order_list")
    base_modify = _base_method(cls, "modify_order")
    if base_submit is not None:

        def submit_order(self: Any, order: Any, *args: Any, **kwargs: Any) -> Any:
            if not guard.admit(_is_reduce_only(order), *_facts([order], self, guard)):
                return None
            return base_submit(self, order, *args, **kwargs)

        cls.submit_order = submit_order  # type: ignore[attr-defined]
    if base_list is not None:

        def submit_order_list(self: Any, order_list: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                orders = list(getattr(order_list, "orders", None) or [])
            except Exception:
                orders = []
            reduce_only = bool(orders) and all(_is_reduce_only(o) for o in orders)
            if not guard.admit(reduce_only, *_facts(orders, self, guard)):
                return None
            return base_list(self, order_list, *args, **kwargs)

        cls.submit_order_list = submit_order_list  # type: ignore[attr-defined]
    if base_modify is not None and guard.limits is not None:

        def modify_order(
            self: Any,
            client_order_id: Any,
            quantity: Any = None,
            price: Any = None,
            trigger_price: Any = None,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            # rc9: `modify_order(client_order_id, quantity=None, price=None, trigger_price=None, ...)`.
            # A change of size or price of an ENTRY order is judged like a new order (Patch D63). A change
            # of a reduce-only order (a trailing or moving protective stop) is an exit: never refused.
            # An id the cache does not know is passed on (it cannot open exposure; rc9 rejects it).
            def go() -> Any:
                return base_modify(
                    self, client_order_id, quantity, price, trigger_price, *args, **kwargs
                )

            if quantity is None and price is None and trigger_price is None:
                return go()
            try:
                order = _order_of(self, client_order_id)
            except Exception as exc:  # the cache could not be read: nothing says it is an exit
                if not guard.admit(False, None, self, f"could not read the order: {exc}"):
                    return None
                return go()
            if order is None:
                return go()
            if _is_reduce_only(order):
                guard.admit(True)
                return go()
            changed = _facts(
                [order], self, guard, quantity=quantity, price=price or trigger_price, modify=True
            )
            if not guard.admit(False, *changed):
                return None
            return go()

        cls.modify_order = modify_order  # type: ignore[attr-defined]
    setattr(cls, INSTALLED, True)
    return True


def _order_of(strategy: Any, client_order_id: Any) -> Any:
    """
    The open order a `modify_order` call names: the order itself when one was passed, else the cache's
    order of that client order id (None when the cache has none).
    """
    if hasattr(client_order_id, "quantity"):
        return client_order_id
    return strategy.cache.order(client_order_id)


def _facts(
    orders: list[Any],
    strategy: Any,
    guard: Guard,
    *,
    quantity: Any = None,
    price: Any = None,
    modify: bool = False,
) -> tuple[list[order_limits.OrderFacts] | None, Any, str | None]:
    """
    `(facts, strategy, unreadable)` for `Guard.admit`: what the size check needs to know about the
    order(s). Nothing is read when the guard has no size limits.
    """
    if guard.limits is None or not orders:
        return None, strategy, None
    try:
        return (
            [
                order_limits.facts_of(o, quantity=quantity, price=price, modify=modify)
                for o in orders
            ],
            strategy,
            None,
        )
    except ValueError as exc:
        return None, strategy, str(exc)


def new_guard(
    key: str,
    own_rate: str | float,
    config: IsolationConfig,
    *,
    log_error: Callable[[str], object] | None = None,
    clock: Callable[[], float] = time.monotonic,
    limits: order_limits.OrderLimits | None = None,
    view_of: Callable[[Any], order_limits.MarketView] | None = None,
) -> Guard:
    """
    A guard with the deployment's own rate (the manifest's `max_order_submit_rate`) and the node's rate,
    and (Patch D63) its size limits with the reader of the node's cache.
    """
    own = rate_per_second(own_rate) if isinstance(own_rate, str) else float(own_rate)
    return Guard(
        key,
        HandlerWatch(config.p99_ms, config.call_ms, config.window_secs, clock),
        OrderBudget(own, config.node_order_rate, clock),
        auto_pause=config.auto_pause,
        log_error=log_error,
        limits=limits,
        view_of=view_of,
    )


# ---- kill: chunked reduce-only closes --------------------------------------------------------
def plan_close(
    remaining: Decimal,
    pending: Decimal,
    price: float,
    cap_notional: float | None,
    increment: Decimal,
    max_chunks: int = KILL_CHUNKS_PER_TICK,
    min_qty: Decimal = Decimal(0),
) -> tuple[list[Decimal], Decimal]:
    """
    Reduce-only market order sizes that close `remaining` (an absolute quantity) minus what is already
    `pending`, and the quantity that cannot be sent: `(chunks, unsent)`. With a per-order notional cap
    (the risk engine denies larger plain market orders) each chunk is at most 95 % of the cap; without
    one a single order closes everything. At most `max_chunks` sizes are planned per call; the caller
    plans again on the next tick.

    `min_qty` is the venue's minimum order quantity: a last chunk below it would be rejected, so it is
    merged into the previous chunk when that stays within the cap rule, else the previous chunk is made
    smaller so that the last one reaches the minimum, else (nothing left to rebalance, or the whole
    remainder is below the minimum) it is not sent and is returned as `unsent`.
    """
    todo = remaining - pending
    if todo <= 0:
        return [], Decimal(0)
    if cap_notional is None or cap_notional <= 0 or price <= 0:
        chunk = None
    else:
        chunk = Decimal(repr(0.95 * cap_notional)) / Decimal(repr(price))
        if increment > 0:
            chunk = (chunk // increment) * increment
        if chunk <= 0:
            return [], todo  # the cap is below one lot: nothing the node can send
    out: list[Decimal] = []
    while todo > 0 and len(out) < max_chunks:
        size = todo if chunk is None else min(chunk, todo)
        out.append(size)
        todo -= size
    if out and min_qty > 0 and out[-1] < min_qty and todo == 0:
        last = out.pop()
        if out and chunk is not None and out[-1] + last <= chunk:
            out[-1] += last  # still within the cap rule
        elif out and chunk is not None and out[-1] - (min_qty - last) >= min_qty:
            shift = min_qty - last
            if increment > 0:
                shift = -(-shift // increment) * increment
            out[-1] -= shift
            out.append(last + shift)
        else:
            return out, last
    return out, todo


def plan_close_chunks(
    remaining: Decimal,
    pending: Decimal,
    price: float,
    cap_notional: float | None,
    increment: Decimal,
    max_chunks: int = KILL_CHUNKS_PER_TICK,
    min_qty: Decimal = Decimal(0),
) -> list[Decimal]:
    """
    The chunk sizes of `plan_close` (see there); what cannot be sent is left out.
    """
    return plan_close(remaining, pending, price, cap_notional, increment, max_chunks, min_qty)[0]
