"""
Patch D63: the size limits of a deployment, enforced by the NODE before an order leaves it. Standard
library only (no Nautilus import), so every rule can be tested without the trading image.

Why the node and not only the generated strategy
------------------------------------------------
A deployment carries two limits in its manifest: `risk.max_order_notional` (the most one order may be
worth) and `risk.max_position_qty` (the most the position of its coin may hold, in the coin's own
units). The generated strategy checks both inside its own code. Besides that, the node's risk engine
checks the per-order limit, but only for the coins that had an order-placing deployment when the node
STARTED: rc9 has no way to add a coin to a running risk engine (see `isolation.py` and
`test_isolation_node.TestWhatRc9DoesNotOffer`), and it has no position limit at all.

This module is the node's own check. It runs for EVERY deployment of the multi engine, the ones loaded
at start and the ones added while the node runs, on both nodes, without a restart. It sits in the order
path the node installs around each strategy (`isolation.install`: `submit_order`, `submit_order_list`
and `modify_order` are routed through `Guard.admit`), so an order above a limit is refused BEFORE it
reaches the risk engine and the exchange client, and the refusal does not depend on any check inside
the generated code.

Rules
-----
* An order that only reduces a position (`reduce_only`) is never refused here. An exit must always be
  able to leave the node, also when the position is larger than a limit that was lowered later.
* The per-order limit compares `quantity x price` of the order with `max_order_notional`. A BUY LIMIT is
  judged at its own price (it can only fill at that price or lower). Any other priced order (a sell
  limit, a stop, a touched order) is judged at the HIGHER of its own price and the node's best known
  price of the coin for that side (ask for a buy, bid for a sell, then mid, last trade, last bar
  close): a sell limit far under the market still fills near the market. When no price is known at all the order is refused (it cannot be shown to be
  inside the limit), with its own reason. INVERSE contracts fail closed (quantity is in USD contracts).
* The position limit looks at what the position WOULD be if the order filled: the position of the coin
  on the node (all strategies, the same basis the generated code uses) plus this order, plus the open
  and in-flight entry orders of the SAME side (open buys and open sells are not netted: both can fill).
  An order that makes that larger than `max_position_qty` is refused when it moves the position further
  from zero than before OR through zero (a flip over a lowered limit). An order that only moves it
  toward zero is not refused.
* A change of an open order (`modify_order(client_order_id, quantity, price, trigger_price)`, the way the
  generated code moves its stops and re-prices its entries) is judged like a new order when the order is
  an entry (its own open quantity comes out of the open orders first, so a price-only change counts it
  once); a change of a reduce-only order (a protective stop) is an exit and never refused; an id the cache
  does not know is passed on to rc9, which rejects it.
* An order for another coin than the deployment's own is refused (its own reason).
* Two deployments can never share a coin on one node (one coin is one slot), so their limits cannot
  combine. If a position of the coin is still open from an earlier deployment the position check counts
  it too, so the stricter outcome applies. For a coin that had an order-placing deployment at node
  start the risk engine's own cap (set from that deployment) also stays until the node restarts, so
  the order must pass BOTH: the lower of the two per-order limits is the one that bites.
* A refused order is logged (one line per reason every few seconds) and counted in the deployment's
  status record (`order_limits`), which the platform shows as an alert.

Everything here runs on the event-loop thread; nothing touches a Strategy from another thread.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

REASON_NOTIONAL = "notional"
REASON_POSITION = "position"
REASON_PRICE_UNKNOWN = "price_unknown"
REASON_UNREADABLE = "unreadable"
REASON_OTHER = "other_instrument"
ALERT_WINDOW_SECS = 60.0


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


@dataclass(frozen=True)
class OrderFacts:
    """
    What the check needs to know about one order.

    `side` is +1 for a buy and -1 for a sell. `quantity` is the size in the coin's units (always
    positive). `price` is the order's own limit / trigger price, or None for a market order.
    `own_leaves` is what an order that is being MODIFIED still has open, so the check does not count it
    twice (0 for a new order).
    """

    instrument_id: str
    side: int
    quantity: Decimal
    price: Decimal | None
    reduce_only: bool
    own_leaves: Decimal = Decimal(0)
    # a plain limit order (no trigger): a BUY limit fills at its own price or lower, so its own price is
    # the most it can cost; every other priced order can fill above its price
    plain_limit: bool = False


class MarketView(Protocol):
    """
    What the check reads from the node (the cache); implemented in `deployment_controller`, faked in
    the tests. Every call happens on the event-loop thread.
    """

    def net_position(self, instrument_id: str) -> Decimal:
        """
        Signed quantity of the open position(s) of the coin on this node.
        """

    def pending_entries(self, instrument_id: str) -> tuple[Decimal, Decimal]:
        """
        `(buys, sells)`: the leaves quantity of the open and in-flight orders of the coin that are not
        reduce-only, buys and sells apart (both positive). They are NOT netted: a pending buy and a
        pending sell can both fill.
        """

    def price(self, instrument_id: str, side: int) -> Decimal | None:
        """
        The best known price of the coin for an order on `side`, or None.
        """


@dataclass(frozen=True)
class Verdict:
    """
    The result of one check: `ok` or a refusal with a code and a plain sentence.
    """

    ok: bool
    reason: str | None = None
    text: str | None = None


PASS = Verdict(True)


def _side_of(order: Any) -> int:
    name = str(getattr(getattr(order, "side", None), "name", None) or getattr(order, "side", ""))
    name = name.upper()
    if name.endswith("BUY"):
        return 1
    if name.endswith("SELL"):
        return -1
    raise ValueError(f"unknown order side {name!r}")


def _qty_of(value: Any) -> Decimal:
    getter = getattr(value, "as_decimal", None)
    out = _decimal(getter() if callable(getter) else value)
    if out is None or out <= 0:
        raise ValueError("unreadable order quantity")
    return out


def facts_of(
    order: Any, *, quantity: Any = None, price: Any = None, modify: bool = False
) -> OrderFacts:
    """
    Read what the check needs from an order object (duck typed: rc9 `Order`, or a fake). Raises
    `ValueError` when the order cannot be read; the caller then refuses it (an order that cannot be read
    cannot be shown to be inside a limit).

    `modify=True` reads a CHANGE of an open order: `quantity` is the new total (None: unchanged) and
    `price` the new price or trigger (None: unchanged). The order's own open quantity (`leaves_qty`)
    is always given as `own_leaves`, so the check takes it out of the open orders before it adds the
    changed order (a price-only change leaves the exposure as it was), and the changed quantity is the
    new total minus what has already filled.
    """
    try:
        reduce_only = bool(getattr(order, "is_reduce_only", False))
        own = Decimal(0)
        if modify:
            leaves_raw = getattr(order, "leaves_qty", None)
            own = _qty_of(leaves_raw if leaves_raw is not None else order.quantity)
            if quantity is not None:
                filled_raw = getattr(order, "filled_qty", None)
                getter_f = getattr(filled_raw, "as_decimal", None)
                filled = _decimal(getter_f() if callable(getter_f) else filled_raw) or Decimal(0)
                qty = _qty_of(quantity) - filled
                if qty <= 0:
                    raise ValueError("the new quantity is not above what has filled")
            else:
                qty = own
        else:
            qty = _qty_of(order.quantity)
        raw = price if price is not None else getattr(order, "price", None)
        if raw is None:
            raw = getattr(order, "trigger_price", None)
        getter = getattr(raw, "as_decimal", None)
        px = _decimal(getter() if callable(getter) else raw) if raw is not None else None
        leaves = own
        kind = getattr(order, "order_type", None)
        kind_name = str(getattr(kind, "name", None) or kind or "").upper()
        plain_limit = (
            kind_name == "LIMIT"
            if kind_name
            else getattr(order, "price", None) is not None
            and getattr(order, "trigger_price", None) is None
        )
        return OrderFacts(
            str(getattr(order, "instrument_id", "")),
            _side_of(order),
            qty,
            px if px is not None and px > 0 else None,
            reduce_only,
            leaves,
            plain_limit,
        )
    except (ValueError, AttributeError, TypeError, InvalidOperation) as exc:
        raise ValueError(f"could not read the order: {exc}") from None


def _num(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text


class OrderLimits:
    """
    The limits of ONE deployment instance and what the node did with them.
    """

    def __init__(
        self,
        instrument_id: str,
        max_order_notional: Decimal | None,
        max_position_qty: Decimal | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.instrument_id = instrument_id
        self.max_order_notional = max_order_notional
        self.max_position_qty = max_position_qty
        self.clock = clock
        self.wall = wall
        self.checked = 0
        self.passed = 0
        self.exits = 0
        self.denied: dict[str, int] = {
            REASON_NOTIONAL: 0,
            REASON_POSITION: 0,
            REASON_PRICE_UNKNOWN: 0,
            REASON_UNREADABLE: 0,
            REASON_OTHER: 0,
        }
        self._recent: deque[float] = deque(maxlen=1000)
        self.last_denied: dict[str, str] | None = None
        self._last_text: str | None = None

    @classmethod
    def from_manifest(
        cls,
        manifest: Mapping[str, Any],
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> OrderLimits | None:
        """
        The limits of a (per-instance) manifest, or None when it sets none or places no orders.
        """
        strategy = manifest.get("strategy") or {}
        if not strategy.get("places_orders") or manifest.get("dry_run"):
            return None
        risk = manifest.get("risk") or {}
        notional = _decimal(risk.get("max_order_notional"))
        position = _decimal(risk.get("max_position_qty"))
        if notional is not None and notional <= 0:
            notional = None
        if position is not None and position <= 0:
            position = None
        if notional is None and position is None:
            return None
        return cls(
            str(manifest.get("instrument_id") or ""), notional, position, clock=clock, wall=wall
        )

    # ---- the check -------------------------------------------------------------------------
    def check(self, orders: list[OrderFacts], view: MarketView) -> Verdict:
        """
        Judge the orders of one submit call together (a single order, or an order list). The first
        refusal wins; nothing is counted as passed unless all of them pass.
        """
        self.checked += len(orders)
        entries = [o for o in orders if not o.reduce_only]
        self.exits += len(orders) - len(entries)
        if not entries:
            self.passed += len(orders)
            return PASS
        # Where the position of the coin could end if every open entry order on one side filled: a
        # buy is judged from `net + open buys`, a sell from `net - open sells` (the two sides are not
        # netted against each other, both can fill). The open quantity of an order that is being
        # modified comes out first.
        long_side = short_side = Decimal(0)
        if self.max_position_qty is not None:
            net = view.net_position(self.instrument_id)
            buys, sells = view.pending_entries(self.instrument_id)
            long_side, short_side = net + buys, net - sells
            for o in entries:
                if o.side > 0:
                    long_side -= o.own_leaves
                else:
                    short_side += o.own_leaves
        for order in entries:
            before = long_side if order.side > 0 else short_side
            verdict = self._one(order, view, before)
            if not verdict.ok:
                self._refused(verdict)
                return verdict
            if order.side > 0:
                long_side += order.quantity
            else:
                short_side -= order.quantity
        self.passed += len(orders)
        return PASS

    def _one(self, order: OrderFacts, view: MarketView, before: Decimal) -> Verdict:
        coin = self.instrument_id or order.instrument_id
        if self.instrument_id and order.instrument_id and order.instrument_id != self.instrument_id:
            return Verdict(
                False,
                REASON_OTHER,
                f"order refused by the node: this deployment trades {self.instrument_id}, not "
                f"{order.instrument_id}",
            )
        if self.max_order_notional is not None:
            # A buy limit costs at most its own price. Any other priced order (a sell limit, a stop, a
            # touched order) is judged at the higher of its price and what the coin trades at: a sell
            # limit far under the market still fills near the market.
            if order.side > 0 and order.plain_limit and order.price is not None and order.price > 0:
                price = order.price
            else:
                market = view.price(order.instrument_id, order.side)
                candidates = [p for p in (order.price, market) if p is not None and p > 0]
                price = max(candidates) if candidates else None
            if price is None or price <= 0:
                return Verdict(
                    False,
                    REASON_PRICE_UNKNOWN,
                    f"order refused by the node: no price is known for {coin}, so the order cannot "
                    f"be checked against the per-order limit of {_num(self.max_order_notional)}",
                )
            notional = order.quantity * price
            if notional > self.max_order_notional:
                return Verdict(
                    False,
                    REASON_NOTIONAL,
                    f"order refused by the node: {_num(order.quantity)} {coin} is worth about "
                    f"{_num(notional.quantize(Decimal('0.01')))}, above the per-order limit of "
                    f"{_num(self.max_order_notional)}",
                )
        if self.max_position_qty is not None:
            after = before + order.side * order.quantity
            flips = before * after < 0  # through zero: a flip over a lowered limit is not a way out
            if abs(after) > self.max_position_qty and (abs(after) > abs(before) or flips):
                return Verdict(
                    False,
                    REASON_POSITION,
                    f"order refused by the node: the position of {coin} would reach "
                    f"{_num(abs(after))}, above the position limit of {_num(self.max_position_qty)} "
                    f"(now {_num(abs(before))} counting open orders)",
                )
        return PASS

    def unreadable(self, why: str) -> Verdict:
        """
        Refuse an order whose facts could not be read.
        """
        self.checked += 1
        verdict = Verdict(
            False,
            REASON_UNREADABLE,
            f"order refused by the node: it could not be checked against the size limits ({why})",
        )
        self._refused(verdict)
        return verdict

    def _refused(self, verdict: Verdict) -> None:
        assert verdict.reason is not None
        self.denied[verdict.reason] += 1
        self._recent.append(self.clock())
        self._last_text = verdict.text
        self.last_denied = {
            "at": datetime.fromtimestamp(self.wall(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "reason": str(verdict.text),
        }

    # ---- status ----------------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """
        The `order_limits` part of the deployment's status record.
        """
        now = self.clock()
        while self._recent and self._recent[0] < now - ALERT_WINDOW_SECS:
            self._recent.popleft()
        recent = len(self._recent)
        alert = None
        if recent:
            alert = (
                f"{recent} order(s) refused by the node in the last {ALERT_WINDOW_SECS:.0f} s: "
                f"{self._last_text}"
            )
        return {
            "enforced_by": "node",
            "max_order_notional": float(self.max_order_notional)
            if self.max_order_notional is not None
            else None,
            "max_position_qty": float(self.max_position_qty)
            if self.max_position_qty is not None
            else None,
            "checked": self.checked,
            "passed": self.passed,
            "exit_orders": self.exits,
            "denied_notional": self.denied[REASON_NOTIONAL],
            "denied_position": self.denied[REASON_POSITION],
            "denied_price_unknown": self.denied[REASON_PRICE_UNKNOWN],
            "denied_unreadable": self.denied[REASON_UNREADABLE],
            "denied_other_instrument": self.denied[REASON_OTHER],
            "denied_total": sum(self.denied.values()),
            "alert": alert,
            "last_denied": self.last_denied,
        }
