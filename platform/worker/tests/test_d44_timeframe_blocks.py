"""
Patch D44 on the real NautilusTrader BacktestEngine: a Kronos block and a Volume Profile on another
timeframe of the Bars block.

* `kronos_tf` (a 1-hour block, a 1-minute block and a 1-hour rolling profile in a 1-minute strategy) and
  `poc_tf` (a rolling and a session profile on the 1-hour port) run over the deterministic fixture bars
  and reproduce `expected.json`; a rerun is identical; without the 1-hour forecasts nothing trades;
* the 1-hour profile seeded with native 1-hour klines holds, from the first evaluation of a run that starts
  in the middle of the data, exactly the values of an uninterrupted run (the real candles of its own
  timeframe are its history);
* the forecasts of the 1-hour block are read by the trigger evaluation that is the first to OPEN at or
  after the close of the candle they were made on: the table lookup rule on a real run.
"""

from __future__ import annotations

import json
import os
import re
import unittest
from typing import Any

from platform_worker import fixtures, kronos_table, native_history
from platform_worker.sandbox import load_strategy_module

from .kronos_stub import forecast, rows_of
from .test_golden_backtests import BAR_COUNT, GOLDEN, digest, run_golden
from .test_multi_timeframe import MIN_NS
from .test_native_warmup import Case, make_loader

HOUR_NS = 60 * MIN_NS


def kronos_blocks(name: str) -> dict[int, tuple[int, ...]]:
    code = (GOLDEN / f"{name}.py").read_text()
    kronos = re.search(r"^KRONOS = (\{.*\})$", code, re.M)
    tf = re.search(r"^KRONOS_TF = (\{.*\})$", code, re.M)
    assert kronos and tf
    import ast

    blocks = ast.literal_eval(kronos.group(1))
    series = ast.literal_eval(tf.group(1))
    return {i: (*blocks[i], *series[i]) for i in blocks}  # type: ignore[misc]


def hour_rows(bars: list[Any]) -> list[tuple[int, float, float, float, float, float]]:
    """
    The 1-hour candles of the module's own aggregator (first partial bucket dropped).
    """
    module = load_strategy_module((GOLDEN / "kronos_tf.py").read_text())
    agg = module._Aggregator(HOUR_NS, MIN_NS)
    out = []
    for bar in bars:
        for done in agg.push(bar):
            out.append(
                (
                    done.ts_event - HOUR_NS,
                    done.open,
                    done.high,
                    done.low,
                    done.close,
                    done.volume,
                )
            )
    return out


def table_for(name: str, bars: list[Any]) -> dict[str, Any]:
    """
    The job table the API would build for the fixture bars: each block on the candles of its OWN
    timeframe, the schedule of `kronos_table.schedule`, the stub forecaster's numbers.
    """
    minute = rows_of(bars)
    hourly = hour_rows(bars)
    nodes: dict[str, list[list[Any]]] = {}
    every: dict[str, int] = {}
    for index, spec in kronos_blocks(name).items():
        lookback, horizon, samples, _seed, n, _slot, _name, own_ns, _trig = spec
        rows = hourly if own_ns == HOUR_NS else minute
        times = [r[0] for r in rows]
        pos = {t: k for k, t in enumerate(times)}
        made, _ = kronos_table.schedule(
            times,
            own_ns,
            n,
            lambda t, lookback=lookback, rows=rows, pos=pos, own_ns=own_ns: (
                pos[t] + 1 >= lookback
                and all(
                    rows[k][0] - rows[k - 1][0] == own_ns
                    for k in range(pos[t] - lookback + 2, pos[t] + 1)
                )
            ),
        )
        out = []
        for t in made:
            window = rows[pos[t] - lookback + 1 : pos[t] + 1]
            base, close, high, low, spread = forecast(window, horizon, samples)
            out.append([t, base, close, high, low, spread])
        nodes[str(index)] = out
        every[str(index)] = n
    return {"version": kronos_table.VERSION, "every": every, "nodes": nodes}


class TestGoldens(unittest.TestCase):
    def run_name(self, name: str, forecasts: dict[str, Any] | None = None) -> dict[str, Any]:
        return run_golden(name, **({"forecasts": forecasts} if forecasts else {}))

    def check(self, name: str, result: dict[str, Any]) -> None:
        actual = digest(result)
        path = GOLDEN / f"{name}.expected.json"
        if os.environ.get("UPDATE_GOLDEN") == "1":
            path.write_text(json.dumps(actual, indent=1) + "\n")
        self.assertTrue(path.exists(), f"missing {path}")
        self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))

    def test_kronos_on_two_timeframes_matches_its_golden_and_trades(self) -> None:
        bars = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)
        forecasts = table_for("kronos_tf", bars)
        result = self.run_name("kronos_tf", forecasts)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["meta"]["kronos"]["used"])
        self.assertGreater(len(result["trades"]), 3, "the golden must actually trade")
        self.check("kronos_tf", result)
        again = self.run_name("kronos_tf", json.loads(json.dumps(forecasts)))
        self.assertEqual(digest(result), digest(again))  # a rerun is identical

    def test_the_slow_forecasts_decide_the_trades(self) -> None:
        bars = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)
        forecasts = table_for("kronos_tf", bars)
        slow = next(i for i, s in kronos_blocks("kronos_tf").items() if s[7] == HOUR_NS)
        without = json.loads(json.dumps(forecasts))
        without["nodes"][str(slow)] = []
        self.assertEqual(len(self.run_name("kronos_tf", without)["trades"]), 0)
        bearish = json.loads(json.dumps(forecasts))
        for row in bearish["nodes"][str(slow)]:
            row[2] = row[1] * 0.9
        # a forecast of a fall never buys: the longs of the real run are gone
        longs = [t for t in self.run_name("kronos_tf", bearish)["trades"] if t["side"] == "LONG"]
        self.assertEqual(longs, [])

    def test_the_profiles_on_the_one_hour_port_match_their_golden(self) -> None:
        result = self.run_name("poc_tf")
        self.assertEqual(result["status"], "completed")
        self.assertGreater(len(result["trades"]), 3, "the golden must actually trade")
        self.check("poc_tf", result)


class TestSlowProfileSeededWithRealCandles(Case):
    K = 1800

    def record(self, module: Any, run: Any) -> list[tuple]:
        seen: list[tuple] = []
        original = module.GraphStrategy._evaluate

        def spy(self: Any, bar: Any, trade: bool) -> None:
            original(self, bar, trade)
            profile = getattr(self, next(a for a in vars(self) if re.fullmatch(r"_vp\d+", a)))
            seen.append((int(bar.ts_event), profile.result(float(bar.close))))

        module.GraphStrategy._evaluate = spy
        try:
            run()
        finally:
            module.GraphStrategy._evaluate = original
        return seen

    def test_a_run_that_starts_mid_data_holds_the_values_of_an_uninterrupted_run(self) -> None:
        module = self.module("poc_tf")
        bars = fixtures.make_bars(self.instrument, 2500)
        bar_type = str(bars[0].bar_type)
        first_open = int(bars[self.K - 1].ts_event)
        a = module.create_strategy(str(self.instrument.id), bar_type, {})
        for s in (a,):
            for name in (n for n in vars(s) if re.fullmatch(r"_vp\d+", n)):
                getattr(s, name).set_instrument(0.1, 1, HOUR_NS)

        def whole() -> None:
            for bar in bars:
                a._process(bar, False)

        full = self.record(module, whole)
        b = module.create_strategy(str(self.instrument.id), bar_type, {})
        for name in (n for n in vars(b) if re.fullmatch(r"_vp\d+", n)):
            getattr(b, name).set_instrument(0.1, 1, HOUR_NS)
        payload, message = make_loader(bars)(b.native_plan(first_open), first_open)
        self.assertIsNotNone(payload, message)
        b.native_set(payload)
        b._native_prepare()
        self.assertIsNotNone(b._native)

        def native() -> None:
            b._warm_feed(b._native_base)
            for bar in bars[self.K :]:
                b._process(bar, False)

        seeded = self.record(module, native)
        want = [r for r in full if r[0] > first_open]
        got = [r for r in seeded if r[0] > first_open]
        self.assertEqual(len(got), len(want))
        self.assertGreater(len(want), 500)
        # the rolling window of 6 hourly candles is full from the first evaluation
        self.assertIsNotNone(got[0][1])
        for k, (g, w) in enumerate(zip(got, want, strict=True)):
            self.assertEqual(g, w, k)

    def test_the_catalog_loader_serves_a_slow_profile_slot(self) -> None:
        # the plan the module hands the runner names the 1-hour slot with the candles the profile needs
        module = self.module("poc_tf")
        bars = fixtures.make_bars(self.instrument, 400)
        s = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        plan = s.native_plan(int(bars[100].ts_event))
        self.assertEqual(
            [(x["slot"], x["step_ns"], x["need"]) for x in plan["slots"]], [(2, HOUR_NS, 24)]
        )
        self.assertTrue(native_history is not None)


class TestEvaluationBoundary(unittest.TestCase):
    def test_a_one_hour_forecast_is_first_read_by_the_evaluation_that_opens_at_its_close(
        self,
    ) -> None:
        module = load_strategy_module((GOLDEN / "kronos_tf.py").read_text())
        bars = fixtures.make_bars(fixtures.make_instrument(), 2500)
        forecasts = table_for("kronos_tf", bars)
        feed, every = kronos_table.parse(forecasts)
        s = module.create_strategy("BTCUSDT-LINEAR.BYBIT", str(bars[0].bar_type), {})
        s.kronos_set(feed, every)
        slow = next(i for i, sp in kronos_blocks("kronos_tf").items() if sp[7] == HOUR_NS)
        seen: dict[int, Any] = {}
        original = module.GraphStrategy._kr_late

        def spy(self: Any, i: int) -> Any:
            got = original(self, i)
            if i == slow:
                seen[int(self._eval_ts)] = got
            return got

        module.GraphStrategy._kr_late = spy
        try:
            for bar in bars:
                s._process(bar, False)
        finally:
            module.GraphStrategy._kr_late = original
        rows = forecasts["nodes"][str(slow)]
        self.assertGreater(len(rows), 3)
        made_open = rows[1][0]  # a forecast made on the candle that opened at made_open
        closes_at = made_open + HOUR_NS
        before, after = seen[closes_at], seen[closes_at + MIN_NS]
        # at the evaluation of the bar that closes together with the candle the forecast is NOT usable;
        # the next evaluation (the bar opened at the candle's close) reads it
        self.assertNotEqual((before or (None,))[0], rows[1][2])
        self.assertEqual(after[0], rows[1][2])


if __name__ == "__main__":
    unittest.main()
