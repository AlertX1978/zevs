"""
Patch D80: the job file's `market_max_qty` (Bybit's largest market order, put there by the API from the instrument
registry) reaches a compiled strategy as the option `max_market_qty`.

A job without it, a job of custom code, and a figure that makes no sense leave the strategy exactly as it was.
"""

from __future__ import annotations

import unittest
from typing import Any

from platform_worker import fixtures, runner

from .test_golden_backtests import GOLDEN

SMALL = 0.005  # the BTC-like fixture trades 0.01 per order


def run(job_extra: dict[str, Any], origin: str = "compiled") -> dict:
    instrument = fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, 1500)
    job = {
        "job_id": "d80-option",
        "code": (GOLDEN / "ema_cross.py").read_text(),
        "code_origin": origin,
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": {},
        **job_extra,
    }
    return runner.execute(job, lambda phase, frac: None, instrument=instrument, bars=bars)


def sizes(result: dict) -> set[float]:
    return {o["qty"] for o in result["orders"] if not o["reduce_only"]}


class TestTheJobOption(unittest.TestCase):
    def test_the_figure_cuts_the_entries_of_a_compiled_strategy(self) -> None:
        plain = run({})
        self.assertEqual(sizes(plain), {0.01})
        cut = run({"market_max_qty": SMALL})
        self.assertEqual(sizes(cut), {SMALL})
        self.assertTrue(all(o["qty"] <= SMALL for o in cut["orders"]))
        self.assertEqual(cut["denied"]["total"], 0)

    def test_a_job_without_it_is_unchanged(self) -> None:
        a = run({})
        b = run({"market_max_qty": None})
        self.assertEqual(a["orders"], b["orders"])
        self.assertEqual(a["summary"]["net_pnl"], b["summary"]["net_pnl"])

    def test_a_figure_above_the_instruments_maximum_changes_nothing(self) -> None:
        a = run({})
        b = run({"market_max_qty": 1_000_000})
        self.assertEqual(a["orders"], b["orders"])
        self.assertEqual(a["trades"], b["trades"])

    def test_nonsense_is_ignored(self) -> None:
        base = run({})["orders"]
        for bad in (0, -1, True, "0.005", float("nan"), [1]):
            with self.subTest(value=bad):
                self.assertEqual(run({"market_max_qty": bad})["orders"], base)

    def test_custom_code_never_gets_it(self) -> None:
        # a custom strategy's create_strategy may not know the option: it is never passed
        seen: dict[str, Any] = {}
        original = runner.load_strategy_module

        def spy(code: str) -> Any:
            module = original(code)
            real = module.create_strategy

            def wrapped(instrument_id: str, bar_type: str, options: dict) -> Any:
                seen.update(options)
                return real(instrument_id, bar_type, options)

            module.create_strategy = wrapped
            return module

        runner.load_strategy_module = spy  # type: ignore[assignment]
        try:
            run({"market_max_qty": SMALL}, origin="custom")
        finally:
            runner.load_strategy_module = original  # type: ignore[assignment]
        self.assertNotIn("max_market_qty", seen)


if __name__ == "__main__":
    unittest.main()
