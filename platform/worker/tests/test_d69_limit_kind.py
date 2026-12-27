"""
Patch D69: a trade opened or closed by a resting LIMIT order says so in a Realistic result.

`entry_kind` / `exit_kind` is `limit` and `entry_reference` / `exit_reference` is the limit price (the order fills at
that price: the fill model prices market orders only). Until D69 such a trade had `null` there, which looked like
missing data. No price, fill, profit or count changes.
"""

from __future__ import annotations

import unittest
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest import mock

from platform_worker import fixtures, realistic, runner

from .test_d64_realistic import job_of, mark_rows, reader_of
from .test_d65_trade_fields import fill, trade

LABELS = ("entry_kind", "exit_kind", "entry_reference", "exit_reference")


def fake_order(order_type: str, price: str, filled: str = "1") -> SimpleNamespace:
    return SimpleNamespace(
        order_type=f"OrderType.{order_type}",
        price=SimpleNamespace(as_decimal=lambda: Decimal(price)),
        filled_qty=SimpleNamespace(as_decimal=lambda: Decimal(filled)),
    )


def annotate_with(
    orders: dict[str, SimpleNamespace], fills: list[dict], trades: list[dict]
) -> list[dict]:
    cache = SimpleNamespace(order=lambda cid: orders.get(str(cid)))
    fake = SimpleNamespace(
        fill_model=SimpleNamespace(
            fills={f["oid"]: f for f in fills}, strategy=SimpleNamespace(cache=cache)
        )
    )
    realistic.Context.annotate(fake, trades)  # type: ignore[arg-type]
    return trades


class TestTheLabelOfALimitFill(unittest.TestCase):
    def test_a_limit_entry_and_a_limit_exit_are_labelled_with_the_limit_price(self) -> None:
        orders = {"o1": fake_order("LIMIT", "99.9"), "c1": fake_order("LIMIT", "101.5")}
        (t,) = annotate_with(orders, [], [trade("LONG", "o1", "c1", 0, 60)])
        self.assertEqual((t["entry_kind"], t["entry_reference"]), ("limit", 99.9))
        self.assertEqual((t["exit_kind"], t["exit_reference"]), ("limit", 101.5))
        self.assertIsNone(t["exit_reason"])

    def test_a_limit_entry_with_a_market_exit_keeps_the_exit_as_it_was(self) -> None:
        orders = {"o1": fake_order("LIMIT", "99.9")}
        fills = [fill("c1", 60.0, False, True, 99.0, reason="stop loss (mark 1 s)")]
        (t,) = annotate_with(orders, fills, [trade("LONG", "o1", "c1", 0, 60)])
        self.assertEqual((t["entry_kind"], t["entry_reference"]), ("limit", 99.9))
        self.assertEqual((t["exit_kind"], t["exit_reference"]), ("stop", 99.0))
        self.assertEqual(t["exit_reason"], "stop loss (mark 1 s)")

    def test_a_priced_order_is_never_relabelled(self) -> None:
        # the fill model's record wins, even when the cache has a limit order of that id
        orders = {"o1": fake_order("LIMIT", "1.0"), "c1": fake_order("LIMIT", "2.0")}
        fills = [fill("o1", 0.0, True, False, 100.0), fill("c1", 60.0, False, True, 101.0)]
        (t,) = annotate_with(orders, fills, [trade("LONG", "o1", "c1", 0, 60)])
        self.assertEqual(
            (t["entry_kind"], t["entry_reference"], t["exit_kind"], t["exit_reference"]),
            ("candle_close", 100.0, "stop", 101.0),
        )

    def test_only_a_filled_limit_order_counts(self) -> None:
        for order, why in (
            (fake_order("STOP_MARKET", "5"), "another type"),
            (fake_order("LIMIT", "5", filled="0"), "never filled"),
            (fake_order("LIMIT", "0"), "no price"),
            (None, "no such order"),
        ):
            orders = {"o1": order} if order is not None else {}
            (t,) = annotate_with(orders, [], [trade("LONG", "o1", "c1", 0, 60)])
            self.assertEqual((t["entry_kind"], t["entry_reference"]), (None, None), why)
            self.assertEqual((t["exit_kind"], t["exit_reference"]), (None, None), why)

    def test_a_cache_that_fails_leaves_the_label_empty(self) -> None:
        def boom(_cid: object) -> None:
            raise RuntimeError("cache gone")

        fake = SimpleNamespace(
            fill_model=SimpleNamespace(
                fills={}, strategy=SimpleNamespace(cache=SimpleNamespace(order=boom))
            )
        )
        trades = [trade("LONG", "o1", "c1", 0, 60)]
        realistic.Context.annotate(fake, trades)  # type: ignore[arg-type]
        self.assertEqual((trades[0]["entry_kind"], trades[0]["exit_kind"]), (None, None))

    def test_the_fill_model_without_a_strategy_labels_nothing(self) -> None:
        fake = SimpleNamespace(fill_model=SimpleNamespace(fills={}))
        trades = [trade("LONG", "o1", "c1", 0, 60)]
        realistic.Context.annotate(fake, trades)  # type: ignore[arg-type]
        self.assertEqual((trades[0]["entry_kind"], trades[0]["entry_reference"]), (None, None))


class TestARealRunWithLimitEntries(unittest.TestCase):
    def run_golden(self, name: str, plain: bool) -> dict[str, Any]:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 1500)
        marks = mark_rows(
            [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
        )
        job = job_of(name, instrument, bars, limit_fill="through")
        original = realistic.Context.annotate

        def without_limit_labels(ctx: realistic.Context, trades: list[dict]) -> None:
            # the same run as before D69: the fill model has no strategy to look the order types up in
            held = ctx.fill_model.strategy
            ctx.fill_model.strategy = None
            try:
                original(ctx, trades)
            finally:
                ctx.fill_model.strategy = held

        with mock.patch.object(
            realistic.Context, "annotate", without_limit_labels if plain else original
        ):
            return runner.execute(
                job,
                lambda *_: None,
                instrument=instrument,
                bars=bars,
                mark_reader=reader_of(marks),
            )

    def test_limit_entries_are_labelled_and_nothing_else_changes(self) -> None:
        labelled_total = 0
        for name in ("rest_limit", "rest_limit_short"):
            now, before = self.run_golden(name, False), self.run_golden(name, True)
            self.assertEqual(now["status"], "completed", name)
            self.assertEqual(now["summary"], before["summary"], name)
            self.assertEqual(now["orders"], before["orders"], name)
            self.assertEqual(len(now["trades"]), len(before["trades"]), name)
            filled = {
                o["avg_price"]
                for o in now["orders"]
                if o["type"] == "LIMIT" and o["status"] == "FILLED"
            }
            for new, old in zip(now["trades"], before["trades"], strict=True):
                self.assertEqual(
                    {k: v for k, v in new.items() if k not in LABELS},
                    {k: v for k, v in old.items() if k not in LABELS},
                    name,
                )
                if new["entry_kind"] == "limit":
                    labelled_total += 1
                    self.assertIsNone(old["entry_kind"], name)
                    self.assertEqual(new["entry_reference"], new["entry_price"], name)
                    self.assertIn(new["entry_reference"], filled, name)
                else:
                    self.assertEqual(
                        (new["entry_kind"], new["entry_reference"]),
                        (old["entry_kind"], old["entry_reference"]),
                        name,
                    )
                self.assertEqual(
                    (new["exit_kind"], new["exit_reference"]),
                    (old["exit_kind"], old["exit_reference"]),
                    name,
                )
        self.assertGreater(labelled_total, 3)


if __name__ == "__main__":
    unittest.main()
