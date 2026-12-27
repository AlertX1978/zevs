"""
Patch 2.4a+ golden backtests, backtester image part.

* `adx_trend_filter`: EMA(8/21) cross, taken only while ADX(14) > threshold and +DI / -DI agree
  with the direction.
* `vwap_daily`: the close crossing the daily (UTC midnight reset) VWAP.

Both are run through the real BacktestEngine and the trades are compared with an oracle that builds
the signals from the independent `adx_oracle` (80-digit Decimal Wilder ADX / per-day VWAP) and
re-implements the position logic (`test_golden_backtests.Oracle`). The digests are also recorded
(`*.expected.json`; regenerate with `UPDATE_GOLDEN=1`).
"""

from __future__ import annotations

import json
import os
import re
import unittest

from platform_worker import fixtures
from platform_worker.tests import adx_oracle
from platform_worker.tests import test_golden_backtests as tg

GOLDENS = ("adx_trend_filter", "vwap_daily")


class TestAdxVwapGoldens(unittest.TestCase):
    def setUp(self) -> None:
        from platform_worker.results import iso

        self.iso = iso
        self.instrument = fixtures.make_instrument()
        self.bars = fixtures.make_bars(self.instrument, tg.BAR_COUNT)
        self.oracle = tg.Oracle(self.bars)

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
        index = {self.iso(b[0]): i for i, b in enumerate(self.oracle.bars)}
        first_order = min(index[o["time"]] for o in result["orders"])
        self.assertGreaterEqual(first_order, warm, (name, first_order, warm))
        self.assertGreater(sum(1 for v in buy if v is True), 3, name)
        self.assertGreater(sum(1 for v in sell if v is True), 3, name)
        print(f"{name}: {len(actual)} trades match the oracle; first order at bar {first_order}")
        return result

    def test_digests_are_recorded(self) -> None:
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

    def test_adx_as_a_trend_filter(self) -> None:
        graph = json.loads((tg.GOLDEN / "adx_trend_filter.graph.json").read_text())
        nodes = {x["id"]: x for x in graph["nodes"]}
        period = nodes["adx"]["params"]["period"]
        threshold = float(re.fullmatch(r"a > ([\d.]+)", nodes["trend"]["params"]["expr"])[1])
        self.assertEqual((period, nodes["fast"]["params"]["period"]), (14, 8))
        data = [
            (adx_oracle.frac(b.high), adx_oracle.frac(b.low), adx_oracle.frac(b.close))
            for b in self.bars
        ]
        want = adx_oracle.wilder_adx(data, period)
        adx = [None if w is None else float(w[0]) for w in want]
        pdi = [None if w is None else float(w[1]) for w in want]
        mdi = [None if w is None else float(w[2]) for w in want]
        fast = self.oracle.ema(nodes["fast"]["params"]["period"])
        slow = self.oracle.ema(nodes["slow"]["params"]["period"])
        trend = [None if a is None else a > threshold for a in adx]
        di_up = [None if a is None else a > b for a, b in zip(pdi, mdi, strict=True)]
        di_dn = [None if a is None else a > b for a, b in zip(mdi, pdi, strict=True)]
        up, dn = self.oracle.crosses(fast, slow), self.oracle.crosses(slow, fast)

        def both(a: list, b: list) -> list:
            return [
                None if x is None or y is None else (x and y) for x, y in zip(a, b, strict=True)
            ]

        buy = both(both(up, trend), di_up)
        sell = both(both(dn, trend), di_dn)
        first = next(i for i, a in enumerate(adx) if a is not None)
        self.assertEqual(first, 2 * period - 1)
        result = self.check("adx_trend_filter", buy, sell, warm=first)
        # the filter really filters: more EMA crosses than trades, and every entry had ADX above
        # the threshold with +DI / -DI on the side of the trade
        self.assertGreater(sum(1 for v in up if v) + sum(1 for v in dn if v), len(result["trades"]))
        index = {self.iso(b[0]): i for i, b in enumerate(self.oracle.bars)}
        for t in result["trades"]:
            i = index[t["entry_time"]]
            self.assertGreater(adx[i], threshold, (i, t))
            self.assertTrue(pdi[i] > mdi[i] if t["side"] == "LONG" else mdi[i] > pdi[i], (i, t))

    def test_close_crossing_the_daily_vwap(self) -> None:
        graph = json.loads((tg.GOLDEN / "vwap_daily.graph.json").read_text())
        self.assertEqual(
            next(x for x in graph["nodes"] if x["id"] == "vw")["params"], {"reset": "day"}
        )
        data = [
            (
                int(b.ts_event),
                adx_oracle.frac(b.high),
                adx_oracle.frac(b.low),
                adx_oracle.frac(b.close),
                adx_oracle.frac(b.volume),
            )
            for b in self.bars
        ]
        vwap = [None if v is None else float(v) for v in adx_oracle.daily_vwap(data)]
        close = [b[4] for b in self.oracle.bars]
        buy = self.oracle.crosses(close, vwap)
        sell = self.oracle.crosses(vwap, close)
        days = {(b[0] - 1) // adx_oracle.DAY_NS for b in self.oracle.bars}
        self.assertEqual(len(days), 3)  # three UTC days, two midnights inside the run
        self.check("vwap_daily", buy, sell, warm=0)
        # the daily reset matters: the cumulative VWAP would have given other trades
        cumulative = [None if v is None else float(v) for v in adx_oracle.cumulative_vwap(data)]
        other = self.oracle.entries(
            self.oracle.crosses(close, cumulative), self.oracle.crosses(cumulative, close), warm=0
        )
        self.assertNotEqual(other, self.oracle.entries(buy, sell, warm=0))


if __name__ == "__main__":
    unittest.main()
