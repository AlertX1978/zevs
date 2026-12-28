"""
The notice about a new version (UPDATE-NOTICE.md, step 1), against the contract that the shop uses
too: `tests/contract/update-v1.json`. No test reaches the network.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from zevs_premium import keys
from zevs_premium.signing import Refused

from platform_api import main, update_check
from platform_api.update_check import Checker, read_answer

from .helpers import logged_in_env, setUpModule  # noqa: F401 - the socket guard


def contract_folder() -> Path:
    for root in (*Path(__file__).resolve().parents, Path("/repo")):
        if (root / "tests" / "contract" / "update-v1.json").is_file():
            return root / "tests" / "contract"
    raise FileNotFoundError("tests/contract/update-v1.json")


CONTENT = (contract_folder() / "update-v1.json").read_bytes()
CONTRACT = json.loads(CONTENT)
RELEASE_KEYS = tuple(
    base64.b64decode(CONTRACT["keys"][name]["public_base64"])
    for name in ("release", "release_spare")
)
ACCEPT = {case["name"]: case for case in CONTRACT["accept"]}
NEWER = ACCEPT["important, with a summary"]["body"].encode()


class Shop(httpx.MockTransport):
    def __init__(self, body: bytes = NEWER, status: int = 200, headers: dict | None = None) -> None:
        self.asked: list[httpx.Request] = []
        self.body, self.status, self.headers = body, status, headers or {}
        super().__init__(self.answer)

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        return httpx.Response(self.status, content=self.body, headers=self.headers)


class Slow(httpx.AsyncByteStream):
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    async def __aiter__(self):  # noqa: ANN204
        for _ in range(50):
            await asyncio.sleep(self.seconds)
            yield b" "


class TestContract(unittest.TestCase):
    def test_the_file_is_the_one_of_its_sum(self) -> None:
        line = (contract_folder() / "update-v1.sha256").read_text(encoding="ascii")
        self.assertEqual(line.split()[0], hashlib.sha256(CONTENT).hexdigest())

    def test_the_limits_and_the_address_are_those_of_the_program(self) -> None:
        self.assertEqual(CONTRACT["address"]["origin"], keys.SHOP_URL)
        self.assertEqual(CONTRACT["address"]["path"], update_check.PATH)
        limits = CONTRACT["limits"]
        self.assertEqual(limits["answer_max_bytes"], update_check.MAX_ANSWER)
        self.assertEqual(limits["timeout_seconds"], update_check.TIMEOUT_SECONDS)
        self.assertEqual(limits["summary_max_characters"], update_check.MAX_SUMMARY)

    def test_what_counts(self) -> None:
        for case in CONTRACT["accept"]:
            with self.subTest(case["name"]):
                release = read_answer(case["body"].encode(), RELEASE_KEYS)
                self.assertEqual(vars(release), case["release"])
                newer = update_check.newer(release.version, CONTRACT["own_version"])
                self.assertEqual(newer, case["notice"])

    def test_what_is_refused(self) -> None:
        for case in CONTRACT["refuse"]:
            with self.subTest(case["name"]):
                with self.assertRaises(Refused) as caught:
                    read_answer(case["body"].encode(), RELEASE_KEYS)
                self.assertEqual(caught.exception.reason, case["refuse"])


class Rig(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.now = 1_800_000_000.0
        self.ticks = 50.0
        patched = mock.patch.object(keys, "release_keys", lambda env=None: RELEASE_KEYS)
        patched.start()
        self.addCleanup(patched.stop)

    def checker(self, shop: Shop, own: str = "1.1.0") -> Checker:
        return Checker(
            self.folder,
            own,
            transport=shop,
            clock=lambda: self.now,
            rand=lambda low, high: low,
            monotonic=lambda: self.ticks,
        )


class TestAsking(Rig):
    async def test_it_sends_nothing_but_the_request(self) -> None:
        shop = Shop()
        self.assertTrue(await self.checker(shop).check())
        (request,) = shop.asked
        self.assertEqual(str(request.url), "https://zevs.app/download/latest.json")
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.content, b"")
        headers = {name.lower(): value for name, value in request.headers.items()}
        for name, value in CONTRACT["request"]["headers"].items():
            self.assertEqual(headers.pop(name.lower()), value, name)
        self.assertEqual(set(headers), {"host", "connection"})

    async def test_the_addresses_are_built_here(self) -> None:
        body = json.loads(ACCEPT["with the setup file"]["body"])
        body["changes_url"] = body["zip_url"] = "https://evil.example/x"
        checker = self.checker(Shop(json.dumps(body).encode()))
        await checker.check()
        notice = checker.view()["notice"]
        self.assertEqual(
            notice["changes_url"], "https://github.com/alertx1978/zevs/releases/tag/v1.2.0"
        )
        self.assertEqual(notice["zip_url"], "https://zevs.app/download/1.2.0/zevs-1.2.0.zip")
        self.assertEqual(
            notice["setup_url"], "https://zevs.app/download/1.2.0/Zevs-Setup-1.2.0.exe"
        )

    async def test_no_notice_for_the_same_or_an_older_version(self) -> None:
        for name in ("the same version", "an older version"):
            with self.subTest(name):
                checker = self.checker(Shop(ACCEPT[name]["body"].encode()))
                self.assertTrue(await checker.check())
                self.assertIsNone(checker.view()["notice"])

    async def test_every_failure_is_silent_and_keeps_what_was_known(self) -> None:
        good = self.checker(Shop())
        await good.check()

        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no internet")

        failing = {
            "no internet": httpx.MockTransport(down),
            "server error": Shop(status=500),
            "redirect": Shop(status=302, headers={"location": "https://evil.example/"}),
            "too much": Shop(b" " * (update_check.MAX_ANSWER + 1)),
            "compressed": Shop(headers={"content-encoding": "br"}),
            "wrong signature": Shop(CONTRACT["refuse"][4]["body"].encode()),
        }
        for name, shop in failing.items():
            with self.subTest(name):
                checker = self.checker(shop)
                self.assertFalse(await checker.check())
                self.assertEqual(checker.view()["notice"]["version"], "1.2.0")
                self.assertEqual(checker.view()["checked_at"], self.now)

    async def test_a_redirect_is_not_followed(self) -> None:
        shop = Shop(status=302, headers={"location": "https://evil.example/"})
        await self.checker(shop).check()
        self.assertEqual(len(shop.asked), 1)

    async def test_a_slow_answer_ends_after_the_whole_time(self) -> None:
        def slow(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=Slow(0.05))

        with mock.patch.object(update_check, "TIMEOUT_SECONDS", 0.2):
            started = asyncio.get_running_loop().time()
            self.assertFalse(await self.checker(httpx.MockTransport(slow)).check())
            self.assertLess(asyncio.get_running_loop().time() - started, 1.5)

    async def test_a_body_without_end_is_left_at_the_limit(self) -> None:
        sent = []

        class Endless(httpx.AsyncByteStream):
            async def __aiter__(self):  # noqa: ANN204
                for _ in range(200):
                    sent.append(4096)
                    yield b" " * 4096

        def endless(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=Endless())

        self.assertFalse(await self.checker(httpx.MockTransport(endless)).check())
        self.assertLessEqual(sum(sent), update_check.MAX_ANSWER + 4096)

    async def test_an_answer_that_never_comes(self) -> None:
        async def never(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(3600)
            return httpx.Response(200)

        with mock.patch.object(update_check, "TIMEOUT_SECONDS", 0.2):
            asked = self.checker(httpx.MockTransport(never)).check()
            self.assertFalse(await asyncio.wait_for(asked, 5))  # fails, never hangs

    async def test_nothing_published_takes_the_notice_away(self) -> None:
        await self.checker(Shop()).check()
        checker = self.checker(Shop(status=404))
        self.assertTrue(await checker.check())
        self.assertIsNone(checker.view()["notice"])


class TestWhen(Rig):
    async def test_some_minutes_after_the_start_then_once_a_day(self) -> None:
        checker = self.checker(Shop())
        self.assertFalse(checker.due())
        self.ticks += update_check.FIRST_AFTER_SECONDS[0]
        self.assertTrue(checker.due())
        await checker.check()
        self.now += update_check.EVERY_SECONDS - 1
        self.assertFalse(checker.due())
        self.now += 1
        self.assertTrue(checker.due())

    async def test_a_restart_asks_no_earlier_and_keeps_the_notice(self) -> None:
        await self.checker(Shop()).check()
        self.now += 3600
        again = self.checker(Shop())
        self.assertEqual(again.view()["notice"]["version"], "1.2.0")
        self.now += 3600
        self.assertFalse(again.due())

    async def test_after_the_update_the_old_notice_is_gone(self) -> None:
        await self.checker(Shop()).check()
        self.assertIsNone(self.checker(Shop(), own="1.2.0").view()["notice"])

    async def test_a_clock_that_was_set_back(self) -> None:
        await self.checker(Shop()).check()
        self.now -= 10 * update_check.EVERY_SECONDS
        checker = self.checker(Shop())
        self.ticks += update_check.FIRST_AFTER_SECONDS[0]
        self.assertTrue(checker.due())

    async def test_a_wrong_clock_at_the_start_does_not_delay_the_first_question(self) -> None:
        self.now += (
            5 * 365 * 86400
        )  # the clock is far ahead when Zevs starts, and is set right then
        checker = self.checker(Shop())
        self.now -= 5 * 365 * 86400
        self.ticks += update_check.FIRST_AFTER_SECONDS[0]
        self.assertTrue(checker.due())

    async def test_switched_off_means_no_request_also_after_a_restart(self) -> None:
        shop = Shop()
        self.checker(shop).set_enabled(False)
        checker = self.checker(shop)
        self.now += 10 * update_check.EVERY_SECONDS
        self.ticks += 10 * update_check.EVERY_SECONDS
        with mock.patch.object(update_check, "LOOK_SECONDS", 0):
            task = asyncio.create_task(checker.run())
            for _ in range(20):
                await asyncio.sleep(0)
            task.cancel()
        self.assertFalse(checker.due())
        self.assertEqual(shop.asked, [])
        # the button still asks
        self.assertTrue(await checker.check())

    async def test_the_loop_asks_when_it_is_due(self) -> None:
        shop = Shop()
        checker = self.checker(shop)
        self.ticks += update_check.FIRST_AFTER_SECONDS[0]
        with mock.patch.object(update_check, "LOOK_SECONDS", 0.001):
            task = asyncio.create_task(checker.run())
            await asyncio.sleep(0.2)
            task.cancel()
        self.assertEqual(len(shop.asked), 1)

    def stored(self, text: str) -> Checker:
        (self.folder / update_check.STATE_FILE).write_text(text)
        return self.checker(Shop())

    async def test_no_file_means_on(self) -> None:
        self.assertTrue(self.checker(Shop()).view()["enabled"])

    async def test_a_file_that_does_not_say_means_off(self) -> None:
        for text in (
            "",
            "{",
            "[]",
            "5",
            '{"release": null}',
            '{"enabled": "no"}',
            '{"enabled": 0}',
        ):
            with self.subTest(text):
                view = self.stored(text).view()
                self.assertEqual((view["enabled"], view["notice"]), (False, None))

    async def test_a_file_that_cannot_be_read_means_off(self) -> None:
        (self.folder / update_check.STATE_FILE).mkdir()
        self.assertFalse(self.checker(Shop()).view()["enabled"])

    async def test_one_field_that_does_not_fit_leaves_the_switch(self) -> None:
        release = {"version": "1.2.0", "important": False, "summary": "", "setup": False}
        for change in (
            {"release": release | {"later": 1}},
            {"release": {k: v for k, v in release.items() if k != "setup"}},
            {"release": release | {"version": "x"}},
            {"release": release | {"important": "yes"}},
            {"release": release | {"summary": 5}},
            {"release": 5},
            {"checked_at": "x"},
            {"tried_at": [1]},
            {"tried_at": int("9" * 400)},  # too large for a float: must not stop the start
            {"checked_at": int("9" * 400)},
            {},
        ):
            for enabled in (False, True):
                with self.subTest(change=change, enabled=enabled):
                    checker = self.stored(json.dumps({"enabled": enabled} | change))
                    self.assertEqual(checker.view()["enabled"], enabled)
        # the fields that do fit are kept, one by one
        kept = self.stored(json.dumps({"enabled": True, "release": release, "checked_at": "x"}))
        self.assertEqual(kept.view()["notice"]["version"], "1.2.0")
        self.assertIsNone(kept.view()["checked_at"])

    async def test_a_switch_that_cannot_be_stored_is_not_changed(self) -> None:
        checker = self.checker(Shop())
        with mock.patch.object(update_check.os, "replace", side_effect=OSError("full")):
            self.assertFalse(checker.set_enabled(False))
        self.assertTrue(checker.view()["enabled"])
        self.assertTrue(checker.set_enabled(False))
        self.assertFalse(self.checker(Shop()).view()["enabled"])

    async def test_why_is_said_once_a_day_and_never_the_answer(self) -> None:
        checker = self.checker(Shop(CONTRACT["refuse"][4]["body"].encode()))
        with self.assertLogs("platform", "WARNING") as logs:
            await checker.check()
            self.ticks += update_check.WARN_EVERY_SECONDS - 1
            await checker.check()
            self.ticks += 1
            checker.transport = Shop(b"<html>secret words</html>")
            await checker.check()
        self.assertEqual(
            logs.output,
            [
                "WARNING:platform:no news about a new version: signature",
                "WARNING:platform:no news about a new version: format",
            ],
        )


class TestRoutes(unittest.TestCase):
    def setUp(self) -> None:
        patched = mock.patch.object(keys, "release_keys", lambda env=None: RELEASE_KEYS)
        patched.start()
        self.addCleanup(patched.stop)
        self.shop = Shop()
        with mock.patch.dict(os.environ, {"ZEVS_VERSION": main.VERSION}):
            self.env = logged_in_env(update_transport=self.shop)
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def post(self, path: str, body: dict):  # noqa: ANN202
        return self.c.post(path, json=body, headers=self.env.mh)

    def test_the_start_asks_nothing(self) -> None:
        view = self.c.get("/api/update").json()
        self.assertEqual(
            view,
            {"enabled": True, "checked_at": None, "version": main.VERSION, "notice": None},
        )
        self.assertEqual(self.shop.asked, [])

    def test_a_switch_that_cannot_be_saved_is_said(self) -> None:
        with mock.patch.object(update_check.os, "replace", side_effect=OSError("full")):
            answer = self.post("/api/update/settings", {"enabled": False})
        self.assertEqual((answer.status_code, answer.json()["error"]), (503, "not_saved"))
        self.assertTrue(self.c.get("/api/update").json()["enabled"])

    def test_check_now_and_the_switch(self) -> None:
        answer = self.post("/api/update/check", {}).json()
        self.assertTrue(answer["reached"])
        self.assertEqual(answer["notice"]["version"], "1.2.0")
        self.assertFalse(self.post("/api/update/settings", {"enabled": False}).json()["enabled"])
        self.assertFalse(self.c.get("/api/update").json()["enabled"])
        self.assertEqual(self.post("/api/update/settings", {"enabled": "no"}).status_code, 422)

    def test_only_somebody_signed_in_and_no_change_without_the_token(self) -> None:
        self.assertEqual(self.c.post("/api/update/check", json={}).status_code, 403)
        self.c.cookies.clear()
        self.assertEqual(self.c.get("/api/update").status_code, 401)
        self.assertEqual(self.shop.asked, [])


if __name__ == "__main__":
    unittest.main()
