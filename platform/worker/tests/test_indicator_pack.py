"""
Patch 2.4a "Indicator pack", backtester image part.

* Value test: the generated strategy (golden `pack_all`: every new block once) is run through the
  real BacktestEngine on the fixture bars; every output of every block, on every bar, must equal the
  raw NautilusTrader indicator fed with the same bars (this proves the wiring, not Nautilus' math).
* Golden backtests: three strategies built from new blocks are replayed against an oracle that
  computes the signals from raw Nautilus indicator values and re-implements the position logic; the
  trades must match exactly. The digests are also recorded (`pack_*.expected.json`).
"""

from __future__ import annotations

import json
import re
import unittest
from typing import Any

from nautilus_trader import indicators as nt

from platform_worker import fixtures, runner
from platform_worker.tests import test_golden_backtests as tg

BAR_COUNT = 1200


def build_run(code: str, bars: list, instrument: Any, options: dict | None = None) -> Any:
    """
    Run `code` (a generated module; executed directly, so the sandbox hash check is not involved)
    over `bars`; returns the module namespace.
    """
    namespace: dict[str, Any] = {}
    exec(compile(code, "<generated>", "exec"), namespace)  # noqa: S102 - our own golden module
    engine_bars, bar_type = runner.as_external(bars)
    job = {"instrument_id": str(instrument.id), "starting_balance": 10000}
    engine = runner.build_engine(instrument, engine_bars, job)
    strategy = namespace["create_strategy"](
        str(instrument.id), bar_type or str(bars[0].bar_type), options or {}
    )
    engine.add_strategy(strategy)
    engine.run()
    engine.dispose()
    return namespace


# ---- raw Nautilus indicators, constructed and fed independently of the generated code ----------
def raw_indicator(ptype: str, p: dict[str, Any]) -> Any:
    return {
        "stochastic": lambda: nt.Stochastics(p["period_k"], p["period_d"], p["slowing"]),
        "cci": lambda: nt.CommodityChannelIndex(p["period"], p["scalar"]),
        "roc": lambda: nt.RateOfChange(p["period"]),
        "aroon": lambda: nt.AroonOscillator(p["period"]),
        "directional_movement": lambda: nt.DirectionalMovement(p["period"]),
        "keltner": lambda: nt.KeltnerChannel(p["period"], p["k"]),
        "donchian": lambda: nt.DonchianChannel(p["period"]),
        "highest": lambda: nt.DonchianChannel(p["period"]),
        "lowest": lambda: nt.DonchianChannel(p["period"]),
        "vwap": lambda: nt.VolumeWeightedAveragePrice(),
        "obv": lambda: nt.OnBalanceVolume(),
        "wma": lambda: nt.WeightedMovingAverage(p["period"]),
        "hma": lambda: nt.HullMovingAverage(p["period"]),
        "dema": lambda: nt.DoubleExponentialMovingAverage(p["period"]),
        "ama": lambda: nt.AdaptiveMovingAverage(p["er_period"], p["fast_period"], p["slow_period"]),
        "zscore": lambda: nt.ZScore(p["period"]),
        "efficiency_ratio": lambda: nt.EfficiencyRatio(p["period"]),
        "swings": lambda: nt.Swings(p["period"]),
    }[ptype]()


def feed(ptype: str, ind: Any, bar: Any) -> None:
    h, low, c, v = float(bar.high), float(bar.low), float(bar.close), float(bar.volume)
    if ptype in ("stochastic", "cci", "keltner"):
        ind.update_raw(h, low, c)
    elif ptype in ("aroon", "directional_movement", "donchian", "highest", "lowest"):
        ind.update_raw(h, low)
    elif ptype == "vwap":
        ind.handle_bar(bar)  # Nautilus' own bar handler (typical price)
    elif ptype == "obv":
        ind.update_raw(c, v)
    elif ptype == "swings":
        ind.update_raw(h, low, float(bar.ts_init))
    else:  # series blocks, fed with the close
        ind.update_raw(c)


# output port -> indicator attribute
READS = {
    "stochastic": {"k": "value_k", "d": "value_d"},
    "aroon": {"up": "aroon_up", "down": "aroon_down", "osc": "value"},
    "directional_movement": {"pos": "pos", "neg": "neg"},
    "keltner": {"upper": "upper", "middle": "middle", "lower": "lower"},
    "donchian": {"upper": "upper", "middle": "middle", "lower": "lower"},
    "highest": {"value": "upper"},
    "lowest": {"value": "lower"},
    "swings": {"high": "high_price", "low": "low_price"},
}


class TestPackValues(unittest.TestCase):
    """
    Generated strategy vs the raw indicators, bar by bar.
    """

    def test_every_block_matches_its_raw_nautilus_indicator(self) -> None:
        graph = json.loads((tg.GOLDEN / "pack_all.graph.json").read_text())
        code = (tg.GOLDEN / "pack_all.py").read_text()
        # the generated slot of each node: the first `o<N>_` assignment after its comment line
        slots = {
            m["id"]: int(m["idx"])
            for m in re.finditer(r"# node \w+: (?P<id>\w+)\n\s+o(?P<idx>\d+)_", code)
        }
        probe = (
            "        PROBE.append({k: v for k, v in locals().items() "
            "if k[0] == 'o' and k[1:2].isdigit() and not k.endswith('_bar')})\n"
        )
        self.assertEqual(code.count("        if not trade:\n"), 1)
        patched = code.replace("        if not trade:\n", probe + "        if not trade:\n", 1)
        patched = patched.replace("GRAPH_SHA256 =", "PROBE = []\nGRAPH_SHA256 =", 1)

        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BAR_COUNT)
        namespace = build_run(patched, bars, instrument)
        values = namespace["PROBE"]
        self.assertEqual(len(values), BAR_COUNT)

        blocks = [x for x in graph["nodes"] if x["type"] in tg_pack_types()]
        self.assertEqual(len(blocks), 18)
        compared = 0
        for node in blocks:
            ptype, nid = node["type"], node["id"]
            reads = READS.get(ptype, {"value": "value"})
            ind = raw_indicator(ptype, node["params"])
            seen_value = set()
            previous: dict[str, float | None] = {}
            lagged = ptype in ("highest", "lowest") and (
                node["params"].get("window", "previous") == "previous"
            )
            first_ready = None
            for i, bar in enumerate(bars):
                feed(ptype, ind, bar)
                if first_ready is None and ind.initialized:
                    first_ready = i
                for port, attr in reads.items():
                    got = values[i][f"o{slots[nid]}_{port}"]
                    current = float(getattr(ind, attr)) if ind.initialized else None
                    # Highest / Lowest, window "previous": the channel value of the previous bar
                    want = previous.get(port) if lagged else current
                    previous[port] = current
                    self.assertEqual(got, want, (ptype, nid, port, i))
                    compared += 1
                    if want is not None:
                        seen_value.add(want)
            # not vacuous: the indicator did initialize and produced varying values
            self.assertIsNotNone(first_ready, ptype)
            if ptype not in ("vwap",):
                self.assertGreater(len(seen_value), 20, ptype)
        self.assertGreater(compared, 25 * BAR_COUNT // 2)
        print(f"value test: {len(blocks)} blocks, {compared} output values compared exactly")

    def test_outputs_are_none_before_initialized(self) -> None:
        # a slow indicator (DEMA 15 = 29 bars): no value on the first 28 bars, then a value
        graph = json.loads((tg.GOLDEN / "pack_all.graph.json").read_text())
        dema = next(x for x in graph["nodes"] if x["type"] == "dema")
        self.assertEqual(dema["params"]["period"], 15)
        ind = nt.DoubleExponentialMovingAverage(15)
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 40)
        ready = []
        for bar in bars:
            ind.update_raw(float(bar.close))
            ready.append(ind.initialized)
        self.assertEqual(ready.index(True), 28)


def tg_pack_types() -> set[str]:
    return {
        "stochastic",
        "cci",
        "roc",
        "aroon",
        "directional_movement",
        "keltner",
        "donchian",
        "highest",
        "lowest",
        "vwap",
        "obv",
        "wma",
        "hma",
        "dema",
        "ama",
        "zscore",
        "efficiency_ratio",
        "swings",
    }


GOLDENS = ("pack_stoch_dm", "pack_donchian_keltner", "pack_ama_hma")


class TestPackGoldens(unittest.TestCase):
    def setUp(self) -> None:
        from platform_worker.results import iso

        self.iso = iso
        self.instrument = fixtures.make_instrument()
        self.bars = fixtures.make_bars(self.instrument, tg.BAR_COUNT)
        self.oracle = tg.Oracle(self.bars)

    # -- helpers ----------------------------------------------------------------------------
    def raw_series(self, ptype: str, params: dict[str, Any], *ports: tuple[str, str]) -> tuple:
        """
        Run a raw Nautilus indicator over the bars: per requested (port->attribute) a list of
        floats (None before `initialized`), and the index of the first initialized bar.
        """
        ind = raw_indicator(ptype, params)
        out: tuple[list[float | None], ...] = tuple([] for _ in ports)
        first = None
        for i, bar in enumerate(self.bars):
            feed(ptype, ind, bar)
            if first is None and ind.initialized:
                first = i
            for column, (_, attr) in zip(out, ports, strict=True):
                column.append(float(getattr(ind, attr)) if ind.initialized else None)
        return (*out, first)

    @staticmethod
    def both(a: list, b: list) -> list[bool | None]:
        return [None if x is None or y is None else (x and y) for x, y in zip(a, b, strict=True)]

    @staticmethod
    def gt(a: list, b: list) -> list[bool | None]:
        return [None if x is None or y is None else x > y for x, y in zip(a, b, strict=True)]

    @staticmethod
    def lt(a: list, b: list) -> list[bool | None]:
        return [None if x is None or y is None else x < y for x, y in zip(a, b, strict=True)]

    def check(self, name: str, buy: list, sell: list, warm: int) -> dict:
        result = tg.run_golden(name)
        self.assertEqual(result["status"], "completed")
        expected = [
            (s, self.iso(a), round(p, 2), self.iso(b), round(q, 2))
            for s, a, p, b, q in self.oracle.entries(buy, sell, warm=warm)
        ]
        actual = [
            (t["side"], t["entry_time"], t["entry_price"], t["exit_time"], t["exit_price"])
            for t in result["trades"]
        ]
        self.assertGreater(len(actual), 5, name)
        self.assertEqual(actual, expected, name)
        # nothing happens before every indicator is initialized
        index = {self.iso(b[0]): i for i, b in enumerate(self.oracle.bars)}
        first_order = min(index[o["time"]] for o in result["orders"])
        self.assertGreaterEqual(first_order, warm, (name, first_order, warm))
        self.assertGreater(sum(1 for v in buy if v is True), 3, name)
        self.assertGreater(sum(1 for v in sell if v is True), 3, name)
        print(f"{name}: {len(actual)} trades match the oracle; first order at bar {first_order}")
        return result

    def test_digests_are_recorded(self) -> None:
        import os

        update = os.environ.get("UPDATE_GOLDEN") == "1"
        for name in GOLDENS:
            with self.subTest(graph=name):
                result = tg.run_golden(name)
                self.assertEqual(result["status"], "completed")
                actual = tg.digest(result)
                path = tg.GOLDEN / f"{name}.expected.json"
                if update:
                    path.write_text(json.dumps(actual, indent=1) + "\n")
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))
                self.assertEqual(tg.digest(tg.run_golden(name)), actual)  # deterministic

    # -- the oracles -------------------------------------------------------------------------
    def test_stochastic_with_directional_movement_filter(self) -> None:
        # buy: %K crosses above %D while +DM > -DM; sell: %K crosses below %D while -DM > +DM
        k, d, s_first = self.raw_series(
            "stochastic",
            {"period_k": 14, "period_d": 3, "slowing": 1},
            ("k", "value_k"),
            ("d", "value_d"),
        )
        pos, neg, d_first = self.raw_series(
            "directional_movement", {"period": 14}, ("pos", "pos"), ("neg", "neg")
        )
        up, dn = self.oracle.crosses(k, d), self.oracle.crosses(d, k)
        buy = self.both(up, self.gt(pos, neg))
        sell = self.both(dn, self.gt(neg, pos))
        self.assertEqual((s_first, d_first), (15, 14))
        result = self.check("pack_stoch_dm", buy, sell, warm=max(s_first, d_first))
        # plausibility: every long entry had %K above %D and +DM above -DM on its entry bar
        index = {self.iso(b[0]): i for i, b in enumerate(self.oracle.bars)}
        for t in result["trades"]:
            i = index[t["entry_time"]]
            if t["side"] == "LONG":
                self.assertTrue(k[i] > d[i] and pos[i] > neg[i], (i, t))
            else:
                self.assertTrue(k[i] < d[i] and neg[i] > pos[i], (i, t))

    def test_donchian_breakout_with_keltner_filter(self) -> None:
        # buy: close > previous bar's highest-high(20) and close > Keltner middle; sell: mirrored
        hi, d_first = self.raw_series("highest", {"period": 20}, ("value", "upper"))
        lo = self.raw_series("lowest", {"period": 20}, ("value", "lower"))[0]
        mid, k_first = self.raw_series("keltner", {"period": 20, "k": 1.5}, ("m", "middle"))
        close = [b[4] for b in self.oracle.bars]
        brk_up = [
            None if i == 0 or hi[i - 1] is None else close[i] > hi[i - 1] for i in range(len(close))
        ]
        brk_dn = [
            None if i == 0 or lo[i - 1] is None else close[i] < lo[i - 1] for i in range(len(close))
        ]
        buy = self.both(brk_up, [None if m is None else close[i] > m for i, m in enumerate(mid)])
        sell = self.both(brk_dn, [None if m is None else close[i] < m for i, m in enumerate(mid)])
        self.assertEqual((d_first, k_first), (19, 19))
        self.check("pack_donchian_keltner", buy, sell, warm=max(d_first, k_first))

    def test_hma_ama_cross_with_efficiency_filter(self) -> None:
        # buy: HMA(16) crosses above AMA(10,2,30) while ER(10) > 0.2; sell: crosses below
        hma, h_first = self.raw_series("hma", {"period": 16}, ("v", "value"))
        ama, a_first = self.raw_series(
            "ama", {"er_period": 10, "fast_period": 2, "slow_period": 30}, ("v", "value")
        )
        er, e_first = self.raw_series("efficiency_ratio", {"period": 10}, ("v", "value"))
        efficient = [None if v is None else v > 0.2 for v in er]
        buy = self.both(self.oracle.crosses(hma, ama), efficient)
        sell = self.both(self.oracle.crosses(ama, hma), efficient)
        self.assertEqual((h_first, a_first, e_first), (18, 10, 9))
        self.check("pack_ama_hma", buy, sell, warm=max(h_first, a_first, e_first))


if __name__ == "__main__":
    unittest.main()
