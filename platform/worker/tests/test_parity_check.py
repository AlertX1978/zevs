"""
Patch D46: `parity_check --compare` is byte-strict except for the engine's tie nondeterminism: adjacent trades
that share their open and close time may come in another order (with their markers and trace links). Hand-made
documents: a reordered tie run is EQUAL-UP-TO-TIES; every other difference, an order change between trades that
are not tied included, is DIFFERENT. D48: only a trade run counts as a tie, and markers and links change places
only when they belong to a reordered trade run (a swap of two same-time markers of trades that are not tied is
DIFFERENT, whether or not the document has ties elsewhere).
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from platform_worker import parity_check

# (entry, exit, price, qty, pnl): trades 2-4 are tied (same open and close time) but differ in content
SPECS = [
    (1, 2, 100.0, 1.0, 5.0),
    (3, 4, 101.0, 1.0, 1.0),
    (3, 4, 102.0, 2.0, 2.0),
    (3, 4, 103.0, 3.0, -3.0),
    (5, 6, 104.0, 1.0, 4.0),
    (7, 8, 105.0, 1.0, 6.0),
]


def make_doc(specs: list[tuple[Any, ...]]) -> dict[str, Any]:
    trades = [
        {
            "id": n,
            "entry_time": f"t{e}",
            "exit_time": f"t{x}",
            "entry_price": price,
            "qty": qty,
            "pnl": pnl,
        }
        for n, (e, x, price, qty, pnl) in enumerate(specs, 1)
    ]
    markers = []
    for t, (e, x, *_rest) in zip(trades, specs, strict=True):
        markers.append({"time": e, "kind": "entry", "price": t["entry_price"], "trade_id": t["id"]})
        markers.append({"time": x, "kind": "exit", "price": t["entry_price"], "trade_id": t["id"]})
    markers.sort(key=lambda m: m["time"])  # stable: the trades' order inside one time
    links = [{"trade_id": t["id"], "entry_order_id": f"O-{t['entry_price']}"} for t in trades]
    return {
        "summary": {"trades": len(trades)},
        "trades": trades,
        "markers": markers,
        "_trace": {"links": links},
    }


def run_compare(a: dict[str, Any], b: dict[str, Any]) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        for name, doc in (("a", a), ("b", b)):
            Path(tmp, name).mkdir()
            Path(tmp, name, "scenario.json").write_text(json.dumps(doc, sort_keys=True))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = parity_check.main(["parity", "--compare", f"{tmp}/a", f"{tmp}/b"])
    return code, out.getvalue()


def swapped_markers(doc: dict[str, Any], time: Any, kind: str) -> dict[str, Any]:
    """
    `doc` with the first two markers of this time and kind exchanged (they belong to two different trades).
    """
    out = json.loads(json.dumps(doc))
    at = [i for i, m in enumerate(out["markers"]) if m["time"] == time and m["kind"] == kind]
    assert out["markers"][at[0]]["trade_id"] != out["markers"][at[1]]["trade_id"]
    out["markers"][at[0]], out["markers"][at[1]] = out["markers"][at[1]], out["markers"][at[0]]
    return out


class TestCompare(unittest.TestCase):
    def test_identical_files(self) -> None:
        code, out = run_compare(make_doc(SPECS), make_doc(SPECS))
        self.assertEqual(code, 0)
        self.assertIn("1 identical, 0 equal up to ties, 0 different", out)

    def test_a_reordered_tie_run_is_equal_up_to_ties(self) -> None:
        other = [SPECS[0], SPECS[3], SPECS[1], SPECS[2], *SPECS[4:]]
        self.assertNotEqual(make_doc(SPECS), make_doc(other))
        code, out = run_compare(make_doc(SPECS), make_doc(other))
        self.assertEqual(code, 0, out)
        self.assertIn("EQUAL-UP-TO-TIES scenario.json", out)
        self.assertIn("0 identical, 1 equal up to ties, 0 different", out)

    def test_a_reordered_tie_run_with_a_price_changed_elsewhere_is_different(self) -> None:
        other = [SPECS[0], SPECS[3], SPECS[1], SPECS[2], *SPECS[4:]]
        other[4] = (5, 6, 104.5, 1.0, 4.0)
        code, out = run_compare(make_doc(SPECS), make_doc(other))
        self.assertEqual(code, 1)
        self.assertIn("DIFFERENT scenario.json", out)

    def test_a_reordered_tie_run_with_a_changed_pnl_inside_it_is_different(self) -> None:
        other = [SPECS[0], SPECS[3], SPECS[1], (3, 4, 102.0, 2.0, 2.5), *SPECS[4:]]
        self.assertEqual(run_compare(make_doc(SPECS), make_doc(other))[0], 1)

    def test_a_reversed_trade_list_is_different(self) -> None:
        self.assertEqual(run_compare(make_doc(SPECS), make_doc(SPECS[::-1]))[0], 1)

    def test_a_swap_of_two_trades_that_are_not_tied_is_different(self) -> None:
        other = [SPECS[0], SPECS[1], SPECS[2], SPECS[3], SPECS[5], SPECS[4]]
        code, out = run_compare(make_doc(SPECS), make_doc(other))
        self.assertEqual(code, 1)
        self.assertIn("DIFFERENT", out)

    def test_a_reversed_marker_list_is_different(self) -> None:
        doc = make_doc(SPECS)
        other = make_doc(SPECS)
        other["markers"].reverse()
        self.assertEqual(run_compare(doc, other)[0], 1)

    def test_a_swap_of_markers_with_different_times_is_different(self) -> None:
        other = make_doc(SPECS)
        other["markers"][0], other["markers"][-1] = other["markers"][-1], other["markers"][0]
        self.assertEqual(run_compare(make_doc(SPECS), other)[0], 1)

    def test_changed_price_quantity_pnl_or_a_dropped_trade_are_different(self) -> None:
        for field, value in (("entry_price", 999.0), ("qty", 9.0), ("pnl", 9.0)):
            with self.subTest(field=field):
                other = make_doc(SPECS)
                other["trades"][5][field] = value
                self.assertEqual(run_compare(make_doc(SPECS), other)[0], 1)
        dropped = make_doc(SPECS[:-1])
        self.assertEqual(run_compare(make_doc(SPECS), dropped)[0], 1)

    def test_links_of_a_tie_group_may_follow_it_but_not_move_elsewhere(self) -> None:
        other = [SPECS[0], SPECS[2], SPECS[1], SPECS[3], *SPECS[4:]]
        self.assertEqual(run_compare(make_doc(SPECS), make_doc(other))[0], 0)
        moved = make_doc(SPECS)
        moved["_trace"]["links"].reverse()
        self.assertEqual(run_compare(make_doc(SPECS), moved)[0], 1)

    # ---- D48: a marker swap is not a tie ----

    def test_swapped_same_time_markers_of_trades_that_are_not_tied_are_different(self) -> None:
        # trades 2-4 are tied; the two trades that open at time 5 are not (they close at different times)
        specs = [*SPECS[:4], (5, 6, 104.0, 1.0, 4.0), (5, 9, 105.0, 1.0, 6.0)]
        doc = make_doc(specs)
        other = swapped_markers(doc, 5, "entry")
        self.assertNotEqual(doc["markers"], other["markers"])
        code, out = run_compare(doc, other)
        self.assertEqual(code, 1, out)
        self.assertIn("DIFFERENT scenario.json", out)
        self.assertNotIn("EQUAL-UP-TO-TIES", out)

    def test_a_marker_swap_next_to_a_really_reordered_tie_run_is_different(self) -> None:
        specs = [*SPECS[:4], (5, 6, 104.0, 1.0, 4.0), (5, 9, 105.0, 1.0, 6.0)]
        reordered = [specs[0], specs[3], specs[1], specs[2], *specs[4:]]
        self.assertEqual(
            run_compare(make_doc(specs), make_doc(reordered))[0], 0
        )  # the tie alone is fine
        other = swapped_markers(make_doc(reordered), 5, "entry")
        code, out = run_compare(make_doc(specs), other)
        self.assertEqual(code, 1, out)
        self.assertNotIn("EQUAL-UP-TO-TIES", out)

    def test_a_marker_swap_in_a_document_with_no_ties_is_different(self) -> None:
        specs = [(1, 2, 100.0, 1.0, 5.0), (1, 3, 101.0, 1.0, 1.0), (4, 5, 102.0, 1.0, 2.0)]
        doc = make_doc(specs)
        other = swapped_markers(doc, 1, "entry")
        code, out = run_compare(doc, other)
        self.assertEqual(code, 1, out)
        self.assertIn("DIFFERENT scenario.json", out)
        self.assertNotIn("tie run", out)

    def test_links_swapped_inside_a_group_that_was_not_reordered_are_different(self) -> None:
        doc = make_doc(SPECS)
        other = make_doc(SPECS)
        links = other["_trace"]["links"]
        links[1], links[2] = links[2], links[1]
        self.assertEqual(run_compare(doc, other)[0], 1)

    def test_ties_that_open_and_close_in_one_second_with_markers_listed_by_kind(self) -> None:
        # the result lists the markers by (time, kind); a trade that opens at the same time but closes later
        # is not tied. Trades 1-3 open and close together; the tie run is reordered in the other document.
        specs = [(3, 3, 101.0, 1.0, 1.0), (3, 3, 102.0, 2.0, -2.0), (3, 3, 103.0, 3.0, 3.0)]
        specs.append((3, 5, 104.0, 1.0, 4.0))

        def doc(order: list[int]) -> dict[str, Any]:
            out = make_doc([specs[i] for i in order])
            out["markers"].sort(key=lambda m: (m["time"], m["kind"]))  # stable
            return out

        code, text = run_compare(doc([0, 1, 2, 3]), doc([2, 0, 1, 3]))
        self.assertEqual(code, 0, text)
        self.assertIn("1 tie run(s) reordered", text)
        code, text = run_compare(doc([0, 1, 2, 3]), doc([1, 2, 0, 3]))
        self.assertEqual(code, 0, text)

    # ---- D48 review: markers of two runs, or of two kinds, never change places ----

    def reordered_pair(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """
        Two adjacent tie runs that share the entry time 3, and the same document with both runs reordered.
        Markers are listed by (time, kind) like the result does.
        """
        specs = [
            (1, 2, 100.0, 1.0, 5.0),
            (3, 3, 101.0, 1.0, 1.0),
            (3, 3, 102.0, 2.0, 2.0),
            (3, 5, 103.0, 3.0, -3.0),
            (3, 5, 104.0, 1.0, 4.0),
            (7, 8, 105.0, 1.0, 6.0),
        ]

        def doc(order: list[int]) -> dict[str, Any]:
            out = make_doc([specs[i] for i in order])
            out["markers"].sort(key=lambda m: (m["time"], m["kind"]))  # stable
            return out

        return doc(list(range(6))), doc([0, 2, 1, 4, 3, 5])

    def test_a_marker_swap_between_two_reordered_runs_is_different(self) -> None:
        base, other = self.reordered_pair()
        self.assertEqual(run_compare(base, other)[0], 0)  # the reordering alone is fine
        at = [i for i, m in enumerate(other["markers"]) if m["time"] == 3 and m["kind"] == "entry"]
        other["markers"][at[1]], other["markers"][at[2]] = (
            other["markers"][at[2]],
            other["markers"][at[1]],
        )
        code, out = run_compare(base, other)
        self.assertEqual(code, 1, out)
        self.assertIn("DIFFERENT scenario.json", out)
        self.assertNotIn("EQUAL-UP-TO-TIES", out)

    def test_an_exit_moved_before_the_entries_of_a_reordered_run_is_different(self) -> None:
        base, other = self.reordered_pair()
        self.assertEqual(run_compare(base, other)[0], 0)
        markers = other["markers"]
        first_entry = next(i for i, m in enumerate(markers) if m["time"] == 3)
        first_exit = next(
            i for i, m in enumerate(markers) if m["time"] == 3 and m["kind"] == "exit"
        )
        markers.insert(first_entry, markers.pop(first_exit))
        code, out = run_compare(base, other)
        self.assertEqual(code, 1, out)
        self.assertIn("DIFFERENT scenario.json", out)
        self.assertNotIn("EQUAL-UP-TO-TIES", out)

    def test_tied_trades_with_the_same_content_are_told_apart_by_their_links(self) -> None:
        specs = [(1, 2, 100.0, 1.0, 5.0), (3, 4, 101.0, 1.0, -1.0), (3, 4, 101.0, 1.0, -1.0)]

        def doc(first: str, second: str) -> dict[str, Any]:
            out = make_doc(specs)
            out["_trace"]["links"][1]["entry_order_id"] = first
            out["_trace"]["links"][2]["entry_order_id"] = second
            return out

        # the engine lists the two trades in the other order: only their order ids show it
        self.assertEqual(run_compare(doc("O-6", "O-8"), doc("O-8", "O-6"))[0], 0)
        # but an order id that exists in one document only is a real difference
        self.assertEqual(run_compare(doc("O-6", "O-8"), doc("O-8", "O-7"))[0], 1)

    def test_only_trade_runs_are_counted(self) -> None:
        other = [SPECS[0], SPECS[3], SPECS[1], SPECS[2], *SPECS[4:]]
        code, out = run_compare(make_doc(SPECS), make_doc(other))
        self.assertEqual(code, 0, out)
        # one reordered trade run; the markers and links that followed it are not counted
        self.assertIn("1 tie run(s) reordered", out)


if __name__ == "__main__":
    unittest.main()
