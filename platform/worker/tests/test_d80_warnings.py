"""
Patch D80: a result says, in plain words, when the risk engine refused orders, when a position stayed open after refused
closing orders, and when the account went below zero. The reasons of refused orders are kept as a few counted rows,
never as one text per order (a run had 12,000 of them).

The reproduction is a realistic backtest in miniature: a made-up instrument (lot 1, maximum 500,000),
two market sells that fill (301,456 and 318,222), and a strategy that closes the 619,678 with ONE reduce-only order
(what compiler 29 did), which the risk engine refuses on every bar.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from platform_worker import fixtures, results, runner

from .test_golden_backtests import run_golden
from .test_trailing_exit import hand_bars

# a plain strategy written for this test: sells twice, then asks to close everything with one order, every bar
ONE_ORDER_CLOSE = """
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import BarType, InstrumentId, OrderSide
from nautilus_trader.trading import Strategy


class Cfg(StrategyConfig):
    def __new__(cls, *args, **kwargs):
        return super().__new__(
            cls, external_order_instrument_ids=[InstrumentId.from_str(kwargs["instrument_id"])]
        )

    def __init__(self, *, instrument_id, bar_type, **_kwargs):
        super().__init__()
        self.instrument_id = instrument_id
        self.bar_type = bar_type


class S(Strategy):
    def __init__(self, config):
        super().__init__(config)
        self.n = 0
        self.skip_stats = {}

    def on_start(self):
        self.subscribe_bars(BarType.from_str(self.config.bar_type))

    def on_bar(self, bar):
        self.n += 1
        instrument = self.cache.instrument(InstrumentId.from_str(self.config.instrument_id))
        if self.n in (2, 3):
            qty = 301456 if self.n == 2 else 318222
            self.submit_order(
                self.order_factory.market(instrument.id, OrderSide.SELL, instrument.make_qty(qty))
            )
        elif self.n >= 5:
            self.close_all_positions(instrument.id)  # one order for the whole position



def create_strategy(instrument_id, bar_type, options):
    return S(Cfg(instrument_id=instrument_id, bar_type=bar_type))
"""

DEMO = {"size_increment": "1", "max_quantity": "500000"}


def demo() -> Any:
    return fixtures.make_instrument("DEMOUSDT", **DEMO)


def run_one_order_close(
    rows: list[tuple[float, float, float, float]], balance: float, leverage: float = 100
) -> dict:
    instrument = demo()
    bars = hand_bars(instrument, rows)
    job = {
        "job_id": "d80",
        "code": ONE_ORDER_CLOSE,
        "code_origin": "custom",
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": balance,
        "leverage": leverage,
        "options": {},
    }
    return runner.execute(job, lambda phase, frac: None, instrument=instrument, bars=bars)


def rising(
    n: int, start: float = 60000.0, step: float = 0.01
) -> list[tuple[float, float, float, float]]:
    rows = []
    px = start
    for _ in range(n):
        nxt = round(px * (1 + step), 1)
        rows.append((px, nxt, px, nxt))
        px = nxt
    return rows


def codes(result: dict) -> list[str]:
    return [w["code"] for w in result["warnings"]]


class TestTheReproduction(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.result = run_one_order_close(rising(60), balance=1e9)

    def test_the_close_is_refused_and_the_position_stays_open(self) -> None:
        s = self.result["summary"]
        self.assertIsNotNone(s["open_position"])
        self.assertEqual(s["open_position"]["qty"], 619678)
        self.assertGreater(self.result["margin"]["denied_orders"], 50)

    def test_the_three_warnings_are_there_in_plain_words(self) -> None:
        self.assertEqual(
            codes(self.result),
            ["orders_refused", "open_position_close_refused", "equity_below_zero"],
        )
        by_code = {w["code"]: w["message"] for w in self.result["warnings"]}
        refused = by_code["orders_refused"]
        self.assertIn(
            "were refused by the trading rules of the test, not for lack of margin", refused
        )
        self.assertIn("QUANTITY_EXCEEDS_MAXIMUM", refused)
        self.assertIn("the order was bigger than the largest order the instrument allows", refused)
        self.assertIn("effective=619678", refused)  # the text of the first order refused
        self.assertIn(
            "A position of 619,678 was still open at the end",
            by_code["open_position_close_refused"],
        )
        self.assertIn("The account went below zero (lowest -", by_code["equity_below_zero"])
        self.assertIn("at the end -", by_code["equity_below_zero"])
        for w in self.result["warnings"]:
            self.assertEqual(w["severity"], "warning")

    def test_the_reasons_are_a_few_counted_rows(self) -> None:
        denied = self.result["denied"]
        self.assertEqual(denied["total"], self.result["margin"]["denied_orders"])
        self.assertEqual(denied["margin"], 0)
        self.assertEqual(denied["other"], denied["total"])
        self.assertEqual(denied["closing"], denied["total"])
        rows = denied["by_reason"]
        self.assertEqual([r["reason"] for r in rows], ["QUANTITY_EXCEEDS_MAXIMUM"])
        self.assertEqual(rows[0]["count"], denied["total"])
        self.assertTrue(
            rows[0]["example"].startswith("QUANTITY_EXCEEDS_MAXIMUM: effective=619678, max=500000")
        )
        self.assertLess(len(json.dumps(denied)), 600)

    def test_the_margin_counters_are_as_before(self) -> None:
        margin = self.result["margin"]
        self.assertEqual(
            set(margin),
            {
                "leverage",
                "sizing_applied",
                "peak_margin_used",
                "peak_margin_pct_of_start",
                "lowest_free_balance",
                "margin_denied_orders",
                "denied_orders",
            },
        )
        self.assertEqual(margin["margin_denied_orders"], 0)

    def test_the_old_ending_is_what_the_owner_saw(self) -> None:
        self.assertLess(self.result["summary"]["ending_equity"], 0)
        self.assertEqual(self.result["summary"]["trades"], 0)


class TestWhatWasNotWrong(unittest.TestCase):
    def test_a_normal_result_has_none_of_the_three_warnings(self) -> None:
        result = run_golden("ema_cross")
        self.assertEqual(result["warnings"], [])
        self.assertEqual(
            result["denied"], {"total": 0, "margin": 0, "other": 0, "closing": 0, "by_reason": []}
        )

    def test_margin_refusals_are_counted_as_before_and_are_not_the_new_warning(self) -> None:
        result = run_golden("ema_cross", starting_balance=30)  # not enough margin for 0.01 BTC
        margin = result["margin"]
        self.assertGreater(margin["margin_denied_orders"], 0)
        self.assertEqual(margin["margin_denied_orders"], margin["denied_orders"])
        self.assertEqual(result["denied"]["margin"], margin["margin_denied_orders"])
        self.assertEqual(result["denied"]["other"], 0)
        self.assertNotIn("orders_refused", codes(result))
        self.assertNotIn("open_position_close_refused", codes(result))

    def test_a_position_that_closed_later_has_no_open_position_warning(self) -> None:
        # refused closing orders, but nothing open at the end
        denied = {
            "total": 3,
            "margin": 0,
            "other": 3,
            "closing": 3,
            "by_reason": [
                {
                    "reason": "QUANTITY_EXCEEDS_MAXIMUM",
                    "count": 3,
                    "example": "QUANTITY_EXCEEDS_MAXIMUM: x",
                }
            ],
        }
        got = results.order_warnings(denied, None, 100.0, 90.0)
        self.assertEqual([w["code"] for w in got], ["orders_refused"])

    def test_open_at_the_end_without_refused_closing_orders_is_not_warned(self) -> None:
        # a position open at the end is normal on its own
        got = results.order_warnings(
            {"total": 0, "margin": 0, "other": 0, "closing": 0, "by_reason": []},
            {"qty": 5, "side": "LONG"},
            10_000.0,
            9_000.0,
        )
        self.assertEqual(got, [])


class TestTheFunctions(unittest.TestCase):
    def test_reasons_are_grouped_by_code_and_cut_to_five(self) -> None:
        denied = [(f"CODE_{i % 9}: n={i}", False) for i in range(50_000)]
        doc = results.denied_orders(denied)
        self.assertEqual(doc["total"], 50_000)
        self.assertEqual(len(doc["by_reason"]), results.MAX_DENIED_ROWS)
        self.assertEqual(doc["by_reason"][0]["count"], 5556)  # the most frequent first
        self.assertEqual(doc["by_reason"][0]["reason"], "CODE_0")
        self.assertLess(len(json.dumps(doc)), 1000)

    def test_the_example_is_the_first_text_and_is_cut(self) -> None:
        doc = results.denied_orders([("A: " + "x" * 500, True), ("A: second", True)])
        self.assertEqual(doc["by_reason"][0]["count"], 2)
        self.assertTrue(doc["by_reason"][0]["example"].startswith("A: xxx"))
        self.assertLessEqual(len(doc["by_reason"][0]["example"]), 200)

    def test_a_reason_without_a_colon_or_empty(self) -> None:
        doc = results.denied_orders([("TRADING_HALTED", False), ("", False)])
        self.assertEqual({r["reason"] for r in doc["by_reason"]}, {"TRADING_HALTED", "UNKNOWN"})

    def test_margin_codes_are_counted_apart(self) -> None:
        doc = results.denied_orders(
            [("NOTIONAL_EXCEEDS_FREE_BALANCE: a", False)] * 3
            + [("QUANTITY_EXCEEDS_MAXIMUM: b", True)] * 2
        )
        self.assertEqual((doc["total"], doc["margin"], doc["other"], doc["closing"]), (5, 3, 2, 2))

    def test_the_top_reason_of_the_warning_is_not_a_margin_one(self) -> None:
        doc = results.denied_orders(
            [("NOTIONAL_EXCEEDS_FREE_BALANCE: a", False)] * 9
            + [("QUANTITY_BELOW_MINIMUM: b", False)] * 2
        )
        text = results.order_warnings(doc, None, 1.0, 1.0)[0]["message"]
        self.assertIn("2 orders were refused", text)  # only the 2 that are not margin
        self.assertIn("QUANTITY_BELOW_MINIMUM (2 times)", text)
        self.assertNotIn("NOTIONAL_EXCEEDS", text)

    def test_singular_and_plural(self) -> None:
        one = results.denied_orders([("QUANTITY_EXCEEDS_MAXIMUM: z", True)])
        text = results.order_warnings(one, {"qty": 3}, 1.0, 1.0)
        self.assertIn("1 order was refused", text[0]["message"])
        self.assertIn("(1 time)", text[0]["message"])
        self.assertIn("1 order was refused when the strategy tried to close it", text[1]["message"])

    def test_below_zero_uses_the_lowest_or_the_ending_equity(self) -> None:
        low = results.order_warnings(None, None, 500.0, -20.5)
        self.assertEqual([w["code"] for w in low], ["equity_below_zero"])
        self.assertIn("lowest -20.50)", low[0]["message"])
        self.assertNotIn("at the end", low[0]["message"])
        end = results.order_warnings(None, None, -7.0, -7.0)
        self.assertIn("lowest -7.00, at the end -7.00", end[0]["message"])
        self.assertEqual(results.order_warnings(None, None, 0.0, 0.0), [])
        self.assertEqual(results.order_warnings(None, None, 5.0, 0.01), [])

    def test_result_warnings_keeps_the_old_calls_and_texts(self) -> None:
        skipped = {
            "total": 3,
            "by_reason": [{"reason": "size_below_min", "count": 3, "detail": "x"}],
        }
        self.assertEqual(
            results.result_warnings(skipped, 0, 0)[0]["code"], "no_trades_entries_skipped"
        )
        self.assertEqual(
            results.result_warnings(skipped, 3), results.result_warnings(skipped, 3, 0)
        )
        self.assertEqual(results.result_warnings({"total": 0, "by_reason": []}, 3), [])
        # the skipped-entry warning comes first, the new ones after it
        denied = results.denied_orders([("QUANTITY_EXCEEDS_MAXIMUM: z", True)])
        both = results.result_warnings(skipped, 3, 2, denied=denied)
        self.assertEqual([w["code"] for w in both], ["entries_skipped", "orders_refused"])


if __name__ == "__main__":
    unittest.main()
