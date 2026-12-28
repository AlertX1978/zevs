"""Z-T1 and Z-T3 as far as the record goes: documents, the two clocks, the cert serial."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path

from zevs_premium import signing, state

from tests import contract

KEYS = contract.release_keys()


def device(name: str = "computer_a") -> bytes:
    return contract.public(name)


def entry(item: dict, cert: dict) -> dict:
    return {
        "doc": item["doc"],
        "sig": item["sig"],
        "cert": {"doc": cert["doc"], "sig": cert["sig"]},
    }


def answer(state_word: str, kind: str, document: str, cert: str = "cert") -> dict:
    documents = contract.data()["documents"]
    return {"state": state_word, kind: documents[document], "cert": documents[cert]}


def record_of(lease: str | None = "lease", notice: str | None = None) -> dict:
    documents = contract.data()["documents"]
    record = state.empty_record(signing.b64u_encode(device()))
    for kind, name in (("lease", lease), ("notice", notice)):
        if name:
            record[kind] = entry(documents[name], documents["cert"])
    return record


class Accepted(unittest.TestCase):
    def test_the_state_table_of_the_contract(self):
        for case in contract.data()["accept"]:
            with self.subTest(case["name"]):
                record = state.empty_record()
                for kind in ("lease", "notice"):
                    if case[kind]:
                        record[kind] = entry(case[kind], case.get(f"{kind}_cert") or case["cert"])
                        state.verify_saved(
                            kind,
                            record[kind],
                            device(case["computer"]),
                            KEYS,
                            highest_serial=0 if case.get("from_disk") else case["highest_serial"],
                        )
                got = state.judge(record, device(case["computer"]), KEYS, case["now"]).state
                # the contract writes `active` where the page shows `offline`
                self.assertEqual("active" if got == "offline" else got, case["state"])

    def test_every_wrong_example_is_refused_for_its_reason(self):
        for case in contract.data()["refuse"]:
            with self.subTest(case["name"]), self.assertRaises(signing.Refused) as caught:
                if case["as"] == "lease-key":
                    signing.open_cert(case["item"], KEYS)
                else:
                    fields, _ = state.verify_saved(
                        case["as"],
                        entry(case["item"], case["cert"]),
                        device(case["computer"]),
                        KEYS,
                        highest_serial=case["highest_serial"],
                    )
                    if case["now"] >= fields["valid_until"]:
                        raise signing.Refused("expired")
            self.assertEqual(caught.exception.reason, case["refuse"])


class HighestTime(unittest.TestCase):
    def test_the_stories_of_the_contract(self):
        documents = contract.data()["documents"]
        for case in contract.data()["highest_time"]:
            highest = 0
            for step in case["steps"]:
                if step["do"] in ("received", "read_from_disk"):
                    fields = json.loads(base64.b64decode(documents[step["document"]]["doc"]))
                    change = state.received_time
                    if step["do"] == "read_from_disk":
                        change = state.raised_time
                    highest = change(highest, fields["kind"], fields)
                # `server_time` is not signed: nothing of the record is changed by it
                self.assertEqual(highest, step["highest"], case["name"])
                self.assertEqual(state.now_of(step["clock"], highest), step["now"], case["name"])


class CertSerial(unittest.TestCase):
    def test_the_stories_of_the_contract(self):
        for case in contract.data()["cert_serial"]:
            record = state.empty_record()
            for step in case["steps"]:
                with self.subTest(case["name"], step=step["do"]):
                    if step["do"] == "use_stored":
                        stored = entry(step["lease"], step["cert"])
                        judged = state.judge(
                            record | {"lease": stored, "notice": None},
                            device(),
                            KEYS,
                            contract.data()["now"],
                        )
                        self.assertEqual(judged.lease is not None, step["usable"])
                    elif "lease" in step:
                        given = {"state": "active", "lease": step["lease"], "cert": step["cert"]}
                        record, why = state.apply_answer(record, given, device(), KEYS)
                        self.assertEqual(why is None, step["accepted"])
                    else:
                        record, _ = state.apply_answer(
                            record,
                            {"state": "no_licence", "cert": step["cert"]},
                            device(),
                            KEYS,
                        )
                    self.assertEqual(record["highest_serial"], step["highest_after"])


class Answers(unittest.TestCase):
    def test_a_lease_sets_the_time_and_removes_the_notice(self):
        record = record_of("lease", "notice_refunded")
        self.assertEqual(state.judge(record, device(), KEYS, 0).state, "ended")
        new, why = state.apply_answer(
            record, answer("active", "lease", "lease_renewed"), device(), KEYS
        )
        self.assertIsNone(why)
        self.assertIsNone(new["notice"])
        self.assertEqual(state.judge(new, device(), KEYS, 0).state, "active")

    def test_a_notice_keeps_the_lease(self):
        new, why = state.apply_answer(
            record_of(), answer("ended", "notice", "notice_refunded"), device(), KEYS
        )
        self.assertIsNone(why)
        self.assertIsNotNone(new["lease"])
        licence = state.judge(new, device(), KEYS, contract.data()["now"])
        self.assertEqual((licence.state, licence.reason), ("ended", "refunded"))

    def test_nothing_else_changes_the_record(self):
        record = record_of()
        for given in (
            {"state": "no_licence"},
            {"state": "reconnect"},
            {"state": "something new"},
            {"state": "active", "lease": None, "cert": None},
            {"state": "ended", "notice": None, "cert": None},
            {"state": "moved", "notice": {"doc": "x", "sig": "y"}, "cert": {}},
            {},
        ):
            with self.subTest(given=given):
                self.assertEqual(state.apply_answer(record, given, device(), KEYS)[0], record)

    def test_offline_and_paused(self):
        record, start = record_of(), contract.data()["now"]
        for after, word in (
            (state.OFFLINE_AFTER_SECONDS - 1, "active"),
            (state.OFFLINE_AFTER_SECONDS, "offline"),
            (state.MAX_LEASE_SECONDS - 1, "offline"),
            (state.MAX_LEASE_SECONDS, "paused"),
        ):
            with self.subTest(after=after):
                self.assertEqual(state.judge(record, device(), KEYS, start + after).state, word)

    def test_setting_the_clock_back_wins_nothing(self):
        record = record_of()
        record["highest_time"] = contract.data()["now"] + state.MAX_LEASE_SECONDS
        self.assertEqual(state.judge(record, device(), KEYS, 1).state, "paused")


class TheLockReads(unittest.TestCase):
    def read(self, text: str | None) -> state.Licence:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "licence.json"
            if text is not None:
                path.write_text(text)
            return state.read_licence(path, KEYS, contract.data()["now"])

    def test_a_good_file_is_usable(self):
        self.assertTrue(self.read(json.dumps(record_of())).usable)

    def test_anything_else_is_locked_and_never_an_error(self):
        other = record_of() | {"computer": signing.b64u_encode(device("computer_b"))}
        for text in (
            None,
            "",
            "{",
            "[]",
            "null",
            "[" * 100_000,
            '{"computer": 5}',
            json.dumps(other),
            json.dumps(record_of() | {"lease": {"doc": 1}}),
            json.dumps(record_of() | {"highest_time": "soon", "lease": None}),
            json.dumps(record_of()) + " " * state.MAX_RECORD_BYTES,
        ):
            with self.subTest(text=(text or "")[:40]):
                self.assertFalse(self.read(text).usable)


class AtomicWrite(unittest.TestCase):
    def test_the_old_file_stays_when_writing_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.json"
            state.write_json(path, {"a": 1})
            original = os.replace
            os.replace = lambda *_: (_ for _ in ()).throw(OSError("disk full"))
            try:
                with self.assertRaises(OSError):
                    state.write_json(path, {"a": 2})
            finally:
                os.replace = original
            self.assertEqual(state.read_json(path), {"a": 1})
            self.assertEqual(os.listdir(folder), ["run.json"])


if __name__ == "__main__":
    unittest.main()
