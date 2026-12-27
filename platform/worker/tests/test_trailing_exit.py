"""
Patch 2.3: the Armed Trailing Exit risk block, through the real BacktestEngine.

* Golden backtests: every arming trigger, long and short, tightening, ATR distance, re-arming after
  re-entry, a fixed stop loss / take profit on the same bars, a partial exit and a flatten while
  armed. Each is checked order by order against `TrailOracle`, a plain-Python re-implementation of
  the entry/exit rules that shares no code with the generated strategy.
* The exact trail-level series on small hand-calculated fixtures (long, short, tightening).
* Properties: the level never moves against the position, the extreme only improves, ATR noise
  cannot loosen the trail.
* Exit mechanics: the exit-in-progress memory with a partial exit, the order-notional cap, dry run.
"""

from __future__ import annotations

import json
import os
import random
import unittest
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from platform_worker import fixtures, runner
from platform_worker.results import iso
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import BAR_COUNT, BAR_EXITS, GOLDEN, Oracle, digest, run_golden

# ---- the oracle ----------------------------------------------------------------------------------


class TrailOracle(Oracle):
    """
    Predicts every order of the Patch 2.3 golden graphs from the fixture bars with plain floats.

    Bar rules (all prices are bar values, every fill is at the bar close):
    * exits are decided in this order: trailing level / fixed stop loss / take profit, then the
      signals; an exit bar takes no other action; `wait` mirrors the 2-bar block after a full close
    * the trail arms on a bar CLOSE and follows from the next bar; the best price takes the bar's
      high (long) / low (short) BEFORE the bar's low (long) / high (short) is tested
    * the level only moves in the favourable direction; tightening narrows the distance by the
      peak profit; a partial exit fires once and disarms the trail for that position
    """

    def atr(self, period: int) -> list[float | None]:
        # Nautilus' AverageTrueRange: the true range is smoothed with Wilder's average, seeded
        # with the plain mean of the first `period` ranges (ready after `period` bars)
        out: list[float | None] = []
        trs: list[float] = []
        prev = None
        value = 0.0
        for _ts, _o, high, low, close in self.bars:
            tr = high - low if prev is None else max(high - low, abs(high - prev), abs(low - prev))
            prev = close
            trs.append(tr)
            if len(trs) < period:
                out.append(None)
            elif len(trs) == period:
                value = sum(trs) / period
                out.append(value)
            else:
                value = value + (tr - value) / period
                out.append(value)
        return out

    def run(
        self,
        *,
        buy: list | None = None,
        sell: list | None = None,
        mode: str,  # flip | long | short | enter_long | enter_short
        qty: str,
        warm: int,
        sl: float | None = None,
        tp: float | None = None,
        trail: dict[str, Any] | None = None,
        flatten_at: int | None = None,
        rest: bool = False,
    ) -> dict[str, Any]:
        bars = self.bars
        n = len(bars)
        buy = buy or [None] * n
        sell = sell or [None] * n
        q = Decimal(qty)
        inc = Decimal("0.001")
        orders: list[tuple] = []
        events: list[tuple] = []
        series: list[tuple] = []
        st = {
            "pos": Decimal(0),
            "entry": 0.0,
            "opened": -1,
            "wait": 0,
            "pending": None,
            "armed": False,
            "spent": False,
            "ext": None,
            "lvl": None,
            "key": None,
            "psb": None,
        }
        tr = trail

        def fill(
            i: int, sign: int, amount: Decimal, reduce: bool, price: float | None = None
        ) -> None:
            px = bars[i][4] if price is None else price  # the bar close unless a level fill
            orders.append(
                (iso(bars[i][0]), "BUY" if sign > 0 else "SELL", float(amount), px, reduce)
            )
            st["pos"] += sign * amount

        def reset() -> None:
            st.update(armed=False, spent=False, ext=None, lvl=None, key=None, psb=None)

        def distance(i: int, extreme: float, side: int, entry: float) -> float | None:
            value = tr["value"]
            peak = side * (extreme - entry) / entry * 100.0
            for at, to in tr.get("tiers", ()):
                if at > 0 and to > 0 and peak >= at and to < value:
                    value = to
            if tr["dist"] == "profit_steps":  # Patch 2.3b: count the full steps by walking them
                start, first, width, delta, lo, hi = tr["steps"]
                # the profit is the best since ENTRY (also before arming), not since arming
                top = extreme
                if st["psb"] is not None and side * (st["psb"] - extreme) > 0:
                    top = st["psb"]
                peak = side * (top - entry) / entry * 100.0
                count = 0
                while peak >= start + (count + 1) * width - 1e-9:
                    count += 1
                value = first + count * delta if peak >= start else first
                d = extreme * min(max(value, lo), hi) / 100.0
            elif tr["dist"] == "percent":
                d = extreme * value / 100.0
            elif tr["dist"] == "absolute":
                d = value
            else:
                a = tr["atr"][i]
                if a is None:
                    return None
                d = value * a
            return d if d > 0 else None

        def arm_ok(i: int, side: int, entry: float, close: float) -> bool:
            kind = tr["arm"]
            if kind == "profit":
                return side * (close - entry) / entry * 100.0 >= tr["arm_pct"]
            if kind == "level":
                level = tr["arm_level"](entry)
                return level is not None and level > 0 and side * (close - level) >= 0
            if kind == "signal":
                return tr["signal"][i] is True
            return tr["arm_values"][i] is not None and tr["arm_values"][i] != 0.0

        def trail_step(i: int, side: int, entry: float, high: float, low: float, close: float):
            key = (st["opened"], side)
            if key != st["key"]:
                reset()
                st["key"] = key
            seen = high if side > 0 else low
            if st["psb"] is None or side * (seen - st["psb"]) > 0:
                st["psb"] = seen
            if st["spent"]:
                return None
            if not st["armed"]:
                if arm_ok(i, side, entry, close):
                    d = distance(i, close, side, entry)
                    if d is not None:
                        st.update(armed=True, ext=close, lvl=close - side * d)
                return None
            best = high if side > 0 else low
            if side * (best - st["ext"]) > 0:
                st["ext"] = best
            d = distance(i, st["ext"], side, entry)
            if d is not None:
                cand = st["ext"] - side * d
                if side * (cand - st["lvl"]) > 0:
                    st["lvl"] = cand
            worst = low if side > 0 else high
            return st["lvl"] if side * (worst - st["lvl"]) <= 0 else None

        tick = Decimal("0.1")

        def grid(x: float, side: int) -> float:
            # a level on the price grid: a long rounds up, a short down
            exact = Decimal(repr(x))
            steps = exact // tick
            if side > 0 and steps * tick < exact:
                steps += 1
            return float(steps * tick)

        def resting(i: int) -> str:
            # Patch 2.7: the reduce-only level orders resting from the end of the previous bar are
            # triggered by this bar's open-high-low path (the engine visits the high before the low):
            # a stop fills at its level, or at the open when the bar gaps through it. Returns "",
            # "partial" (a partial trailing exit filled) or "closed".
            _ts, o, high, low, _c = bars[i]
            side = 1 if st["pos"] > 0 else -1
            entry = st["entry"]
            book: list[list] = []  # [kind, trigger, is_stop, quantity]
            if sl is not None:
                book.append(
                    [
                        "stop loss",
                        grid(entry * (1.0 - side * sl / 100.0), side),
                        True,
                        abs(st["pos"]),
                    ]
                )
            if tp is not None:
                book.append(
                    [
                        "take profit",
                        grid(entry * (1.0 + side * tp / 100.0), side),
                        False,
                        abs(st["pos"]),
                    ]
                )
            same_position = st["key"] == (
                st["opened"],
                side,
            )  # not the trail of a reversed position
            if tr and same_position and st["armed"] and not st["spent"] and st["lvl"] is not None:
                qty_t = abs(st["pos"])
                pct = tr.get("exit_pct", 100.0)
                if pct < 100.0:
                    part = (qty_t * Decimal(repr(pct)) / 100 // inc) * inc
                    if part >= inc and qty_t - part >= inc:
                        qty_t = part
                book.append(["trailing stop", grid(st["lvl"], side), True, qty_t])
            outcome = ""
            for k, px in enumerate((o, high, low)):  # the open is a market tick: gaps fill at it
                # a long's stop is below the price and its target above (a short: the other way)
                due = [b for b in book if (px <= b[1] if b[2] == (side > 0) else px >= b[1])]
                due.sort(key=lambda b: -side * b[1] if b[2] else 0)  # the closer stop first
                for b in due:
                    amount = min(b[3], abs(st["pos"]))
                    fill(i, -side, amount, True, px if k == 0 else b[1])
                    events.append((i, b[0], "level"))
                    book.remove(b)
                    if b[0] == "trailing stop" and abs(st["pos"]) > 0:
                        st["spent"] = True
                    if st["pos"] == 0:
                        return "closed"
                    outcome = "partial"
            return outcome

        def close_all(i: int, reason: str) -> None:
            sign = -1 if st["pos"] > 0 else 1
            fill(i, sign, abs(st["pos"]), True)
            st["wait"] = 2
            events.append((i, reason, "all"))

        def process(i: int) -> None:
            ts, _o, high, low, close = bars[i]
            level_bar = False
            if rest and st["pos"] != 0:
                outcome = resting(i)
                if outcome == "closed":
                    reset()  # an exit bar takes no other action
                    return
                level_bar = outcome == "partial"
            if st["wait"] > 0:
                st["wait"] -= 1
            if flatten_at is not None and i >= flatten_at:
                if st["pos"] != 0 and st["wait"] == 0:
                    close_all(i, "flatten")
                return
            if st["pending"] is not None:  # a full close that had to wait for `wait`
                if st["pos"] == 0:
                    st["pending"] = None
                elif st["wait"] == 0:
                    close_all(i, st["pending"])
                    st["pending"] = None
                    return
                else:
                    return
            pos = st["pos"]
            if pos == 0:
                reset()
            else:
                side = 1 if pos > 0 else -1
                entry = st["entry"]
                sl_level = None if sl is None else entry * (1.0 - side * sl / 100.0)
                tp_level = None if tp is None else entry * (1.0 + side * tp / 100.0)
                sl_hit = sl_level is not None and (
                    low <= sl_level if side > 0 else high >= sl_level
                )
                tp_hit = tp_level is not None and (
                    high >= tp_level if side > 0 else low <= tp_level
                )
                level = trail_step(i, side, entry, high, low, close) if tr else None
                reason = None
                if level is not None:
                    closer = sl_hit and (sl_level >= level if side > 0 else sl_level <= level)
                    reason = "stop loss" if closer else "trailing stop"
                    if sl_hit:  # both were hit on this bar: the one closer to the price wins
                        events.append((i, "both: " + reason, "-"))
                elif sl_hit:
                    reason = "stop loss"
                elif tp_hit:
                    reason = "take profit"
                if reason is not None:
                    keep = None
                    pct = tr.get("exit_pct", 100.0) if tr else 100.0
                    if reason == "trailing stop" and pct < 100.0 and not sl_hit and not tp_hit:
                        part = (abs(pos) * Decimal(repr(pct)) / 100 // inc) * inc
                        if part >= inc and abs(pos) - part >= inc:
                            keep = abs(pos) - part
                    if keep is not None:  # the chunked path: no 2-bar block
                        st["spent"] = True
                        fill(i, -side, abs(pos) - keep, True)
                        events.append((i, reason, "partial"))
                    elif st["wait"] > 0:
                        st["pending"] = reason
                    else:
                        close_all(i, reason)
                    return
            if level_bar or i < warm:
                return
            pos = st["pos"]
            if mode in ("long", "short"):  # close_position on the opposite signal first
                closing = sell[i] if mode == "long" else buy[i]
                if closing is True and pos != 0:
                    if st["wait"] > 0:
                        st["pending"] = "close_position signal"
                    else:
                        close_all(i, "close_position signal")
                    return
            wants = []
            if mode in ("flip", "long"):
                wants.append((1, buy[i]))
            if mode in ("flip", "short"):
                wants.append((-1, sell[i]))
            for want, signal in wants:
                pos = st["pos"]
                side = 0 if pos == 0 else (1 if pos > 0 else -1)
                if signal is True and side != want:
                    if side and st["wait"] > 0:
                        continue
                    if side:
                        close_all(i, "reverse")
                    fill(i, want, q, False)
                    st.update(entry=close, opened=i)

        for i in range(n):
            process(i)
            series.append((st["armed"], st["ext"], st["lvl"]))
        if st["pos"] != 0:  # the backtest closes what is still open when the strategy stops
            fill(n - 1, -1 if st["pos"] > 0 else 1, abs(st["pos"]), True)
            events.append((n - 1, "stop", "all"))
        return {"orders": orders, "events": events, "series": series, "end": st["pos"]}


def actual_orders(result: dict) -> list[tuple]:
    return [
        (o["time"], o["side"], o["filled_qty"], o["avg_price"], o["reduce_only"])
        for o in sorted(result["orders"], key=lambda o: (o["time"], int(o["id"].rsplit("-", 1)[1])))
        if o["status"] == "FILLED"
    ]


def bar_ohlc(bars: list) -> list[tuple]:
    return [
        (int(b.ts_event), float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars
    ]


class GoldenCase(unittest.TestCase):
    """
    Shared set-up: fixture bars, the oracle and the comparison of the strategy with it.
    """

    def setUp(self) -> None:
        self.instrument = fixtures.make_instrument()
        self.bars = fixtures.make_bars(self.instrument, BAR_COUNT)
        self.oracle = TrailOracle(self.bars)
        fast, slow = self.oracle.ema(8), self.oracle.ema(21)
        self.up = self.oracle.crosses(fast, slow)
        self.dn = self.oracle.crosses(slow, fast)

    def check(self, name: str, oracle_run: dict, *, minimum: int = 8, **kw: Any) -> dict:
        kw.setdefault(
            "options", dict(BAR_EXITS)
        )  # the Patch 2.3 bar rules (level orders: test_level_exits)
        result = run_golden(name, **kw)
        self.assertEqual(result["status"], "completed", result.get("error"))
        got, want = actual_orders(result), oracle_run["orders"]
        want = [(t, s, q, round(p, 2), r) for t, s, q, p, r in want]
        self.assertGreaterEqual(len(want), minimum)
        self.assertEqual(got, want)
        return result

    def reasons(self, oracle_run: dict) -> dict[str, int]:
        out: dict[str, int] = {}
        for _i, reason, _kind in oracle_run["events"]:
            out[reason] = out.get(reason, 0) + 1
        return out


class TestTrailGoldens(GoldenCase):
    def test_profit_trigger_percent_distance_longs_and_shorts_with_rearming(self) -> None:
        run = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            trail={"arm": "profit", "arm_pct": 0.25, "dist": "percent", "value": 0.15},
        )
        result = self.check("trail_profit", run, minimum=40)
        reasons = self.reasons(run)
        # the trail really exits trades (not only the reversing signals), on both sides
        self.assertGreater(reasons["trailing stop"], 8, reasons)
        self.assertGreater(reasons.get("reverse", 0), 3, reasons)
        sides = {
            "LONG": 0,
            "SHORT": 0,
        }
        for t in result["trades"]:
            sides[t["side"]] += 1
        self.assertGreater(min(sides.values()), 5, sides)
        # re-arming: several positions in a row were armed and exited by the trail
        self.assertGreater(sum(1 for e in run["events"] if e[1] == "trailing stop"), 8)

    def test_price_level_trigger_from_a_variable_longs(self) -> None:
        run = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="long",
            qty="0.01",
            warm=20,
            trail={
                "arm": "level",
                "arm_level": lambda entry: entry * 1.002,
                "dist": "absolute",
                "value": 90.0,
            },
        )
        result = self.check("trail_level", run, minimum=8)
        self.assertGreater(self.reasons(run)["trailing stop"], 3)
        self.assertTrue(all(t["side"] == "LONG" for t in result["trades"]))

    def test_condition_trigger_shorts(self) -> None:
        signal = [
            ((o - c) / o * 100 > 0.08) for (_ts, o, _h, _l, c) in self.oracle.bars
        ]  # the Calculus signal wired to the block
        run = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="short",
            qty="0.01",
            warm=20,
            trail={"arm": "signal", "signal": signal, "dist": "percent", "value": 0.2},
        )
        result = self.check("trail_condition", run, minimum=8)
        self.assertGreater(self.reasons(run)["trailing stop"], 3)
        self.assertTrue(all(t["side"] == "SHORT" for t in result["trades"]))

    def test_variable_trigger_and_input_distance(self) -> None:
        # arm while max(0, |close - open| - 20) is not 0; distance = the input variable $dist
        values = [max(0.0, abs(c - o) - 20) for (_ts, o, _h, _l, c) in self.oracle.bars]

        def expected(dist: float) -> dict:
            return self.oracle.run(
                buy=self.up,
                sell=self.dn,
                mode="flip",
                qty="0.01",
                warm=20,
                trail={"arm": "values", "arm_values": values, "dist": "percent", "value": dist},
            )

        run = expected(0.2)  # the input's default
        result = self.check("trail_variable", run, minimum=20)
        self.assertGreater(self.reasons(run)["trailing stop"], 5)
        wide = self.check(
            "trail_variable",
            expected(0.6),
            minimum=20,
            inputs={"dist": 0.6},
            code_origin="compiled",
        )
        self.assertNotEqual(actual_orders(result), actual_orders(wide))

    def test_tightening(self) -> None:
        trail = {
            "arm": "profit",
            "arm_pct": 0.2,
            "dist": "percent",
            "value": 0.3,
            "tiers": [(0.5, 0.2), (1.0, 0.1)],
        }
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.01", warm=20, trail=trail
        )
        self.check("trail_tighten", run, minimum=20)
        # the tiers matter: the same graph without them exits differently
        plain = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            trail={**trail, "tiers": []},
        )
        self.assertNotEqual(run["orders"], plain["orders"])
        # the 2nd step (+1.0 %) was reached on at least one position
        peaks = 0
        for armed, ext, lvl in run["series"]:
            if armed and lvl is not None and ext is not None and (ext - lvl) / ext * 100 < 0.15:
                peaks += 1
        self.assertGreater(peaks, 0)

    PROFIT_STEPS = {
        "arm": "profit",
        "arm_pct": 0.1,
        "dist": "profit_steps",
        "value": 0.05,
        "steps": (0.05, 0.05, 0.03, 0.05, 0.01, 0.6),  # start, first, width, delta, min, max
    }

    def test_profit_steps_distance_widens_with_the_best_profit(self) -> None:
        # Patch 2.3b: 0.05 % from 0.05 % profit, +0.05 % for every +0.03 %, up to 0.6 %; this one is
        # sensitive to the profit being the best since ENTRY (not since arming)
        run = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            trail=self.PROFIT_STEPS,
        )
        self.check("trail_profit_steps", run, minimum=20)
        self.assertGreater(self.reasons(run)["trailing stop"], 3)
        # the steps matter: a fixed 0.15 % distance exits differently
        fixed = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            trail={"arm": "profit", "arm_pct": 0.2, "dist": "percent", "value": 0.15},
        )
        self.assertNotEqual(run["orders"], fixed["orders"])
        # the distance really widened on some position (more than the 0.15 % start) ...
        widest = max(
            (ext - lvl) / ext * 100
            for armed, ext, lvl in run["series"]
            if armed and lvl is not None and ext is not None
        )
        self.assertGreater(widest, 0.2)

    def test_profit_steps_golden_expectation(self) -> None:
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        result = run_golden("trail_profit_steps")
        self.assertEqual(result["status"], "completed", result.get("error"))
        actual = digest(result)
        path = GOLDEN / "trail_profit_steps.expected.json"
        if update:
            path.write_text(json.dumps(actual, indent=1) + "\n")
        self.assertTrue(path.exists(), f"missing {path}")
        self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))
        self.assertGreater(result["summary"]["trades"], 5)

    def test_atr_distance(self) -> None:
        atr = self.oracle.atr(14)
        run = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            trail={"arm": "profit", "arm_pct": 0.2, "dist": "atr", "value": 2.0, "atr": atr},
        )
        self.check("trail_atr", run, minimum=20)
        self.assertGreater(self.reasons(run)["trailing stop"], 5)

    def test_the_oracles_atr_is_the_nautilus_atr(self) -> None:
        from nautilus_trader.indicators import AverageTrueRange

        ind = AverageTrueRange(14)
        mine = self.oracle.atr(14)
        for i, (_ts, _o, high, low, close) in enumerate(self.oracle.bars):
            ind.update_raw(high, low, close)
            if mine[i] is None:
                self.assertFalse(ind.initialized, i)
            else:
                self.assertTrue(ind.initialized, i)
                self.assertAlmostEqual(float(ind.value), mine[i], places=6, msg=str(i))

    def test_fixed_stop_loss_and_take_profit_next_to_the_trail(self) -> None:
        trail = {"arm": "profit", "arm_pct": 0.1, "dist": "percent", "value": 0.2}
        run = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            sl=0.12,
            tp=0.6,
            trail=trail,
        )
        self.check("trail_with_stops", run, minimum=20)
        reasons = self.reasons(run)
        # all three exit kinds happen (the bars are smooth, so the "both hit on one bar" rule is
        # checked on hand-made bars in test_trailing_rules)
        self.assertGreater(reasons["trailing stop"], 3, reasons)
        self.assertGreater(reasons["stop loss"], 0, reasons)
        self.assertGreater(reasons["take profit"], 3, reasons)
        # without the trail the same graph trades differently
        without = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.01", warm=20, sl=0.12, tp=0.6
        )
        self.assertNotEqual(run["orders"], without["orders"])

    def test_partial_exit_closes_a_share_once_per_position(self) -> None:
        trail = {
            "arm": "profit",
            "arm_pct": 0.2,
            "dist": "percent",
            "value": 0.15,
            "exit_pct": 40.0,
        }
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.03", warm=20, sl=1.0, trail=trail
        )
        result = self.check("trail_partial", run, minimum=20)
        partials = [e for e in run["events"] if e[2] == "partial"]
        self.assertGreater(len(partials), 5)
        # exactly 0.012 (40 % of 0.03) is closed at the trail, and each position only once
        by_bar = {e[0]: True for e in partials}
        sizes = {
            o[2]
            for o in actual_orders(result)
            if o[4] and any(iso(self.oracle.bars[i][0]) == o[0] for i in by_bar)
        }
        self.assertIn(0.012, sizes)
        self.assertIn(0.018, {o[2] for o in actual_orders(result) if o[4]})  # the remainder, later

    def test_flatten_while_armed(self) -> None:
        # find a bar where the baseline holds an ARMED trail, then switch to flatten-only there
        base = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            trail={"arm": "profit", "arm_pct": 0.25, "dist": "percent", "value": 0.15},
        )
        k = next(
            i
            for i in range(30, len(base["series"]) - 5)
            if base["series"][i][0] and base["series"][i + 1][0]
        )
        switch = k + 1
        flat = self.oracle.run(
            buy=self.up,
            sell=self.dn,
            mode="flip",
            qty="0.01",
            warm=20,
            trail={"arm": "profit", "arm_pct": 0.25, "dist": "percent", "value": 0.15},
            flatten_at=switch,
        )
        code = (GOLDEN / "trail_profit.py").read_text() + MID_RUN_FLATTEN.replace(
            "FLATTEN_AT", str(switch)
        )
        job = {
            "job_id": "trail-flatten",
            "code": code,
            "instrument_id": str(self.instrument.id),
            "bar_type": str(self.bars[0].bar_type),
            "starting_balance": 10000,
            "options": dict(BAR_EXITS),
        }
        result = runner.execute(job, lambda p, f: None, instrument=self.instrument, bars=self.bars)
        self.assertEqual(result["status"], "completed", result.get("error"))
        self.assertEqual(
            actual_orders(result), [(t, s, q, round(p, 2), r) for t, s, q, p, r in flat["orders"]]
        )
        cut = iso(int(self.bars[switch].ts_event))
        late = [o for o in actual_orders(result) if o[0] > cut]
        self.assertTrue(all(o[4] for o in late), late[:3])  # nothing but exits after the switch
        self.assertIsNone(result["summary"]["open_position"])
        # the baseline was still holding an armed trail when the switch came
        self.assertTrue(base["series"][switch][0] or base["series"][k][0])

    def test_goldens_are_deterministic(self) -> None:
        for name in ("trail_profit", "trail_atr", "trail_partial"):
            a, b = run_golden(name), run_golden(name)
            self.assertEqual(actual_orders(a), actual_orders(b))
            self.assertEqual(a["equity"], b["equity"])


MID_RUN_FLATTEN = """

class _MidRun(GraphStrategy):
    def on_bar(self, bar):
        if self._bar_count == FLATTEN_AT:
            self._flatten_only = True
        super().on_bar(bar)


def create_strategy(instrument_id, bar_type, options):
    allowed = (
        "max_order_notional",
        "max_position_qty",
        "enable_orders",
        "close_positions_on_stop",
        "level_exits",
    )
    kwargs = {k: options[k] for k in allowed if k in options}
    return _MidRun(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""

# ---- hand-calculated fixtures --------------------------------------------------------------------

RECORDER = """

class _Rec(GraphStrategy):
    def __init__(self, config):
        super().__init__(config)
        self.series = []
        self.calls = []

    def on_bar(self, bar):
        super().on_bar(bar)
        self.series.append(
            (self.trail_armed, self.trail_extreme, self.trail_level, self.trail_spent)
        )

    def _start_exit(self, reason, price, keep=None):
        self.calls.append((self._bar_count - 1, reason, None if keep is None else float(keep)))
        super()._start_exit(reason, price, keep)


def create_strategy(instrument_id, bar_type, options):
    allowed = (
        "max_order_notional",
        "max_position_qty",
        "enable_orders",
        "close_positions_on_stop",
        "level_exits",
    )
    kwargs = {k: options[k] for k in allowed if k in options}
    return _Rec(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""


def hand_bars(instrument: Any, rows: list[tuple[float, float, float, float]]) -> list:
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str(f"{instrument.id}-1-MINUTE-LAST-EXTERNAL")
    out = []
    for k, (o, h, low, c) in enumerate(rows):
        ts = fixtures.T0_NS + (k + 1) * fixtures.BAR_NS
        out.append(
            Bar(
                bar_type,
                Price(o, 2),
                Price(h, 2),
                Price(low, 2),
                Price(c, 2),
                Quantity(10, instrument.size_precision),
                ts,
                ts,
            )
        )
    return out


def run_fixture(name: str, rows: list, *, extra: str = RECORDER, options: dict | None = None):
    """
    Run a golden fixture graph over hand-made bars. Returns (result, strategy) where the strategy
    recorded the per-bar trail state (`series`) and every exit request (`calls`).
    """
    import time

    instrument = fixtures.make_instrument()
    bars = hand_bars(instrument, rows)
    code = (GOLDEN / f"{name}.py").read_text() + extra
    job = {
        "job_id": f"fixture-{name}",
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": {**BAR_EXITS, **(options or {})},
    }
    module = load_strategy_module(code)
    engine = runner.build_engine(instrument, bars, job)
    try:
        opts = {"close_positions_on_stop": True, **BAR_EXITS, **(options or {})}
        strategy = module.create_strategy(str(instrument.id), job["bar_type"], opts)
        engine.add_strategy(strategy)
        engine.run()
        result = runner.collect_result(engine, instrument, bars, job, time.time(), strategy)
    finally:
        engine.dispose()
    return result, strategy


def orders_of(result: dict) -> list[tuple]:
    return [(o[1], o[2], o[3], o[4]) for o in actual_orders(result)]  # side, qty, price, reduce


F, T = False, True
N = None

LONG_ROWS = [
    (100, 100.5, 99.5, 100.0),
    (100, 101.0, 99.8, 101.0),
    (101, 103.0, 100.5, 102.5),
    (102.5, 104.0, 101.0, 103.5),
    (103.5, 105.0, 102.5, 104.5),
    (104.5, 104.8, 103.0, 103.2),
    (103.2, 103.5, 101.0, 101.2),
    (101.2, 101.6, 100.8, 101.0),
    (101.0, 101.5, 100.6, 101.2),
    (101.2, 104.5, 101.0, 104.2),
    (104.2, 106.0, 103.9, 105.0),
    (105.0, 105.5, 104.0, 104.4),
    (104.4, 104.6, 102.0, 102.5),
    (102.5, 102.8, 102.2, 102.6),
]
# (armed, best price, level) after each bar, calculated by hand: arm at +2 % on the close, trail 3 %
LONG_SERIES = [
    (F, N, N),
    (F, N, N),
    (T, 102.5, 99.425),  # armed on the close of bar 2 (102.5 is +2.5 %); level 102.5 - 3.075
    (T, 104.0, 100.88),  # 104.0 - 3.12
    (T, 105.0, 101.85),  # 105.0 - 3.15
    (T, 105.0, 101.85),  # no new high: the level stays
    (T, 105.0, 101.85),  # low 101.0 <= 101.85: exit at the close 101.2
    (F, N, N),  # flat: reset, re-entered at 101.0
    (F, N, N),  # +0.2 %: not armed
    (T, 104.2, 101.074),  # 104.2 - 3.126
    (T, 106.0, 102.82),  # 106.0 - 3.18
    (T, 106.0, 102.82),
    (T, 106.0, 102.82),  # low 102.0 <= 102.82: exit at 102.5
    (F, N, N),
]

SHORT_ROWS = [
    (100, 100.5, 99.5, 100.0),
    (100, 100.2, 99.0, 99.0),
    (99, 99.5, 97.0, 97.5),
    (97.5, 98.8, 96.0, 96.5),
    (96.5, 97.2, 95.0, 95.5),
    (95.5, 96.5, 95.2, 96.0),
    (96.0, 98.3, 95.8, 98.2),
    (98.2, 98.4, 97.6, 98.0),
    (98.0, 98.3, 97.5, 97.9),
    (97.9, 98.0, 95.0, 95.8),
    (95.8, 95.9, 93.0, 93.5),
    (93.5, 94.5, 93.2, 94.0),
    (94.0, 96.2, 93.9, 96.0),
    (96.0, 96.3, 95.5, 95.9),
]
# a short trails ABOVE the lowest price; arm at +2 %, distance 3.0 price units
SHORT_SERIES = [
    (F, N, N),
    (F, N, N),
    (T, 97.5, 100.5),  # armed on the close (97.5 is +2.5 %): level 97.5 + 3
    (T, 96.0, 99.0),
    (T, 95.0, 98.0),
    (T, 95.0, 98.0),
    (T, 95.0, 98.0),  # high 98.3 >= 98.0: exit (buy to close) at 98.2
    (F, N, N),  # re-entered short at 98.0
    (F, N, N),
    (T, 95.8, 98.8),  # 98.0 -> 95.8 is +2.24 %
    (T, 93.0, 96.0),  # high 95.9 < 96.0: still in
    (T, 93.0, 96.0),
    (T, 93.0, 96.0),  # high 96.2 >= 96.0: exit at 96.0
    (F, N, N),
]

TIGHTEN_ROWS = [
    (100, 100.5, 99.5, 100.0),
    (100, 101.5, 99.9, 101.5),
    (101.5, 103.0, 101.2, 102.8),
    (105.0, 105.5, 104.9, 105.2),
    (105.2, 106.0, 105.0, 105.5),
    (105.5, 105.8, 104.8, 105.0),
    (105.0, 105.2, 104.8, 105.1),
]
# arm at +1 %, trail 2 %, narrowing to 1 % once the best price is +5 % above the entry
TIGHTEN_SERIES = [
    (F, N, N),
    (T, 101.5, 99.47),  # 101.5 - 2.03
    (T, 103.0, 100.94),  # peak +3 %: still 2 % -> 103 - 2.06
    (T, 105.5, 104.445),  # peak +5.5 %: 1 % -> 105.5 - 1.055 (the level jumps up)
    (T, 106.0, 104.94),  # 106 - 1.06
    (T, 106.0, 104.94),  # low 104.8 <= 104.94: exit at 105.0
    (F, N, N),
]

LEVEL_ROWS = [
    (100, 100.5, 99.5, 100.0),
    (100, 103.9, 100.0, 103.5),
    (103.5, 105.0, 102.5, 104.0),
    (105.0, 105.5, 104.6, 105.2),
    (105.2, 105.4, 104.4, 104.5),
    (104.5, 104.6, 104.3, 104.4),
]
# arm when the close reaches 104.0 (bar 2: its low 102.5 is below the level 103.0 the trail gets,
# yet the bar does not exit: the trail starts on the NEXT bar), distance 1.0
LEVEL_SERIES = [
    (F, N, N),
    (F, N, N),
    (T, 104.0, 103.0),
    (T, 105.5, 104.5),
    (T, 105.5, 104.5),  # low 104.4 <= 104.5: exit at the close 104.5
    (F, N, N),
]

STOPS_A_ROWS = [
    (100, 100.5, 99.5, 100.0),
    (100, 102.2, 100.0, 102.0),
    (102.0, 106.0, 97.0, 101.0),  # TP 105, SL 98 and the trail all touched: the trail is closest
    (101.0, 101.5, 100.5, 101.2),
    (101.2, 102.6, 101.2, 102.5),
    (102.5, 107.0, 101.0, 106.5),  # TP 106.26 and the trail (105.395) touched, SL (99.18) not
    (106.5, 106.8, 106.0, 106.3),
    (106.3, 112.0, 106.0, 107.0),  # only the TP: the close (+0.66 %) did not arm the trail
    (107.0, 107.4, 106.6, 107.0),
    (107.0, 107.2, 104.5, 105.0),  # only the SL (104.86)
    (105.0, 105.3, 104.9, 105.1),
]
STOPS_B_ROWS = [
    (100, 100.5, 99.5, 100.0),
    (100, 102.2, 100.0, 102.0),
    (102.0, 102.5, 96.0, 97.0),  # trail 5 % (97.375) and SL (98) both touched: the SL is closer
    (97.0, 97.5, 96.5, 97.2),
]
PARTIAL_ROWS = [
    (100, 100.5, 99.5, 100.0),
    (100, 101.6, 100.0, 101.5),
    (101.5, 102.5, 101.0, 102.2),  # the trail (101.475) is touched: 40 % are closed
    (102.2, 102.6, 101.9, 102.0),
    (102.0, 102.1, 100.0, 100.5),  # below the old trail level again: nothing happens
    (100.5, 100.7, 93.0, 94.0),  # the stop loss (95) closes the remaining 60 %
    (94.0, 94.5, 93.8, 94.2),
]


class TestTrailRules(unittest.TestCase):
    def assertSeries(self, got: list, want: list) -> None:
        self.assertEqual(len(got), len(want))
        for k, (g, w) in enumerate(zip(got, want, strict=True)):
            self.assertEqual(g[0], w[0], f"bar {k}: armed")
            for a, b, what in ((g[1], w[1], "best price"), (g[2], w[2], "level")):
                if b is None:
                    self.assertIsNone(a, f"bar {k}: {what}")
                else:
                    self.assertIsNotNone(a, f"bar {k}: {what}")
                    self.assertAlmostEqual(a, b, places=9, msg=f"bar {k}: {what}")

    def test_the_trail_level_series_of_a_long_matches_the_hand_calculation(self) -> None:
        result, strategy = run_fixture("trail_fix_long", LONG_ROWS)
        self.assertSeries(strategy.series, LONG_SERIES)
        self.assertEqual(
            orders_of(result),
            [
                ("BUY", 1.0, 100.0, False),
                ("SELL", 1.0, 101.2, True),  # the trail, bar 6
                ("BUY", 1.0, 101.0, False),
                ("SELL", 1.0, 102.5, True),  # the trail, bar 12
                ("BUY", 1.0, 102.6, False),  # entered on the last bar: not filled when the run ends
            ],
        )
        self.assertEqual(
            [c[:2] for c in strategy.calls], [(6, "trailing stop"), (12, "trailing stop")]
        )

    def test_the_trail_level_series_of_a_short_matches_the_hand_calculation(self) -> None:
        result, strategy = run_fixture("trail_fix_short", SHORT_ROWS)
        self.assertSeries(strategy.series, SHORT_SERIES)
        self.assertEqual(
            orders_of(result),
            [
                ("SELL", 1.0, 100.0, False),
                ("BUY", 1.0, 98.2, True),
                ("SELL", 1.0, 98.0, False),
                ("BUY", 1.0, 96.0, True),
                ("SELL", 1.0, 95.9, False),
            ],
        )
        self.assertEqual(
            [c[:2] for c in strategy.calls], [(6, "trailing stop"), (12, "trailing stop")]
        )

    def test_tightening_narrows_the_distance_and_the_level_jumps_up(self) -> None:
        result, strategy = run_fixture("trail_fix_tighten", TIGHTEN_ROWS)
        self.assertSeries(strategy.series, TIGHTEN_SERIES)
        self.assertEqual([c[:2] for c in strategy.calls], [(5, "trailing stop")])
        self.assertEqual(
            orders_of(result)[:2], [("BUY", 1.0, 100.0, False), ("SELL", 1.0, 105.0, True)]
        )

    def test_price_level_arming_is_judged_on_the_close_and_trails_from_the_next_bar(self) -> None:
        result, strategy = run_fixture("trail_fix_level", LEVEL_ROWS)
        self.assertSeries(strategy.series, LEVEL_SERIES)
        self.assertEqual([c[:2] for c in strategy.calls], [(4, "trailing stop")])
        self.assertEqual(orders_of(result)[1], ("SELL", 1.0, 104.5, True))

    def test_the_closer_exit_wins_when_several_trigger_on_one_bar(self) -> None:
        # A: bar 2 touches the take profit, the stop loss and the trail: the trail is closest
        # (and a hit stop makes it a full exit); bar 5 touches the take profit and the trail: a
        # stop-type exit wins; bar 7: only the take profit; bar 9: only the stop loss
        result, strategy = run_fixture("trail_fix_stops_a", STOPS_A_ROWS)
        self.assertEqual(
            strategy.calls,
            [
                (2, "trailing stop", None),
                (5, "trailing stop", None),
                (7, "take profit", None),
                (9, "stop loss", None),
            ],
        )
        self.assertTrue(all(o[1] == 1.0 for o in orders_of(result)))
        # B: a wide trail (97.375) is farther from the price than the stop loss (98): the SL wins
        result, strategy = run_fixture("trail_fix_stops_b", STOPS_B_ROWS)
        self.assertEqual(strategy.calls, [(2, "stop loss", None)])
        self.assertEqual(orders_of(result)[1], ("SELL", 1.0, 97.0, True))

    def test_a_take_profit_hit_on_the_same_bar_makes_a_partial_trail_a_full_exit(self) -> None:
        rows = [
            (100, 100.5, 99.5, 100.0),
            (100, 101.6, 100.0, 101.5),
            (101.5, 105.5, 100.5, 101.0),  # TP (105) and the 40 % trail (104.445) both touched
            (101.0, 101.5, 100.5, 101.2),
        ]
        result, strategy = run_fixture("trail_fix_partial_tp", rows)
        self.assertEqual(strategy.calls, [(2, "trailing stop", None)])
        self.assertEqual(
            orders_of(result)[:2], [("BUY", 1.0, 100.0, False), ("SELL", 1.0, 101.0, True)]
        )

    def test_a_partial_exit_closes_once_and_the_rest_is_left_to_the_stop_loss(self) -> None:
        result, strategy = run_fixture("trail_fix_partial", PARTIAL_ROWS)
        self.assertEqual(strategy.calls, [(2, "trailing stop", 0.6), (5, "stop loss", None)])
        self.assertEqual(
            orders_of(result),
            [
                ("BUY", 1.0, 100.0, False),
                ("SELL", 0.4, 102.2, True),  # 40 % at the trail
                ("SELL", 0.6, 94.0, True),  # the rest by the stop loss, not by the trail again
                ("BUY", 1.0, 94.2, False),
            ],
        )
        spent = [row[3] for row in strategy.series]
        self.assertEqual(spent, [False, False, True, True, True, True, False])  # reset when flat

    def test_a_partial_exit_with_chunks_is_remembered_until_the_share_is_closed(self) -> None:
        # one tiny reduce-only chunk per call (a price 20x higher makes the chunk 20x smaller):
        # the 0.4 share takes many chunks over several bars/alerts and is never abandoned,
        # exceeded or repeated
        slow = RECORDER.replace(
            "    def _start_exit(self, reason, price, keep=None):",
            "    def _close(self, reason, price, limit=1, keep=None):\n"
            "        return super()._close(\n"
            "            reason, price * 20, 1 if limit is not None else None, keep\n"
            "        )\n\n"
            "    def _start_exit(self, reason, price, keep=None):",
        )
        result, strategy = run_fixture(
            "trail_fix_partial", PARTIAL_ROWS, extra=slow, options={"max_order_notional": 500}
        )
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        self.assertEqual(len([c for c in strategy.calls if c[1] == "trailing stop"]), 1)
        next_bar = iso(fixtures.T0_NS + 4 * fixtures.BAR_NS)
        reduce = [o for o in actual_orders(result) if o[4] and o[0] < next_bar]
        self.assertAlmostEqual(sum(o[2] for o in reduce), 0.4, places=9)
        self.assertGreater(len(reduce), 1)  # really several chunks

    def test_dry_run_places_no_orders(self) -> None:
        result, strategy = run_fixture(
            "trail_fix_long", LONG_ROWS, options={"enable_orders": False}
        )
        self.assertEqual(result["summary"]["orders"], 0)
        self.assertEqual(strategy.series, [(F, N, N, F)] * len(LONG_ROWS))  # nothing to trail

    def test_notional_cap_exits_stay_under_the_cap(self) -> None:
        result, strategy = run_fixture(
            "trail_fix_long", LONG_ROWS, options={"max_order_notional": 500}
        )
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        self.assertEqual(len(strategy.calls), 2)
        for o in result["orders"]:
            self.assertLessEqual(o["qty"] * o["avg_price"], 500 + 1e-6, o)


# ---- the rule without an engine: restarts, properties --------------------------------------------


def fake_strategy(name: str) -> tuple[Any, Any]:
    """
    A compiled trailing strategy that is never started: `cache`, `log` and `strategy_id` are
    replaced, so `_check_stops` can be driven with plain numbers.
    """
    module = load_strategy_module((GOLDEN / f"{name}.py").read_text())
    box = SimpleNamespace(positions=[], exits=[], logs=[])

    class Probe(module.GraphStrategy):  # type: ignore[name-defined, misc]
        cache = SimpleNamespace(
            positions_open=lambda **_kw: box.positions,
            instrument=lambda _id: None,
        )
        log = SimpleNamespace(info=box.logs.append, warning=box.logs.append, error=box.logs.append)
        strategy_id = "S-1"

        def _start_exit(self, reason, price, keep=None):  # noqa: ANN001
            box.exits.append((reason, price, keep))

    strategy = Probe.__new__(Probe)
    module.GraphStrategy.__init__(
        strategy,
        module.GraphStrategyConfig(
            instrument_id="BTCUSDT-LINEAR.BYBIT",
            bar_type="BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
        ),
    )
    return strategy, box


def position(side: int, entry: float, opened: int = 1) -> Any:
    return SimpleNamespace(
        id="P-1",
        ts_opened=opened,
        signed_qty=float(side),
        quantity=SimpleNamespace(as_decimal=lambda: Decimal(1)),
        avg_px_open=entry,
    )


def feed(strategy: Any, high: float, low: float, close: float, *args: Any) -> None:
    strategy._check_stops(SimpleNamespace(high=high, low=low, close=close), *args)


class TestRestartAndProperties(unittest.TestCase):
    def test_adopting_a_position_logs_that_the_trail_starts_disarmed(self) -> None:
        module = load_strategy_module((GOLDEN / "trail_fix_level.py").read_text())
        logs: list[str] = []

        class Probe(module.GraphStrategy):  # type: ignore[name-defined, misc]
            cache = SimpleNamespace(
                instrument=lambda _id: object(),
                positions_open=lambda **_kw: self.positions,
            )
            log = SimpleNamespace(info=logs.append, warning=logs.append, error=logs.append)
            config = SimpleNamespace(request_warmup=False)

            def subscribe_bars(self, *_a: object, **_k: object) -> None:
                pass

            def request_bars(self, *_a: object, **_k: object) -> None:
                pass

        def start(positions: list) -> None:
            self.positions = positions
            logs.clear()
            strategy = Probe.__new__(Probe)
            strategy._instrument_id = "X"
            strategy._bar_type = "B"
            strategy._enable_orders = False
            strategy._mark_exits = False
            strategy._flatten_only = False
            strategy.on_start()

        start([SimpleNamespace(id="P-1", signed_qty=0.01, avg_px_open=100.0)])
        text = " ".join(logs)
        self.assertIn("Armed trailing exit: state is not persisted", text)
        self.assertIn("DISARMED", text)
        self.assertIn("(price_level)", text)
        start([])  # a flat start says nothing
        self.assertNotIn("Armed trailing exit", " ".join(logs))

    def test_after_a_restart_the_trail_re_arms_from_the_current_bar_only(self) -> None:
        # the node restarted while a long from 100 was open and the price had run to 130: nothing
        # is remembered (no extreme, not armed). The first bar judges the arming on ITS close, the
        # best price starts at that close (not at the old 130), and the trail follows from the
        # next bar.
        strategy, box = fake_strategy("trail_fix_long")
        box.positions = [position(1, 100.0, opened=5)]
        self.assertFalse(strategy.trail_armed)
        self.assertIsNone(strategy.trail_extreme)
        feed(strategy, 121.0, 118.0, 120.0)  # first bar after the restart
        self.assertTrue(strategy.trail_armed)
        self.assertEqual(strategy.trail_extreme, 120.0)
        self.assertAlmostEqual(strategy.trail_level, 120.0 - 120.0 * 0.03, places=9)
        self.assertEqual(box.exits, [])  # no exit on the arming bar, however low it went
        feed(strategy, 122.0, 117.0, 118.0)  # 122 - 3 % = 118.34: the low 117 touches it
        self.assertEqual([e[0] for e in box.exits], ["trailing stop"])
        self.assertAlmostEqual(strategy.trail_level, 122.0 - 122.0 * 0.03, places=9)

    def test_state_resets_when_the_position_goes_flat_or_changes(self) -> None:
        strategy, box = fake_strategy("trail_fix_long")
        box.positions = [position(1, 100.0, opened=1)]
        feed(strategy, 103.0, 101.0, 102.5)
        self.assertTrue(strategy.trail_armed)
        box.positions = []
        feed(strategy, 103.0, 101.0, 102.5)
        self.assertFalse(strategy.trail_armed)
        self.assertIsNone(strategy.trail_level)
        # a new position (or the opposite side) never inherits an armed trail
        box.positions = [position(1, 100.0, opened=1)]
        feed(strategy, 103.0, 101.0, 102.5)
        box.positions = [position(-1, 100.0, opened=1)]
        feed(strategy, 99.0, 98.0, 97.0)
        self.assertEqual(strategy.trail_extreme, 97.0)  # re-armed on the short's own close
        box.positions = [position(-1, 98.5, opened=9)]
        feed(strategy, 99.0, 98.0, 98.9)
        self.assertFalse(strategy.trail_armed)

    def test_the_level_never_moves_against_the_position(self) -> None:
        rng = random.Random(23)
        checked = 0
        for kind in ("percent", "absolute", "atr"):
            for run in range(120):
                strategy, box = fake_strategy("trail_atr")
                side = 1 if run % 2 == 0 else -1
                strategy._trail_arm_kind = "profit_pct"
                strategy._trail_arm_pct = rng.choice((0.05, 0.3, 1.0))
                strategy._trail_kind = kind
                base = {"percent": 0.5, "absolute": 0.6, "atr": 1.5}[kind] * rng.choice((0.5, 1, 2))
                strategy._trail_value = base
                strategy._trail_steps = (
                    (rng.choice((0.0, 0.5, 1.0)), 0.2 * base),
                    (rng.choice((0.0, 2.0, 3.0)), 0.1 * base),
                )
                atr = SimpleNamespace(initialized=True, value=1.0)
                strategy._trail_atr = atr
                box.positions = [position(side, 100.0)]
                price, last_level, last_ext, was_armed = 100.0, None, None, False
                for _bar in range(60):
                    price *= 1 + rng.uniform(-0.004, 0.0045)
                    high = price * (1 + abs(rng.gauss(0, 0.002)))
                    low = price * (1 - abs(rng.gauss(0, 0.002)))
                    atr.initialized = rng.random() > 0.05
                    atr.value = rng.uniform(0.05, 3.0)  # a noisy ATR must never loosen the trail
                    box.exits.clear()
                    feed(strategy, high, low, price)
                    if strategy.trail_armed:
                        level, ext = strategy.trail_level, strategy.trail_extreme
                        if was_armed:
                            self.assertGreaterEqual(side * (level - last_level), 0.0)
                            self.assertGreaterEqual(side * (ext - last_ext), 0.0)
                        else:
                            self.assertEqual(ext, price)  # arming starts at the bar close
                        self.assertGreater(side * (ext - level), 0.0)  # level behind the best price
                        touched = side * ((low if side > 0 else high) - level) <= 0.0
                        if was_armed:
                            self.assertEqual(bool(box.exits), touched)
                        else:
                            self.assertEqual(box.exits, [])  # never exits on the arming bar
                        last_level, last_ext = level, ext
                        checked += 1
                    was_armed = strategy.trail_armed
                    if box.exits:
                        break
        self.assertGreater(checked, 1000)

    def test_the_level_never_moves_back_while_the_profit_steps_distance_widens(self) -> None:
        # Patch 2.3b: random schedules (widening and tightening) on random walks
        rng = random.Random(231)
        checked = widened = 0
        for run in range(160):
            strategy, box = fake_strategy("trail_profit_steps")
            side = 1 if run % 2 == 0 else -1
            strategy._trail_arm_kind = "profit_pct"
            strategy._trail_arm_pct = rng.choice((0.05, 0.3, 1.0))
            first = rng.choice((0.1, 0.3, 0.6))
            delta = rng.choice((-0.04, 0.0, 0.05, 0.2))
            strategy._trail_ps = (
                rng.choice((0.0, 0.3, 1.0)),
                first,
                rng.choice((0.1, 0.25)),
                delta,
                0.02,
                rng.choice((first, first + 0.5, 3.0)),
            )
            box.positions = [position(side, 100.0)]
            price, last_level, last_dist, was_armed = 100.0, None, None, False
            for _bar in range(80):
                price *= 1 + rng.uniform(-0.004, 0.0045)
                high = price * (1 + abs(rng.gauss(0, 0.002)))
                low = price * (1 - abs(rng.gauss(0, 0.002)))
                box.exits.clear()
                feed(strategy, high, low, price)
                if strategy.trail_armed:
                    level, ext = strategy.trail_level, strategy.trail_extreme
                    if was_armed:
                        self.assertGreaterEqual(side * (level - last_level), 0.0)
                    dist = strategy._trail_distance(ext, side, 100.0)
                    if last_dist is not None and dist > last_dist + 1e-12:
                        widened += 1
                    last_level, last_dist = level, dist
                    checked += 1
                was_armed = strategy.trail_armed
                if box.exits:
                    break
        self.assertGreater(checked, 500)
        self.assertGreater(widened, 50)

    def test_bad_values_never_arm_or_exit(self) -> None:
        # a $variable arm value that is None / nan / 0, a missing level or an ATR that is not ready
        # does nothing: no arm, no exit, no exception
        strategy, box = fake_strategy("trail_fix_level")
        box.positions = [position(1, 100.0)]
        strategy._trail_arm_kind = "price_level"
        for level in (None, float("nan"), float("inf"), 0.0, -5.0):
            feed(strategy, 200.0, 190.0, 195.0, None, level, None)
            self.assertFalse(strategy.trail_armed, level)
        strategy._trail_arm_kind = "variable"
        for value in (None, float("nan"), float("inf"), 0.0):
            feed(strategy, 200.0, 190.0, 195.0, None, None, value)
            self.assertFalse(strategy.trail_armed, value)
        strategy._trail_arm_kind = "condition"
        for signal in (None, False):
            feed(strategy, 200.0, 190.0, 195.0, signal, None, None)
            self.assertFalse(strategy.trail_armed, signal)
        feed(strategy, 200.0, 190.0, 195.0, True, None, None)
        self.assertTrue(strategy.trail_armed)
        self.assertEqual(box.exits, [])
        # a non-ready ATR keeps an armed trail where it is and never exits
        atr_strategy, atr_box = fake_strategy("trail_atr")
        atr_box.positions = [position(1, 100.0)]
        atr_strategy._trail_atr = SimpleNamespace(initialized=False, value=0.0)
        feed(atr_strategy, 103.0, 101.0, 102.0)
        self.assertFalse(atr_strategy.trail_armed)  # no distance yet: not armed
        atr_strategy._trail_atr = SimpleNamespace(initialized=True, value=0.5)
        feed(atr_strategy, 103.0, 101.0, 102.0)
        self.assertTrue(atr_strategy.trail_armed)
        self.assertAlmostEqual(atr_strategy.trail_level, 102.0 - 2.0 * 0.5, places=9)
        level = atr_strategy.trail_level
        atr_strategy._trail_atr = SimpleNamespace(initialized=False, value=0.0)
        feed(atr_strategy, 104.0, 103.0, 103.5)
        self.assertEqual(atr_strategy.trail_level, level)
        self.assertEqual(atr_box.exits, [])


if __name__ == "__main__":
    unittest.main()
