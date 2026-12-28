"""
The person's own password and two-step sign-in (sign_in.py, sign_in_routes.py). No test reaches the network.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import stat
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from platform_api import security, sign_in
from platform_api.deployments import KillRequest, StopRequest
from platform_api.main import build
from platform_api.security import SESSION_COOKIE

from . import test_d63_gates as gates
from .helpers import ORIGIN, PASSWORD, SECRETS_KEY, Env
from .helpers import setUpModule as setUpModule  # noqa: PLC0414
from .test_two_nodes import BTC, ETH

OWN = "my own long password"
OTHER_KEY = base64.urlsafe_b64encode(b"another-master-key-of-32-bytes!!").decode()
EVIL = {"Origin": "http://evil.example"}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.env = Env()
        self.addCleanup(self.env.close)
        self.folder = self.env.config.data_dir
        self.file = self.folder / sign_in.FILE

    @property
    def client(self) -> TestClient:
        return self.env.client

    @property
    def store(self) -> sign_in.SignIn:
        return self.env.app.state.sign_in.store

    def browser(self, app=None) -> TestClient:
        return TestClient(app or self.env.app, base_url="http://localhost")

    def post(self, path: str, body: dict, headers: dict | None = None, client=None):
        return (client or self.client).post(
            f"/api/auth/{path}", json=body, headers=headers or ORIGIN
        )

    def login(self, password: str = PASSWORD, client=None):
        r = self.post("login", {"password": password}, client=client)
        if r.status_code == 200 and r.json()["authenticated"]:
            self.env.csrf = r.json()["csrf_token"]
        return r

    def signed_in(self, client=None) -> bool:
        return (client or self.client).get("/api/auth/check").status_code == 204

    def change(self, path: str, body: dict, client=None):
        return self.post(path, body, self.env.mh, client)

    def own_password(self, new: str = OWN) -> None:
        self.assertEqual(self.login().status_code, 200)
        r = self.change("password", {"new": new})
        self.assertEqual(r.status_code, 200, r.text)
        self.env.csrf = r.json()["csrf_token"]

    def code(self, secret: bytes, step: int = 0) -> str:
        return sign_in.totp(secret, int(self.store.clock() // 30) + step)

    def two_step(self) -> tuple[bytes, list[str]]:
        """Own password and two-step sign-in on; the clock stands still."""
        self.own_password()
        now = [1_800_000_015.0]
        self.clock = now
        self.store.clock = lambda: now[0]
        r = self.change("two-step/start", {"password": OWN})
        self.assertEqual(r.status_code, 200, r.text)
        secret = base64.b32decode(r.json()["secret"] + "=" * (-len(r.json()["secret"]) % 8))
        r = self.change("two-step/confirm", {"code": self.code(secret, -1)})
        self.assertEqual(r.status_code, 200, r.text)
        self.env.csrf = r.json()["csrf_token"]
        return secret, r.json()["recovery_codes"]

    def ticket(self, client=None) -> str:
        r = self.login(OWN, client)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["code_required"])
        return r.json()["ticket"]

    def use(self, code: str, ticket: str | None = None, client=None):
        client = client or self.browser()
        ticket = ticket or self.ticket(client)
        return self.post("code", {"ticket": ticket, "code": code}, client=client)

    def forget_failures(self) -> None:
        st = self.env.app.state.platform
        st.limiter.reset("testclient")
        st.reauth_limiter.reset("reauth:testclient")


class TestStartingPassword(Base):
    def test_an_old_installation_signs_in_and_may_go_on_without_an_own_password(self) -> None:
        self.assertEqual(self.client.get("/api/auth/state").json(), {"own_password": False})
        r = self.login()
        self.assertTrue(r.json()["choose_password"])
        self.assertNotIn("max-age", r.headers["set-cookie"].lower())
        self.assertTrue(self.signed_in())
        self.assertEqual(self.env.put_keys("testnet").status_code, 200)

    def test_an_own_password_makes_the_starting_one_useless_everywhere(self) -> None:
        self.own_password()
        self.assertEqual(self.client.get("/api/auth/state").json(), {"own_password": True})
        self.assertEqual(self.login(PASSWORD, self.browser()).status_code, 401)
        # the second place that asks
        r = self.env.put_keys("testnet")
        self.assertEqual((r.status_code, r.json()["error"]), (403, "invalid_password"))
        self.assertEqual(self.env.put_keys("testnet", password=OWN).status_code, 200)
        r = self.login(OWN, self.browser())
        self.assertEqual((r.status_code, r.json()["choose_password"]), (200, False))
        self.assertEqual(self.login(OWN + "x", self.browser()).status_code, 401)

    def test_changing_asks_for_the_present_password(self) -> None:
        self.own_password()
        for body in (
            {"new": "another long password"},
            {"current": PASSWORD, "new": "another long password"},
        ):
            r = self.change("password", body)
            self.assertEqual(r.status_code, 403, r.text)
        r = self.change("password", {"current": OWN, "new": "another long password"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_the_length_and_the_form_of_a_password(self) -> None:
        self.login()
        for bad in ("123456789", "x" * 257):
            r = self.change("password", {"new": bad})
            self.assertEqual((r.status_code, r.json()["error"]), (422, "password_length"))
        before = ""
        for good in ("1234567890", "x" * 256, " spaces at both ends "):
            r = self.change(
                "password", {"new": good, **({} if good == "1234567890" else {"current": before})}
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.env.csrf = r.json()["csrf_token"]
            before = good
        self.assertEqual(self.login(before.strip(), self.browser()).status_code, 401)
        composed, decomposed = "pässword long", "pässword long"
        self.change("password", {"current": before, "new": composed})
        self.assertEqual(self.login(decomposed, self.browser()).status_code, 200)

    def test_asking_again_is_limited(self) -> None:
        self.own_password()
        found = [self.env.put_keys("testnet", password=PASSWORD).status_code for _ in range(7)]
        self.assertEqual(found, [403] * 5 + [429] * 2)
        self.assertEqual(self.env.put_keys("testnet", password=OWN).status_code, 429)

    def test_the_length_is_counted_in_characters(self) -> None:
        # ten letters written as letter and accent: ten characters, not twenty
        self.assertTrue(sign_in.password_length_ok("a\u0308" * 10))
        self.assertFalse(sign_in.password_length_ok("a\u0308" * 9))
        self.assertTrue(sign_in.password_length_ok("a\u0308" * 256))

    def test_the_file_is_private_and_holds_no_password(self) -> None:
        self.own_password()
        raw = self.file.read_bytes()
        self.assertNotIn(OWN.encode(), raw)
        self.assertEqual(json.loads(raw)["password"]["n"], 2**15)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)


class TestFirstLink(Base):
    def first(self, value: str, password: str = OWN, client=None, headers=None):
        return self.post("first", {"value": value, "password": password}, headers, client)

    def refused(self, value: str) -> None:
        r = self.first(value, client=self.browser())
        self.assertEqual((r.status_code, r.json()["error"]), (409, "link_used"), r.text)

    def test_it_sets_the_password_once_and_signs_in(self) -> None:
        value = self.store.make_first_link()
        self.assertNotIn(value.encode(), self.env.config.first_link_file.read_bytes())
        r = self.first(value)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.signed_in())
        self.assertEqual(self.login(PASSWORD, self.browser()).status_code, 401)
        self.assertEqual(self.login(OWN, self.browser()).status_code, 200)
        self.refused(value)
        with self.assertRaises(sign_in.LinkUsed):
            self.store.make_first_link()

    def test_wrong_old_and_replaced_values(self) -> None:
        self.refused("")
        old = self.store.make_first_link()
        new = self.store.make_first_link()
        self.refused(old)
        self.refused("x" * 43)
        now = time.time()
        self.store.clock = lambda: now + 601
        self.refused(new)
        self.store.clock = time.time
        self.assertEqual(self.first(new).status_code, 200)

    def test_two_at_once(self) -> None:
        value = self.store.make_first_link()
        found: list[int] = []

        def go(number: int) -> None:
            found.append(self.first(value, f"password number {number}").status_code)

        threads = [threading.Thread(target=go, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(found), [200, 409, 409, 409])

    def test_foreign_origin_and_short_password(self) -> None:
        value = self.store.make_first_link()
        self.assertEqual(self.first(value, headers=EVIL).status_code, 403)
        self.assertEqual(self.first(value, "short").status_code, 422)
        self.assertEqual(self.first(value).status_code, 200)

    def test_a_restart_of_the_api_ends_the_value(self) -> None:
        value = self.store.make_first_link()
        app = build(self.env.config, redis_client=self.env.redis)
        with self.browser(app) as client:
            self.assertEqual(self.first(value, client=client).status_code, 409)

    def test_the_command(self) -> None:
        with mock.patch.dict(os.environ, {"DATA_DIR": str(self.folder)}):
            link = self.folder / "cli-link"
            with mock.patch.object(sign_in, "default_link_file", return_value=link):
                with mock.patch("builtins.print") as printed:
                    self.assertEqual(sign_in.main(["first-link"]), 0)
                value = printed.call_args.args[0]
                self.assertEqual(len(value), 43)
                self.assertTrue(link.is_file())
                self.own_password()
                with mock.patch("builtins.print"):
                    self.assertEqual(sign_in.main(["first-link"]), 3)
                    self.file.write_bytes(b"{")
                    self.assertEqual(sign_in.main(["first-link"]), 4)
                    self.assertEqual(sign_in.main(["nothing"]), 2)


class TestSessions(Base):
    def test_every_change_that_signs_out_ends_the_other_sessions(self) -> None:
        self.own_password()
        for what in ("password", "everywhere", "two-step"):
            with self.subTest(what):
                other = self.browser()
                self.assertEqual(self.login(OWN, other).status_code, 200)
                self.assertEqual(self.login(OWN).status_code, 200)
                self.assertTrue(self.signed_in(other))
                if what == "password":
                    r = self.change("password", {"current": OWN, "new": OWN})
                elif what == "everywhere":
                    r = self.change("everywhere", {})
                else:
                    start = self.change("two-step/start", {"password": OWN}).json()
                    secret = base64.b32decode(start["secret"])
                    r = self.change("two-step/confirm", {"code": self.code(secret)})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertFalse(self.signed_in(other))
                self.assertTrue(self.signed_in())

    def test_a_restart_keeps_everything(self) -> None:
        secret, _codes = self.two_step()
        cookie = self.client.cookies[SESSION_COOKIE]
        app = build(self.env.config, redis_client=self.env.redis)
        with self.browser(app) as client:
            client.cookies.set(SESSION_COOKIE, cookie)
            self.assertTrue(self.signed_in(client))
            app.state.sign_in.store.clock = self.store.clock
            client.cookies.clear()
            r = self.use(self.code(secret), client=client)
            self.assertEqual(r.status_code, 200, r.text)

    def test_an_old_cookie_after_reset_and_after_a_lost_file(self) -> None:
        self.login()
        self.assertTrue(self.signed_in())
        sign_in.reset(self.folder)
        self.assertFalse(self.signed_in())
        r = self.post("first", {"value": self.store.make_first_link(), "password": OWN})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.signed_in())
        self.file.unlink()
        self.assertFalse(self.signed_in())
        self.assertEqual(self.login().status_code, 401)

    def test_foreign_host_and_foreign_origin(self) -> None:
        for path in ("state", "session", "sign-in", "check"):
            r = self.client.get(f"/api/auth/{path}", headers={"Host": "evil.example"})
            self.assertEqual(r.status_code, 403, path)
        self.login()
        posts = (
            "login",
            "code",
            "first",
            "password",
            "two-step/start",
            "two-step/confirm",
            "two-step/off",
            "everywhere",
        )
        bodies = {
            "login": {"password": "x"},
            "code": {"ticket": "x", "code": "1"},
            "first": {"value": "x", "password": OWN},
            "password": {"new": OWN},
            "two-step/start": {"password": PASSWORD},
            "two-step/confirm": {"code": "1"},
            "two-step/off": {"password": PASSWORD, "code": "1"},
            "everywhere": {},
        }
        for path in posts:
            r = self.post(path, bodies[path], {**self.env.mh, **EVIL})
            self.assertEqual(r.status_code, 403, path)
        self.assertEqual(self.client.get("/api/auth/state").headers["cache-control"], "no-store")

    def test_a_website_cannot_lock_the_owner_out(self) -> None:
        for _ in range(20):
            self.assertEqual(self.post("login", {"password": "wrong"}, EVIL).status_code, 403)
        self.assertEqual(self.login().status_code, 200)

    def test_twenty_wrong_passwords_at_the_same_time(self) -> None:
        found: list[int] = []

        def go() -> None:
            found.append(self.login("wrong password").status_code)

        threads = [threading.Thread(target=go) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(found), [401] * 5 + [429] * 15)


class TestTwoStep(Base):
    def test_the_values_of_the_rfc(self) -> None:
        secret = b"12345678901234567890"
        for moment, value in (
            (59, "94287082"),
            (1111111109, "07081804"),
            (1111111111, "14050471"),
            (1234567890, "89005924"),
            (2000000000, "69279037"),
            (20000000000, "65353130"),
        ):
            self.assertEqual(sign_in.totp(secret, moment // 30, 8), value)
            self.assertEqual(sign_in.totp(secret, moment // 30), value[2:])

    def test_one_step_early_or_late_and_each_only_once(self) -> None:
        secret, _codes = self.two_step()
        for step, status in ((-2, 403), (2, 403), (0, 200), (0, 403), (-1, 403), (1, 200)):
            with self.subTest(step=step, status=status):
                self.forget_failures()
                r = self.use(self.code(secret, step))
                self.assertEqual(r.status_code, status, r.text)
                if status == 403:
                    self.assertIn("The code was not accepted.", r.json()["message"])
                    self.assertAlmostEqual(r.json()["now"], time.time(), delta=60)

    def test_the_answer_of_switching_on(self) -> None:
        self.own_password()
        r = self.change("two-step/start", {"password": "wrong password"})
        self.assertEqual(r.status_code, 403)
        r = self.change("two-step/start", {"password": OWN})
        start = r.json()
        self.assertEqual(start["uri"], f"otpauth://totp/Zevs?secret={start['secret']}&issuer=Zevs")
        self.assertGreater(len(start["qr"]), 20)
        self.assertTrue(
            all(len(row) == len(start["qr"]) and set(row) <= {"0", "1"} for row in start["qr"])
        )
        self.assertEqual(r.headers["cache-control"], "no-store")
        r = self.change("two-step/confirm", {"code": "000000"})
        self.assertEqual(r.json()["error"], "invalid_code")
        self.assertIsNone(self.store.healthy().totp, "on only after a right code")
        secret = base64.b32decode(start["secret"])
        codes = self.change("two-step/confirm", {"code": self.code(secret)}).json()[
            "recovery_codes"
        ]
        self.assertEqual(len(set(codes)), 10)
        raw = self.file.read_text()
        for text in (start["secret"], base64.b64encode(secret).decode(), *codes):
            self.assertNotIn(text, raw)

    def test_a_recovery_code_works_once(self) -> None:
        _secret, codes = self.two_step()
        r = self.use(codes[0].upper().replace("-", " "))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.use(codes[0]).status_code, 403)
        self.assertEqual(self.use(codes[1]).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/sign-in").json()["recovery_left"], 8)

    def test_wrong_codes_are_limited_also_for_who_knows_the_password(self) -> None:
        secret, _codes = self.two_step()
        found = []
        for _ in range(7):
            client = self.browser()
            r = self.login(OWN, client)
            if r.status_code != 200:
                found.append(r.status_code)
                continue
            found.append(self.use("000000", r.json()["ticket"], client).status_code)
        self.assertEqual(found, [403] * 5 + [429] * 2)
        self.assertEqual(self.login(OWN, self.browser()).status_code, 429)
        self.forget_failures()
        self.assertEqual(self.use(self.code(secret)).status_code, 200)

    def test_the_ticket_opens_nothing_else_and_works_once(self) -> None:
        secret, codes = self.two_step()
        client = self.browser()
        ticket = self.ticket(client)
        self.assertFalse(self.signed_in(client))
        client.cookies.set(SESSION_COOKIE, ticket)
        self.assertFalse(self.signed_in(client))
        client.cookies.clear()
        # a session is no ticket
        r = self.use(codes[0], self.client.cookies[SESSION_COOKIE], client)
        self.assertEqual(r.json()["error"], "ticket_expired")
        self.assertEqual(self.use(codes[0], ticket, client).status_code, 200)
        r = self.use(codes[1], ticket, self.browser())
        self.assertEqual(r.json()["error"], "ticket_expired")
        ticket = self.ticket(self.browser())
        for _ in range(5):
            self.forget_failures()
            self.assertEqual(self.use("000000", ticket, self.browser()).status_code, 403)
        self.forget_failures()
        r = self.use(self.code(secret), ticket, self.browser())
        self.assertEqual(r.json()["error"], "ticket_expired", "five wrong codes end a ticket")

    def test_a_ticket_ends_with_the_time_and_with_a_new_password(self) -> None:
        _secret, codes = self.two_step()
        ticket = self.ticket(self.browser())
        with mock.patch("time.time", return_value=time.time() + 301):
            r = self.use(codes[0], ticket, self.browser())
        self.assertEqual(r.json()["error"], "ticket_expired")
        ticket = self.ticket(self.browser())
        self.store.sign_out_everywhere()
        self.assertEqual(
            self.use(codes[0], ticket, self.browser()).json()["error"], "ticket_expired"
        )

    def test_a_ticket_has_its_own_end(self) -> None:
        # also without the list the API keeps in memory
        ticket, value = security.issue_ticket(self.env.config, "g", now=1000)
        self.assertEqual(security.parse_ticket(self.env.config, "g", value, now=1299), ticket)
        self.assertIsNone(security.parse_ticket(self.env.config, "g", value, now=1301))
        self.assertIsNone(security.parse_session(self.env.config, "g", value, now=1000))

    def test_switching_off_asks_for_password_and_code(self) -> None:
        secret, _codes = self.two_step()
        r = self.change("two-step/off", {"password": "wrong password", "code": self.code(secret)})
        self.assertEqual(r.status_code, 403)
        r = self.change("two-step/off", {"password": OWN, "code": "000000"})
        self.assertEqual(r.json()["error"], "invalid_code")
        r = self.change("two-step/off", {"password": OWN, "code": self.code(secret)})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.login(OWN, self.browser()).json()["authenticated"], True)

    def test_a_full_disk(self) -> None:
        secret, codes = self.two_step()
        full = mock.patch.object(sign_in, "atomic_write_private", side_effect=OSError("disk full"))
        with full, self.assertLogs("platform", "WARNING"):
            app_code = self.code(secret)
            self.assertEqual(self.use(app_code).status_code, 200, "an app code still opens")
            self.assertEqual(self.use(app_code).status_code, 403, "and not twice")
            r = self.use(codes[0])
            self.assertEqual((r.status_code, r.json()["error"]), (503, "not_saved"))
            r = self.change("password", {"current": OWN, "new": "another long password"})
            self.assertEqual((r.status_code, r.json()["error"]), (503, "not_saved"))
        self.assertEqual(self.use(codes[0]).status_code, 200)

    def test_with_another_master_key_recovery_codes_work_and_app_codes_do_not(self) -> None:
        secret, codes = self.two_step()
        for keys, works in (((OTHER_KEY, SECRETS_KEY), True), ((OTHER_KEY,), False)):
            with self.subTest(works=works):
                self.store._keys = keys
                self.clock[0] += 60
                client = self.browser()
                answer = self.login(OWN, client).json()
                self.assertEqual(answer["recovery_only"], not works)
                r = self.use(self.code(secret), answer["ticket"], client)
                self.assertEqual(r.status_code, 200 if works else 403, r.text)
                if not works:
                    self.assertIn("Use a recovery code.", r.json()["message"])
                    self.assertEqual(self.use(codes[0]).status_code, 200)


BROKEN = {
    "garbage": b"\x00\x01",
    "empty": b"",
    "a list": b"[]",
    "another version": b'{"v":2}',
    "too large": b" " * (sign_in.MAX_BYTES + 1),
}


class TestBroken(Base):
    def document(self) -> dict:
        return json.loads(self.file.read_bytes())

    def bad_documents(self) -> dict[str, bytes]:
        good = self.document()
        password = good["password"]
        changes = {
            "a huge scrypt cost": {"password": {**password, "n": 2**20}},
            "a tiny scrypt cost": {"password": {**password, "n": 2}},
            "no salt": {"password": {**password, "salt": ""}},
            "start_off as text": {"start_off": "no"},
            "no generation": {"generation": ""},
            "a two-step without secret": {"totp": {"last_step": 1}},
        }
        return BROKEN | {n: json.dumps({**good, **c}).encode() for n, c in changes.items()}

    def break_it(self, content: bytes | str) -> None:
        if self.file.is_dir():
            self.file.rmdir()
        else:
            self.file.unlink()
        if content == "folder":
            self.file.mkdir()
        elif content == "link":
            target = self.folder / "elsewhere"
            target.write_bytes(self.good)
            self.file.symlink_to(target)
        else:
            self.file.write_bytes(content)

    def cases(self) -> dict[str, bytes | str]:
        self.good = self.file.read_bytes()
        cases = {**self.bad_documents(), "a folder": "folder"}
        if os.name == "posix":
            cases["a link"] = "link"
        return cases

    def closed(self, client) -> None:
        for r in (
            client.get("/api/auth/state"),
            self.login(PASSWORD, client),
            self.login(OWN, client),
        ):
            self.assertEqual(r.status_code, 503, r.text)
            self.assertIn("Reset Zevs password", r.json()["message"])
            self.assertIn("Bybit", r.json()["message"])

    def test_every_broken_file_at_the_start(self) -> None:
        self.own_password()
        for name, content in self.cases().items():
            with self.subTest(name):
                self.break_it(content)
                with self.assertLogs("platform", "ERROR"):
                    app = build(self.env.config, redis_client=self.env.redis)
                    with self.browser(app) as client:
                        self.closed(client)
                        self.assertEqual(client.get("/api/health").status_code, 200)

    def test_a_file_that_breaks_while_zevs_runs(self) -> None:
        self.own_password()
        for name, content in self.cases().items():
            with self.subTest(name):
                self.file.is_dir() and self.file.rmdir()
                self.file.unlink(missing_ok=True)
                self.file.write_bytes(self.good)
                self.assertTrue(self.signed_in())
                with self.assertLogs("platform", "ERROR"):
                    self.break_it(content)
                    self.assertTrue(self.signed_in(), "present sessions go on")
                self.closed(self.browser())
                r = self.change("everywhere", {})
                self.assertEqual(r.status_code, 503, r.text)

    def test_an_unreadable_file(self) -> None:
        self.own_password()
        os.utime(self.file, (1, 1))
        with (
            mock.patch.object(sign_in, "_read", side_effect=sign_in.Damaged("unreadable")),
            self.assertLogs("platform", "ERROR"),
        ):
            self.closed(self.browser())


class TestReset(Base):
    def test_it_removes_password_and_two_step_and_keeps_the_old_file_aside(self) -> None:
        self.two_step()
        before = self.file.read_bytes()
        keys = self.env.config.secrets_dir
        stored = {p.name: p.read_bytes() for p in keys.iterdir() if p.is_file()}
        sign_in.reset(self.folder, now=5)
        # at once, while the API runs
        self.assertEqual(self.client.get("/api/auth/state").json(), {"own_password": False})
        self.assertFalse(self.signed_in())
        self.assertEqual(self.login(PASSWORD).status_code, 401, "the starting password stays off")
        self.assertEqual(self.login(OWN).status_code, 401)
        aside = list(self.folder.glob(f"{sign_in.FILE}.5.*.old"))
        self.assertEqual([p.read_bytes() for p in aside], [before])
        self.assertEqual({p.name: p.read_bytes() for p in keys.iterdir() if p.is_file()}, stored)
        value = self.store.make_first_link()
        r = self.post("first", {"value": value, "password": OWN})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(self.store.healthy().totp)

    def test_with_the_api_stopped_and_every_kind_of_broken_file(self) -> None:
        for content in (b"{", "folder", b"x" * 70000, "missing"):
            with self.subTest(content=str(content)[:10]):
                self.file.unlink(missing_ok=True)
                if content == "folder":
                    self.file.mkdir()
                elif content != "missing":
                    self.file.write_bytes(content)
                sign_in.reset(self.folder)
                record = sign_in.SignIn(self.folder).healthy()
                self.assertEqual(
                    (record.password, record.start_off, record.totp), (None, True, None)
                )
                self.assertFalse((self.folder / sign_in.RESET_MARK).exists())

    def test_stopped_half_way_the_starting_password_never_comes_back(self) -> None:
        real = sign_in.atomic_write_private
        for kind in ("file", "folder"):
            for after in (0, 1, 2):
                with self.subTest(kind=kind, writes=after):
                    if self.file.is_dir():
                        self.file.rmdir()
                    self.file.unlink(missing_ok=True)
                    (self.folder / sign_in.RESET_MARK).unlink(missing_ok=True)
                    self.own = sign_in.SignIn(self.folder)
                    self.own.healthy()
                    self.own.set_password(OWN)
                    if kind == "folder":
                        self.file.unlink()
                        self.file.mkdir()
                    written = []

                    def stop(path: Path, data: bytes) -> None:
                        if len(written) == after:
                            raise KeyboardInterrupt
                        written.append(path)
                        real(path, data)

                    with mock.patch.object(sign_in, "atomic_write_private", side_effect=stop):
                        try:
                            sign_in.reset(self.folder)
                        except KeyboardInterrupt:
                            pass
                    later = sign_in.SignIn(self.folder)
                    record = later.record()
                    if record is None or later.damaged:
                        continue  # closed
                    self.assertFalse(
                        sign_in.check_password(record, PASSWORD, PASSWORD), "the starting password"
                    )

    def test_the_command(self) -> None:
        self.own_password()
        with mock.patch("builtins.print"):
            self.assertEqual(sign_in.main(["reset", str(self.folder)]), 0)
        self.assertIsNone(self.store.healthy().password)


class TestNothingSecretIsWritten(Base):
    def test_logs_audit_and_answers(self) -> None:
        records: list[str] = []

        class Keep(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        keep = Keep(level=logging.DEBUG)
        logging.getLogger().addHandler(keep)
        self.addCleanup(logging.getLogger().removeHandler, keep)
        secret, codes = self.two_step()
        ticket = self.ticket(self.browser())
        self.use("000000", ticket, self.browser())
        self.use(codes[0])
        self.login("a wrong password here", self.browser())
        answers = [
            self.client.get(path).text
            for path in ("/api/auth/sign-in", "/api/auth/state", "/api/auth/session")
        ]
        audit = json.dumps(self.env.app.state.platform.db.list_audit(500))
        self.assertIn("two_step_on", audit)
        written = "\n".join([*records, *answers, audit])
        for text in (
            PASSWORD,
            OWN,
            "a wrong password here",
            sign_in.secret_text(secret),
            ticket,
            *codes,
        ):
            self.assertNotIn(text, written)


class TestAfterARound(Base):
    """The findings of the first review."""

    def fails_once(self, name: str, target) -> None:
        real = getattr(target, name)
        left = [OSError(24, "too many open files")]

        def once(path, *args, **kwargs):
            if left and Path(path) == self.file:
                raise left.pop()
            return real(path, *args, **kwargs)

        self.own_password()
        self.store._stamp = None  # noqa: SLF001 - the next request reads the file
        with mock.patch.object(target, name, side_effect=once):
            self.assertEqual(self.login(OWN, self.browser()).status_code, 503)
            self.assertEqual(left, [])
            self.assertEqual(self.login(OWN, self.browser()).status_code, 200)

    def test_one_failed_read_does_not_stay(self) -> None:
        self.fails_once("open", os)

    def test_one_failed_look_does_not_stay(self) -> None:
        self.own_password()
        self.assertEqual(self.login(OWN, self.browser()).status_code, 200)
        self.assertIsNotNone(self.store._stamp)  # noqa: SLF001 - the file is known
        with mock.patch.object(os, "lstat", side_effect=OSError(5, "io")):
            self.assertEqual(self.login(OWN, self.browser()).status_code, 503)
        self.assertEqual(self.login(OWN, self.browser()).status_code, 200)

    def test_codes_with_spaces(self) -> None:
        self.own_password()
        now = [1_800_000_015.0]
        self.store.clock = lambda: now[0]
        r = self.change("two-step/start", {"password": OWN})
        secret = base64.b32decode(r.json()["secret"] + "=" * (-len(r.json()["secret"]) % 8))
        code = self.code(secret, -1)
        r = self.change("two-step/confirm", {"code": f"{code[:3]} {code[3:]}"})
        self.assertEqual(r.status_code, 200, r.text)
        code = self.code(secret)
        r = self.use(f" {code[:3]} {code[3:]} ")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["authenticated"])

    def test_the_locked_answer_says_that_strategies_go_on(self) -> None:
        self.file.write_bytes(b"{")
        r = self.client.get("/api/auth/state")
        self.assertEqual(r.status_code, 503)
        self.assertIn("Running strategies go on. You can always close", r.json()["message"])

    def test_a_full_disk_at_the_first_start(self) -> None:
        self.file.unlink(missing_ok=True)
        full = OSError(28, "No space left on device")
        with mock.patch.object(sign_in, "atomic_write_private", side_effect=full):
            for r in (self.client.get("/api/auth/state"), self.login(client=self.browser())):
                self.assertEqual(r.status_code, 503)
                self.assertIn(sign_in.DISK_FULL, r.json()["message"])
                self.assertIn("Running strategies go on.", r.json()["message"])
                self.assertNotIn("Reset", r.json()["message"])
            env = {"DATA_DIR": str(self.folder)}
            with mock.patch.dict(os.environ, env), mock.patch("builtins.print") as printed:
                self.assertEqual(sign_in.main(["first-link"]), 1)
                self.assertEqual(sign_in.main(["reset", str(self.folder)]), 1)
            self.assertEqual([c.args[0] for c in printed.call_args_list], [sign_in.DISK_FULL] * 2)
        self.assertEqual(self.login(client=self.browser()).status_code, 200)

    def test_a_first_link_that_cannot_be_written_is_one_sentence(self) -> None:
        self.client.get("/api/auth/state")
        env = {"DATA_DIR": str(self.folder)}
        with (
            mock.patch.object(sign_in, "atomic_write_private", side_effect=OSError(28, "full")),
            mock.patch.dict(os.environ, env),
            mock.patch("builtins.print") as printed,
        ):
            self.assertEqual(sign_in.main(["first-link"]), 1)
        self.assertEqual(printed.call_args.args[0], sign_in.DISK_FULL)

    def test_no_two_step_with_the_starting_password(self) -> None:
        self.assertEqual(self.login().status_code, 200)
        r = self.change("two-step/start", {"password": PASSWORD})
        self.assertEqual((r.status_code, r.json()["error"]), (409, "own_password_needed"))
        self.assertEqual(r.json()["message"], "Choose your own password first")

    def test_a_file_deleted_while_running_keeps_the_starting_password_off(self) -> None:
        self.own_password()
        self.file.unlink()
        self.assertEqual(self.login(PASSWORD, self.browser()).status_code, 401)
        self.assertTrue(self.store.healthy().start_off)


class TestClosingStillWorks(gates.Mainnet):
    """Real Stop, Flatten and Kill requests: nothing of the sign-in is asked for."""

    def close_everything(self, a: dict, b: dict) -> None:
        flat = self.stop(a["id"], flatten=True)
        self.assertEqual(flat.status_code, 200, flat.text)
        self.assertTrue(flat.json()["flattening"])
        loaded = {"id": b["id"], "deployment_id": b["id"], "state": "loaded", "instrument_id": ETH}
        self.env.publish_mainnet_status(engine="multi", deployments=[loaded])
        killed = self.c.post(f"/api/deployments/{b['id']}/kill", json={}, headers=self.env.mh)
        self.assertIn(killed.status_code, (200, 202), killed.text)
        stopped = self.c.post(
            "/api/deployments/stop", json={"all": True, "node": "mainnet"}, headers=self.env.mh
        )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(self.files(self.main_dir), [])

    def test_with_a_normal_session(self) -> None:
        r = self.c.post("/api/auth/password", json={"new": OWN}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.env.csrf = r.json()["csrf_token"]
        self.close_everything(self.live(BTC), self.live(ETH))

    def test_with_a_new_session_after_the_update_signed_everybody_out(self) -> None:
        a, b = self.live(BTC), self.live(ETH)
        self.env.app.state.sign_in.store.sign_out_everywhere()
        self.assertEqual(self.stop(a["id"]).status_code, 401)
        self.env.login()  # the starting password: no own one yet after an update
        self.close_everything(a, b)


class TestOnePlace(unittest.TestCase):
    def test_no_code_compares_with_the_starting_password(self) -> None:
        folder = Path(sign_in.__file__).parent
        found = {
            path.name
            for path in folder.glob("*.py")
            if "config.password" in path.read_text(encoding="utf-8")
        }
        self.assertEqual(found, {"sign_in_routes.py"})
        source = (folder / "sign_in_routes.py").read_text(encoding="utf-8")
        self.assertEqual(source.count("config.password"), 1)

    def test_closing_positions_asks_for_no_password(self) -> None:
        for model in (StopRequest, KillRequest):
            self.assertEqual(
                {n for n in model.model_fields if "password" in n or "code" in n}, set()
            )
        source = (Path(sign_in.__file__).parent / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("reauthenticate", source)


if __name__ == "__main__":
    unittest.main()
