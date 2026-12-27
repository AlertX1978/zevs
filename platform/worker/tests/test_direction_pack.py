"""
Patch 2.6 "Direction blocks", backtester image part.

Every branch strategy (Direction -> Filter ... -> Enter, optional Bias) is run through the real
BacktestEngine next to the CLASSIC strategy it must equal (the same conditions ANDed into Market buy /
Market sell) on the same 2,500 fixture bars. The trades, the orders (side, type, size, fill price,
reduce-only, time, fees) and every summary figure must be identical. The pairs:

* dir_long / cls_long           Long branch, 2 chained Filters, exit by a classic Close position
* dir_short / cls_short         Short branch, 2 chained Filters
* dir_both / cls_both           both branches (reversals), 3 and 2 chained Filters
* dir_bias, dir_mktbias / cls_bias   Bias on the Direction blocks / on Market buy and sell
* dir_mtf / cls_mtf             1-minute trigger with a 15-minute filter (multi-timeframe)
* dir_conflict / cls_conflict   a Long and a Short branch true on the same bar
* dir_mixed / cls_mixed         a Long branch and a classic Market sell true on the same bar
* dir_flags / cls_flags         non-default Enter flags (close_opposite false, allow_add true), percent_equity sizing,
                                a binding Max position, a cooldown and a Bias with an explicit `short` input

The digests of the branch strategies are recorded in `dir_*.expected.json`.
"""

from __future__ import annotations

import json
import os
import unittest

from nautilus_trader import indicators as nt

from platform_worker import fixtures
from platform_worker.tests import test_golden_backtests as tg

PAIRS = (
    ("dir_long", "cls_long"),
    ("dir_short", "cls_short"),
    ("dir_both", "cls_both"),
    ("dir_bias", "cls_bias"),
    ("dir_mktbias", "cls_bias"),
    ("dir_mtf", "cls_mtf"),
    ("dir_conflict", "cls_conflict"),
    ("dir_mixed", "cls_mixed"),
    ("dir_flags", "cls_flags"),
)
RECORDED = tuple(sorted({a for a, _ in PAIRS} | {"dir_bias_warm", "dir_flags_co"}))


def comparable(result: dict) -> dict:
    """
    Everything that must be equal between a branch strategy and its classic twin: the summary, the
    trades and the orders without their ids (order ids carry the strategy's own counter only).
    """
    return {
        "status": result["status"],
        "summary": result["summary"],
        "trades": result["trades"],
        "orders": [{k: v for k, v in o.items() if k != "id"} for o in result["orders"]],
        "markers": result["markers"],
        "skipped": result["skipped_entries"],
    }


class TestDirectionGoldens(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        names = {n for pair in PAIRS for n in pair} | {
            "cls_nobias",
            "dir_bias_warm",
            "dir_flags_co",
        }
        cls.results = {name: tg.run_golden(name) for name in sorted(names)}

    def test_branch_strategies_equal_their_classic_twins(self) -> None:
        for branch, classic in PAIRS:
            with self.subTest(branch=branch, classic=classic):
                a, b = self.results[branch], self.results[classic]
                self.assertEqual(a["status"], "completed")
                self.assertGreaterEqual(a["summary"]["trades"], 5, branch)
                self.assertEqual(comparable(a), comparable(b))
                print(
                    f"{branch} == {classic}: {a['summary']['trades']} trades, {len(a['orders'])} orders"
                )

    def test_the_flags_pair_exercises_the_risk_and_netting_paths(self) -> None:
        result = self.results["dir_flags"]
        self.assertGreaterEqual(result["summary"]["trades"], 5)
        entries = [o for o in result["orders"] if not o["reduce_only"]]
        sizes = {o["qty"] for o in entries}
        self.assertIn(0.002, sizes)  # percent_equity sizing (1.5 % of equity), not the fixed 0.01
        self.assertNotIn(0.01, sizes)
        self.assertIn(0.001, sizes)  # an add cut down by Max position 0.003 (0.002 + 0.001)
        adds = sum(1 for a, b in zip(entries, entries[1:], strict=False) if a["side"] == b["side"])
        self.assertGreater(adds, 3)  # allow_add true on the Long Enter: entries while already long
        self.assertGreater(
            sum(1 for o in result["orders"] if o["reduce_only"]), 3
        )  # exits by stops / reversals

    @staticmethod
    def flips(result: dict, side: str) -> int:
        """
        Reversals into `side`: a reduce-only order and an entry of that side on the same bar.
        """
        reduce = {o["time"] for o in result["orders"] if o["reduce_only"] and o["side"] == side}
        entry = {o["time"] for o in result["orders"] if not o["reduce_only"] and o["side"] == side}
        return len(reduce & entry)

    def test_close_opposite_false_refuses_to_reverse(self) -> None:
        """
        dir_flags has close_opposite=false on its Long Enter, so a long signal while short never
        flips; dir_flags_co is the same graph with it true and does flip (the Short Enter, with the
        default true, flips in both). The flag therefore really reaches the generated entry call.
        """
        base, flipped = self.results["dir_flags"], self.results["dir_flags_co"]
        self.assertEqual(self.flips(base, "BUY"), 0)
        self.assertGreater(self.flips(base, "SELL"), 0)
        self.assertGreater(self.flips(flipped, "BUY"), 0)
        self.assertEqual(self.flips(flipped, "SELL"), self.flips(base, "SELL"))
        self.assertNotEqual(comparable(base), comparable(flipped))

    def test_the_pairs_cover_both_sides(self) -> None:
        sides = {name: {t["side"] for t in self.results[name]["trades"]} for name in self.results}
        self.assertEqual(sides["dir_long"], {"LONG"})
        self.assertEqual(sides["dir_short"], {"SHORT"})
        self.assertEqual(sides["dir_both"], {"LONG", "SHORT"})
        self.assertEqual(sides["dir_mtf"], {"LONG", "SHORT"})

    def test_digests_are_recorded(self) -> None:
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        for name in RECORDED:
            with self.subTest(graph=name):
                actual = tg.digest(self.results[name])
                path = tg.GOLDEN / f"{name}.expected.json"
                if update:
                    path.write_text(json.dumps(actual, indent=1) + "\n")
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))
                self.assertEqual(tg.digest(tg.run_golden(name)), actual)  # deterministic

    def closes(self) -> tuple[list[str], list[float]]:
        from platform_worker.results import iso

        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, tg.BAR_COUNT)
        oracle = tg.Oracle(bars)
        return [iso(b[0]) for b in oracle.bars], [b[4] for b in oracle.bars]

    def bias_oracle(self, period: int):
        times, closes = self.closes()
        ema = nt.ExponentialMovingAverage(period)
        above: list[bool | None] = []
        for c in closes:
            ema.update_raw(c)
            above.append(c > float(ema.value) if ema.initialized else None)
        at = {t: i for i, t in enumerate(times)}

        def violations(result: dict) -> tuple[int, int, int]:
            """(entries against the bias, entries with it, bar of the first order)"""
            bad = good = 0
            for o in result["orders"]:
                if o["reduce_only"] or o["status"] != "FILLED":
                    continue
                state = above[at[o["time"]]]
                ok = state is True if o["side"] == "BUY" else state is False
                good += ok
                bad += not ok
            return bad, good, min(at[o["time"]] for o in result["orders"])

        return violations

    def test_bias_gates_entries_against_an_ema_oracle(self) -> None:
        """
        Bias = close > EMA(50): every Long entry order is placed on a bar whose close is above the
        EMA, every Short entry on a bar whose close is NOT above it (the complement). Without the bias
        the same crosses do trade against it, so the check has teeth.
        """
        violations = self.bias_oracle(50)
        for name in ("dir_bias", "dir_mktbias"):
            bad, good, _ = violations(self.results[name])
            self.assertEqual(bad, 0, name)
            self.assertGreater(good, 3, name)
        bad, _, _ = violations(self.results["cls_nobias"])
        self.assertGreater(bad, 0, "the unbiased strategy must trade against the bias")

    def test_a_bias_without_a_value_blocks_every_entry(self) -> None:
        """
        The bias EMA(400) has no value for the first 399 bars: a bias input with no value allows
        neither direction, so no order is placed before bar 399, although the same crosses trade much
        earlier without the bias; from then on the entries follow the bias.
        """
        bad, good, first = self.bias_oracle(400)(self.results["dir_bias_warm"])
        self.assertEqual(bad, 0)
        self.assertGreater(good, 0)
        self.assertGreaterEqual(first, 399)
        _, _, first_free = self.bias_oracle(400)(self.results["cls_nobias"])
        self.assertLess(first_free, 399)

    def test_conflict_is_decided_like_two_classic_blocks(self) -> None:
        """
        Long and Short branches are true on the same bar: the entry with the smaller node id that can
        open an order wins and the other is skipped (one entry per bar). `ea_short` < `eb_long`, so the
        very first trade is the short one, on a cross-up bar, exactly as `a_sell` < `b_buy` classically.
        """
        result = self.results["dir_conflict"]
        self.assertEqual(result["trades"][0]["side"], "SHORT")
        buys_on_sell_bars = {
            o["time"] for o in result["orders"] if o["side"] == "BUY" and not o["reduce_only"]
        }
        sells = {
            o["time"] for o in result["orders"] if o["side"] == "SELL" and not o["reduce_only"]
        }
        self.assertTrue(sells)
        self.assertFalse(buys_on_sell_bars & sells)  # never both entries on one bar


if __name__ == "__main__":
    unittest.main()
