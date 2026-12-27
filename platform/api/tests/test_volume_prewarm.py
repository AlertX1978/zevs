"""
Patch 2.8 "Volume warm-up from klines": the volume blocks (Volume Profile POC rolling / session, VWAP,
OBV) of a live strategy are pre-warmed from whole klines of mixed sizes instead of replaying thousands
of strategy-interval candles.

* `decompose` / `sizes_for` (`node/volume_prewarm.py`, the trusted node's module, loaded from the
  `node/` mount) are pure and tested on a worked example (6 h 56 min = 4h + 1h + 1h + 30m + 15m + 5m +
  5m + 1m), the boundary cases and a brute-force property test.
* The generated module is the REAL one on a fake strategy (cache, clock, log, history calls replaced):
  graphs without volume blocks contain none of the new code; `vol_plan`, `vol_set` and `on_start` feed
  the volume blocks only; the cut-over means the history request that follows never counts a candle
  twice; a profile pre-warmed from 1-minute klines equals the old 1-minute history warm-up EXACTLY;
  mixed klines are close and the tolerance is stated below.
* The node side (catalog read, Bybit gap fill, timeouts) is tested with fakes in `node/test_volume_prewarm.py`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import re
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from platform_api.compiler import compile_graph, safety
from platform_api.compiler.codegen import COMPILER_VERSION

SEC = 1_000_000_000
MIN = 60 * SEC
HOUR = 60 * MIN
DAY = 24 * HOUR
INST = "BTCUSDT-LINEAR.BYBIT"
GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
MIDNIGHT = int(datetime(2025, 10, 10, tzinfo=UTC).timestamp()) * SEC  # a Friday


def _load_node_module() -> Any:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[3] / "node" / "volume_prewarm.py",
        Path("/srv/node/volume_prewarm.py"),
    ]
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        raise unittest.SkipTest("node/volume_prewarm.py is not mounted (mount node/ at /srv/node)")
    spec = importlib.util.spec_from_file_location("volume_prewarm_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


vp_node = _load_node_module()
STANDARD = vp_node.sizes_for(MIN)  # 4h, 1h, 30m, 15m, 5m, 1m (ns, largest first)


# ---- decompose ----------------------------------------------------------------------------------
class TestDecompose(unittest.TestCase):
    def test_the_user_example(self) -> None:
        # 6 h 56 min from a UTC midnight: 4h + 1h + 1h + 30m + 15m + 5m + 5m + 1m
        got = vp_node.decompose(MIDNIGHT, MIDNIGHT + 6 * HOUR + 56 * MIN, STANDARD)
        self.assertEqual(
            got,
            [
                (MIDNIGHT, 4 * HOUR),
                (MIDNIGHT + 4 * HOUR, HOUR),
                (MIDNIGHT + 5 * HOUR, HOUR),
                (MIDNIGHT + 6 * HOUR, 30 * MIN),
                (MIDNIGHT + 6 * HOUR + 30 * MIN, 15 * MIN),
                (MIDNIGHT + 6 * HOUR + 45 * MIN, 5 * MIN),
                (MIDNIGHT + 6 * HOUR + 50 * MIN, 5 * MIN),
                (MIDNIGHT + 6 * HOUR + 55 * MIN, MIN),
            ],
        )
        self.assertEqual(sum(s for _, s in got), 6 * HOUR + 56 * MIN)
        self.assertEqual(len(got), 8)

    def test_an_exact_boundary_is_one_kline_and_the_next_instant_adds_the_finest(self) -> None:
        self.assertEqual(
            vp_node.decompose(MIDNIGHT, MIDNIGHT + 4 * HOUR, STANDARD), [(MIDNIGHT, 4 * HOUR)]
        )
        self.assertEqual(
            vp_node.decompose(MIDNIGHT, MIDNIGHT + 4 * HOUR + MIN, STANDARD),
            [(MIDNIGHT, 4 * HOUR), (MIDNIGHT + 4 * HOUR, MIN)],
        )
        # the end sits exactly on a kline boundary of every size: nothing finer is added
        got = vp_node.decompose(MIDNIGHT + 8 * HOUR, MIDNIGHT + 12 * HOUR, STANDARD)
        self.assertEqual(got, [(MIDNIGHT + 8 * HOUR, 4 * HOUR)])

    def test_a_window_shorter_than_one_minute_is_empty(self) -> None:
        self.assertEqual(vp_node.decompose(MIDNIGHT, MIDNIGHT + 59 * SEC, STANDARD), [])
        self.assertEqual(vp_node.decompose(MIDNIGHT, MIDNIGHT, STANDARD), [])
        self.assertEqual(vp_node.decompose(MIDNIGHT + 10 * SEC, MIDNIGHT + 50 * SEC, STANDARD), [])
        # exactly one minute is one 1m kline
        self.assertEqual(vp_node.decompose(MIDNIGHT, MIDNIGHT + MIN, STANDARD), [(MIDNIGHT, MIN)])
        # a reversed window and no sizes are empty, never an error
        self.assertEqual(vp_node.decompose(MIDNIGHT + HOUR, MIDNIGHT, STANDARD), [])
        self.assertEqual(vp_node.decompose(MIDNIGHT, MIDNIGHT + HOUR, ()), [])

    def test_a_window_spanning_a_day(self) -> None:
        start = MIDNIGHT - 2 * HOUR  # 22:00 the day before
        got = vp_node.decompose(start, MIDNIGHT + 2 * HOUR, STANDARD)
        # 22:00 is not on a 4h boundary: 1h, 1h; then 00:00..02:00 (a 4h kline would end at 04:00)
        self.assertEqual(got, [(start + k * HOUR, HOUR) for k in range(4)])
        # a 4h kline ends AT midnight and the next one starts at it: none crosses it
        got = vp_node.decompose(MIDNIGHT - 4 * HOUR, MIDNIGHT + 4 * HOUR, STANDARD)
        self.assertEqual(got, [(MIDNIGHT - 4 * HOUR, 4 * HOUR), (MIDNIGHT, 4 * HOUR)])
        # a whole week: 42 four-hour klines
        got = vp_node.decompose(MIDNIGHT, MIDNIGHT + 7 * DAY, STANDARD)
        self.assertEqual(len(got), 42)
        self.assertEqual({s for _, s in got}, {4 * HOUR})

    def test_an_unaligned_window_is_narrowed_inward(self) -> None:
        # 00:00:20 .. 00:07:40 -> 00:01 .. 00:07 (the partial minutes at both ends cannot be covered)
        got = vp_node.decompose(MIDNIGHT + 20 * SEC, MIDNIGHT + 7 * MIN + 40 * SEC, STANDARD)
        self.assertEqual(got[0][0], MIDNIGHT + MIN)
        self.assertEqual(got[-1][0] + got[-1][1], MIDNIGHT + 7 * MIN)
        # up to 00:05 the 5m kline is not aligned: 1m x4, then a 5m is aligned at 00:05? no: 00:05..00:10
        self.assertEqual([s for _, s in got], [MIN, MIN, MIN, MIN, MIN, MIN])

    def test_an_unaligned_start_climbs_then_descends(self) -> None:
        start = MIDNIGHT + 17 * MIN  # 00:17
        end = MIDNIGHT + 2 * HOUR + 3 * MIN
        got = vp_node.decompose(start, end, STANDARD)
        sizes = [s // MIN for _, s in got]
        # 00:17 -> 1m x3 to 00:20, 5m x2 to 00:30, 15m, 30m to 01:15? no: 15m to 00:45, 15m to 01:00
        self.assertEqual(sizes[:5], [1, 1, 1, 5, 5])
        self.assertEqual(max(sizes), 60)  # the climb reaches a 1h kline (01:00-02:00)
        self.assertEqual(sizes[-3:], [1, 1, 1])  # 02:00 -> 02:03
        self.assertEqual(got[0][0], start)
        self.assertEqual(got[-1][0] + got[-1][1], end)

    def test_breakpoints_are_never_crossed(self) -> None:
        # a block starts at 01:30: no kline may straddle it even though a 4h one would fit
        cut = MIDNIGHT + 6 * HOUR
        free = vp_node.decompose(MIDNIGHT, cut, STANDARD)
        self.assertEqual(free[0], (MIDNIGHT, 4 * HOUR))
        held = vp_node.decompose(MIDNIGHT, cut, STANDARD, [MIDNIGHT + 90 * MIN])
        for opened, size in held:
            self.assertFalse(opened < MIDNIGHT + 90 * MIN < opened + size, (opened, size))
        self.assertEqual(sum(s for _, s in held), 6 * HOUR)
        self.assertEqual(held[0], (MIDNIGHT, HOUR))

    def test_property_tiles_are_contiguous_aligned_and_greedy(self) -> None:
        rng = random.Random(28)
        sizes = list(STANDARD)
        for _ in range(400):
            start = MIDNIGHT + rng.randrange(0, 3 * DAY, SEC)
            end = start + rng.randrange(0, 2 * DAY, SEC)
            marks = [  # a block starts on a minute (the finest kline); one inside a minute cannot be honoured
                (start + rng.randrange(0, max(1, end - start), MIN)) // MIN * MIN
                for _ in range(rng.randrange(3))
            ]
            got = vp_node.decompose(start, end, sizes, marks)
            lo = -(-start // MIN) * MIN
            hi = end // MIN * MIN
            if hi <= lo:
                self.assertEqual(got, [])
                continue
            self.assertEqual(got[0][0], lo)
            self.assertEqual(got[-1][0] + got[-1][1], hi)
            for (a, sa), (b, _sb) in zip(got, got[1:], strict=False):
                self.assertEqual(a + sa, b)  # no hole, no overlap
            for opened, size in got:
                self.assertIn(size, sizes)
                self.assertEqual(opened % size, 0)  # aligned to its own UTC boundary
                for m in marks:
                    self.assertFalse(opened < m < opened + size, (opened, size, m))
                # greedy: no larger size would have fit here
                limit = min([hi] + [m for m in marks if m > opened])
                for bigger in sizes:
                    if bigger > size:
                        self.assertFalse(opened % bigger == 0 and opened + bigger <= limit)

    def test_sizes_for_each_unit(self) -> None:
        names = lambda unit: tuple(s // MIN for s in vp_node.sizes_for(unit))  # noqa: E731
        self.assertEqual(names(MIN), (240, 60, 30, 15, 5, 1))
        self.assertEqual(names(5 * MIN), (240, 60, 30, 15, 5))
        self.assertEqual(names(3 * MIN), (240, 60, 30, 15, 3))  # 5m is not a multiple of 3m
        self.assertEqual(names(2 * HOUR), (240, 120))
        self.assertEqual(names(DAY), (1440,))
        self.assertEqual(vp_node.sizes_for(7 * MIN), ())  # not a Bybit kline size
        self.assertEqual(vp_node.sizes_for(5 * SEC), ())  # second candles use a 1-minute unit
        self.assertEqual(vp_node.sizes_for(0), ())
        self.assertNotIn(DAY, STANDARD)  # 1d is too coarse to place volume at a price


# ---- the generated module -------------------------------------------------------------------------
def n(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def sink(name: str, source: str, port: str) -> tuple[list[dict], list[dict]]:
    return (
        [
            n(f"{name}_z", "constant", value=-1e9),
            n(f"{name}_g", "greater_than"),
            n(name, "log_only", message="x"),
        ],
        [
            e(source, port, f"{name}_g", "a"),
            e(f"{name}_z", "value", f"{name}_g", "b"),
            e(f"{name}_g", "out", name, "when"),
        ],
    )


CUMULATIVE = ("vw_cum", "obv")  # live: anchored at 00:00 UTC of the day of the start
BLOCKS = {
    "vp_day": ("volume_profile_poc", {"mode": "session", "session": "day", "bin_ticks": 10}),
    "vp_week": ("volume_profile_poc", {"mode": "session", "session": "week", "bin_ticks": 10}),
    "vp_roll": ("volume_profile_poc", {"mode": "rolling", "rolling_bars": 120, "bin_ticks": 10}),
    "vw_day": ("vwap", {"reset": "day"}),
    "vw_cum": ("vwap", {"reset": "none"}),
    "obv": ("obv", {}),
}
PORTS = {
    "vp_day": ("poc", "vah", "val", "prev_poc", "prev_vah", "prev_val"),
    "vp_week": ("poc", "vah", "val", "prev_poc", "prev_vah", "prev_val"),
    "vp_roll": ("poc", "vah", "val"),
    "vw_day": ("value",),
    "vw_cum": ("value",),
    "obv": ("value",),
}


def graph(*blocks: str, interval: str = "1-MINUTE", prev: bool = True) -> dict:
    nodes = [n("src", "bars", instrument_id=INST, interval=interval)]
    edges: list[dict] = []
    for name in blocks:
        kind, params = BLOCKS[name]
        nodes.append(n(name, kind, **params))
        edges.append(e("src", "bar", name, "bar"))
        for port in PORTS[name]:
            if port.startswith("prev_") and not prev:
                continue
            a, b = sink(f"{name}_{port}", name, port)
            nodes += a
            edges += b
    return {"schema_version": 1, "name": "t", "nodes": nodes, "edges": edges}


def plain_graph() -> dict:
    nodes = [
        n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
        n("px", "price", field="close"),
        n("ema", "ema", period=5),
    ]
    edges = [e("src", "bar", "px", "bar"), e("px", "value", "ema", "input")]
    a, b = sink("k", "ema", "value")
    return {"schema_version": 1, "name": "p", "nodes": nodes + a, "edges": edges + b}


def minute_klines(
    start_ns: int, count: int, seed: int = 5
) -> list[tuple[int, float, float, float, float, float]]:
    """
    A deterministic random-walk market: `(open_ns, o, h, l, c, v)` 1-minute klines on a 0.1 grid.
    """
    rng = random.Random(seed)
    price = 100.0
    out = []
    for k in range(count):
        o = price
        price = max(20.0, round(price + rng.gauss(0, 0.25) + 0.002 * (100 - price), 1))
        hi = round(max(o, price) + abs(rng.gauss(0, 0.15)), 1)
        lo = round(min(o, price) - abs(rng.gauss(0, 0.15)), 1)
        out.append((start_ns + k * MIN, o, hi, lo, price, round(rng.uniform(0.5, 9.0), 3)))
    return out


def klines_for(
    minutes: list[tuple[int, float, float, float, float, float]], chunks: list[tuple[int, int]]
) -> list[list[float]]:
    """
    The payload klines for `chunks` `[(open_ns, size_ns)]`, aggregated from the 1-minute data (what a
    coarse Bybit kline would hold).
    """
    index = {m[0]: m for m in minutes}
    out = []
    for opened, size in chunks:
        parts = [index[opened + j * MIN] for j in range(size // MIN)]
        out.append(
            [
                opened,
                size,
                parts[0][1],
                max(p[2] for p in parts),
                min(p[3] for p in parts),
                parts[-1][4],
                round(sum(p[5] for p in parts), 6),
            ]
        )
    return out


def payload_for(
    minutes: list[tuple[int, float, float, float, float, float]],
    first: int,
    cut: int,
    sizes: tuple[int, ...] = STANDARD,
    breakpoints: tuple[int, ...] = (),
) -> dict:
    chunks = vp_node.decompose(first, cut, sizes, breakpoints)
    return {
        "cut_ns": cut,
        "from_ns": chunks[0][0],
        "klines": klines_for(minutes, chunks),
        "summary": f"test {vp_node.mix_text(chunks)}",
    }


class Rig:
    """
    One compiled module and fake strategies built from it (no engine, no node).
    """

    def __init__(self, raw: dict, bar_type: str | None = None) -> None:
        self.result = compile_graph(raw)
        assert self.result.ok, self.result.issues
        self.code = self.result.code
        probe = (
            "        PROBE.append((id(self), {k: v for k, v in locals().items() "
            "if k[0] == 'o' and k[1:2].isdigit() and not k.endswith('_bar')}))\n"
        )
        patched = self.code.replace("        if not trade:\n", probe + "        if not trade:\n", 1)
        patched = patched.replace("GRAPH_SHA256 =", "PROBE = []\nGRAPH_SHA256 =", 1)
        self.slots = {
            m["id"]: int(m["idx"])
            for m in re.finditer(
                r"# node \w+: (?P<id>\w+)\n(?:[^\n#]*\n)*?\s+o(?P<idx>\d+)_", self.code
            )
        }
        self.ns: dict[str, Any] = {}
        exec(compile(patched, "<generated>", "exec"), self.ns)  # noqa: S102 - our own module
        self.bar_type = bar_type or self.ns["BAR_TYPE"]

    def strategy(self, now_ns: int = 0, positions: list | None = None) -> Any:
        box = SimpleNamespace(
            now=now_ns, infos=[], warns=[], requests=[], subscribed=[], positions=positions or []
        )
        instrument = SimpleNamespace(price_increment=0.1, price_precision=1)

        class Fake(self.ns["GraphStrategy"]):  # type: ignore[misc]
            cache = SimpleNamespace(
                instrument=lambda _id: instrument,
                positions_open=lambda **_kw: list(box.positions),
            )
            log = SimpleNamespace(
                info=box.infos.append, warning=box.warns.append, error=box.warns.append
            )
            clock = SimpleNamespace(timestamp_ns=lambda: box.now)
            strategy_id = "S-1"

            def request_bars(self, bar_type: Any, limit: int = 0, **_kw: Any) -> None:
                box.requests.append(limit)

            def subscribe_bars(self, bar_type: Any, **_kw: Any) -> None:
                box.subscribed.append(str(bar_type))

        s = Fake(
            self.ns["GraphStrategyConfig"](
                instrument_id=INST, bar_type=self.bar_type, request_warmup=True
            )
        )
        s.box = box  # type: ignore[attr-defined]
        for name, value in vars(s).items():  # what on_start does for the profiles (the tick), so
            if name.startswith("_vp") and hasattr(value, "set_instrument"):  # candle-only runs work
                value.set_instrument(0.1, 1, value.interval_ns)
        return s

    def bar(
        self, opened: int, o: float, h: float, lo: float, c: float, v: float, size: int = MIN
    ) -> Any:
        from nautilus_trader.model import Bar, BarType, Price, Quantity

        close_ns = opened + size
        return Bar(
            BarType.from_str(self.bar_type),
            Price(o, 1),
            Price(h, 1),
            Price(lo, 1),
            Price(c, 1),
            Quantity(v, 3),
            close_ns,
            close_ns,
        )

    def feed(self, strat: Any, minutes: list, *, history: bool = True) -> None:
        for m in minutes:
            strat._process(self.bar(*m), not history and False)

    def now_for(self, cut: int) -> int:
        """
        The clock at which `vol_plan` puts its cut-over exactly on `cut` (it lies 2 s and the history
        the other blocks replay before `now`).
        """
        return cut + 2 * SEC + self.ns["HIST_BACK_NS"]

    def vp(self, strat: Any, name: str) -> Any:
        return getattr(strat, f"_vp{self.slots[name]}")

    def ind(self, strat: Any, name: str) -> Any:
        return getattr(strat, f"_i{self.slots[name]}")

    def rows(self, strat: Any) -> list[dict]:
        return [row for (i, row) in self.ns["PROBE"] if i == id(strat)]

    def last(self, strat: Any, block: str, port: str) -> Any:
        return self.rows(strat)[-1].get(f"o{self.slots[block]}_{port}", "<missing>")


def state_of(rig: Rig, strat: Any, blocks: tuple[str, ...]) -> dict:
    """
    The last output of every wired port, plus the raw block state (not only the last bar's view).
    """
    return {f"{b}.{p}": rig.last(strat, b, p) for b in blocks for p in PORTS[b]}


class TestCompile(unittest.TestCase):
    def test_graphs_without_volume_blocks_have_none_of_the_new_code(self) -> None:
        code = compile_graph(plain_graph()).code or ""
        for token in (
            "vol_plan",
            "vol_set",
            "_vol_prewarm",
            "_warm_bars",
            "_vol_cut",
            "VOL_UNIT_NS",
            "WARMUP_BARS_OTHER",
            "add_kline",
            "limit=WARMUP_BARS + 5",
        ):
            if token == "limit=WARMUP_BARS + 5":
                self.assertIn(token, code)  # the plain request is unchanged
            else:
                self.assertNotIn(token, code, token)
        info = compile_graph(plain_graph()).info
        self.assertNotIn("warmup_bars_other", info)

    def test_golden_graphs_without_volume_blocks_differ_only_in_the_version_lines(self) -> None:
        checked = 0
        volume = re.compile(r"volume_profile_poc|\"vwap\"|\"obv\"")
        for path in sorted(GOLDEN.glob("*.graph.json")):
            text = path.read_text()
            if volume.search(text):
                continue
            code = compile_graph(json.loads(text)).code or ""
            self.assertNotIn("_vol_cut", code, path.name)
            self.assertIn(f"COMPILER_VERSION = {COMPILER_VERSION}", code)
            checked += 1
        self.assertGreater(checked, 50)

    def test_volume_graphs_get_the_prewarm_code_and_pass_the_safety_checks(self) -> None:
        for blocks in (
            ("vp_day",),
            ("vp_roll",),
            ("vw_day",),
            ("vw_cum",),
            ("obv",),
            ("vp_week", "obv"),
        ):
            result = compile_graph(graph(*blocks))
            self.assertTrue(result.ok, (blocks, result.issues))
            code = result.code
            for token in ("def vol_plan", "def vol_set", "def _vol_prewarm", "def _warm_bars"):
                self.assertIn(token, code, (blocks, token))
            self.assertIn("limit=self._warm_bars()", code)
            self.assertNotIn("limit=WARMUP_BARS + 5", code)
            self.assertEqual(safety.check_source(code, strict_names=True), [], blocks)
            self.assertIn("warmup_bars_other", result.info)
            self.assertLessEqual(result.info["warmup_bars_other"], result.info["warmup_bars"])

    def test_precise_profile_is_not_prewarmed(self) -> None:
        raw = graph("vp_day")
        raw["nodes"][1]["params"] = {"mode": "precise", "session": "day", "bin_ticks": 10}
        result = compile_graph(raw)
        self.assertTrue(result.ok, result.issues)
        self.assertNotIn("_vol_cut", result.code)
        self.assertNotIn("add_kline", result.code.split("class _VolumeProfile")[0])

    def test_warm_up_estimates(self) -> None:
        week = compile_graph(graph("vp_week")).info
        self.assertEqual(week["warmup_bars"], 20160)  # two weeks of 1m bars (previous week used)
        self.assertLess(week["warmup_bars_other"], 10)  # the profile is pre-warmed from klines
        vwap = compile_graph(graph("vw_day")).info
        self.assertEqual(vwap["warmup_bars"], 1440)
        self.assertEqual(vwap["warmup_bars_other"], 1)

    def test_the_node_import_guard_accepts_the_generated_module(self) -> None:
        path = Path(__file__).resolve().parents[3] / "node" / "deployment.py"
        found = next((p for p in (path, Path("/srv/node/deployment.py")) if p.is_file()), None)
        if found is None:
            self.skipTest("node/ is not mounted")
        spec = importlib.util.spec_from_file_location("deployment_under_test", found)
        module = importlib.util.module_from_spec(spec)
        import sys

        sys.path.insert(0, str(found.parent))
        try:
            spec.loader.exec_module(module)  # type: ignore[union-attr]
        finally:
            sys.path.remove(str(found.parent))
        for blocks in (("vp_day", "vw_day", "obv"), ("vp_roll", "vw_cum")):
            module.check_imports(compile_graph(graph(*blocks)).code)


class TestPlan(unittest.TestCase):
    def test_plan_cut_and_starts(self) -> None:
        rig = Rig(graph("vp_day", "vw_day", "obv"))
        s = rig.strategy()
        now = MIDNIGHT + 6 * HOUR + 56 * MIN + 30 * SEC
        plan = s.vol_plan(now)
        self.assertEqual(plan["unit_ns"], MIN)
        back = rig.result.info["warmup_bars_other"] * MIN  # the history the other blocks replay
        self.assertGreater(back, 0)
        self.assertEqual(plan["cut_ns"], (now - 2 * SEC - back) // MIN * MIN)
        self.assertLess(plan["cut_ns"], MIDNIGHT + 6 * HOUR + 56 * MIN)
        # the day profile uses prev_*: yesterday's 00:00; VWAP / OBV: today's 00:00
        self.assertEqual(sorted(plan["starts"]), [MIDNIGHT - DAY, MIDNIGHT])
        again = s.vol_plan(now)
        self.assertEqual(plan, again)  # pure

    def test_week_rolling_and_the_midnight_edge(self) -> None:
        rig = Rig(graph("vp_week", "vp_roll", prev=False))
        s = rig.strategy()
        monday = int(datetime(2025, 10, 6, tzinfo=UTC).timestamp()) * SEC
        plan = s.vol_plan(MIDNIGHT + 6 * HOUR)  # Friday 06:00
        self.assertIn(monday, plan["starts"])  # the current week only (prev_* not wired)
        self.assertIn(plan["cut_ns"] - 120 * MIN, plan["starts"])  # rolling: 120 candles back
        # the cut exactly at Monday 00:00 belongs to the PREVIOUS week (its last candle opened Sunday)
        plan = s.vol_plan(monday)
        self.assertIn(monday - 7 * DAY, plan["starts"])

    def test_unit_of_second_candles_is_one_minute(self) -> None:
        rig = Rig(graph("vp_day", interval="5-SECOND"))
        self.assertIn("VOL_UNIT_NS = 60000000000", rig.code)
        plan = rig.strategy().vol_plan(MIDNIGHT + 6 * HOUR + 56 * MIN + 33 * SEC)
        self.assertEqual(plan["cut_ns"], MIDNIGHT + 6 * HOUR + 56 * MIN)

    def test_unit_of_a_five_minute_strategy(self) -> None:
        rig = Rig(graph("vw_day", interval="5-MINUTE"))
        now = MIDNIGHT + 6 * HOUR + 58 * MIN
        plan = rig.strategy().vol_plan(now)
        back = rig.result.info["warmup_bars_other"] * 5 * MIN
        self.assertEqual(plan["unit_ns"], 5 * MIN)
        self.assertEqual(plan["cut_ns"], (now - 2 * SEC - back) // (5 * MIN) * (5 * MIN))


class TestEquivalence(unittest.TestCase):
    """
    A pre-warm from klines of the strategy's own interval is EXACTLY the old history warm-up.
    """

    BLOCKS = ("vp_day", "vp_week", "vp_roll", "vw_day", "vw_cum", "obv")

    def setUp(self) -> None:
        self.rig = Rig(graph(*self.BLOCKS))
        # Friday 2025-10-10 06:56; the week started Monday 10-06 and the previous one Monday 09-29
        self.cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        self.begin = MIDNIGHT - 14 * DAY
        self.minutes = minute_klines(self.begin, 14 * 1440 + 6 * 60 + 56 + 90)
        self.history = [m for m in self.minutes if m[0] + MIN <= self.cut]
        self.live = [m for m in self.minutes if m[0] + MIN > self.cut][:60]

    def old_run(self, start: int | None = None) -> Any:
        """
        The old warm-up: every candle since `start` (default the earliest start a block needs).
        """
        s = self.rig.strategy(self.cut + 20 * SEC)
        if start is None:
            start = min(self.rig.strategy().vol_plan(self.cut + 20 * SEC)["starts"])
        self.rig.feed(s, [m for m in self.history if m[0] >= start])
        return s

    def day_run(self) -> Any:
        """
        The anchor of the cumulative VWAP and OBV: 00:00 UTC of the day of the cut-over.
        """
        return self.old_run((self.cut - 1) // DAY * DAY)

    def prewarmed_run(self, sizes: tuple[int, ...]) -> Any:
        s = self.rig.strategy(self.cut + 20 * SEC)
        plan = s.vol_plan(self.rig.now_for(self.cut) + 20 * SEC)
        self.assertEqual(plan["cut_ns"], self.cut)
        s.vol_set(
            payload_for(self.minutes, min(plan["starts"]), self.cut, sizes, tuple(plan["starts"]))
        )
        s.on_start()
        return s

    def test_one_minute_klines_equal_the_old_history_warm_up_exactly(self) -> None:
        old = self.old_run()
        anchored = self.day_run()
        new = self.prewarmed_run((MIN,))
        self.assertEqual(new._vol_cut, self.cut)
        # the same bars after the cut-over: every output of every block equal, bar by bar
        self.rig.feed(old, self.live)
        self.rig.feed(anchored, self.live)
        for m in self.live:
            new._process(self.rig.bar(*m), False)
        new_rows = self.rig.rows(new)
        self.assertEqual(len(new_rows), len(self.live))
        for a, b, c in zip(self.rig.rows(old)[-60:], self.rig.rows(anchored)[-60:], new_rows):
            for name in self.BLOCKS:
                reference = b if name in CUMULATIVE else a
                for port in PORTS[name]:
                    key = f"o{self.rig.slots[name]}_{port}"
                    self.assertEqual(reference[key], c[key], (name, port))
        got = state_of(self.rig, new, self.BLOCKS)
        for name in self.BLOCKS:
            ref = anchored if name in CUMULATIVE else old
            self.assertEqual(
                {k: v for k, v in got.items() if k.startswith(name + ".")},
                {
                    k: v
                    for k, v in state_of(self.rig, ref, self.BLOCKS).items()
                    if k.startswith(name + ".")
                },
            )
        # not vacuous: every block has a value, the previous sessions are there
        self.assertTrue(all(v is not None and v != "<missing>" for v in got.values()), got)

    def test_the_old_warm_up_and_the_prewarm_agree_at_the_cut_itself(self) -> None:
        old = self.old_run()
        anchored = self.day_run()
        new = self.prewarmed_run((MIN,))
        close = float(self.history[-1][4])
        for name in ("vp_day", "vp_week", "vp_roll"):
            a, b = self.rig.vp(old, name), self.rig.vp(new, name)
            self.assertEqual(a.result(close), b.result(close), name)
            self.assertEqual(a.prev, b.prev, name)
            self.assertEqual(a.profile, b.profile, name)
            self.assertEqual(a.total, b.total, name)
        for name in ("vw_day", "vw_cum", "obv"):
            ref = anchored if name in CUMULATIVE else old
            self.assertEqual(
                float(self.rig.ind(ref, name).value), float(self.rig.ind(new, name).value), name
            )

    def test_the_first_candle_of_a_session_after_the_cut_continues_it(self) -> None:
        # a pre-warm that ends 18 h before a session boundary: the candle that opens the next
        # session rolls the profile and freezes the previous one exactly as an uninterrupted run
        cut = MIDNIGHT + 6 * HOUR
        rig = Rig(graph("vp_day", "vw_day"))
        minutes = minute_klines(cut - 3 * DAY, 3 * 1440 + 20 * 60)
        s = rig.strategy(cut + 5 * SEC)
        plan = s.vol_plan(cut + 5 * SEC)
        s.vol_set(payload_for(minutes, min(plan["starts"]), cut, (MIN,), tuple(plan["starts"])))
        s.on_start()
        ref = rig.strategy()
        rig.feed(ref, [m for m in minutes if m[0] >= min(plan["starts"]) and m[0] + MIN <= cut])
        for m in [m for m in minutes if m[0] + MIN > cut and m[0] <= cut + 19 * HOUR]:
            s._process(rig.bar(*m), False)
            ref._process(rig.bar(*m), False)
        self.assertEqual(
            state_of(rig, s, ("vp_day", "vw_day")), state_of(rig, ref, ("vp_day", "vw_day"))
        )
        self.assertIsNotNone(rig.last(s, "vp_day", "prev_poc"))


class TestMixedKlines(unittest.TestCase):
    """
    Whole klines of several sizes are approximate. Documented tolerance on this random-walk market
    (candle range ~0.5, 10-tick bins of 1.0, a day moves a few units): each profile's POC / VAH /
    VAL within 3 bins of the exact 1-minute one, VWAP within 0.3 % of the price, and every volume
    that goes in comes out (a session profile's total equals the sum of the klines' volumes).
    """

    BINS = 3.0
    VWAP_PCT = 0.3

    def setUp(self) -> None:
        self.blocks = ("vp_day", "vp_week", "vw_day")
        self.rig = Rig(graph(*self.blocks))
        self.cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        self.minutes = minute_klines(MIDNIGHT - 14 * DAY, 14 * 1440 + 6 * 60 + 56 + 5)

    def runs(self) -> tuple[Any, Any]:
        s = self.rig.strategy(self.cut + 5 * SEC)
        plan = s.vol_plan(self.cut + 5 * SEC)
        first = min(plan["starts"])
        s.vol_set(payload_for(self.minutes, first, self.cut, STANDARD, tuple(plan["starts"])))
        s.on_start()
        ref = self.rig.strategy()
        self.rig.feed(ref, [m for m in self.minutes if first <= m[0] and m[0] + MIN <= self.cut])
        return s, ref

    def test_mixed_klines_are_close_to_the_exact_profile(self) -> None:
        s, ref = self.runs()
        close = self.minutes[-6][4]
        worst = 0.0
        for name in ("vp_day", "vp_week"):
            a, b = self.rig.vp(s, name), self.rig.vp(ref, name)
            got, want = a.result(close), b.result(close)
            self.assertIsNotNone(got)
            for g, w in zip(got, want, strict=True):
                worst = max(worst, abs(g - w))
                self.assertLessEqual(abs(g - w), self.BINS, (name, got, want))
            if b.prev is not None:
                for g, w in zip(a.prev, b.prev, strict=True):
                    worst = max(worst, abs(g - w))
                    self.assertLessEqual(abs(g - w), self.BINS, (name, "prev", a.prev, b.prev))
        print(f"mixed klines: worst POC/VAH/VAL difference {worst:.2f} bins")
        for name in ("vw_day",):
            x, y = (float(self.rig.ind(t, name).value) for t in (s, ref))
            self.assertLessEqual(abs(x - y) / y * 100.0, self.VWAP_PCT, (name, x, y))

    def test_session_totals_equal_the_klines_volume(self) -> None:
        s, ref = self.runs()
        for name in ("vp_day", "vp_week"):
            # a coarse kline spreads exactly its own volume: nothing is lost or added
            self.assertEqual(self.rig.vp(s, name).total, self.rig.vp(ref, name).total, name)

    def test_the_decomposition_used_mixed_sizes(self) -> None:
        s = self.rig.strategy(self.cut)
        plan = s.vol_plan(self.cut)
        chunks = vp_node.decompose(min(plan["starts"]), self.cut, STANDARD, plan["starts"])
        self.assertGreater(len({size for _, size in chunks}), 3)
        self.assertLess(len(chunks), 120)  # two weeks of minutes is 20,160 candles


class TestRolling(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = Rig(graph("vp_roll"))
        self.cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        self.minutes = minute_klines(self.cut - 3 * HOUR, 3 * 60 + 30)

    def test_a_coarse_kline_fills_its_places_of_the_window(self) -> None:
        s = self.rig.strategy(self.cut)
        plan = s.vol_plan(self.rig.now_for(self.cut))
        self.assertEqual(plan["starts"], [self.cut - 120 * MIN])
        payload = payload_for(
            self.minutes, self.cut - 120 * MIN, self.cut, STANDARD, tuple(plan["starts"])
        )
        s.vol_set(payload)
        s.on_start()
        vp = self.rig.vp(s, "vp_roll")
        self.assertEqual(len(vp.ring), 120)  # the window is full: a value exists at once
        self.assertIsNotNone(vp.result(100.0))
        sizes = [k[1] // MIN for k in payload["klines"]]
        self.assertEqual(sum(sizes), 120)
        self.assertGreater(max(sizes), 1)
        ref = self.rig.strategy()
        self.rig.feed(ref, [m for m in self.minutes if self.cut - 120 * MIN <= m[0] < self.cut])
        want = self.rig.vp(ref, "vp_roll")
        self.assertEqual(vp.total, want.total)  # all the volume of the window is in
        # candles after the cut slide the window: it stays full
        for m in self.minutes:
            if self.cut <= m[0] < self.cut + 10 * MIN:
                s._process(self.rig.bar(*m), False)
        self.assertEqual(len(vp.ring), 120)

    def test_a_coarse_kline_leaves_the_window_when_its_middle_does(self) -> None:
        # one 60-candle kline then 60 empty candles fill a 120 window; 30 more candles later the
        # window start has passed the kline's middle, so its volume is gone
        s = self.rig.strategy(self.cut)
        vp = self.rig.vp(s, "vp_roll")
        vp.set_instrument(0.1, 1, MIN)
        vp.add_kline(self.cut - 120 * MIN, 101.0, 100.0, 100.5, 60.0, 60)
        for j in range(60):
            vp.add_bar(self.cut - (59 - j) * MIN, 100.4, 100.3, 100.35, 0.0)
        self.assertEqual(len(vp.ring), 120)
        self.assertEqual(vp.total, 6_000_000_000)
        for j in range(30):
            vp.add_bar(self.cut + (j + 1) * MIN, 100.4, 100.3, 100.35, 0.0)
        self.assertEqual(vp.total, 6_000_000_000)  # the middle place is still inside the window
        vp.add_bar(self.cut + 31 * MIN, 100.4, 100.3, 100.35, 0.0)
        self.assertEqual(vp.total, 0)  # the window start has passed the middle of the kline

    def test_one_minute_klines_are_exactly_the_candles(self) -> None:
        s = self.rig.strategy(self.cut)
        plan = s.vol_plan(self.cut)
        s.vol_set(payload_for(self.minutes, plan["starts"][0], self.cut, (MIN,)))
        s.on_start()
        ref = self.rig.strategy()
        self.rig.feed(ref, [m for m in self.minutes if self.cut - 120 * MIN <= m[0] < self.cut])
        for m in self.minutes:
            if m[0] >= self.cut:
                s._process(self.rig.bar(*m), False)
                ref._process(self.rig.bar(*m), False)
        self.assertEqual(self.rig.rows(s)[-5:], self.rig.rows(ref)[-5:])


class TestCutOver(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = Rig(graph("vp_day", "vw_day", "obv"))
        self.cut = MIDNIGHT + 6 * HOUR + 50 * MIN
        self.minutes = minute_klines(self.cut - 2 * DAY, 2 * 1440 + 20)
        self.warm_other = self.rig.result.info["warmup_bars_other"]
        self.warm_full = self.rig.result.info["warmup_bars"]

    def prewarmed(self, now: int, cut: int | None = None) -> Any:
        cut = self.cut if cut is None else cut
        s = self.rig.strategy(now)
        plan = s.vol_plan(cut)  # the node prepared the pre-warm at `cut`; start-up is `now` later
        s.vol_set(
            payload_for(self.minutes, min(plan["starts"]), cut, STANDARD, tuple(plan["starts"]))
        )
        s.on_start()
        return s

    def test_overlapping_history_is_not_counted_twice(self) -> None:
        now = self.cut + 5 * MIN + 10 * SEC
        s = self.prewarmed(now)
        self.assertEqual(s._vol_cut, self.cut)
        vp = self.rig.vp(s, "vp_day")
        before = vp.total
        # the history response: 200 bars that reach back before the cut-over, up to `now`
        bars = [
            self.rig.bar(*m)
            for m in self.minutes
            if self.cut - 200 * MIN <= m[0] and m[0] + MIN <= now
        ]
        s.on_historical_bars(bars)
        after_cut = [m for m in self.minutes if m[0] >= self.cut and m[0] + MIN <= now]
        self.assertEqual(len(after_cut), 5)
        # the profile gained exactly the volume of the candles AFTER the cut-over (1e-8 units,
        # rounded per candle like the profile does)
        expected = sum(round(m[5] * 100000000.0) for m in after_cut)
        self.assertEqual(vp.total - before, expected)
        # and every block equals a run that saw each candle exactly once
        ref = self.rig.strategy()
        start = min(s.vol_plan(self.cut)["starts"])
        self.rig.feed(ref, [m for m in self.minutes if m[0] >= start and m[0] + MIN <= now])
        self.assertEqual(vp.profile.keys(), self.rig.vp(ref, "vp_day").profile.keys())
        self.assertEqual(vp.total, self.rig.vp(ref, "vp_day").total)

    def test_other_indicators_still_receive_every_history_bar(self) -> None:
        raw = graph("vp_day", "vw_day")
        raw["nodes"] += [n("px", "price", field="close"), n("ema", "ema", period=5)]
        raw["edges"] += [e("src", "bar", "px", "bar"), e("px", "value", "ema", "input")]
        a, b = sink("k_ema", "ema", "value")
        raw["nodes"] += a
        raw["edges"] += b
        rig = Rig(raw)
        s = rig.strategy(self.cut + 3 * MIN)
        plan = s.vol_plan(self.cut)
        s.vol_set(
            payload_for(
                self.minutes, min(plan["starts"]), self.cut, STANDARD, tuple(plan["starts"])
            )
        )
        s.on_start()
        bars = [
            rig.bar(*m)
            for m in self.minutes
            if self.cut - 10 * MIN <= m[0] and m[0] + MIN <= self.cut + 3 * MIN
        ]
        s.on_historical_bars(bars)
        seen = rig.rows(s)
        self.assertEqual(len(seen), len(bars))  # every bar went through the graph
        self.assertIsNotNone(seen[-1].get(f"o{rig.slots['ema']}_value"))  # EMA(5) saw them all
        self.assertIsNone(seen[0].get(f"o{rig.slots['ema']}_value"))

    def test_history_request_covers_only_what_is_needed(self) -> None:
        now = self.cut + 5 * MIN + 10 * SEC
        s = self.prewarmed(now)
        gap = 5 + 2  # candles from the cut-over to now, plus the margin
        self.assertEqual(s.box.requests, [max(self.warm_other, gap) + 5])
        self.assertLess(s.box.requests[0], 30)
        self.assertLess(s.box.requests[0], self.warm_full)

    def test_without_a_payload_the_request_is_the_old_one(self) -> None:
        s = self.rig.strategy(self.cut)
        s.on_start()
        self.assertEqual(s._vol_cut, 0)
        self.assertEqual(s.box.requests, [self.warm_full + 5])

    def test_a_late_start_never_asks_for_more_than_the_full_history(self) -> None:
        s = self.prewarmed(self.cut + 400 * DAY)  # absurd clock: the request is capped
        self.assertEqual(s.box.requests, [self.warm_full + 5])

    def test_the_payload_is_consumed_once(self) -> None:
        s = self.prewarmed(self.cut + MIN)
        vp = self.rig.vp(s, "vp_day")
        total = vp.total
        s._vol_prewarm()  # a second call has nothing to feed
        self.assertEqual(vp.total, total)
        self.assertIsNone(s._vol_payload)

    def test_a_restart_builds_a_new_strategy_that_pre_warms_again_from_scratch(self) -> None:
        a = self.prewarmed(self.cut + MIN)
        b = self.prewarmed(self.cut + 9 * MIN)
        va, vb = self.rig.vp(a, "vp_day"), self.rig.vp(b, "vp_day")
        self.assertEqual(va.total, vb.total)  # not double: the new object starts empty
        self.assertEqual(va.profile, vb.profile)
        self.assertEqual(
            float(self.rig.ind(a, "vw_day").value), float(self.rig.ind(b, "vw_day").value)
        )

    def test_a_payload_that_starts_too_late_is_ignored(self) -> None:
        s = self.rig.strategy(self.cut)
        plan = s.vol_plan(self.cut)
        payload = payload_for(self.minutes, min(plan["starts"]) + 30 * MIN, self.cut, STANDARD)
        s.vol_set(payload)
        s.on_start()
        self.assertEqual(s._vol_cut, 0)
        self.assertTrue(any("skipped" in w for w in s.box.warns))
        self.assertEqual(self.rig.vp(s, "vp_day").total, 0)
        self.assertEqual(s.box.requests, [self.warm_full + 5])

    def test_a_pre_warm_that_ends_early_leaves_the_gap_to_the_history(self) -> None:
        # the newest klines could not be had: the payload ends 40 minutes before the node's cut
        early = self.cut - 40 * MIN
        s = self.prewarmed(self.cut + 2 * MIN, cut=early)
        self.assertEqual(s._vol_cut, early)
        self.assertEqual(
            s.box.requests[0], (42 + 2) + 5
        )  # the history reaches back to the cut-over
        now = self.cut + 2 * MIN
        bars = [
            self.rig.bar(*m) for m in self.minutes if early - 30 * MIN <= m[0] and m[0] + MIN <= now
        ]
        s.on_historical_bars(bars)
        ref = self.rig.strategy()
        start = min(s.vol_plan(early)["starts"])
        self.rig.feed(ref, [m for m in self.minutes if m[0] >= start and m[0] + MIN <= now])
        a, b = self.rig.vp(s, "vp_day"), self.rig.vp(ref, "vp_day")
        self.assertEqual(a.total, b.total)  # each candle once (the klines part is approximate)

    def test_backtests_never_set_a_payload(self) -> None:
        s = self.rig.strategy(self.cut)
        self.assertEqual(s._vol_cut, 0)
        self.assertIsNone(s._vol_payload)
        for m in self.minutes[:50]:
            s._process(self.rig.bar(*m), False)
        self.assertGreater(self.rig.vp(s, "vp_day").total, 0)  # candles are fed as before

    def test_a_stored_state_older_than_the_gap_extends_the_history_request(self) -> None:
        # Patch D7: a graph with a Counter block keeps the history long enough to reach the stored bar
        raw = graph("vp_day")
        raw["nodes"] += [
            n("cmp_c", "constant", value=1.0),
            n("cmp", "greater_than"),
            n("ct", "counter"),
        ]
        raw["edges"] += [
            e("vp_day", "poc", "cmp", "a"),
            e("cmp_c", "value", "cmp", "b"),
            e("cmp", "out", "ct", "event"),
        ]
        a, b = sink("k_ct", "ct", "value")
        raw["nodes"] += a
        raw["edges"] += b
        rig = Rig(raw)
        self.assertIn("_pst_ts", rig.code)
        now = self.cut + 3 * MIN
        s = rig.strategy(now)
        plan = s.vol_plan(self.cut)
        s.vol_set(
            payload_for(
                self.minutes, min(plan["starts"]), self.cut, STANDARD, tuple(plan["starts"])
            )
        )
        s._pst_ts = self.cut - 90 * MIN  # as if import_state had restored a snapshot of that bar
        s.on_start()
        self.assertEqual(s.box.requests[0], (93 + 2) + 5)


class TestVwapObvDetails(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = Rig(graph("vw_day", "vw_cum", "obv"))
        self.cut = MIDNIGHT + 3 * HOUR
        self.minutes = minute_klines(self.cut - 2 * DAY, 2 * 1440 + 400)

    def run_pair(self, sizes: tuple[int, ...]) -> tuple[Any, Any]:
        s = self.rig.strategy(self.cut)
        plan = s.vol_plan(self.cut)
        s.vol_set(
            payload_for(self.minutes, min(plan["starts"]), self.cut, sizes, tuple(plan["starts"]))
        )
        s.on_start()
        ref = self.rig.strategy()
        day_start = (self.cut - 1) // DAY * DAY
        self.rig.feed(
            ref, [m for m in self.minutes if m[0] >= day_start and m[0] + MIN <= self.cut]
        )
        return s, ref

    def value(self, strat: Any, name: str) -> float:
        return float(self.rig.ind(strat, name).value)

    def test_daily_vwap_is_the_vwap_of_the_current_day_only(self) -> None:
        s, ref = self.run_pair((MIN,))
        self.assertEqual(self.value(s, "vw_day"), self.value(ref, "vw_day"))
        today = [m for m in self.minutes if MIDNIGHT <= m[0] and m[0] + MIN <= self.cut]
        total_v = sum(m[5] for m in today)
        price_v = sum((m[2] + m[3] + m[4]) / 3.0 * m[5] for m in today)
        self.assertAlmostEqual(self.value(s, "vw_day"), price_v / total_v, places=6)

    def test_cumulative_vwap_and_obv_are_anchored_at_the_start_of_the_utc_day(self) -> None:
        s, ref = self.run_pair((MIN,))
        self.assertEqual(self.value(s, "vw_cum"), self.value(ref, "vw_cum"))
        self.assertEqual(self.value(s, "obv"), self.value(ref, "obv"))

    def test_obv_uses_the_kline_close_to_close_sign(self) -> None:
        s, _ = self.run_pair(STANDARD)
        chunks = vp_node.decompose((self.cut - 1) // DAY * DAY, self.cut, STANDARD)
        want, prev = 0.0, None
        for _, _, _, _, _, close, vol in klines_for(self.minutes, chunks):
            if prev is not None:
                want += vol if close > prev else -vol if close < prev else 0.0
            prev = close
        self.assertAlmostEqual(self.value(s, "obv"), want, places=6)

    def test_vwap_after_midnight_resets_exactly_once(self) -> None:
        s, _ = self.run_pair((MIN,))
        before = self.value(s, "vw_day")
        later = [x for x in self.minutes if x[0] >= self.cut][:3]
        s._process(self.rig.bar(*later[0]), False)
        self.assertNotEqual(self.value(s, "vw_day"), before)
        # a pre-warm that ends at 00:00: the last kline closes at midnight and is the OLD day's; the
        # first live candle (closing 00:01) is the new day's and restarts the VWAP
        cut = MIDNIGHT
        s2 = self.rig.strategy(cut)
        plan = s2.vol_plan(cut)
        s2.vol_set(
            payload_for(self.minutes, min(plan["starts"]), cut, STANDARD, tuple(plan["starts"]))
        )
        s2.on_start()
        vd = f"_vd{self.rig.slots['vw_day']}"
        self.assertEqual(getattr(s2, vd), (cut - 1) // DAY)
        nxt = next(x for x in self.minutes if x[0] == cut)
        s2._process(self.rig.bar(*nxt), False)
        self.assertEqual(getattr(s2, vd), cut // DAY)
        typical = (nxt[2] + nxt[3] + nxt[4]) / 3.0
        self.assertAlmostEqual(self.value(s2, "vw_day"), typical, places=9)


class TestSecondCandles(unittest.TestCase):
    def test_second_candles_are_pre_warmed_from_one_minute_klines(self) -> None:
        rig = Rig(graph("vp_day", "vw_day", interval="5-SECOND"))
        cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        minutes = minute_klines(cut - 2 * DAY, 2 * 1440 + 10)
        s = rig.strategy(cut + 33 * SEC)
        plan = s.vol_plan(cut + 33 * SEC)
        self.assertEqual(plan["cut_ns"], cut)
        s.vol_set(payload_for(minutes, min(plan["starts"]), cut, STANDARD, tuple(plan["starts"])))
        s.on_start()
        self.assertEqual(s.box.requests, [])  # second candles have no history request, as before
        self.assertEqual(s._vol_cut, cut)
        vp = rig.vp(s, "vp_day")
        self.assertGreater(vp.total, 0)
        self.assertIsNotNone(vp.result(100.0))
        self.assertTrue(any("Volume pre-warm" in m for m in s.box.infos))
        # the first live 5-second candle is fed (its close time is after the cut-over)
        from nautilus_trader.model import Bar, BarType, Price, Quantity

        ts = cut + 40 * SEC
        total = vp.total
        s._process(
            Bar(
                BarType.from_str(rig.bar_type),
                Price(100.0, 1),
                Price(100.2, 1),
                Price(99.9, 1),
                Price(100.1, 1),
                Quantity(1.5, 3),
                ts,
                ts,
            ),
            False,
        )
        self.assertEqual(vp.total - total, 150_000_000)


class TestHistoryReplay(unittest.TestCase):
    """
    The history request that follows the pre-warm replays bars through the whole graph. Blocks that
    consume a volume block's output (an average of OBV, `x[k]` of a VWAP, a D7 counter of close > VWAP)
    must see exactly what the old full-history start gave them, at the last history bar and at the
    first live bar.
    """

    def setUp(self) -> None:
        self.now = MIDNIGHT + 6 * HOUR + 56 * MIN + 20 * SEC
        self.minutes = minute_klines(MIDNIGHT - DAY, 1440 + 8 * 60)
        self.day_start = MIDNIGHT

    def consumers(self) -> dict:
        nodes = [
            n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
            n("px", "price", field="close"),
            n("obv", "obv"),
            n("vw", "vwap", reset="day"),
            n("avg", "sma", period=20),
            n("lag", "calculus", expr="a - a[3]"),
            n("gt", "greater_than"),
            n("ct", "counter"),
        ]
        edges = [
            e("src", "bar", "px", "bar"),
            e("src", "bar", "obv", "bar"),
            e("src", "bar", "vw", "bar"),
            e("obv", "value", "avg", "input"),
            e("vw", "value", "lag", "a"),
            e("px", "value", "gt", "a"),
            e("vw", "value", "gt", "b"),
            e("gt", "out", "ct", "event"),
        ]
        for name, src, port in (
            ("k_avg", "avg", "value"),
            ("k_lag", "lag", "value"),
            ("k_ct", "ct", "value"),
        ):
            a, b = sink(name, src, port)
            nodes += a
            edges += b
        return {"schema_version": 1, "name": "c", "nodes": nodes, "edges": edges}

    def outputs(self, rig: Rig, strat: Any, row: int = -1) -> dict:
        r = rig.rows(strat)[row]
        return {
            name: r.get(f"o{rig.slots[name]}_{port}")
            for name, port in (("avg", "value"), ("lag", "value"), ("ct", "value"))
        }

    def start(self, rig: Rig, early: int = 0, restore: Any = None) -> Any:
        s = rig.strategy(self.now)
        if restore is not None:
            self.assertTrue(s.import_state(restore))
        plan = s.vol_plan(self.now)
        cut = plan["cut_ns"] - early
        s.vol_set(payload_for(self.minutes, self.day_start, cut, (MIN,), (self.day_start,)))
        s.on_start()
        self.assertEqual(s._vol_cut, cut)
        limit = s.box.requests[0]
        last = (self.now // MIN) * MIN
        first = last - (limit - 1) * MIN
        history = [m for m in self.minutes if first - MIN <= m[0] and m[0] + MIN <= self.now]
        s.on_historical_bars([rig.bar(*m) for m in history][-limit:])
        return s

    def old(self, rig: Rig, upto: int) -> Any:
        s = rig.strategy(self.now)
        rig.feed(s, [m for m in self.minutes if self.day_start <= m[0] and m[0] + MIN <= upto])
        return s

    def test_consumers_of_volume_blocks_equal_the_old_history_path(self) -> None:
        rig = Rig(self.consumers())
        new = self.start(rig)
        old = self.old(rig, self.now)
        live = [m for m in self.minutes if m[0] + MIN > self.now][:2]

        def window(strat: Any) -> dict:  # the counter counts from where its history starts
            return {k: v for k, v in self.outputs(rig, strat).items() if k != "ct"}

        self.assertEqual(window(new), window(old))  # last history bar
        for m in live:
            new._process(rig.bar(*m), False)
            old._process(rig.bar(*m), False)
        self.assertEqual(window(new), window(old))  # first live bars
        self.assertIsNotNone(self.outputs(rig, new)["avg"])
        self.assertIsNotNone(self.outputs(rig, new)["lag"])
        # the average of OBV moves bar by bar through the history (not one frozen OBV value)
        history_avg = [r.get(f"o{rig.slots['avg']}_value") for r in rig.rows(new)]
        self.assertGreater(len({v for v in history_avg if v is not None}), 1)

    def test_the_margin_bars_before_the_cut_have_no_value(self) -> None:
        rig = Rig(self.consumers())
        new = self.start(rig)
        first = rig.rows(new)[0]
        self.assertIsNone(first.get(f"o{rig.slots['obv']}_value"))
        self.assertIsNone(first.get(f"o{rig.slots['vw']}_value"))

    def test_a_restored_counter_equals_the_uninterrupted_run(self) -> None:
        rig = Rig(self.consumers())
        saved_at = self.now - 40 * MIN
        a = self.old(rig, saved_at)
        doc = json.loads(json.dumps(a.export_state()))
        new = self.start(rig, restore=doc)
        old = self.old(rig, self.now)
        self.assertEqual(self.outputs(rig, new)["ct"], self.outputs(rig, old)["ct"])
        self.assertGreater(self.outputs(rig, new)["ct"], 0)
        # the pre-warm ended before the stored bar, so the history reached it
        self.assertLessEqual(new._vol_cut, saved_at)

    def test_an_early_payload_leaves_no_hole_in_obv_and_cumulative_vwap(self) -> None:
        rig = Rig(graph("obv", "vw_cum", "vw_day"))
        new = self.start(rig, early=60 * MIN)
        self.assertGreaterEqual(new.box.requests[0], 60 + 2)
        old = self.old(rig, self.now)
        for name in ("obv", "vw_cum", "vw_day"):
            self.assertEqual(float(rig.ind(new, name).value), float(rig.ind(old, name).value), name)

    def test_a_payload_that_ends_beyond_the_history_cap_is_skipped(self) -> None:
        rig = Rig(graph("obv", "vw_cum"))
        s = rig.strategy(self.now)
        far = self.now - 8 * DAY
        minutes = minute_klines((far - 1) // DAY * DAY, 1440 + 60)
        s.vol_set(payload_for(minutes, (far - 1) // DAY * DAY, far // MIN * MIN, (MIN,)))
        s.on_start()
        self.assertEqual(s._vol_cut, 0)
        self.assertTrue(any("too long ago" in w for w in s.box.warns))
        self.assertEqual(s.box.requests, [rig.result.info["warmup_bars"] + 5])
        self.assertEqual(float(rig.ind(s, "obv").value), 0.0)


class TestRollingSecondCandles(unittest.TestCase):
    def test_a_window_that_starts_inside_a_minute_is_still_pre_warmed(self) -> None:
        raw = graph("vp_roll", interval="5-SECOND")
        raw["nodes"][1]["params"]["rolling_bars"] = (
            100  # 100 x 5 s = 500 s: not a whole number of minutes
        )
        rig = Rig(raw)
        cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        s = rig.strategy(cut + 12 * SEC)
        plan = s.vol_plan(cut + 12 * SEC)
        self.assertEqual(plan["starts"], [cut - 500 * SEC])
        minutes = minute_klines(cut - 3 * HOUR, 3 * 60 + 5)
        payload = payload_for(minutes, plan["starts"][0], cut, STANDARD, tuple(plan["starts"]))
        self.assertEqual(payload["from_ns"], cut - 8 * MIN)  # the first whole minute inside it
        s.vol_set(payload)
        s.on_start()
        self.assertEqual(s._vol_cut, cut)  # accepted: 20 s short is less than one unit
        vp = rig.vp(s, "vp_roll")
        self.assertEqual(len(vp.ring), 96)  # 8 minutes of 12 candles; 4 more live candles fill it
        self.assertIsNone(vp.result(100.0))


class TestMultiTimeframe(unittest.TestCase):
    """
    A Bars block with 1-MINUTE + 15-MINUTE (trigger 15m): the profile runs on the 15-minute bars, the
    VWAP on the 1-minute bars; the cut-over is aligned to the 15-minute trigger.
    """

    def graph(self) -> dict:
        nodes = [
            n(
                "src",
                "bars",
                instrument_id=INST,
                interval="1-MINUTE",
                interval_2="15-MINUTE",
                trigger_interval="15-MINUTE",
            ),
            n("vp", "volume_profile_poc", mode="session", session="day", bin_ticks=10),
            n("vw", "vwap", reset="day"),
        ]
        edges = [e("src", "bar_2", "vp", "bar"), e("src", "bar", "vw", "bar")]
        for name, port in (("vp", "poc"), ("vw", "value")):
            a, b = sink(f"k_{name}", name, port)
            nodes += a
            edges += b
        return {"schema_version": 1, "name": "mtf", "nodes": nodes, "edges": edges}

    def test_cut_over_is_aligned_to_the_trigger_and_both_blocks_are_fed(self) -> None:
        rig = Rig(self.graph())
        self.assertIn("VOL_UNIT_NS = 900000000000", rig.code)
        now = MIDNIGHT + 6 * HOUR + 56 * MIN + 10 * SEC
        s = rig.strategy(now)
        plan = s.vol_plan(now)
        back = rig.result.info["warmup_bars_other"] * MIN
        self.assertEqual(plan["cut_ns"], (now - 2 * SEC - back) // (15 * MIN) * (15 * MIN))
        self.assertEqual(plan["cut_ns"] % (15 * MIN), 0)
        minutes = minute_klines(MIDNIGHT - DAY, 1440 + 7 * 60)
        # unit 15 minutes: sizes 4h, 1h, 30m, 15m
        sizes = vp_node.sizes_for(plan["unit_ns"])
        self.assertEqual(tuple(x // MIN for x in sizes), (240, 60, 30, 15))
        s.vol_set(
            payload_for(minutes, min(plan["starts"]), plan["cut_ns"], sizes, tuple(plan["starts"]))
        )
        s.on_start()
        self.assertEqual(s._vol_cut, plan["cut_ns"])
        self.assertGreater(rig.vp(s, "vp").total, 0)
        self.assertGreater(float(rig.ind(s, "vw").value), 0.0)
        self.assertEqual(rig.vp(s, "vp").interval_ns, 15 * MIN)  # 1 candle = a 15-minute bar
        # the 1-minute history after the cut-over builds the next 15-minute bar for the profile
        total = rig.vp(s, "vp").total
        for m in minutes:
            if plan["cut_ns"] <= m[0] < plan["cut_ns"] + 15 * MIN:
                s._process(rig.bar(*m), False)
        self.assertGreater(rig.vp(s, "vp").total, total)


class TestLogLine(unittest.TestCase):
    def test_the_log_line_names_the_kline_mix_and_the_time(self) -> None:
        rig = Rig(graph("vp_day", "vw_day"))
        cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        minutes = minute_klines(cut - 2 * DAY, 2 * 1440 + 10)
        s = rig.strategy(cut)
        plan = s.vol_plan(cut)
        s.vol_set(payload_for(minutes, min(plan["starts"]), cut, STANDARD, tuple(plan["starts"])))
        s.on_start()
        line = next(m for m in s.box.infos if m.startswith("Volume pre-warm"))
        self.assertRegex(line, r"4h x\d+")
        self.assertRegex(line, r"fed \d+ klines in \d+\.\d\d s")


class TestVersion(unittest.TestCase):
    def test_version_is_19(self) -> None:
        self.assertEqual(COMPILER_VERSION, 30)
        self.assertIn("COMPILER_VERSION = 30", compile_graph(graph("obv")).code)


if __name__ == "__main__":
    unittest.main()
