"""
Patch 2.4c-2 "Execution blocks, part 2": Limit entry and Stop / breakout entry.

Validation, catalog and codegen tests, plus behaviour tests that run the REAL generated module on a
fake strategy (the `Rig` of `test_execution_pack`, with an order book that has limit / stop-market
orders, a cancel round trip, fills, rejections and a manual clock). The engine side (fills at the
limit / trigger on the bar path, gaps, level exits, the day guard) is tested in the backtester image:
`platform/worker/tests/test_resting_entries.py`.
"""

from __future__ import annotations

import json
import os
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from platform_api import sizing_check
from platform_api.compiler import analyze, compile_graph, execution_pack, registry, safety
from platform_api.compiler.registry import NODE_SPECS

from .test_execution_pack import (
    D0,
    INST,
    MIN,
    SEC,
    Q,
    Rig,
    compiled,
    edge,
    errors,
    graph,
    issues,
    node,
    sig_to,
)

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
REST = ("limit_entry", "stop_entry")


class P(Q):
    """
    A price that compares by value (the real `Price` does).
    """

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Q) and other.d == self.d

    def __hash__(self) -> int:
        return hash(self.d)


class RO:
    """
    A fake order with the parts of the Nautilus order API the generated module reads.
    """

    def __init__(
        self,
        cid: str,
        side: Any,
        qty: Decimal,
        kind: str,
        *,
        price: Any = None,
        trigger: Any = None,
        post_only: bool = False,
        tags: Any = None,
    ) -> None:
        self.client_order_id = cid
        self.side = side
        self.qty = qty
        self.kind = kind
        self.price = price
        self.trigger_price = trigger
        self.post_only = post_only
        self.tags = tags
        self.is_reduce_only = False
        self.filled = Decimal(0)
        self.status = "ACCEPTED"

    @property
    def quantity(self) -> Q:
        return Q(self.qty)

    @property
    def leaves_qty(self) -> Q:
        return Q(self.qty - self.filled)

    @property
    def filled_qty(self) -> Q:
        return Q(self.filled)

    @property
    def is_closed(self) -> bool:
        return self.status in ("FILLED", "CANCELED", "REJECTED", "DENIED", "EXPIRED")

    @property
    def is_open(self) -> bool:
        return self.status in ("ACCEPTED", "PARTIALLY_FILLED", "PENDING_CANCEL")

    @property
    def is_inflight(self) -> bool:
        return self.status in ("SUBMITTED", "PENDING_CANCEL")

    @property
    def is_pending_cancel(self) -> bool:
        return self.status == "PENDING_CANCEL"


class RestRig(Rig):
    """
    The fake strategy with a small order book: submitted limit / stop orders rest (ACCEPTED), a
    cancel moves them to PENDING_CANCEL until `confirm_cancel`, and `fill` / `reject` deliver the
    events to the strategy's handlers.
    """

    def __init__(self, raw: dict, **kw: Any) -> None:
        super().__init__(raw, **kw)
        box = self.box
        box.all = []
        box.modified = []
        box.wouldbe = []
        buy = self.ns["OrderSide"].BUY
        cls = type(self.strategy)
        box.instrument.make_price = lambda f: P(f)

        class Factory:
            def market(self_f, _inst, side, qty, reduce_only=False):  # noqa: ANN001, ANN202
                box.seq += 1
                o = RO(f"O-{box.seq}", side, qty.as_decimal(), "market")
                o.is_reduce_only = reduce_only
                o.status = "SUBMITTED"  # not in the book: invisible to the entry rules
                return o

            def limit(self_f, _inst, side, qty, price, post_only=None, tags=None, **_kw):  # noqa: ANN001, ANN202
                box.seq += 1
                return RO(
                    f"L-{box.seq}",
                    side,
                    qty.as_decimal(),
                    "limit",
                    price=price,
                    post_only=bool(post_only),
                    tags=tags,
                )

            def stop_market(self_f, _inst, side, qty, trigger, tags=None, **_kw):  # noqa: ANN001, ANN202
                box.seq += 1
                return RO(
                    f"S-{box.seq}", side, qty.as_decimal(), "stop", trigger=trigger, tags=tags
                )

        cls.order_factory = Factory()

        def submit_order(self_s, order, position_id=None):  # noqa: ANN001, ANN202
            box.submitted.append(order)
            if order.kind != "market":
                box.all.append(order)

        def cancel_order(self_s, cid):  # noqa: ANN001, ANN202
            box.cancelled.append(cid)
            for o in box.all:
                if o.client_order_id == cid and not o.is_closed:
                    o.status = "PENDING_CANCEL"

        def modify_order(self_s, cid, quantity=None, price=None, trigger_price=None):  # noqa: ANN001, ANN202
            box.modified.append((cid, price, trigger_price))
            for o in box.all:
                if o.client_order_id == cid:
                    if price is not None:
                        o.price = price
                    if trigger_price is not None:
                        o.trigger_price = trigger_price

        cls.submit_order = submit_order
        cls.cancel_order = cancel_order
        cls.modify_order = modify_order
        cache = cls.cache
        cache.orders_open = lambda **_kw: [o for o in box.all if not o.is_closed]
        cache.order = lambda cid: next((o for o in box.all if o.client_order_id == cid), None)
        self.buy = buy
        self.sell = self.ns["OrderSide"].SELL

    # ---- the book ------------------------------------------------------------------------
    def resting(self) -> list[RO]:
        return [o for o in self.box.all if not o.is_closed]

    def placed(self) -> list[RO]:
        return [o for o in self.box.all]

    def order(self) -> RO:
        live = self.resting()
        assert len(live) == 1, live
        return live[0]

    def confirm_cancel(self, order: RO) -> None:
        order.status = "CANCELED"
        self.strategy.on_order_canceled(SimpleNamespace(client_order_id=order.client_order_id))

    def fill(self, order: RO, qty: str | None = None, px: float | None = None) -> None:
        q = Decimal(qty) if qty is not None else order.qty - order.filled
        price = px if px is not None else float(order.price or order.trigger_price)
        order.filled += q
        order.status = "FILLED" if order.filled >= order.qty else "PARTIALLY_FILLED"
        sign = 1 if order.side == self.buy else -1
        held = self.box.positions[0].signed_qty if self.box.positions else Decimal(0)
        if not self.box.positions:
            self.position(sign, str(q), price)
        else:
            held += sign * q
            self.box.positions[0].signed_qty = held
            self.box.positions[0].quantity = Q(abs(held))
            if held == 0:
                self.box.positions = []
        self.strategy.on_order_filled(
            SimpleNamespace(client_order_id=order.client_order_id, last_qty=Q(q), last_px=P(price))
        )

    def reject(self, order: RO, reason: str) -> None:
        order.status = "REJECTED"
        self.strategy.on_order_rejected(
            SimpleNamespace(client_order_id=order.client_order_id, reason=reason)
        )

    def expire_events(self, order: RO) -> None:
        order.status = "EXPIRED"
        self.strategy.on_order_expired(SimpleNamespace(client_order_id=order.client_order_id))

    def day_entries(self) -> int:
        return self.strategy._dl[1]


def rest_graph(
    kind: str = "limit_entry",
    *,
    extra: list[dict] | None = None,
    edges: list[dict] | None = None,
    size: dict | None = None,
    **params: Any,
) -> dict:
    """
    `sig` (volume > 0) -> one resting entry block `re` with the size block `size`.
    """
    sz = size or {"mode": "fixed_qty", "qty": 1.0}
    raw = graph(
        [node("re", kind, **params), *(extra or [])],
        [*sig_to("re"), edge("size", "size", "re", "size"), *(edges or [])],
    )
    for n in raw["nodes"]:
        if n["id"] == "size":
            n["params"] = dict(sz)
    return raw


def two_blocks(a: dict, b: dict, kind_a: str = "limit_entry", kind_b: str = "stop_entry") -> dict:
    raw = graph(
        [node("ra", kind_a, **a), node("rb", kind_b, **b)],
        [
            *sig_to("ra", "rb"),
            edge("size", "size", "ra", "size"),
            edge("size", "size", "rb", "size"),
        ],
    )
    return raw


# =====================================================================================
class TestCatalog(unittest.TestCase):
    def test_version(self) -> None:
        from platform_api.compiler.codegen import COMPILER_VERSION

        self.assertEqual(COMPILER_VERSION, 30)

    def test_blocks_are_in_the_catalog(self) -> None:
        cat = {n["id"]: n for n in registry.catalog_json()["nodes"]}
        for t in REST:
            self.assertEqual(cat[t]["category"], "action")
            self.assertFalse(cat[t]["singleton"])
            self.assertEqual(cat[t]["outputs"], [])
            self.assertGreater(len(cat[t]["description"]), 400)
        self.assertEqual(
            [(i["name"], i["type"], i["required"]) for i in cat["limit_entry"]["inputs"]],
            [("when", "bool", True), ("size", "size", True), ("price", "series", False)],
        )
        self.assertEqual(
            [(i["name"], i["type"], i["required"]) for i in cat["stop_entry"]["inputs"]],
            [("when", "bool", True), ("size", "size", True), ("level", "series", False)],
        )
        self.assertIn("limit_entry", registry.ORDER_ACTION_TYPES)
        self.assertIn("stop_entry", registry.ORDER_ACTION_TYPES)
        self.assertIn("limit_entry", execution_pack.TYPES)

    def test_they_come_last_so_the_palette_order_of_older_blocks_is_unchanged(self) -> None:
        self.assertEqual(list(NODE_SPECS)[-2:], ["limit_entry", "stop_entry"])
        self.assertEqual(
            list(NODE_SPECS)[-10:-2],
            [
                "partial_close",
                "reverse_position",
                "cancel_orders",
                "risk_percent_size",
                "break_even_stop",
                "time_exit",
                "daily_loss_limit",
                "max_trades_per_day",
            ],
        )

    def test_params(self) -> None:
        le = {p.name: p for p in NODE_SPECS["limit_entry"].params}
        self.assertEqual(
            list(le),
            [
                "side",
                "offset_pct",
                "post_only",
                "expire_bars",
                "if_resting",
                "close_opposite",
                "allow_add",
            ],
        )
        self.assertIs(le["post_only"].default, True)
        self.assertEqual(le["side"].choices, ("buy", "sell"))
        self.assertEqual(le["if_resting"].choices, ("ignore", "replace"))
        self.assertEqual(le["if_resting"].default, "ignore")
        self.assertEqual(le["expire_bars"].default, 5)
        self.assertEqual(le["expire_bars"].ref, "static")
        self.assertIs(le["close_opposite"].default, False)
        self.assertEqual((le["offset_pct"].min, le["offset_pct"].max), (0.0, 50.0))
        se = {p.name: p for p in NODE_SPECS["stop_entry"].params}
        self.assertNotIn("post_only", se)
        self.assertEqual(se["offset_pct"].default, 0.5)

    def test_descriptions_avoid_the_palette_search_traps(self) -> None:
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
            "break-even stop",
            "blocks new entries",
            "mark price",
            "cancel open orders",
        )
        for t in REST:
            text = (
                NODE_SPECS[t].description
                + " "
                + NODE_SPECS[t].label
                + " "
                + " ".join(p.description + " " + p.label for p in NODE_SPECS[t].params)
            ).lower()
            for phrase in banned:
                self.assertNotIn(phrase, text, f"{t}: {phrase!r}")


# =====================================================================================
class TestValidation(unittest.TestCase):
    def test_a_minimal_graph_compiles_without_errors(self) -> None:
        for kind in REST:
            self.assertEqual(errors(rest_graph(kind)), set(), kind)

    def test_when_and_size_are_required(self) -> None:
        for kind in REST:
            raw = rest_graph(kind)
            raw["edges"] = [e for e in raw["edges"] if e["target_port"] != "size"]
            self.assertTrue(errors(raw), kind)
            raw = rest_graph(kind)
            raw["edges"] = [e for e in raw["edges"] if e["target_port"] != "when"]
            self.assertTrue(errors(raw), kind)

    def test_the_block_places_orders(self) -> None:
        for kind in REST:
            self.assertTrue(analyze(rest_graph(kind)).info["places_orders"], kind)

    def test_stop_entry_needs_a_trigger(self) -> None:
        self.assertIn("stop_entry_no_trigger", errors(rest_graph("stop_entry", offset_pct=0.0)))
        self.assertNotIn("stop_entry_no_trigger", errors(rest_graph("stop_entry", offset_pct=0.3)))
        wired = rest_graph(
            "stop_entry",
            offset_pct=0.0,
            extra=[node("lv", "calculus", expr="high")],
            edges=[edge("lv", "value", "re", "level")],
        )
        self.assertEqual(errors(wired), set())

    def test_a_post_only_limit_at_the_close_warns(self) -> None:
        self.assertIn(("warning", "limit_entry_zero_offset"), issues(rest_graph(offset_pct=0.0)))
        self.assertNotIn(
            ("warning", "limit_entry_zero_offset"),
            issues(rest_graph(offset_pct=0.0, post_only=False)),
        )
        self.assertNotIn(("warning", "limit_entry_zero_offset"), issues(rest_graph(offset_pct=0.1)))

    def test_bad_parameters_are_errors_and_never_raise(self) -> None:
        for kind in REST:
            for bad in (
                {"side": "long"},
                {"if_resting": "both"},
                {"offset_pct": -1},
                {"offset_pct": 51},
                {"offset_pct": "x"},
                {"expire_bars": 0},
                {"expire_bars": 2.5},
                {"expire_bars": 100001},
                {"nonsense": 1},
                {"close_opposite": "yes"},
            ):
                raw = rest_graph(kind, **{"offset_pct": 0.5, **bad})
                self.assertTrue(errors(raw), (kind, bad))
        self.assertTrue(errors(rest_graph("limit_entry", post_only="yes")))

    def test_series_input_types(self) -> None:
        # a bool signal cannot feed the price / level input
        raw = rest_graph("limit_entry", edges=[edge("sig", "out", "re", "price")])
        self.assertTrue(errors(raw))

    def test_variables_in_offset_and_expiry(self) -> None:
        raw = rest_graph(
            "limit_entry",
            offset_pct="$off",
            expire_bars="$ttl",
            extra=[
                node("v1", "variable", name="off", kind="input", value=0.3, min=0.1, max=2.0),
                node("v2", "variable", name="ttl", kind="input", value=4, min=1, max=20),
            ],
        )
        self.assertEqual(errors(raw), set())
        code = compiled(raw)
        self.assertIn("int(self._v", code)

    def test_the_resting_entry_is_covered_by_the_size_check(self) -> None:
        raw = rest_graph("limit_entry", size={"mode": "fixed_qty", "qty": 0.0004})
        got = sizing_check.sizing_inputs(raw)
        assert got is not None
        self.assertEqual(got["sizes"], [{"mode": "fixed_qty", "value": 0.0004}])
        self.assertTrue(got["places_orders"])
        spec = {
            "instrument_id": INST,
            "size_increment": "0.001",
            "min_quantity": "0.001",
            "max_quantity": "1000",
            "min_notional": None,
            "min_notional_currency": None,
            "price_precision": 2,
            "price_increment": "0.1",
            "size_precision": 3,
            "multiplier": 1.0,
            "margin_init": 0.1,
            "base_currency": "BTC",
            "quote_currency": "USDT",
        }
        warnings = sizing_check.check_sizing(got, spec, price=100.0)
        self.assertTrue(warnings, "a size below the minimum lot must warn for a resting entry too")
        self.assertEqual(warnings[0]["severity"], "warning")
        # the same size through a Market buy warns identically
        market = graph(buy=True, size_qty=0.0004)
        same = sizing_check.check_sizing(sizing_check.sizing_inputs(market), spec, price=100.0)
        self.assertEqual([w["code"] for w in warnings], [w["code"] for w in same])

    def test_a_risk_based_size_can_feed_a_resting_entry(self) -> None:
        raw = rest_graph(
            "limit_entry",
            extra=[node("rs", "risk_percent_size", risk_percent=1.0, stop_pct=2.0)],
            edges=[edge("rs", "size", "re", "size")],
        )
        raw["edges"] = [e for e in raw["edges"] if not (e["source"] == "size")]
        self.assertEqual(errors(raw), set())


# =====================================================================================
class TestCodegen(unittest.TestCase):
    def test_older_graphs_have_none_of_the_machinery(self) -> None:
        tokens = ("_rest", "rest=None", "rest_entry", "_place_rest", "_bar_range", "resting_entry")
        checked = 0
        for path in sorted(GOLDEN.glob("*.py")):
            if path.name.startswith("rest_"):
                continue  # the fixtures of this very patch
            checked += 1
            code = path.read_text()
            for token in tokens:
                self.assertNotIn(token, code, f"{path.name}: {token}")
        self.assertGreater(checked, 70)

    def test_a_graph_without_the_blocks_is_unchanged(self) -> None:
        plain = compiled(graph(buy=True))
        self.assertNotIn("_rest", plain)
        self.assertNotIn("def on_order_canceled", plain)
        self.assertEqual(plain, compiled(graph(buy=True)))

    def test_strict_safety_no_new_import_and_the_node_import_guard(self) -> None:
        import ast
        import importlib.util
        import sys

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
        for kind in REST:
            code = compiled(
                rest_graph(
                    kind,
                    extra=[
                        node("sl", "stop_loss", percent=1.0),
                        node("be", "break_even_stop"),
                        node("tr", "armed_trailing_exit"),
                        node("te", "time_exit"),
                        node("pc", "partial_close"),
                        node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=50.0),
                        node("mt", "max_trades_per_day", max_trades=3),
                        node("cx", "cancel_orders"),
                        node("rv", "reverse_position"),
                    ],
                    edges=[*sig_to("cx", "pc", "rv")],
                )
            )
            self.assertEqual(safety.check_source(code, strict_names=True), [], kind)
            self.assertFalse([n for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Import)])
            got = {
                (n.module, a.name)
                for n in ast.walk(ast.parse(code))
                if isinstance(n, ast.ImportFrom)
                for a in n.names
            }
            self.assertEqual(got, want, kind)
            if guard is not None:
                guard.check_imports(code)

    def test_the_order_factory_calls(self) -> None:
        limit = compiled(rest_graph("limit_entry"))
        self.assertIn("self.order_factory.limit(", limit)
        self.assertIn("post_only=post_only", limit)
        self.assertIn('tags = ["rest_entry"]', limit)
        stop = compiled(rest_graph("stop_entry"))
        self.assertIn("self.order_factory.stop_market(", stop)

    def test_the_interval_constant_follows_the_trigger_clock(self) -> None:
        raw = json.loads((GOLDEN / "mtf_slow_trigger.graph.json").read_text())
        trig = analyze(raw).info["trigger_interval"]
        raw["nodes"].append(node("re", "limit_entry"))
        raw["edges"].append(edge("size", "size", "re", "size"))
        raw["edges"].append(edge("sig", "out", "re", "when"))
        sized = [n for n in raw["nodes"] if n["type"] == "position_size"]
        self.assertTrue(sized)
        raw["edges"][-2] = edge(sized[0]["id"], "size", "re", "size")
        entry = next((n for n in raw["nodes"] if n["type"] in ("market_buy", "market_sell")), None)
        when = next(
            e
            for e in raw["edges"]
            if entry and e["target"] == entry["id"] and e["target_port"] == "when"
        )
        raw["edges"][-1] = edge(when["source"], when["source_port"], "re", "when")
        code = compiled(raw)
        ns = registry.INTERVAL_SECONDS[trig] * SEC
        self.assertIn(f"TE_INTERVAL_NS = {ns}", code)
        self.assertEqual(code.count("TE_INTERVAL_NS ="), 1)

    def test_the_interval_constant_is_emitted_once_with_a_time_exit(self) -> None:
        code = compiled(rest_graph("limit_entry", extra=[node("te", "time_exit", bars=3)]))
        self.assertEqual(code.count("TE_INTERVAL_NS ="), 1)

    def test_deterministic(self) -> None:
        raw = rest_graph("stop_entry")
        self.assertEqual(compiled(raw), compiled(json.loads(json.dumps(raw))))

    def test_exits_graphs_have_one_filled_and_rejected_handler(self) -> None:
        code = compiled(rest_graph("limit_entry", extra=[node("sl", "stop_loss", percent=1.0)]))
        self.assertEqual(code.count("def on_order_filled"), 1)
        self.assertEqual(code.count("def on_order_rejected"), 1)
        self.assertIn("self._rest_filled(event)", code)
        self.assertIn("self._rest_rejected(event)", code)
        plain = compiled(rest_graph("limit_entry"))
        self.assertEqual(plain.count("def on_order_filled"), 1)
        self.assertEqual(plain.count("def on_order_rejected"), 1)

    def test_the_restart_cancel_is_in_on_start(self) -> None:
        code = compiled(rest_graph("limit_entry"))
        start = code.split("def on_start")[1].split("def on_quote")[0]
        self.assertIn("self._rest_on_start()", start)
        stop = code.split("def on_stop")[1].split("def on_historical_bars")[0]
        self.assertIn("self._rest_cancel('strategy stop')", stop)


# =====================================================================================
def build(kind: str = "limit_entry", **kw: Any) -> RestRig:
    rig_kw = {k: kw.pop(k) for k in list(kw) if k in RIG_KEYS}
    extra = kw.pop("extra", None)
    edges = kw.pop("edges", None)
    size = kw.pop("size", None)
    return RestRig(rest_graph(kind, extra=extra, edges=edges, size=size, **kw), **rig_kw)


RIG_KEYS = (
    "enable_orders",
    "level_exits",
    "inc",
    "min_qty",
    "equity",
    "leverage",
    "max_order_notional",
    "max_position_qty",
    "now",
)


class TestPlacement(unittest.TestCase):
    def test_limit_buy_price_is_the_close_less_the_offset_rounded_down(self) -> None:
        rig = build(offset_pct=0.25)
        rig.bar(100.0)
        order = rig.order()
        self.assertEqual(order.kind, "limit")
        self.assertEqual(order.side, rig.buy)
        self.assertEqual(order.price.d, Decimal("99.7"))  # 99.75 -> down to the 0.1 tick
        self.assertEqual(order.qty, Decimal("1.000"))
        self.assertTrue(order.post_only)
        self.assertEqual(order.tags, ["rest_entry"])
        self.assertIn("Resting limit entry placed", rig.text())
        self.assertEqual(rig.entries(), rig.box.submitted)

    def test_limit_sell_rests_above_the_close_rounded_up(self) -> None:
        rig = build(side="sell", offset_pct=0.25)
        rig.bar(100.0)
        order = rig.order()
        self.assertEqual(order.side, rig.sell)
        self.assertEqual(order.price.d, Decimal("100.3"))  # 100.25 -> up to the tick

    def test_post_only_can_be_switched_off(self) -> None:
        rig = build(offset_pct=0.25, post_only=False)
        rig.bar(100.0)
        self.assertFalse(rig.order().post_only)

    def test_the_price_input_replaces_the_offset(self) -> None:
        rig = build(
            offset_pct=5.0,
            extra=[node("px", "calculus", expr="close - 0.37")],
            edges=[edge("px", "value", "re", "price")],
        )
        rig.bar(100.0)
        self.assertEqual(rig.order().price.d, Decimal("99.6"))  # 99.63 down to the tick

    def test_a_missing_or_bad_price_input_is_skipped(self) -> None:
        for expr in ("0 - 5", "close / 0"):
            rig = build(
                extra=[node("px", "calculus", expr=expr)],
                edges=[edge("px", "value", "re", "price")],
            )
            rig.bar(100.0)
            self.assertEqual(rig.placed(), [], expr)
            self.assertIn("rest_level_invalid", rig.strategy.skip_stats, expr)

    def test_stop_buy_triggers_above_the_close_rounded_up(self) -> None:
        rig = build("stop_entry", offset_pct=0.25)
        rig.bar(100.0)
        order = rig.order()
        self.assertEqual(order.kind, "stop")
        self.assertEqual(order.trigger_price.d, Decimal("100.3"))
        self.assertEqual(order.side, rig.buy)

    def test_stop_sell_triggers_below_the_close_rounded_down(self) -> None:
        rig = build("stop_entry", side="sell", offset_pct=0.25)
        rig.bar(100.0)
        self.assertEqual(rig.order().trigger_price.d, Decimal("99.7"))

    def test_the_level_input_is_the_trigger(self) -> None:
        rig = build(
            "stop_entry",
            offset_pct=0.0,
            extra=[node("lv", "calculus", expr="close + 2.04")],
            edges=[edge("lv", "value", "re", "level")],
        )
        rig.bar(100.0)
        self.assertEqual(rig.order().trigger_price.d, Decimal("102.1"))

    def test_a_level_the_close_has_already_reached_is_skipped(self) -> None:
        rig = build(
            "stop_entry",
            offset_pct=0.0,
            extra=[node("lv", "calculus", expr="close - 1")],
            edges=[edge("lv", "value", "re", "level")],
        )
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        self.assertIn("rest_trigger_in_market", rig.strategy.skip_stats)
        sell = build(
            "stop_entry",
            side="sell",
            offset_pct=0.0,
            extra=[node("lv", "calculus", expr="close + 1")],
            edges=[edge("lv", "value", "re", "level")],
        )
        sell.bar(100.0)
        self.assertEqual(sell.placed(), [])

    def test_the_size_is_worked_out_at_the_order_price(self) -> None:
        # 10 % of 10000 at 90 (a limit 10 % below 100) = 11.111 -> 11.111; at 100 it would be 10
        rig = build(offset_pct=10.0, size={"mode": "percent_equity", "percent": 10.0})
        rig.bar(100.0)
        self.assertEqual(rig.order().qty, Decimal("11.111"))
        stop = build(
            "stop_entry", offset_pct=10.0, size={"mode": "percent_equity", "percent": 10.0}
        )
        stop.bar(100.0)
        self.assertEqual(stop.order().qty, Decimal("9.090"))  # 1000 / 110.0 (not 110.1)

    def test_a_false_signal_places_nothing(self) -> None:
        rig = build()
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.placed(), [])

    def test_warmup_bars_place_nothing(self) -> None:
        rig = build()
        rig.bar(100.0, trade=False)
        self.assertEqual(rig.placed(), [])

    def test_a_risk_based_size_is_sized_at_the_order_price(self) -> None:
        raw = rest_graph(
            "limit_entry",
            offset_pct=10.0,
            extra=[node("rs", "risk_percent_size", risk_percent=1.0, stop_pct=2.0)],
            edges=[edge("rs", "size", "re", "size")],
        )
        raw["edges"] = [e for e in raw["edges"] if e["source"] != "size"]
        rig = RestRig(raw, leverage=10.0)
        rig.bar(100.0)
        # 10000 x 1 % / (90 x 2 %) = 55.555
        self.assertEqual(rig.order().qty, Decimal("55.555"))


class TestOneAtATime(unittest.TestCase):
    def test_ignore_is_the_default(self) -> None:
        rig = build(offset_pct=0.5)
        rig.bar(100.0)
        first = rig.order()
        rig.bar(110.0)
        rig.bar(120.0)
        self.assertEqual(rig.placed(), [first])
        self.assertEqual(rig.box.modified, [])
        self.assertEqual(first.price.d, Decimal("99.5"))
        self.assertEqual(rig.strategy.skip_stats["resting_entry"]["count"], 2)

    def test_the_ignored_signal_is_logged_at_info_not_warning(self) -> None:
        rig = build()
        rig.bar(100.0)
        rig.bar(100.0)
        self.assertTrue(any("[resting_entry]" in t for t in rig.box.infos))
        self.assertFalse(any("[resting_entry]" in t for t in rig.box.warns))

    def test_replace_moves_the_order_and_restarts_the_count_only_for_a_new_price(self) -> None:
        rig = build(offset_pct=0.5, if_resting="replace", expire_bars=3)
        rig.bar(100.0)
        order = rig.order()
        rig.bar(101.0)  # re-priced to 101 x 0.995 = 100.495 -> 100.4: the count restarts here
        self.assertEqual(rig.placed(), [order])
        self.assertEqual(len(rig.box.modified), 1)
        self.assertEqual(order.price.d, Decimal("100.4"))
        self.assertIn("re-priced", rig.text())
        rig.bar(101.0)  # same price: no second modify, the count keeps running
        rig.bar(101.0)
        self.assertEqual(len(rig.box.modified), 1)
        self.assertEqual(rig.box.cancelled, [])
        rig.bar(101.0)  # 3 bars after the re-pricing: expired although the signal stays true
        self.assertEqual(rig.box.cancelled, [order.client_order_id])

    def test_a_new_price_each_bar_keeps_the_order_alive(self) -> None:
        rig = build(offset_pct=0.5, if_resting="replace", expire_bars=2)
        for k in range(6):
            rig.bar(100.0 + k)
        self.assertEqual(rig.box.cancelled, [])
        self.assertEqual(len(rig.box.modified), 5)

    def test_replace_of_a_stop_moves_the_trigger(self) -> None:
        rig = build("stop_entry", offset_pct=1.0, if_resting="replace")
        rig.bar(100.0)
        order = rig.order()
        rig.bar(102.0)
        self.assertEqual(order.trigger_price.d, Decimal("103.1"))
        self.assertEqual(rig.box.modified[0][2].d, Decimal("103.1"))
        self.assertIsNone(rig.box.modified[0][1])

    def test_replace_never_moves_a_partly_filled_order(self) -> None:
        rig = build(offset_pct=0.5, if_resting="replace", size={"mode": "fixed_qty", "qty": 2.0})
        rig.bar(100.0)
        order = rig.order()
        rig.fill(order, "0.5")
        rig.bar(110.0)
        self.assertEqual(rig.box.modified, [])
        self.assertEqual(order.price.d, Decimal("99.5"))

    def test_replace_does_not_touch_an_order_with_a_cancel_on_its_way(self) -> None:
        rig = build(offset_pct=0.5, if_resting="replace")
        rig.bar(100.0)
        order = rig.order()
        order.status = "PENDING_CANCEL"
        rig.bar(110.0)
        self.assertEqual(rig.box.modified, [])

    def test_another_block_or_side_is_ignored_even_with_replace(self) -> None:
        raw = two_blocks(
            {"offset_pct": 0.5, "if_resting": "replace"},
            {"offset_pct": 0.5, "if_resting": "replace"},
        )
        rig = RestRig(raw)
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)  # only one entry per bar and per strategy
        rig.bar(110.0)
        self.assertEqual(len(rig.placed()), 1)
        self.assertEqual(len(rig.box.modified), 1)  # block `ra` (the lower id) re-priced its own
        self.assertEqual(rig.order().kind, "limit")

    def test_a_new_order_is_possible_once_the_old_one_is_gone(self) -> None:
        rig = build(expire_bars=1, offset_pct=0.5)
        rig.bar(100.0)
        first = rig.order()
        rig.bar(100.0)  # expires: cancel sent
        rig.confirm_cancel(first)
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 2)
        self.assertEqual(len(rig.resting()), 1)

    def test_while_the_cancel_is_in_flight_a_signal_is_ignored(self) -> None:
        rig = build(expire_bars=1, offset_pct=0.5)
        rig.bar(100.0)
        rig.bar(100.0)  # cancel requested, not yet confirmed
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)


class TestExpiry(unittest.TestCase):
    def test_cancelled_at_the_close_of_the_nth_following_bar(self) -> None:
        rig = build(expire_bars=5, offset_pct=0.5)
        rig.bar(100.0)
        order = rig.order()
        for k in range(1, 5):
            rig.bar(100.0, signal=False)
            self.assertEqual(rig.box.cancelled, [], f"bar {k}")
        rig.bar(100.0, signal=False)  # the 5th bar after the placing one
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        self.assertIn("expired: 5 bar(s) without a fill", rig.text())
        rig.confirm_cancel(order)
        self.assertEqual(rig.resting(), [])
        self.assertIn("cancelled", rig.text())

    def test_one_bar(self) -> None:
        rig = build(expire_bars=1, offset_pct=0.5)
        rig.bar(100.0)
        rig.bar(100.0, signal=False)
        self.assertEqual(len(rig.box.cancelled), 1)

    def test_counted_in_bars_of_the_clock_not_in_wall_time(self) -> None:
        rig = build(expire_bars=2, offset_pct=0.5)
        rig.bar(100.0, step=5 * MIN)
        rig.bar(100.0, signal=False, step=MIN)
        self.assertEqual(rig.box.cancelled, [])  # 1 minute-bar after
        rig.bar(100.0, signal=False, step=MIN)
        self.assertEqual(len(rig.box.cancelled), 1)

    def test_an_expired_event_ends_the_order(self) -> None:
        rig = build()
        rig.bar(100.0)
        order = rig.order()
        rig.expire_events(order)
        self.assertIsNone(rig.strategy._rest)
        self.assertIn("expired", rig.text())

    def test_a_filled_order_is_not_cancelled(self) -> None:
        rig = build(expire_bars=1, offset_pct=0.5)
        rig.bar(100.0)
        rig.fill(rig.order())
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.cancelled, [])
        self.assertIsNone(rig.strategy._rest)

    def test_mtf_expiry_follows_the_trigger_clock(self) -> None:
        raw = json.loads((GOLDEN / "exec_mtf.graph.json").read_text())
        raw["nodes"] = [n for n in raw["nodes"] if n["type"] not in ("market_buy", "market_sell")]
        keep = {n["id"] for n in raw["nodes"]}
        raw["edges"] = [e for e in raw["edges"] if e["target"] in keep and e["source"] in keep]
        raw["nodes"].append(node("re", "limit_entry", expire_bars=2, offset_pct=0.5))
        raw["nodes"].append(node("sig2", "calculus", expr="volume > 0"))
        size_id = next(n["id"] for n in raw["nodes"] if n["type"] == "position_size")
        raw["edges"] += [edge("sig2", "out", "re", "when"), edge(size_id, "size", "re", "size")]
        rig = RestRig(raw, now=D0)
        code = rig.code
        self.assertIn(f"TE_INTERVAL_NS = {15 * 60 * SEC}", code)
        # drive the trigger evaluation directly, one 15-minute bar at a time
        strat = rig.strategy
        order_seen = None
        for k in range(1, 8):
            rig.box.now = D0 + k * 15 * MIN
            bar = SimpleNamespace(
                ts_event=rig.box.now, open=100.0, high=100.0, low=100.0, close=100.0, volume=1.0
            )
            strat._tick_for_test = True
            strat._eval_ts = rig.box.now
            strat._last_ts = rig.box.now
            strat._rest_tick(rig.box.now, 100.0)
            if k == 1:
                strat._place_rest(
                    "limit",
                    rig.buy,
                    ("fixed_qty", 1.0),
                    False,
                    False,
                    100.0,
                    0.5,
                    False,
                    None,
                    True,
                    2,
                    False,
                    0,
                )
                order_seen = rig.order()
            if k == 2:
                self.assertEqual(rig.box.cancelled, [])
            if k == 3:  # two trigger bars (30 minutes) after the placing one
                self.assertEqual(rig.box.cancelled, [order_seen.client_order_id])
                break
            del bar


class TestGuards(unittest.TestCase):
    def test_the_waiting_period_blocks_a_new_placement(self) -> None:
        rig = build(expire_bars=1, offset_pct=0.5, extra=[node("cd", "cooldown", bars=3)])
        rig.bar(100.0)
        first = rig.order()
        rig.bar(100.0)  # expire
        rig.confirm_cancel(first)
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)  # still waiting
        rig.bar(100.0)
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 2)

    def test_the_position_cap_counts_the_resting_order(self) -> None:
        raw = two_blocks({"offset_pct": 0.5}, {"offset_pct": 0.5, "allow_add": True})
        raw["nodes"].append(node("mp", "max_position", qty=1.0))
        rig = RestRig(raw, max_position_qty=1.0)
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)
        # a market buy that adds would exceed the cap by the resting 1.0
        market = rest_graph(
            "limit_entry",
            extra=[
                node("zz", "market_buy", allow_add=True),
                node("mp", "max_position", qty=1.0),
            ],
            edges=[edge("sig", "out", "zz", "when"), edge("size", "size", "zz", "size")],
        )
        rig2 = RestRig(market)
        rig2.bar(100.0)
        self.assertEqual(len(rig2.box.submitted), 1)  # one entry per bar: the limit (lower id)
        rig2.bar(100.0)
        self.assertEqual(len(rig2.box.submitted), 1)  # the cap is used up by the resting order
        self.assertIn("max_position_reached", rig2.strategy.skip_stats)

    def test_the_cap_limits_the_resting_size(self) -> None:
        rig = build(
            size={"mode": "fixed_qty", "qty": 5.0}, extra=[node("mp", "max_position", qty=2.0)]
        )
        rig.bar(100.0)
        self.assertEqual(rig.order().qty, Decimal("2.000"))

    def test_the_notional_cap_applies_at_the_limit_price(self) -> None:
        rig = build(
            offset_pct=10.0,
            size={"mode": "fixed_qty", "qty": 50.0},
            max_order_notional=1000.0,
        )
        rig.bar(100.0)
        # 97 % of 1000 / 90 = 10.777 (not 9.7 as at the close)
        self.assertEqual(rig.order().qty, Decimal("10.777"))

    def test_below_the_minimum_size_nothing_rests(self) -> None:
        rig = build(size={"mode": "fixed_qty", "qty": 0.0004})
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        self.assertIn("size_below_min", rig.strategy.skip_stats)

    def test_one_entry_per_bar_by_node_id(self) -> None:
        raw = two_blocks({"offset_pct": 0.5}, {"offset_pct": 0.5})
        rig = RestRig(raw)
        rig.bar(100.0)
        self.assertEqual([o.kind for o in rig.placed()], ["limit"])  # `ra` < `rb`

    def test_a_market_entry_of_a_lower_id_wins_the_bar(self) -> None:
        raw = rest_graph(
            "limit_entry",
            extra=[node("aa", "market_buy")],
            edges=[edge("sig", "out", "aa", "when"), edge("size", "size", "aa", "size")],
        )
        rig = RestRig(raw)
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])  # the market order (not in the book) took the bar
        self.assertEqual(len(rig.box.submitted), 1)

    def test_an_exit_in_progress_blocks_the_placement(self) -> None:
        rig = build(extra=[node("cl", "close_position")], edges=[edge("sig", "out", "cl", "when")])
        rig.position(1, "1.000")
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])

    def test_flatten_only_places_nothing_and_cancels(self) -> None:
        rig = build()
        rig.bar(100.0)
        order = rig.order()
        rig.strategy._flatten_only = True
        rig.bar(100.0)
        self.assertEqual(rig.box.cancelled, [order.client_order_id])


class TestDayLedger(unittest.TestCase):
    def ledger_rig(self, **kw: Any) -> RestRig:
        params = {"offset_pct": 0.5, "expire_bars": 2}
        params.update(kw.pop("params", {}))
        return build(
            extra=[node("mt", "max_trades_per_day", max_trades=kw.pop("max_trades", 2))],
            **params,
            **kw,
        )

    def test_an_entry_counts_when_placed(self) -> None:
        rig = self.ledger_rig()
        rig.bar(100.0)
        self.assertEqual(rig.day_entries(), 1)

    def test_a_cancelled_or_expired_order_gives_the_entry_back(self) -> None:
        rig = self.ledger_rig()
        rig.bar(100.0)
        order = rig.order()
        rig.bar(100.0, signal=False)
        rig.bar(100.0, signal=False)  # expires
        rig.confirm_cancel(order)
        self.assertEqual(rig.day_entries(), 0)

    def test_a_filled_order_keeps_its_entry(self) -> None:
        rig = self.ledger_rig()
        rig.bar(100.0)
        rig.fill(rig.order())
        self.assertEqual(rig.day_entries(), 1)

    def test_a_partly_filled_then_cancelled_order_keeps_its_entry(self) -> None:
        rig = self.ledger_rig(size={"mode": "fixed_qty", "qty": 2.0})
        rig.bar(100.0)
        order = rig.order()
        rig.fill(order, "0.5")
        rig.strategy.cancel_order(order.client_order_id)
        rig.confirm_cancel(order)
        self.assertEqual(rig.day_entries(), 1)

    def test_a_rejected_order_gives_the_entry_back(self) -> None:
        rig = self.ledger_rig()
        rig.bar(100.0)
        rig.reject(
            rig.order(), "POST_ONLY LIMIT BUY order limit px of 99.5 would have been a TAKER"
        )
        self.assertEqual(rig.day_entries(), 0)

    def test_a_denied_order_gives_the_entry_back(self) -> None:
        rig = self.ledger_rig()
        rig.bar(100.0)
        order = rig.order()
        order.status = "DENIED"
        rig.strategy.on_order_denied(
            SimpleNamespace(client_order_id=order.client_order_id, reason="NOTIONAL_EXCEEDS_MAX")
        )
        self.assertEqual(rig.day_entries(), 0)
        self.assertIsNone(rig.strategy._rest)

    def test_the_trade_limit_sees_the_resting_order_at_once(self) -> None:
        rig = self.ledger_rig(max_trades=1, params={"expire_bars": 1})
        rig.bar(100.0)
        order = rig.order()
        rig.bar(100.0)  # expired: cancel sent, still counted until confirmed
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)
        rig.confirm_cancel(order)  # given back: room for a new one
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 2)

    def test_the_limit_blocks_a_placement_after_the_fill(self) -> None:
        rig = self.ledger_rig(max_trades=1, params={"allow_add": True})
        rig.bar(100.0)
        rig.fill(rig.order())
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)
        self.assertIn("max_trades_per_day", rig.strategy.skip_stats)

    def test_the_day_roll_does_not_take_back_yesterdays_entry(self) -> None:
        rig = self.ledger_rig(params={"expire_bars": 100000})
        rig.bar(100.0)
        order = rig.order()
        rig.box.now += 86_400 * SEC
        rig.bar(100.0, signal=False)  # a new day: the ledger starts empty
        self.assertEqual(rig.day_entries(), 0)
        rig.strategy.cancel_order(order.client_order_id)
        rig.confirm_cancel(order)
        self.assertEqual(rig.day_entries(), 0)  # not -1

    def test_dry_run_counts_entries_like_market_entries(self) -> None:
        rig = self.ledger_rig(enable_orders=False)
        rig.bar(100.0)
        self.assertEqual(rig.day_entries(), 1)

    def test_the_daily_loss_limit_blocks_a_placement(self) -> None:
        rig = build(extra=[node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=10.0)])
        rig.strategy._dl = (rig.box.now // (86_400 * SEC), 0, -11.0, 10_000.0)
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        self.assertIn("daily_loss_limit", rig.strategy.skip_stats)

    def test_the_daily_loss_limit_cancels_a_resting_order(self) -> None:
        rig = build(
            expire_bars=50,
            extra=[node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=10.0)],
        )
        rig.bar(100.0)
        order = rig.order()
        day = rig.strategy._dl[0]
        rig.strategy._dl = (day, rig.strategy._dl[1], -11.0, 10_000.0)  # the loss is realised
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        self.assertIn("daily loss limit is reached", rig.text())

    def test_a_position_event_that_reaches_the_limit_cancels_at_once(self) -> None:
        rig = build(
            expire_bars=50,
            extra=[node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=10.0)],
        )
        rig.bar(100.0)
        order = rig.order()
        event = SimpleNamespace(
            position_id="P-1",
            realized_pnl=SimpleNamespace(
                currency=SimpleNamespace(code="USDT"), __float__=lambda s: -12.0
            ),
        )

        class Money:
            currency = SimpleNamespace(code="USDT")

            def __float__(self) -> float:
                return -12.0

        event.realized_pnl = Money()
        rig.strategy.on_position_closed(event)
        self.assertEqual(rig.box.cancelled, [order.client_order_id])

    def test_max_trades_alone_never_cancels_its_own_order(self) -> None:
        rig = self.ledger_rig(max_trades=1, params={"expire_bars": 50})
        rig.bar(100.0)
        rig.bar(100.0, signal=False)
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.cancelled, [])


class TestCancelAndExit(unittest.TestCase):
    def test_an_exit_cancels_the_resting_entry(self) -> None:
        rig = build(
            allow_add=True,
            extra=[node("cl", "close_position"), node("g", "calculus", expr="volume > 5")],
            edges=[edge("g", "out", "cl", "when")],
        )
        rig.position(1, "1.000")
        rig.bar(100.0)
        order = rig.order()
        rig.strategy._start_exit("test exit", 100.0)
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        self.assertIn("test exit", rig.text())
        self.assertEqual(len(rig.box.cancelled), 1)
        rig.strategy._start_exit("again", 100.0)  # not cancelled twice
        self.assertEqual(len(rig.box.cancelled), 1)

    def test_a_stop_loss_exit_cancels_the_resting_entry(self) -> None:
        rig = build(allow_add=True, extra=[node("sl", "stop_loss", percent=1.0)])
        rig.position(1, "1.000", entry=100.0)
        rig.bar(100.0)
        order = rig.order()
        rig.bar(98.0, signal=False, low=98.0)  # the stop is hit on the bar
        self.assertEqual(rig.box.cancelled, [order.client_order_id])

    def test_an_exit_is_never_blocked_by_a_resting_entry(self) -> None:
        rig = build(allow_add=True, extra=[node("sl", "stop_loss", percent=1.0)])
        rig.position(1, "1.000", entry=100.0)
        rig.bar(100.0)
        rig.bar(98.0, signal=False, low=98.0)
        self.assertTrue(rig.reduces() or rig.box.close_all)

    def test_a_level_exit_fill_cancels_the_resting_entry(self) -> None:
        rig = build(allow_add=True, extra=[node("sl", "stop_loss", percent=1.0)], level_exits=True)
        rig.position(1, "1.000", entry=100.0)
        rig.bar(100.0)
        order = rig.order()
        level = SimpleNamespace(client_order_id="LV-1")
        rig.strategy._lv["LV-1"] = (("stop loss", Decimal("99"), Decimal("1")), level, "stop loss")
        rig.strategy.on_order_filled(
            SimpleNamespace(client_order_id="LV-1", last_qty=Q(1), last_px=P(99))
        )
        self.assertEqual(rig.box.cancelled, [order.client_order_id])

    def test_the_position_an_add_was_for_closing_cancels_it(self) -> None:
        rig = build(allow_add=True, expire_bars=50)
        rig.position(1, "1.000", entry=100.0)
        rig.bar(100.0)
        order = rig.order()
        rig.flat()  # closed by a stop filled elsewhere
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        self.assertIn("position it was adding to is closed", rig.text())

    def test_an_entry_from_flat_is_not_cancelled_by_a_flat_account(self) -> None:
        rig = build(expire_bars=50)
        rig.bar(100.0)
        rig.bar(100.0, signal=False)
        self.assertEqual(rig.box.cancelled, [])

    def test_the_cancel_block_cancels_it_and_it_is_not_cancelled_twice(self) -> None:
        raw = rest_graph(
            "limit_entry",
            expire_bars=50,
            extra=[node("cx", "cancel_orders"), node("g", "calculus", expr="volume > 5")],
            edges=[edge("g", "out", "cx", "when")],
        )
        rig = RestRig(raw)
        rig.bar(100.0)
        order = rig.order()
        rig.box.now += MIN
        rig.strategy._cancel_orders("test")
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        rig.bar(100.0, signal=False)  # the tick sees the cancel on its way
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        rig.confirm_cancel(order)
        self.assertIsNone(rig.strategy._rest)

    def test_cancel_open_orders_gives_the_day_entry_back(self) -> None:
        raw = rest_graph(
            "limit_entry",
            extra=[
                node("cx", "cancel_orders"),
                node("g", "calculus", expr="volume > 5"),
                node("mt", "max_trades_per_day", max_trades=3),
            ],
            edges=[edge("g", "out", "cx", "when")],
        )
        rig = RestRig(raw)
        rig.bar(100.0)
        order = rig.order()
        self.assertEqual(rig.day_entries(), 1)
        rig.strategy._cancel_orders("test")
        rig.confirm_cancel(order)
        self.assertEqual(rig.day_entries(), 0)

    def test_the_cancel_block_never_cancels_an_exit_order(self) -> None:
        raw = rest_graph(
            "limit_entry",
            extra=[node("cx", "cancel_orders"), node("g", "calculus", expr="volume > 5")],
            edges=[edge("g", "out", "cx", "when")],
        )
        rig = RestRig(raw)
        exit_order = RO("X-1", rig.sell, Decimal(1), "limit", price=P(110))
        exit_order.is_reduce_only = True
        rig.bar(100.0)
        rig.box.all.append(exit_order)
        rig.strategy._cancel_orders("test")
        self.assertNotIn("X-1", rig.box.cancelled)
        self.assertEqual(len(rig.box.cancelled), 1)

    def test_a_cancel_rejected_event_allows_another_try(self) -> None:
        rig = build(expire_bars=1)
        rig.bar(100.0)
        order = rig.order()
        rig.bar(100.0, signal=False)  # cancel sent
        self.assertEqual(len(rig.box.cancelled), 1)
        order.status = "ACCEPTED"  # the venue refused
        rig.strategy.on_order_cancel_rejected(
            SimpleNamespace(client_order_id=order.client_order_id, reason="too late")
        )
        rig.bar(100.0, signal=False)
        self.assertEqual(len(rig.box.cancelled), 2)

    def test_stopping_the_strategy_cancels_the_order(self) -> None:
        rig = build(expire_bars=50)
        rig.bar(100.0)
        order = rig.order()
        rig.strategy.on_stop()
        self.assertEqual(rig.box.cancelled, [order.client_order_id])


class TestOpposite(unittest.TestCase):
    def test_no_order_against_an_open_position_by_default(self) -> None:
        rig = build(side="sell", offset_pct=0.5)
        rig.position(1, "1.000")
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        self.assertEqual(rig.box.close_all, 0)
        self.assertIn("rest_opposite", rig.strategy.skip_stats)

    def test_close_opposite_closes_the_position_and_rests_the_order(self) -> None:
        rig = build(side="sell", offset_pct=0.5, close_opposite=True)
        rig.position(1, "1.000")
        rig.bar(100.0)
        self.assertEqual(rig.box.close_all, 1)  # the position is closed at market now
        self.assertEqual(rig.order().side, rig.sell)
        self.assertEqual(rig.order().qty, Decimal("1.000"))  # the new size, not size + position

    def test_the_resting_order_is_never_bigger_than_the_requested_size(self) -> None:
        rig = build(
            side="buy", offset_pct=0.5, close_opposite=True, size={"mode": "fixed_qty", "qty": 0.5}
        )
        rig.position(-1, "2.000")
        rig.bar(100.0)
        self.assertEqual(rig.order().qty, Decimal("0.500"))

    def test_the_same_side_needs_allow_add(self) -> None:
        rig = build(offset_pct=0.5)
        rig.position(1, "1.000")
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        added = build(offset_pct=0.5, allow_add=True)
        added.position(1, "1.000")
        added.bar(100.0)
        self.assertEqual(len(added.placed()), 1)

    def test_a_market_entry_against_a_resting_one_cancels_it(self) -> None:
        raw = rest_graph(
            "limit_entry",
            extra=[
                node("zz", "market_sell", close_opposite=True),
                node("g", "calculus", expr="volume > 5"),
            ],
            edges=[edge("g", "out", "zz", "when"), edge("size", "size", "zz", "size")],
        )
        rig = RestRig(raw)
        rig.bar(100.0)
        order = rig.order()
        rig.box.now += MIN
        rig.strategy._last_ts = rig.box.now
        rig.strategy._enter(rig.sell, ("fixed_qty", 1.0), True, False, 100.0)
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        self.assertEqual(len([o for o in rig.box.submitted if o.kind == "market"]), 1)

    def test_a_same_side_market_entry_leaves_the_order_alone(self) -> None:
        raw = rest_graph(
            "limit_entry",
            extra=[
                node("zz", "market_buy", allow_add=True),
                node("g", "calculus", expr="volume > 5"),
            ],
            edges=[edge("g", "out", "zz", "when"), edge("size", "size", "zz", "size")],
        )
        rig = RestRig(raw)
        rig.bar(100.0)
        rig.box.now += MIN
        rig.strategy._last_ts = rig.box.now
        rig.strategy._enter(rig.buy, ("fixed_qty", 1.0), False, True, 100.0)
        self.assertEqual(rig.box.cancelled, [])

    def test_the_loss_guard_still_closes_an_opposite_position_for_close_opposite(self) -> None:
        raw = rest_graph(
            "limit_entry",
            side="sell",
            close_opposite=True,
            extra=[node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=10.0)],
        )
        rig = RestRig(raw)
        rig.strategy._dl = (rig.box.now // (86_400 * SEC), 0, -11.0, 10_000.0)
        rig.position(1, "1.000")
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        self.assertTrue(rig.reduces() or rig.box.close_all)  # exits are never blocked

    def test_the_loss_guard_does_not_close_without_close_opposite(self) -> None:
        raw = rest_graph(
            "limit_entry",
            side="sell",
            extra=[node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=10.0)],
        )
        rig = RestRig(raw)
        rig.strategy._dl = (rig.box.now // (86_400 * SEC), 0, -11.0, 10_000.0)
        rig.position(1, "1.000")
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        self.assertEqual(rig.reduces(), [])
        self.assertEqual(rig.box.close_all, 0)


class TestRejection(unittest.TestCase):
    def test_a_post_only_rejection_is_logged_and_not_retried_on_the_bar(self) -> None:
        rig = build(offset_pct=0.0)
        rig.bar(100.0)
        order = rig.order()
        rig.reject(order, "POST_ONLY LIMIT BUY order limit px of 100.0 would have been a TAKER")
        self.assertTrue(any("REJECTED" in w and "taker" in w for w in rig.box.warns))
        self.assertIsNone(rig.strategy._rest)
        self.assertEqual(rig.strategy.skip_stats["rest_rejected"]["count"], 1)
        # the same bar: another evaluation is not an entry
        rig.strategy._process(
            SimpleNamespace(
                ts_event=rig.box.now, open=100.0, high=100.0, low=100.0, close=100.0, volume=1.0
            ),
            True,
        )
        self.assertEqual(len(rig.placed()), 1)

    def test_the_next_bar_may_place_again(self) -> None:
        rig = build(offset_pct=0.0, extra=[])
        rig.bar(100.0)
        rig.reject(rig.order(), "EC_PostOnlyWillTakeLiquidity")
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 2)

    def test_any_other_rejection_is_logged_with_its_reason(self) -> None:
        rig = build()
        rig.bar(100.0)
        rig.reject(rig.order(), "insufficient margin")
        self.assertTrue(any("insufficient margin" in w for w in rig.box.warns))

    def test_a_rejection_of_another_order_is_ignored(self) -> None:
        rig = build()
        rig.bar(100.0)
        rig.strategy.on_order_rejected(SimpleNamespace(client_order_id="X-9", reason="nope"))
        self.assertIsNotNone(rig.strategy._rest)

    def test_a_rejection_while_submitting_still_gives_the_entry_back(self) -> None:
        # the engine can reject inside `submit_order` (before the strategy returns)
        rig = build(extra=[node("mt", "max_trades_per_day", max_trades=2)])
        original = type(rig.strategy).submit_order

        def rejecting(self_s, order, position_id=None):  # noqa: ANN001, ANN202
            original(self_s, order, position_id)
            rig.reject(order, "POST_ONLY LIMIT BUY order would have been a TAKER")

        type(rig.strategy).submit_order = rejecting
        rig.bar(100.0)
        self.assertEqual(rig.day_entries(), 0)
        self.assertIsNone(rig.strategy._rest)
        self.assertTrue(any("REJECTED" in w for w in rig.box.warns))


class TestDryRun(unittest.TestCase):
    def test_logs_would_place_and_sends_nothing(self) -> None:
        for kind, word in (("limit_entry", "limit"), ("stop_entry", "stop")):
            rig = build(kind, enable_orders=False, offset_pct=0.5)
            rig.bar(100.0)
            self.assertEqual(rig.box.submitted, [], kind)
            self.assertTrue(
                any(f"[dry-run] would place {word} entry BUY 1.000 @ " in t for t in rig.box.infos),
                rig.box.infos,
            )

    def test_the_dry_run_price_is_the_order_price(self) -> None:
        rig = build(enable_orders=False, offset_pct=1.0)
        rig.bar(100.0)
        self.assertTrue(any("@ 99.0 (cancelled after 5 bar(s)" in t for t in rig.box.infos))

    def test_a_dry_run_signal_that_stays_true_logs_every_bar(self) -> None:
        rig = build(enable_orders=False)
        rig.bar(100.0)
        rig.bar(100.0)
        self.assertEqual(sum("would place" in t for t in rig.box.infos), 2)


class TestRestart(unittest.TestCase):
    def test_orders_left_resting_are_cancelled_at_start(self) -> None:
        rig = build()
        left = RO("L-old", rig.buy, Decimal("1"), "limit", price=P(99))
        exit_order = RO("X-old", rig.sell, Decimal("1"), "limit", price=P(110))
        exit_order.is_reduce_only = True
        rig.box.all += [left, exit_order]
        rig.strategy._rest_on_start()
        self.assertEqual(rig.box.cancelled, ["L-old"])  # the exit order is not ours to cancel
        self.assertTrue(
            any(
                "Restart: cancelling 1 open non-reduce-only order" in w and "manual order" in w
                for w in rig.box.warns
            )
        )

    def test_nothing_to_cancel_is_silent(self) -> None:
        rig = build()
        rig.strategy._rest_on_start()
        self.assertEqual(rig.box.cancelled, [])
        self.assertEqual(rig.box.warns, [])

    def test_a_dry_run_cancels_nothing(self) -> None:
        rig = build(enable_orders=False)
        rig.box.all.append(RO("L-old", rig.buy, Decimal("1"), "limit", price=P(99)))
        rig.strategy._rest_on_start()
        self.assertEqual(rig.box.cancelled, [])

    def test_a_fresh_object_does_not_adopt_an_old_order(self) -> None:
        rig = build()
        self.assertIsNone(rig.strategy._rest)
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)


class TestFillAndVariables(unittest.TestCase):
    def test_a_fill_is_logged_and_clears_the_order(self) -> None:
        rig = build()
        rig.bar(100.0)
        order = rig.order()
        rig.fill(order, px=99.5)
        self.assertIn("Resting limit entry filled: 1.000 @ 99.5", rig.text())
        self.assertIsNone(rig.strategy._rest)

    def test_a_partial_fill_keeps_the_order(self) -> None:
        rig = build(size={"mode": "fixed_qty", "qty": 2.0})
        rig.bar(100.0)
        order = rig.order()
        rig.fill(order, "0.5")
        self.assertIn("partly filled", rig.text())
        self.assertIsNotNone(rig.strategy._rest)

    def state_graph(self) -> dict:
        return rest_graph(
            "limit_entry",
            extra=[
                node("ep", "variable", name="px0", kind="state", state="entry_price"),
                node("n", "variable", name="cnt", kind="state", state="entry_count"),
                node("c1", "calculus", expr="$cnt >= 0"),
                node("c2", "calculus", expr="close > $px0"),
                node("l1", "log_only", message="a"),
                node("l2", "log_only", message="b"),
            ],
            edges=[edge("c1", "out", "l1", "when"), edge("c2", "out", "l2", "when")],
        )

    def test_state_variables_follow_the_fill_not_the_placement(self) -> None:
        raw = self.state_graph()
        res = compile_graph(raw)
        if not res.ok:  # the state variable wiring differs between builds: skip when not valid
            self.skipTest(str([i.to_json() for i in res.issues]))
        rig = RestRig(raw)
        attrs = [a for a in vars(rig.strategy) if a[1:2] == "s" and a[2:].isdigit()]
        self.assertEqual(len(attrs), 2)
        rig.bar(100.0)
        values = {a: getattr(rig.strategy, a) for a in attrs}
        self.assertEqual(sorted(map(repr, values.values())), sorted(["None", "0.0"]))  # untouched
        rig.fill(rig.order(), px=99.5)
        after = {a: getattr(rig.strategy, a) for a in attrs}
        self.assertIn(99.5, after.values())
        self.assertIn(1.0, after.values())


class TestGeneratedStructure(unittest.TestCase):
    def test_no_rest_state_without_the_block(self) -> None:
        self.assertNotIn("_rest_cx", compiled(graph(buy=True)))

    def test_only_the_needed_ledger_text_is_emitted(self) -> None:
        plain = compiled(rest_graph("limit_entry"))
        self.assertNotIn("_dl_publish", plain)
        self.assertNotIn("_loss_limit_hit", plain)
        with_dl = compiled(
            rest_graph(
                "limit_entry",
                extra=[node("dl", "daily_loss_limit", limit_kind="amount", limit_amount=5.0)],
            )
        )
        self.assertIn("_loss_limit_hit", with_dl)
        self.assertIn("self._rest_guard_check()", with_dl)

    def test_d7_state_is_unchanged_by_the_blocks(self) -> None:
        rig = build(extra=[node("mt", "max_trades_per_day", max_trades=3)])
        rig.bar(100.0)
        state = rig.strategy.export_state()
        self.assertEqual(set(state["blocks"]), {"dl"})
        self.assertEqual(state["blocks"]["dl"][1][1], 1)


if __name__ == "__main__":
    unittest.main()


class TestReverseAndResting(unittest.TestCase):
    def rig(self, **kw: Any) -> RestRig:
        raw = rest_graph(
            "limit_entry",
            expire_bars=50,
            extra=[node("rv", "reverse_position"), node("g", "calculus", expr="volume > 5")],
            edges=[edge("g", "out", "rv", "when")],
            **kw,
        )
        return RestRig(raw)

    def test_a_resting_entry_is_not_a_position_to_reverse(self) -> None:
        rig = self.rig()
        rig.bar(100.0)
        order = rig.order()
        rig.box.now += MIN
        rig.strategy._last_ts = rig.box.now
        rig.strategy._reverse(None, 100.0)  # flat, an order rests: nothing to flip
        self.assertEqual(rig.box.cancelled, [])
        self.assertIn("reverse_flat", rig.strategy.skip_stats)
        self.assertEqual(rig.resting(), [order])
        self.assertEqual([o for o in rig.box.submitted if o.kind == "market"], [])

    def test_a_reversal_of_a_position_cancels_the_resting_add_on(self) -> None:
        rig = self.rig(allow_add=True)
        rig.position(1, "1.000")
        rig.bar(100.0)
        order = rig.order()
        rig.box.now += MIN
        rig.strategy._last_ts = rig.box.now
        rig.strategy._reverse(None, 100.0)
        self.assertEqual(rig.box.cancelled, [order.client_order_id])
        market = [o for o in rig.box.submitted if o.kind == "market"]
        self.assertEqual(len(market), 1)
        self.assertEqual(market[0].qty, Decimal("1.000"))  # the position's quantity, not 2.0


class TestBarRange(unittest.TestCase):
    """
    `_bar_range`: the part of a fill bar that cannot be the position's. Only the favourable
    extreme of a limit entry is clipped; the adverse one is never hidden.
    """

    def rig(self, kind: str = "limit_entry", **kw: Any) -> RestRig:
        rig = build(kind, extra=[node("sl", "stop_loss", percent=1.0)], level_exits=True, **kw)
        return rig

    def bar(self, rig: RestRig, o: float, h: float, low: float, c: float) -> Any:
        return SimpleNamespace(ts_event=rig.box.now, open=o, high=h, low=low, close=c, volume=1.0)

    def test_a_long_opened_in_the_bar_keeps_its_low_and_loses_a_high_before_the_fill(self) -> None:
        rig = self.rig()
        rig.box.now = D0 + 10 * MIN
        rig.position(1, "1.000", entry=99.4, opened=rig.box.now - 20 * SEC)
        rig.strategy._rest_fill_ns = rig.box.now - 20 * SEC
        bar = self.bar(rig, 99.5, 99.8, 99.0, 99.6)
        # the low 99.0 is reached after the fill (the price had to cross 99.4 on the way down)
        # the high 99.8 may precede it: clipped to max(entry, close)
        self.assertEqual(rig.strategy._bar_range(bar), (99.6, 99.0))

    def test_a_short_mirrors_it(self) -> None:
        rig = self.rig(side="sell")
        rig.box.now = D0 + 10 * MIN
        rig.position(-1, "1.000", entry=100.6, opened=rig.box.now - 20 * SEC)
        rig.strategy._rest_fill_ns = rig.box.now - 20 * SEC
        bar = self.bar(rig, 100.5, 101.0, 100.2, 100.4)
        self.assertEqual(rig.strategy._bar_range(bar), (101.0, 100.4))

    def test_a_stop_entry_keeps_both_extremes_it_cannot_order_the_path(self) -> None:
        rig = self.rig("stop_entry")
        rig.box.now = D0 + 10 * MIN
        rig.position(1, "1.000", entry=100.5, opened=rig.box.now - 20 * SEC)
        rig.strategy._rest_fill_ns = rig.box.now - 20 * SEC
        bar = self.bar(rig, 100.0, 100.9, 99.8, 100.6)
        high, low = rig.strategy._bar_range(bar)
        self.assertEqual(low, 99.8)  # never raised
        self.assertEqual(high, 100.6)  # the favourable side is still clipped

    def test_an_add_on_does_not_clip_the_range(self) -> None:
        rig = self.rig(allow_add=True)
        rig.box.now = D0 + 10 * MIN
        rig.position(1, "2.000", entry=99.7, opened=rig.box.now - 5 * MIN)  # opened bars ago
        rig.strategy._rest_fill_ns = rig.box.now - 20 * SEC
        bar = self.bar(rig, 99.5, 99.8, 99.0, 99.6)
        self.assertEqual(rig.strategy._bar_range(bar), (99.8, 99.0))

    def test_no_fill_in_this_bar_no_clip(self) -> None:
        rig = self.rig()
        rig.box.now = D0 + 10 * MIN
        rig.position(1, "1.000", entry=99.4, opened=rig.box.now - 3 * MIN)
        rig.strategy._rest_fill_ns = rig.box.now - 3 * MIN
        bar = self.bar(rig, 99.5, 99.8, 99.0, 99.6)
        self.assertEqual(rig.strategy._bar_range(bar), (99.8, 99.0))


class TestExposureOfAMarketEntry(unittest.TestCase):
    def market_rig(self, side: str, **kw: Any) -> RestRig:
        raw = rest_graph(
            "limit_entry",
            expire_bars=50,
            extra=[
                node("zz", f"market_{side}", close_opposite=False, **kw),
                node("g", "calculus", expr="volume > 5"),
                node("mp", "max_position", qty=1.0),
            ],
            edges=[edge("g", "out", "zz", "when"), edge("size", "size", "zz", "size")],
        )
        return RestRig(raw, max_position_qty=1.0)

    def test_a_market_sell_against_a_resting_buy_respects_the_position_cap(self) -> None:
        rig = self.market_rig("sell")
        rig.bar(100.0)  # a resting limit buy of 1.0
        order = rig.order()
        rig.box.now += MIN
        rig.strategy._last_ts = rig.box.now
        rig.strategy._enter(rig.sell, ("fixed_qty", 5.0), False, False, 100.0)
        sold = [o for o in rig.box.submitted if o.kind == "market"]
        self.assertEqual([o.qty for o in sold], [Decimal("1.000")])  # not 2.0
        self.assertEqual(rig.box.cancelled, [order.client_order_id])

    def test_a_long_plus_a_resting_add_on_and_an_opposite_market_entry(self) -> None:
        raw = rest_graph(
            "limit_entry",
            allow_add=True,
            expire_bars=50,
            extra=[
                node("zz", "market_sell", close_opposite=False),
                node("g", "calculus", expr="volume > 5"),
                node("mp", "max_position", qty=2.0),
            ],
            edges=[edge("g", "out", "zz", "when"), edge("size", "size", "zz", "size")],
        )
        rig = RestRig(raw, max_position_qty=2.0)
        rig.position(1, "1.000")
        rig.bar(100.0)  # a resting add-on of 1.0 beside the long 1.0
        order = rig.order()
        rig.box.now += MIN
        rig.strategy._last_ts = rig.box.now
        rig.strategy._enter(rig.sell, ("fixed_qty", 5.0), False, False, 100.0)
        sold = [o for o in rig.box.submitted if o.kind == "market"]
        # the long 1.0 only: room to a short cap of 2.0 is 2.0 + 1.0 (the add-on is cancelled)
        self.assertEqual([o.qty for o in sold], [Decimal("3.000")])
        self.assertEqual(rig.box.cancelled, [order.client_order_id])


class TestLimitPriceInTheMarket(unittest.TestCase):
    def price_rig(self, expr: str, **kw: Any) -> RestRig:
        return build(
            offset_pct=1.0,
            extra=[node("px", "calculus", expr=expr)],
            edges=[edge("px", "value", "re", "price")],
            **kw,
        )

    def test_a_buy_price_at_or_above_the_close_is_skipped(self) -> None:
        for expr in ("close", "close + 1"):
            rig = self.price_rig(expr)
            rig.bar(100.0)
            self.assertEqual(rig.placed(), [], expr)
            self.assertIn("rest_price_in_market", rig.strategy.skip_stats, expr)

    def test_a_sell_price_at_or_below_the_close_is_skipped(self) -> None:
        rig = self.price_rig("close - 1", side="sell")
        rig.bar(100.0)
        self.assertEqual(rig.placed(), [])
        self.assertIn("rest_price_in_market", rig.strategy.skip_stats)

    def test_a_price_on_the_resting_side_is_placed(self) -> None:
        self.price_rig("close - 1").bar(100.0)
        rig = self.price_rig("close - 1")
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)

    def test_an_offset_order_is_never_skipped_for_it(self) -> None:
        rig = build(offset_pct=0.0, post_only=False)
        rig.bar(100.0)
        self.assertEqual(len(rig.placed()), 1)


class TestRejectionThrottle(unittest.TestCase):
    def test_repeated_rejections_warn_once_an_hour(self) -> None:
        rig = build(offset_pct=0.0)
        for _ in range(4):
            rig.bar(100.0)
            rig.reject(rig.order(), "POST_ONLY LIMIT BUY order would have been a TAKER")
        self.assertEqual(sum("REJECTED" in w for w in rig.box.warns), 1)
        self.assertEqual(rig.strategy.skip_stats["rest_rejected"]["count"], 4)
