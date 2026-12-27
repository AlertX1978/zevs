"""
Patch D77: which keys of a strategy get a series in the Monitor service (chosen from the block table, in table
order, up to `SERIES_KEYS`), the compact storage of the points, and that the answers for the keys that were kept
before are the same as before. The table is a synthetic one of a big strategy: 80 outputs, a table
cut to 40 rows, colliding 40-character labels, a Kronos block, nulls on the first bar.
"""

from __future__ import annotations

import tracemalloc
import unittest
from typing import Any

from dashboard import telemetry
from dashboard.telemetry import TelemetryBook

from .test_telemetry import NOW, SID, apply, bar, meta

PORTS = ["poc", "vah", "val", "dist", "prev_poc", "prev_vah", "prev_val"]


def wide_meta_doc(sid: str = SID) -> dict[str, Any]:
    """40 table rows: 7 volume-profile outputs with colliding cut labels, 5 Kronos, the rest `ind` / cond."""
    rows: list[dict[str, Any]] = [
        {"k": "0.out", "c": "cond", "l": "Calculus Signal", "n": "calculus", "p": "osc", "o": []}
    ]
    for port in PORTS:
        rows.append(
            {
                "k": f"2.{port}",
                "c": "ind",
                "l": "Volume Profile POC (100,245) Value area"[:40],
                "n": "volume_profile_poc",
                "p": "osc" if port == "dist" else "price",
                "o": [],
            }
        )
    for i in range(3, 25):
        rows.append(
            {
                "k": f"{i}.value",
                "c": "ind" if i % 2 else "cond",
                "l": f"Block {i}",
                "n": "ema",
                "p": "price",
                "o": [],
            }
        )
    for port in ("close", "high", "low", "pct", "spread"):
        rows.append(
            {
                "k": f"35.{port}",
                "c": "ind",
                "l": f"Kronos forecast (96,6) {port}"[:40],
                "n": "kronos_forecast",
                "p": "price",
                "o": [],
            }
        )
    out = meta(0, sid)
    out["b"] = rows[:40]
    out["bs"] = 300
    return out


def wide_bar(
    t: float, meta_doc: dict[str, Any], first: bool = False, sid: str = SID
) -> dict[str, Any]:
    out = bar(t, strategy=sid)
    x: dict[str, Any] = {}
    for row in meta_doc["b"]:
        x[row["k"]] = None if (first and row["k"].startswith("2.prev_")) else 100.0 + len(x) + t % 3
    for n in range(40, 80):  # outputs the cut table does not name
        x[f"{n}.value"] = 1.0 + n
    out["x"] = x
    out["m"] = meta_doc["m"]
    return out


class TestKeyPlan(unittest.TestCase):
    def test_the_cap_covers_every_row_a_table_can_name(self) -> None:
        self.assertGreaterEqual(telemetry.SERIES_KEYS, 80)  # the compiler tracks at most 80 outputs
        self.assertGreaterEqual(telemetry.SERIES_KEYS, telemetry.MAX_BLOCKS)
        self.assertEqual(telemetry.SERIES_POINTS, 1000)

    def test_every_ind_row_of_the_table_gets_a_series_even_past_16(self) -> None:
        book = TelemetryBook()
        m = wide_meta_doc()
        ind = telemetry.ind_keys(m)
        self.assertGreater(len(ind), 16)
        apply(book, m, wide_bar(NOW - 60, m), wide_bar(NOW, m))
        got = book.series(SID, ind[:8]) | book.series(SID, ind[8:16]) | book.series(SID, ind[16:])
        self.assertEqual(sorted(got), sorted(ind), "the Kronos values are kept too")
        self.assertTrue(all(len(p) == 2 for p in got.values()))
        self.assertEqual(list(book.series(SID, ["35.close", "35.pct"])), ["35.close", "35.pct"])

    def test_a_value_that_is_null_on_the_first_bar_keeps_its_place(self) -> None:
        book = TelemetryBook()
        m = wide_meta_doc()
        apply(book, m, wide_bar(NOW - 120, m, first=True), wide_bar(NOW - 60, m), wide_bar(NOW, m))
        got = book.series(SID, ["2.prev_poc", "2.prev_vah", "35.close"])
        self.assertEqual(
            len(got["2.prev_poc"]), 2, "no point on the null bar, one on each later bar"
        )
        self.assertEqual(len(got["35.close"]), 3)

    def test_only_ind_rows_of_the_table_are_kept(self) -> None:
        book = TelemetryBook()
        m = wide_meta_doc()
        apply(book, m, wide_bar(NOW, m))
        cond = [r["k"] for r in m["b"] if r["c"] != "ind"]
        self.assertEqual(book.series(SID, cond[:8]), {})
        self.assertEqual(book.series(SID, ["60.value"]), {}, "an output the table does not name")

    def test_no_table_yet_keeps_nothing_as_before(self) -> None:
        book = TelemetryBook()
        m = wide_meta_doc()
        apply(book, wide_bar(NOW, m))
        self.assertEqual(book.series(SID, ["2.poc"]), {})
        apply(book, m, wide_bar(NOW + 60, m))
        self.assertEqual(len(book.series(SID, ["2.poc"])["2.poc"]), 1)

    def test_a_table_sent_again_keeps_the_points_of_the_keys_that_stay(self) -> None:
        book = TelemetryBook()
        m = wide_meta_doc()
        apply(book, m, wide_bar(NOW - 60, m), wide_bar(NOW, m))
        smaller = wide_meta_doc()
        smaller["b"] = [r for r in smaller["b"] if r["k"] != "2.vah"]
        apply(book, smaller)
        got = book.series(SID, ["2.poc", "2.vah"])
        self.assertEqual(list(got), ["2.poc"])
        self.assertEqual(len(got["2.poc"]), 2)

    def test_a_table_of_the_largest_size_is_planned_to_the_cap(self) -> None:
        m = meta(0)
        m["b"] = [
            {"k": f"{i}.value", "c": "ind", "l": f"E{i}", "n": "ema", "p": "price", "o": []}
            for i in range(telemetry.MAX_BLOCKS)
        ]
        self.assertEqual(len(telemetry.ind_keys(m)), telemetry.SERIES_KEYS)


class TestUnchangedAnswers(unittest.TestCase):
    def test_the_answer_for_a_kept_key_has_the_same_shape_and_order(self) -> None:
        book = TelemetryBook()
        apply(book, meta(3), bar(NOW - 120), bar(NOW - 60), bar(NOW - 60), bar(NOW))
        got = book.series(SID, ["0.value", "1.value"])
        self.assertEqual(list(got), ["0.value", "1.value"])
        self.assertTrue(all(isinstance(p, list) and len(p) == 2 for p in got["0.value"]))
        self.assertEqual([p[0] for p in got["0.value"]], [NOW - 120, NOW - 60, NOW])
        self.assertEqual(
            [p[1] for p in book.series(SID, ["1.value"], since=NOW - 90)["1.value"]], [99.5, 99.5]
        )
        self.assertEqual(book.series(SID, ["0.value"], since=NOW), {"0.value": []})

    def test_the_points_cap_and_oldest_first(self) -> None:
        book = TelemetryBook(hours=48)
        apply(book, meta(1))
        for i in range(telemetry.SERIES_POINTS + 50):
            apply(book, bar(NOW - 100_000 + i * 20), now=NOW)
        pts = book.series(SID, ["0.value"])["0.value"]
        self.assertEqual(len(pts), telemetry.SERIES_POINTS)
        self.assertEqual(pts[0][0], NOW - 100_000 + 50 * 20)
        self.assertEqual(pts, sorted(pts))


class TestMemory(unittest.TestCase):
    def test_a_full_strategy_costs_16_bytes_a_point(self) -> None:
        book = TelemetryBook(hours=48)
        m = meta(0)
        m["b"] = [
            {"k": f"{i}.value", "c": "ind", "l": f"E{i}", "n": "ema", "p": "price", "o": []}
            for i in range(telemetry.SERIES_KEYS)
        ]
        apply(book, m)
        tracemalloc.start()
        before = tracemalloc.get_traced_memory()[0]
        for i in range(telemetry.SERIES_POINTS):
            book.strategies[SID].bar = None
            msg = bar(NOW - 100_000 + i * 20)
            msg["x"] = {f"{k}.value": 1.0 + k + i * 0.001 for k in range(telemetry.SERIES_KEYS)}
            msg["m"] = m["m"]
            parsed = telemetry.parse_telemetry(msg)
            assert parsed is not None
            book.apply(parsed, NOW)
        series = book.strategies[SID].series
        used = tracemalloc.get_traced_memory()[0] - before
        tracemalloc.stop()
        points = sum(len(p) for p in series.values())
        self.assertEqual(points, telemetry.SERIES_KEYS * telemetry.SERIES_POINTS)
        self.assertEqual(
            sum(p.t.itemsize * len(p.t) + p.v.itemsize * len(p.v) for p in series.values()),
            16 * points,
        )
        # far below the cost of a deque of float tuples (about 110 bytes a point)
        self.assertLess(used / points, 40)


if __name__ == "__main__":
    unittest.main()
