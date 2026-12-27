"""
Patch D80 (compiler 30): what changed in the generated trading text, and proof that nothing else did.

D78 pinned the trading text of compiler 28 against 29 (`d78_v28_trading_hashes.json`). Compiler 30 changes the
trading text on purpose (every order is kept under the largest order quantity), so that text digest cannot stay the
same. Here the digest is re-based on compiler 29: `d80_v29_text_hashes.json` holds, for each golden, the
sha256 of the version 29 module text (the version lines, the telemetry pieces D78 named and the two telemetry tables
already taken out, as `split_module` does) with ONLY the places D80 changed taken out as well:

* `CHANGED_FUNCTIONS`: the whole methods `_close`, `_enter`, `_enter_core`, `_lv_parts` (and the new `_order_max`);
* `CHANGED_LINES`: the config field, its assignment, the strategy's reading of it and the entry in `create_strategy`.

Version 30 must give the same digest for every golden. Anything else that differs (a changed line in any other
method, a new method, a changed constant) changes the digest and fails the test. The D78 test still compares the two
telemetry tables with the rows of version 28.
"""

from __future__ import annotations

import hashlib
import json
import os
import unittest
from pathlib import Path
from typing import Any

from platform_api.compiler import compile_graph

from .test_d78_full_table import split_module

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
HERE = Path(__file__).resolve().parent
PINNED = HERE / "d80_v29_text_hashes.json"

CHANGED_FUNCTIONS = ("_close", "_enter", "_enter_core", "_lv_parts", "_order_max")
CHANGED_LINES = (
    "        max_market_qty: float | None = None,\n",
    "        self.max_market_qty = max_market_qty\n",
    "        mm = config.max_market_qty  # Bybit's largest market order; None = not known\n"
    "        self._max_market_qty = (\n"
    "            Decimal(repr(float(mm)))\n"
    "            if isinstance(mm, (int, float)) and not isinstance(mm, bool) and 0 < mm < 1e18\n"
    "            else None\n"
    "        )\n",
    '        "max_market_qty",\n',
)


def strip_functions(text: str, names: tuple[str, ...]) -> str:
    """
    The text without the methods called `names` (each from its `def` line to the next line that is indented no more
    than the `def`, a `)` that closes a long signature excepted). Every method of that name goes, wrappers included.
    """
    out: list[str] = []
    skip_indent: int | None = None
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if skip_indent is not None:
            if (
                not stripped.strip()
                or indent > skip_indent
                or (indent == skip_indent and stripped.startswith(")"))
            ):
                continue
            skip_indent = None
        if stripped.startswith("def ") and stripped[4:].split("(", 1)[0] in names:
            skip_indent = indent
            continue
        out.append(line)
    return "".join(out)


def strip_lines(text: str, *, require: bool) -> str:
    for piece in CHANGED_LINES:
        found = text.count(piece)
        if require and found != 1:
            raise ValueError(f"changed text appears {found} times: {piece[:50]!r}")
        if found > 1:
            raise ValueError(f"changed text appears {found} times: {piece[:50]!r}")
        text = text.replace(piece, "")
    return text


def d80_digest(code: str, version: int) -> str:
    """
    sha256 of the module's trading text with the D80 places taken out (see the module text). `version` 29 for a stored
    version 29 module, 30 for a version 30 one (which must hold every changed line exactly once).
    """
    text, _blocks, _actions = split_module(code, version)
    text = strip_lines(strip_functions(text, CHANGED_FUNCTIONS), require=version >= 30)
    return hashlib.sha256(text.encode()).hexdigest()


def golden_graphs() -> list[tuple[str, dict[str, Any]]]:
    return [
        (p.name.removesuffix(".graph.json"), json.loads(p.read_text()))
        for p in sorted(GOLDEN.glob("*.graph.json"))
    ]


def compiled(graph: dict[str, Any]) -> str:
    result = compile_graph(graph)
    assert result.ok and result.code, [i.to_json() for i in result.issues]
    return result.code


class TestTextOfVersion30(unittest.TestCase):
    def test_every_golden_differs_from_version_29_only_where_d80_changed_it(self) -> None:
        pinned = json.loads(PINNED.read_text())
        self.assertEqual(set(pinned), {n for n, _ in golden_graphs()})
        for name, graph in golden_graphs():
            with self.subTest(graph=name):
                self.assertEqual(d80_digest(compiled(graph), 30), pinned[name])
        self.assertGreater(len(pinned), 100)

    def noticed(self, code: str, old: str, new: str) -> bool:
        self.assertGreaterEqual(code.count(old), 1, old)
        try:
            return d80_digest(code.replace(old, new, 1), 30) != d80_digest(code, 30)
        except ValueError:
            return True

    def test_a_change_outside_the_named_places_is_noticed(self) -> None:
        code = compiled(golden_graphs()[0][1])
        # a trading line of a method D80 did not change
        self.assertTrue(
            self.noticed(
                code,
                "self._exit_wait = 0  # retry an exit on the next bar",
                "self._exit_wait = 1  # retry an exit on the next bar",
            )
        )
        self.assertTrue(
            self.noticed(code, "MAX_CLOSE_ORDERS_PER_BAR = 5", "MAX_CLOSE_ORDERS_PER_BAR = 6")
        )
        self.assertTrue(
            self.noticed(code, "def _pending_reduce(self)", "def _pending_reduce2(self)")
        )
        self.assertTrue(
            self.noticed(
                code,
                "def _known_price(self)",
                "def _extra(self) -> None:\n        pass\n\n    def _known_price(self)",
            )
        )

    def test_a_change_inside_the_named_places_is_not_noticed_by_design(self) -> None:
        # the digest leaves these out; their behaviour is pinned by `test_d80_orders_under_max.py`
        code = compiled(golden_graphs()[0][1])
        self.assertFalse(
            self.noticed(code, "too_big = order_max is not None", "too_big = order_max is None")
        )

    def test_a_missing_changed_line_is_refused_for_version_30(self) -> None:
        code = compiled(golden_graphs()[0][1])
        broken = code.replace('        "max_market_qty",\n', "", 1)
        with self.assertRaises(ValueError):
            d80_digest(broken, 30)

    def test_the_named_functions_exist_where_expected(self) -> None:
        code = compiled(golden_graphs()[0][1])
        stripped = strip_functions(code, CHANGED_FUNCTIONS)
        for name in ("_close", "_enter", "_order_max"):
            self.assertIn(f"def {name}(", code)
            self.assertNotIn(f"def {name}(", stripped)
        for kept in (
            "_pending_reduce",
            "_known_price",
            "_start_exit",
            "_exit_step",
            "_check_stops",
        ):
            self.assertIn(f"def {kept}(", stripped)


if __name__ == "__main__":
    unittest.main()
