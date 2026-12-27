"""
Patch D78: the Monitor service takes the whole block table of a compiler version 29 strategy.

The messages come from the REAL compiler (`fixtures/d78_meta_messages.json`, made by
`platform/api/tests/test_d78_full_table.py` from the generated `_tele_pub` of a module compiled by version
29; the API test fails if the file stops being what the compiler writes, and both tests pin the same
digest). They are fed to the real `parse_telemetry`, the real stream parser and the real `TelemetryBook`;
and to the telemetry module as it was before D77 (`fixtures/d78_pre_d77_telemetry.txt`, the text of
an earlier `dashboard/telemetry.py`), to show that a rollback of the Monitor still takes them.

The Monitor service itself is not changed by D78.
"""

from __future__ import annotations

import hashlib
import json
import types
import unittest
from pathlib import Path
from typing import Any

from dashboard import parser, telemetry
from dashboard.telemetry import TelemetryBook, parse_telemetry

FIXTURES = Path(__file__).parent / "fixtures"
MESSAGES = FIXTURES / "d78_meta_messages.json"
OLD_SOURCE = FIXTURES / "d78_pre_d77_telemetry.txt"
MESSAGES_SHA256 = "6ea55457ad515eebed48e5207a59cd2a9a71f4c7fe3b0c00018693a91bf80e0b"
OLD_SHA256 = "2e8f1a7dd462856d2714315d2beed074c06eb0ae71c5004959595b5d0cf0b455"
NOW = 1_800_000_000.0
META_CAP = 16384  # the compiler's cap for a meta message (`META_MAX_BYTES`)
SID = "GraphStrategy-D78FT"


def stored() -> dict[str, Any]:
    return json.loads(MESSAGES.read_text(encoding="utf-8"))


def pre_d77() -> types.ModuleType:
    """The telemetry module of the Monitor as it was before D77, loaded from its text."""
    module = types.ModuleType("dashboard.telemetry_pre_d77")
    module.__package__ = "dashboard"
    exec(
        compile(OLD_SOURCE.read_text(encoding="utf-8"), "telemetry_pre_d77.py", "exec"),
        vars(module),
    )
    return module


def stream_fields(text: str) -> dict[str, str]:
    """What the message bus writes to Redis for `publish_signal("tlmd78", text)`, as the consumer reads it."""
    payload = {
        "type": "Signal",
        "data_type": {"type_name": "SignalTlmd78", "metadata": {}},
        "payload": {"name": "tlmd78", "value": text},
    }
    return {
        "topic": "data.SignalTlmd78",
        "type": "Signal",
        "payload": json.dumps(payload, separators=(",", ":")),
    }


class TestTheFixtures(unittest.TestCase):
    def test_the_files_are_the_ones_the_api_test_pins(self) -> None:
        self.assertEqual(hashlib.sha256(MESSAGES.read_bytes()).hexdigest(), MESSAGES_SHA256)
        self.assertEqual(hashlib.sha256(OLD_SOURCE.read_bytes()).hexdigest(), OLD_SHA256)

    def test_the_messages_are_what_the_compiler_cap_allows(self) -> None:
        docs = stored()
        for name in ("wide_meta", "largest_meta", "cut_meta"):
            self.assertLessEqual(len(docs[name]), META_CAP, name)
            self.assertLess(len(docs[name]), telemetry.MAX_MESSAGE_CHARS - 3000, name)
        self.assertGreater(len(docs["wide_meta"]), 8192)  # the size the compiler used to halve
        self.assertTrue(all(len(t) < 8192 for t in docs["wide_bars"]))

    def test_the_cap_leaves_room_under_the_monitors_limit(self) -> None:
        self.assertEqual(telemetry.MAX_MESSAGE_CHARS, 20_000)
        self.assertGreaterEqual(telemetry.MAX_MESSAGE_CHARS - META_CAP, 3000)
        self.assertEqual(pre_d77().MAX_MESSAGE_CHARS, 20_000)  # and before D77


class TestTheWholeWideTable(unittest.TestCase):
    def test_every_row_arrives_and_the_labels_are_whole(self) -> None:
        docs = stored()
        sent = json.loads(docs["wide_meta"])
        self.assertEqual(len(sent["b"]), 80)
        got = parse_telemetry(docs["wide_meta"])
        assert got is not None
        self.assertEqual(got["t"], "meta")
        self.assertEqual([b["k"] for b in got["b"]], [b["k"] for b in sent["b"]])
        self.assertEqual([b["l"] for b in got["b"]], [b["l"] for b in sent["b"]])  # nothing cut
        self.assertEqual([b["o"] for b in got["b"]], [b["o"] for b in sent["b"]])
        self.assertEqual(len(got["a"]), 11)
        self.assertEqual(got["cv"], 30)
        labels = {b["l"] for b in got["b"]}
        self.assertIn(
            "Volume Profile POC (100,245) Previous POC", labels
        )  # 41 characters: was cut to 40
        self.assertIn("Kronos forecast (96,6) Spread (p90 - p10)", labels)

    def test_a_label_of_60_characters_survives_and_one_of_61_does_not_matter(self) -> None:
        sent = json.loads(stored()["wide_meta"])
        sent["b"][0]["l"] = "L" * 60
        got = parse_telemetry(json.dumps(sent, separators=(",", ":")))
        assert got is not None
        self.assertEqual(got["b"][0]["l"], "L" * 60)  # the Monitor keeps 60
        sent["b"][0]["l"] = "L" * 61
        got = parse_telemetry(json.dumps(sent, separators=(",", ":")))
        assert got is not None
        self.assertEqual(got["b"][0]["l"], "L" * 60)  # the compiler never sends more than 60

    def test_through_the_stream_parser_as_redis_delivers_it(self) -> None:
        text = stored()["wide_meta"]
        fields = stream_fields(text)
        self.assertGreater(len(fields["payload"]), len(text))  # the quotes are escaped once more
        event = parser.parse_entry(fields)
        assert event is not None
        self.assertEqual(event["kind"], "telemetry")
        self.assertEqual(len(event["msg"]["b"]), 80)

    def test_the_indicator_series_are_kept_for_every_ind_row(self) -> None:
        docs = stored()
        book = TelemetryBook()
        for text in [docs["wide_meta"], *docs["wide_bars"]]:
            message = parse_telemetry(text)
            assert message is not None
            book.apply(message, NOW)
        ind = docs["wide_keys_ind"]
        self.assertGreater(len(ind), 16)  # the old cap
        self.assertLessEqual(len(ind), telemetry.SERIES_KEYS)
        got: dict[str, Any] = {}
        for i in range(0, len(ind), 8):
            got |= book.series(SID, ind[i : i + 8])
        self.assertEqual(sorted(got), sorted(ind))
        self.assertTrue(all(len(points) == 3 for points in got.values()))
        latest = book.latest(SID, now=NOW)
        self.assertEqual(len(latest["meta"]["b"]), 80)
        self.assertEqual(len(latest["meta"]["a"]), 11)
        self.assertEqual(len(latest["bar"]["x"]), 80)

    def test_a_table_sent_again_changes_nothing(self) -> None:
        docs = stored()
        book = TelemetryBook()
        for text in [docs["wide_meta"], *docs["wide_bars"], docs["wide_meta"]]:
            message = parse_telemetry(text)
            assert message is not None
            book.apply(message, NOW)
        ind = docs["wide_keys_ind"]
        got = book.series(SID, ind[:8])
        self.assertTrue(all(len(points) == 3 for points in got.values()))  # the points stayed


class TestTheLargestAndTheCutTable(unittest.TestCase):
    def test_the_largest_table_the_catalog_builds(self) -> None:
        docs = stored()
        sent = json.loads(docs["largest_meta"])
        self.assertEqual(len(sent["b"]), 80)
        self.assertEqual(
            len(sent["a"]), 40
        )  # the compiler sends the 40 action rows the Monitor reads
        self.assertNotIn("tc", sent)
        got = parse_telemetry(docs["largest_meta"])
        assert got is not None
        self.assertEqual([b["k"] for b in got["b"]], [b["k"] for b in sent["b"]])
        self.assertEqual([a["x"] for a in got["a"]], list(range(40)))
        self.assertEqual(got["a"][0]["l"], sent["a"][0]["l"])

    def test_a_cut_table_arrives_as_far_as_it_goes(self) -> None:
        docs = stored()
        sent = json.loads(docs["cut_meta"])
        self.assertGreater(sent["tc"], 0)
        got = parse_telemetry(docs["cut_meta"])
        assert got is not None
        self.assertEqual(len(got["b"]), len(sent["b"]))  # every row that was sent
        self.assertEqual(
            len(got["b"]) + sent["tc"], 100
        )  # `tc` says how many the compiler left out
        self.assertEqual([b["k"] for b in got["b"]], [f"{i}.value" for i in range(len(sent["b"]))])
        book = TelemetryBook()
        book.apply(got, NOW)
        self.assertEqual(len(book.latest(SID, now=NOW)["meta"]["b"]), len(sent["b"]))


class TestARollbackOfTheMonitor(unittest.TestCase):
    """The Monitor as it was before D77 still takes the new, larger messages (it has the same 20,000 limit)."""

    def test_every_message_is_accepted_with_every_row(self) -> None:
        old = pre_d77()
        docs = stored()
        for name in ("wide_meta", "largest_meta", "cut_meta"):
            with self.subTest(message=name):
                sent = json.loads(docs[name])
                got = old.parse_telemetry(docs[name])
                assert got is not None
                self.assertEqual([b["k"] for b in got["b"]], [b["k"] for b in sent["b"]])
                self.assertEqual(len(got["a"]), min(len(sent["a"]), 40))
        for text in docs["wide_bars"]:
            self.assertIsNotNone(old.parse_telemetry(text))

    def test_the_old_book_shows_the_whole_table_and_keeps_its_own_16_series(self) -> None:
        old = pre_d77()
        docs = stored()
        book = old.TelemetryBook()
        for text in [docs["wide_meta"], *docs["wide_bars"]]:
            message = old.parse_telemetry(text)
            assert message is not None
            book.apply(message, NOW)
        latest = book.latest(SID, now=NOW)
        self.assertEqual(len(latest["meta"]["b"]), 80)  # the table: every row
        self.assertEqual(len(latest["bar"]["x"]), 80)
        kept = book.series(SID, docs["wide_keys_ind"][:8]) | book.series(
            SID, docs["wide_keys_ind"][8:16]
        )
        self.assertGreater(len(kept), 0)  # a series for at most 16 keys, as before D77
        self.assertEqual(old.SERIES_KEYS, 16)

    def test_the_limit_is_on_the_message_text_in_both(self) -> None:
        for module in (telemetry, pre_d77()):
            base = json.loads(stored()["wide_meta"])
            base["d"] = ""
            head = len(json.dumps(base, separators=(",", ":")))
            limit = module.MAX_MESSAGE_CHARS
            self.assertGreater(
                limit - head, 3000
            )  # the largest message of the compiler is far below
            base["d"] = "x" * (limit - head)
            at_limit = json.dumps(base, separators=(",", ":"))
            self.assertEqual(len(at_limit), limit)
            self.assertIsNotNone(module.parse_telemetry(at_limit))  # exactly the limit is taken
            base["d"] = "x" * (limit - head + 1)
            self.assertIsNone(module.parse_telemetry(json.dumps(base, separators=(",", ":"))))


if __name__ == "__main__":
    unittest.main()
