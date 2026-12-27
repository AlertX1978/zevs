"""
Patch 2.4b "Conditions & state blocks", backtester image part.

Two golden strategies built from the new blocks are run through the real BacktestEngine and replayed
against an oracle: the signals are computed bar by bar from plain Python definitions of each block
(written here from the documented semantics, sharing no code with the generator; the indicators they
read are the raw Nautilus ones) and the position logic is re-implemented as in 2.1/2.2. The trade
lists must match exactly. The digests are recorded in `cond_*.expected.json`.

* `cond_range_trend`   rising / falling / between / outside / changed %
* `cond_state_machine` latch / bars since / counter / true for N / once per day / once per bar
"""

from __future__ import annotations

import json
import os
import unittest

from nautilus_trader import indicators as nt

from platform_worker import fixtures
from platform_worker.tests import test_golden_backtests as tg

GOLDENS = ("cond_range_trend", "cond_state_machine")
NS_PER_DAY = 86_400_000_000_000


# ---- the block definitions, straight from the documentation ------------------------------------
def and_(a: list, b: list) -> list:
    return [None if x is None or y is None else (x and y) for x, y in zip(a, b, strict=True)]


def or_(a: list, b: list) -> list:
    return [None if x is None or y is None else (x or y) for x, y in zip(a, b, strict=True)]


def between(xs: list, low: float, high: float) -> list:
    return [None if x is None else low <= x <= high for x in xs]


def outside(xs: list, low: float, high: float) -> list:
    return [None if x is None else (x < low or x > high) for x in xs]


def steps(xs: list, k: int, rising: bool) -> list:
    out: list = []
    for t in range(len(xs)):
        window = xs[t - k : t + 1] if t >= k else None
        if window is None or None in window:
            out.append(None)
        elif rising:
            out.append(all(window[i + 1] > window[i] for i in range(k)))
        else:
            out.append(all(window[i + 1] < window[i] for i in range(k)))
    return out


def changed(xs: list, k: int, pct: float, direction: str) -> list:
    out: list = []
    for t in range(len(xs)):
        if t < k or xs[t] is None or xs[t - k] is None or xs[t - k] == 0:
            out.append(None)
            continue
        change = (xs[t] - xs[t - k]) * 100.0 / abs(xs[t - k])
        out.append(
            {"up": change >= pct, "down": change <= -pct, "either": abs(change) >= pct}[direction]
        )
    return out


def true_for(xs: list, k: int) -> list:
    out: list = []
    for t in range(len(xs)):
        window = xs[t - k + 1 : t + 1] if t >= k - 1 else None
        out.append(None if window is None or None in window else all(window))
    return out


def latch(sets: list, resets: list) -> list:
    state, out = False, []
    for s, r in zip(sets, resets, strict=True):
        if r is True:  # D7: a Reset with no value keeps the state
            state = False
        elif s:
            state = True
        out.append(state)
    return out


def bars_since(xs: list) -> list:
    last, out = None, []
    for t, x in enumerate(xs):
        if x is True:
            last = t
        out.append(None if last is None or x is None else float(t - last))
    return out


def counter(events: list) -> list:
    total, out = 0, []
    for ev in events:
        if ev is True:
            total += 1
        out.append(float(total))
    return out


def once_per_day(xs: list, ts: list[int]) -> list:
    seen: set[int] = set()
    out = []
    for x, t in zip(xs, ts, strict=True):
        day = (t - 1) // NS_PER_DAY
        first = x is True and day not in seen
        if x is True:
            seen.add(day)
        out.append(first)
    return out


def lt(xs: list, level: float) -> list:
    return [None if x is None else x < level for x in xs]


def gt(xs: list, level: float) -> list:
    return [None if x is None else x > level for x in xs]


class TestConditionGoldens(unittest.TestCase):
    def setUp(self) -> None:
        from platform_worker.results import iso

        self.iso = iso
        self.instrument = fixtures.make_instrument()
        self.bars = fixtures.make_bars(self.instrument, tg.BAR_COUNT)
        self.oracle = tg.Oracle(self.bars)
        self.close = [b[4] for b in self.oracle.bars]
        self.ts = [b[0] for b in self.oracle.bars]

    def rsi(self, period: int) -> tuple[list, int]:
        ind = nt.RelativeStrengthIndex(period)
        out, first = [], None
        for i, c in enumerate(self.close):
            ind.update_raw(c)
            if first is None and ind.initialized:
                first = i
            out.append(float(ind.value) if ind.initialized else None)
        assert first is not None
        return out, first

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
        self.assertEqual(actual, expected, name)
        index = {self.iso(b[0]): i for i, b in enumerate(self.oracle.bars)}
        first_order = min(index[o["time"]] for o in result["orders"])
        self.assertGreaterEqual(first_order, warm, (name, first_order, warm))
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

    def test_range_and_trend_blocks(self) -> None:
        # buy: EMA(10) rising for 3 bars while RSI(14) is between 42 and 75 (inclusive)
        # sell: (EMA(10) falling for 3 bars while RSI is outside 35..58) or close fell >= 0.25 % over 6 bars
        ema = self.oracle.ema(10)
        rsi, rsi_first = self.rsi(14)
        buy = and_(steps(ema, 3, True), between(rsi, 42, 75))
        sell = or_(
            and_(steps(ema, 3, False), outside(rsi, 35, 58)),
            changed(self.close, 6, 0.25, "down"),
        )
        result = self.check("cond_range_trend", buy, sell, warm=max(rsi_first, 9))
        trades = result["trades"]
        self.assertGreater(len(trades), 5)
        self.assertGreater(sum(1 for v in buy if v is True), 20)
        self.assertGreater(sum(1 for v in sell if v is True), 20)
        # plausibility: every long entry had the RSI inside its band and EMA(10) rising
        index = {self.iso(b[0]): i for i, b in enumerate(self.oracle.bars)}
        for t in trades:
            i = index[t["entry_time"]]
            if t["side"] == "LONG":
                self.assertTrue(
                    42 <= rsi[i] <= 75 and ema[i] > ema[i - 1] > ema[i - 2] > ema[i - 3]
                )

    def test_state_blocks(self) -> None:
        # latch: set on EMA(8) crossing above EMA(21), reset on the cross below
        # buy: latch held for 2 bars, within 3 bars of the cross, and at least the 2nd cross
        # sell: the first cross below of each UTC day (once per day, then once per bar)
        fast, slow = self.oracle.ema(8), self.oracle.ema(21)
        up, dn = self.oracle.crosses(fast, slow), self.oracle.crosses(slow, fast)
        lat = latch(up, dn)
        early = lt(bars_since(up), 3)
        seen = gt(counter(up), 1.5)
        buy = and_(and_(true_for(lat, 2), early), seen)
        sell = once_per_day(dn, self.ts)  # once per bar after that is the identity
        self.assertEqual(sum(1 for v in sell if v), 3)  # one per UTC day (the fixture spans 3)
        result = self.check("cond_state_machine", buy, sell, warm=20)
        self.assertGreaterEqual(len(result["trades"]), 3)

    def test_the_fixture_crosses_utc_midnight(self) -> None:
        days = {(t - 1) // NS_PER_DAY for t in self.ts}
        self.assertGreaterEqual(len(days), 2)


if __name__ == "__main__":
    unittest.main()
