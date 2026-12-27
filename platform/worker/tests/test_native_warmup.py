"""
Patch 2.4d-2: native higher-timeframe warm-up of a multi-timeframe strategy in a backtest.

The longer timeframes are seeded from their own klines before the period (instead of being built from
hours of base bars inside it), while during the run they are still built from the base series. What is
proved here, against the independent oracle of `test_multi_timeframe`:

* exactness of the cut-over: with the complete pre-history, every indicator of every timeframe holds the
  SAME value at every trigger bar from the start on as an uninterrupted run over all the data;
* the first aggregated bar after the native history is complete, aligned to its bucket and equal to the
  oracle's, and no bar is fed twice;
* a golden where the old warm-up inside the period is too short (a 1-hour EMA(50) over 41 hours): without
  history it never trades, with native history it does, and the trades are pinned;
* the fallback: a loader that cannot deliver changes nothing but a warning and `meta.native_warmup`.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any

from platform_worker import fixtures, native_history, runner
from platform_worker.results import iso
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import GOLDEN, digest
from .test_multi_timeframe import MIN_NS, aggregate, base_rows

HOUR_NS = 60 * MIN_NS


def iso_of(bar: Any) -> str:
    return iso(int(bar.ts_event))


def make_loader(all_bars: list[Any], *, full: bool = False) -> native_history.Loader:
    """
    A loader backed by the bars in memory: the longer timeframes are the oracle's complete buckets of
    the same bars. `full=True` asks for the whole history (every native bar, every base bar).
    """
    rows = base_rows(all_bars)
    cache: dict[int, list[tuple]] = {}

    def slot_rows(size: int, a: int, b: int) -> list[tuple]:
        agg = cache.setdefault(size, aggregate(rows, size, MIN_NS))
        return [r for r in agg if a <= r[0] <= b]

    def base_fn(a: int, b: int) -> list[Any]:
        return [x for x in all_bars if a <= int(x.ts_event) <= b]

    def load(plan: dict[str, Any], first_open: int) -> tuple[dict[str, Any] | None, str]:
        if full:
            plan = {
                **plan,
                "base_bars": 10**7,
                "slots": [{**s, "bars": 10**7} for s in plan["slots"]],
            }
        return native_history.build_payload(plan, first_open, base_fn, slot_rows)

    return load


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.instrument = fixtures.make_instrument()

    def module(self, name: str) -> Any:
        return load_strategy_module((GOLDEN / f"{name}.py").read_text())

    def job(self, name: str, bars: list[Any]) -> dict[str, Any]:
        return {
            "job_id": f"native-{name}",
            "code": (GOLDEN / f"{name}.py").read_text(),
            "instrument_id": str(self.instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": {},
        }

    def execute(
        self, name: str, bars: list[Any], loader: native_history.Loader | None
    ) -> dict[str, Any]:
        return runner.execute(
            self.job(name, bars),
            lambda phase, frac: None,
            instrument=self.instrument,
            bars=bars,
            native_loader=loader,
        )


class TestCutOver(Case):
    """
    Strategy level (history style, nothing trades): exact equality with an uninterrupted run.
    """

    K = 900  # the period starts after 900 one-minute bars (15 hours)

    def record(self, module: Any, run: Any) -> list[tuple]:
        seen: list[tuple] = []
        original = module.GraphStrategy._evaluate

        def spy(self: Any, bar: Any, trade: bool) -> None:
            seen.append(
                (
                    int(bar.ts_event),
                    tuple(float(i.value) if i.initialized else None for i in self._indicators),
                )
            )
            original(self, bar, trade)

        module.GraphStrategy._evaluate = spy
        try:
            run()
        finally:
            module.GraphStrategy._evaluate = original
        return seen

    def test_every_indicator_equals_an_uninterrupted_run(self) -> None:
        for name in ("mtf_trend_filter", "mtf_slow_trigger"):
            with self.subTest(graph=name):
                module = self.module(name)
                bars = fixtures.make_bars(self.instrument, 2500)
                bar_type = str(bars[0].bar_type)
                strategy_a = module.create_strategy(str(self.instrument.id), bar_type, {})
                first_open = int(bars[self.K - 1].ts_event)

                def whole() -> None:
                    for bar in bars:
                        strategy_a._process(bar, False)

                full = self.record(module, whole)

                strategy_b = module.create_strategy(str(self.instrument.id), bar_type, {})
                payload, message = make_loader(bars, full=True)(
                    strategy_b.native_plan(first_open), first_open
                )
                self.assertIsNotNone(payload, message)
                strategy_b.native_set(payload)
                strategy_b._native_prepare()
                self.assertIsNotNone(strategy_b._native)

                def native() -> None:
                    strategy_b._warm_feed(strategy_b._native_base)
                    for bar in bars[self.K :]:
                        strategy_b._process(bar, False)

                with_native = self.record(module, native)
                want = [r for r in full if r[0] > first_open]
                got = [r for r in with_native if r[0] > first_open]
                self.assertGreater(len(want), 100)
                self.assertEqual(len(got), len(want))
                for k, (g, w) in enumerate(zip(got, want, strict=True)):
                    self.assertEqual(g[0], w[0], k)
                    self.assertEqual(g[1], w[1], (k, g[0]))

    def test_first_aggregated_bar_continues_the_native_history(self) -> None:
        bars = fixtures.make_bars(self.instrument, 2500)
        on_boundary = next(k for k in range(850, 1000) if int(bars[k].ts_event) % HOUR_NS == 0)
        # mid-hour (53 base bars of the open 1-hour bucket are history) and exactly on a boundary
        for end in (self.K, on_boundary + 1):
            with self.subTest(history_bars=end):
                self.cut_over(bars, end)

    def cut_over(self, bars: list[Any], end: int) -> None:
        module = self.module("mtf_trend_filter")
        rows = base_rows(bars)
        strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        first_open = int(bars[end - 1].ts_event)
        payload, message = make_loader(bars)(strategy.native_plan(first_open), first_open)
        self.assertIsNotNone(payload, message)
        cut = {s: v["cut_ns"] for s, v in payload["slots"].items()}
        self.assertEqual(cut[3], first_open // HOUR_NS * HOUR_NS)
        self.assertEqual(cut[2], first_open // (15 * MIN_NS) * (15 * MIN_NS))
        calls: dict[int, list[tuple]] = {2: [], 3: []}
        for slot in (2, 3):
            original = getattr(module.GraphStrategy, f"_process_tf{slot}")

            def spy(self: Any, bar: Any, slot: int = slot, original: Any = original) -> None:
                calls[slot].append(
                    (
                        int(bar.ts_event),
                        float(bar.open),
                        float(bar.high),
                        float(bar.low),
                        float(bar.close),
                        float(bar.volume),
                    )
                )
                original(self, bar)

            setattr(module.GraphStrategy, f"_process_tf{slot}", spy)
        strategy.native_set(payload)
        strategy._native_prepare()
        strategy._warm_feed(strategy._native_base)
        history = {s: len(c) for s, c in calls.items()}
        for bar in bars[end:]:
            strategy._process(bar, False)
        for slot, size in ((2, 15 * MIN_NS), (3, HOUR_NS)):
            oracle = aggregate(rows, size, MIN_NS)
            seen = calls[slot]
            stamps = [c[0] for c in seen]
            # every bar once, in order, no gap: the native history, then the built bars
            self.assertEqual(stamps, sorted(set(stamps)), slot)
            self.assertTrue(all(b - a == size for a, b in zip(stamps, stamps[1:], strict=False)))
            self.assertEqual(stamps[history[slot] - 1], cut[slot], slot)
            built = seen[history[slot] :]
            self.assertEqual(built[0][0], cut[slot] + size, slot)
            want = {r[0]: r for r in oracle}
            for c in seen:  # native and built bars alike equal the oracle's complete buckets
                self.assertEqual(c, want[c[0]], (slot, c[0]))

    def test_a_start_inside_a_bucket_drops_that_partial_bucket_as_before(self) -> None:
        # no native history for the open bucket: the aggregator's rule of Patch 2.4d-1 still holds
        module = self.module("mtf_trend_filter")
        bars = fixtures.make_bars(self.instrument, 400)
        strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        seen: list[int] = []
        original = module.GraphStrategy._process_tf3

        def spy(self: Any, bar: Any) -> None:
            seen.append(int(bar.ts_event))
            original(self, bar)

        module.GraphStrategy._process_tf3 = spy
        first_mid = next(i for i, b in enumerate(bars) if (int(b.ts_event) - MIN_NS) % HOUR_NS)
        for bar in bars[first_mid:]:
            strategy._process(bar, False)
        self.assertTrue(seen)
        self.assertGreater(seen[0] - int(bars[first_mid].ts_event), 0)
        self.assertEqual(seen[0] % HOUR_NS, 0)
        # the first (partial) bucket produced nothing: the first bar ends a full hour after its start
        self.assertGreaterEqual(seen[0] - (int(bars[first_mid].ts_event) - MIN_NS), HOUR_NS)

    def test_a_bad_payload_changes_nothing(self) -> None:
        module = self.module("mtf_trend_filter")
        bars = fixtures.make_bars(self.instrument, 1200)
        first_open = int(bars[899].ts_event)
        for broken in (
            lambda p: p["slots"][3].update(bars=p["slots"][3]["bars"][:2]),  # too few klines
            lambda p: p["slots"][3].update(cut_ns=p["slots"][3]["cut_ns"] + 1),  # off the grid
            lambda p: p["slots"][3]["bars"].pop(2),  # a hole
            lambda p: p["slots"].pop(2),  # a timeframe missing
        ):
            strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
            payload, _ = make_loader(bars)(strategy.native_plan(first_open), first_open)
            broken(payload)
            strategy.native_set(payload)
            strategy._native_prepare()
            self.assertIsNone(strategy._native)
            self.assertEqual(strategy._warm_bars(), module.WARMUP_BARS + 5)

        class Clock:
            def timestamp_ns(self) -> int:
                return first_open + 5 * MIN_NS

        class Timed(module.GraphStrategy):
            clock = property(lambda self: Clock())

        config = module.GraphStrategyConfig(
            instrument_id=str(self.instrument.id), bar_type=str(bars[0].bar_type)
        )
        strategy = Timed(config)
        payload, _ = make_loader(bars)(strategy.native_plan(first_open), first_open)
        strategy.native_set(payload)
        strategy._native_prepare()
        self.assertIsNotNone(strategy._native)
        # the history reaches back to the first cut-over (up to 59 minutes) instead of 419 bars
        self.assertLess(strategy._warm_bars(), module.WARMUP_BARS)
        self.assertGreaterEqual(
            strategy._warm_bars(), (first_open + 5 * MIN_NS - strategy._native_cuts[3]) // MIN_NS
        )


class TestBacktest(Case):
    def test_trading_can_start_at_the_beginning_of_the_period(self) -> None:
        bars = fixtures.make_bars(self.instrument, 2500)
        period = bars[900:]
        old = self.execute("mtf_trend_filter", period, None)
        new = self.execute("mtf_trend_filter", period, make_loader(bars))
        self.assertEqual(new["status"], "completed")
        self.assertTrue(new["meta"]["native_warmup"]["used"])
        self.assertNotIn("native_warmup", old["meta"])
        # the reported period is the requested one, not the history
        self.assertEqual(new["summary"]["bars"], len(period))
        self.assertEqual(new["summary"]["period_start"], old["summary"]["period_start"])
        self.assertEqual(new["warnings"], old["warnings"])
        # the old warm-up inside the period (419 base bars) is not needed any more
        first_old = old["trades"][0]["entry_time"]
        first_new = new["trades"][0]["entry_time"]
        self.assertLessEqual(first_new, first_old)

    def test_same_trades_as_an_uninterrupted_run_when_its_warmup_was_complete(self) -> None:
        """
        Parity with the aggregated warm-up. The uninterrupted run over all the data warms up on aggregated
        bars; a run that starts later with the complete native history in front of it sees exactly the same
        signals. It begins flat while the uninterrupted run may hold a position, so the first trade can
        differ; from the first trade both runs have in common, every trade is identical to the end.
        """
        for name in ("mtf_trend_filter", "mtf_slow_trigger"):
            with self.subTest(graph=name):
                bars = fixtures.make_bars(self.instrument, 2500)
                whole = self.execute(name, bars, None)
                self.assertGreater(whole["summary"]["trades"], 3)
                new = self.execute(name, bars[900:], make_loader(bars, full=True))
                self.assertTrue(new["meta"]["native_warmup"]["used"])

                def key(t: dict) -> tuple:
                    return (
                        t["side"],
                        t["entry_time"],
                        t["entry_price"],
                        t["exit_time"],
                        t["exit_price"],
                        t["pnl"],
                    )

                old_keys = [key(t) for t in whole["trades"]]
                new_keys = [key(t) for t in new["trades"]]
                first = next(i for i, k in enumerate(new_keys) if k in old_keys)
                self.assertLessEqual(first, 2)  # in step again within the first trades
                self.assertGreater(len(new_keys) - first, 3)
                self.assertEqual(new_keys[first:], old_keys[old_keys.index(new_keys[first]) :])

    def test_without_a_loader_or_with_a_failing_one_the_run_is_the_old_one(self) -> None:
        bars = fixtures.make_bars(self.instrument, 2500)
        period = bars[900:]
        old = self.execute("mtf_trend_filter", period, None)

        def failing(plan: dict, first_open: int) -> tuple[None, str]:
            return None, "1-HOUR: 0 contiguous klines, 6 needed"

        def broken(plan: dict, first_open: int) -> tuple[None, str]:
            raise RuntimeError("catalog unreadable")

        for loader, text in ((failing, "0 contiguous"), (broken, "catalog unreadable")):
            res = self.execute("mtf_trend_filter", period, loader)
            self.assertEqual(digest(res), digest(old))
            self.assertFalse(res["meta"]["native_warmup"]["used"])
            self.assertIn(text, res["meta"]["native_warmup"]["message"])
            self.assertEqual(res["warnings"][-1]["code"], "native_warmup_unavailable")

    def test_single_timeframe_strategies_are_untouched(self) -> None:
        bars = fixtures.make_bars(self.instrument, 1500)
        calls: list[int] = []

        def loader(plan: dict, first_open: int) -> tuple[None, str]:
            calls.append(1)
            return None, ""

        res = self.execute("ema_cross", bars, loader)
        self.assertEqual(calls, [])
        self.assertNotIn("native_warmup", res["meta"])

    def test_the_old_warmup_too_short_golden(self) -> None:
        """
        A 1-hour EMA(50) filter needs 50 hours; the period has 41.7. Without history the filter is never
        ready, so nothing trades; with the native 1-hour klines of the 60 hours before it, it does.
        """
        pre = 3600
        bars = fixtures.make_bars(self.instrument, pre + 2500)
        period = bars[pre:]
        old = self.execute("mtf_native_warmup", period, None)
        self.assertEqual(old["summary"]["trades"], 0)
        new = self.execute("mtf_native_warmup", period, make_loader(bars))
        self.assertTrue(new["meta"]["native_warmup"]["used"], new["meta"]["native_warmup"])
        self.assertGreater(new["summary"]["trades"], 3)
        self.assertEqual(new["summary"]["bars"], 2500)
        actual = digest(new)
        path = GOLDEN / "mtf_native_warmup.expected.json"
        if os.environ.get("UPDATE_GOLDEN") == "1":
            path.write_text(json.dumps(actual, indent=1) + "\n")
        self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))
        # the same trades as a run that saw all the data: every entry from the start on is one the
        # uninterrupted run makes too, once both hold a position of the same side
        whole = self.execute("mtf_native_warmup", bars, None)
        start = new["summary"]["period_start"]
        later = [t for t in whole["trades"] if t["entry_time"] >= start]
        self.assertGreater(len(later), 3)
        common = {(t["side"], t["entry_time"], t["entry_price"]) for t in later} & {
            (t["side"], t["entry_time"], t["entry_price"]) for t in new["trades"]
        }
        self.assertGreater(len(common), 3)


class TestCatalogLoader(Case):
    """
    The default loader against a real Parquet catalog (what a production backtest uses).
    """

    def write_catalog(
        self,
        path: str,
        bars: list[Any],
        longer: tuple[str, ...] = ("15-MINUTE", "1-HOUR"),
        longer_from: list[Any] | None = None,
    ) -> None:
        from nautilus_trader.model import Bar, BarType, Price, Quantity
        from nautilus_trader.persistence import ParquetDataCatalog

        catalog = ParquetDataCatalog(path)
        catalog.write_instruments([self.instrument])
        catalog.write_bars(bars)
        sizes = {"15-MINUTE": 15 * MIN_NS, "1-HOUR": HOUR_NS}
        for name in longer:
            bar_type = BarType.from_str(f"{self.instrument.id}-{name}-LAST-EXTERNAL")
            catalog.write_bars(
                [
                    Bar(
                        bar_type,
                        Price(o, 2),
                        Price(h, 2),
                        Price(lo, 2),
                        Price(c, 2),
                        Quantity(v, self.instrument.size_precision),
                        ts,
                        ts,
                    )
                    for ts, o, h, lo, c, v in aggregate(
                        base_rows(longer_from or bars), sizes[name], MIN_NS
                    )
                ]
            )

    def catalog_job(self, name: str, bars: list[Any], start: int) -> dict[str, Any]:
        return {**super().job(name, bars), "start": iso(start), "end": iso(int(bars[-1].ts_event))}

    def test_the_catalog_run_equals_the_injected_run(self) -> None:
        import tempfile

        bars = fixtures.make_bars(self.instrument, 2500)
        start = (
            int(bars[900].ts_event) - MIN_NS
        )  # the open of bars[900]... the period is bars[900:]
        with tempfile.TemporaryDirectory() as tmp:
            self.write_catalog(tmp, bars)
            result = runner.execute(
                self.catalog_job("mtf_trend_filter", bars, start + MIN_NS),
                lambda p, f: None,
                catalog_path=tmp,
            )
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["meta"]["native_warmup"]["used"], result["meta"]["native_warmup"])
        self.assertEqual(result["summary"]["bars"], len(bars) - 900)
        injected = self.execute("mtf_trend_filter", bars[900:], make_loader(bars))
        self.assertEqual(digest(result)["trades"], digest(injected)["trades"])
        self.assertEqual(result["warnings"], injected["warnings"])

    def test_missing_hour_klines_fall_back_with_a_warning(self) -> None:
        import tempfile

        bars = fixtures.make_bars(self.instrument, 2500)
        with tempfile.TemporaryDirectory() as tmp:
            self.write_catalog(tmp, bars, longer=("15-MINUTE",))
            result = runner.execute(
                self.catalog_job("mtf_trend_filter", bars, int(bars[900].ts_event)),
                lambda p, f: None,
                catalog_path=tmp,
            )
        info = result["meta"]["native_warmup"]
        self.assertFalse(info["used"])
        self.assertIn("1-HOUR", info["message"])
        self.assertEqual(result["warnings"][-1]["code"], "native_warmup_unavailable")
        plain = self.execute("mtf_trend_filter", bars[900:], None)
        self.assertEqual(digest(result)["trades"], digest(plain)["trades"])

    def test_a_hole_in_the_base_bars_before_the_start_is_not_papered_over(self) -> None:
        import tempfile

        bars = fixtures.make_bars(self.instrument, 2500)
        holey = [b for k, b in enumerate(bars) if k != 880]  # 20 minutes before the start
        with tempfile.TemporaryDirectory() as tmp:
            self.write_catalog(tmp, holey, longer_from=bars)
            result = runner.execute(
                self.catalog_job("mtf_trend_filter", bars, int(bars[900].ts_event)),
                lambda p, f: None,
                catalog_path=tmp,
            )
        info = result["meta"]["native_warmup"]
        self.assertFalse(info["used"])
        self.assertIn("base bars missing", info["message"])


class TestPayloadBuilder(unittest.TestCase):
    def rows(self, size: int, closes: list[int]) -> list[tuple]:
        return [(c, 1.0, 2.0, 0.5, 1.5, 3.0) for c in closes]

    def test_longest_run_ends_at_the_cut_and_has_no_hole(self) -> None:
        size = HOUR_NS
        closes = [h * size for h in (1, 2, 3, 5, 6, 7, 8)]  # a hole before 5
        run = native_history.longest_run(self.rows(size, closes), 8 * size, size, 10)
        self.assertEqual([r[0] // size for r in run], [5, 6, 7, 8])
        run = native_history.longest_run(self.rows(size, closes), 8 * size, size, 2)
        self.assertEqual([r[0] // size for r in run], [7, 8])
        self.assertEqual(native_history.longest_run(self.rows(size, closes), 4 * size, size, 3), [])
        self.assertEqual(native_history.longest_run([], 4 * size, size, 3), [])

    def plan(self, need: int = 3, cut: int = 10 * HOUR_NS) -> dict[str, Any]:
        return {
            "base_ns": MIN_NS,
            "base_bars": 5,
            "slots": [
                {"slot": 2, "step_ns": HOUR_NS, "need": need, "bars": need + 2, "cut_ns": cut}
            ],
        }

    class Bar:
        def __init__(self, ts: int) -> None:
            self.ts_event = ts

    def test_missing_klines_or_base_bars_mean_no_payload(self) -> None:
        cut = 10 * HOUR_NS
        full = self.rows(HOUR_NS, [h * HOUR_NS for h in range(1, 11)])
        base_all = [self.Bar(t) for t in range(cut - 5 * HOUR_NS, cut + 1, MIN_NS)]

        def slot_rows(size: int, a: int, b: int) -> list[tuple]:
            return [r for r in full if a <= r[0] <= b]

        def base_rows_fn(a: int, b: int) -> list[Any]:
            return [x for x in base_all if a <= x.ts_event <= b]

        payload, message = native_history.build_payload(
            self.plan(), cut + 20 * MIN_NS, base_rows_fn, slot_rows
        )
        self.assertIsNone(payload)  # base bars after the cut-over do not exist in this fake
        self.assertIn("base bars missing", message)
        payload, message = native_history.build_payload(self.plan(), cut, base_rows_fn, slot_rows)
        self.assertIsNotNone(payload, message)
        self.assertEqual(len(payload["slots"][2]["bars"]), 5)
        self.assertEqual(payload["slots"][2]["cut_ns"], cut)
        self.assertTrue(payload["base"])
        payload, message = native_history.build_payload(
            self.plan(need=20), cut, base_rows_fn, slot_rows
        )
        self.assertIsNone(payload)
        self.assertIn("1-HOUR", message)
        self.assertIn("needed", message)

    def test_warnings_only_when_the_history_was_not_used(self) -> None:
        self.assertEqual(native_history.warnings_for(None), [])
        self.assertEqual(native_history.warnings_for({"used": True, "message": ""}), [])
        out = native_history.warnings_for({"used": False, "message": "why"})
        self.assertEqual(out[0]["code"], "native_warmup_unavailable")
        self.assertIn("why", out[0]["message"])


if __name__ == "__main__":
    unittest.main()


class TestRestoredState(Case):
    """
    Patch D7 with native warm-up: a restored Counter must survive every outage the aggregated warm-up
    bridged. The native history is used only when it reaches the stored bar.
    """

    def stored(self, name: str, bars: list[Any], upto: int) -> tuple[Any, dict]:
        module = self.module(name)
        first = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        for bar in bars[:upto]:
            first._process(bar, False)
        state = first.export_state()
        self.assertIsNotNone(state)
        return module, state

    def prepared(self, module: Any, state: dict, bars: list[Any], first_end: int) -> Any:
        strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        self.assertTrue(strategy.import_state(state))
        first_open = int(bars[first_end - 1].ts_event)
        payload, message = make_loader(bars)(strategy.native_plan(first_open), first_open)
        self.assertIsNotNone(payload, message)
        strategy.native_set(payload)
        strategy._native_prepare()
        return strategy

    def test_a_long_outage_keeps_the_aggregated_warmup_base_trigger(self) -> None:
        bars = fixtures.make_bars(self.instrument, 4500)
        module, state = self.stored("mtf_native_state", bars, 300)
        strategy = self.prepared(module, state, bars, 3600)  # a 55 h outage, native window ~1 h
        self.assertIsNone(strategy._native)
        self.assertEqual(strategy._pst_ts, state["ts"])  # the restored state is untouched
        strategy._warm_feed(bars[:3600])  # the aggregated history overlaps the stored bar
        self.assertEqual(strategy._pst_ts, 0)
        self.assertTrue(strategy._pst_held)  # so the restored count was kept, as in 2.4d-1

    def test_a_short_outage_uses_the_native_history_base_trigger(self) -> None:
        bars = fixtures.make_bars(self.instrument, 4500)
        module, state = self.stored("mtf_native_state", bars, 3570)
        strategy = self.prepared(module, state, bars, 3600)
        self.assertIsNotNone(strategy._native)
        before = state["blocks"]
        strategy._warm_feed(strategy._native_base)
        for bar in bars[3600:3900]:
            strategy._process(bar, False)
        self.assertEqual(
            strategy._pst_ts, 0
        )  # the history overlapped the stored bar: state continued
        self.assertNotEqual(strategy.export_state()["blocks"], None)
        self.assertIsNotNone(before)

    def test_longer_timeframe_trigger(self) -> None:
        bars = fixtures.make_bars(self.instrument, 2500)
        module, state = self.stored("mtf_native_state_slow", bars, 300)
        self.assertIsNone(
            self.prepared(module, state, bars, 2000)._native
        )  # outage > native klines
        module, state = self.stored("mtf_native_state_slow", bars, 1960)
        self.assertIsNotNone(self.prepared(module, state, bars, 2000)._native)

    def test_without_a_stored_state_the_native_history_is_used(self) -> None:
        bars = fixtures.make_bars(self.instrument, 4500)
        module = self.module("mtf_native_state")
        strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        first_open = int(bars[3599].ts_event)
        payload, _ = make_loader(bars)(strategy.native_plan(first_open), first_open)
        strategy.native_set(payload)
        strategy._native_prepare()
        self.assertIsNotNone(strategy._native)

    def test_native_bars_are_never_fed_after_a_live_bar(self) -> None:
        module = self.module("mtf_trend_filter")
        bars = fixtures.make_bars(self.instrument, 2500)
        strategy = module.create_strategy(str(self.instrument.id), str(bars[0].bar_type), {})
        first_open = int(bars[899].ts_event)
        payload, _ = make_loader(bars)(strategy.native_plan(first_open), first_open)
        strategy.native_set(payload)
        strategy._native_prepare()
        strategy._process(bars[1500], True)  # a live bar arrives before the history answer
        calls: list[int] = []
        original = module.GraphStrategy._process_tf3

        def spy(self: Any, bar: Any) -> None:
            calls.append(int(bar.ts_event))
            original(self, bar)

        module.GraphStrategy._process_tf3 = spy
        fed = strategy._warm_feed([b for b in bars[:899]])
        self.assertEqual(calls, [])
        self.assertEqual(strategy._agg_from, {})
        self.assertIsNone(strategy._native)
        self.assertEqual(fed, 899)
