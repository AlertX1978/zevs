"""
Patch 2.7 "Live exits": the stop loss, take profit and armed trailing exit read the live Bybit MARK
price once a second instead of waiting for a bar to close.

These tests run the REAL generated module on a fake strategy (no engine, no node): `cache`, `clock`,
`log` and the order calls are replaced, so `on_mark_price`, the 1-second timer and the bar-close check
can be driven with plain numbers and a manual clock. The backtest side (level orders, fills at the
level) is tested in the backtester image: `platform/worker/tests/test_level_exits.py`.
"""

from __future__ import annotations

import ast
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

from platform_api.compiler import compile_graph, safety
from platform_api.compiler.codegen import COMPILER_VERSION

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
INST = "BTCUSDT-LINEAR.BYBIT"
SEC = 1_000_000_000
BAR_TYPE = f"{INST}-1-MINUTE-LAST-EXTERNAL"


def node(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def graph(
    *,
    sl: float | None = None,
    tp: float | None = None,
    trail: dict | None = None,
    instrument: str = INST,
    signal: bool = False,
    extra: list[dict] | None = None,
) -> dict:
    """
    Buy when flat (position_qty == 0), with the given risk blocks. `signal` wires a Calculus bool to
    the trailing exit's `arm` input.
    """
    nodes = [
        node("src", "bars", instrument_id=instrument, interval="1-MINUTE"),
        node("flat", "calculus", expr="position_qty == 0"),
        node("size", "position_size", mode="fixed_qty", qty=1.0),
        node("go", "market_buy", close_opposite=True),
    ]
    edges = [
        {"source": "flat", "source_port": "out", "target": "go", "target_port": "when"},
        {"source": "size", "source_port": "size", "target": "go", "target_port": "size"},
    ]
    if sl is not None:
        nodes.append(node("sl", "stop_loss", percent=sl))
    if tp is not None:
        nodes.append(node("tp", "take_profit", percent=tp))
    if trail is not None:
        nodes.append(node("trail", "armed_trailing_exit", **trail))
        if signal:
            nodes.append(node("sig", "calculus", expr="close > open"))
            edges.append(
                {"source": "sig", "source_port": "out", "target": "trail", "target_port": "arm"}
            )
    return {
        "schema_version": 1,
        "name": "live exits",
        "nodes": nodes + (extra or []),
        "edges": edges,
    }


def compiled(raw: dict) -> str:
    result = compile_graph(raw)
    assert result.ok, result.issues
    return result.code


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
        positions: list | None = None,
        instrument: Any = None,
        runtime_id: str = INST,
    ) -> None:
        self.code = compiled(raw)
        self.ns: dict[str, Any] = {}
        exec(compile(self.code, "<generated>", "exec"), self.ns)  # noqa: S102 - our own module
        self.box = box = SimpleNamespace(
            positions=list(positions or []),
            infos=[],
            warns=[],
            closes=[],
            subscribed=[],
            timers=[],
            alerts=[],
            now=10 * SEC,
            instrument=instrument,
        )

        class Probe(self.ns["GraphStrategy"]):  # type: ignore[misc]
            cache = SimpleNamespace(
                positions_open=lambda **_kw: list(box.positions),
                instrument=lambda _id: box.instrument,
                orders_open=lambda **_kw: [],
                orders_inflight=lambda **_kw: [],
            )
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
                box.subscribed.append(str(instrument_id))

            def _close(self, reason, price, limit=5, keep=None):  # noqa: ANN001, ANN202
                box.closes.append((reason, price, keep))
                return True

        self.strategy = Probe.__new__(Probe)
        cfg = self.ns["GraphStrategyConfig"](
            instrument_id=runtime_id,
            bar_type=f"{runtime_id}-1-MINUTE-LAST-EXTERNAL",
            enable_orders=enable_orders,
            **({"level_exits": True} if level_exits else {}),
        )
        self.ns["GraphStrategy"].__init__(self.strategy, cfg)

    # ---- driving the strategy ------------------------------------------------------------
    def position(self, side: int = 1, entry: float = 100.0, opened: int = 1) -> Any:
        pos = SimpleNamespace(
            id="P-1",
            ts_opened=opened,
            signed_qty=Decimal(side),
            quantity=SimpleNamespace(as_decimal=lambda: Decimal(1)),
            avg_px_open=entry,
        )
        self.box.positions = [pos]
        return pos

    def mark(self, price: float, dt: float = 0.0) -> None:
        self.box.now += int(dt * SEC)
        self.strategy.on_mark_price(SimpleNamespace(value=price))

    def tick(self, dt: float = 1.0) -> None:
        """
        Advance the clock and fire the 1-second timer once.
        """
        self.box.now += int(dt * SEC)
        self.strategy._on_mark_timer(None)

    def bar(self, high: float, low: float, close: float, *args: Any, dt: float = 0.0) -> None:
        self.box.now += int(dt * SEC)
        self.strategy._check_stops(SimpleNamespace(high=high, low=low, close=close), *args)

    def exits(self) -> list[str]:
        return [c[0] for c in self.box.closes]


def fresh_feed(rig: Rig, price: float = 100.0) -> None:
    """
    Subscribe like on_start does and deliver one mark price.
    """
    rig.strategy._mk_start_ns = rig.box.now
    rig.mark(price)


class TestCodeShape(unittest.TestCase):
    def test_compiler_version(self) -> None:
        self.assertEqual(COMPILER_VERSION, 30)
        self.assertIn("COMPILER_VERSION = 30", compiled(graph(sl=1.0)))

    def test_graphs_without_stop_loss_take_profit_or_trail_get_no_live_exit_code(self) -> None:
        raw = json.loads((GOLDEN / "ema_cross.graph.json").read_text())
        plain = compiled(raw)
        risky = graph(extra=[node("mp", "max_position", qty=1.0), node("cd", "cooldown", bars=3)])
        for code in (plain, compiled(risky)):
            for token in (
                "on_mark_price",
                "subscribe_mark_prices",
                "set_timer_ns",
                "_level_sync",
                "MARK_PRODUCTS",
                "MARK_STALE_NS",
                "level_exits",
                "_mark_exits",
                "_stops_step",
            ):
                self.assertNotIn(token, code, token)

    def test_every_exit_block_gets_the_mark_price_machinery(self) -> None:
        for kind, raw in (
            ("stop loss", graph(sl=1.0)),
            ("take profit", graph(tp=2.0)),
            (
                "trail",
                graph(
                    trail={"arm_kind": "profit_pct", "arm_profit_pct": 1.0, "trail_percent": 1.0}
                ),
            ),
        ):
            code = compiled(raw)
            for token in (
                "self.subscribe_mark_prices(self._instrument_id)",
                "def on_mark_price(self, mark_price)",
                "def _on_mark_timer(self, event)",
                "set_timer_ns(",
                "MARK_STALE_NS = 10_000_000_000",
                "MARK_EVAL_NS = 1_000_000_000",
                "MARK_PRODUCTS = ('LINEAR', 'INVERSE')",
            ):
                self.assertIn(token, code, f"{kind}: {token}")

    def test_the_modules_use_no_new_import_and_pass_the_node_import_guard(self) -> None:
        plain = compiled(graph())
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
        trail = {"arm_kind": "profit_pct", "arm_profit_pct": 1.0, "trail_percent": 1.0}
        for raw in (graph(sl=1.0), graph(tp=1.0), graph(sl=1.0, tp=2.0, trail=trail)):
            code = compiled(raw)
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

    def test_the_module_is_deterministic_and_has_no_user_text(self) -> None:
        raw = graph(sl=1.5, tp=3.0)
        raw["name"] = "evil name; import os"
        self.assertEqual(compiled(raw), compiled(raw))
        self.assertNotIn("evil name", compiled(raw))

    def test_spot_has_no_mark_price_and_keeps_the_bar_close_check(self) -> None:
        code = compiled(graph(sl=1.0, instrument="BTCUSDT-SPOT.BYBIT"))
        self.assertIn("MARK_PRODUCTS", code)
        rig = Rig(graph(sl=1.0, instrument="BTCUSDT-SPOT.BYBIT"), runtime_id="BTCUSDT-SPOT.BYBIT")
        self.assertFalse(rig.strategy._mark_exits)
        rig.position(1, 100.0)
        rig.bar(100.5, 98.9, 99.5)  # the bar-close check, as before
        self.assertEqual(rig.exits(), ["stop loss"])
        rig.strategy.on_mark_price(SimpleNamespace(value=1.0))  # ignored
        self.assertEqual(rig.box.timers, [])

    def test_the_mark_feed_follows_the_runtime_instrument_not_the_compiled_one(self) -> None:
        # a deployment may override the graph's instrument
        spot_graph = graph(sl=1.0, instrument="BTCUSDT-SPOT.BYBIT")
        on_linear = Rig(spot_graph, runtime_id="BTCUSDT-LINEAR.BYBIT")
        self.assertTrue(on_linear.strategy._mark_exits)
        on_linear.mark(100.0)  # starts the 1 s timer
        self.assertEqual(len(on_linear.box.timers), 1)
        for runtime in ("ETHUSD-INVERSE.BYBIT",):
            self.assertTrue(Rig(spot_graph, runtime_id=runtime).strategy._mark_exits)
        linear_graph = graph(sl=1.0)
        on_spot = Rig(linear_graph, runtime_id="BTCUSDT-SPOT.BYBIT")
        self.assertFalse(on_spot.strategy._mark_exits)
        on_spot.mark(100.0)
        self.assertEqual(on_spot.box.timers, [])
        on_spot.position(1, 100.0)
        on_spot.bar(100.5, 98.9, 99.5)  # the bar-close check
        self.assertEqual(on_spot.exits(), ["stop loss"])
        # the subscription itself
        for rig, want in ((on_linear, [INST]), (on_spot, [])):
            rig.box.instrument = object()

            class Start(type(rig.strategy)):  # type: ignore[misc]
                config = SimpleNamespace(request_warmup=False)

                def subscribe_bars(self, *_a: object, **_k: object) -> None:
                    pass

            rig.strategy.__class__ = Start
            rig.strategy.on_start()
            self.assertEqual(rig.box.subscribed, want)

    def test_options_reach_the_factory_only_for_exit_graphs(self) -> None:
        self.assertIn('"level_exits",', compiled(graph(sl=1.0)))
        self.assertNotIn("level_exits", compiled(graph()))


class TestThrottle(unittest.TestCase):
    """
    At most one evaluation per second, always with the latest price; a pending price is evaluated by
    the timer even if nothing else arrives.
    """

    def setUp(self) -> None:
        self.rig = Rig(graph(sl=2.0))
        self.seen: list[float] = []
        self.rig.strategy._mark_eval = self.seen.append  # type: ignore[method-assign]

    def test_many_updates_within_a_second_give_one_evaluation_with_the_latest_value(self) -> None:
        for k, px in enumerate((100.0, 99.0, 98.5, 97.0, 99.9)):
            self.rig.mark(px, 0.1 * (k > 0))
        self.assertEqual(self.seen, [])  # nothing is evaluated by an update itself
        self.rig.tick()
        self.assertEqual(self.seen, [99.9])
        self.rig.tick()  # nothing new arrived: not evaluated again
        self.rig.tick()
        self.assertEqual(self.seen, [99.9])

    def test_a_pending_value_is_evaluated_within_a_second_without_further_updates(self) -> None:
        self.rig.mark(98.0)
        self.rig.tick(0.9)  # the timer fires about once a second
        self.assertEqual(self.seen, [98.0])

    def test_one_evaluation_per_timer_tick(self) -> None:
        for second in range(5):
            self.rig.mark(100.0 - second)
            self.rig.mark(100.0 - second - 0.5)
            self.rig.tick()
        self.assertEqual(self.seen, [99.5, 98.5, 97.5, 96.5, 95.5])

    def test_the_timer_starts_with_the_first_price_and_only_once(self) -> None:
        self.assertEqual(self.rig.box.timers, [])
        for _ in range(3):
            self.rig.mark(100.0)
        self.assertEqual(len(self.rig.box.timers), 1)
        name, interval, callback = self.rig.box.timers[0]
        self.assertEqual((name, interval), ("mark-exits", SEC))
        self.assertEqual(callback.__func__, self.rig.strategy._on_mark_timer.__func__)

    def test_bad_prices_are_ignored(self) -> None:
        for bad in (0.0, -5.0, math.nan, math.inf):
            self.rig.mark(bad)
        self.rig.tick()
        self.assertEqual(self.seen, [])
        self.assertEqual(self.rig.box.timers, [])

    def test_start_subscribes_to_the_mark_price_only_in_mark_mode(self) -> None:
        for level, want in ((False, [INST]), (True, [])):
            rig = Rig(graph(sl=2.0), level_exits=level)
            box = rig.box
            box.instrument = object()

            class Start(type(rig.strategy)):  # type: ignore[misc]
                config = SimpleNamespace(request_warmup=False)

                def subscribe_bars(self, *_a: object, **_k: object) -> None:
                    pass

            rig.strategy.__class__ = Start
            rig.strategy.on_start()
            self.assertEqual(box.subscribed, want)


class TestExitsFireOnce(unittest.TestCase):
    def test_stop_loss_on_the_mark_price_for_a_long(self) -> None:
        rig = Rig(graph(sl=2.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.tick()
        self.assertEqual(rig.exits(), [])
        rig.mark(98.1)
        rig.tick()
        self.assertEqual(rig.exits(), [])  # 98.1 is above the stop at 98.0
        rig.mark(98.0)  # the level itself counts
        rig.tick()
        self.assertEqual(rig.exits(), ["stop loss (mark 1 s)"])
        self.assertEqual(rig.box.closes[0][1], 98.0)  # sized with the mark price

    def test_stop_loss_for_a_short_and_take_profit_for_both(self) -> None:
        rig = Rig(graph(sl=2.0, tp=4.0))
        rig.position(-1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(102.0)
        rig.tick()
        self.assertEqual(rig.exits(), ["stop loss (mark 1 s)"])
        rig2 = Rig(graph(sl=2.0, tp=4.0))
        rig2.position(-1, 100.0)
        fresh_feed(rig2, 100.0)
        rig2.mark(96.0)
        rig2.tick()
        self.assertEqual(rig2.exits(), ["take profit (mark 1 s)"])
        rig3 = Rig(graph(sl=2.0, tp=4.0))
        rig3.position(1, 100.0)
        fresh_feed(rig3, 100.0)
        rig3.mark(104.0)
        rig3.tick()
        self.assertEqual(rig3.exits(), ["take profit (mark 1 s)"])

    def test_each_exit_fires_exactly_once_not_on_the_next_tick_nor_the_next_bar(self) -> None:
        rig = Rig(graph(sl=2.0, tp=4.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(97.0)
        for _ in range(5):
            rig.tick()
            rig.mark(96.5)  # the position is still open (the market order is on its way)
        self.assertEqual(len(rig.box.closes), 1)
        rig.bar(100.5, 90.0, 95.0)  # the bar close does not exit again (the exit is in progress
        self.assertEqual(len(rig.box.closes), 1)  # and the live price owns the exits)
        self.assertEqual(rig.strategy._exit_reason, "stop loss (mark 1 s)")

    def test_the_trailing_exit_fires_once(self) -> None:
        trail = {
            "arm_kind": "profit_pct",
            "arm_profit_pct": 1.0,
            "trail_kind": "absolute",
            "trail_absolute": 2.0,
        }
        rig = Rig(graph(trail=trail))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        for px in (101.0, 103.0, 105.0, 104.0):  # best 105, level 103
            rig.mark(px)
            rig.tick()
        self.assertTrue(rig.strategy.trail_armed)
        self.assertEqual(rig.exits(), [])
        rig.mark(102.9)  # below the level: the exit
        rig.tick()
        rig.mark(90.0)  # still open, the exit is in progress: nothing more
        rig.tick()
        rig.tick()
        self.assertEqual(rig.exits(), ["trailing stop (mark 1 s)"])

    def test_an_exit_in_progress_blocks_the_live_check_and_flatten_only_too(self) -> None:
        rig = Rig(graph(sl=2.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.strategy._exit_reason = "close_position signal"
        rig.mark(50.0)
        rig.tick()
        self.assertEqual(rig.box.closes, [])
        rig.strategy._exit_reason = None
        rig.strategy._flatten_only = True
        rig.mark(50.0)
        rig.tick()
        self.assertEqual(rig.box.closes, [])

    def test_a_flat_account_never_exits(self) -> None:
        rig = Rig(graph(sl=2.0, tp=4.0))
        fresh_feed(rig, 100.0)
        rig.mark(1.0)
        rig.tick()
        self.assertEqual(rig.box.closes, [])


class TestTrailArming(unittest.TestCase):
    def trail(self, **kw: Any) -> dict:
        base = {
            "arm_kind": "profit_pct",
            "arm_profit_pct": 1.0,
            "trail_kind": "percent",
            "trail_percent": 1.0,
        }
        return {**base, **kw}

    def test_profit_percent_arms_on_the_live_price_between_bars(self) -> None:
        rig = Rig(graph(trail=self.trail()))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(100.9)
        rig.tick()
        self.assertFalse(rig.strategy.trail_armed)
        rig.mark(101.0)
        rig.tick()
        self.assertTrue(rig.strategy.trail_armed)  # no bar closed
        self.assertAlmostEqual(rig.strategy.trail_extreme, 101.0)
        self.assertAlmostEqual(rig.strategy.trail_level, 101.0 - 1.01)
        self.assertTrue(any("ARMED (mark)" in line for line in rig.box.infos))
        self.assertEqual(rig.exits(), [])  # arming never exits on the same reading

    def test_price_level_arms_on_the_live_price(self) -> None:
        rig = Rig(graph(trail=self.trail(arm_kind="price_level", arm_level=103.0)))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(102.9)
        rig.tick()
        self.assertFalse(rig.strategy.trail_armed)
        rig.mark(103.2)
        rig.tick()
        self.assertTrue(rig.strategy.trail_armed)
        rig2 = Rig(graph(trail=self.trail(arm_kind="price_level", arm_level=97.0)))
        rig2.position(-1, 100.0)  # a short arms at or below the level
        fresh_feed(rig2, 100.0)
        rig2.mark(96.9)
        rig2.tick()
        self.assertTrue(rig2.strategy.trail_armed)

    def test_a_condition_signal_arms_on_the_bar_close_only(self) -> None:
        rig = Rig(graph(trail=self.trail(arm_kind="condition"), signal=True))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        for px in (100.5, 101.0, 105.0):
            rig.mark(px)
            rig.tick()
        self.assertFalse(rig.strategy.trail_armed)  # live prices never arm a signal trigger
        rig.bar(105.5, 104.0, 105.0, True, None, None)  # the bar close judges the signal
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_extreme, 105.0)  # the close
        self.assertEqual(rig.exits(), [])
        rig.mark(106.0)  # once armed it tracks live
        rig.tick()
        self.assertAlmostEqual(rig.strategy.trail_extreme, 106.0)
        rig.mark(104.9)  # 106 - 1.06 = 104.94
        rig.tick()
        self.assertEqual(rig.exits(), ["trailing stop (mark 1 s)"])

    def test_a_variable_trigger_arms_on_the_bar_close_only(self) -> None:
        var = node("v_go", "variable", name="go", kind="constant", value=1.0)
        rig = Rig(graph(trail=self.trail(arm_kind="variable", arm_variable="$go"), extra=[var]))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(110.0)
        rig.tick()
        self.assertFalse(rig.strategy.trail_armed)
        rig.bar(110.0, 109.0, 110.0, None, None, 1.0)
        self.assertTrue(rig.strategy.trail_armed)
        rig.bar(110.0, 109.0, 110.0, None, None, 1.0)  # a bar close does not test an armed trail
        self.assertEqual(rig.exits(), [])

    def test_the_bar_close_does_not_arm_profit_or_level_triggers_while_the_feed_is_alive(
        self,
    ) -> None:
        rig = Rig(graph(trail=self.trail()))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.bar(120.0, 100.0, 118.0)  # +18 % close, but one price source at a time
        self.assertFalse(rig.strategy.trail_armed)
        self.assertEqual(rig.exits(), [])

    def test_the_tightening_steps_shift_on_the_live_price(self) -> None:
        trail = self.trail(
            arm_profit_pct=0.5, trail_percent=2.0, tighten_1_profit=3.0, tighten_1_trail=1.0
        )
        rig = Rig(graph(trail=trail))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        levels = []
        for px in (100.6, 102.0, 102.9, 103.0, 104.0):
            rig.mark(px)
            rig.tick()
            levels.append(rig.strategy.trail_level)
        # armed at 100.6 (2 % -> 98.588); peak +2.9 % keeps 2 %; peak +3 % narrows to 1 % at once
        self.assertAlmostEqual(levels[0], 100.6 - 2.012)
        self.assertAlmostEqual(levels[2], 102.9 - 2.058)
        self.assertAlmostEqual(levels[3], 103.0 - 1.03)  # the level jumps up on a live reading
        self.assertAlmostEqual(levels[4], 104.0 - 1.04)
        self.assertGreater(levels[3], levels[2] + 0.5)

    def test_a_short_trails_above_the_lowest_live_price(self) -> None:
        rig = Rig(graph(trail=self.trail(trail_kind="absolute", trail_absolute=1.0)))
        rig.position(-1, 100.0)
        fresh_feed(rig, 100.0)
        for px in (99.0, 97.0, 96.5):
            rig.mark(px)
            rig.tick()
        self.assertAlmostEqual(rig.strategy.trail_level, 97.5)
        rig.mark(97.4)
        rig.tick()
        self.assertEqual(rig.exits(), [])
        rig.mark(97.5)
        rig.tick()
        self.assertEqual(rig.exits(), ["trailing stop (mark 1 s)"])

    def test_the_atr_distance_uses_the_last_closed_bar(self) -> None:
        trail = self.trail(trail_kind="atr", atr_mult=2.0, atr_period=14)
        rig = Rig(graph(trail=trail))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.strategy._trail_atr = SimpleNamespace(initialized=False, value=0.0)
        rig.mark(102.0)
        rig.tick()
        self.assertFalse(rig.strategy.trail_armed)  # no ATR yet: never arms
        rig.strategy._trail_atr = SimpleNamespace(initialized=True, value=0.5)
        rig.mark(103.0)
        rig.tick()
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_level, 103.0 - 1.0)
        rig.strategy._trail_atr = SimpleNamespace(initialized=True, value=0.2)  # a new bar closed
        rig.mark(103.0)
        rig.tick()
        self.assertAlmostEqual(rig.strategy.trail_level, 103.0 - 0.4)

    def test_a_partial_trailing_exit_fires_once_per_position(self) -> None:
        trail = self.trail(trail_kind="absolute", trail_absolute=1.0, exit_percent=40.0)
        inc = SimpleNamespace(as_decimal=lambda: Decimal("0.001"))
        instrument = SimpleNamespace(size_increment=inc, min_quantity=inc)
        rig = Rig(graph(sl=5.0, trail=trail), instrument=instrument)
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(102.0)
        rig.tick()
        rig.mark(100.9)
        rig.tick()
        self.assertEqual(rig.box.closes[0][0], "trailing stop (mark 1 s)")
        self.assertEqual(rig.box.closes[0][2], Decimal("0.6"))  # keep 60 %
        self.assertTrue(rig.strategy.trail_spent)
        rig.strategy._exit_reason = None  # the partial exit completed
        rig.mark(90.0)
        rig.tick()
        # the trail is spent for this position; the remainder is left to the fixed stop loss
        self.assertEqual(
            [c[0] for c in rig.box.closes], ["trailing stop (mark 1 s)", "stop loss (mark 1 s)"]
        )


class TestExitBarAndRestart(unittest.TestCase):
    def test_the_bar_a_live_mark_exit_happens_in_takes_no_entry_the_next_one_does(self) -> None:
        rig = Rig(graph(sl=2.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(97.0)
        rig.tick()
        self.assertEqual(rig.exits(), ["stop loss (mark 1 s)"])
        self.assertTrue(rig.strategy._lv_took_exit())  # the bar close consumes it: no entry
        self.assertFalse(rig.strategy._lv_took_exit())  # and only that bar
        # a dry run (nothing is ordered) does not block anything
        dry = Rig(graph(sl=2.0), enable_orders=False)
        dry.position(1, 100.0)
        fresh_feed(dry, 100.0)
        dry.mark(97.0)
        dry.tick()
        self.assertFalse(dry.strategy._lv_took_exit())

    def test_stop_then_start_then_a_mark_price_sets_the_timer_again(self) -> None:
        rig = Rig(graph(sl=2.0))
        rig.mark(100.0)
        self.assertEqual(len(rig.box.timers), 1)
        rig.strategy.on_stop()  # cancels every timer
        self.assertFalse(rig.strategy._mk_timer)
        self.assertFalse(rig.strategy._mk_pending)
        rig.mark(100.0)
        self.assertEqual(len(rig.box.timers), 2)

    def test_the_dry_run_key_includes_the_open_time_under_netting(self) -> None:
        rig = Rig(graph(sl=2.0), enable_orders=False)
        rig.position(1, 100.0, opened=1)
        fresh_feed(rig, 100.0)
        rig.mark(97.0)
        rig.tick()
        rig.tick()
        rig.position(1, 100.0, opened=2)  # same position id (netting), a new position
        rig.mark(96.9)
        rig.tick()
        lines = [x for x in rig.box.infos if x.startswith("[dry-run] (mark)")]
        self.assertEqual(len(lines), 2, rig.box.infos)


class TestStaleFeed(unittest.TestCase):
    def test_a_fresh_feed_owns_the_exits_the_bar_close_does_not_test_the_levels(self) -> None:
        rig = Rig(graph(sl=2.0, tp=4.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.bar(110.0, 90.0, 100.0, dt=5)  # high and low cross both levels
        self.assertEqual(rig.box.closes, [])
        self.assertEqual(rig.box.warns, [])

    def test_ten_seconds_without_a_mark_price_hands_the_exits_to_the_bar_close(self) -> None:
        rig = Rig(graph(sl=2.0, tp=4.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.bar(100.5, 99.5, 100.0, dt=10)  # exactly 10 s old: still alive
        self.assertEqual(rig.box.warns, [])
        rig.bar(100.5, 97.0, 98.0, dt=0.5)  # 10.5 s: stale -> the bar-close check, bar low
        self.assertEqual(rig.exits(), ["stop loss"])
        self.assertEqual(len(rig.box.warns), 1)
        self.assertIn("No mark price for more than 10 s", rig.box.warns[0])

    def test_one_warning_per_outage_and_one_recovery_message(self) -> None:
        rig = Rig(graph(sl=50.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.tick(11)
        rig.tick(1)
        rig.bar(101.0, 99.0, 100.0, dt=30)
        rig.tick(1)
        self.assertEqual(len(rig.box.warns), 1)  # logged once
        self.assertFalse(any("recovered" in line for line in rig.box.infos))
        rig.mark(100.0)  # the feed is back
        self.assertEqual(sum("recovered" in line for line in rig.box.infos), 1)
        rig.mark(100.1, 0.2)
        self.assertEqual(sum("recovered" in line for line in rig.box.infos), 1)
        rig.tick()
        rig.tick(20)  # a second outage warns again
        self.assertEqual(len(rig.box.warns), 2)

    def test_no_warning_while_flat_and_recovery_is_silent_without_a_warning(self) -> None:
        rig = Rig(graph(sl=2.0))
        fresh_feed(rig, 100.0)
        rig.tick(60)
        rig.bar(101.0, 99.0, 100.0, dt=60)
        self.assertEqual(rig.box.warns, [])
        rig.mark(100.0)
        self.assertFalse(any("recovered" in line for line in rig.box.infos))

    def test_before_the_first_price_the_bar_close_check_runs_and_warns_after_ten_seconds(
        self,
    ) -> None:
        rig = Rig(graph(sl=2.0))
        rig.position(1, 100.0)
        rig.strategy._mk_start_ns = rig.box.now  # on_start ran, no price yet
        rig.bar(100.5, 97.0, 98.0, dt=3)  # inside the grace period: the bar check exits, no warning
        self.assertEqual(rig.exits(), ["stop loss"])
        self.assertEqual(rig.box.warns, [])
        rig.bar(100.5, 99.9, 100.0, dt=20)
        self.assertEqual(len(rig.box.warns), 1)

    def test_the_trail_keeps_working_on_bars_during_an_outage(self) -> None:
        trail = {
            "arm_kind": "profit_pct",
            "arm_profit_pct": 1.0,
            "trail_kind": "absolute",
            "trail_absolute": 2.0,
        }
        rig = Rig(graph(trail=trail))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(104.0)  # armed live; extreme 104
        rig.tick()
        self.assertTrue(rig.strategy.trail_armed)
        rig.bar(105.0, 101.0, 102.0, None, None, None, dt=30)  # stale: bar high / low; level 103
        self.assertEqual(rig.exits(), ["trailing stop"])


class TestDryRun(unittest.TestCase):
    def test_a_dry_run_logs_the_mark_exit_once_per_position(self) -> None:
        rig = Rig(graph(sl=2.0), enable_orders=False)
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        for _ in range(5):
            rig.mark(97.0)
            rig.tick()
        lines = [x for x in rig.box.infos if x.startswith("[dry-run] (mark)")]
        self.assertEqual(len(lines), 1, rig.box.infos)
        self.assertIn("stop loss (mark 1 s)", lines[0])
        self.assertEqual(len(rig.box.closes), 1)  # _close (the dry-run line) once
        rig.position(1, 100.0, opened=2)  # another position: logged again
        rig.mark(97.0)
        rig.tick()
        rig.box.positions[0].id = "P-2"
        rig.mark(96.9)
        rig.tick()
        self.assertGreaterEqual(
            len([x for x in rig.box.infos if x.startswith("[dry-run] (mark)")]), 2
        )

    def test_orders_enabled_logs_the_mark_price_of_the_exit(self) -> None:
        rig = Rig(graph(sl=2.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(97.5)
        rig.tick()
        self.assertTrue(
            any("Exit (stop loss (mark 1 s)) at mark price 97.5" in x for x in rig.box.infos)
        )


class TestMultiTimeframe(unittest.TestCase):
    def test_live_exits_do_not_depend_on_the_trigger_clock(self) -> None:
        raw = graph(sl=2.0)
        raw["nodes"] = [
            node(
                "src",
                "bars",
                instrument_id=INST,
                interval="1-MINUTE",
                interval_2="1-HOUR",
                trigger_interval="1-HOUR",
            ),
            *[n for n in raw["nodes"] if n["id"] != "src"],
        ]
        rig = Rig(raw)
        self.assertIn("TRIGGER_SLOT", rig.code)
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(97.0)  # no trigger bar has closed
        rig.tick()
        self.assertEqual(rig.exits(), ["stop loss (mark 1 s)"])


if __name__ == "__main__":
    unittest.main()
