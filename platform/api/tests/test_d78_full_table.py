"""
Patch D78: the whole block table reaches the Monitor (compiler version 29).

A compiled strategy sends a `meta` message with its block table `b` and its action table `a`. Up to
version 28 every telemetry message was capped at 8,192 characters and a long list was HALVED, so the
wide strategies (many tracked outputs) lost rows. Version 29 gives the `meta`
message its own cap of 16,384, cuts a message that is still too long row by row from the END of `b`, and
cuts block labels at 60 characters (it was 40). `bar` and `ev` messages keep 8,192 and the halving.

These tests run the GENERATED methods (`_tj`, `_tele_pub`, `_tele_fit_meta`, `_tele_bar`, cut out of the
compiled module text with `ast` and executed), never a copy of them, on graphs built from the real node
catalog and compiled by the real compiler. `platform/worker` and `node/` tests run the same text on the
real engine.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api.compiler import codegen, telemetry
from platform_api.compiler import compile_graph as compile_
from platform_api.compiler.registry import NODE_SPECS

from .d78_graphs import largest, wide_like

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
HERE = Path(__file__).resolve().parent
MONITOR_LIMIT = 20_000  # `MAX_MESSAGE_CHARS` of dashboard/telemetry.py (the same number before D77)
V28_HASHES = HERE / "d78_v28_trading_hashes.json"
MESSAGES = HERE / "d78_meta_messages.json"
# the dashboard's own copy of the messages (`dashboard/d78_meta_messages.json`) must be this exact file
MESSAGES_SHA256 = "6ea55457ad515eebed48e5207a59cd2a9a71f4c7fe3b0c00018693a91bf80e0b"


def tj(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def compiled(graph: dict[str, Any]) -> str:
    result = compile_(graph)
    assert result.ok and result.code, [i.to_json() for i in result.issues]
    return result.code


def literal(code: str, name: str) -> Any:
    for node in ast.parse(code).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found")


TELE_METHODS = ("_tele_fail", "_tele_pub", "_tele_fit_meta", "_tele_levels", "_tele_bar")


def runtime(code: str) -> dict[str, Any]:
    """
    The module's constants and tables, its `_tj` writer and the telemetry methods of its strategy
    class, executed from the generated text. Returns the namespace; `Runtime` is the class.
    """
    tree = ast.parse(code)
    ns: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            try:
                ns[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
        elif isinstance(node, ast.FunctionDef) and node.name == "_tj":
            exec(ast.get_source_segment(code, node), ns)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GraphStrategy")
    parts = [
        ast.get_source_segment(code, m, padded=True)
        for m in cls.body
        if isinstance(m, ast.FunctionDef) and m.name in TELE_METHODS
    ]
    assert len(parts) == len(TELE_METHODS)
    exec("class Runtime:\n" + "\n\n".join(parts), ns)
    return ns


class FakeBase:
    """
    What the generated methods need from a strategy: the counters, a clock, a cache with no position and
    `publish_signal` (which records what would go to the message bus).
    """

    def __init__(self, ns: dict[str, Any]) -> None:
        self.ns = ns
        self._tele_on = True
        self._tele_name = "tlmd78"
        self._tele_err = self._tele_cut = self._tele_drop = 0
        self._tele_bars = self._tele_evbar = 0
        self._tele_meta_due = self._tele_meta_ns = self._tele_last_ns = self._tele_bar_s = 0
        self._tele_warned = False
        self.sent: list[tuple[str, str]] = []
        self.now = 10**18
        self.strategy_id = "GraphStrategy-D78FT"
        self._instrument_id = "BTCUSDT-LINEAR.BYBIT"
        self.clock = types.SimpleNamespace(timestamp_ns=lambda: self.now)
        self.cache = types.SimpleNamespace(positions_open=lambda **_: [])
        self.log = types.SimpleNamespace(warning=lambda *_: None)

    def publish_signal(self, name: str, text: str) -> None:
        self.sent.append((name, text))

    def bar(self, n: int, values: dict[str, Any] | None = None) -> None:
        keys = [b["k"] for b in self.ns["TELE_BLOCKS"]]
        vals = (
            values if values is not None else {k: 100.0 + n + i * 0.25 for i, k in enumerate(keys)}
        )
        bar = types.SimpleNamespace(ts_event=(1_700_000_000 + 60 * n) * 10**9, close=100.5 + n)
        self.now += 200_000_000
        self._tele_bar(bar, vals, tuple(False for _ in self.ns["TELE_ACTIONS"]))

    def messages(self) -> list[dict[str, Any]]:
        return [json.loads(text) for _, text in self.sent]


def Fake(ns: dict[str, Any]) -> Any:  # noqa: N802
    """A strategy stand-in whose telemetry methods are the generated ones."""
    return type("Fake", (FakeBase, ns["Runtime"]), {})(ns)


def meta_message(ns: dict[str, Any], blocks: Any = None, actions: Any = None) -> dict[str, Any]:
    return {
        "v": 1,
        "k": "meta",
        "s": "GraphStrategy-D78FT",
        "i": "BTCUSDT-LINEAR.BYBIT",
        "m": ns["GRAPH_SHA256"][:8],
        "cv": ns["COMPILER_VERSION"],
        "bs": ns["TELE_BAR_S"],
        "b": ns["TELE_BLOCKS"] if blocks is None else blocks,
        "a": ns["TELE_ACTIONS"] if actions is None else actions,
    }


def row(i: int, label_len: int = 30) -> dict[str, Any]:
    return {"k": f"{i}.value", "c": "ind", "l": "L" * label_len, "n": "ema", "p": "price", "o": []}


def action(i: int, label_len: int = 30) -> dict[str, Any]:
    wires = [["when", "11.value"], ["size", "22.value"], ["level", "33.value"]]
    return {"x": i, "n": "stop_entry", "l": "A" * label_len, "o": wires}


# ---- the strategy-trading text of a version 28 module and a version 29 module is the same ------------------


# The exact text of the telemetry publish methods of version 28 and of version 29 (every golden carries them once). The
# byte-identity test removes ONLY these, and requires each to appear exactly once, so a method inserted beside them, or a
# changed line inside them that is not this text, stays in the compared text.
TELE_PUB_V28 = (
    "    def _tele_pub(self, msg: dict, fit: str | None = None) -> None:\n"
    "        text = _tj(msg)\n"
    "        if fit is not None and len(text) > TELE_MAX_BYTES:\n"
    "            items = msg[fit]\n"
    "            as_dict = isinstance(items, dict)\n"
    "            pairs = list(items.items()) if as_dict else list(items)\n"
    "            total = len(pairs)\n"
    "            while pairs and len(text) > TELE_MAX_BYTES:\n"
    "                pairs = pairs[: len(pairs) // 2]\n"
    "                msg[fit] = dict(pairs) if as_dict else pairs\n"
    '                msg["tc"] = total - len(pairs)\n'
    "                text = _tj(msg)\n"
    "            self._tele_cut += 1\n"
    "        if len(text) > TELE_MAX_BYTES:\n"
    "            self._tele_drop += 1\n"
    "            return\n"
    "        self.publish_signal(self._tele_name, text)\n"
    "\n"
)

TELE_PUB_V29 = (
    "    def _tele_pub(self, msg: dict, fit: str | None = None) -> None:\n"
    "        text = _tj(msg)\n"
    "        cap = TELE_MAX_BYTES\n"
    '        if msg.get("k") == "meta":\n'
    "            cap = TELE_META_MAX_BYTES  # Patch D78: the block table may be larger than a bar message\n"
    "            if len(text) > cap:\n"
    "                text = self._tele_fit_meta(msg, cap)\n"
    "                self._tele_cut += 1\n"
    "        elif fit is not None and len(text) > cap:\n"
    "            items = msg[fit]\n"
    "            as_dict = isinstance(items, dict)\n"
    "            pairs = list(items.items()) if as_dict else list(items)\n"
    "            total = len(pairs)\n"
    "            while pairs and len(text) > cap:\n"
    "                pairs = pairs[: len(pairs) // 2]\n"
    "                msg[fit] = dict(pairs) if as_dict else pairs\n"
    '                msg["tc"] = total - len(pairs)\n'
    "                text = _tj(msg)\n"
    "            self._tele_cut += 1\n"
    "        if len(text) > cap:\n"
    "            self._tele_drop += 1\n"
    "            return\n"
    "        self.publish_signal(self._tele_name, text)\n"
    "\n"
)

TELE_FIT_V29 = (
    "    def _tele_fit_meta(self, msg: dict, cap: int) -> str:\n"
    "        # a meta message over its cap loses as little as possible: first the action rows the Monitor never\n"
    "        # reads, then block rows from the END of `b`, one row at a time in effect (the largest prefix that\n"
    "        # fits is found exactly), `tc` = block rows left out. `a` is never what drops the message: once\n"
    "        # it is cut to the Monitor's rows it always fits next to an empty `b`.\n"
    '        blocks = list(msg["b"])\n'
    "        total = len(blocks)\n"
    '        if len(msg["a"]) > TELE_META_ACTION_ROWS:\n'
    '            msg["a"] = list(msg["a"])[:TELE_META_ACTION_ROWS]\n'
    "        text = _tj(msg)\n"
    "        if len(text) <= cap:\n"
    "            return text\n"
    "        low = 0\n"
    "        high = total - 1\n"
    "        while low < high:\n"
    "            mid = (low + high + 1) // 2\n"
    '            msg["b"] = blocks[:mid]\n'
    '            msg["tc"] = total - mid\n'
    "            if len(_tj(msg)) <= cap:\n"
    "                low = mid\n"
    "            else:\n"
    "                high = mid - 1\n"
    '        msg["b"] = blocks[:low]\n'
    '        msg["tc"] = total - low\n'
    "        return _tj(msg)\n"
    "\n"
)


def known_pieces(version: int) -> list[str]:
    """Every piece of module text D78 is allowed to change, as it reads in the given compiler version."""
    lines = [
        f"Generated by the visual strategy compiler v{version}. DO NOT EDIT.\n",
        f"# compiler_version: {version}\n",
        f"COMPILER_VERSION = {version}\n",
    ]
    if version == 28:
        return [*lines, "TELE_MAX_BYTES = 8192  # one telemetry message, JSON text\n", TELE_PUB_V28]
    return [
        *lines,
        "TELE_MAX_BYTES = 8192  # one bar or event message, JSON text\n",
        "TELE_META_MAX_BYTES = 16384  # the block table message, JSON text\n",
        "TELE_META_ACTION_ROWS = 40  # action rows the Monitor reads\n",
        TELE_PUB_V29 + TELE_FIT_V29,
    ]


def split_module(code: str, version: int) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """
    `(trading text, block rows, action rows)` of a module: the text without the known pieces (each must appear exactly
    once) and without the two tables, whose rows are returned parsed. A table may hold nothing but one-row lines.
    """
    text = code
    for piece in known_pieces(version):
        if text.count(piece) != 1:
            raise ValueError(f"known text appears {text.count(piece)} times: {piece[:60]!r}")
        text = text.replace(piece, "")
    tables: list[list[dict[str, Any]]] = []
    for name in ("TELE_BLOCKS", "TELE_ACTIONS"):
        head = f"{name} = (\n"
        if text.count(head) != 1:
            raise ValueError(f"{name} appears {text.count(head)} times")
        start = text.index(head)
        end = text.index("\n)\n", start) + 1
        rows = []
        for line in text[start + len(head) : end].split("\n")[:-1]:
            if not (line.startswith("    {") and line.endswith("},")):
                raise ValueError(f"not a table row: {line[:60]!r}")
            rows.append(ast.literal_eval(line.strip()[:-1]))
        tables.append(rows)
        text = text[:start] + text[end + 2 :]
    return text, tables[0], tables[1]


def row_digest(row: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]


def as_version_28(row: dict[str, Any]) -> dict[str, Any]:
    """A version 29 table row as version 28 wrote it: the same, with the label cut at 40 characters."""
    return dict(row, l=row["l"][:40].strip())


def trading_digests(code: str, version: int = 30) -> dict[str, Any]:
    """What must not change from version 28: the text, and every row of both tables (labels cut at 40 for 29)."""
    text, blocks, actions = split_module(code, version)
    cut = as_version_28 if version >= 29 else dict
    return {
        "text": hashlib.sha256(text.encode()).hexdigest(),
        "b": [row_digest(cut(r)) for r in blocks],
        "a": [row_digest(cut(r)) for r in actions],
    }


def golden_graphs() -> list[tuple[str, dict[str, Any]]]:
    return [
        (p.name.removesuffix(".graph.json"), json.loads(p.read_text()))
        for p in sorted(GOLDEN.glob("*.graph.json"))
    ]


class TestVersionAndCaps(unittest.TestCase):
    def test_the_version_is_30(self) -> None:
        self.assertEqual(codegen.COMPILER_VERSION, 30)
        self.assertEqual(compile_(wide_like()).compiler_version, 30)
        self.assertEqual(literal(compiled(wide_like()), "COMPILER_VERSION"), 30)

    def test_the_caps(self) -> None:
        self.assertEqual(telemetry.MAX_BYTES, 8192)  # bar and ev: as before
        self.assertEqual(telemetry.META_MAX_BYTES, 16384)
        self.assertEqual(telemetry.META_ACTION_ROWS, 40)
        self.assertEqual(telemetry.MAX_BLOCKS, 80)
        self.assertEqual(telemetry.LABEL_MAX, 60)
        code = compiled(wide_like())
        self.assertEqual(literal(code, "TELE_MAX_BYTES"), 8192)
        self.assertEqual(literal(code, "TELE_META_MAX_BYTES"), 16384)
        self.assertEqual(literal(code, "TELE_META_ACTION_ROWS"), 40)

    def test_a_meta_message_can_never_be_refused_by_the_monitor(self) -> None:
        # the text is ASCII, so its characters are its bytes; the Monitor refuses more than 20,000
        self.assertLessEqual(telemetry.META_MAX_BYTES + 3000, MONITOR_LIMIT)
        self.assertLess(telemetry.META_MAX_BYTES, MONITOR_LIMIT)

    def test_every_golden_carries_the_new_constants(self) -> None:
        seen = 0
        for name, graph in golden_graphs():
            with self.subTest(graph=name):
                code = (GOLDEN / f"{name}.py").read_text()
                self.assertEqual(literal(code, "COMPILER_VERSION"), 30)
                self.assertEqual(literal(code, "TELE_META_MAX_BYTES"), 16384)
                self.assertIn("def _tele_fit_meta(", code)
                seen += 1
        self.assertGreater(seen, 90)


class TestLabels(unittest.TestCase):
    def test_a_label_is_cut_at_60_characters(self) -> None:
        self.assertEqual(telemetry._label("x" * 59), "x" * 59)
        self.assertEqual(telemetry._label("x" * 60), "x" * 60)
        self.assertEqual(telemetry._label("x" * 61), "x" * 60)
        self.assertEqual(telemetry._label("x" * 200), "x" * 60)

    def test_the_cut_is_stripped_and_unsafe_characters_go_first(self) -> None:
        self.assertEqual(telemetry._label("a" * 59 + " b"), "a" * 59)  # the cut ends on a space
        self.assertEqual(telemetry._label("%!" + "x" * 60), "x" * 60)  # `%` `!` are dropped first

    def test_a_long_label_is_whole(self) -> None:
        code = compiled(wide_like())
        labels = {b["l"] for b in literal(code, "TELE_BLOCKS")}
        self.assertIn("Volume Profile POC (100,245) Previous POC", labels)
        self.assertIn("Volume Profile POC (100,245) Value area high", labels)
        self.assertIn("Kronos forecast (96,6) Spread (p90 - p10)", labels)
        self.assertTrue(all(len(label) <= 60 for label in labels))
        self.assertTrue(any(len(label) > 40 for label in labels))

    def test_the_catalogs_longest_labels_fit_in_60(self) -> None:
        longest = 0
        for spec in NODE_SPECS.values():
            for out in spec.outputs:
                text = f"{spec.label} (-1.23457e-05,-1.23457e-05) {out.label}"
                longest = max(longest, len(telemetry._label(text)))
        self.assertEqual(longest, 60)  # some are cut, the cut is at 60, never more

    def test_an_action_label_uses_the_same_cut(self) -> None:
        for a in literal(compiled(largest()), "TELE_ACTIONS"):
            self.assertLessEqual(len(a["l"]), 60)


class TestTradingLogicIsUnchanged(unittest.TestCase):
    """
    Version 29 differs from version 28 only in the version lines, the telemetry size constants, the publish methods and
    the labels of the two telemetry tables (cut at 60 instead of 40). The digests in `d78_v28_trading_hashes.json` are
    taken from the version 28 golden modules: the sha256 of the text after the exactly known pieces are removed, and the
    digest of every row of both tables. Version 29 must give the same text digest and, row by row, the same rows with the
    label cut at 40.
    """

    def test_every_golden_has_the_trading_text_and_the_table_rows_of_version_28(self) -> None:
        expected = json.loads(V28_HASHES.read_text())
        self.assertEqual(set(expected), {n for n, _ in golden_graphs()})
        checked = 0
        for name, graph in golden_graphs():
            with self.subTest(graph=name):
                got = trading_digests(compiled(graph))
                # D80: the rows are still those of version 28. The trading TEXT changed on purpose in version 30; its
                # digest is pinned against the version 29 text in `test_d80_trading_text.py`, which names what changed.
                self.assertEqual(
                    {"b": got["b"], "a": got["a"]},
                    {"b": expected[name]["b"], "a": expected[name]["a"]},
                )
                checked += 1
        self.assertGreater(checked, 90)

    def test_every_label_is_its_full_catalog_label_cut_at_60(self) -> None:
        """Characters 41 to 60 too: compile with no cut at all and compare every row with that text cut at 60."""
        longer = 0

        def no_cut(
            text: str,
        ) -> str:  # the compiler's own rule without the cut, written here (not the compiler's code)
            return re.sub(r"[^A-Za-z0-9 _.,:;()+=/-]", "", text).strip()

        for name, graph in golden_graphs():
            with self.subTest(graph=name):
                _, blocks, actions = split_module(compiled(graph), 30)
                with mock.patch.object(telemetry, "_label", no_cut):
                    _, full_blocks, full_actions = split_module(compiled(graph), 30)
                self.assertEqual(len(blocks), len(full_blocks))
                self.assertEqual(len(actions), len(full_actions))
                for got, full in zip(blocks + actions, full_blocks + full_actions):
                    self.assertEqual(got["l"], full["l"][:60].strip())
                    self.assertEqual(
                        {k: v for k, v in got.items() if k != "l"},
                        {k: v for k, v in full.items() if k != "l"},
                    )
                    longer += len(got["l"]) > 40
        self.assertGreater(longer, 10)  # the goldens do have labels that 60 keeps whole

    def test_the_stripping_leaves_the_trading_code(self) -> None:
        code = compiled(golden_graphs()[0][1])
        text, blocks, actions = split_module(code, 30)
        self.assertGreater(len(text), 0.7 * len(code))
        for needed in ("def _enter(", "def _enter_core(", "def _start_exit(", "def on_bar("):
            self.assertIn(needed, text)
        for gone in (
            "def _tele_pub(",
            "def _tele_fit_meta(",
            "TELE_BLOCKS = (",
            "COMPILER_VERSION = ",
        ):
            self.assertNotIn(gone, text)
        self.assertIn(
            "def _tele_levels(", text
        )  # the rest of the telemetry runtime stays in the text
        self.assertGreater(len(blocks) + len(actions), 0)

    def noticed(self, code: str, other: str) -> bool:
        """Whether the check tells `other` from `code` (a split that is refused counts as noticed)."""
        try:
            return trading_digests(other) != trading_digests(code)
        except ValueError:
            return True

    def changed(self, code: str, old: str, new: str) -> bool:
        """Whether the check notices `code` with `old` replaced by `new` (an error in the split counts as noticed)."""
        self.assertGreaterEqual(code.count(old), 1, old)
        expected = trading_digests(code)
        try:
            return trading_digests(code.replace(old, new, 1)) != expected
        except ValueError:
            return True

    def test_a_change_to_a_trading_line_is_noticed(self) -> None:
        code = compiled(golden_graphs()[0][1])
        self.assertTrue(self.changed(code, "self._cooldown_left > 0", "self._cooldown_left >= 0"))
        self.assertTrue(
            self.changed(code, "MAX_CLOSE_ORDERS_PER_BAR = 5", "MAX_CLOSE_ORDERS_PER_BAR = 6")
        )

    def test_a_change_to_a_table_key_a_wire_or_any_field_is_noticed(self) -> None:
        graph = next(g for n, g in golden_graphs() if n == "ema_cross")
        code = compiled(graph)
        _, blocks, actions = split_module(code, 30)
        row = next(b for b in blocks if b["o"])
        self.assertTrue(self.changed(code, f"'k': {row['k']!r}", "'k': '99.value'"))
        wire = row["o"][0]
        self.assertTrue(
            self.changed(code, f"[{wire[0]!r}, {wire[1]!r}]", f"[{wire[0]!r}, '98.value']")
        )
        self.assertTrue(self.changed(code, f"'c': {row['c']!r}", "'c': 'var'"))
        self.assertTrue(self.changed(code, f"'n': {row['n']!r}", "'n': 'other'"))
        self.assertTrue(self.changed(code, f"'p': {row['p']!r}", "'p': 'osc' if False else 'zzz'"))
        act = actions[0]
        self.assertTrue(self.changed(code, f"'x': {act['x']!r}", "'x': 9"))

    def test_a_label_may_differ_only_by_the_cut(self) -> None:
        code = compiled(next(g for n, g in golden_graphs() if n == "vp_session"))
        _, blocks, _ = split_module(code, 30)
        long = next(b for b in blocks if len(b["l"]) > 40)
        old = f"'l': {long['l']!r}"
        self.assertFalse(self.changed(code, old, old))  # nothing changed
        # the first 40 characters are what version 28 wrote: a change there is noticed
        self.assertTrue(self.changed(code, old, f"'l': {'Z' + long['l'][1:]!r}"))
        self.assertTrue(self.changed(code, old, f"'l': {long['l'][:39]!r}"))
        # what comes after the 40th character is what 60 adds: the old label says nothing about it
        self.assertFalse(self.changed(code, old, f"'l': {long['l'][:41]!r}"))
        short = next(b for b in blocks if len(b["l"]) < 40)
        self.assertTrue(self.changed(code, f"'l': {short['l']!r}", f"'l': {short['l'] + 'x'!r}"))

    def test_a_method_inserted_beside_the_publish_methods_is_noticed(self) -> None:
        code = compiled(golden_graphs()[0][1])
        spy = "    def _tele_spy(self) -> None:\n        return None\n\n"
        for anchor in ("    def _tele_pub(", "    def _tele_fit_meta(", "    def _tele_levels("):
            self.assertEqual(code.count(anchor), 1, anchor)
            inserted = code.replace(anchor, spy + anchor)
            with self.subTest(anchor=anchor):
                self.assertTrue(self.noticed(code, inserted))
        # a line added inside the publish method is not the known text: refused, not skipped
        line = "        self.publish_signal(self._tele_name, text)\n"
        edited = code.replace(line, line + "        self._x = 1\n", 1)
        self.assertNotEqual(edited, code)
        with self.assertRaises(ValueError):
            trading_digests(edited)

    def test_the_known_text_must_appear_exactly_once(self) -> None:
        code = compiled(golden_graphs()[0][1])
        with self.assertRaises(ValueError):
            split_module(code + TELE_PUB_V29 + TELE_FIT_V29, 30)
        with self.assertRaises(ValueError):
            split_module(code.replace(TELE_PUB_V29, ""), 30)
        head = "TELE_BLOCKS = (\n"
        with self.assertRaises(ValueError):
            split_module(code.replace(head, head + "    oops,\n", 1), 30)


class TestTheGeneratedMethods(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wide_code = compiled(wide_like())
        cls.wide = runtime(cls.wide_code)
        cls.big_code = compiled(largest())
        cls.big = runtime(cls.big_code)

    def test_a_wide_whole_table_goes_out_in_one_meta_message(self) -> None:
        fake = Fake(self.wide)
        fake.bar(1)
        meta, bar = fake.messages()
        self.assertEqual((meta["k"], bar["k"]), ("meta", "bar"))
        self.assertEqual(len(meta["b"]), 80)
        self.assertEqual(meta["b"], json.loads(tj(self.wide["TELE_BLOCKS"])))
        self.assertEqual([b["k"] for b in meta["b"]], [b["k"] for b in self.wide["TELE_BLOCKS"]])
        self.assertEqual(len(meta["a"]), 11)
        self.assertNotIn("tc", meta)
        self.assertEqual(meta["cv"], 30)
        self.assertEqual(fake._tele_cut, 0)
        self.assertEqual(fake._tele_drop, 0)
        size = len(fake.sent[0][1])
        self.assertGreater(size, 8192)  # version 28 had to halve it
        self.assertLess(size, 16384)
        self.assertLess(len(fake.sent[1][1]), 8192)  # the bar message stays small
        self.assertTrue(fake.sent[0][1].isascii())

    def test_version_28_halved_the_same_message(self) -> None:
        text = tj(meta_message(self.wide))
        pairs = list(self.wide["TELE_BLOCKS"])
        total = len(pairs)
        while len(tj(dict(meta_message(self.wide, pairs[: len(pairs) // 2]), tc=1))) > 8192:
            pairs = pairs[: len(pairs) // 2]
        self.assertGreater(len(text), 8192)
        self.assertEqual(
            total - len(pairs[: len(pairs) // 2]), 40
        )  # only 40 rows were shown before

    def test_the_largest_table_the_catalog_builds_fits_with_the_actions_cut_to_the_monitors_40(
        self,
    ) -> None:
        fake = Fake(self.big)
        self.assertEqual(len(self.big["TELE_BLOCKS"]), 80)
        self.assertEqual(len(self.big["TELE_ACTIONS"]), 100)
        fake.bar(1)
        meta = fake.messages()[0]
        self.assertEqual(len(meta["b"]), 80)  # every block row
        self.assertEqual(meta["a"], json.loads(tj(self.big["TELE_ACTIONS"][:40])))
        self.assertEqual([a["x"] for a in meta["a"]], list(range(40)))
        self.assertNotIn("tc", meta)  # no block row was lost
        self.assertEqual(fake._tele_cut, 1)  # the action rows beyond the Monitor's were
        self.assertEqual(fake._tele_drop, 0)
        self.assertLessEqual(len(fake.sent[0][1]), 16384)

    def test_the_whole_catalog_bound_is_below_the_monitors_limit(self) -> None:
        # the longest row a catalog output can make (3-digit index, every numeric input wired, 60-character
        # label), 80 of them, 40 of the longest action rows and the longest header
        port = max(len(o.name) for s in NODE_SPECS.values() for o in s.outputs)
        longest_row = longest_action = 0
        for kind, spec in NODE_SPECS.items():
            wires = [
                [p.name, "199." + "x" * port] for p in spec.inputs if p.type in ("series", "bool")
            ]
            if spec.category == "action":
                longest_action = max(
                    longest_action,
                    len(tj({"x": 199, "n": kind, "l": telemetry._label(spec.label), "o": wires}))
                    + 1,
                )
                continue
            if spec.category == "risk" or kind in ("bars", "market_bars"):
                continue
            nums = ",".join(
                ["-1.23457e-05"] * 2
            )  # two numeric parameters, as long as `:g` writes them
            for out in spec.outputs:
                if out.type not in telemetry.NUMERIC_PORTS:
                    continue
                label = telemetry._label(f"{spec.label} ({nums}) {out.label}")
                longest_row = max(
                    longest_row,
                    len(
                        tj(
                            {
                                "k": f"199.{out.name}",
                                "c": "cond",
                                "l": label,
                                "n": kind,
                                "p": "price",
                                "o": wires,
                            }
                        )
                    )
                    + 1,
                )
        header = len(
            tj(
                dict(
                    meta_message(self.wide, [], []),
                    s="GraphStrategy-" + "X" * 5,
                    i="X" * 40,
                    tc=80,
                )
            )
        )
        bound = header + 80 * longest_row + telemetry.META_ACTION_ROWS * longest_action
        self.assertLess(
            bound, MONITOR_LIMIT
        )  # even uncut it would pass the Monitor; the cap cuts first
        self.assertGreater(bound, telemetry.META_MAX_BYTES)  # so the cut is not a dead branch
        # and it is the cut, not luck, that keeps a message under the cap: what is over is cut (next tests)
        self.assertGreater(longest_row, 100)

    def test_rows_are_cut_from_the_end_by_exactly_as_many_as_needed(self) -> None:
        for n_rows, label_len in ((250, 40), (400, 30), (200, 60)):
            with self.subTest(rows=n_rows):
                fake = Fake(self.wide)
                blocks = [row(i, label_len) for i in range(n_rows)]
                msg = meta_message(self.wide, blocks, [action(0)])
                full = len(tj(msg))
                self.assertGreater(full, 16384)
                fake._tele_pub(msg, "b")
                self.assertEqual(len(fake.sent), 1)
                text = fake.sent[0][1]
                got = json.loads(text)
                kept = len(got["b"])
                self.assertLessEqual(len(text), 16384)
                self.assertEqual(got["b"], blocks[:kept])  # the FIRST rows
                self.assertEqual(got["tc"], n_rows - kept)  # `tc` says how many went
                self.assertEqual(got["a"], [action(0)])
                one_more = dict(msg, b=blocks[: kept + 1], tc=n_rows - kept - 1)
                self.assertGreater(len(tj(one_more)), 16384)  # one row more would not fit
                self.assertEqual((fake._tele_cut, fake._tele_drop), (1, 0))
                self.assertEqual(
                    msg["b"], blocks[:kept]
                )  # the caller's dict is the cut one, as for halving

    def test_the_cut_never_touches_the_module_tables(self) -> None:
        fake = Fake(self.wide)
        before = (len(self.wide["TELE_BLOCKS"]), len(self.wide["TELE_ACTIONS"]))
        msg = meta_message(self.wide, [row(i, 55) for i in range(150)])
        fake._tele_pub(msg, "b")
        self.assertEqual((len(self.wide["TELE_BLOCKS"]), len(self.wide["TELE_ACTIONS"])), before)

    def test_an_extreme_action_table_costs_no_block_row(self) -> None:
        blocks = [row(i, 60) for i in range(80)]
        for n_actions in (41, 100, 500):
            with self.subTest(actions=n_actions):
                fake = Fake(self.wide)
                msg = meta_message(self.wide, blocks, [action(i, 60) for i in range(n_actions)])
                self.assertGreater(len(tj(msg)), 16384)
                fake._tele_pub(msg, "b")
                got = json.loads(fake.sent[0][1])
                self.assertEqual(len(got["b"]), 80)
                self.assertEqual([a["x"] for a in got["a"]], list(range(40)))
                self.assertNotIn("tc", got)
                self.assertEqual(fake._tele_drop, 0)

    def test_an_action_table_at_the_monitors_40_is_kept_and_costs_block_rows_only_when_needed(
        self,
    ) -> None:
        fake = Fake(self.wide)
        msg = meta_message(
            self.wide, [row(i, 60) for i in range(100)], [action(i, 60) for i in range(40)]
        )
        fake._tele_pub(msg, "b")
        got = json.loads(fake.sent[0][1])
        self.assertEqual(len(got["a"]), 40)  # never cut below the Monitor's rows
        self.assertLessEqual(len(fake.sent[0][1]), 16384)
        self.assertEqual(got["tc"], 100 - len(got["b"]))
        self.assertLess(len(got["b"]), 100)

    def test_a_message_that_cannot_fit_even_without_rows_is_dropped_and_counted(self) -> None:
        fake = Fake(self.wide)
        huge = [{"x": i, "n": "n", "l": "A" * 600, "o": []} for i in range(40)]
        msg = meta_message(self.wide, [row(i) for i in range(5)], huge)
        fake._tele_pub(msg, "b")
        self.assertEqual(fake.sent, [])
        self.assertEqual((fake._tele_cut, fake._tele_drop), (1, 1))

    def test_a_message_under_the_cap_is_sent_whole_and_uncounted(self) -> None:
        fake = Fake(self.wide)
        msg = meta_message(self.wide, [row(i) for i in range(10)], [action(0)])
        fake._tele_pub(msg, "b")
        self.assertEqual(json.loads(fake.sent[0][1]), json.loads(tj(msg)))
        self.assertEqual((fake._tele_cut, fake._tele_drop), (0, 0))

    def test_bar_and_event_messages_keep_8192_and_the_halving(self) -> None:
        fake = Fake(self.wide)
        values = {f"{i}.value": 123456.789 + i for i in range(700)}
        msg = {"v": 1, "k": "bar", "s": "GraphStrategy-D78FT", "n": 1, "x": dict(values)}
        total = len(values)
        self.assertGreater(len(tj(msg)), 8192)
        fake._tele_pub(msg, "x")
        got = json.loads(fake.sent[0][1])
        # the reference: halve until it fits, `tc` = values left out (the version 28 rule)
        pairs = list(values.items())
        while len(tj(dict(msg, x=dict(pairs), tc=total - len(pairs)))) > 8192 and pairs:
            pairs = pairs[: len(pairs) // 2]
        self.assertEqual(list(got["x"].items()), pairs)
        self.assertEqual(got["tc"], total - len(pairs))
        self.assertLessEqual(len(fake.sent[0][1]), 8192)
        self.assertEqual((fake._tele_cut, fake._tele_drop), (1, 0))

    def test_a_bar_message_between_8192_and_16384_is_not_allowed_through(self) -> None:
        fake = Fake(self.wide)
        msg = {"v": 1, "k": "bar", "x": {f"{i}.value": 1.5 for i in range(1500)}}
        self.assertGreater(len(tj(msg)), 12000)
        fake._tele_pub(msg, "x")
        self.assertLessEqual(len(fake.sent[0][1]), 8192)

    def test_an_event_message_over_8192_is_dropped_not_cut(self) -> None:
        fake = Fake(self.wide)
        fake._tele_pub({"v": 1, "k": "ev", "d": "x" * 9000})
        self.assertEqual(fake.sent, [])
        self.assertEqual((fake._tele_cut, fake._tele_drop), (0, 1))
        fake._tele_pub({"v": 1, "k": "ev", "d": "x" * 8000})
        self.assertEqual(len(fake.sent), 1)  # under 8192 goes
        head = len(tj({"v": 1, "k": "ev", "d": ""}))
        fake._tele_pub({"v": 1, "k": "ev", "d": "x" * (8192 - head)})  # 8192 itself goes
        self.assertEqual(len(fake.sent[-1][1]), 8192)
        fake._tele_pub({"v": 1, "k": "ev", "d": "x" * (8193 - head)})  # 8193 does not
        self.assertEqual(len(fake.sent), 2)
        self.assertEqual(fake._tele_drop, 2)

    def test_meta_boundary_at_the_cap(self) -> None:
        fake = Fake(self.wide)
        blocks = [row(i) for i in range(80)]
        pad = 16384 - len(tj(meta_message(self.wide, blocks, [])))
        self.assertGreater(pad, 0)
        edge = meta_message(self.wide, blocks, [{"x": 0, "n": "n", "l": "A" * (pad - 29), "o": []}])
        self.assertEqual(len(tj(edge)), 16384)
        fake._tele_pub(edge, "b")
        self.assertEqual(len(fake.sent[0][1]), 16384)  # exactly the cap goes whole
        self.assertEqual(fake._tele_cut, 0)
        over = meta_message(self.wide, blocks, [{"x": 0, "n": "n", "l": "A" * (pad - 28), "o": []}])
        self.assertEqual(len(tj(over)), 16385)
        fake._tele_pub(over, "b")
        got = json.loads(fake.sent[1][1])
        self.assertEqual((len(got["b"]), got["tc"]), (79, 1))  # one over: exactly one row goes

    def test_the_kept_rows_may_fill_the_cap_exactly(self) -> None:
        # 90 rows of one length (two-digit keys); the largest prefix that fits is 80 rows plus `"tc":10`, and
        # the filler in `a` is chosen so that this prefix is EXACTLY 16,384 characters (it must still be kept)
        blocks = [row(i) for i in range(10, 100)]
        plain = {"x": 0, "n": "n", "l": "", "o": []}
        kept = dict(meta_message(self.wide, blocks[:80], [plain]), tc=10)
        fill = 16384 - len(tj(kept))
        self.assertGreater(fill, 0)
        actions = [dict(plain, l="A" * fill)]
        self.assertEqual(len(tj(dict(meta_message(self.wide, blocks[:80], actions), tc=10))), 16384)
        fake = Fake(self.wide)
        fake._tele_pub(meta_message(self.wide, blocks, actions), "b")
        got = json.loads(fake.sent[0][1])
        self.assertEqual((len(got["b"]), got["tc"]), (80, 10))
        self.assertEqual(len(fake.sent[0][1]), 16384)
        self.assertEqual(got["b"], json.loads(tj(blocks[:80])))

    def test_the_meta_is_repeated_with_the_whole_table(self) -> None:
        fake = Fake(self.wide)
        for n in range(1, 125):
            fake.bar(n)
        metas = [m for m in fake.messages() if m["k"] == "meta"]
        self.assertEqual(len(metas), 2)  # the first bar and bar 121
        self.assertTrue(all(len(m["b"]) == 80 and "tc" not in m for m in metas))
        bars = [m for m in fake.messages() if m["k"] == "bar"]
        self.assertEqual(len(bars), 124)
        self.assertTrue(all(len(b["x"]) == 80 and "tc" not in b for b in bars))
        self.assertEqual(fake._tele_err, 0)


class TestTheMessagesTheMonitorGets(unittest.TestCase):
    """
    The messages of the next tests are also stored (`d78_meta_messages.json`, copied to
    `dashboard/d78_meta_messages.json`), so the Monitor service's own test can feed them to its real parser.
    """

    @staticmethod
    def build() -> dict[str, Any]:
        wide = runtime(compiled(wide_like()))
        fake = Fake(wide)
        for n in range(1, 4):
            fake.bar(n)
        texts = [t for _, t in fake.sent]
        big = runtime(compiled(largest()))
        fake_big = Fake(big)
        fake_big.bar(1)
        cut = Fake(wide)
        cut._tele_pub(
            meta_message(
                wide, [row(i, 60) for i in range(100)], [action(i, 60) for i in range(40)]
            ),
            "b",
        )
        return {
            "wide_meta": texts[0],
            "wide_bars": [t for t in texts if json.loads(t)["k"] == "bar"],
            "wide_keys_ind": [b["k"] for b in wide["TELE_BLOCKS"] if b["c"] == "ind"],
            "largest_meta": fake_big.sent[0][1],
            "cut_meta": cut.sent[0][1],
        }

    def test_the_stored_messages_are_what_the_compiler_makes_now(self) -> None:
        built = self.build()
        if os.environ.get("D78_WRITE_FIXTURE") == "1":
            MESSAGES.write_text(json.dumps(built, indent=1, sort_keys=True) + "\n", newline="\n")
        self.assertEqual(json.loads(MESSAGES.read_text()), built)

    def test_the_stored_messages_have_the_documented_sizes_and_the_pinned_digest(self) -> None:
        stored = json.loads(MESSAGES.read_text())
        self.assertGreater(len(stored["wide_meta"]), 8192)
        self.assertLessEqual(len(stored["wide_meta"]), 16384)
        self.assertLessEqual(len(stored["largest_meta"]), 16384)
        self.assertLessEqual(len(stored["cut_meta"]), 16384)
        cut = json.loads(stored["cut_meta"])
        self.assertGreater(cut["tc"], 0)
        self.assertEqual(len(cut["b"]) + cut["tc"], 100)
        self.assertEqual(len(cut["a"]), 40)
        self.assertEqual(hashlib.sha256(MESSAGES.read_bytes()).hexdigest(), MESSAGES_SHA256)
        self.assertNotIn(b"\r", MESSAGES.read_bytes())


if __name__ == "__main__":
    unittest.main()
