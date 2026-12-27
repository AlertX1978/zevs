"""
Patch 2.4d-1: the multi-timeframe Bars block through the real BacktestEngine and, for the
look-ahead proof, fed bar by bar.

Everything is checked against `Oracle`, an independent plain-Python re-implementation: it builds the
longer timeframes itself from the base bars (complete UTC-aligned buckets only), computes the
indicators with their documented formulas, and predicts every trade.

* no look-ahead: at EVERY trigger bar the value a slower timeframe's block shows equals the value of
  its last bar that had closed at or before the trigger bar's close (and a deliberately look-ahead
  variant of the oracle is shown to disagree, so the comparison can fail);
* golden backtests: 1-minute trigger with 15-minute and 1-hour trend filters; a 15-minute trigger
  with a 1-minute filter (trigger slower than another timeframe); 5-second trigger with a 1-minute
  filter on INTERNAL second candles (Patch 1.1b);
* warm-up: `WARMUP_BARS` base bars initialise every timeframe's indicators from any start offset.
"""

from __future__ import annotations

import bisect
import re
import unittest
from typing import Any

from platform_worker import fixtures, runner
from platform_worker.results import iso
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import GOLDEN, Oracle

MIN_NS = 60_000_000_000


# ---- the independent oracle -------------------------------------------------------------------
def base_rows(bars: list[Any]) -> list[tuple]:
    """
    (close_ts, open, high, low, close, volume) of fixture bars.
    """
    return [
        (
            int(b.ts_event),
            float(b.open),
            float(b.high),
            float(b.low),
            float(b.close),
            float(b.volume),
        )
        for b in bars
    ]


def aggregate(rows: list[tuple], step_ns: int, base_ns: int) -> list[tuple]:
    """
    Closed bars of a longer timeframe: every base bar whose close lies in (end - step, end] belongs
    to the bar ending at `end`; only COMPLETE buckets are bars (the partial first one is dropped).
    """
    groups: dict[int, list[tuple]] = {}
    for row in rows:
        groups.setdefault(-(-row[0] // step_ns) * step_ns, []).append(row)
    out = []
    for end in sorted(groups):
        g = groups[end]
        if len(g) != step_ns // base_ns:
            continue
        volume = 0.0
        for row in g:
            volume += row[5]
        out.append((end, g[0][1], max(r[2] for r in g), min(r[3] for r in g), g[-1][4], volume))
    return out


def ema(values: list[float], period: int) -> list[float | None]:
    # Nautilus ExponentialMovingAverage: alpha = 2 / (period + 1); the first `period` inputs are
    # summed and their mean is the first value (initialized), after that value = alpha * x +
    # (1 - alpha) * value
    alpha = 2.0 / (period + 1.0)
    out: list[float | None] = []
    value = 0.0
    total = 0.0
    for i, price in enumerate(values):
        if i + 1 < period:
            total += price
            out.append(None)
        elif i + 1 == period:
            value = (total + price) / period
            out.append(value)
        else:
            value = alpha * price + (1.0 - alpha) * value
            out.append(value)
    return out


def last_closed(tf: list[tuple], series: list, ts: int, *, lookahead: bool = False) -> Any:
    """
    The series value of the last `tf` bar that closed at or before `ts` (None before the first).
    `lookahead=True` is the deliberately WRONG variant: the bar that is still being built at `ts`.
    """
    ends = [b[0] for b in tf]
    k = bisect.bisect_right(ends, ts) - 1
    if lookahead:
        k = bisect.bisect_left(ends, ts)  # first bar closing at or AFTER ts
        k = min(k, len(tf) - 1)
    return series[k] if k >= 0 else None


def and_(a: Any, b: Any) -> Any:
    return None if a is None or b is None else (a and b)


def attr_for(code: str, kind: str, node_id: str) -> str:
    """
    The strategy attribute behind a node of the compiled golden: `_iN` for an indicator,
    `_fN_out` for a boolean handed from another timeframe to the trigger evaluation.
    """
    if kind == "indicator":
        m = re.search(rf"# node \w+: {node_id}\n(?:.*\n)*?\s+self\.(_i\d+)\.update_raw", code)
    else:
        m = re.search(rf"# node \w+: {node_id}\n\s+o(\d+)_out", code)
        return f"_f{m.group(1)}_out" if m else ""
    assert m, node_id
    return m.group(1)


def value(ind: Any) -> float | None:
    return float(ind.value) if ind.initialized else None


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.instrument = fixtures.make_instrument()

    def load(self, name: str) -> tuple[Any, str]:
        code = (GOLDEN / f"{name}.py").read_text()
        return load_strategy_module(code), code

    def run_engine(self, name: str, bars: list[Any]) -> dict:
        job = {
            "job_id": f"mtf-{name}",
            "code": (GOLDEN / f"{name}.py").read_text(),
            "instrument_id": str(self.instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": {},
        }
        return runner.execute(job, lambda phase, frac: None, instrument=self.instrument, bars=bars)

    @staticmethod
    def actual(result: dict) -> list[tuple]:
        return [
            (t["side"], t["entry_time"], t["entry_price"], t["exit_time"], t["exit_price"])
            for t in result["trades"]
        ]

    @staticmethod
    def expected(rows: list[tuple]) -> list[tuple]:
        return [(s, iso(a), round(p, 2), iso(b), round(q, 2)) for s, a, p, b, q in rows]

    def trades_from(self, tf_bars: list[tuple], buy: list, sell: list, warm: int) -> list[tuple]:
        oracle = Oracle([])
        oracle.bars = [(b[0], b[1], b[2], b[3], b[4]) for b in tf_bars]
        return self.expected(oracle.entries(buy, sell, warm))

    def record(self, module: Any, bars: list[Any], grab: Any) -> list[tuple]:
        """
        Feed `bars` straight into the generated strategy (history style: nothing trades) and record
        `grab(strategy)` at the start of every trigger evaluation.
        """
        seen: list[tuple] = []
        original = module.GraphStrategy._evaluate

        def spy(self: Any, bar: Any, trade: bool) -> None:
            seen.append((int(bar.ts_event), *grab(self)))
            original(self, bar, trade)

        module.GraphStrategy._evaluate = spy
        try:
            strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
            for bar in bars:
                strategy._process(bar, False)
        finally:
            module.GraphStrategy._evaluate = original
        return seen

    def assert_close(self, got: list, want: list, label: str) -> None:
        self.assertEqual(len(got), len(want), label)
        for k, (g, w) in enumerate(zip(got, want, strict=True)):
            if g is None or w is None:
                self.assertIs(g, w, (label, k, g, w))
            elif isinstance(w, bool):
                self.assertIs(g, w, (label, k))
            else:
                self.assertAlmostEqual(g, w, places=7, msg=(label, k))


class TestNoLookAhead(Case):
    """
    1-minute trigger, 15-minute EMA(8) vs close, 1-hour EMA(3) > EMA(6).
    """

    def setUp(self) -> None:
        super().setUp()
        self.bars = fixtures.make_bars(self.instrument, 2500)
        self.rows = base_rows(self.bars)
        self.m15 = aggregate(self.rows, 15 * MIN_NS, MIN_NS)
        self.h1 = aggregate(self.rows, 60 * MIN_NS, MIN_NS)

    def oracle_series(self, *, lookahead: bool = False) -> dict[str, list]:
        ts = [r[0] for r in self.rows]
        e15 = ema([b[4] for b in self.m15], 8)
        f60, s60 = ema([b[4] for b in self.h1], 3), ema([b[4] for b in self.h1], 6)
        above15 = [None if e is None else b[4] > e for b, e in zip(self.m15, e15, strict=True)]
        trend = [None if f is None or s is None else f > s for f, s in zip(f60, s60, strict=True)]
        look = lookahead
        return {
            "e15": [last_closed(self.m15, e15, t, lookahead=look) for t in ts],
            "f60": [last_closed(self.h1, f60, t, lookahead=look) for t in ts],
            "s60": [last_closed(self.h1, s60, t, lookahead=look) for t in ts],
            "above15": [last_closed(self.m15, above15, t, lookahead=look) for t in ts],
            "trend": [last_closed(self.h1, trend, t, lookahead=look) for t in ts],
        }

    def recorded(self) -> dict[str, list]:
        module, code = self.load("mtf_trend_filter")
        names = {
            "e15": attr_for(code, "indicator", "e15"),
            "f60": attr_for(code, "indicator", "f60"),
            "s60": attr_for(code, "indicator", "s60"),
        }
        held = {
            "above15": attr_for(code, "held", "above15"),
            "trend": attr_for(code, "held", "trend"),
        }

        def grab(s: Any) -> tuple:
            return (
                *(value(getattr(s, n)) for n in names.values()),
                *(getattr(s, h) for h in held.values()),
            )

        seen = self.record(module, self.bars, grab)
        self.assertEqual([r[0] for r in seen], [r[0] for r in self.rows])  # one per 1m bar
        cols = list(zip(*[r[1:] for r in seen], strict=True))
        return dict(zip(["e15", "f60", "s60", "above15", "trend"], cols, strict=True))

    def test_every_trigger_bar_sees_the_last_closed_bar(self) -> None:
        got, want = self.recorded(), self.oracle_series()
        for key in want:
            self.assert_close(list(got[key]), want[key], key)
        # the comparison really covers values: slow timeframes were ready for most of the run
        self.assertGreater(sum(v is not None for v in want["s60"]), 2000)
        self.assertGreater(sum(v is not None for v in want["above15"]), 2300)
        # a 1h bar closing together with a trigger bar is already visible on that very bar
        steps = [
            k
            for k in range(1, len(self.rows))
            if want["f60"][k] != want["f60"][k - 1] and want["f60"][k] is not None
        ]
        self.assertGreater(len(steps), 10)
        self.assertTrue(all(self.rows[k][0] % (60 * MIN_NS) == 0 for k in steps))
        # ... and nothing changes in between: held values are constant inside an hour
        self.assertTrue(
            all(
                got["f60"][k] == got["f60"][k - 1]
                for k in range(1, len(self.rows))
                if self.rows[k][0] % (60 * MIN_NS) != 0
            )
        )

    def test_a_look_ahead_oracle_would_disagree(self) -> None:
        got, wrong = self.recorded(), self.oracle_series(lookahead=True)
        differs = sum(
            1
            for g, w in zip(got["f60"], wrong["f60"], strict=True)
            if (g is None) != (w is None) or (g is not None and abs(g - w) > 1e-7)
        )
        self.assertGreater(differs, 1500)  # the check can fail: the wrong rule is far off

    def test_incomplete_first_bars_are_never_used(self) -> None:
        # the fixture starts at 1_759_999_980 s: the first 15m / 1h buckets begin mid-way
        self.assertNotEqual(self.rows[0][0] // MIN_NS % 15, 1)
        self.assertEqual(self.m15[0][0] % (15 * MIN_NS), 0)
        full = (self.rows[0][0] - MIN_NS) // (15 * MIN_NS) + 1
        self.assertGreater(self.m15[0][0], full * 15 * MIN_NS - 1)  # dropped bucket not present
        got = self.recorded()
        first_ready = next(k for k, v in enumerate(got["e15"]) if v is not None)
        # EMA(8) needs 8 complete 15m bars: the first closes at m15[0][0], the 8th at m15[7][0]
        self.assertEqual(self.rows[first_ready][0], self.m15[7][0])


class TestGoldenTrades(Case):
    def test_one_minute_trigger_with_15m_and_1h_filters(self) -> None:
        bars = fixtures.make_bars(self.instrument, 2500)
        rows = base_rows(bars)
        m15 = aggregate(rows, 15 * MIN_NS, MIN_NS)
        h1 = aggregate(rows, 60 * MIN_NS, MIN_NS)
        ts = [r[0] for r in rows]
        close = [r[4] for r in rows]
        fast, slow = ema(close, 5), ema(close, 15)
        e15 = ema([b[4] for b in m15], 8)
        f60, s60 = ema([b[4] for b in h1], 3), ema([b[4] for b in h1], 6)
        above15 = [
            last_closed(
                m15, [None if e is None else b[4] > e for b, e in zip(m15, e15, strict=True)], t
            )
            for t in ts
        ]
        trend = [
            last_closed(
                h1,
                [None if f is None or s is None else f > s for f, s in zip(f60, s60, strict=True)],
                t,
            )
            for t in ts
        ]
        up = Oracle.crosses(fast, slow)
        down = Oracle.crosses(slow, fast)
        buy = [and_(and_(u, tr), a) for u, tr, a in zip(up, trend, above15, strict=True)]
        warm = next(
            k
            for k in range(len(ts))
            if None not in (fast[k], slow[k], last_closed(m15, e15, ts[k]))
            and last_closed(h1, s60, ts[k]) is not None
        )
        want = self.trades_from([(r[0], r[1], r[2], r[3], r[4]) for r in rows], buy, down, warm)
        result = self.run_engine("mtf_trend_filter", bars)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(len(want), 3)
        self.assertEqual(self.actual(result), want)
        # the filters really matter: without them there would be more entries
        plain = self.trades_from([(r[0], r[1], r[2], r[3], r[4]) for r in rows], up, down, warm)
        self.assertGreater(len(plain), len(want))

    def test_trigger_on_the_slower_timeframe_with_a_faster_filter(self) -> None:
        # 2,407 one-minute bars end exactly on a 15-minute close, so the engine's final close of an
        # open position happens on a trigger bar like in the oracle
        bars = fixtures.make_bars(self.instrument, 2407)
        rows = base_rows(bars)
        self.assertEqual(rows[-1][0] % (15 * MIN_NS), 0)
        m15 = aggregate(rows, 15 * MIN_NS, MIN_NS)
        close1 = [r[4] for r in rows]
        e1m = ema(close1, 30)
        ends = [b[0] for b in m15]
        by_ts = {r[0]: k for k, r in enumerate(rows)}
        fast, slow = ema([b[4] for b in m15], 4), ema([b[4] for b in m15], 10)
        up, down = Oracle.crosses(fast, slow), Oracle.crosses(slow, fast)
        above = []
        for b in m15:  # the 1m filter value at the 15m close = the 1m bar closing at that time
            k = by_ts[b[0]]
            above.append(None if e1m[k] is None else close1[k] > e1m[k])
        buy = [and_(u, a) for u, a in zip(up, above, strict=True)]
        warm = next(k for k in range(len(m15)) if fast[k] is not None and slow[k] is not None)
        want = self.trades_from(m15, buy, down, warm)
        result = self.run_engine("mtf_slow_trigger", bars)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(len(want), 2)
        self.assertEqual(self.actual(result), want)
        # rules ran once per 15m bar, not once per minute
        module, _code = self.load("mtf_slow_trigger")
        evaluations = self.record(module, bars, lambda s: ())
        self.assertEqual([e[0] for e in evaluations], ends)
        self.assertEqual(len(ends), len(set(ends)))

    def test_second_candles_with_a_minute_timeframe(self) -> None:
        # Patch 1.1b + 2.4d-1: INTERNAL 5-second candles are the base series, 1-minute bars are
        # built from them; the engine drops the first candle (partial window) like a live start
        bars = fixtures.make_bars(self.instrument, 2500, interval="5-SECOND", source="INTERNAL")
        result = self.run_engine("mtf_seconds_minute", bars)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["meta"]["bar_type"].endswith("-5-SECOND-LAST-INTERNAL"))
        rows = base_rows(bars)[1:]  # `_first_bar_pending` ignores the first candle
        step = 5_000_000_000
        m1 = aggregate(rows, MIN_NS, step)
        ts = [r[0] for r in rows]
        close = [r[4] for r in rows]
        fast, slow = ema(close, 5), ema(close, 15)
        f1, s1 = ema([b[4] for b in m1], 3), ema([b[4] for b in m1], 6)
        trend = [
            last_closed(
                m1,
                [None if f is None or s is None else f > s for f, s in zip(f1, s1, strict=True)],
                t,
            )
            for t in ts
        ]
        up, down = Oracle.crosses(fast, slow), Oracle.crosses(slow, fast)
        buy = [and_(u, tr) for u, tr in zip(up, trend, strict=True)]
        warm = next(
            k
            for k in range(len(ts))
            if fast[k] is not None
            and slow[k] is not None
            and last_closed(m1, s1, ts[k]) is not None
        )
        want = self.trades_from([(r[0], r[1], r[2], r[3], r[4]) for r in rows], buy, down, warm)
        self.assertGreater(len(want), 3)
        self.assertEqual(self.actual(result), want)

    def test_goldens_are_deterministic_and_use_one_series(self) -> None:
        for name, suffix in (
            ("mtf_trend_filter", "-1-MINUTE-LAST-"),
            ("mtf_slow_trigger", "-1-MINUTE-LAST-"),
            ("mtf_seconds_minute", "-5-SECOND-LAST-"),
        ):
            code = (GOLDEN / f"{name}.py").read_text()
            self.assertIn(f"BASE_BAR_SUFFIX = {suffix!r}", code)
            self.assertEqual(code.count("subscribe_bars(self._bar_type)"), 1)
            self.assertNotIn("_AggBar" + "(", code.split("class _Aggregator")[0])

    def test_another_series_is_refused(self) -> None:
        module, _code = self.load("mtf_trend_filter")
        bar_type = f"{self.instrument.id}-5-MINUTE-LAST-EXTERNAL"
        with self.assertRaises(ValueError):
            module.create_strategy(str(self.instrument.id), bar_type, {})


class TestWarmUp(Case):
    def test_warmup_bars_initialise_every_timeframe(self) -> None:
        module, code = self.load("mtf_trend_filter")
        warm = int(re.search(r"WARMUP_BARS = (\d+)", code).group(1))
        self.assertEqual(warm, 419)  # EMA(6) on 1h = 360 base bars + up to 59 lost to alignment
        bars = fixtures.make_bars(self.instrument, warm + 130)
        for offset in range(0, 60, 7):  # histories that start at any minute of the hour
            strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
            for bar in bars[offset : offset + warm]:
                strategy._process(bar, False)
            self.assertTrue(all(i.initialized for i in strategy._indicators), offset)
        # one hour less is not enough for the 1h EMA(6) at the worst offset
        short = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        for bar in bars[0 : warm - 120]:
            short._process(bar, False)
        self.assertFalse(all(i.initialized for i in short._indicators))

    def test_history_then_live_does_not_trade_history(self) -> None:
        module, _code = self.load("mtf_trend_filter")
        bars = fixtures.make_bars(self.instrument, 600)
        strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        for bar in bars:
            strategy._process(bar, False)
        self.assertEqual(strategy._entry_ts, 0)


def aggregate_with_gaps(rows: list[tuple], step_ns: int, base_ns: int) -> list[tuple]:
    """
    Closed bars of a longer timeframe from base bars that may be MISSING: a bucket is a bar made of
    the bars that exist (stamped with the bucket end), except that the first bucket seen is dropped
    when its first existing bar is not the bucket's first base bar (start-up inside a bucket).
    """
    groups: dict[int, list[tuple]] = {}
    for row in rows:
        groups.setdefault(-(-row[0] // step_ns) * step_ns, []).append(row)
    out = []
    for k, end in enumerate(sorted(groups)):
        g = groups[end]
        if k == 0 and g[0][0] - base_ns != end - step_ns:
            continue
        if k == len(groups) - 1 and g[-1][0] != end:
            continue  # the last bucket never saw its last base bar nor a later one: still open
        volume = 0.0
        for row in g:
            volume += row[5]
        out.append((end, g[0][1], max(r[2] for r in g), min(r[3] for r in g), g[-1][4], volume))
    return out


class TestGaps(Case):
    """
    Missing base bars (including the LAST bar of a bucket): nothing a trigger bar ending at T sees may
    come from a bar that closed after T.
    """

    def gappy(self, count: int, seed: int) -> list[Any]:
        import random

        bars = fixtures.make_bars(self.instrument, count)
        rng = random.Random(seed)
        keep = []
        for b in bars:
            ts = int(b.ts_event)
            last_of_bucket = ts % (15 * MIN_NS) == 0
            if rng.random() < (0.35 if last_of_bucket else 0.07):
                continue
            keep.append(b)
        return keep

    def test_one_minute_trigger_with_slower_filters(self) -> None:
        module, code = self.load("mtf_trend_filter")
        names = [attr_for(code, "indicator", n) for n in ("e15", "f60", "s60")]
        for seed in (1, 2, 3, 4):
            bars = self.gappy(2500, seed)
            rows = base_rows(bars)
            m15 = aggregate_with_gaps(rows, 15 * MIN_NS, MIN_NS)
            h1 = aggregate_with_gaps(rows, 60 * MIN_NS, MIN_NS)
            series = {
                "e15": (m15, ema([b[4] for b in m15], 8)),
                "f60": (h1, ema([b[4] for b in h1], 3)),
                "s60": (h1, ema([b[4] for b in h1], 6)),
            }
            seen = self.record(module, bars, lambda s: tuple(value(getattr(s, n)) for n in names))
            self.assertEqual([r[0] for r in seen], [r[0] for r in rows])
            for key, k in (("e15", 1), ("f60", 2), ("s60", 3)):
                tf, vals = series[key]
                want = [last_closed(tf, vals, r[0]) for r in rows]
                self.assert_close([r[k] for r in seen], want, f"{key} seed {seed}")
            self.assertGreater(sum(1 for r in seen if r[3] is not None), 1000)

    def test_slower_trigger_with_a_one_minute_filter(self) -> None:
        module, code = self.load("mtf_slow_trigger")
        name = attr_for(code, "indicator", "e1m")
        for seed in (1, 2, 3, 4):
            bars = self.gappy(2500, seed)
            rows = base_rows(bars)
            m15 = aggregate_with_gaps(rows, 15 * MIN_NS, MIN_NS)
            e1 = ema([r[4] for r in rows], 30)
            seen = self.record(module, bars, lambda s: (value(getattr(s, name)),))
            self.assertEqual([r[0] for r in seen], [b[0] for b in m15])  # one evaluation per bar
            ts = [r[0] for r in rows]
            for r in seen:
                # the 1m filter at a trigger bar ending at T holds exactly the bars closed <= T
                k = bisect.bisect_right(ts, r[0]) - 1
                self.assert_close([r[1]], [e1[k]], f"seed {seed} T={r[0]}")
            self.assertGreater(len(seen), 100)
            # a bucket flushed after a gap ends at its own time, before the base bar that flushed it
            self.assertTrue(any(r[0] not in set(ts) for r in seen), seed)


if __name__ == "__main__":
    unittest.main()
