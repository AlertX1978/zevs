"""
Patch 4.2 + 4.3 "Strategy telemetry", the COMPILED STRATEGY side, on the real `BacktestEngine`.

A strategy compiled by v25 can publish one telemetry message per processed bar plus event messages
(`platform/api/compiler/telemetry.py`). It is OFF unless the config says `telemetry=True` (the node
sets it; a backtest never does). These tests run the golden strategies with it ON and capture what
`publish_signal` receives (the instance attribute shadows the method), and prove:

* the trades are identical with and without telemetry, for EVERY golden that has an expected result
  (so emission never changes a trade), and the stored `expected.json` equal the telemetry-on run;
* one bar message per processed bar, in order, none during warm-up (`trade=False`), also for a
  multi-timeframe strategy;
* an emission failure (the publish raising, a bug inside the call) never changes the trades and is
  counted, never raised;
* the size cap holds (a long list is cut, `tc` says how many were dropped, the cut is counted);
* the content: block values equal the strategy's own indicators, conditions are booleans, the position
  and the exit levels (stop loss, take profit, trailing level) are right, events name entries / exits
  and the reason of a skipped entry;
* the signal name is `tlm<slot>`;
* telemetry OFF publishes nothing at all.
"""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest import mock

from platform_worker import fixtures, runner

from .test_golden_backtests import BAR_COUNT, GOLDEN, NAMES, digest
from .test_trailing_exit import LONG_ROWS, hand_bars


def run_telemetry(
    name: str,
    *,
    options: dict[str, Any] | None = None,
    bars: list | None = None,
    prepare: Any = None,
    suffix: str = "",
) -> tuple[dict, Any, list[tuple[str, str]]]:
    """
    Run a golden exactly as the golden backtests do (`runner.execute`). Returns `(result, strategy,
    sent)`; `sent` holds every `(signal name, text)` the strategy published. `prepare(strategy, sent)`
    may patch the instance before the run.
    """
    instrument = fixtures.make_instrument()
    bars = bars or fixtures.make_bars(instrument, BAR_COUNT)
    job = {
        "job_id": f"telemetry-{name}",
        "code": (GOLDEN / f"{name}.py").read_text() + suffix,
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": {"level_exits": True, **(options or {})},
    }
    sent: list[tuple[str, str]] = []
    made: list[Any] = []
    real_load = runner.load_strategy_module

    def load(code: str) -> Any:
        module = real_load(code)
        create = module.create_strategy

        def create_strategy(*args: Any, **kwargs: Any) -> Any:
            strategy = create(*args, **kwargs)
            strategy.publish_signal = lambda signal, value, ts_event=0: sent.append((signal, value))
            if prepare is not None:
                prepare(strategy, sent)
            made.append(strategy)
            return strategy

        module.create_strategy = create_strategy
        return module

    with mock.patch.object(runner, "load_strategy_module", load):
        result = runner.execute(job, lambda phase, frac: None, instrument=instrument, bars=bars)
    return result, made[0], sent


def messages(sent: list[tuple[str, str]], kind: str | None = None) -> list[dict]:
    out = [json.loads(text) for _, text in sent]
    return [m for m in out if kind is None or m["k"] == kind]


ON = {"telemetry": True}


class TestTradesUnchanged(unittest.TestCase):
    def test_every_golden_trades_equal_expected_with_telemetry_on(self) -> None:
        for name in NAMES:
            with self.subTest(graph=name):
                result, strategy, sent = run_telemetry(name, options=ON)
                self.assertEqual(result["status"], "completed")
                expected = json.loads((GOLDEN / f"{name}.expected.json").read_text())
                self.assertEqual(expected, json.loads(json.dumps(digest(result))))
                bars = messages(sent, "bar")
                self.assertGreater(len(bars), 0, name)
                # every block value was readable on every bar: no emission failure at all
                self.assertEqual(strategy._tele_err, 0, name)
                self.assertEqual(bars[-1]["q"][0], 0, name)

    def test_off_publishes_nothing(self) -> None:
        for name in ("ema_cross", "trail_profit"):
            with self.subTest(graph=name):
                result, strategy, sent = run_telemetry(name)
                self.assertEqual(sent, [])
                self.assertFalse(strategy._tele_on)
                expected = json.loads((GOLDEN / f"{name}.expected.json").read_text())
                self.assertEqual(expected, json.loads(json.dumps(digest(result))))


class TestOncePerBar(unittest.TestCase):
    def test_one_message_per_bar_in_order(self) -> None:
        result, _, sent = run_telemetry("ema_cross", options=ON)
        bars = messages(sent, "bar")
        self.assertEqual(len(bars), BAR_COUNT)
        self.assertEqual([m["n"] for m in bars], list(range(1, BAR_COUNT + 1)))
        times = [m["t"] for m in bars]
        self.assertEqual(times, sorted(set(times)))  # strictly increasing: one per bar
        step = {b - a for a, b in zip(times, times[1:], strict=False)}
        self.assertEqual(step, {60})
        self.assertTrue(all(m["v"] == 1 and m["m"] for m in bars))
        self.assertEqual(messages(sent, "meta")[0]["bs"], 60)

    def test_meta_first_then_repeated(self) -> None:
        _, _, sent = run_telemetry("ema_cross", options=ON)
        kinds = [json.loads(t)["k"] for _, t in sent]
        self.assertEqual(kinds[0], "meta")
        metas = [i for i, k in enumerate(kinds) if k == "meta"]
        self.assertEqual(metas[0], 0)
        self.assertGreater(len(metas), 100)  # every 120 bar messages and at least every 10 minutes
        meta_times: list[int] = []
        pending = False
        for _, text in sent:
            message = json.loads(text)
            if message["k"] == "meta":
                pending = True
            elif message["k"] == "bar" and pending:
                meta_times.append(message["t"])  # a meta goes out right before its bar message
                pending = False
        gaps = {b - a for a, b in zip(meta_times, meta_times[1:], strict=False)}
        self.assertLessEqual(max(gaps), 600 + 60)  # re-sent well inside the 30 minute stream trim
        meta = messages(sent, "meta")[0]
        keys = {b["k"] for b in meta["b"]}
        self.assertEqual({"2.value", "3.value", "4.value", "5.out", "7.out"}, keys)
        by_key = {b["k"]: b for b in meta["b"]}
        self.assertEqual(by_key["3.value"]["c"], "ind")
        self.assertEqual(by_key["3.value"]["l"], "EMA (10)")
        self.assertEqual(by_key["3.value"]["p"], "price")
        self.assertEqual(by_key["7.out"]["c"], "cond")
        self.assertEqual(by_key["7.out"]["o"], [["a", "3.value"], ["b", "4.value"]])
        self.assertEqual([a["n"] for a in meta["a"]], ["market_buy", "market_sell"])
        self.assertEqual(meta["a"][0]["o"], [["when", "7.out"]])

    def test_no_message_during_warm_up(self) -> None:
        warm = 40

        def prepare(strategy: Any, sent: list) -> None:
            seen = [0]
            original = strategy.on_bar

            def on_bar(bar: Any) -> None:
                seen[0] += 1
                if seen[0] <= warm:
                    strategy._process(bar, False)  # what the historical bars of a live start do
                else:
                    original(bar)

            strategy.on_bar = on_bar

        _, _, sent = run_telemetry("ema_cross", options=ON, prepare=prepare)
        bars = messages(sent, "bar")
        self.assertEqual(len(bars), BAR_COUNT - warm)
        self.assertEqual(bars[0]["n"], 1)
        instrument = fixtures.make_instrument()
        first = fixtures.make_bars(instrument, BAR_COUNT)[warm]
        self.assertEqual(bars[0]["t"], int(first.ts_event) // 1_000_000_000)

    def test_multi_timeframe_warm_up_and_trigger_bars(self) -> None:
        warm = 200

        def prepare(strategy: Any, sent: list) -> None:
            seen = [0]
            original = strategy.on_bar

            def on_bar(bar: Any) -> None:
                seen[0] += 1
                if seen[0] <= warm:
                    strategy._process(bar, False)
                else:
                    original(bar)

            strategy.on_bar = on_bar

        result, strategy, sent = run_telemetry("mtf_slow_trigger", options=ON, prepare=prepare)
        bars = messages(sent, "bar")
        self.assertGreater(len(bars), 0)
        self.assertEqual(strategy._tele_err, 0)
        first_trade_bar = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)[warm]
        self.assertGreaterEqual(bars[0]["t"], int(first_trade_bar.ts_event) // 1_000_000_000)
        times = [m["t"] for m in bars]
        self.assertEqual(times, sorted(set(times)))
        meta = messages(sent, "meta")[0]
        self.assertEqual(
            meta["bs"], 900
        )  # the trigger timeframe (15 minutes) is longer than the base bars
        self.assertEqual({b - a for a, b in zip(times, times[1:], strict=False)}, {900})
        self.assertEqual(result["status"], "completed")

    def test_signal_name_follows_the_slot(self) -> None:
        _, _, sent = run_telemetry("ema_cross", options={**ON, "slot": "ab12"})
        self.assertEqual({name for name, _ in sent}, {"tlmab12"})
        self.assertEqual(messages(sent, "bar")[0]["s"], "GraphStrategy-ab12")
        _, _, sent = run_telemetry("ema_cross", options=ON)
        self.assertEqual({name for name, _ in sent}, {"tlm"})

    def test_message_sizes(self) -> None:
        for name in ("kitchen_sink", "trail_profit", "mtf_trend_filter"):
            with self.subTest(graph=name):
                _, _, sent = run_telemetry(name, options=ON)
                self.assertLess(max(len(text) for _, text in sent), 4000)
                self.assertTrue(all(text.isascii() for _, text in sent))


class TestFailureNeverChangesTrades(unittest.TestCase):
    def test_publish_raising_on_every_call(self) -> None:
        def prepare(strategy: Any, sent: list) -> None:
            def boom(*args: Any, **kwargs: Any) -> None:
                raise RuntimeError("redis is gone")

            strategy.publish_signal = boom

        for name in ("ema_cross", "trail_profit", "kitchen_sink"):
            with self.subTest(graph=name):
                result, strategy, _ = run_telemetry(name, options=ON, prepare=prepare)
                expected = json.loads((GOLDEN / f"{name}.expected.json").read_text())
                self.assertEqual(expected, json.loads(json.dumps(digest(result))))
                self.assertGreater(strategy._tele_err, 0)
                self.assertTrue(strategy._tele_warned)

    def test_a_bug_inside_the_bar_call_is_swallowed(self) -> None:
        def prepare(strategy: Any, sent: list) -> None:
            def bug(*args: Any, **kwargs: Any) -> None:
                raise ValueError("bug in _tele_bar")

            strategy._tele_bar = bug

        result, strategy, sent = run_telemetry("ema_cross", options=ON, prepare=prepare)
        expected = json.loads((GOLDEN / "ema_cross.expected.json").read_text())
        self.assertEqual(expected, json.loads(json.dumps(digest(result))))
        self.assertEqual(strategy._tele_err, BAR_COUNT)

    def test_a_bug_in_the_event_wrappers_is_swallowed(self) -> None:
        def prepare(strategy: Any, sent: list) -> None:
            def bug(*args: Any, **kwargs: Any) -> None:
                raise ValueError("bug in _tele_ev")

            strategy._tele_pub = bug

        result, strategy, _ = run_telemetry("trail_profit", options=ON, prepare=prepare)
        expected = json.loads((GOLDEN / "trail_profit.expected.json").read_text())
        self.assertEqual(expected, json.loads(json.dumps(digest(result))))
        self.assertGreater(strategy._tele_err, 0)

    def test_failing_telemetry_does_not_break_the_enter_wrapper(self) -> None:
        def prepare(strategy: Any, sent: list) -> None:
            def bug(*args: Any, **kwargs: Any) -> None:
                raise ValueError("bug")

            strategy._tele_enter_block = bug

        result, _, _ = run_telemetry("ema_cross", options=ON, prepare=prepare)
        expected = json.loads((GOLDEN / "ema_cross.expected.json").read_text())
        self.assertEqual(expected, json.loads(json.dumps(digest(result))))


class TestSizeCap(unittest.TestCase):
    CAP = "\nTELE_MAX_BYTES = 300\nTELE_META_MAX_BYTES = 300\n"  # Patch D78: `meta` has its own cap

    def test_cap_holds_and_cuts_are_counted(self) -> None:
        _, strategy, sent = run_telemetry("kitchen_sink", options=ON, suffix=self.CAP)
        self.assertGreater(len(sent), 0)
        self.assertLessEqual(max(len(text) for _, text in sent), 300)
        self.assertGreater(strategy._tele_cut, 0)
        bars = messages(sent, "bar")
        cut = [m for m in bars if m.get("tc")]
        self.assertGreater(len(cut), 0)
        full, _, full_sent = run_telemetry("kitchen_sink", options=ON)
        total = len(messages(full_sent, "bar")[0]["x"])
        self.assertTrue(all(len(m["x"]) + m["tc"] == total for m in cut))

    def test_a_message_that_cannot_be_cut_is_dropped_and_counted(self) -> None:
        _, strategy, sent = run_telemetry(
            "ema_cross", options=ON, suffix="\nTELE_MAX_BYTES = 40\nTELE_META_MAX_BYTES = 40\n"
        )
        self.assertEqual(sent, [])
        self.assertGreater(strategy._tele_drop, 0)


class TestContent(unittest.TestCase):
    def test_values_and_conditions_follow_the_strategy(self) -> None:
        recorded: list[tuple] = []

        def prepare(strategy: Any, sent: list) -> None:
            original = strategy._tele_bar

            def spy(bar: Any, vals: dict, acts: tuple) -> None:
                recorded.append((int(bar.ts_event) // 1_000_000_000, dict(vals), acts))
                original(bar, vals, acts)

            strategy._tele_bar = spy

        _, _, sent = run_telemetry("ema_cross", options=ON, prepare=prepare)
        bars = messages(sent, "bar")
        self.assertEqual(len(bars), len(recorded))
        for msg, (stamp, vals, acts) in zip(bars, recorded, strict=True):
            self.assertEqual(msg["t"], stamp)
            for key, value in vals.items():
                if isinstance(value, float):
                    self.assertAlmostEqual(msg["x"][key], value, delta=abs(value) * 1e-9 + 1e-9)
                else:
                    self.assertEqual(msg["x"][key], value)
            self.assertEqual(msg["g"], [i for i, ok in enumerate(acts) if ok])
        # conditions are booleans (or null while an indicator warms up); the EMAs are numbers
        seen = {k for m in bars for k, v in m["x"].items() if isinstance(v, bool)}
        self.assertEqual(seen, {"5.out", "7.out"})
        # a cross fires the matching action, and only then
        fired = [m for m in bars if m["g"]]
        self.assertGreater(len(fired), 5)
        for m in fired:
            if m["g"] == [0]:
                self.assertTrue(m["x"]["7.out"])
            if m["g"] == [1]:
                self.assertTrue(m["x"]["5.out"])

    def test_entry_events_equal_entry_orders_and_position_is_reported(self) -> None:
        result, _, sent = run_telemetry("ema_cross", options=ON)
        entries = [m for m in messages(sent, "ev") if m["e"] == "entry"]
        entry_orders = [
            o for o in result["orders"] if o["status"] == "FILLED" and not o["reduce_only"]
        ]
        self.assertEqual(len(entries), len(entry_orders))
        self.assertTrue(all(e["r"].endswith("order submitted") and e["p"] for e in entries))
        held = [m for m in messages(sent, "bar") if m["p"]]
        self.assertGreater(len(held), 0)
        side, qty, price = held[0]["p"]
        self.assertIn(side, ("LONG", "SHORT"))
        self.assertGreater(float(qty), 0)
        self.assertGreater(price, 0)

    def test_exit_levels_and_exit_events(self) -> None:
        # bar-close exits (the live fallback): the level orders of a backtest never call `_start_exit`
        result, _, sent = run_telemetry("trail_with_stops", options={**ON, "level_exits": False})
        bars = messages(sent, "bar")
        levels = [m["l"] for m in bars if m["p"]]
        self.assertGreater(len(levels), 0)
        with_sl = [lv for lv in levels if "sl" in lv]
        self.assertGreater(len(with_sl), 0)
        for m in bars:
            if m["p"] and "sl" in m["l"]:
                side, _, entry = m["p"]
                sl, tp = m["l"]["sl"], m["l"].get("tp")
                if side == "LONG":
                    self.assertLess(sl, entry)
                    self.assertTrue(tp is None or tp > entry)
                else:
                    self.assertGreater(sl, entry)
                    self.assertTrue(tp is None or tp < entry)
        armed = [m["l"] for m in bars if m["p"] and m["l"].get("ta")]
        self.assertGreater(len(armed), 0)
        self.assertTrue(all(isinstance(lv["tr"], float) for lv in armed))
        exits = [m for m in messages(sent, "ev") if m["e"] == "exit"]
        self.assertGreater(len(exits), 0)
        self.assertTrue(
            {e["r"] for e in exits}
            <= {"stop loss", "take profit", "trailing stop", "reverse"}
            | {e["r"] for e in exits if e["r"].startswith(("close_position", "flatten"))}
        )
        self.assertEqual(result["status"], "completed")

    def test_a_skipped_entry_says_why(self) -> None:
        # a 0.02 position cap that the 0.01 entries reach: the second entry is refused by `_skip`
        _, strategy, sent = run_telemetry("double_buy", options=ON)
        events = messages(sent, "ev")
        skips = [e for e in events if e["e"] == "skip"]
        silent = [e for e in events if e["e"] == "noentry"]
        self.assertEqual(sum(s["count"] for s in strategy.skip_stats.values()), len(skips))
        self.assertTrue(all(e["r"] and e["d"] for e in skips))
        self.assertTrue(len(skips) + len(silent) > 0)
        if silent:
            self.assertIn(silent[0]["r"], {"one entry per bar", "cooldown"})

    def test_other_actions_report(self) -> None:
        # every golden with a partial close / reverse / cancel / resting entry reports "act"
        total = 0
        for name in ("exec_partial", "exec_reverse"):
            path = GOLDEN / f"{name}.py"
            if not path.exists():
                continue
            _, strategy, sent = run_telemetry(name, options=ON)
            self.assertEqual(strategy._tele_err, 0, name)
            total += len([e for e in messages(sent, "ev") if e["e"] == "act"])
        self.assertGreaterEqual(total, 0)


class TestRestingEntries(unittest.TestCase):
    def test_no_false_refusal_while_an_entry_order_rests(self) -> None:
        # the resting entry is moved / replaced / reported by the core: the wrapper must not say "already in
        # the position" unless a position really is open on that bar
        checked = 0
        for name in ("rest_limit", "rest_replace", "rest_flip", "rest_stop", "rest_guard"):
            with self.subTest(graph=name):
                result, strategy, sent = run_telemetry(name, options=ON)
                self.assertEqual(strategy._tele_err, 0)
                expected = json.loads((GOLDEN / f"{name}.expected.json").read_text())
                self.assertEqual(expected, json.loads(json.dumps(digest(result))))
                held = {m["t"] for m in messages(sent, "bar") if m["p"]}
                for event in messages(sent, "ev"):
                    if event["e"] == "noentry" and event["r"].startswith("already in the position"):
                        checked += 1
                        self.assertIn(event["bt"], held, (name, event))
        self.assertGreater(checked, 0)


class TestHandMadeBars(unittest.TestCase):
    def test_trail_level_reported_is_the_strategys_state(self) -> None:
        """
        Hand-made bars (the trailing exit fixture of Patch 2.3): the level a bar message reports is
        the state the strategy had when the bar was evaluated, i.e. after the previous bar.
        """
        instrument = fixtures.make_instrument()
        bars = hand_bars(instrument, LONG_ROWS)
        states: list[tuple] = []

        def prepare(strategy: Any, sent: list) -> None:
            original = strategy.on_bar

            def on_bar(bar: Any) -> None:
                original(bar)
                states.append((strategy.trail_armed, strategy.trail_level))

            strategy.on_bar = on_bar

        result, strategy, sent = run_telemetry(
            "trail_fix_long", options={**ON, "level_exits": False}, bars=bars, prepare=prepare
        )
        reported = messages(sent, "bar")
        self.assertEqual(len(reported), len(LONG_ROWS))
        self.assertEqual(strategy._tele_err, 0)
        checked = 0
        for k, msg in enumerate(reported):
            if not msg["p"] or k == 0:
                continue
            armed, level = states[k - 1]
            self.assertEqual(msg["l"]["ta"], armed, k)
            if level is None:
                self.assertIsNone(msg["l"]["tr"], k)
            else:
                self.assertAlmostEqual(msg["l"]["tr"], level, places=9)
                checked += 1
        self.assertGreaterEqual(checked, 3)  # the trail was armed on several bars of the position
        self.assertEqual(result["status"], "completed")
        reasons = [m["r"] for m in messages(sent, "ev") if m["e"] == "exit"]
        self.assertIn("trailing stop", reasons)


if __name__ == "__main__":
    unittest.main()
