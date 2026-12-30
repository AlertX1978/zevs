"""Z-T3, Z-T4 and the agent's half of Z-T5a: connect, licence, download, switch and result."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import threading
import unittest
from unittest import mock

import httpx
from zevs_premium import agent as agent_module
from zevs_premium import shop as shop_module
from zevs_premium import signing, state

from tests import contract
from tests.fakeshop import T0
from tests.rig import CODE, Rig

DAY = 86400


class Connecting(Rig):
    def test_nothing_is_sent_before_a_computer_is_connected(self):
        for _ in range(3):
            self.later(DAY)
            self.tick()
        self.command("check")
        self.tick()
        self.assertEqual(self.shop.requests, [])
        self.assertEqual(self.agent.status()["licence"]["state"], "none")

    def test_the_link_the_way_back_and_the_first_package(self):
        folder = self.publish("1.1.0.1")
        self.command("connect", host="localhost:3400")
        status = self.tick()
        self.assertEqual(status["connection"]["state"], "waiting")
        request = signing.b64u_decode(status["connection"]["url"].rsplit("/", 1)[1])
        self.assertEqual(status["connection"]["url"][:25], "http://shop.test/connect/")
        self.assertEqual(request[:4], bytes((1, 2)) + (3400).to_bytes(2, "big"))
        self.assertEqual(request[4:36], self.agent.device)
        self.assertEqual(request[52:], bytes((0, 1, 0, 1, 0, 0)))
        self.assertEqual(status["connection"]["check"], signing.check_number(self.agent.device))

        status = self.connect()
        self.assertEqual(status["connection"]["state"], "connected")
        self.assertEqual(status["connection"]["account"], "a***@example.com")
        self.assertEqual(status["licence"]["state"], "active")
        self.assertEqual(status["package"]["state"], "ready")
        self.assertEqual(status["package"]["version"], "1.1.0.1")
        self.assertEqual(self.current(), ("free", None))  # nothing switches without a click
        self.assertEqual([r["result"] for r in self.shop.reports], ["finished"])
        record = state.read_json(self.root / "premium" / "run" / "licence.json")
        self.assertEqual(signing.b64u_decode(record["computer"]), self.agent.device)
        self.assertTrue((self.root / "premium" / "packages" / folder / "manifest.sig").is_file())
        self.assertTrue((self.root / "premium" / "run" / "tools-token").read_text())

    def test_a_state_that_is_unknown_old_or_used_sends_nothing(self):
        self.command("finish", code=CODE, state="A" * 22)
        self.tick()
        self.assertEqual(self.agent.status()["connection"]["error"], "state_unknown")
        self.command("connect", host="127.0.0.1:3400")
        self.tick()
        secret = self.link_state()
        for given in ("A" * 22, secret + "x", 5, "ü"):
            self.command("finish", code=CODE, state=given)
            self.tick()
            self.assertEqual(self.agent.status()["connection"]["error"], "state_unknown")
        self.later(1800)
        self.command("finish", code=CODE, state=secret)
        self.tick()
        self.assertEqual(self.shop.requests, [])
        self.command("connect", host="127.0.0.1:3400")
        self.tick()
        secret = self.link_state()
        self.shop.codes.add(CODE)
        self.command("finish", code=CODE, state=secret)
        self.tick()
        asked = self.shop.count("connect")
        self.command("finish", code=CODE, state=secret)  # used
        self.tick()
        self.assertEqual(self.shop.count("connect"), asked)
        self.assertEqual(asked, 1)

    def test_a_typed_code_and_a_wrong_one(self):
        self.command("finish", code="hello", state=None)
        self.tick()
        self.assertEqual(self.agent.status()["connection"]["error"], "code_invalid")
        self.assertEqual(self.shop.requests, [])
        self.command("finish", code="conn oiabc defgh jkmnp qrstv", state=None)
        self.tick()
        self.assertEqual(self.shop.requests[-1][2]["code"], CODE)
        self.assertEqual(self.agent.status()["connection"]["error"], "code_invalid")
        self.shop.codes.add(CODE)
        self.command("finish", code=CODE, state=None)
        self.tick()
        self.assertEqual(self.agent.status()["connection"]["state"], "connected")

    def test_a_click_of_long_ago_is_not_done(self):
        self.turn_on()
        number = self.current()
        self.command("remove")
        self.wall += agent_module.COMMAND_TOO_OLD + 1
        self.agent = self.start()
        self.tick()
        self.assertEqual(self.current(), number)


class Licence(Rig):
    def test_only_a_signed_notice_or_the_end_of_the_lease_ends_it(self):
        self.shop.release = None
        self.connect()
        for trouble in ("down", "login_page", "403", "500", "tls"):
            with self.subTest(trouble):
                self.shop.trouble = trouble
                self.later(DAY)
                before = len(self.shop.requests)
                status = self.tick()
                self.assertEqual(len(self.shop.requests), before + 1)
                self.assertIn(status["licence"]["state"], ("active", "offline"))
        self.later(14 * DAY)
        self.assertEqual(self.tick()["licence"]["state"], "paused")
        self.shop.trouble = ""
        self.later(3600)
        self.assertEqual(self.tick()["licence"]["state"], "active")

    def test_after_a_failure_5_and_5_then_15_minutes(self):
        self.connect()
        self.shop.trouble = "down"
        self.later(DAY)
        self.tick()
        for wait in (300, 300, 900, 900):
            before = self.shop.count("lease")
            self.later(wait - 1)
            self.tick()
            self.assertEqual(self.shop.count("lease"), before, wait)
            self.later(1)
            self.tick()
            self.assertEqual(self.shop.count("lease"), before + 1, wait)

    def test_429_is_not_a_failure(self):
        self.shop.state, self.shop.again_in, self.shop.order = "no_licence", 15, "confirming"
        self.connect()
        self.assertEqual(self.agent.status()["order"], "confirming")
        self.shop.trouble = "429"
        for _ in range(3):
            self.later(60)
            self.tick()
        self.shop.trouble = ""
        self.later(60)
        before = self.shop.count("lease")
        self.tick()
        self.assertEqual(self.shop.count("lease"), before + 1)
        self.assertEqual(self.agent.failures, 0)

    def test_a_clock_20_days_ahead_asks_once_more_and_no_loop(self):
        self.connect()
        self.wall += 20 * DAY
        self.steady += DAY
        self.shop.now += DAY
        before = len(self.shop.requests)
        status = self.tick()
        for _ in range(5):
            status = self.tick()
        self.assertLessEqual(len(self.shop.requests) - before, 4)  # one question, sent twice
        self.assertEqual(status["clock_off_seconds"], 19 * DAY)
        self.assertEqual(status["licence"]["state"], "paused")

    def test_a_refund_and_a_new_purchase(self):
        self.turn_on()
        number = self.current()
        self.shop.state = "ended"
        self.later(DAY)
        status = self.tick()
        self.assertEqual(
            (status["licence"]["state"], status["licence"]["reason"]), ("ended", "refunded")
        )
        self.assertEqual(self.current(), number)  # the Premium code keeps running
        self.shop.state = "active"
        self.later(DAY)
        self.assertEqual(self.tick()["licence"]["state"], "active")

    def ask_for_a_refund(self):
        self.shop.ask_for_a_refund()

    def keep_premium(self):
        self.shop.keep_premium()

    def status_after(self, seconds):
        self.later(seconds)
        return self.tick()

    def test_a_refund_request_stops_and_keeping_premium_goes_on_without_connecting(self):
        self.turn_on()
        connects = self.shop.count("connect")
        self.ask_for_a_refund()
        status = self.status_after(DAY)
        self.assertEqual(
            (status["licence"]["state"], status["licence"]["reason"]), ("ended", "refund_requested")
        )
        self.assertFalse(self.agent.licence().usable)
        self.assertEqual(status["connection"]["state"], "connected")
        asked = self.shop.count("lease")
        self.status_after(299)
        self.assertEqual(self.shop.count("lease"), asked)
        self.status_after(1)  # every 5 minutes while the request is open
        self.assertEqual(self.shop.count("lease"), asked + 1)
        told = dict(self.agent.memory["record"])
        status = self.status_after(300)  # the same notice again, with the time of the request
        self.assertEqual(self.agent.memory["record"], told)
        self.assertEqual(status["licence"]["reason"], "refund_requested")
        self.keep_premium()
        status = self.status_after(300)
        self.assertEqual((status["licence"]["state"], status["licence"]["reason"]), ("active", ""))
        self.assertTrue(self.agent.licence().usable)
        self.assertEqual(self.shop.count("connect"), connects)

    def test_connecting_while_a_refund_is_asked_shows_the_refund_and_keeping_brings_premium(self):
        self.publish("1.1.0.1")
        self.ask_for_a_refund()
        status = self.connect()
        self.assertEqual(
            (status["licence"]["state"], status["licence"]["reason"]), ("ended", "refund_requested")
        )
        self.assertEqual(status["connection"]["state"], "connected")
        self.assertEqual(status["connection"]["error"], "")
        self.assertEqual(status["package"]["state"], "none")
        self.keep_premium()
        status = self.status_after(300)
        self.assertEqual(status["licence"]["state"], "active")
        self.assertIn(status["package"]["state"], ("downloading", "checking", "ready"))
        self.assertEqual(self.shop.count("connect"), 1)

    def test_a_refund_asked_during_the_first_download_leaves_no_failure(self):
        self.publish("1.1.0.1")
        real = self.shop.file

        def file(headers):
            if not self.shop.requested_at:
                self.ask_for_a_refund()
            return real(headers)

        self.shop.file = file
        status = self.connect()
        self.assertEqual((status["package"]["state"], status["package"]["error"]), ("none", ""))
        status = self.status_after(DAY)
        self.assertEqual(status["licence"]["reason"], "refund_requested")
        self.assertEqual((status["package"]["state"], status["package"]["error"]), ("none", ""))
        self.assertEqual(self.shop.reports, [])
        self.keep_premium()
        status = self.status_after(300)  # nobody presses Try again
        self.assertEqual(status["package"]["state"], "ready")
        self.assertEqual([r["result"] for r in self.shop.reports], ["finished"])

    def test_moved_reconnect_and_disconnect(self):
        self.connect()
        self.shop.state = "reconnect"
        self.later(DAY)
        status = self.tick()
        self.assertEqual(status["licence"]["state"], "reconnect")
        self.assertEqual(status["connection"]["state"], "none")
        self.assertTrue(self.agent.licence().usable)  # the running lease stays
        self.shop.state = "active"
        self.later(DAY)
        self.assertEqual(self.tick()["licence"]["state"], "active")
        self.command("disconnect")
        status = self.tick()
        self.assertEqual(status["licence"]["state"], "moved")
        self.assertEqual(status["licence"]["reason"], "disconnected")

    def test_the_attempt_is_on_the_disk_before_the_question_and_stays_until_an_answer(self):
        self.connect()
        self.shop.trouble = "down"
        self.later(DAY)
        self.tick()
        first = self.last_attempt()
        saved = json.loads((self.root / "agent" / "state.json").read_text())
        self.assertEqual(saved["attempt"], first)
        self.agent = self.start()
        self.shop.trouble = ""
        self.tick()
        self.assertEqual(self.last_attempt(), first)
        self.later(DAY)
        self.tick()
        self.assertNotEqual(self.last_attempt(), first)

    def last_attempt(self) -> str:
        return [b for p, _, b in self.shop.requests if p.endswith("/lease")][-1]["attempt"]

    def test_check_now_at_most_every_10_seconds(self):
        self.connect()
        for _ in range(3):
            self.command("check")
            self.tick()
        self.assertEqual(self.shop.count("lease"), 1)
        self.later(10)
        self.command("check")
        self.tick()
        self.assertEqual(self.shop.count("lease"), 2)

    def test_a_lease_of_a_stranger_changes_nothing(self):
        self.connect()
        before = self.agent.memory["record"]
        real = self.shop.signed

        def forged(kind, fields):
            made = real(kind, fields)
            made["sig"] = signing.b64u_encode(bytes(64))
            return made

        self.shop.signed = forged
        self.later(DAY)
        self.tick()
        self.assertEqual(self.agent.memory["record"], before)


class Downloads(Rig):
    def test_broken_off_goes_on_with_range(self):
        self.publish("1.1.0.1")
        self.shop.cuts = [100, 50]
        status = self.connect()
        self.assertEqual(status["package"]["state"], "ready")
        ranges = [h.get("range") for p, h, _ in self.shop.requests if p.endswith("/file")]
        self.assertEqual(ranges, [None, "bytes=100-", "bytes=150-"])
        self.assertEqual(self.pauses, [2, 2])  # bytes came in between: the wait starts again

    def test_the_waits_grow_when_nothing_comes(self):
        self.publish("1.1.0.1")
        self.shop.cuts = [0] * 7
        self.connect()
        self.assertEqual(self.pauses, [2, 5, 15, 60, 300, 900, 900])

    def test_a_used_up_token_gets_a_new_one_at_the_same_byte(self):
        self.publish("1.1.0.1")
        self.shop.cuts = [100]
        real = self.shop.file
        calls = []

        def file(headers):
            calls.append(headers.get("range"))
            if len(calls) == 2:
                self.shop.used_up = 1
            return real(headers)

        self.shop.file = file
        status = self.connect()
        self.assertEqual(status["package"]["state"], "ready")
        self.assertEqual(calls, [None, "bytes=100-", "bytes=100-"])
        self.assertEqual(self.shop.count("package"), 2)

    def test_a_damaged_file_twice_stops_with_checksum(self):
        self.publish("1.1.0.1")
        archive, manifest, signature = self.shop.release
        self.shop.release = (archive[:-1] + bytes((archive[-1] ^ 1,)), manifest, signature)
        status = self.connect()
        self.assertEqual((status["package"]["state"], status["package"]["error"]),
                         ("failed", "checksum"))  # fmt: skip
        self.assertEqual(self.shop.count("file"), 2)
        self.assertEqual(self.shop.reports[-1]["reason"], "checksum")
        self.later(DAY)
        self.tick()
        self.assertEqual(self.shop.count("file"), 2)  # not for ever

    def test_a_wrong_signature(self):
        self.publish("1.1.0.1")
        archive, manifest, _ = self.shop.release
        self.shop.release = (archive, manifest, contract.private("stranger").sign(manifest))
        status = self.connect()
        self.assertEqual(status["package"]["error"], "signature")
        self.assertEqual(self.shop.count("file"), 0)

    def test_no_space(self):
        self.publish("1.1.0.1")
        usage = shutil._ntuple_diskusage(10**9, 10**9, 50 * 1024 * 1024)
        with mock.patch.object(shutil, "disk_usage", return_value=usage):
            status = self.connect()
        self.assertEqual(status["package"]["error"], "disk_full")
        self.assertEqual(status["package"]["numbers"], {"n": 201, "m": 50})
        self.command("try_again")
        self.tick()
        self.assertEqual(self.tick()["package"]["state"], "ready")

    def test_never_an_older_package(self):
        self.turn_on("1.1.0.5")
        self.publish("1.1.0.4")
        files = self.shop.count("file")
        self.later(DAY)
        status = self.tick()
        self.assertEqual(self.shop.count("file"), files)
        self.assertEqual(status["package"]["version"], "1.1.0.5")

    def test_no_package_yet_asks_again_every_hour(self):
        status = self.connect()
        self.assertEqual(status["package"]["state"], "waiting_for_version")
        asked = self.shop.count("package")
        self.later(3600)
        self.tick()
        self.assertEqual(self.shop.count("package"), asked + 1)

    def test_no_package_without_a_licence(self):
        self.publish("1.1.0.1")
        self.shop.state = "no_licence"
        self.connect()
        self.assertEqual(self.shop.count("package"), 0)


class Switching(Rig):
    def test_restart_and_a_good_start(self):
        folder = self.publish("1.1.0.1")
        self.connect()
        self.command("restart")
        status = self.tick()
        self.assertEqual(self.current(), (folder, 1))
        self.assertEqual(status["package"]["state"], "starting")
        self.services.api_answer = None
        self.assertEqual(self.tick()["package"]["state"], "starting")
        self.services.serve(folder)
        status = self.tick()
        self.assertEqual(status["package"]["state"], "active")
        self.assertEqual(self.shop.reports[-1]["result"], "installed")

    def test_lab_or_tools_down_is_named_and_premium_stays(self):
        self.services.lab_up = False
        self.turn_on()
        self.assertEqual(
            self.agent.status()["package"]["parts_down"], []
        )  # they are still starting
        self.later(60)
        status = self.tick()
        self.assertEqual(status["package"]["state"], "active")
        self.assertEqual(status["package"]["parts_down"], ["lab"])
        self.services.lab_up = True
        self.later(60)
        self.assertEqual(self.tick()["package"]["parts_down"], [])

    def test_the_note_goes_back_to_free_and_nothing_is_tried_again(self):
        folder = self.publish("1.1.0.1")
        self.connect()
        self.command("restart")
        self.tick()
        self.note(folder, 1)
        status = self.tick()
        self.assertEqual(self.current(), ("free", 2))
        package = status["package"]
        self.assertEqual(
            (package["state"], package["error"], package["to"]),
            ("rolled_back", "start_api", "free"),
        )
        self.assertEqual(self.shop.reports[-1]["result"], "rolled_back")
        for _ in range(3):
            self.later(DAY)
            self.tick()
        self.assertEqual(self.current(), ("free", 2))
        self.command("try_again")
        self.tick()
        self.assertEqual(self.current(), (folder, 3))

    def test_a_new_package_that_fails_goes_back_to_the_one_before(self):
        old = self.turn_on("1.1.0.1")
        new = self.publish("1.1.0.2")
        self.later(DAY)
        status = self.tick()
        self.assertEqual(
            (status["package"]["state"], status["package"]["previous"]), ("ready", "1.1.0.1")
        )
        self.command("restart")
        self.tick()
        self.assertEqual(self.current()[0], new)
        self.note(new, self.current()[1])
        status = self.tick()
        self.assertEqual(self.current()[0], old)
        self.assertEqual(status["package"]["to"], "previous")
        self.services.serve(old)
        status = self.tick()
        self.assertEqual(status["package"]["state"], "rolled_back")
        self.assertEqual(self.agent.memory["active"]["folder"], old)

    def test_web_that_stays_free_for_a_minute(self):
        folder = self.publish("1.1.0.1")
        self.connect()
        self.command("restart")
        self.tick()
        self.services.api_answer = {"package": folder, "up_seconds": 5}
        self.tick()
        self.later(59)
        self.assertEqual(self.tick()["package"]["state"], "starting")
        self.later(1)
        status = self.tick()
        self.assertEqual(status["package"]["error"], "start_web")
        self.assertEqual(self.current()[0], "free")

    def test_the_launcher_refuses_without_a_note(self):
        self.publish("1.1.0.1")
        self.connect()
        self.command("restart")
        self.tick()
        self.tick()
        self.later(239)
        self.assertEqual(self.tick()["package"]["state"], "starting")
        self.later(1)
        self.assertEqual(self.tick()["package"]["state"], "rolled_back")

    def test_a_later_fallback_with_a_lasting_note(self):
        folder = self.turn_on()
        self.note(folder, self.current()[1])
        self.services.serve("free")
        self.tick()
        self.assertEqual(self.current()[0], "free")

    def test_only_too_slow_leaves_current_alone(self):
        folder = self.turn_on()
        current = self.current()
        self.note(folder, current[1], lasting=False)
        self.services.serve("free")
        status = self.tick()
        self.assertEqual(self.current(), current)
        self.assertEqual(status["package"]["state"], "rolled_back")
        self.agent = self.start()
        self.tick()
        self.assertEqual(self.current(), current)
        (self.root / "inbox" / "fallback.json").unlink()  # the launcher, at its next start
        self.services.serve(folder)
        self.assertEqual(self.tick()["package"]["state"], "active")
        self.assertEqual([r["result"] for r in self.shop.reports].count("rolled_back"), 1)

    def test_remove_and_the_licence_stays(self):
        self.turn_on()
        self.command("remove")
        status = self.tick()
        self.assertEqual(self.current()[0], "free")
        self.assertEqual(status["licence"]["state"], "active")
        self.assertEqual(status["package"]["state"], "ready")
        self.assertFalse(self.agent.memory["premium_on"])
        self.assertTrue(status["package"]["removed"], "the page must not offer it as a new one")
        self.agent = self.start()
        self.assertTrue(self.tick()["package"]["removed"], "remembered across a restart")
        self.command("restart")
        self.assertFalse(self.tick()["package"]["removed"], "turned on again by a click")

    def update(self, up_seconds: int, premium_on: bool = True) -> tuple:
        self.turn_on("1.1.0.1")
        if not premium_on:
            self.command("remove")
            self.tick()
        before = self.current()
        new = self.publish("1.2.0.1")
        self.services.api_answer = {"package": "free", "up_seconds": up_seconds}
        self.services.web_answer = "free"
        self.later(DAY)
        self.agent = self.start("1.2.0")
        status = self.tick()
        return before, new, status

    def test_the_one_switch_without_a_click_after_an_update(self):
        _, new, status = self.update(1799)
        self.assertEqual(self.current()[0], new)
        self.assertEqual(status["package"]["state"], "starting")
        self.services.serve(new)
        self.assertEqual(self.tick()["package"]["state"], "active")

    def test_after_30_minutes_the_page_offers_restart_now(self):
        before, new, status = self.update(1800)
        self.assertEqual(self.current(), before)
        self.assertEqual(status["package"]["state"], "ready")
        self.command("restart")
        self.tick()
        self.assertEqual(self.current()[0], new)

    def test_no_switch_after_an_update_when_premium_was_off(self):
        before, _, status = self.update(100, premium_on=False)
        self.assertEqual(self.current(), before)
        self.assertEqual(status["package"]["state"], "ready")

    def test_update_without_a_package_waits_for_it(self):
        self.turn_on("1.1.0.1")
        current = self.current()
        self.shop.release = None
        self.agent = self.start("1.2.0")
        self.later(DAY)
        status = self.tick()
        self.assertEqual(status["package"]["state"], "waiting_for_version")
        self.assertEqual(self.current(), current)


class AfterTheReview(Rig):
    """One test for each case of the first review (points 1 to 6, 11 to 13 and 15)."""

    def publish_unsigned(self, version: str) -> None:
        self.publish(version)
        archive, manifest, _ = self.shop.release
        self.shop.release = (archive, manifest, bytes(64))

    def next_day(self) -> dict:
        self.later(DAY)
        return self.tick()

    def package_folder(self, folder: str) -> bool:
        return (self.root / "premium" / "packages" / folder).is_dir()

    def test_1_try_again_on_a_failed_download_never_switches(self):
        self.publish("1.1.0.1")
        self.connect()  # ready, not installed
        self.publish_unsigned("1.1.0.2")
        self.assertEqual(self.next_day()["package"]["state"], "failed")
        self.command("try_again")
        self.tick()
        self.assertEqual(self.current(), ("free", None))

    def test_1_try_again_after_remove_does_not_bring_premium_back(self):
        self.turn_on()
        self.publish_unsigned("1.1.0.2")
        self.assertEqual(self.next_day()["package"]["state"], "failed")
        self.command("remove")
        self.tick()
        self.assertEqual(self.current()[0], "free")
        self.command("try_again")
        self.tick()
        self.assertEqual(self.current()[0], "free")

    def test_1_a_click_for_another_state_is_ignored(self):
        self.publish("1.1.0.1")
        self.connect()
        self.command("restart", seen="failed")
        self.tick()
        self.assertEqual(self.current(), ("free", None))
        self.assertEqual(self.agent.request, str(next(self.ids) - 1))  # but it is answered
        self.command("restart", seen="ready")
        self.tick()
        self.assertNotEqual(self.current()[0], "free")

    def test_2_after_going_back_the_new_package_is_still_there_for_try_again(self):
        first = self.turn_on("1.1.0.1")

        def next_version(version: str) -> str:
            folder = self.publish(version)
            self.next_day()
            self.command("restart")
            self.tick()
            return folder

        old = next_version("1.1.0.2")  # on, with 1.1.0.1 kept before it
        self.services.serve(old)
        self.tick()
        new = next_version("1.1.0.3")
        self.note(new, self.current()[1])
        self.tick()
        self.services.serve(old)
        self.tick()  # back on the old one for good
        self.assertTrue(self.package_folder(new))
        self.command("try_again")
        self.tick()
        self.assertEqual(self.current()[0], new)
        self.assertTrue(self.package_folder(new) and self.package_folder(old))
        self.assertFalse(self.package_folder(first))  # two versions at most

    def test_4_an_old_failure_blocks_no_package_after_an_update(self):
        self.turn_on("1.1.0.1")
        self.publish_unsigned("1.1.0.2")
        self.assertEqual(self.next_day()["package"]["state"], "failed")
        self.publish("1.2.0.1")
        self.shop.trouble = "down"  # nothing new is heard: the update alone forgets the failure
        self.agent = self.start("1.2.0")
        self.assertNotEqual(self.tick()["package"]["state"], "failed")
        self.shop.trouble = ""
        status = self.next_day()
        self.assertEqual(
            (status["package"]["state"], status["package"]["version"]), ("starting", "1.2.0.1")
        )

    def test_4_an_old_failure_blocks_no_newer_package(self):
        self.turn_on("1.1.0.1")
        self.publish_unsigned("1.1.0.2")
        self.assertEqual(self.next_day()["package"]["state"], "failed")
        self.publish("1.1.0.3")
        status = self.next_day()
        self.assertEqual(
            (status["package"]["state"], status["package"]["version"]), ("ready", "1.1.0.3")
        )

    def test_5_a_refused_lease_is_said_and_asked_again(self):
        good = self.shop.licence

        def bad(key):
            answer = good(key)
            answer["lease"] = answer["lease"] | {"sig": signing.b64u_encode(bytes(64))}
            return answer

        self.shop.licence = bad
        status = self.connect()
        self.assertEqual(
            (status["licence"]["state"], status["connection"]["error"], status["order"]),
            ("none", "licence_refused", "none"),
        )
        self.next_day()
        attempts = [
            body["attempt"] for path, _, body in self.shop.requests if path.endswith("lease")
        ]
        self.next_day()
        again = [body["attempt"] for path, _, body in self.shop.requests if path.endswith("lease")]
        self.assertEqual(again[-1], attempts[-1])
        self.shop.licence = good
        status = self.next_day()
        self.assertEqual(
            (status["licence"]["state"], status["connection"]["error"]), ("active", "")
        )

    def test_6_a_free_api_without_a_note_is_not_called_premium_on(self):
        folder = self.turn_on()
        self.services.serve("free")
        for _ in range(24):  # 230 seconds since the first answer
            self.tick()
            self.later(10)
        self.services.serve(folder)  # one good answer: the time begins again
        self.tick()
        self.later(10)
        self.services.serve("free")
        for _ in range(24):
            status = self.tick()
            self.later(10)
        self.assertEqual(status["package"]["state"], "active")
        status = self.tick()
        self.assertEqual(
            (status["package"]["state"], status["package"]["to"]), ("rolled_back", "free")
        )
        self.assertEqual(self.current()[0], "free")

    def test_11_a_lost_answer_to_connect_is_asked_again_with_the_same_code(self):
        self.shop.codes.add(CODE)
        self.shop.trouble = "down"
        self.command("finish", code=CODE, state=None)
        self.assertEqual(self.tick()["connection"]["error"], "network")
        for wait, asked in ((5, 2), (15, 3), (45, 4), (600, 4)):
            self.later(wait - 1)
            self.tick()
            self.assertEqual(self.shop.count("connect"), asked - 1 if wait < 600 else 4, wait)
            self.later(1)
            self.tick()
            self.assertEqual(self.shop.count("connect"), asked, wait)
        for file in self.root.rglob("*"):
            if file.is_file():
                self.assertNotIn(CODE.encode(), file.read_bytes(), file.name)
        # and it gets through
        self.command("finish", code=CODE, state=None)
        self.tick()
        self.shop.trouble = ""
        self.later(5)
        status = self.tick()
        self.assertEqual(
            (status["connection"]["state"], status["connection"]["error"]), ("connected", "")
        )

    def test_12_not_connected_from_package_and_active_from_lease_is_no_loop(self):
        self.shop.package = lambda sent: {"state": "not_connected"}
        self.connect()
        for _ in range(118):
            self.later(0.5)
            self.tick()
        self.assertLessEqual(self.shop.count("lease"), 1)

    def test_13_a_folder_or_a_pipe_in_the_inbox_stops_nothing(self):
        (self.root / "inbox" / "cmd-0.json").mkdir()
        os.mkfifo(self.root / "inbox" / "cmd-000000-pipe.json")
        self.command("connect", host="127.0.0.1:3400")
        step = threading.Thread(target=self.agent.tick, daemon=True)
        step.start()
        step.join(10)
        self.assertFalse(step.is_alive(), "the agent waits on the pipe")
        self.assertEqual(self.agent.status()["connection"]["state"], "waiting")

    def test_15_a_damaged_package_that_cannot_be_fetched_is_not_offered(self):
        folder = self.turn_on()
        (self.root / "premium" / "run" / "current").write_text("free 9\n")
        file = self.root / "premium" / "packages" / folder / "api" / "platform_api" / "version.py"
        file.write_bytes(b"changed")
        self.shop.trouble = "down"
        self.later(15 * DAY)
        self.agent = self.start()
        status = self.tick()
        self.assertEqual(status["licence"]["state"], "paused")
        self.assertEqual(status["package"]["state"], "none")


class SecondReview(Rig):
    """The cases of the second review."""

    def damage(self, folder: str):
        file = self.root / "premium" / "packages" / folder / "api" / "platform_api" / "version.py"
        good = file.read_bytes()
        file.chmod(0o644)
        file.write_bytes(b"changed")
        return file, good

    def test_1_a_file_damaged_later_is_repaired_without_a_new_start_of_the_agent(self):
        folder = self.turn_on()
        file, good = self.damage(folder)
        self.services.serve("free")
        self.note(folder, 1)  # the launcher found it at its start
        self.tick()
        self.assertEqual(self.current(), ("free", 2))
        self.later(1)
        self.tick()
        self.tick()
        self.assertEqual(file.read_bytes(), good)
        self.assertEqual(self.agent.status()["package"]["state"], "rolled_back")
        self.command("try_again", seen="rolled_back")
        self.tick()
        self.assertEqual(self.current()[0], folder)
        self.services.serve(folder)
        self.tick()
        self.assertEqual(self.agent.status()["package"]["state"], "active")

    def test_1_try_again_before_the_good_copy_is_there_restarts_nothing(self):
        folder = self.turn_on()
        file, good = self.damage(folder)
        self.shop.trouble = "down"
        self.services.serve("free")
        self.note(folder, 1)
        self.tick()
        current = self.current()
        self.command("try_again", seen="rolled_back")
        status = self.tick()
        self.assertEqual(self.current(), current)
        self.assertEqual(
            (status["package"]["state"], status["package"]["repairing"]), ("rolled_back", True)
        )
        self.shop.trouble = ""
        self.command("try_again", seen="rolled_back")
        status = self.tick()  # the click asks the shop at once
        self.assertEqual(self.current(), current)
        self.assertEqual(file.read_bytes(), good)
        self.assertFalse(status["package"]["repairing"])
        self.command("try_again", seen="rolled_back")
        self.tick()
        self.assertEqual(self.current()[0], folder)

    def test_1_a_click_that_was_only_to_fetch_never_switches(self):
        folder = self.turn_on()
        self.note(folder, 1)
        self.services.serve("free")
        self.tick()
        current = self.current()
        self.command("try_again", seen="rolled_back", fetch_only=True)
        self.tick()
        self.assertEqual(self.current(), current)

    def test_1_a_damaged_new_version_is_fetched_once_the_old_one_is_back(self):
        old = self.turn_on("1.1.0.1")
        new = self.publish("1.1.0.2")
        self.later(DAY)
        self.tick()
        self.command("restart")
        self.tick()
        file, good = self.damage(new)
        self.note(new, self.current()[1])
        self.tick()  # going back; nothing is fetched while that runs
        self.later(1)
        self.tick()
        self.services.serve(old)
        self.tick()
        self.later(1)
        self.tick()
        self.tick()
        self.assertEqual(file.read_bytes(), good)

    def test_3_parts_down_only_while_premium_runs(self):
        folder = self.turn_on()
        self.services.lab_up = False
        self.later(61)
        self.assertEqual(self.tick()["package"]["parts_down"], ["lab"])
        self.services.serve("free")
        self.note(folder, 1)
        self.assertEqual(self.tick()["package"]["parts_down"], [])

    def test_no_part_is_down_after_an_update_while_the_new_package_is_missing(self):
        old = self.turn_on()
        self.services.lab_up = False
        self.later(61)
        self.assertEqual(self.tick()["package"]["parts_down"], ["lab"])  # noted before the update
        # the update: run/current still names the old package, its parts are not started
        self.services.tools_up = False
        self.services.serve("free")
        self.agent = self.start("1.2.0")
        self.assertEqual(self.agent.status()["package"]["parts_down"], [])
        for _ in range(3):
            self.later(61)
            status = self.tick()
            self.assertEqual(status["package"]["parts_down"], [])
        self.assertEqual(self.agent.memory["parts_down"], ["lab"])  # they were not asked
        self.assertEqual(status["package"]["state"], "waiting_for_version")
        self.assertEqual(self.current()[0], old)

        # the fitting package arrives: a part that does not start now is named again
        new = self.publish("1.2.0.1")
        self.later(DAY)
        self.tick()
        status = self.tick()
        if status["package"]["state"] == "ready":
            self.assertEqual(status["package"]["parts_down"], [])
            self.command("restart")
            self.tick()
        self.assertEqual(self.current()[0], new)
        self.services.serve(new)
        self.assertEqual(self.tick()["package"]["parts_down"], [])  # they are still starting
        self.later(61)
        status = self.tick()
        self.assertEqual(status["package"]["state"], "active")
        self.assertEqual(status["package"]["parts_down"], ["lab", "tools"])

    def test_3_parts_down_is_gone_after_remove(self):
        self.turn_on()
        self.services.lab_up = False
        self.later(61)
        self.tick()
        self.command("remove")
        self.assertEqual(self.tick()["package"]["parts_down"], [])

    def test_4_disconnect_drops_a_code_that_waits(self):
        self.connect()
        self.shop.trouble = "down"
        self.command("finish", code=CODE, state=None)
        self.tick()
        self.shop.trouble = ""
        self.command("disconnect")
        self.tick()
        self.shop.codes.add(CODE)
        self.shop.state = "active"
        self.later(6)
        self.assertNotEqual(self.tick()["connection"]["state"], "connected")

    def test_2_trying_again_is_said_until_the_answer(self):
        self.command("connect", host="127.0.0.1:3400")
        self.tick()
        self.shop.codes.add(CODE)
        self.shop.trouble = "down"
        self.command("finish", code=CODE, state=self.link_state())
        connection = self.tick()["connection"]
        self.assertEqual((connection["error"], connection["trying_again"]), ("network", True))
        seen = []  # what the status says while the shop is being asked
        real = self.agent.shop.before_request

        def look() -> None:
            seen.append(self.agent.status()["connection"])
            real()

        self.agent.shop.before_request = look
        for wait in (5, 15):
            self.later(wait)
            self.tick()
        self.assertTrue(seen)
        self.assertTrue(all(c["trying_again"] and c["error"] == "network" for c in seen), seen)
        self.shop.trouble = ""
        self.later(45)
        connection = self.tick()["connection"]
        self.assertEqual(
            (connection["state"], connection["error"], connection["trying_again"]),
            ("connected", "", False),
        )

    def test_5_an_ignored_click_is_named(self):
        self.command("restart", seen="ready", id="x1")
        status = self.tick()
        self.assertEqual((status["request"], status["ignored"]), ("x1", "x1"))


class Killed(Rig):
    """Killed in each step of 5.5: its own start never switches and ends in a good state."""

    def prepared(self) -> str:
        folder = self.publish("1.1.0.1")
        self.connect()
        return folder

    def test_before_the_switch(self):
        self.prepared()
        self.agent = self.start()
        for _ in range(3):
            self.tick()
        self.assertEqual(self.current(), ("free", None))
        self.assertEqual(self.agent.status()["package"]["state"], "ready")

    def test_after_the_note_of_old_and_new_and_before_current(self):
        self.prepared()
        real = state.write_atomic
        with mock.patch.object(state, "write_atomic") as write:

            def killed(path, *args, **kwargs):
                if path.name == "current":
                    raise KeyboardInterrupt
                return real(path, *args, **kwargs)

            write.side_effect = killed
            self.command("restart")
            with self.assertRaises(KeyboardInterrupt):
                self.agent.tick()
        self.agent = self.start()
        self.tick()
        self.assertEqual(self.current(), ("free", None))
        self.assertEqual(self.agent.status()["package"]["state"], "ready")

    def test_after_current(self):
        folder = self.prepared()
        self.command("restart")
        self.tick()
        self.agent = self.start()
        self.services.serve(folder)
        self.assertEqual(self.tick()["package"]["state"], "active")
        self.assertEqual(self.current(), (folder, 1))

    def test_after_the_start_and_before_the_result_with_a_note(self):
        folder = self.prepared()
        self.command("restart")
        self.tick()
        self.note(folder, 1)
        self.agent = self.start()
        self.tick()
        self.assertEqual(self.current(), ("free", 2))

    def test_in_the_download(self):
        self.publish("1.1.0.1")
        self.shop.cuts = [100] + [0] * 40
        self.connect()  # gives up after 20 waits, like a stop
        self.assertEqual(self.agent.status()["package"]["state"], "none")
        self.shop.cuts, self.pauses = [], []
        self.agent = self.start()
        self.tick()
        ranges = [h.get("range") for p, h, _ in self.shop.requests if p.endswith("/file")]
        self.assertEqual(ranges[-1], "bytes=100-")
        self.assertEqual(self.agent.status()["package"]["state"], "ready")

    def test_a_damaged_package_is_fetched_again_and_nothing_switches(self):
        folder = self.turn_on()
        current = self.current()
        file = self.root / "premium" / "packages" / folder / "api" / "platform_api" / "version.py"
        file.write_bytes(b"changed")
        self.agent = self.start()
        self.later(DAY)
        status = self.tick()
        self.assertEqual(file.read_bytes(), b"1.1.0.1")
        self.assertEqual(self.current(), current)
        self.assertEqual(status["package"]["version"], "1.1.0.1")


class Secrets(Rig):
    def test_no_code_token_or_signature_in_any_log(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(agent_module.Redact())
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, level)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self.publish("1.1.0.1")
        self.turn_on()
        self.shop.trouble = "403"
        self.later(DAY)
        self.tick()
        log = logging.getLogger("premium-agent")
        given = [CODE, "Zevs " + next(iter(self.shop.tokens)), self.link_back()]
        given.append(self.shop.requests[-1][1]["zevs-signature"])
        for secret in given:
            log.info("this must not show: %s", secret)
        try:
            raise ValueError(given[0])
        except ValueError:
            log.exception("nor this")
        for secret in given:
            self.assertNotIn(secret, stream.getvalue())
        self.assertNotIn("01ABC", stream.getvalue())
        self.assertNotIn(next(iter(self.shop.tokens)), stream.getvalue())

    def link_back(self) -> str:
        return f"http://127.0.0.1:3400/premium/connect#code={CODE}&state=abc"


class Addresses(unittest.TestCase):
    def test_where_the_browser_goes_back(self):
        for host, expected in (
            ("127.0.0.1:3400", (1, 3400)),
            ("localhost:3400", (2, 3400)),
            ("[::1]:3400", (3, 3400)),
            ("localhost", (2, 80)),
            ("192.168.1.5:3400", (0, 3400)),
            ("my-computer:3400", (0, 3400)),
            ("127.0.0.1.example.com:3400", (0, 3400)),
            ("127.0.0.1:99999", (0, 0)),
            ("", (0, 80)),
        ):
            self.assertEqual(shop_module.place_of(host), expected, host)

    def test_typed_codes_of_the_contract(self):
        codes = contract.data()["typed_codes"]
        for entry in codes["right"]:
            self.assertEqual(shop_module.canonical_code(entry["typed"]), entry["canonical"])
        for typed in codes["wrong"]:
            self.assertIsNone(shop_module.canonical_code(typed), typed)

    def test_links_of_the_contract(self):
        for entry in contract.data()["links"]["right"]:
            with self.subTest(entry["name"]):
                host = {1: "127.0.0.1", 2: "localhost", 3: "[::1]", 0: "other"}[entry["where"]]
                url = shop_module.connect_link(
                    "https://zevs.app",
                    contract.private(entry["computer"]),
                    f"{host}:{entry['port']}",
                    signing.b64u_decode(entry["state"]),
                    entry["free_version"],
                )
                self.assertEqual(url, "https://zevs.app/connect/" + entry["request"])


class ContractAnswers(unittest.TestCase):
    def test_every_answer_of_the_contract_is_read(self):
        import httpx

        key = contract.private("computer_a")
        for case in contract.data()["answers"]:
            endpoint = case["name"].split("_")[0]
            if endpoint not in ("connect", "lease", "package", "report", "disconnect"):
                continue
            with self.subTest(case["name"]):
                body = case.get("body")

                def reply(_, case=case, body=body):
                    if body is None:
                        return httpx.Response(case["status"])
                    return httpx.Response(case["status"], json=body)

                shop = shop_module.Shop(
                    "http://shop.test", key, "1.1.0", "amd64", lambda: T0,
                    httpx.MockTransport(reply),
                )  # fmt: skip
                call = {
                    "connect": lambda s: s.connect(CODE),
                    "lease": lambda s: s.lease(None, "0" * 32, ""),
                    "package": lambda s: s.package(""),
                    "report": lambda s: s.report("0" * 64, "finished", None),
                    "disconnect": lambda s: s.disconnect(),
                }[endpoint]
                if case["status"] in (200, 204):
                    self.assertEqual(call(shop), body)
                    continue
                with self.assertRaises(shop_module.ShopError) as caught:
                    call(shop)
                self.assertEqual(caught.exception.code, body["error"])
                expected = body.get("retry_after") if case["status"] in (429, 503) else None
                self.assertEqual(caught.exception.retry_after, expected)


class TakenBack(Rig):
    """The third review: the shop takes the damaged version back while it is being repaired."""

    def fall_back(self):
        """1.1.0.2 is damaged, the old version runs again and the shop cannot be reached."""
        old = self.turn_on("1.1.0.1")
        release = self.shop.release
        new = self.publish("1.1.0.2")
        self.later(DAY)
        self.tick()
        self.command("restart")
        self.tick()
        SecondReview.damage(self, new)
        self.shop.trouble = "down"
        self.note(new, self.current()[1])
        self.tick()
        self.later(1)
        self.tick()
        self.services.serve(old)
        self.tick()
        self.assertTrue(self.agent.status()["package"]["repairing"])
        return old, release

    def ends_active(self, old: str) -> None:
        self.shop.trouble = ""
        current = self.current()
        for _ in range(48):
            self.later(3600)
            self.tick()
        package = self.agent.status()["package"]
        self.assertEqual((package["state"], package["repairing"]), ("active", False))
        self.assertEqual(self.current(), current)
        self.assertEqual(current[0], old)

    def test_the_old_version_is_offered_again(self):
        old, release = self.fall_back()
        self.shop.release = release
        self.ends_active(old)

    def test_nothing_is_offered(self):
        old, _release = self.fall_back()
        self.shop.release = None
        self.shop.offered = False
        self.ends_active(old)


class FourthReview(Rig):
    """The fourth review: a paid customer is served, and "repairing" ends without a good copy."""

    def run_hours(self, hours: int) -> dict:
        for _ in range(hours):
            self.later(3600)
            self.tick()
        return self.agent.status()["package"]

    def only_one_is_damaged(self):
        """The only package is damaged and the shop offers nothing any more."""
        folder = self.turn_on()
        release = self.shop.release
        file, good = SecondReview.damage(self, folder)
        self.shop.release, self.shop.offered = None, False
        self.services.serve("free")
        self.note(folder, 1)
        self.tick()
        return folder, release, file, good

    def offer(self, release) -> None:
        self.shop.release, self.shop.offered = release, True

    def test_the_package_question_that_failed_is_asked_again_within_the_hour(self):
        real = self.shop.package
        asked = []

        def fails(sent):
            asked.append(sent)
            raise httpx.ConnectError("down")

        folder = self.publish("1.1.0.1")
        self.shop.package = fails
        self.connect()
        self.run_hours(26)
        self.assertEqual(self.agent.status()["licence"]["state"], "active")
        # once an hour, not once a day and not in a fast loop
        self.assertIn(len(asked), range(20, 31))
        self.shop.package = real
        package = self.run_hours(2)
        self.assertEqual((package["state"], package["version"]), ("ready", "1.1.0.1"))
        self.assertTrue((self.root / "premium" / "packages" / folder).is_dir())

    def test_nothing_offered_waits_for_a_version(self):
        self.only_one_is_damaged()
        package = self.run_hours(30)
        self.assertEqual((package["state"], package["repairing"]), ("waiting_for_version", False))

    def test_the_same_file_offered_again_is_ready_and_nothing_restarts_by_itself(self):
        folder, release, file, good = self.only_one_is_damaged()
        self.run_hours(30)
        current = self.current()
        self.offer(release)
        self.assertEqual(self.run_hours(26)["state"], "ready")
        self.assertEqual(file.read_bytes(), good)
        self.assertEqual(self.current(), current)
        self.command("restart", seen="ready")
        self.tick()
        self.assertEqual(self.current()[0], folder)
        self.services.serve(folder)
        self.tick()
        self.assertEqual(self.agent.status()["package"]["state"], "active")

    def test_a_newer_version_offered_later_is_ready(self):
        self.only_one_is_damaged()
        self.run_hours(30)
        self.publish("1.1.0.2")
        self.shop.offered = True
        package = self.run_hours(26)
        self.assertEqual((package["state"], package["version"]), ("ready", "1.1.0.2"))

    def test_the_agent_starts_with_the_damaged_package_and_nothing_is_offered(self):
        folder = self.turn_on()
        self.shop.release, self.shop.offered = None, False
        SecondReview.damage(self, folder)
        (self.root / "premium" / "run" / "current").write_text("free 9\n")
        self.services.serve("free")
        self.agent = self.start()
        self.tick()
        self.assertEqual(self.run_hours(30)["state"], "waiting_for_version")

    def test_with_the_shop_down_it_stays_repairing_and_heals_later(self):
        folder = self.turn_on()
        SecondReview.damage(self, folder)
        self.shop.trouble = "down"
        self.services.serve("free")
        self.note(folder, 1)
        self.tick()
        package = self.run_hours(20)
        self.assertEqual((package["state"], package["repairing"]), ("rolled_back", True))
        self.shop.trouble = ""
        package = self.run_hours(2)
        self.assertEqual((package["state"], package["repairing"]), ("rolled_back", False))


if __name__ == "__main__":
    unittest.main()
