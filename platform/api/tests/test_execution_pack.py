"""
Patch 2.4c-1 "Execution & risk blocks, part 1": Partial close %, Reverse position, Cancel open
orders, Risk-based size, Break-even stop, Time exit, Daily loss limit, Max trades per day.

Validation, catalog and codegen tests, plus behaviour tests that run the REAL generated module on a
fake strategy (no engine, no node): `cache`, `clock`, `log`, the order factory and the order calls
are replaced, so every rule can be driven with plain numbers and a manual clock. The engine side
(level orders, position events, the day guards over several simulated days) is tested in the
backtester image: `platform/worker/tests/test_execution_pack.py`.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import math
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from platform_api.compiler import (
    analyze,
    compile_graph,
    execution_pack,
    registry,
    safety,
)
from platform_api.compiler.codegen import COMPILER_VERSION
from platform_api.compiler.registry import NODE_SPECS

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
INST = "BTCUSDT-LINEAR.BYBIT"
SEC = 1_000_000_000
MIN = 60 * SEC
DAY = 86_400 * SEC
D0 = 20_000 * DAY  # a UTC midnight
NEW_TYPES = (
    "partial_close",
    "reverse_position",
    "cancel_orders",
    "risk_percent_size",
    "break_even_stop",
    "time_exit",
    "daily_loss_limit",
    "max_trades_per_day",
)
GUARDS = ("break_even_stop", "time_exit", "daily_loss_limit", "max_trades_per_day")


def node(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def edge(src: str, sport: str, dst: str, dport: str) -> dict:
    return {"source": src, "source_port": sport, "target": dst, "target_port": dport}


def graph(
    extra: list[dict] | None = None,
    edges: list[dict] | None = None,
    *,
    buy: dict | bool = False,
    sell: bool = False,
    instrument: str = INST,
    interval: str = "1-MINUTE",
    size_qty: float = 1.0,
) -> dict:
    """
    A graph with a signal `sig` = volume > 0 (so a bar's volume is the on/off switch) and a
    `size` block. `buy` adds a Market buy (params when a dict), `sell` a Market sell; `extra`
    nodes and `edges` come on top. The signal is wired to the actions named in `edges` by the
    caller through `sig`.
    """
    nodes = [
        node("src", "bars", instrument_id=instrument, interval=interval),
        node("sig", "calculus", expr="volume > 0"),
        node("size", "position_size", mode="fixed_qty", qty=size_qty),
    ]
    es: list[dict] = []
    if buy is not False:
        nodes.append(node("buy", "market_buy", **(buy if isinstance(buy, dict) else {})))
        es += [edge("sig", "out", "buy", "when"), edge("size", "size", "buy", "size")]
    if sell:
        nodes.append(node("sell", "market_sell"))
        es += [edge("sig", "out", "sell", "when"), edge("size", "size", "sell", "size")]
    return {
        "schema_version": 1,
        "name": "exec",
        "nodes": nodes + (extra or []),
        "edges": es + (edges or []),
    }


def sig_to(*ids: str) -> list[dict]:
    return [edge("sig", "out", i, "when") for i in ids]


def compiled(raw: dict) -> str:
    result = compile_graph(raw)
    assert result.ok, [i.to_json() for i in result.issues]
    assert result.code is not None
    return result.code


def issues(raw: dict) -> list[tuple[str, str]]:
    return [(i.severity, i.code) for i in analyze(raw).issues]


def errors(raw: dict) -> set[str]:
    return {i.code for i in analyze(raw).errors}


# ---- the fake strategy -----------------------------------------------------------------------
class Q:
    """
    A quantity / price with `as_decimal`, `float`, `str`.
    """

    def __init__(self, value: Any) -> None:
        self.d = Decimal(str(value))

    def as_decimal(self) -> Decimal:
        return self.d

    def __float__(self) -> float:
        return float(self.d)

    def __str__(self) -> str:
        return str(self.d)


class Cur:
    def __init__(self, code: str) -> None:
        self.code = code

    def __hash__(self) -> int:
        return hash(self.code)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Cur) and other.code == self.code


class Money:
    def __init__(self, value: float, code: str = "USDT") -> None:
        self.value = value
        self.currency = Cur(code)

    def __float__(self) -> float:
        return self.value


def instrument(
    inc: str = "0.001", min_qty: str | None = "0.001", max_qty: str | None = "1000"
) -> Any:
    return SimpleNamespace(
        id=SimpleNamespace(venue="BYBIT"),
        size_increment=Q(inc),
        min_quantity=Q(min_qty) if min_qty else None,
        max_quantity=Q(max_qty) if max_qty else None,
        min_notional=None,
        price_increment=Q("0.1"),
        quote_currency=Cur("USDT"),
        base_currency=Cur("BTC"),
        make_qty=lambda d: Q(d),
        make_price=lambda f: Q(f),
    )


class Order:
    def __init__(
        self,
        cid: str,
        side: str,
        qty: Decimal,
        *,
        reduce_only: bool = False,
        kind: str = "market",
        closed: bool = False,
        pending_cancel: bool = False,
    ) -> None:
        self.client_order_id = cid
        self.side = side
        self.qty = qty
        self.is_reduce_only = reduce_only
        self.kind = kind
        self.is_closed = closed
        self.is_pending_cancel = pending_cancel
        self.leaves_qty = Q(qty)
        self.trigger_price = None


class Rig:
    """
    One compiled module and a fake strategy built from it.
    """

    def __init__(
        self,
        raw: dict,
        *,
        enable_orders: bool = True,
        level_exits: bool = False,
        runtime_id: str = INST,
        inc: str = "0.001",
        min_qty: str | None = "0.001",
        equity: float | None = 10_000.0,
        leverage: float = 1.0,
        max_order_notional: float | None = None,
        max_position_qty: float | None = None,
        inputs: dict | None = None,
        now: int = D0 + 10 * MIN,
    ) -> None:
        self.code = compiled(raw)
        self.ns: dict[str, Any] = {}
        exec(compile(self.code, "<generated>", "exec"), self.ns)  # noqa: S102 - our own module
        self.box = box = SimpleNamespace(
            positions=[],
            infos=[],
            warns=[],
            closes=[],
            submitted=[],
            cancelled=[],
            close_all=0,
            timers=[],
            alerts=[],
            orders=[],
            now=now,
            instrument=instrument(inc, min_qty),
            equity=equity,
            seq=0,
        )

        class Factory:
            def market(self_f, _inst, side, qty, reduce_only=False):  # noqa: ANN001, ANN202
                box.seq += 1
                return Order(f"O-{box.seq}", str(side), qty.as_decimal(), reduce_only=reduce_only)

        class Probe(self.ns["GraphStrategy"]):  # type: ignore[misc]
            cache = SimpleNamespace(
                positions_open=lambda **_kw: list(box.positions),
                instrument=lambda _id: box.instrument,
                orders_open=lambda **_kw: list(box.orders),
                orders_inflight=lambda **_kw: [],
                price=lambda *_a: None,
                bar=lambda *_a: None,
                order=lambda cid: next((o for o in box.orders if o.client_order_id == cid), None),
            )
            portfolio = SimpleNamespace(
                equity=lambda _venue: (
                    {Cur("USDT"): Money(box.equity)} if box.equity is not None else {}
                )
            )
            order_factory = Factory()
            log = SimpleNamespace(
                info=box.infos.append, warning=box.warns.append, error=box.warns.append
            )
            clock = SimpleNamespace(
                timestamp_ns=lambda: box.now,
                set_timer_ns=lambda name, ns, callback=None: box.timers.append(
                    (name, ns, callback)
                ),
                set_time_alert_ns=lambda *a: box.alerts.append(a),
                cancel_timers=lambda: None,
            )
            strategy_id = "S-1"

            def subscribe_mark_prices(self, instrument_id: object) -> None:
                pass

            def submit_order(self, order, position_id=None):  # noqa: ANN001, ANN202
                box.submitted.append(order)

            def cancel_order(self, cid):  # noqa: ANN001, ANN202
                box.cancelled.append(cid)

            def close_all_positions(self, instrument_id):  # noqa: ANN001, ANN202
                box.close_all += 1

        self.strategy = Probe.__new__(Probe)
        kwargs: dict[str, Any] = {"sizing_leverage": leverage}
        if max_order_notional is not None:
            kwargs["max_order_notional"] = max_order_notional
        if max_position_qty is not None:
            kwargs["max_position_qty"] = max_position_qty
        if inputs is not None:
            kwargs["inputs"] = inputs
        if level_exits:
            kwargs["level_exits"] = True
        cfg = self.ns["GraphStrategyConfig"](
            instrument_id=runtime_id,
            bar_type=f"{runtime_id}-1-MINUTE-LAST-EXTERNAL",
            enable_orders=enable_orders,
            **kwargs,
        )
        self.ns["GraphStrategy"].__init__(self.strategy, cfg)

    # ---- driving -------------------------------------------------------------------------
    def position(
        self, side: int = 1, qty: str = "1", entry: float = 100.0, opened: int | None = None
    ) -> Any:
        q = Decimal(qty)
        pos = SimpleNamespace(
            id="P-1",
            ts_opened=self.box.now if opened is None else opened,
            signed_qty=q * side,
            quantity=Q(q),
            avg_px_open=entry,
            realized_pnl=None,
        )
        self.box.positions = [pos]
        return pos

    def flat(self) -> None:
        self.box.positions = []

    def bar(
        self,
        close: float = 100.0,
        *,
        signal: bool = True,
        high: float | None = None,
        low: float | None = None,
        step: int = MIN,
        trade: bool = True,
    ) -> None:
        """
        Advance the clock one bar and process a bar closing at the new time.
        """
        self.box.now += step
        bar = SimpleNamespace(
            ts_event=self.box.now,
            open=close,
            high=close if high is None else high,
            low=close if low is None else low,
            close=close,
            volume=1.0 if signal else 0.0,
        )
        self.strategy._process(bar, trade)

    def mark(self, price: float, dt: float = 0.0) -> None:
        self.box.now += int(dt * SEC)
        self.strategy.on_mark_price(SimpleNamespace(value=price))

    def tick(self, dt: float = 1.0) -> None:
        self.box.now += int(dt * SEC)
        self.strategy._on_mark_timer(None)

    def start_feed(self, price: float = 100.0) -> None:
        self.strategy._mk_start_ns = self.box.now
        self.mark(price)

    def entries(self) -> list[Order]:
        return [o for o in self.box.submitted if not o.is_reduce_only]

    def reduces(self) -> list[Order]:
        return [o for o in self.box.submitted if o.is_reduce_only]

    def applied(self) -> None:
        """
        Pretend every submitted reduce-only order has filled: the position shrinks.
        """
        for o in self.reduces():
            if self.box.positions:
                pos = self.box.positions[0]
                sign = 1 if pos.signed_qty > 0 else -1
                new = abs(pos.signed_qty) - o.qty
                pos.signed_qty = new * sign
                pos.quantity = Q(new)
        self.box.submitted[:] = [o for o in self.box.submitted if not o.is_reduce_only]
        if self.box.positions and self.box.positions[0].signed_qty == 0:
            self.box.positions = []

    def text(self) -> str:
        return "\n".join(self.box.infos + self.box.warns)


# =====================================================================================
class TestCatalog(unittest.TestCase):
    def test_version(self) -> None:
        self.assertEqual(COMPILER_VERSION, 30)
        self.assertIn("COMPILER_VERSION = 30", compiled(graph(buy=True)))

    def test_blocks_are_in_the_catalog_with_categories_and_help(self) -> None:
        cat = {n["id"]: n for n in registry.catalog_json()["nodes"]}
        for t in NEW_TYPES:
            self.assertIn(t, cat)
            self.assertGreater(len(cat[t]["description"]), 80, t)
        for t in execution_pack.ACTION_TYPES:
            self.assertEqual(cat[t]["category"], "action")
        for t in ("risk_percent_size", *GUARDS):
            self.assertEqual(cat[t]["category"], "risk")
        for t in GUARDS:
            self.assertTrue(cat[t]["singleton"], t)
            self.assertEqual(cat[t]["outputs"], [])
        self.assertFalse(cat["risk_percent_size"]["singleton"])
        self.assertEqual([o["type"] for o in cat["risk_percent_size"]["outputs"]], ["size"])
        self.assertEqual(
            [(i["name"], i["type"], i["required"]) for i in cat["risk_percent_size"]["inputs"]],
            [("stop_pct", "series", False)],
        )
        self.assertEqual(
            [(i["name"], i["type"], i["required"]) for i in cat["reverse_position"]["inputs"]],
            [("when", "bool", True), ("size", "size", False)],
        )
        self.assertIn("reverse_position", registry.ORDER_ACTION_TYPES)

    def test_the_blocks_come_after_the_older_ones_so_the_palette_order_is_unchanged(self) -> None:
        types = list(NODE_SPECS)
        self.assertEqual(
            types[-len(NEW_TYPES) - 2 : -2], list(NEW_TYPES_IN_ORDER)
        )  # then the 2.4c-2 pair

    def test_descriptions_avoid_the_palette_search_traps(self) -> None:
        # the palette search matches descriptions: none of these phrases may appear in them, or
        # the older specs' searches (and the labels they look for) would find an extra block
        banned = (
            "utc day",
            "latch",
            "stoch",
            "channel",
            "aroon",
            "trade branch",
            "trend strength",
            "no such indicator",
            "stop loss %",
            "take profit %",
            "armed trailing exit",
            "position size",
            "max position",
            "market buy",
            "market sell",
            "close position",
            "log only",
            "cooldown",
        )
        for t in NEW_TYPES:
            text = (
                NODE_SPECS[t].description
                + " "
                + " ".join(p.description + " " + p.label for p in NODE_SPECS[t].params)
            ).lower()
            for phrase in banned:
                self.assertNotIn(phrase, text, f"{t}: {phrase!r}")

    def test_param_ranges_and_static_refs(self) -> None:
        pc = {p.name: p for p in NODE_SPECS["partial_close"].params}
        self.assertEqual(
            (pc["percent"].min, pc["percent"].max, pc["percent"].ref), (0.01, 100.0, "static")
        )
        self.assertIs(pc["once_per_position"].default, True)
        be = {p.name: p for p in NODE_SPECS["break_even_stop"].params}
        self.assertEqual(be["offset_pct"].default, 0.0)
        self.assertEqual(be["trigger_pct"].ref, "static")
        dl = {p.name: p for p in NODE_SPECS["daily_loss_limit"].params}
        self.assertEqual(dl["limit_kind"].choices, ("amount", "percent_equity"))
        self.assertEqual(dl["limit_amount"].show_if, (("limit_kind", ("amount",)),))
        self.assertEqual(dl["limit_percent"].show_if, (("limit_kind", ("percent_equity",)),))


NEW_TYPES_IN_ORDER = NEW_TYPES


# =====================================================================================
class TestValidation(unittest.TestCase):
    def test_defaults_compile(self) -> None:
        raw = graph(
            [
                node("pc", "partial_close"),
                node("rv", "reverse_position"),
                node("cx", "cancel_orders"),
                node("be", "break_even_stop"),
                node("te", "time_exit"),
                node("dl", "daily_loss_limit"),
                node("mt", "max_trades_per_day"),
            ],
            sig_to("pc", "rv", "cx"),
            buy=True,
        )
        result = compile_graph(raw)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertTrue(result.info["places_orders"])
        self.assertIn("pc", result.info["order_action_nodes"])
        self.assertIn("rv", result.info["order_action_nodes"])
        self.assertIn("cx", result.info["order_action_nodes"])

    def test_every_new_action_makes_the_graph_an_order_placing_one(self) -> None:
        for t in execution_pack.ACTION_TYPES[
            :3
        ]:  # the 2.4c-2 pair needs a size (test_resting_entries)
            raw = graph([node("x", t)], sig_to("x"))
            self.assertTrue(analyze(raw).info["places_orders"], t)

    def test_each_guard_is_a_singleton(self) -> None:
        for t in GUARDS:
            raw = graph([node("a", t), node("b", t)], sig_to(), buy=True)
            self.assertIn("duplicate_singleton", errors(raw), t)

    def test_a_guard_needs_no_connection_and_is_never_reported_unused(self) -> None:
        raw = graph([node(f"g{i}", t) for i, t in enumerate(GUARDS)], buy=True)
        flagged = [i.node_id for i in analyze(raw).issues if i.code == "unused_node"]
        self.assertFalse([n for n in flagged if n.startswith("g")], flagged)

    def test_break_even_offset_must_be_below_the_trigger(self) -> None:
        for trigger, offset, ok in ((1.0, 0.5, True), (1.0, 1.0, False), (1.0, 2.0, False)):
            raw = graph(
                [node("be", "break_even_stop", trigger_pct=trigger, offset_pct=offset)], buy=True
            )
            self.assertEqual("bad_param" not in errors(raw), ok, (trigger, offset))
        msg = [
            i.message
            for i in analyze(
                graph([node("be", "break_even_stop", trigger_pct=1.0, offset_pct=1.5)], buy=True)
            ).errors
        ][0]
        self.assertIn("offset_pct (1.5) must be below trigger_pct (1)", msg)

    def test_break_even_offset_is_checked_after_a_variable_is_resolved(self) -> None:
        var = node("v", "variable", name="off", kind="constant", value=3.0)
        raw = graph(
            [var, node("be", "break_even_stop", trigger_pct=1.0, offset_pct="$off")], buy=True
        )
        self.assertIn("bad_param", errors(raw))
        raw = graph(
            [
                node("v", "variable", name="off", kind="constant", value=0.2),
                node("be", "break_even_stop", trigger_pct=1.0, offset_pct="$off"),
            ],
            buy=True,
        )
        self.assertEqual(errors(raw), set())

    def test_break_even_warns_when_the_take_profit_is_not_above_the_trigger(self) -> None:
        raw = graph(
            [
                node("be", "break_even_stop", trigger_pct=2.0),
                node("tp", "take_profit", percent=2.0),
            ],
            buy=True,
        )
        self.assertIn(("warning", "be_never_arms"), issues(raw))
        raw["nodes"][-1]["params"]["percent"] = 3.0
        self.assertNotIn(("warning", "be_never_arms"), issues(raw))

    def test_risk_size_needs_a_stop_from_somewhere(self) -> None:
        def build(**kw: Any) -> dict:
            nodes = [
                node("rs", "risk_percent_size", **kw.get("rs", {})),
                node("buy", "market_buy"),
                *kw.get("extra", []),
            ]
            es = [edge("sig", "out", "buy", "when"), edge("rs", "size", "buy", "size")]
            return {
                "schema_version": 1,
                "name": "r",
                "nodes": [
                    node("src", "bars", instrument_id=INST, interval="1-MINUTE"),
                    node("sig", "calculus", expr="volume > 0"),
                    *nodes,
                ],
                "edges": es + kw.get("edges", []),
            }

        self.assertIn("risk_size_no_stop", errors(build()))
        self.assertNotIn(
            "risk_size_no_stop", errors(build(extra=[node("sl", "stop_loss", percent=2.0)]))
        )
        self.assertNotIn("risk_size_no_stop", errors(build(rs={"stop_pct": 1.5})))
        wired = build(
            extra=[node("st", "calculus", expr="2.0")],
            edges=[edge("st", "value", "rs", "stop_pct")],
        )
        self.assertNotIn("risk_size_no_stop", errors(wired))
        # a $variable stop is accepted at compile time (the entry is skipped at run time if it is 0)
        withvar = build(
            rs={"stop_pct": "$sp"},
            extra=[node("v", "variable", name="sp", kind="constant", value=1.0)],
        )
        self.assertEqual(errors(withvar), set())
        # a differing own stop beside a stop loss block is a warning, equal is fine
        both = build(rs={"stop_pct": 1.0}, extra=[node("sl", "stop_loss", percent=2.0)])
        self.assertIn(("warning", "risk_size_stop_mismatch"), issues(both))
        same = build(rs={"stop_pct": 2.0}, extra=[node("sl", "stop_loss", percent=2.0)])
        self.assertNotIn(("warning", "risk_size_stop_mismatch"), issues(same))

    def test_risk_size_not_wired_to_an_action_is_flagged_unused(self) -> None:
        raw = graph([node("rs", "risk_percent_size", stop_pct=1.0)], buy=True)
        self.assertIn(("warning", "unused_node"), issues(raw))

    def test_risk_size_connects_only_size_to_size_and_series_to_the_stop_input(self) -> None:
        raw = graph(
            [node("rs", "risk_percent_size", stop_pct=1.0)],
            [edge("rs", "size", "sig", "x"), edge("sig", "out", "rs", "stop_pct")],
            buy=True,
        )
        self.assertIn("type_mismatch", errors(raw))

    def test_reverse_size_input_is_optional_and_must_be_a_size(self) -> None:
        self.assertEqual(errors(graph([node("rv", "reverse_position")], sig_to("rv"))), set())
        ok = graph(
            [node("rv", "reverse_position")], [*sig_to("rv"), edge("size", "size", "rv", "size")]
        )
        self.assertEqual(errors(ok), set())
        bad = graph(
            [node("rv", "reverse_position")], [*sig_to("rv"), edge("sig", "out", "rv", "size")]
        )
        self.assertIn("type_mismatch", errors(bad))

    def test_actions_need_their_signal(self) -> None:
        for t in execution_pack.ACTION_TYPES:
            self.assertIn("missing_input", errors(graph([node("x", t)])), t)

    def test_bad_parameters_are_errors_not_exceptions(self) -> None:
        bad_values: list[Any] = [
            None,
            "x",
            True,
            [],
            {},
            -1,
            0,
            1e400,
            10**400,
            float("nan"),
            "$nope",
        ]
        for t in NEW_TYPES:
            for p in NODE_SPECS[t].params:
                for v in bad_values:
                    extra = [node("x", t, **{p.name: v})]
                    raw = graph(
                        extra, sig_to("x") if t in execution_pack.ACTION_TYPES else [], buy=True
                    )
                    analysis = analyze(raw)  # must not raise
                    result = compile_graph(raw)  # nor must the compile
                    if not analysis.ok:
                        self.assertFalse(result.ok)
                    if t == "daily_loss_limit" and p.name in ("limit_amount", "limit_percent"):
                        continue  # inactive for the default kind: ignored, normalised
                    if v in (0, -1) and p.min is not None and p.min <= v:
                        continue
                    if v is True and p.type == "bool":
                        continue
                    if v == "x" and p.type == "enum" and v in p.choices:
                        continue
                    if p.type == "bool" and isinstance(v, bool):
                        continue
                    self.assertFalse(analysis.ok, (t, p.name, v))

    def test_unknown_parameters_are_rejected(self) -> None:
        for t in NEW_TYPES:
            raw = graph(
                [node("x", t, bogus=1)],
                sig_to("x") if t in execution_pack.ACTION_TYPES else [],
                buy=True,
            )
            self.assertIn("unknown_param", errors(raw), t)

    def test_inactive_daily_loss_parameter_is_normalised(self) -> None:
        a = analyze(
            graph([node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=5.0)], buy=True)
        )
        self.assertEqual(a.params["dl"]["limit_percent"], 2.0)  # inactive: back to the default
        b = analyze(graph([node("dl", "daily_loss_limit", limit_percent=5.0)], buy=True))
        self.assertEqual(b.params["dl"]["limit_percent"], 5.0)
        self.assertEqual(b.params["dl"]["limit_amount"], 100.0)

    def test_the_graph_hash_changes_with_the_new_parameters(self) -> None:
        a = compile_graph(graph([node("te", "time_exit", bars=10)], buy=True))
        b = compile_graph(graph([node("te", "time_exit", bars=11)], buy=True))
        self.assertNotEqual(a.graph_sha256, b.graph_sha256)
        self.assertEqual(
            a.code_sha256,
            compile_graph(graph([node("te", "time_exit", bars=10)], buy=True)).code_sha256,
        )


# =====================================================================================
class TestCodegen(unittest.TestCase):
    TOKENS = (
        "_be_step",
        "be_armed",
        "_time_exit",
        "TE_INTERVAL_NS",
        "_partial_close",
        "_pc_keep",
        "_pc_done",
        "_reverse",
        "reverse_flat",
        "_cancel_orders",
        "_risk_size",
        "risk_percent",
        "_day_guard",
        "_day_sync",
        "_entries_blocked",
        "_ledger_entry",
        "DAY_NS",
        "day_ledger",
        "on_position_opened",
        "on_position_changed",
        "on_position_closed",
        "_dl_",
        "_mt_max",
        "break-even",
    )

    def test_graphs_without_the_blocks_carry_none_of_the_new_code(self) -> None:
        checked = 0
        for path in sorted(GOLDEN.glob("*.py")):
            if path.name.startswith(("exec_", "rest_")):
                continue  # the fixtures of 2.4c-1 / 2.4c-2 use the blocks
            checked += 1
            code = path.read_text()
            for token in self.TOKENS:
                self.assertNotIn(token, code, f"{path.name}: {token}")
        self.assertGreater(checked, 60)

    def test_modules_use_no_new_import_and_pass_the_node_import_guard(self) -> None:
        plain = compiled(graph(buy=True))
        want = {
            (n.module, a.name)
            for n in ast.walk(ast.parse(plain))
            if isinstance(n, ast.ImportFrom)
            for a in n.names
        }
        path = Path(__file__).resolve().parents[3] / "node" / "deployment.py"
        found = next((p for p in (path, Path("/srv/node/deployment.py")) if p.is_file()), None)
        guard = None
        if found is not None:
            spec = importlib.util.spec_from_file_location("node_deployment_under_test", found)
            assert spec is not None and spec.loader is not None
            sys.path.insert(0, str(found.parent))
            try:
                guard = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(guard)
            finally:
                sys.path.remove(str(found.parent))
        everything = graph(
            [
                node("pc", "partial_close"),
                node("rv", "reverse_position"),
                node("cx", "cancel_orders"),
                node("rs", "risk_percent_size", stop_pct=1.0),
                node("be", "break_even_stop"),
                node("te", "time_exit"),
                node("dl", "daily_loss_limit"),
                node("mt", "max_trades_per_day"),
                node("sl", "stop_loss", percent=2.0),
                node("tr", "armed_trailing_exit"),
            ],
            [*sig_to("pc", "rv", "cx"), edge("rs", "size", "rv", "size")],
            buy=True,
        )
        code = compiled(everything)
        self.assertEqual(safety.check_source(code, strict_names=True), [])
        self.assertFalse([n for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Import)])
        got = {
            (n.module, a.name)
            for n in ast.walk(ast.parse(code))
            if isinstance(n, ast.ImportFrom)
            for a in n.names
        }
        self.assertEqual(got, want)
        if guard is not None:
            guard.check_imports(code)

    def test_each_block_brings_only_its_own_code(self) -> None:
        cases = {
            "partial_close": ("_partial_close", ("_reverse(", "_cancel_orders(", "_day_guard")),
            "reverse_position": ("_reverse(", ("_partial_close", "_cancel_orders(")),
            "cancel_orders": ("_cancel_orders(", ("_partial_close", "_reverse(")),
        }
        for t, (want, unwanted) in cases.items():
            code = compiled(graph([node("x", t)], sig_to("x")))
            self.assertIn(want, code, t)
            for u in unwanted:
                self.assertNotIn(u, code, (t, u))
            self.assertNotIn("on_mark_price", code, t)  # no exit machinery for these
        code = compiled(graph([node("te", "time_exit", bars=5)], buy=True))
        self.assertIn("_time_exit", code)
        self.assertIn("TE_INTERVAL_NS = 60000000000", code)
        self.assertNotIn("_day_guard", code)
        self.assertNotIn("on_mark_price", code)
        code = compiled(graph([node("mt", "max_trades_per_day")], buy=True))
        self.assertIn("_entries_blocked", code)
        self.assertNotIn("on_position_closed", code)  # only the daily loss tracks the pnl
        self.assertNotIn("_dl_pnl", code)
        code = compiled(graph([node("dl", "daily_loss_limit")], buy=True))
        self.assertIn("on_position_closed", code)
        self.assertNotIn("_mt_max", code)
        code = compiled(graph([node("be", "break_even_stop")], buy=True))
        self.assertIn("on_mark_price", code)  # a break-even stop is a live exit
        self.assertIn("level_exits", code)
        self.assertIn('"break-even stop"', code)

    def test_the_partial_exit_path_is_added_only_for_a_partial_close_or_a_trail(self) -> None:
        plain = compiled(graph(buy=True))
        self.assertNotIn("keep: Decimal | None", plain)
        pc = compiled(graph([node("x", "partial_close")], sig_to("x")))
        self.assertIn("keep: Decimal | None = None", pc)
        self.assertEqual(pc.count("self._exit_keep: Decimal | None = None"), 1)
        both = compiled(
            graph(
                [node("x", "partial_close"), node("tr", "armed_trailing_exit")],
                sig_to("x"),
                buy=True,
            )
        )
        self.assertEqual(both.count("self._exit_keep: Decimal | None = None"), 1)

    def test_action_order_exits_first_then_cancel_then_entries(self) -> None:
        raw = graph(
            [
                node("a_rev", "reverse_position"),
                node("cx", "cancel_orders"),
                node("pc", "partial_close"),
                node("cl", "close_position"),
            ],
            sig_to("a_rev", "cx", "pc", "cl"),
            buy=True,
        )
        code = compiled(raw)
        order = [
            code.index(m)
            for m in (
                "_start_exit('close_position signal'",
                "self._partial_close(",
                "self._cancel_orders(",
                "self._reverse(",  # node ids a_rev < buy: the reverse runs before the buy
                "self._enter(OrderSide.BUY",
            )
        ]
        self.assertEqual(order, sorted(order))

    def test_ledger_graphs_persist_through_export_state(self) -> None:
        code = compiled(graph([node("mt", "max_trades_per_day")], buy=True))
        self.assertIn("def export_state", code)
        self.assertIn('"dl": ["day_ledger", v[0]]', code)
        self.assertNotIn("RESTORE_MAX_GAP_NS", code)  # no bar-granular block

    def test_a_graph_with_a_state_block_and_a_ledger_saves_both(self) -> None:
        raw = graph(
            [
                node("ctr", "counter"),
                node("big", "constant", value=1.0),
                node("gt", "greater_than"),
                node("lg", "log_only", message="counted"),
                node("mt", "max_trades_per_day"),
            ],
            [
                edge("sig", "out", "ctr", "event"),
                edge("ctr", "value", "gt", "a"),
                edge("big", "value", "gt", "b"),
                edge("gt", "out", "lg", "when"),
            ],
            buy=True,
        )
        code = compiled(raw)
        self.assertIn("RESTORE_MAX_GAP_NS", code)
        self.assertIn('"dl": ["day_ledger"', code)
        rig = Rig(raw)
        rig.bar(100.0)
        state = rig.strategy.export_state()
        self.assertEqual(
            set(state["blocks"]), {next(k for k in state["blocks"] if k.startswith("c")), "dl"}
        )

    def test_mtf_time_exit_uses_the_trigger_interval(self) -> None:
        raw = json.loads((GOLDEN / "mtf_slow_trigger.graph.json").read_text())
        trig = analyze(raw).info["trigger_interval"]
        raw["nodes"].append(node("te", "time_exit", bars=3))
        code = compiled(raw)
        ns = registry.INTERVAL_SECONDS[trig] * SEC
        self.assertIn(f"TE_INTERVAL_NS = {ns}", code)
        self.assertNotEqual(ns, 60 * SEC)

    def test_deterministic(self) -> None:
        raw = graph([node("be", "break_even_stop"), node("te", "time_exit")], buy=True)
        self.assertEqual(compiled(raw), compiled(copy.deepcopy(raw)))


# =====================================================================================
class TestPartialClose(unittest.TestCase):
    def rig(self, pct: float = 50.0, **kw: Any) -> Rig:
        params = {"percent": pct}
        params.update(kw.pop("params", {}))
        return Rig(graph([node("pc", "partial_close", **params)], sig_to("pc")), **kw)

    def test_closes_the_share_with_a_reduce_only_order(self) -> None:
        rig = self.rig(25.0)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual(
            [(o.is_reduce_only, o.qty) for o in rig.box.submitted], [(True, Decimal("0.250"))]
        )
        self.assertIn("SELL", rig.box.submitted[0].side.upper())
        self.assertEqual(rig.box.close_all, 0)  # never the close-everything call

    def test_a_short_is_reduced_with_a_buy(self) -> None:
        rig = self.rig(40.0)
        rig.position(-1, "2.000")
        rig.bar()
        self.assertIn("BUY", rig.box.submitted[0].side.upper())
        self.assertEqual(rig.box.submitted[0].qty, Decimal("0.800"))

    def test_the_part_is_rounded_down_to_the_lot_step(self) -> None:
        rig = self.rig(33.3)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual(rig.box.submitted[0].qty, Decimal("0.333"))  # not 0.3330000 / 0.334
        rig2 = self.rig(66.69, inc="0.01", min_qty="0.01")
        rig2.position(1, "1.00")
        rig2.bar()
        self.assertEqual(rig2.box.submitted[0].qty, Decimal("0.66"))

    def test_a_part_below_the_minimum_order_size_closes_nothing(self) -> None:
        rig = self.rig(10.0)
        rig.position(1, "0.003")
        rig.bar()
        self.assertEqual(rig.box.submitted, [])
        self.assertEqual(rig.box.close_all, 0)
        self.assertIn("Partial close skipped", rig.text())
        self.assertIsNone(rig.strategy._exit_reason)

    def test_a_remainder_below_the_minimum_closes_the_whole_position(self) -> None:
        rig = self.rig(60.0, min_qty="0.005")
        rig.position(1, "0.010")  # part 0.006 is fine, what remains (0.004) is below 0.005
        rig.bar()
        self.assertEqual(rig.box.close_all, 1)  # the normal close-all path
        self.assertEqual(rig.box.submitted, [])
        self.assertIn("the whole position", rig.text())
        rig2 = self.rig(60.0, min_qty="0.005")
        rig2.position(1, "0.020")  # part 0.012, remainder 0.008: a real partial close
        rig2.bar()
        self.assertEqual(rig2.box.close_all, 0)
        self.assertEqual(rig2.box.submitted[0].qty, Decimal("0.012"))

    def test_one_hundred_percent_closes_everything(self) -> None:
        rig = self.rig(100.0)
        rig.position(1, "0.7")
        rig.bar()
        self.assertEqual(rig.box.close_all, 1)

    def test_it_is_split_into_chunks_under_the_order_notional_limit(self) -> None:
        rig = self.rig(60.0, max_order_notional=300.0)
        rig.position(1, "1.000", 100.0)
        rig.bar(100.0)
        qtys = [o.qty for o in rig.box.submitted]
        # price 100: a chunk is floor(0.95 * 300 / 100 / 0.001) * 0.001 = 2.85 -> one order of 0.6
        self.assertEqual(sum(qtys), Decimal("0.600"))
        self.assertTrue(all(o.is_reduce_only for o in rig.box.submitted))
        rig2 = self.rig(60.0, max_order_notional=300.0)
        rig2.position(1, "10.000", 100.0)
        rig2.bar(100.0)
        self.assertEqual(sum(o.qty for o in rig2.box.submitted), Decimal("6.000"))
        self.assertTrue(all(o.qty <= Decimal("2.850") for o in rig2.box.submitted))
        self.assertEqual(len(rig2.box.submitted), 3)

    def test_it_fires_once_per_position_by_default(self) -> None:
        rig = self.rig(25.0)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual(len(rig.reduces()), 1)
        rig.applied()
        rig.bar()  # the exit is complete; the signal is still true
        rig.bar()
        self.assertEqual(rig.reduces(), [])
        self.assertAlmostEqual(float(rig.box.positions[0].quantity), 0.75)

    def test_a_new_position_can_be_partially_closed_again(self) -> None:
        rig = self.rig(25.0)
        rig.position(1, "1.000", opened=1)
        rig.bar()
        rig.applied()
        rig.bar()
        self.assertEqual(rig.reduces(), [])
        rig.position(1, "1.000", opened=999)  # another position
        rig.bar()
        self.assertEqual(len(rig.reduces()), 1)

    def test_without_once_per_position_it_closes_a_share_on_every_true_bar(self) -> None:
        rig = self.rig(50.0, params={"once_per_position": False})
        rig.position(1, "1.000")
        for _ in range(3):
            rig.bar()
            rig.applied()
        self.assertAlmostEqual(float(rig.box.positions[0].quantity), 0.125)

    def test_flat_does_nothing(self) -> None:
        rig = self.rig(50.0)
        rig.bar()
        self.assertEqual((rig.box.submitted, rig.box.close_all), ([], 0))

    def test_a_false_signal_does_nothing(self) -> None:
        rig = self.rig(50.0)
        rig.position(1, "1.000")
        rig.bar(signal=False)
        self.assertEqual(rig.box.submitted, [])

    def test_dry_run_logs_instead_of_ordering(self) -> None:
        rig = self.rig(25.0, enable_orders=False)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual((rig.box.submitted, rig.box.close_all), ([], 0))
        self.assertIn("[dry-run] would close position (partial close 25 %)", rig.text())

    def test_an_exit_in_progress_blocks_it_and_close_position_wins_the_bar(self) -> None:
        raw = graph(
            [node("pc", "partial_close", percent=25.0), node("cl", "close_position")],
            sig_to("pc", "cl"),
        )
        rig = Rig(raw)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual(rig.box.close_all, 1)  # close_position ran first
        self.assertEqual(rig.box.submitted, [])  # the partial close saw an exit in progress

    def test_the_percent_can_be_a_variable(self) -> None:
        raw = graph(
            [
                node("v", "variable", name="share", kind="constant", value=20.0),
                node("pc", "partial_close", percent="$share"),
            ],
            sig_to("pc"),
        )
        rig = Rig(raw)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual(rig.box.submitted[0].qty, Decimal("0.200"))

    def test_the_stop_loss_still_works_after_a_partial_close(self) -> None:
        raw = graph(
            [node("pc", "partial_close", percent=50.0), node("sl", "stop_loss", percent=2.0)],
            sig_to("pc"),
        )
        rig = Rig(raw)
        rig.position(1, "1.000", 100.0)
        rig.bar(100.0)
        rig.applied()
        rig.bar(97.0, signal=False, low=97.0)  # a stop-loss exit of the remainder
        self.assertEqual(rig.box.close_all, 1)


# =====================================================================================
class TestReverse(unittest.TestCase):
    def rig(self, *, with_size: float | None = None, **kw: Any) -> Rig:
        edges = sig_to("rv")
        if with_size is not None:
            edges.append(edge("size", "size", "rv", "size"))
        raw = graph(
            [node("rv", "reverse_position"), *kw.pop("extra", [])],
            edges + kw.pop("edges", []),
            size_qty=with_size or 1.0,
            buy=kw.pop("buy", False),
        )
        return Rig(raw, **kw)

    def test_flat_does_nothing_and_says_so_once(self) -> None:
        rig = self.rig()
        rig.bar()
        rig.bar()
        self.assertEqual((rig.box.submitted, rig.box.close_all), ([], 0))
        self.assertEqual(rig.strategy.skip_stats["reverse_flat"]["count"], 2)
        self.assertEqual(len([m for m in rig.box.infos if "reverse_flat" in m]), 1)  # an INFO, once
        self.assertEqual(rig.box.warns, [])

    def test_a_long_becomes_a_short_of_the_same_quantity_without_a_size_block(self) -> None:
        rig = self.rig()
        rig.position(1, "0.750")
        rig.bar()
        self.assertEqual(rig.box.close_all, 1)  # the opposite position is closed first
        self.assertEqual(
            [(o.side, o.qty, o.is_reduce_only) for o in rig.box.submitted],
            [(rig.box.submitted[0].side, Decimal("0.750"), False)],
        )
        self.assertIn("SELL", rig.box.submitted[0].side.upper())

    def test_a_short_becomes_a_long(self) -> None:
        rig = self.rig()
        rig.position(-1, "0.200")
        rig.bar()
        self.assertIn("BUY", rig.box.submitted[0].side.upper())
        self.assertEqual(rig.box.submitted[0].qty, Decimal("0.200"))

    def test_a_connected_size_block_sets_the_new_size(self) -> None:
        rig = self.rig(with_size=0.4)
        rig.position(1, "3.000")
        rig.bar()
        self.assertEqual(rig.box.submitted[0].qty, Decimal("0.400"))
        self.assertEqual(rig.box.close_all, 1)

    def test_it_never_adds_to_a_position_in_the_new_direction(self) -> None:
        rig = self.rig(buy=True)
        rig.position(1, "1.000")
        rig.bar()  # buy (allow_add false: nothing), reverse flips
        self.assertEqual(len(rig.entries()), 1)
        self.assertIn("SELL", rig.entries()[0].side.upper())

    def test_one_entry_per_bar_the_smaller_node_id_wins(self) -> None:
        # two actions on a short position: Market buy "a" (smaller id) closes the short and buys,
        # the reverse on the same bar finds the entry already made
        raw = graph(
            [node("rv", "reverse_position")],
            sig_to("rv"),
            buy=True,
        )
        raw["nodes"] = [dict(n, id="a_buy") if n["id"] == "buy" else n for n in raw["nodes"]]
        for e in raw["edges"]:
            if e["target"] == "buy":
                e["target"] = "a_buy"
        rig = Rig(raw)
        rig.position(-1, "1.000")
        rig.bar()
        self.assertEqual(len(rig.entries()), 1)
        self.assertIn("BUY", rig.entries()[0].side.upper())

    def test_close_position_runs_first_and_no_entry_follows(self) -> None:
        raw = graph(
            [node("rv", "reverse_position"), node("cl", "close_position")], sig_to("rv", "cl")
        )
        rig = Rig(raw)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual(rig.box.close_all, 1)
        self.assertEqual(rig.entries(), [])

    def test_cooldown_and_the_position_cap_apply(self) -> None:
        rig = self.rig(extra=[node("cd", "cooldown", bars=3)])
        rig.position(1, "1.000")
        rig.strategy._cooldown_left = 2
        rig.bar()
        self.assertEqual(rig.box.submitted, [])
        rig2 = self.rig(max_position_qty=0.3)
        rig2.position(1, "1.000")
        rig2.bar()
        self.assertEqual(rig2.box.submitted[0].qty, Decimal("0.300"))  # cut to the cap

    def test_dry_run_logs_instead_of_ordering(self) -> None:
        rig = self.rig(enable_orders=False)
        rig.position(1, "1.000")
        rig.bar()
        self.assertEqual((rig.box.submitted, rig.box.close_all), ([], 0))
        self.assertIn("[dry-run] would SELL 1.000", rig.text().replace("OrderSide.", ""))

    def test_the_entry_guards_stop_the_new_leg_of_a_reverse(self) -> None:
        rig = self.rig(extra=[node("mt", "max_trades_per_day", max_trades=1)])
        rig.position(1, "1.000")
        rig.strategy._dl = (rig.box.now // DAY, 1, 0.0, None)
        rig.bar()
        self.assertEqual((rig.box.submitted, rig.box.close_all), ([], 1))  # closes, opens nothing
        self.assertIn("max_trades_per_day", rig.strategy.skip_stats)

    def test_a_reverse_in_the_middle_of_an_exit_waits(self) -> None:
        rig = self.rig()
        rig.position(1, "1.000")
        rig.strategy._exit_reason = "stop loss"
        rig.bar()
        self.assertEqual(rig.entries(), [])


# =====================================================================================
class TestCancel(unittest.TestCase):
    def rig(self, **kw: Any) -> Rig:
        extra = [node("cx", "cancel_orders")] + kw.pop("extra", [])
        return Rig(graph(extra, sig_to("cx"), buy=kw.pop("buy", False)), **kw)

    def test_it_cancels_entry_orders_and_never_a_reduce_only_one(self) -> None:
        rig = self.rig()
        rig.box.orders = [
            Order("ENTRY-1", "BUY", Decimal(1), kind="limit"),
            Order("EXIT-1", "SELL", Decimal(1), reduce_only=True, kind="stop"),
            Order("ENTRY-2", "SELL", Decimal(2), kind="stop"),
            Order("DONE", "BUY", Decimal(1), closed=True),
            Order("GONE", "BUY", Decimal(1), pending_cancel=True),
        ]
        rig.bar()
        self.assertEqual(rig.box.cancelled, ["ENTRY-1", "ENTRY-2"])
        self.assertIn("Cancelling 2 open order(s)", rig.text())

    def test_the_level_exits_of_a_backtest_are_not_touched(self) -> None:
        rig = self.rig(extra=[node("sl", "stop_loss", percent=2.0)], level_exits=True)
        level = Order("LV-1", "SELL", Decimal(1), reduce_only=True, kind="stop")
        # even a (hypothetical) non reduce-only order that the level machinery owns stays
        owned = Order("LV-2", "SELL", Decimal(1), kind="stop")
        rig.strategy._lv = {"LV-1": (None, level, "stop loss"), "LV-2": (None, owned, "x")}
        rig.box.orders = [level, owned, Order("ENTRY-1", "BUY", Decimal(1), kind="limit")]
        rig.bar()
        self.assertEqual(rig.box.cancelled, ["ENTRY-1"])

    def test_reduce_only_exit_chunks_in_flight_stay(self) -> None:
        rig = self.rig()
        rig.position(1, "3.000")
        rig.box.orders = [Order(f"CH-{i}", "SELL", Decimal(1), reduce_only=True) for i in range(3)]
        rig.bar()
        self.assertEqual(rig.box.cancelled, [])

    def test_nothing_resting_means_no_action_and_no_noise(self) -> None:
        rig = self.rig()
        rig.bar()
        rig.bar()
        self.assertEqual((rig.box.cancelled, rig.box.infos, rig.box.warns), ([], [], []))

    def test_a_false_signal_cancels_nothing(self) -> None:
        rig = self.rig()
        rig.box.orders = [Order("E", "BUY", Decimal(1), kind="limit")]
        rig.bar(signal=False)
        self.assertEqual(rig.box.cancelled, [])

    def test_dry_run_logs_only(self) -> None:
        rig = self.rig(enable_orders=False)
        rig.box.orders = [Order("E", "BUY", Decimal(1), kind="limit")]
        rig.bar()
        self.assertEqual(rig.box.cancelled, [])
        self.assertIn("[dry-run] would cancel 1 open order(s)", rig.text())

    def test_it_does_not_block_the_entries_of_the_same_bar(self) -> None:
        rig = self.rig(buy=True)
        rig.box.orders = [Order("E", "BUY", Decimal(1), kind="limit")]
        rig.bar()
        self.assertEqual(rig.box.cancelled, ["E"])
        self.assertEqual(len(rig.entries()), 1)

    def test_only_this_strategys_instrument_is_asked_for(self) -> None:
        # the helper reads the cache with this strategy's id and instrument (the fake ignores them,
        # the call shape is what matters)
        code = compiled(graph([node("cx", "cancel_orders")], sig_to("cx")))
        self.assertIn("def _live_orders", code)
        self.assertIn("strategy_id=self.strategy_id", code)


# =====================================================================================
class TestRiskSize(unittest.TestCase):
    def build(
        self,
        *,
        risk: float = 1.0,
        stop_pct: float | None = None,
        sl: float | None = None,
        stop_series: str | None = None,
        extra: list[dict] | None = None,
        **kw: Any,
    ) -> Rig:
        rs_params: dict[str, Any] = {"risk_percent": risk}
        if stop_pct is not None:
            rs_params["stop_pct"] = stop_pct
        nodes = [
            node("src", "bars", instrument_id=INST, interval="1-MINUTE"),
            node("sig", "calculus", expr="volume > 0"),
            node("rs", "risk_percent_size", **rs_params),
            node("buy", "market_buy", allow_add=True),
            *(extra or []),
        ]
        edges = [edge("sig", "out", "buy", "when"), edge("rs", "size", "buy", "size")]
        if sl is not None:
            nodes.append(node("sl", "stop_loss", percent=sl))
        if stop_series is not None:
            nodes.append(node("st", "calculus", expr=stop_series))
            edges.append(edge("st", "value", "rs", "stop_pct"))
        return Rig({"schema_version": 1, "name": "r", "nodes": nodes, "edges": edges}, **kw)

    def test_the_formula(self) -> None:
        # equity 10000, risk 1 % = 100 at risk; price 100, stop 2 % = 2 per coin: 50 coins
        rig = self.build(stop_pct=2.0, leverage=10.0)
        rig.bar(100.0)
        self.assertEqual(rig.entries()[0].qty, Decimal("50.000"))

    def test_leverage_is_the_ceiling_not_a_multiplier(self) -> None:
        # a 0.5 % stop would need 200 coins = 20000 of notional; 1x leverage allows 10000 / 100 = 100
        rig = self.build(stop_pct=0.5, leverage=1.0)
        rig.bar(100.0)
        self.assertEqual(rig.entries()[0].qty, Decimal("100.000"))
        rig10 = self.build(stop_pct=0.5, leverage=10.0)
        rig10.bar(100.0)
        self.assertEqual(
            rig10.entries()[0].qty, Decimal("200.000")
        )  # not multiplied: 200, not 2000
        rig3 = self.build(stop_pct=0.5, leverage=1.5)
        rig3.bar(100.0)
        self.assertEqual(rig3.entries()[0].qty, Decimal("150.000"))

    def test_the_lot_step_rounds_down(self) -> None:
        rig = self.build(stop_pct=2.0, risk=0.0123456, leverage=10.0)
        rig.bar(81234.5)  # 10000 * 0.000123456 / (81234.5 * 0.02) = 0.000759...
        self.assertEqual(rig.entries(), [])  # below the 0.001 minimum
        rig = self.build(stop_pct=1.0, risk=1.0, leverage=100.0)
        rig.bar(3000.0)  # 100 / 30 = 3.3333... -> 3.333
        self.assertEqual(rig.entries()[0].qty, Decimal("3.333"))

    def test_the_minimum_order_size_skips_the_entry_with_a_message(self) -> None:
        rig = self.build(stop_pct=2.0, risk=0.01)
        rig.bar(60_000.0)  # 1 / (60000 * 0.02) = 0.00083 BTC
        self.assertEqual(rig.entries(), [])
        stats = rig.strategy.skip_stats["risk_size_too_small"]
        self.assertIn("risk 0.01% of equity with a 2% stop", stats["detail"])
        self.assertIn("min order 0.001", stats["detail"])

    def test_the_position_cap_and_the_notional_limit_still_apply(self) -> None:
        rig = self.build(stop_pct=2.0, leverage=10.0, max_position_qty=20.0)
        rig.bar(100.0)
        self.assertEqual(rig.entries()[0].qty, Decimal("20.000"))
        rig2 = self.build(stop_pct=2.0, leverage=10.0, max_order_notional=1000.0)
        rig2.bar(100.0)
        self.assertEqual(rig2.entries()[0].qty, Decimal("9.700"))  # 97 % of the notional limit

    def test_stop_sources_input_beats_param_beats_the_stop_loss_block(self) -> None:
        # stop loss 4 % -> 25 coins; own stop 2 % -> 50; the connected series 1 % -> 100
        sl_only = self.build(sl=4.0, leverage=10.0)
        sl_only.bar(100.0)
        self.assertEqual(sl_only.entries()[0].qty, Decimal("25.000"))
        param = self.build(sl=4.0, stop_pct=2.0, leverage=10.0)
        param.bar(100.0)
        self.assertEqual(param.entries()[0].qty, Decimal("50.000"))
        series = self.build(sl=4.0, stop_pct=2.0, stop_series="1.0", leverage=10.0)
        series.bar(100.0)
        self.assertEqual(series.entries()[0].qty, Decimal("100.000"))

    def test_the_stop_loss_block_percent_can_be_a_variable(self) -> None:
        # replace the stop loss by a $variable one
        rig2 = Rig(
            {
                "schema_version": 1,
                "name": "r",
                "nodes": [
                    node("src", "bars", instrument_id=INST, interval="1-MINUTE"),
                    node("sig", "calculus", expr="volume > 0"),
                    node("rs", "risk_percent_size", risk_percent=1.0),
                    node("buy", "market_buy"),
                    node("sl", "stop_loss", percent="$s"),
                    node("v", "variable", name="s", kind="constant", value=4.0),
                ],
                "edges": [edge("sig", "out", "buy", "when"), edge("rs", "size", "buy", "size")],
            },
            leverage=10.0,
        )
        rig2.bar(100.0)
        self.assertEqual(rig2.entries()[0].qty, Decimal("25.000"))

    def test_a_dynamic_stop_is_read_every_bar(self) -> None:
        rig = self.build(
            stop_series="close / 100.0", leverage=100.0
        )  # 1 % at price 100, 2 % at 200
        rig.bar(100.0)
        rig.bar(200.0)
        self.assertEqual([o.qty for o in rig.entries()], [Decimal("100.000"), Decimal("25.000")])

    def test_a_stop_of_zero_or_below_skips_the_entry_with_a_log_line(self) -> None:
        for expr in ("0.0", "0.0 - 1.0"):
            rig = self.build(stop_series=expr)
            rig.bar(100.0)
            self.assertEqual(rig.entries(), [])
            self.assertIn("risk_stop_invalid", rig.strategy.skip_stats)
            self.assertIn("Entry skipped [risk_stop_invalid]", rig.text())

    def test_no_value_for_the_stop_skips_the_entry(self) -> None:
        rig = self.build(stop_series="1.0 / 0.0")  # division by zero: no value this bar
        rig.bar(100.0)
        self.assertEqual(rig.entries(), [])
        self.assertIn("risk_stop_invalid", rig.strategy.skip_stats)

    def test_a_stop_variable_of_zero_falls_back_to_the_stop_loss_block(self) -> None:
        raw = {
            "schema_version": 1,
            "name": "r",
            "nodes": [
                node("src", "bars", instrument_id=INST, interval="1-MINUTE"),
                node("sig", "calculus", expr="volume > 0"),
                node("v", "variable", name="sp", kind="input", value=0.0, min=0.0, max=10.0),
                node("rs", "risk_percent_size", risk_percent=1.0, stop_pct="$sp"),
                node("buy", "market_buy"),
                node("sl", "stop_loss", percent=4.0),
            ],
            "edges": [edge("sig", "out", "buy", "when"), edge("rs", "size", "buy", "size")],
        }
        rig = Rig(raw, leverage=10.0)
        rig.bar(100.0)
        self.assertEqual(rig.entries()[0].qty, Decimal("25.000"))
        rig2 = Rig(raw, leverage=10.0, inputs={"sp": 2.0})
        rig2.bar(100.0)
        self.assertEqual(rig2.entries()[0].qty, Decimal("50.000"))

    def test_no_equity_skips_the_entry(self) -> None:
        for equity in (None, 0.0, -5.0):
            rig = self.build(stop_pct=2.0, equity=equity)
            rig.bar(100.0)
            self.assertEqual(rig.entries(), [], equity)
            self.assertIn("risk_no_equity", rig.strategy.skip_stats)

    def test_the_skip_is_logged_once_an_hour_not_every_bar(self) -> None:
        rig = self.build(stop_series="0.0")
        for _ in range(5):
            rig.bar(100.0)
        self.assertEqual(rig.strategy.skip_stats["risk_stop_invalid"]["count"], 5)
        self.assertEqual(len([w for w in rig.box.warns if "risk_stop_invalid" in w]), 1)

    def test_it_feeds_enter_and_reverse_too(self) -> None:
        raw = graph(
            [
                node("rs", "risk_percent_size", stop_pct=2.0),
                node("rv", "reverse_position"),
            ],
            [*sig_to("rv"), edge("rs", "size", "rv", "size")],
        )
        rig = Rig(raw, leverage=10.0)
        rig.position(1, "1.000")
        rig.bar(100.0)
        self.assertEqual(rig.entries()[0].qty, Decimal("50.000"))

    def test_position_size_graphs_are_unaffected(self) -> None:
        code = compiled(graph(buy=True))
        self.assertNotIn("_risk_size", code)
        self.assertNotIn("risk_percent", code)


# =====================================================================================
class TestBreakEven(unittest.TestCase):
    def rig(
        self,
        trigger: float = 1.0,
        offset: float = 0.1,
        *,
        sl: float | None = None,
        tp: float | None = None,
        trail: dict | None = None,
        **kw: Any,
    ) -> Rig:
        extra = [node("be", "break_even_stop", trigger_pct=trigger, offset_pct=offset)]
        if sl is not None:
            extra.append(node("sl", "stop_loss", percent=sl))
        if tp is not None:
            extra.append(node("tp", "take_profit", percent=tp))
        if trail is not None:
            extra.append(node("tr", "armed_trailing_exit", **trail))
        return Rig(graph(extra, [], buy=True), **kw)

    def feed(self, rig: Rig, side: int = 1, entry: float = 100.0) -> None:
        rig.position(side, "1", entry)
        rig.start_feed(entry)
        rig.tick()

    def test_arms_at_the_trigger_and_exits_at_the_level_on_the_mark_price(self) -> None:
        rig = self.rig(1.0, 0.1)
        self.feed(rig)
        for px in (100.5, 100.9):  # below the trigger: not armed
            rig.mark(px)
            rig.tick()
        self.assertFalse(rig.strategy.be_armed)
        rig.mark(101.0)  # +1 %: armed, the stop sits at 100.1
        rig.tick()
        self.assertTrue(rig.strategy.be_armed)
        self.assertAlmostEqual(rig.strategy.be_level, 100.1)
        self.assertIn("Break-even stop ARMED (mark) at 101.0", rig.text())
        self.assertEqual(rig.box.close_all + len(rig.box.submitted), 0)
        rig.mark(100.2)  # still above the stop
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, None)
        rig.mark(100.1)  # the level itself
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, "break-even stop (mark 1 s)")
        self.assertEqual(rig.box.close_all, 1)

    def test_a_short_mirrors_it(self) -> None:
        rig = self.rig(2.0, 0.5)
        self.feed(rig, side=-1)
        rig.mark(98.0)  # +2 % for a short
        rig.tick()
        self.assertTrue(rig.strategy.be_armed)
        self.assertAlmostEqual(rig.strategy.be_level, 99.5)  # entry - 0.5 %
        rig.mark(99.4)
        rig.tick()
        self.assertIsNone(rig.strategy._exit_reason)
        rig.mark(99.5)
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, "break-even stop (mark 1 s)")

    def test_zero_offset_exits_at_the_entry_price(self) -> None:
        rig = self.rig(1.0, 0.0)
        self.feed(rig)
        rig.mark(101.5)
        rig.tick()
        self.assertAlmostEqual(rig.strategy.be_level, 100.0)
        rig.mark(100.0)
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, "break-even stop (mark 1 s)")

    def test_arming_and_the_stop_are_not_tested_on_the_same_tick(self) -> None:
        rig = self.rig(1.0, 0.0)
        self.feed(rig)
        rig.mark(101.0)
        rig.tick()
        self.assertTrue(rig.strategy.be_armed)
        self.assertIsNone(rig.strategy._exit_reason)

    def test_the_stop_loss_alone_before_it_is_armed(self) -> None:
        rig = self.rig(1.0, 0.1, sl=2.0)
        self.feed(rig)
        rig.mark(97.9)
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, "stop loss (mark 1 s)")

    def test_the_level_closest_to_the_price_wins_over_the_stop_loss(self) -> None:
        # armed (stop at 100.1), then price jumps through both levels (98 and 100.1): the
        # break-even level is the one price crossed first
        rig = self.rig(1.0, 0.1, sl=2.0)
        self.feed(rig)
        rig.mark(101.0)
        rig.tick()
        rig.mark(97.0)
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, "break-even stop (mark 1 s)")

    def test_a_tie_goes_to_the_stop_loss(self) -> None:
        # a negative-free tie: trigger 1 %, offset 0 -> level 100.0; stop loss would be at 100.0
        # only for 0 %, so use the bar path where both can be hit at once and compare levels
        rig = self.rig(1.0, 0.0, sl=1.0, runtime_id="BTCUSDT-SPOT.BYBIT")
        rig.position(1, "1", 100.0)
        rig.bar(101.0, signal=False, high=101.0, low=100.5)  # armed on the close (level 100.0)
        self.assertTrue(rig.strategy.be_armed)
        rig.bar(99.5, signal=False, high=100.6, low=98.9)  # both 100.0 (BE) and 99.0 (SL) are hit
        self.assertEqual(rig.strategy._exit_reason, "break-even stop")  # BE is closer (higher)
        rig2 = self.rig(1.0, 0.0, sl=1.0, runtime_id="BTCUSDT-SPOT.BYBIT")
        # offset 0 vs a stop loss exactly at the same level cannot be built (SL is below entry), so
        # the tie rule is checked on the template: `sl_lv >= be` for a long
        self.assertIn("sl_lv >= be if is_long else sl_lv <= be", rig2.code)

    def test_a_take_profit_loses_to_the_stop_on_the_same_bar(self) -> None:
        rig = self.rig(1.0, 0.0, tp=5.0, runtime_id="BTCUSDT-SPOT.BYBIT")
        rig.position(1, "1", 100.0)
        rig.bar(101.0, signal=False, high=101.0, low=100.5)  # armed, level 100.0
        rig.bar(103.0, signal=False, high=106.0, low=99.0)  # the target and the stop are both hit
        self.assertEqual(rig.strategy._exit_reason, "break-even stop")

    def test_with_a_trailing_exit_the_level_closest_to_the_price_wins(self) -> None:
        trail = {
            "arm_kind": "profit_pct",
            "arm_profit_pct": 1.0,
            "trail_kind": "absolute",
            "trail_absolute": 2.0,
        }
        # the trail follows the best price (105 -> level 103), break-even rests at 100.1
        rig = self.rig(1.0, 0.1, trail=trail)
        self.feed(rig)
        for px in (101.0, 103.0, 105.0, 104.0):
            rig.mark(px)
            rig.tick()
        self.assertTrue(rig.strategy.trail_armed and rig.strategy.be_armed)
        rig.mark(99.0)  # through both: the trail (103) is closer than break-even (100.1)
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, "trailing stop (mark 1 s)")
        # break-even closer than the trail: arm both on the first tick (trail level 99), then drop
        rig2 = self.rig(1.0, 0.1, trail=trail)
        self.feed(rig2)
        rig2.mark(101.0)
        rig2.tick()
        self.assertAlmostEqual(rig2.strategy.trail_level, 99.0)
        rig2.mark(100.05)  # below break-even (100.1), above the trail (99)
        rig2.tick()
        self.assertEqual(rig2.strategy._exit_reason, "break-even stop (mark 1 s)")

    def test_a_break_even_hit_makes_a_partial_trailing_exit_a_full_one(self) -> None:
        trail = {
            "arm_kind": "profit_pct",
            "arm_profit_pct": 1.0,
            "trail_kind": "absolute",
            "trail_absolute": 0.5,
            "exit_percent": 50.0,
        }
        rig = self.rig(1.0, 0.1, trail=trail)
        self.feed(rig)
        for px in (101.0, 104.0):
            rig.mark(px)
            rig.tick()
        rig.mark(99.0)  # trail (103.5) and break-even both hit; the trail is closer
        rig.tick()
        self.assertEqual(rig.strategy._exit_reason, "trailing stop (mark 1 s)")
        self.assertIsNone(rig.strategy._exit_keep)  # the whole position, not half

    def test_the_bar_close_check_arms_on_the_close_and_tests_from_the_next_bar(self) -> None:
        rig = self.rig(1.0, 0.1, runtime_id="BTCUSDT-SPOT.BYBIT")  # no mark price on spot
        rig.position(1, "1", 100.0)
        rig.bar(100.5, signal=False, high=101.5, low=100.0)  # touched +1.5 % but closed at +0.5 %
        self.assertFalse(rig.strategy.be_armed)
        rig.bar(101.2, signal=False, high=101.3, low=99.0)  # closes at +1.2 %: armed, no stop test
        self.assertTrue(rig.strategy.be_armed)
        self.assertIsNone(rig.strategy._exit_reason)
        rig.bar(100.6, signal=False, high=101.0, low=100.2)  # low above the level 100.1
        self.assertIsNone(rig.strategy._exit_reason)
        rig.bar(100.3, signal=False, high=100.8, low=100.0)  # low 100.0 <= 100.1
        self.assertEqual(rig.strategy._exit_reason, "break-even stop")

    def test_a_new_position_starts_disarmed(self) -> None:
        rig = self.rig(1.0, 0.1)
        self.feed(rig)
        rig.mark(101.0)
        rig.tick()
        self.assertTrue(rig.strategy.be_armed)
        rig.flat()
        rig.strategy._exit_reason = None
        rig.position(1, "1", 100.0, opened=rig.box.now + 5)  # another position
        rig.mark(100.5)
        rig.tick()
        self.assertFalse(rig.strategy.be_armed)
        self.assertIsNone(rig.strategy._exit_reason)

    def test_a_restart_starts_disarmed_and_warns_on_adoption(self) -> None:
        rig = self.rig(1.0, 0.1)
        self.assertFalse(rig.strategy.be_armed)
        self.assertIsNone(rig.strategy.be_level)
        self.assertIn("Break-even stop: state is not persisted", rig.code)

    def test_a_fresh_object_with_an_adopted_profitable_position_arms_on_the_first_price(
        self,
    ) -> None:
        rig = self.rig(1.0, 0.1)
        self.feed(rig)
        rig.mark(102.0)
        rig.tick()
        self.assertTrue(rig.strategy.be_armed)
        self.assertAlmostEqual(rig.strategy.be_level, 100.1)

    def test_dry_run_logs_the_decision_once(self) -> None:
        rig = self.rig(1.0, 0.1, enable_orders=False)
        self.feed(rig)
        rig.mark(101.0)
        rig.tick()
        for _ in range(3):
            rig.mark(100.0)
            rig.tick()
        self.assertEqual(rig.box.close_all + len(rig.box.submitted), 0)
        self.assertEqual(
            len([m for m in rig.box.infos if "[dry-run] (mark) break-even stop" in m]), 1
        )

    def test_the_level_orders_of_a_backtest(self) -> None:
        rig = self.rig(1.0, 0.1, sl=2.0, level_exits=True)
        pos = rig.position(1, "1", 100.0)
        inst = rig.box.instrument
        wanted = rig.strategy._lv_wanted(pos, inst)
        self.assertEqual([w[0] for w in wanted], ["stop loss"])  # not armed: only the stop loss
        rig.bar(101.5, signal=False, high=101.6, low=100.5)  # bar close at +1.5 %: armed
        wanted = rig.strategy._lv_wanted(pos, inst)
        self.assertEqual([w[0] for w in wanted], ["stop loss", "break-even stop"])
        kind, trigger, qty = wanted[1]
        self.assertEqual((trigger, qty), (Decimal("100.1"), Decimal("1")))
        short = rig.position(-1, "2", 100.0, opened=rig.box.now + 7)
        rig.bar(98.0, signal=False, high=99.5, low=97.9)
        self.assertEqual(
            [w[:2] for w in rig.strategy._lv_wanted(short, inst)][1],
            ("break-even stop", Decimal("99.9")),
        )

    def test_a_stale_arming_never_leaks_into_the_level_of_another_position(self) -> None:
        rig = self.rig(1.0, 0.1, level_exits=True)
        pos = rig.position(1, "1", 100.0)
        rig.bar(102.0, signal=False, high=102.0, low=101.0)
        self.assertTrue(rig.strategy.be_armed)
        other = rig.position(1, "1", 100.0, opened=rig.box.now + 9)
        self.assertEqual([w[0] for w in rig.strategy._lv_wanted(other, rig.box.instrument)], [])
        del pos

    def test_other_exits_still_work_without_a_break_even_stop(self) -> None:
        code = compiled(graph([node("sl", "stop_loss", percent=2.0)], buy=True))
        self.assertNotIn("_be_step", code)
        self.assertNotIn("break-even", code)


# =====================================================================================
class TestTimeExit(unittest.TestCase):
    def rig(self, bars: int = 3, **kw: Any) -> Rig:
        return Rig(graph([node("te", "time_exit", bars=bars)], buy=True), **kw)

    def run_bars(self, rig: Rig, n: int) -> list[int]:
        """
        Process `n` bars without a signal; returns the 1-based numbers of the bars after which an
        exit was in progress.
        """
        hit = []
        for k in range(1, n + 1):
            rig.bar(100.0, signal=False)
            if rig.strategy._exit_reason is not None:
                hit.append(k)
                break
        return hit

    def test_exits_at_the_close_of_the_nth_bar_after_the_entry_bar(self) -> None:
        rig = self.rig(3)
        rig.box.now = D0 + 600 * SEC  # the entry bar closed at this instant
        rig.position(1, "1", opened=rig.box.now)
        self.assertEqual(self.run_bars(rig, 6), [3])  # bars 1 and 2 are younger than 3 bars
        self.assertEqual(rig.box.close_all, 1)

    def test_one_bar(self) -> None:
        rig = self.rig(1)
        rig.position(1, "1", opened=rig.box.now)
        self.assertEqual(self.run_bars(rig, 3), [1])

    def test_the_fill_latency_does_not_change_the_count(self) -> None:
        for latency in (0, 1, 250_000_000, 9 * SEC, 59 * SEC):
            rig = self.rig(4)
            rig.position(1, "1", opened=rig.box.now + latency)
            self.assertEqual(self.run_bars(rig, 6), [4], latency)

    def test_it_works_from_the_positions_opening_time_so_a_restart_needs_no_state(self) -> None:
        rig = self.rig(10)
        t0 = rig.box.now
        rig.position(1, "1", opened=t0)
        self.run_bars(rig, 6)  # six bars pass, the strategy is then "restarted"
        fresh = self.rig(10, now=rig.box.now)
        fresh.box.positions = rig.box.positions  # the cache gives the same position back
        self.assertEqual(self.run_bars(fresh, 6), [4])  # 6 + 4 = 10 bars after the entry
        # and a restart long after the limit exits at the first bar
        late = self.rig(10, now=t0 + 500 * MIN)
        late.box.positions = rig.box.positions
        self.assertEqual(self.run_bars(late, 2), [1])

    def test_adds_and_partial_closes_do_not_restart_the_count(self) -> None:
        rig = self.rig(4)
        pos = rig.position(1, "1", opened=rig.box.now)
        rig.bar(100.0, signal=False)
        pos.signed_qty, pos.quantity = Decimal(2), Q(2)  # an add: the same position, same open time
        rig.bar(100.0, signal=False)
        pos.signed_qty, pos.quantity = Decimal(1), Q(1)  # a partial close
        rig.bar(100.0, signal=False)
        self.assertIsNone(rig.strategy._exit_reason)
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.strategy._exit_reason, "time exit (4 bars)")

    def test_a_reversal_is_a_new_position_with_its_own_count(self) -> None:
        rig = self.rig(2)
        rig.position(1, "1", opened=rig.box.now)
        rig.bar(100.0, signal=False)
        rig.position(-1, "1", opened=rig.box.now)  # flipped on this bar
        rig.bar(100.0, signal=False)
        self.assertIsNone(rig.strategy._exit_reason)
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.strategy._exit_reason, "time exit (2 bars)")

    def test_flat_never_exits(self) -> None:
        rig = self.rig(1)
        self.assertEqual(self.run_bars(rig, 3), [])

    def test_the_bar_of_a_longer_interval(self) -> None:
        raw = graph([node("te", "time_exit", bars=2)], buy=True, interval="5-MINUTE")
        rig = Rig(raw)
        rig.position(1, "1", opened=rig.box.now)
        rig.bar(100.0, signal=False, step=5 * MIN)
        self.assertIsNone(rig.strategy._exit_reason)
        rig.bar(100.0, signal=False, step=5 * MIN)
        self.assertEqual(rig.strategy._exit_reason, "time exit (2 bars)")

    def test_the_stops_of_the_same_bar_come_first(self) -> None:
        raw = graph(
            [node("te", "time_exit", bars=1), node("sl", "stop_loss", percent=1.0)], buy=True
        )
        rig = Rig(raw, runtime_id="BTCUSDT-SPOT.BYBIT")
        rig.position(1, "1", 100.0, opened=rig.box.now)
        rig.bar(98.0, signal=False, high=100.0, low=97.0)
        self.assertEqual(rig.strategy._exit_reason, "stop loss")

    def test_an_exit_bar_takes_no_entry(self) -> None:
        raw = graph([node("te", "time_exit", bars=1)], buy=True)
        rig = Rig(raw)
        rig.position(1, "1", opened=rig.box.now)
        rig.bar(100.0, signal=True)
        self.assertEqual(rig.entries(), [])
        self.assertEqual(rig.strategy._exit_reason, "time exit (1 bars)")

    def test_dry_run_reports_once_per_position(self) -> None:
        rig = self.rig(1, enable_orders=False)
        rig.position(1, "1", opened=rig.box.now)
        for _ in range(4):
            rig.bar(100.0, signal=False)
        self.assertEqual(len([m for m in rig.box.infos if m.startswith("Time exit")]), 1)
        self.assertEqual(
            len([m for m in rig.box.infos if "[dry-run] would close position" in m]), 1
        )
        self.assertEqual(rig.box.close_all, 0)

    def test_the_count_is_in_the_message_and_a_variable_works(self) -> None:
        raw = graph(
            [
                node(
                    "v",
                    "variable",
                    name="n",
                    kind="input",
                    value=2.0,
                    min=1.0,
                    max=50.0,
                    integer=True,
                ),
                node("te", "time_exit", bars="$n"),
            ],
            buy=True,
        )
        rig = Rig(raw)
        rig.position(1, "1", opened=rig.box.now)
        self.assertEqual(self.run_bars(rig, 4), [2])
        rig5 = Rig(raw, inputs={"n": 3.0})
        rig5.position(1, "1", opened=rig5.box.now)
        self.assertEqual(self.run_bars(rig5, 4), [3])

    def test_warm_up_bars_never_exit(self) -> None:
        rig = self.rig(1)
        rig.position(1, "1", opened=rig.box.now)
        rig.bar(100.0, signal=False, trade=False)
        self.assertIsNone(rig.strategy._exit_reason)


# =====================================================================================
def ev(pid: str, pnl: float | None, code: str = "USDT") -> Any:
    return SimpleNamespace(position_id=pid, realized_pnl=None if pnl is None else Money(pnl, code))


class TestDayGuards(unittest.TestCase):
    def rig(self, *guards: dict, buy: dict | None = None, **kw: Any) -> Rig:
        raw = graph(list(guards), [], buy={"allow_add": True, **(buy or {})})
        return Rig(raw, **kw)

    def entries_today(self, rig: Rig) -> int:
        return rig.strategy._dl[1]

    # ---- max trades per day ----------------------------------------------------------------
    def test_entries_stop_at_the_limit_and_resume_the_next_day(self) -> None:
        rig = self.rig(node("mt", "max_trades_per_day", max_trades=2), now=D0 + 10 * MIN)
        for _ in range(4):
            rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 2)
        self.assertEqual(rig.strategy.skip_stats["max_trades_per_day"]["count"], 2)
        self.assertIn("2 entries made today, the limit is 2", rig.text())
        rig.box.now = D0 + DAY - MIN  # the last bar of the day: still blocked
        rig.bar(100.0, step=0)
        self.assertEqual(len(rig.entries()), 2)

    def test_the_new_day_starts_at_midnight_exactly(self) -> None:
        rig = self.rig(node("mt", "max_trades_per_day", max_trades=1), now=D0 + DAY - 2 * MIN)
        rig.bar(100.0)  # day D0, entry 1
        rig.bar(100.0)  # now = D0 + DAY - 0: midnight, the bar closing at 00:00:00 is the new day
        self.assertEqual(rig.box.now, D0 + DAY)
        self.assertEqual(len(rig.entries()), 2)
        rig.bar(100.0)  # still the new day: blocked
        self.assertEqual(len(rig.entries()), 2)

    def test_the_last_nanosecond_of_a_day_belongs_to_that_day(self) -> None:
        rig = self.rig(node("mt", "max_trades_per_day", max_trades=1), now=D0 + DAY - 1 - MIN)
        rig.bar(100.0, step=MIN)  # at D0 + DAY - 1 ns
        self.assertEqual(rig.box.now, D0 + DAY - 1)
        self.assertEqual(rig.strategy._dl[0], D0 // DAY)
        rig.bar(100.0, step=1)  # exactly midnight
        self.assertEqual(rig.strategy._dl[0], D0 // DAY + 1)
        self.assertEqual(len(rig.entries()), 2)

    def test_dry_run_entries_count_too(self) -> None:
        rig = self.rig(node("mt", "max_trades_per_day", max_trades=2), enable_orders=False)
        for _ in range(4):
            rig.bar(100.0)
        self.assertEqual(self.entries_today(rig), 2)
        self.assertEqual(len([m for m in rig.box.infos if "[dry-run] would" in m]), 2)

    def test_a_skipped_entry_is_not_a_trade(self) -> None:
        rig = self.rig(node("mt", "max_trades_per_day", max_trades=2), equity=10_000.0)
        rig.box.instrument = instrument(min_qty="5")  # every order is below the minimum size
        rig.bar(100.0)
        self.assertEqual(self.entries_today(rig), 0)

    def test_exits_are_never_blocked(self) -> None:
        raw = graph(
            [node("mt", "max_trades_per_day", max_trades=1), node("cl", "close_position")],
            sig_to("cl"),
            buy=False,
        )
        rig = Rig(raw)
        rig.strategy._dl = (rig.box.now // DAY, 1, 0.0, None)
        rig.position(1, "1")
        rig.bar(100.0)
        self.assertEqual(rig.box.close_all, 1)

    def test_it_gates_the_direction_enter_block_like_a_market_order(self) -> None:
        nodes = [
            node("src", "bars", instrument_id=INST, interval="1-MINUTE"),
            node("sig", "calculus", expr="volume > 0"),
            node("size", "position_size", mode="fixed_qty", qty=1.0),
            node("d", "direction", side="long"),
            node("f", "filter"),
            node("e", "enter", allow_add=True),
            node("mt", "max_trades_per_day", max_trades=1),
        ]
        edges = [
            edge("d", "branch", "f", "branch"),
            edge("sig", "out", "f", "when"),
            edge("f", "out", "e", "branch"),
            edge("size", "size", "e", "size"),
        ]
        rig = Rig({"schema_version": 1, "name": "d", "nodes": nodes, "edges": edges})
        for _ in range(3):
            rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 1)
        self.assertIn("max_trades_per_day", rig.strategy.skip_stats)

    def test_the_limit_can_be_a_variable(self) -> None:
        raw = graph(
            [
                node(
                    "v",
                    "variable",
                    name="n",
                    kind="input",
                    value=1.0,
                    min=1.0,
                    max=20.0,
                    integer=True,
                ),
                node("mt", "max_trades_per_day", max_trades="$n"),
            ],
            [],
            buy={"allow_add": True},
        )
        rig = Rig(raw, inputs={"n": 3.0})
        for _ in range(6):
            rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 3)

    # ---- daily loss limit ------------------------------------------------------------------
    def loss_rig(self, **params: Any) -> Rig:
        params = {"limit_kind": "amount", "limit_amount": 50.0, **params}
        return self.rig(node("dl", "daily_loss_limit", **params))

    def test_pnl_events_are_counted_as_changes_of_the_cumulative_realised_pnl(self) -> None:
        rig = self.loss_rig()
        s = rig.strategy
        s.on_position_opened(ev("P", None))
        s.on_position_changed(ev("P", -20.0))
        self.assertAlmostEqual(s._dl[2], -20.0)
        s.on_position_changed(ev("P", -10.0))  # a partial gain back: cumulative -10
        self.assertAlmostEqual(s._dl[2], -10.0)
        s.on_position_closed(ev("P", -45.0))
        self.assertAlmostEqual(s._dl[2], -45.0)
        # the same position id again (netting): it starts again from nothing
        s.on_position_opened(ev("P", None))
        s.on_position_closed(ev("P", -3.0))
        self.assertAlmostEqual(s._dl[2], -48.0)
        self.assertEqual(s._dl_last, {})

    def test_a_loss_at_the_limit_blocks_entries_until_the_next_day(self) -> None:
        rig = self.loss_rig()
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -49.99))
        rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 1)  # not reached yet
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -0.01))  # now -50.00 in total
        rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 1)
        self.assertIn("daily_loss_limit", rig.strategy.skip_stats)
        self.assertIn("realised loss today 50.00 reached the limit 50.00", rig.text())
        rig.box.now = D0 + DAY  # midnight: a fresh day
        rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 2)
        self.assertEqual(rig.strategy._dl[2], 0.0)

    def test_profits_offset_losses(self) -> None:
        rig = self.loss_rig()
        s = rig.strategy
        s.on_position_opened(ev("P", None))
        s.on_position_closed(ev("P", -80.0))
        s.on_position_opened(ev("P", None))
        s.on_position_closed(ev("P", 40.0))  # -40 in total
        rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 1)

    def test_a_loss_before_midnight_does_not_count_after_it(self) -> None:
        rig = self.loss_rig()
        s = rig.strategy
        s.on_position_opened(ev("P", None))
        s.on_position_changed(ev("P", -30.0))
        rig.box.now = D0 + DAY + 5 * MIN
        s.on_position_closed(ev("P", -45.0))  # today only -15
        self.assertAlmostEqual(s._dl[2], -15.0)
        self.assertEqual(s._dl[0], D0 // DAY + 1)

    def test_percent_of_the_start_of_day_equity(self) -> None:
        rig = self.rig(
            node("dl", "daily_loss_limit", limit_kind="percent_equity", limit_percent=2.0),
            equity=10_000.0,
        )
        rig.bar(100.0)  # the first evaluation of the day learns the start equity
        self.assertEqual(rig.strategy._dl[3], 10_000.0)
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -199.0))
        rig.box.equity = 9_801.0  # the account lost it
        rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 2)  # 199 < 2 % of 10000 = 200
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -2.0))
        rig.box.equity = 9_799.0
        rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 2)
        self.assertIn("reached the limit 200.00", rig.text())  # still 2 % of the DAY-START equity

    def test_a_mid_day_start_takes_the_equity_less_what_was_realised(self) -> None:
        rig = self.rig(
            node("dl", "daily_loss_limit", limit_kind="percent_equity", limit_percent=2.0),
            equity=9_900.0,
        )
        rig.strategy._dl = (rig.box.now // DAY, 0, -100.0, None)  # restored: 100 lost earlier today
        rig.bar(100.0)
        self.assertAlmostEqual(rig.strategy._dl[3], 10_000.0)

    def test_a_percent_limit_without_equity_blocks_and_says_why(self) -> None:
        rig = self.rig(node("dl", "daily_loss_limit", limit_kind="percent_equity"), equity=None)
        rig.bar(100.0)
        self.assertEqual(rig.entries(), [])
        self.assertIn("daily_loss_limit_no_equity", rig.strategy.skip_stats)

    def test_an_amount_limit_does_not_need_equity(self) -> None:
        rig = self.loss_rig()
        rig.box.equity = None
        rig.bar(100.0)
        self.assertEqual(len(rig.entries()), 1)

    def test_close_open_closes_the_position_once_a_day(self) -> None:
        rig = self.loss_rig(close_open=True)
        rig.position(1, "1")
        rig.strategy.on_position_opened(ev("Q", None))
        rig.strategy.on_position_closed(ev("Q", -60.0))
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.close_all, 1)
        self.assertEqual(rig.strategy._exit_reason, "daily loss limit")
        self.assertIn("Daily loss limit reached", rig.text())
        rig.strategy._exit_reason = None  # (the exit completed and a new position was opened)
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.close_all, 1)  # once a day only
        rig.box.now = D0 + DAY
        rig.strategy.on_position_opened(ev("Q", None))
        rig.strategy.on_position_closed(ev("Q", -60.0))
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.close_all, 2)

    def test_without_close_open_the_position_stays(self) -> None:
        rig = self.loss_rig()
        rig.position(1, "1")
        rig.strategy.on_position_opened(ev("Q", None))
        rig.strategy.on_position_closed(ev("Q", -60.0))
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.close_all, 0)

    def test_close_open_in_a_dry_run_only_logs(self) -> None:
        rig = self.rig(
            node(
                "dl",
                "daily_loss_limit",
                limit_kind="amount",
                limit_amount=50.0,
                close_open=True,
            ),
            enable_orders=False,
        )
        rig.position(1, "1")
        rig.strategy._dl = (rig.box.now // DAY, 0, -60.0, None)
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.close_all, 0)
        self.assertIn("[dry-run] would close position (daily loss limit)", rig.text())

    def test_an_inverse_pnl_in_the_base_coin_is_converted_at_the_last_close(self) -> None:
        rig = self.loss_rig()
        rig.bar(200.0, signal=False)  # the last close is 200
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -0.1, "BTC"))  # 0.1 BTC = 20 USDT
        self.assertAlmostEqual(rig.strategy._dl[2], -20.0)

    def test_an_unknown_currency_is_not_counted(self) -> None:
        rig = self.loss_rig()
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -999.0, "XYZ"))
        self.assertEqual(rig.strategy._dl[2], 0.0)
        rig.strategy.on_position_changed(ev("P", None))  # no pnl yet
        self.assertEqual(rig.strategy._dl[2], 0.0)

    def test_the_baseline_of_an_adopted_position_is_not_todays_result(self) -> None:
        rig = self.loss_rig()
        rig.strategy._dl_last["P-9"] = -500.0  # as the start-up seeds it from the cache
        rig.strategy.on_position_changed(ev("P-9", -520.0))
        self.assertAlmostEqual(rig.strategy._dl[2], -20.0)

    def test_the_seed_in_on_start_reads_the_adopted_positions(self) -> None:
        self.assertIn(
            "self._dl_last[str(_pos.id)] = self._dl_money(_pos.realized_pnl) or 0.0",
            self.loss_rig().code,
        )

    # ---- restart: the ledger goes through export_state / import_state ---------------------------
    def restart(self, rig: Rig, **kw: Any) -> Rig:
        state = rig.strategy.export_state()
        assert state is not None
        state = json.loads(json.dumps(state))  # what the node stores
        fresh = Rig(json.loads(json.dumps(self.raw)), **kw)
        self.assertTrue(fresh.strategy.import_state(state))
        return fresh

    def two_guards(self) -> tuple[Rig, dict]:
        self.raw = graph(
            [
                node("mt", "max_trades_per_day", max_trades=3),
                node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=50.0),
            ],
            [],
            buy={"allow_add": True},
        )
        return Rig(self.raw), self.raw

    def test_a_restart_on_the_same_day_keeps_the_entries_and_the_loss(self) -> None:
        rig, _ = self.two_guards()
        rig.bar(100.0)
        rig.bar(100.0)
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -30.0))
        rig.bar(100.0, signal=False)  # the snapshot is published at the end of a bar too
        fresh = self.restart(rig, now=rig.box.now + 5 * MIN)
        self.assertEqual(fresh.strategy._dl[:3], (D0 // DAY, 2, -30.0))
        fresh.bar(100.0)  # entry 3 of 3
        fresh.bar(100.0)
        self.assertEqual(len(fresh.entries()), 1)
        self.assertIn("max_trades_per_day", fresh.strategy.skip_stats)

    def test_a_loss_realised_after_the_last_bar_is_published_at_once(self) -> None:
        rig, _ = self.two_guards()
        rig.bar(100.0)
        before = rig.strategy.export_state()
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -45.0))
        after = rig.strategy.export_state()
        self.assertNotEqual(before, after)
        self.assertEqual(after["blocks"]["dl"][1][2], -45.0)
        self.assertEqual(after["ts"], before["ts"])

    def test_a_restart_the_next_day_starts_empty(self) -> None:
        rig, _ = self.two_guards()
        rig.bar(100.0)
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -60.0))
        rig.bar(100.0, signal=False)
        fresh = self.restart(rig, now=D0 + DAY + 3 * MIN)
        fresh.bar(100.0)
        self.assertEqual(fresh.strategy._dl[:3], (D0 // DAY + 1, 1, 0.0))
        self.assertEqual(len(fresh.entries()), 1)

    def test_the_start_of_day_equity_survives_a_restart(self) -> None:
        self.raw = graph(
            [node("dl", "daily_loss_limit", limit_kind="percent_equity", limit_percent=2.0)],
            [],
            buy={"allow_add": True},
        )
        rig = Rig(self.raw, equity=10_000.0)
        rig.bar(100.0)
        rig.strategy.on_position_opened(ev("P", None))
        rig.strategy.on_position_closed(ev("P", -150.0))
        rig.bar(100.0, signal=False)
        fresh = self.restart(rig, equity=9_850.0, now=rig.box.now + MIN)
        self.assertEqual(fresh.strategy._dl[3], 10_000.0)
        fresh.strategy.on_position_opened(ev("P", None))
        fresh.strategy.on_position_closed(ev("P", -60.0))  # -210 in total: 2.1 % of 10000
        fresh.bar(100.0)
        self.assertEqual(fresh.entries(), [])

    def test_warm_up_bars_do_not_touch_the_ledger(self) -> None:
        rig, _ = self.two_guards()
        for _ in range(5):
            rig.bar(100.0, trade=False)
        self.assertEqual(rig.strategy._dl[1], 0)
        self.assertEqual(rig.entries(), [])

    def test_bad_stored_documents_are_refused_and_change_nothing(self) -> None:
        rig, raw = self.two_guards()
        rig.bar(100.0)
        good = json.loads(json.dumps(rig.strategy.export_state()))
        bads: list[Any] = []
        for mutate in (
            lambda d: d["blocks"]["dl"].__setitem__(1, [d["blocks"]["dl"][1][0], -1, 0.0, None]),
            lambda d: d["blocks"]["dl"].__setitem__(1, [d["blocks"]["dl"][1][0], True, 0.0, None]),
            lambda d: d["blocks"]["dl"].__setitem__(1, [d["blocks"]["dl"][1][0], 1, "x", None]),
            lambda d: d["blocks"]["dl"].__setitem__(
                1, [d["blocks"]["dl"][1][0], 1, float("inf"), None]
            ),
            lambda d: d["blocks"]["dl"].__setitem__(
                1, [d["blocks"]["dl"][1][0], 1, float("nan"), None]
            ),
            lambda d: d["blocks"]["dl"].__setitem__(1, [d["blocks"]["dl"][1][0], 1, 0.0, -5.0]),
            lambda d: d["blocks"]["dl"].__setitem__(1, [d["blocks"]["dl"][1][0], 1, 0.0, 0.0]),
            lambda d: d["blocks"]["dl"].__setitem__(1, [-3, 1, 0.0, None]),
            lambda d: d["blocks"]["dl"].__setitem__(1, [None, 1, 0.0]),
            lambda d: d["blocks"]["dl"].__setitem__(1, "x"),
            lambda d: d["blocks"]["dl"].__setitem__(0, "other"),
            lambda d: d["blocks"].__setitem__("zz", ["day_ledger", [1, 1, 0.0, None]]),
            lambda d: d["blocks"].pop("dl"),
            lambda d: d.__setitem__("v", 2),
            lambda d: d.__setitem__("ts", 0),
        ):
            doc = copy.deepcopy(good)
            mutate(doc)
            bads.append(doc)
        for doc in bads:
            fresh = Rig(copy.deepcopy(raw))
            self.assertFalse(fresh.strategy.import_state(doc), doc)
            self.assertEqual(fresh.strategy._dl, (None, 0, 0.0, None))
            self.assertIsNone(fresh.strategy.export_state())
        # only before the first bar
        late = Rig(copy.deepcopy(raw))
        late.bar(100.0)
        self.assertFalse(late.strategy.import_state(good))

    def test_the_document_is_small_and_json_clean(self) -> None:
        rig, _ = self.two_guards()
        rig.bar(100.0)
        text = json.dumps(rig.strategy.export_state(), allow_nan=False)
        self.assertLess(len(text), 200)

    def test_both_guards_in_one_graph_agree_on_the_entry_count(self) -> None:
        rig, _ = self.two_guards()
        rig.bar(100.0)
        rig.bar(100.0)
        self.assertEqual(rig.strategy._dl[1], 2)


# =====================================================================================
class TestSimulatedDayRollover(unittest.TestCase):
    """
    The day of an instant is `clock // one day`; a backtest's clock is the simulated time.
    """

    def test_day_arithmetic_matches_utc_midnights(self) -> None:
        rig = Rig(graph([node("mt", "max_trades_per_day", max_trades=1)], buy={"allow_add": True}))
        days = []
        for k in range(5):
            rig.box.now = D0 + k * DAY + 12 * 3600 * SEC
            rig.bar(100.0, step=0)
            days.append(rig.strategy._dl[0])
        self.assertEqual(days, [D0 // DAY + k for k in range(5)])
        self.assertEqual(len(rig.entries()), 5)  # one entry on each of five days

    def test_math_helper_sanity(self) -> None:
        self.assertTrue(math.isfinite(DAY))


class TestGuardsNeverBlockTheClosingLeg(unittest.TestCase):
    """
    Fix of review round 1: once a day guard blocks entries, an order of the OTHER side still closes
    the open position (exits are never blocked); it opens nothing, and same-side / flat entries stay
    blocked.
    """

    def blocked_ledger(self, rig: Rig) -> None:
        rig.strategy._dl = (rig.box.now // DAY, 99, 0.0, None)

    def guarded(self, guard: dict, **kw: Any) -> Rig:
        return Rig(graph([guard], [], sell=True), **kw)

    def test_a_flip_sell_closes_the_long_after_max_trades_and_opens_nothing(self) -> None:
        rig = self.guarded(node("mt", "max_trades_per_day", max_trades=1))
        rig.position(1, "1.000")
        self.blocked_ledger(rig)
        rig.bar()
        self.assertEqual(rig.box.close_all, 1)  # the closing leg still runs
        self.assertEqual(rig.entries(), [])  # the new leg does not
        self.assertEqual(rig.strategy._dl[1], 99)  # and it is no entry in the ledger
        self.assertIn("max_trades_per_day", rig.strategy.skip_stats)
        # not blocked: the same flip does both legs
        free = self.guarded(node("mt", "max_trades_per_day", max_trades=1))
        free.position(1, "1.000")
        free.bar()
        self.assertEqual((free.box.close_all, len(free.entries())), (1, 1))

    def test_the_daily_loss_limit_does_the_same(self) -> None:
        rig = self.guarded(node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=50.0))
        rig.position(-1, "1.000")
        rig.strategy._dl = (rig.box.now // DAY, 3, -60.0, None)
        rig.bar()
        # a market sell on a short is same-side: blocked and nothing closes
        self.assertEqual((rig.box.close_all, rig.entries()), (0, []))
        rig2 = self.guarded(node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=50.0))
        rig2.position(1, "1.000")
        rig2.strategy._dl = (rig2.box.now // DAY, 3, -60.0, None)
        rig2.bar()
        self.assertEqual((rig2.box.close_all, rig2.entries()), (1, []))

    def test_flat_and_same_side_entries_stay_blocked(self) -> None:
        raw = graph([node("mt", "max_trades_per_day", max_trades=1)], [], buy={"allow_add": True})
        flat = Rig(raw)
        self.blocked_ledger(flat)
        flat.bar()
        self.assertEqual((flat.entries(), flat.box.close_all), ([], 0))
        same = Rig(raw)
        same.position(1, "1.000")
        self.blocked_ledger(same)
        same.bar()
        self.assertEqual((same.entries(), same.box.close_all), ([], 0))

    def test_an_opposite_order_without_close_opposite_closes_too(self) -> None:
        raw = graph(
            [node("mt", "max_trades_per_day", max_trades=1)], [], buy={"close_opposite": False}
        )
        rig = Rig(raw)
        rig.position(-1, "1.000")
        self.blocked_ledger(rig)
        rig.bar()
        self.assertEqual((rig.box.close_all, rig.entries()), (1, []))

    def test_reverse_position_under_the_guard_closes_and_opens_nothing(self) -> None:
        raw = graph(
            [node("rv", "reverse_position"), node("mt", "max_trades_per_day", max_trades=1)],
            sig_to("rv"),
        )
        rig = Rig(raw)
        rig.position(1, "0.500")
        self.blocked_ledger(rig)
        rig.bar()
        self.assertEqual((rig.box.close_all, rig.entries()), (1, []))

    def test_a_direction_enter_of_the_other_side_closes_too(self) -> None:
        nodes = [
            node("src", "bars", instrument_id=INST, interval="1-MINUTE"),
            node("sig", "calculus", expr="volume > 0"),
            node("size", "position_size", mode="fixed_qty", qty=1.0),
            node("d", "direction", side="short"),
            node("f", "filter"),
            node("e", "enter"),
            node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=10.0),
        ]
        edges = [
            edge("d", "branch", "f", "branch"),
            edge("sig", "out", "f", "when"),
            edge("f", "out", "e", "branch"),
            edge("size", "size", "e", "size"),
        ]
        rig = Rig({"schema_version": 1, "name": "d", "nodes": nodes, "edges": edges})
        rig.position(1, "1.000")
        rig.strategy._dl = (rig.box.now // DAY, 2, -20.0, None)
        rig.bar()
        self.assertEqual((rig.box.close_all, rig.entries()), (1, []))

    def test_the_closing_leg_in_a_dry_run_only_logs(self) -> None:
        rig = self.guarded(node("mt", "max_trades_per_day", max_trades=1), enable_orders=False)
        rig.position(1, "1.000")
        self.blocked_ledger(rig)
        rig.bar()
        self.assertEqual((rig.box.close_all, rig.entries()), (0, []))
        self.assertIn("[dry-run] would close position (entry blocked (reverse))", rig.text())

    def test_entries_resume_at_midnight(self) -> None:
        rig = self.guarded(node("mt", "max_trades_per_day", max_trades=1))
        rig.position(1, "1.000")
        self.blocked_ledger(rig)
        rig.bar()
        self.assertEqual(rig.entries(), [])
        rig.strategy._exit_reason = None
        rig.strategy._exit_wait = 0
        rig.box.now = (rig.box.now // DAY + 1) * DAY - MIN  # one bar before the next midnight
        rig.bar()  # 00:00:00: a new day, the flip does both legs again
        self.assertEqual(len(rig.entries()), 1)


class TestSizingCheckRiskSize(unittest.TestCase):
    spec = {
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "size_increment": "0.001",
        "min_quantity": "0.001",
        "max_quantity": "1500.0",
        "min_notional": 5.0,
        "margin_init": 0.1,
    }

    def inputs(self, risk: float, stop: float | None) -> dict:
        return {
            "sizes": [{"mode": "risk_percent", "value": risk, "stop": stop}],
            "max_position": None,
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "interval": "1-MINUTE",
            "places_orders": True,
        }

    def check(self, risk: float, stop: float | None, **kw: Any) -> list[dict]:
        from platform_api import sizing_check

        kw.setdefault("price", 60000.0)
        kw.setdefault("starting_balance", 10000.0)
        return sizing_check.check_sizing(self.inputs(risk, stop), self.spec, **kw)

    def test_a_size_below_the_minimum_lot_warns(self) -> None:
        got = self.check(0.01, 2.0)  # 10000 * 0.01 % / (60000 * 2 %) = 0.00083 BTC
        self.assertEqual([w["code"] for w in got], ["risk_size_too_small"])
        self.assertIn("raise the risk %", got[0]["suggestion"])
        self.assertIn("risk 0.01% of equity with a 2% stop", got[0]["message"])

    def test_a_normal_size_gives_no_warning(self) -> None:
        self.assertEqual(self.check(1.0, 2.0), [])  # 0.0833 BTC

    def test_a_dynamic_stop_gives_no_false_warning(self) -> None:
        self.assertEqual(self.check(0.01, None), [])

    def test_the_leverage_ceiling_is_applied(self) -> None:
        # a 1 USDT balance at 1x allows 0.0000166 BTC: below the lot although the raw size is big
        got = self.check(5.0, 0.1, starting_balance=1.0)
        self.assertEqual([w["code"] for w in got], ["risk_size_too_small"])
        # 10x on 100 USDT: ceiling 0.0166 BTC, raw 0.0833 BTC -> capped, still tradable
        self.assertEqual(self.check(5.0, 0.1, starting_balance=100.0, leverage=10.0), [])
        # 1x on 100 USDT: ceiling 0.00166 BTC (>= the lot): fine
        self.assertEqual(self.check(5.0, 0.1, starting_balance=100.0), [])

    def test_no_price_is_reported_like_a_percent_size(self) -> None:
        got = self.check(1.0, 2.0, price=None)
        self.assertEqual([w["code"] for w in got], ["price_unknown"])

    def test_the_inputs_of_a_graph_carry_the_stop_sources(self) -> None:
        from platform_api import sizing_check

        def build(rs: dict, with_sl: bool, wired: bool) -> dict:
            nodes = [
                node("src", "bars", instrument_id=INST, interval="1-MINUTE"),
                node("sig", "calculus", expr="volume > 0"),
                node("rs", "risk_percent_size", **rs),
                node("buy", "market_buy"),
            ]
            edges = [edge("sig", "out", "buy", "when"), edge("rs", "size", "buy", "size")]
            if with_sl:
                nodes.append(node("sl", "stop_loss", percent=4.0))
            if wired:
                nodes.append(node("st", "calculus", expr="1.5"))
                edges.append(edge("st", "value", "rs", "stop_pct"))
            return {"schema_version": 1, "name": "r", "nodes": nodes, "edges": edges}

        def sizes(raw: dict) -> list[dict]:
            got = sizing_check.sizing_inputs(raw)
            assert got is not None
            return got["sizes"]

        self.assertEqual(
            sizes(build({"risk_percent": 1.0}, True, False)),
            [{"mode": "risk_percent", "value": 1.0, "stop": 4.0}],
        )
        own = sizes(build({"risk_percent": 1.0, "stop_pct": 2.0}, True, False))
        self.assertEqual(own[0]["stop"], 2.0)
        self.assertIsNone(sizes(build({"risk_percent": 1.0}, True, True))[0]["stop"])

    def test_the_leverage_summary_skips_it(self) -> None:
        from platform_api import sizing_check

        self.assertIsNone(
            sizing_check.leverage_summary(
                self.inputs(1.0, 2.0), self.spec, leverage=2.0, price=60000.0
            )
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
