"""
A full disk never makes signing in, signing out, Stop, Stop all, Flatten or Kill fail because of an audit line.
When the order itself cannot be written the answer is a clear 503 and nothing is half done.
"""

from __future__ import annotations

import base64
import contextlib
import importlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from platform_api import deployments, main, manifest, sign_in
from platform_api.db import Database
from platform_api.deployments import DeployRequest, StopRequest

from . import test_api, test_engine_switch, test_kill_switch, test_two_nodes
from .helpers import ORIGIN, PASSWORD, Env
from .helpers import setUpModule as setUpModule  # noqa: PLC0414
from .test_two_nodes import BTC, ETH, RISK

ENDED = "00000000-0000-4000-8000-0000000000e1"
ENDED_TOO = "00000000-0000-4000-8000-0000000000e2"

SENTENCE = (  # Stop all
    "Zevs could not write to its disk, so it could not stop everything. What was not stopped goes on "
    "and can open new positions. To end it now, stop Zevs in Docker Desktop first, then close the "
    "positions on Bybit. Then free some space."
)
STOP_SENTENCE = (
    "Zevs could not write to its disk, so nothing was changed. The strategy and its stop loss go on, "
    "and it can open a new position. To end it now, stop Zevs in Docker Desktop first, then close the "
    "position on Bybit. Then free some space."
)
FLATTEN_SENTENCE = (
    "Zevs could not write to its disk, so nothing was changed. The strategy and its stop loss go on. "
    "To close now, press Stop, then close the position on Bybit. Then free some space."
)


NOT_STARTED = (
    "Zevs could not write to its disk, so it did not start the strategy. "
    "Free some space, then try again."
)
GOES_ON = " The strategy that was running goes on."


def assert_not_started(case: unittest.TestCase, r: Any, *, goes_on: bool) -> None:
    case.assertEqual(r.status_code, 503, r.text)
    case.assertEqual(r.json()["error"], "disk_write_failed")
    case.assertEqual(r.json()["message"], NOT_STARTED + (GOES_ON if goes_on else ""))


def full_db() -> sqlite3.OperationalError:
    return sqlite3.OperationalError("database or disk is full")


def full_fs() -> OSError:
    return OSError(28, "No space left on device")


@contextlib.contextmanager
def no_audit(env: Env):
    """No audit line can be saved, neither in the database nor in audit.jsonl."""
    real = Path.open

    def opened(path: Path, *args: Any, **kwargs: Any):
        if path.name == "audit.jsonl":
            raise full_fs()
        return real(path, *args, **kwargs)

    db = env.app.state.platform.db
    with (
        mock.patch.object(db, "audit", side_effect=full_db()),
        mock.patch.object(Path, "open", opened),
    ):
        yield


@contextlib.contextmanager
def no_row(env: Env, after: int = 0):
    """Deployment rows cannot be changed or added (after `after` successful changes)."""
    db = env.app.state.platform.db
    real = db.execute
    left = [after]

    def execute(sql: str, params: tuple[Any, ...] = ()) -> int:
        if "deployments" in sql and sql.split()[0] in ("UPDATE", "INSERT"):
            if left[0] <= 0:
                raise full_db()
            left[0] -= 1
        return real(sql, params)

    with mock.patch.object(db, "execute", execute):
        yield


@contextlib.contextmanager
def no_file(part: str):
    """A file whose path has `part` in it cannot be written."""
    real = Path.write_text

    def write_text(path: Path, *args: Any, **kwargs: Any):
        if part in path.as_posix():
            raise full_fs()
        return real(path, *args, **kwargs)

    with mock.patch.object(Path, "write_text", write_text):
        yield


class TestSigningIn(unittest.TestCase):
    def setUp(self) -> None:
        self.env = Env()
        self.addCleanup(self.env.close)

    def login(self, password: str = PASSWORD, client: TestClient | None = None):
        client = client or self.env.client
        return client.post("/api/auth/login", json={"password": password}, headers=ORIGIN)

    def test_sign_in_and_a_wrong_password(self) -> None:
        with no_audit(self.env):
            self.assertEqual(self.login("a wrong one, surely").status_code, 401)
            r = self.login()
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self.env.client.get("/api/auth/check").status_code, 204)

    def test_the_second_step(self) -> None:
        self.env.csrf = self.login().json()["csrf_token"]
        own = "my own long password"
        r = self.env.client.post("/api/auth/password", json={"new": own}, headers=self.env.mh)
        self.env.csrf = r.json()["csrf_token"]
        secret = self.env.client.post(
            "/api/auth/two-step/start", json={"password": own}, headers=self.env.mh
        ).json()["secret"]
        raw = base64.b32decode(secret + "=" * (-len(secret) % 8))
        now = [1_800_000_015.0]
        self.env.app.state.sign_in.store.clock = lambda: now[0]
        step = int(now[0] // 30)
        r = self.env.client.post(
            "/api/auth/two-step/confirm",
            json={"code": sign_in.totp(raw, step - 1)},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        with no_audit(self.env):
            ticket = self.login(own).json()["ticket"]
            for code, status in (("000000", 403), (sign_in.totp(raw, step), 200)):
                r = self.env.client.post(
                    "/api/auth/code", json={"ticket": ticket, "code": code}, headers=ORIGIN
                )
                self.assertEqual(r.status_code, status, r.text)

    def test_sign_out_and_sign_out_everywhere(self) -> None:
        self.env.csrf = self.login().json()["csrf_token"]
        with no_audit(self.env):
            r = self.env.client.post("/api/auth/everywhere", json={}, headers=self.env.mh)
            self.assertEqual(r.status_code, 200, r.text)
            r = self.env.client.post("/api/auth/logout", json={}, headers=ORIGIN)
            self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.env.client.get("/api/auth/check").status_code, 401)


class TwoRunning(test_two_nodes.TwoNodes):
    """Two order-placing deployments on the demo node, multi engine."""

    def setUp(self) -> None:
        super().setUp()
        self.a, self.b = self.ok(BTC, "demo"), self.ok(ETH, "demo")

    def active(self) -> list[str]:
        listing = self.c.get("/api/deployments").json()["active"]
        return sorted(d["id"] for d in listing)

    def assert_nothing_happened(self) -> None:
        ids = sorted([self.a["id"], self.b["id"]])
        self.assertEqual(self.active(), ids)
        self.assertEqual(self.files(self.demo_dir), [f"{i}.json" for i in ids])
        active = self.demo_dir / "active"
        self.assertEqual(sorted(p.name for p in active.iterdir()), [f"{i}.json" for i in ids])

    def assert_disk_answer(self, r: Any, sentence: str = STOP_SENTENCE) -> str:
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"], "disk_write_failed")
        self.assertTrue(r.json()["message"].startswith(sentence), r.json()["message"])
        return r.json()["message"]


class TestStop(TwoRunning):
    def test_stop_without_an_audit_line(self) -> None:
        with no_audit(self.env):
            r = self.stop(self.a["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active(), [self.b["id"]])

    def test_stop_all_without_an_audit_line(self) -> None:
        with no_audit(self.env):
            r = self.c.post("/api/deployments/stop", json={"all": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["count"], self.active()), (2, []))

    def test_flatten_without_an_audit_line(self) -> None:
        with no_audit(self.env):
            r = self.stop(self.a["id"], flatten=True)
        self.assertEqual(r.status_code, 200, r.text)
        new = r.json()["deployment"]
        self.assertTrue(new["flatten_only"])
        self.assertEqual(self.active(), sorted([new["id"], self.b["id"]]))

    def test_stop_when_the_row_cannot_be_written(self) -> None:
        with no_row(self.env):
            r = self.stop(self.a["id"])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["note"], deployments.STOPPED_NOT_RECORDED)
            # stopped on the node; the page shows it as active until the row can be written
            self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])
            self.assertEqual(self.active(), sorted([self.a["id"], self.b["id"]]))
        self.assertEqual(self.active(), [self.b["id"]])
        row = self.c.get(f"/api/deployments/{self.a['id']}").json()
        self.assertEqual(
            (row["state"], row["stop_reason"]), ("stopped", "stopped from the platform")
        )

    def test_after_a_restart_a_second_stop_clears_it(self) -> None:
        with no_row(self.env):
            self.stop(self.a["id"])
        getattr(self.env.app.state.platform.deployments, "_unrecorded", {}).clear()  # noqa: SLF001 - restarted
        self.assertEqual(self.active(), sorted([self.a["id"], self.b["id"]]))
        r = self.stop(self.a["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("note", r.json())
        self.assertEqual(self.active(), [self.b["id"]])

    def test_stop_all_when_no_row_can_be_written(self) -> None:
        with no_row(self.env):
            r = self.c.post("/api/deployments/stop", json={"all": True}, headers=self.env.mh)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["note"], deployments.STOPPED_NOT_RECORDED)
            self.assertEqual(self.files(self.demo_dir), [])
        self.assertEqual(self.active(), [])

    def test_a_replaced_manifest_that_stayed_does_not_come_back(self) -> None:
        real = manifest.remove_deployment

        def remove(directory: Any, deployment_id: str) -> bool:
            if deployment_id == self.a["id"]:
                raise full_fs()
            return real(directory, deployment_id)

        with mock.patch.object(manifest, "remove_deployment", side_effect=remove):
            r = self.stop(self.a["id"], flatten=True)
            self.assertEqual(r.status_code, 200, r.text)
        new = r.json()["deployment"]["id"]
        self.assertIn(f"{self.a['id']}.json", self.files(self.demo_dir))
        self.assertEqual(self.stop(new).status_code, 200)
        self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])

    def test_stop_when_the_manifest_cannot_be_removed(self) -> None:
        with mock.patch.object(manifest, "remove_deployment", side_effect=full_fs()):
            self.assert_disk_answer(self.stop(self.a["id"]))
        self.assert_nothing_happened()

    def test_stop_all_goes_on_and_names_the_one_that_failed(self) -> None:
        real = manifest.remove_deployment

        def remove(directory: Any, deployment_id: str) -> bool:
            if deployment_id == self.a["id"]:
                raise full_fs()
            return real(directory, deployment_id)

        with mock.patch.object(manifest, "remove_deployment", side_effect=remove):
            r = self.c.post("/api/deployments/stop", json={"all": True}, headers=self.env.mh)
        message = self.assert_disk_answer(r, SENTENCE)
        self.assertIn(f"Not stopped: {self.a['label']}", message)
        self.assertNotIn(self.b["label"] + ".", message.replace(self.a["label"], ""))
        self.assertEqual(r.json()["failed"], [self.a["id"]])
        self.assertEqual(r.json()["stopped"], [self.b["id"]])
        self.assertEqual(self.active(), [self.a["id"]])
        self.assertEqual(self.files(self.demo_dir), [f"{self.a['id']}.json"])

    def test_flatten_when_the_manifest_cannot_be_written(self) -> None:
        with no_file("/active/"):
            self.assert_disk_answer(self.stop(self.a["id"], flatten=True), FLATTEN_SENTENCE)
        self.assert_nothing_happened()

    def test_flatten_when_the_rows_cannot_be_written(self) -> None:
        for after in (0, 1):  # the old row, then the new one
            with self.subTest(after=after):
                with no_row(self.env, after):
                    self.assert_disk_answer(self.stop(self.a["id"], flatten=True), FLATTEN_SENTENCE)
                self.assert_nothing_happened()

    def test_flatten_when_the_manifest_cannot_be_published(self) -> None:
        real = os.replace

        def replace(src: Any, dst: Any) -> None:
            if "active" in str(dst):
                raise full_fs()
            real(src, dst)

        with mock.patch.object(os, "replace", side_effect=replace):
            self.assert_disk_answer(self.stop(self.a["id"], flatten=True), FLATTEN_SENTENCE)
        self.assert_nothing_happened()

    def test_a_refused_flatten_stays_a_refusal_without_an_audit_line(self) -> None:
        self.demo(pinned_environment="demo", engine="single")
        with no_audit(self.env):
            r = self.stop(self.a["id"], flatten=True)
        self.assertEqual(r.status_code, 409, r.text)

    def test_a_deploy_needs_no_audit_line_a_change_of_keys_does(self) -> None:
        client = TestClient(
            self.env.app, base_url="http://localhost", raise_server_exceptions=False
        )
        client.cookies = self.c.cookies
        with no_audit(self.env):
            self.ok("SOLUSDT-LINEAR.BYBIT", "demo")
            r = self.c.post(f"/api/deployments/{self.a['id']}/resume", json={}, headers=self.env.mh)
            self.assertEqual(r.status_code, 200, r.text)
            keys = {"api_key": "TESTKEYxxxxxxxx", "api_secret": "TESTSECRETyyyyyyyyyy"}
            r = client.put(
                "/api/settings/keys/testnet",
                json={**keys, "password": PASSWORD},
                headers=self.env.mh,
            )
            self.assertEqual(r.status_code, 500, r.text)

    def test_after_a_refused_flatten_a_stop_works(self) -> None:
        """What the Flatten answer says ("press Stop") is true on a full disk."""
        with no_file("/active/"), no_row(self.env), no_audit(self.env):
            self.assert_disk_answer(self.stop(self.a["id"], flatten=True), FLATTEN_SENTENCE)
            self.assertEqual(node_runs(self.demo_dir), sorted([self.a["id"], self.b["id"]]))
            self.assertEqual(self.stop(self.a["id"]).status_code, 200)
            self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])


class TestStopSingleEngine(unittest.TestCase):
    def setUp(self) -> None:
        test_api.TestDeploymentHardening.setUp(self)
        r = test_api.TestDeploymentHardening.deploy(self)
        self.assertEqual(r.status_code, 200, r.text)
        self.id = r.json()["deployment"]["id"]

    def stop(self, **body: Any):
        return self.c.post("/api/deployments/stop", json=body, headers=self.env.mh)

    def loaded(self) -> dict:
        return manifest.read_manifest(self.env.config.deploy_dir)[0]

    def assert_nothing_happened(self) -> None:
        self.assertEqual(self.c.get("/api/deployments").json()["current"]["id"], self.id)
        self.assertEqual(
            (self.loaded()["action"], self.loaded()["deployment_id"]), ("deploy", self.id)
        )
        names = [p.name for p in self.env.config.deploy_dir.iterdir() if "order" in p.name]
        self.assertEqual(names, [])

    def test_after_a_refused_flatten_a_stop_works(self) -> None:
        with no_file("active.json"), no_row(self.env), no_audit(self.env):
            r = self.stop(flatten=True)
            self.assertEqual(r.status_code, 503, r.text)
            self.assertEqual(r.json()["message"], FLATTEN_SENTENCE)
            self.assertEqual(self.loaded()["deployment_id"], self.id)
            self.assertEqual(self.stop().status_code, 200)
            self.assertIsNone(manifest.read_manifest(self.env.config.deploy_dir))

    def test_without_an_audit_line(self) -> None:
        with no_audit(self.env):
            flat = self.stop(flatten=True)
            self.assertEqual(flat.status_code, 200, flat.text)
            self.assertEqual(self.stop().status_code, 200)
        self.assertEqual(self.loaded()["action"], "stop")

    def test_when_the_order_cannot_be_written(self) -> None:
        for fault in (no_file("active.json"), no_row(self.env)):
            with self.subTest(fault=fault), fault:
                r = self.stop(flatten=True)
                self.assertEqual(r.status_code, 503, r.text)
                self.assertTrue(r.json()["message"].startswith(FLATTEN_SENTENCE))
            self.assert_nothing_happened()

    def test_a_stop_without_room_for_the_stop_manifest_removes_active_json(self) -> None:
        with no_file("active.json"):
            r = self.stop()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(manifest.read_manifest(self.env.config.deploy_dir))
        self.assertIsNone(self.c.get("/api/deployments").json()["current"])
        self.assertEqual(
            [p.name for p in self.env.config.deploy_dir.iterdir() if p.name.startswith(".")], []
        )

    def test_flatten_without_active_json(self) -> None:
        manifest.manifest_path(self.env.config.deploy_dir).unlink()
        r = self.stop(flatten=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.loaded()["flatten_only"])

    def test_flatten_needs_the_space_of_one_manifest_only(self) -> None:
        with mock.patch.object(Path, "write_bytes", side_effect=full_fs()):
            r = self.stop(flatten=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.loaded()["flatten_only"])

    def test_stop_when_the_row_cannot_be_written(self) -> None:
        with no_row(self.env):
            r = self.stop()
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["note"], deployments.STOPPED_NOT_RECORDED)
            self.assertEqual(self.loaded()["action"], "stop")
            self.assertEqual(self.c.get("/api/deployments").json()["current"]["id"], self.id)
        self.assertIsNone(self.c.get("/api/deployments").json()["current"])


class TestKill(test_kill_switch.KillBase):
    def setUp(self) -> None:
        super().setUp()
        self.a, self.b = self.ok(BTC), self.ok(ETH)
        self.publish(self.a, self.b)

    def test_without_an_audit_line(self) -> None:
        with no_audit(self.env):
            r = self.kill(self.a["id"])
        self.assertIn(r.status_code, (200, 202), r.text)
        self.assertEqual([p.name for p in self.kill_dir().glob("*.json")], [f"{self.a['id']}.json"])

    def test_the_request_is_written_before_the_audit_line(self) -> None:
        db = self.env.app.state.platform.db
        seen = []

        def audit(*_: Any) -> int:
            seen.append(len(list(self.kill_dir().glob("*.json"))))
            raise full_db()

        with mock.patch.object(db, "audit", side_effect=audit):
            self.assertIn(self.kill(self.a["id"]).status_code, (200, 202))
        self.assertEqual(seen, [1])

    def test_when_the_request_cannot_be_written(self) -> None:
        with no_file("/kill/"):
            r = self.kill(self.a["id"])
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"], "disk_write_failed")
        self.assertEqual(r.json()["message"], FLATTEN_SENTENCE)
        self.assertEqual(list(self.kill_dir().glob("*.json")), [])
        self.assertEqual(len(self.listing()["active"]), 2)

    def test_a_finished_kill_answers_also_when_the_row_cannot_be_written(self) -> None:
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            deployments=[
                *self.records(self.a, kill=test_kill_switch.node_kill()),
                *self.records(self.b),
            ],
        )
        with no_row(self.env), no_audit(self.env):
            r = self.kill(self.a["id"])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["state"], "done")
            # still shown as active; the request and the manifest wait for space
            self.assertEqual(len(self.listing()["active"]), 2)
            self.assertEqual(len(self.files()), 2)
        self.assertEqual([d["id"] for d in self.listing()["active"]], [self.b["id"]])
        self.assertEqual(self.files(), [f"{self.b['id']}.json"])

    def test_stop_of_a_killed_deployment_when_the_row_cannot_be_written(self) -> None:
        with no_audit(self.env):
            self.kill(self.a["id"])
        with no_row(self.env):
            r = self.c.post(f"/api/deployments/{self.a['id']}/stop", json={}, headers=self.env.mh)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(list(self.kill_dir().glob("*.json")), [])
            self.assertEqual(self.files(), [f"{self.b['id']}.json"])
        self.assertEqual([d["id"] for d in self.listing()["active"]], [self.b["id"]])

    def test_a_kill_cut_off_after_the_row_does_not_leave_the_strategy(self) -> None:
        """The older gap: the row says killed, the API ends, the manifest is still there."""
        self.publish(self.a, self.b)
        self.kill(self.a["id"])
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            deployments=[
                *self.records(self.a, kill=test_kill_switch.node_kill()),
                *self.records(self.b),
            ],
        )
        status = json.loads(self.env.redis.values[self.env.config.node_status_key])
        service = self.env.app.state.platform.deployments
        with (
            mock.patch.object(manifest, "remove_deployment", side_effect=Crash()),
            self.assertRaises(Crash),
        ):
            service.kill_progress(self.a["id"], status)
        self.assertIn(f"{self.a['id']}.json", self.files())
        # the API starts again, then the node
        deployments.DeploymentService(service.db, service.dir, engine="multi")
        read = [e.deployment_id for e in manifest.read_deployments(self.env.config.deploy_dir)]
        self.assertEqual(read, [self.b["id"]])


class TestCleanUp(TwoRunning):
    """Which manifests of `active/` the check removes."""

    def service(self) -> Any:
        return self.env.app.state.platform.deployments

    def end(self, deployment_id: str, state: str = "stopped") -> None:
        self.service().db.execute(
            "UPDATE deployments SET state=? WHERE id=?", (state, deployment_id)
        )

    def names(self) -> list[str]:
        return self.files(self.demo_dir)

    def test_ended_rows_only_with_a_line_for_each(self) -> None:
        for state in ("stopped", "superseded"):
            with self.subTest(state=state):
                dep = self.ok("SOLUSDT-LINEAR.BYBIT", "demo")
                self.end(dep["id"], state)
                with self.assertLogs("platform", "WARNING") as logs:
                    self.service().finalize_kills(None)
                self.assertIn(dep["id"], " ".join(logs.output))
                self.assertNotIn(f"{dep['id']}.json", self.names())
                line = self.service().db.list_audit(1)[0]
                self.assertEqual(
                    (line["action"], line["detail"]["deployment"]),
                    ("ended_manifest_removed", dep["id"]),
                )
        self.assertEqual(len(self.names()), 2)

    def test_a_failed_audit_line_does_not_stop_it(self) -> None:
        self.end(self.a["id"])
        with no_audit(self.env):
            self.service().finalize_kills(None)
        self.assertEqual(self.names(), [f"{self.b['id']}.json"])

    def test_never_a_file_without_a_row_of_another_node_or_that_cannot_be_read(self) -> None:
        stray = self.demo_dir / "active" / "00000000-0000-4000-8000-000000000000.json"
        stray.write_text((self.demo_dir / "active" / f"{self.a['id']}.json").read_text())
        self.service().finalize_kills(None)
        self.assertEqual(len(self.names()), 3)
        self.end(self.a["id"])
        self.service().db.execute(
            "UPDATE deployments SET node='mainnet' WHERE id=?", (self.a["id"],)
        )
        self.service().finalize_kills(None)
        self.assertEqual(len(self.names()), 3)
        self.end(self.b["id"])
        db = self.service().db
        with mock.patch.object(db, "one", side_effect=full_db()):
            self.service().finalize_kills(None)
        self.assertEqual(len(self.names()), 3)

    def test_the_stop_of_another_one_cleans_up_too(self) -> None:
        self.end(self.a["id"])
        self.assertEqual(self.stop(self.b["id"]).status_code, 200)
        self.assertEqual(self.names(), [])


class Crash(BaseException):
    """The API ends here."""


@contextlib.contextmanager
def ends_before(env: Env, step: int, copy_to: Path):
    """
    Just before the `step`-th change of a file or a deployment row: everything on the disk is copied, as a
    power loss would leave it, and the call ends.
    """
    count = [0]

    def here() -> None:
        count[0] += 1
        if count[0] == step:
            shutil.copytree(env.tmp.name, copy_to)
            raise Crash

    def before(real: Any):
        def call(*args: Any, **kwargs: Any):
            if str(args[0]).startswith(str(env.config.deploy_dir)):
                here()
            return real(*args, **kwargs)

        return call

    db = env.app.state.platform.db
    real = db._conn  # noqa: SLF001

    class Watched:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def execute(self, sql: str, *args: Any) -> Any:
            if sql == "COMMIT" or ("deployments" in sql and sql.split()[0] in ("UPDATE", "INSERT")):
                here()
            return real.execute(sql, *args)

    db._conn = Watched()  # noqa: SLF001
    try:
        with (
            mock.patch.object(os, "replace", before(os.replace)),
            mock.patch.object(Path, "unlink", before(Path.unlink)),
            mock.patch.object(Path, "write_text", before(Path.write_text)),
            mock.patch.object(Path, "write_bytes", before(Path.write_bytes)),
        ):
            yield
    finally:
        db._conn = real  # noqa: SLF001


def unseen(folder: Path, engine: str, *, newer_wins: bool) -> list[str]:
    """
    Deployments the node's own reader would run in full although the page does not show them as active.
    `newer_wins`: a manifest named in another's `replaces` is not run (the node keeps the newer).
    """
    with contextlib.closing(sqlite3.connect(folder / "data" / "platform.db")) as db:
        shown = {r[0] for r in db.execute("SELECT id FROM deployments WHERE state='active'")}
    if engine == "multi":
        entries = manifest.read_deployments(folder / "deployments")
        read = [(e.deployment_id, e.manifest) for e in entries if e.manifest]
    else:
        found = manifest.read_manifest(folder / "deployments")
        read = (
            [(found[0]["deployment_id"], found[0])]
            if found and found[0]["action"] == "deploy"
            else []
        )
    replaced = {m.get("replaces") for _, m in read} if newer_wins else set()
    return [i for i, m in read if not m["flatten_only"] and i not in replaced and i not in shown]


def node_runs(folder: Path, holder: str | None = None) -> list[str]:
    """
    What the multi node runs, by its own `resolve_entries`: after a start, or (`holder`) while it runs
    that deployment.
    """
    node_dir = Path("/srv/node")
    if not node_dir.exists():
        raise unittest.SkipTest("node/ is not mounted")
    sys.path.insert(0, str(node_dir))
    try:
        engine = importlib.import_module("deployment_engine")
    finally:
        sys.path.remove(str(node_dir))
    entries = manifest.read_deployments(folder)
    holders = {e.manifest["slot"]: e.deployment_id for e in entries if e.deployment_id == holder}
    return sorted(engine.resolve_entries(entries, 10, holders)[0])


def running(folder: Path, engine: str) -> list[str]:
    """What the node's own reader runs."""
    if engine == "multi":
        entries = manifest.read_deployments(folder / "deployments")
        replaced = {e.manifest.get("replaces") for e in entries if e.manifest}
        return sorted(e.deployment_id for e in entries if e.deployment_id not in replaced)
    found = manifest.read_manifest(folder / "deployments")
    return [found[0]["deployment_id"]] if found and found[0]["action"] == "deploy" else []


class Ends:
    """Ends the API before every step of an order, one run per step."""

    engine = "multi"

    def check_every_step(self, order: Any, *, exact: bool = False) -> None:
        """`exact`: after the start also everything shown runs (a Deploy or Resume)."""
        with tempfile.TemporaryDirectory() as keep:
            saved = Path(keep) / "start"
            shutil.copytree(self.env.tmp.name, saved)
            for step in range(1, 40):
                copy = Path(keep) / str(step)
                self.restore(saved)
                try:
                    with ends_before(self.env, step, copy):
                        order()
                except Crash:
                    pass
                if not copy.exists():
                    self.assertGreater(step, 2, "the order has steps to end before")
                    return
                self.assertEqual(unseen(copy, self.engine, newer_wins=True), [], f"step {step}")
                # the API starts again: then nothing at all is left that the page does not show
                db = Database(copy / "data" / "platform.db")
                service = deployments.DeploymentService(
                    db, copy / "deployments", engine=self.engine
                )
                service.finalize_kills(None)
                if exact:
                    self.assertEqual(
                        sorted(r["id"] for r in service.active()),
                        running(copy, self.engine),
                        f"step {step}",
                    )
                db.close()
                self.assertEqual(unseen(copy, self.engine, newer_wins=False), [], f"step {step}")
            self.fail("the order never finished")

    def restore(self, saved: Path) -> None:
        """Back to the start: the manifests and the rows."""
        deploy = self.env.config.deploy_dir
        shutil.rmtree(deploy)
        shutil.copytree(saved / "deployments", deploy)
        db = self.env.app.state.platform.db
        with contextlib.closing(sqlite3.connect(saved / "data" / "platform.db")) as old:
            rows = old.execute("SELECT * FROM deployments").fetchall()
        db.execute("DELETE FROM deployments")
        for row in rows:
            marks = ",".join("?" * len(row))
            db.execute(f"INSERT INTO deployments VALUES ({marks})", tuple(row))
        getattr(self.env.app.state.platform.deployments, "_unrecorded", {}).clear()  # noqa: SLF001

    def status(self) -> dict:
        return json.loads(self.env.redis.values[self.env.config.node_status_key])

    def deploy_call(self, instrument: str | None = None):
        body: dict[str, Any] = {"strategy_id": self.ema, "environment": "demo", "risk": RISK}
        if instrument:
            body["instrument_id"] = instrument
        service = self.env.app.state.platform.deployments
        return lambda: service.deploy(DeployRequest(**body), self.status())

    def resume_call(self, deployment_id: str):
        service = self.env.app.state.platform.deployments
        return lambda: service.resume(deployment_id, None, self.status())

    def stop_call(self, deployment_id: str | None = None, **body: Any):
        service = self.env.app.state.platform.deployments
        return lambda: service.stop(StopRequest(**body), self.status(), {}, deployment_id)


class TestTheApiEndsMulti(Ends, TwoRunning):
    def test_stop(self) -> None:
        self.check_every_step(self.stop_call(self.a["id"]))

    def test_stop_all(self) -> None:
        self.check_every_step(self.stop_call(all=True))

    def test_flatten(self) -> None:
        self.check_every_step(self.stop_call(self.a["id"], flatten=True))

    def test_deploy(self) -> None:
        self.check_every_step(self.deploy_call("SOLUSDT-LINEAR.BYBIT"), exact=True)

    def test_resume(self) -> None:
        self.check_every_step(self.resume_call(self.a["id"]), exact=True)


class TestTheApiEndsSingle(Ends, unittest.TestCase):
    engine = "single"

    def setUp(self) -> None:
        TestStopSingleEngine.setUp(self)

    def test_stop(self) -> None:
        self.check_every_step(self.stop_call())

    def test_flatten(self) -> None:
        self.check_every_step(self.stop_call(flatten=True))

    def test_a_deploy_that_replaces_another(self) -> None:
        self.check_every_step(self.deploy_call(), exact=True)

    def test_resume(self) -> None:
        self.check_every_step(self.resume_call(self.id), exact=True)

    def test_the_first_deploy(self) -> None:
        self.stop_call()()
        self.check_every_step(self.deploy_call(), exact=True)


def read_ids(folder: Path) -> list[str]:
    """What the multi node reads."""
    return sorted(e.deployment_id for e in manifest.read_deployments(folder) if e.manifest)


@contextlib.contextmanager
def no_rename(part: str):
    real = os.replace

    def replace(src: Any, dst: Any) -> None:
        if part in Path(dst).as_posix():
            raise full_fs()
        real(src, dst)

    with mock.patch.object(os, "replace", replace):
        yield


@contextlib.contextmanager
def no_removal(deployment_id: str):
    """This one manifest cannot be removed."""
    real = Path.unlink

    def unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.name == f"{deployment_id}.json" and path.parent.name == "active":
            raise OSError(5, "Input/output error")
        real(path, *args, **kwargs)

    with mock.patch.object(Path, "unlink", unlink):
        yield


class TestAReplacedFileThatCannotBeRemoved(TwoRunning):
    """The old manifest stays. Without its successor the node would run it again, so that one stays too."""

    def replace(self, deployment_id: str, order: str) -> str:
        """Resume or Flatten; returns the id of the new deployment."""
        if order == "resume":
            r = self.c.post(
                f"/api/deployments/{deployment_id}/resume", json={}, headers=self.env.mh
            )
        else:
            r = self.stop(deployment_id, flatten=True)
        self.assertEqual(r.status_code, 200, r.text)
        (new,) = set(self.active()) - {deployment_id, self.b["id"]}
        return new

    def assert_runs(self, *ids: str, holder: str) -> None:
        expected = sorted([*ids, self.b["id"]])
        self.assertEqual(node_runs(self.demo_dir), expected)  # after a start of the node
        self.assertEqual(node_runs(self.demo_dir, holder), expected)  # while it runs

    def assert_request_stays(self, deployment_id: str) -> None:
        """Without it a node that starts again would run the killed strategy from the file."""
        for poll in (1, 2):
            self.active()
            self.assertIsNotNone(manifest.read_kill_request(self.demo_dir, deployment_id), poll)
            self.assertIn(f"{deployment_id}.json", self.files(self.demo_dir))

    def test_a_stop_is_refused_and_the_new_one_goes_on(self) -> None:
        for order in ("resume", "flatten"):
            with self.subTest(order):
                old = self.a["id"]
                with no_removal(old):
                    new = self.replace(old, order)
                    self.assert_runs(new, holder=new)
                    self.assert_disk_answer(self.stop(new))
                    self.assert_runs(new, holder=new)
                    self.assertEqual(self.active(), sorted([new, self.b["id"]]))
                self.assertEqual(self.stop(new).status_code, 200)
                self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])
                self.a = self.ok(BTC, "demo")

    def test_a_finished_kill_does_not_bring_the_old_one_back(self) -> None:
        for order in ("resume", "flatten"):
            with self.subTest(order):
                old = self.a["id"]
                with no_removal(old):
                    new = self.replace(old, order)
                    record = {"id": new, "deployment_id": new, "instrument_id": BTC}
                    self.demo(deployments=[{**record, "state": "loaded"}])
                    with mock.patch.multiple(main, KILL_WAIT_SECS=0.1, KILL_POLL_SECS=0.05):
                        r = self.c.post(
                            f"/api/deployments/{new}/kill", json={}, headers=self.env.mh
                        )
                    self.assertEqual(r.status_code, 202, r.text)
                    request = manifest.read_kill_request(self.demo_dir, new)
                    done = test_kill_switch.node_kill(kill_id=request["kill_id"])
                    self.demo(deployments=[{**record, "state": "killed", "kill": done}])
                    self.assertNotIn(new, self.active())  # this poll finishes the kill
                    # the killed one keeps its file and its request, so the old one does not start
                    self.assert_runs(new, holder=new)
                    self.assert_request_stays(new)
                self.active()  # the next check removes both files
                self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])
                self.assertIsNone(manifest.read_kill_request(self.demo_dir, new))
                self.demo()
                self.a = self.ok(BTC, "demo")

    def test_a_kill_that_ends_while_it_is_asked_answers_done(self) -> None:
        old = self.a["id"]
        with no_removal(old):
            new = self.replace(old, "resume")
            kill_id = "00000000-0000-4000-8000-00000000000c"
            record = {"id": new, "deployment_id": new, "instrument_id": BTC, "state": "killed"}
            done = test_kill_switch.node_kill(kill_id=kill_id)
            self.demo(deployments=[{**record, "kill": done}])
            with mock.patch.object(deployments, "new_id", lambda: kill_id):
                r = self.c.post(f"/api/deployments/{new}/kill", json={}, headers=self.env.mh)
            self.assertEqual((r.status_code, r.json().get("state")), (200, "done"), r.text)
            self.assert_runs(new, holder=new)
            self.assert_request_stays(new)
        self.active()
        self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])
        self.assertIsNone(manifest.read_kill_request(self.demo_dir, new))

    def test_a_finished_kill_and_a_start_do_not_bring_the_old_one_back(self) -> None:
        for order in ("resume", "flatten"):
            with self.subTest(order):
                old = self.a["id"]
                with no_removal(old):
                    new = self.replace(old, order)
                    kill_id = "00000000-0000-4000-8000-00000000000c"
                    record = {"id": new, "deployment_id": new, "instrument_id": BTC}
                    done = test_kill_switch.node_kill(kill_id=kill_id)
                    self.demo(deployments=[{**record, "state": "killed", "kill": done}])
                    with mock.patch.object(deployments, "new_id", lambda: kill_id):
                        r = self.c.post(
                            f"/api/deployments/{new}/kill", json={}, headers=self.env.mh
                        )
                    self.assertEqual((r.status_code, r.json().get("state")), (200, "done"), r.text)
                    db = self.env.app.state.platform.db
                    start_as_the_demo_node_does(db, self.demo_dir)
                    self.assert_runs(new, holder=new)
                    self.assertIsNotNone(manifest.read_kill_request(self.demo_dir, new))
                    self.assertIn(f"{new}.json", self.files(self.demo_dir))
                self.active()  # the next check removes both files
                self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])
                self.assertIsNone(manifest.read_kill_request(self.demo_dir, new))
                self.demo()
                self.a = self.ok(BTC, "demo")

    def test_replaced_twice_the_newest_runs(self) -> None:
        for order in ("resume", "flatten"):
            with self.subTest(order):
                first = self.a["id"]
                with no_removal(first):
                    second = self.replace(first, "resume")
                    time.sleep(1.1)  # `created_at` has whole seconds; the node takes the newer
                    third = self.replace(second, order)
                    self.assert_runs(third, holder=third)
                    self.assert_disk_answer(self.stop(third))
                    self.assert_runs(third, holder=third)
                self.active()
                self.assertEqual(
                    self.files(self.demo_dir),
                    sorted([f"{third}.json", f"{self.b['id']}.json"]),
                )
                self.assertEqual(self.stop(third).status_code, 200)
                self.a = self.ok(BTC, "demo")

    def test_a_circle_of_replaces_ends(self) -> None:
        folder = self.demo_dir
        doc = json.loads((folder / "active" / f"{self.a['id']}.json").read_text())
        x, y = "00000000-0000-4000-8000-00000000000a", "00000000-0000-4000-8000-00000000000b"
        for own, other in ((x, y), (y, x)):
            manifest.write_deployment(
                folder, {**doc, "deployment_id": own, "state_id": own, "replaces": other}
            )
        service = self.env.app.state.platform.deployments
        self.assertTrue(service._remove_file(x))  # noqa: SLF001
        self.assertEqual(
            self.files(folder), sorted([f"{self.a['id']}.json", f"{self.b['id']}.json"])
        )


class TestDeployOnAFullDisk(TwoRunning):
    SOL = "SOLUSDT-LINEAR.BYBIT"

    def resume(self, deployment_id: str):
        return self.c.post(f"/api/deployments/{deployment_id}/resume", json={}, headers=self.env.mh)

    def test_when_the_manifest_cannot_be_written(self) -> None:
        with no_file("/active/"):
            assert_not_started(self, self.post(self.SOL, "demo"), goes_on=False)
            assert_not_started(self, self.resume(self.a["id"]), goes_on=True)
        self.assert_nothing_happened()

    def test_when_the_rows_cannot_be_written(self) -> None:
        with no_row(self.env):
            assert_not_started(self, self.post(self.SOL, "demo"), goes_on=False)
            assert_not_started(self, self.resume(self.a["id"]), goes_on=True)
        self.assert_nothing_happened()

    def test_when_the_rename_fails_only_the_new_row_is_stopped(self) -> None:
        for name in ("deploy", "resume"):
            with self.subTest(name), no_rename("/active/"):
                r = self.post(self.SOL, "demo") if name == "deploy" else self.resume(self.a["id"])
                assert_not_started(self, r, goes_on=name == "resume")
            self.assert_nothing_happened()
            self.assertEqual(read_ids(self.demo_dir), sorted([self.a["id"], self.b["id"]]))
            row = self.c.get(f"/api/deployments/{self.a['id']}").json()
            self.assertEqual((row["state"], row["stop_reason"]), ("active", None))

    def test_when_only_the_new_row_can_be_written(self) -> None:
        with no_rename("/active/"), no_row(self.env, 1):
            assert_not_started(self, self.resume(self.a["id"]), goes_on=True)
            # the old one goes on and is shown; the new one is shown too until it can be marked
            self.assertEqual(read_ids(self.demo_dir), sorted([self.a["id"], self.b["id"]]))
            self.assertEqual(len(self.active()), 3)
        self.assert_nothing_happened()

    def test_after_a_restart_the_old_one_goes_on(self) -> None:
        with no_rename("/active/"), no_row(self.env, 1):
            self.resume(self.a["id"])
        service = self.env.app.state.platform.deployments
        service._unrecorded.clear()  # noqa: SLF001 - restarted
        service.engine_housekeeping()
        self.assert_nothing_happened()

    def test_after_a_restart_a_stop_clears_a_first_deploy(self) -> None:
        with no_rename("/active/"), no_row(self.env, 1):
            assert_not_started(self, self.post(self.SOL, "demo"), goes_on=False)
        getattr(self.env.app.state.platform.deployments, "_unrecorded", {}).clear()  # noqa: SLF001
        new = [i for i in self.active() if i not in (self.a["id"], self.b["id"])]
        self.assertEqual(len(new), 1)
        self.assertEqual(self.stop(new[0]).status_code, 200)
        self.assert_nothing_happened()

    def cut_before_the_rename(self, order: Any) -> str:
        """The API ends before the rename; returns the id of the new row."""
        real = os.replace

        def replace(src: Any, dst: Any) -> None:
            if "/active/" in Path(dst).as_posix():
                raise Crash
            real(src, dst)

        service = self.env.app.state.platform.deployments
        before = {r["id"] for r in service.active()}
        with (
            mock.patch.object(os, "replace", replace),
            mock.patch.object(Path, "unlink", lambda *_a, **_k: None),  # nothing runs any more
            self.assertRaises(Crash),
        ):
            order(service, json.loads(self.env.redis.values[self.env.config.node_status_key]))
        (new,) = {r["id"] for r in service.active()} - before
        return new

    def orders(self):
        yield "resume", lambda service, status: service.resume(self.a["id"], None, status)
        body = DeployRequest(
            strategy_id=self.ema, instrument_id=self.SOL, environment="demo", risk=RISK
        )
        yield "deploy", lambda service, status: service.deploy(body, status)

    def test_ended_before_the_rename_the_start_publishes_it(self) -> None:
        for name, order in self.orders():
            with self.subTest(name):
                new = self.cut_before_the_rename(order)
                self.assertNotIn(new, read_ids(self.demo_dir))
                service = self.env.app.state.platform.deployments
                again = deployments.DeploymentService(service.db, service.dir, engine="multi")
                shown = sorted(r["id"] for r in again.active())
                self.assertIn(new, shown)
                self.assertEqual(read_ids(self.demo_dir), shown)
                self.a["id"] = new if name == "resume" else self.a["id"]

    def test_when_the_rename_at_the_start_fails_too_the_old_one_goes_on(self) -> None:
        _, order = next(self.orders())
        self.cut_before_the_rename(order)
        service = self.env.app.state.platform.deployments
        with no_rename("/active/"):
            deployments.DeploymentService(service.db, service.dir, engine="multi")
        self.assert_nothing_happened_but_the_files_are_read()

    def assert_nothing_happened_but_the_files_are_read(self) -> None:
        ids = sorted([self.a["id"], self.b["id"]])
        self.assertEqual((self.active(), read_ids(self.demo_dir)), (ids, ids))


class TestTwoRowsForOnePlace(unittest.TestCase):
    """
    Multi engine, for a short time: the old row and the new one of a Resume are both active. Either the
    new one does not run (the rename failed), or the old one does not (its row could not be written).
    """

    def pair(self, new_runs: bool) -> tuple[Any, str, str]:
        case = TwoRunning()
        case.setUp()
        self.addCleanup(case.doCleanups)
        old = case.a["id"]
        faults = [no_row(case.env, 1)] + ([] if new_runs else [no_rename("/active/")])
        with contextlib.ExitStack() as stack:
            for fault in faults:
                stack.enter_context(fault)
            r = case.c.post(f"/api/deployments/{old}/resume", json={}, headers=case.env.mh)
        self.assertEqual(r.status_code, 200 if new_runs else 503, r.text)
        rows = self.rows(case)
        self.assertEqual(len(rows), 3)
        (new,) = [i for i in rows if i not in (old, case.b["id"])]
        case.env.app.state.platform.deployments._unrecorded.clear()  # noqa: SLF001
        running = new if new_runs else old
        self.assertEqual(read_ids(case.demo_dir), sorted([running, case.b["id"]]))
        case.demo(
            deployments=[
                {
                    "id": i,
                    "deployment_id": i,
                    "instrument_id": BTC if i == running else ETH,
                    "state": "loaded",
                }
                for i in (running, case.b["id"])
            ]
        )
        return case, old, new

    @staticmethod
    def rows(case: Any) -> list[str]:
        service = case.env.app.state.platform.deployments
        return sorted(r["id"] for r in service.active())

    def check(self, case: Any) -> None:
        root = Path(case.env.tmp.name)
        self.assertEqual(unseen(root, "multi", newer_wins=True), [])

    def act(self, case: Any, action: str, target: str | None):
        post = lambda url, body: case.c.post(url, json=body, headers=case.env.mh)  # noqa: E731
        if action == "stop all":
            return post("/api/deployments/stop", {"all": True})
        if action == "kill":
            with mock.patch.multiple(main, KILL_WAIT_SECS=0.1, KILL_POLL_SECS=0.05):
                return post(f"/api/deployments/{target}/kill", {})
        return post(f"/api/deployments/{target}/stop", {"flatten": action == "flatten"})

    # action, on which row -> answer when the new one does not run / when it does
    TABLE = (
        ("stop", "old", 200, 200),
        ("stop", "new", 200, 200),
        ("flatten", "old", 200, 404),
        ("flatten", "new", 404, 200),
        ("kill", "old", 202, 409),
        ("kill", "new", 409, 202),
        ("stop all", None, 200, 200),
    )

    def test_every_order_on_either_row(self) -> None:
        for new_runs in (False, True):
            for action, on, *answers in self.TABLE:
                with self.subTest(new_runs=new_runs, action=action, on=on):
                    case, old, new = self.pair(new_runs)
                    target = {"old": old, "new": new, None: None}[on]
                    r = self.act(case, action, target)
                    self.assertEqual(r.status_code, answers[new_runs], r.text)
                    self.check(case)
                    left = read_ids(case.demo_dir)
                    running = new if new_runs else old
                    if action == "stop all":
                        self.assertEqual((left, self.rows(case)), ([], []))
                    elif action == "stop":
                        self.assertEqual(target in left, False)
                        self.assertEqual(running in left, target != running)
                        self.assertNotIn(target, self.rows(case))

    def test_every_order_while_no_row_can_be_written(self) -> None:
        for new_runs in (False, True):
            for action, on, *_ in self.TABLE:
                if action == "kill":
                    continue
                with self.subTest(new_runs=new_runs, action=action, on=on):
                    case, old, new = self.pair(new_runs)
                    target = {"old": old, "new": new, None: None}[on]
                    with no_row(case.env):
                        r = self.act(case, action, target)
                        self.check(case)
                    expected = (409, 503) if action == "flatten" else (200,)
                    self.assertIn(r.status_code, expected, r.text)

    def test_it_stays_until_a_row_can_be_written(self) -> None:
        case, old, new = self.pair(True)
        service = case.env.app.state.platform.deployments
        with no_row(case.env):
            service.finalize_kills(None)
            self.assertEqual(len(self.rows(case)), 3)
        service.finalize_kills(None)
        self.assertEqual(self.rows(case), sorted([new, case.b["id"]]))
        self.assertEqual(service.get(old)["state"], "superseded")


class TestFinishingRowsWithTheWrongEngine(TwoRunning):
    def test_at_construction_nothing_that_runs_is_ended(self) -> None:
        folder = self.demo_dir
        os.replace(folder / "active" / f"{self.a['id']}.json", folder / "active.json")
        service = self.env.app.state.platform.deployments
        deployments.DeploymentService(service.db, service.dir, engine="single")
        both = sorted([self.a["id"], self.b["id"]])
        self.assertEqual(sorted(r["id"] for r in service.active()), both)


class TestSingleDeployOnAFullDisk(unittest.TestCase):
    setUp = TestStopSingleEngine.setUp
    stop = TestStopSingleEngine.stop
    loaded = TestStopSingleEngine.loaded
    assert_nothing_happened = TestStopSingleEngine.assert_nothing_happened

    def replace(self):
        return test_api.TestDeploymentHardening.deploy(self)

    def test_when_it_cannot_be_written_or_renamed(self) -> None:
        for fault in (no_file("active.json"), no_row(self.env), no_rename("active.json")):
            with self.subTest(fault=fault), fault:
                r = self.replace()
                self.assertEqual(r.status_code, 503, r.text)
                self.assertEqual(r.json()["error"], "disk_write_failed")
            self.assert_nothing_happened()

    def pair(self, *, new_runs: bool) -> str:
        """Two active rows after a Deploy over another; returns the new id."""
        faults = [no_row(self.env, 1)] + ([] if new_runs else [no_rename("active.json")])
        with contextlib.ExitStack() as stack:
            for fault in faults:
                stack.enter_context(fault)
            r = self.replace()
        self.assertEqual(r.status_code, 200 if new_runs else 503, r.text)
        service = self.env.app.state.platform.deployments
        service._unrecorded.clear()  # noqa: SLF001
        (new,) = [r["id"] for r in service.active() if r["id"] != self.id]
        self.assertEqual(self.loaded()["deployment_id"], new if new_runs else self.id)
        return new

    def shown(self) -> list[str]:
        return [d["id"] for d in self.c.get("/api/deployments").json()["active"]]

    def test_when_only_the_new_row_can_be_written_the_old_one_goes_on(self) -> None:
        self.pair(new_runs=False)
        self.env.app.state.platform.deployments.engine_housekeeping()
        self.assertEqual(self.shown(), [self.id])
        self.assertEqual(self.loaded()["deployment_id"], self.id)
        r = self.stop(flatten=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.loaded()["flatten_only"])

    def test_flatten_takes_the_one_that_runs_also_with_files_left_in_active(self) -> None:
        new = self.pair(new_runs=False)
        folder = self.env.config.deploy_dir / "active"
        folder.mkdir()
        (folder / "00000000-0000-4000-8000-000000000000.json").write_text("{}")
        r = self.c.post(f"/api/deployments/{new}/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        line = next(
            e for e in self.env.app.state.platform.db.list_audit(5) if e["action"] == "flatten"
        )
        self.assertEqual(line["detail"]["flattened_deployment"], self.id)

    def test_a_row_that_was_replaced_cannot_be_resumed(self) -> None:
        new = self.pair(new_runs=True)
        r = self.c.post(f"/api/deployments/{self.id}/resume", json={}, headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "not_active"), r.text)
        self.assertEqual((self.shown(), self.loaded()["deployment_id"]), ([new], new))

    def test_ended_before_the_rename_and_the_rename_at_the_start_fails(self) -> None:
        real = os.replace

        def replace(src: Any, dst: Any) -> None:
            if Path(dst).name == "active.json":
                raise Crash
            real(src, dst)

        service = self.env.app.state.platform.deployments
        status = json.loads(self.env.redis.values[self.env.config.node_status_key])
        body = DeployRequest(strategy_id=self.ema, environment="demo", risk=RISK)
        with (
            mock.patch.object(os, "replace", replace),
            mock.patch.object(Path, "unlink", lambda *_a, **_k: None),
            self.assertRaises(Crash),
        ):
            service.deploy(body, status)
        with no_rename("active.json"):
            again = deployments.DeploymentService(service.db, service.dir, engine="single")
        self.assertEqual([r["id"] for r in again.active()], [self.id])
        self.assertEqual(self.loaded()["deployment_id"], self.id)


class TestTheStagedManifestAtTheStart(unittest.TestCase):
    setUp = TestStopSingleEngine.setUp
    loaded = TestStopSingleEngine.loaded

    def test_only_one_whose_row_is_active_is_put_in_place(self) -> None:
        folder = self.env.config.deploy_dir
        target = manifest.manifest_path(folder)
        staged = folder / ".active.json.order"
        text = target.read_text()
        os.replace(target, staged)
        service = self.env.app.state.platform.deployments
        service.db.execute("UPDATE deployments SET state='stopped' WHERE id=?", (self.id,))
        service.engine_housekeeping()
        self.assertIsNone(manifest.read_manifest(folder))
        self.assertFalse(staged.exists())
        staged.write_text(text)
        service.db.execute("UPDATE deployments SET state='active' WHERE id=?", (self.id,))
        service.engine_housekeeping()
        self.assertEqual(self.loaded()["deployment_id"], self.id)


class TestTheOldActiveJson(TwoRunning):
    """Multi engine with a deployment still in the old `active.json`, which the node runs too."""

    def old(self) -> None:
        source = self.demo_dir / "active" / f"{self.a['id']}.json"
        os.replace(source, self.demo_dir / "active.json")
        self.assertEqual(read_ids(self.demo_dir), sorted([self.a["id"], self.b["id"]]))

    def test_stop(self) -> None:
        self.old()
        self.assertEqual(self.stop(self.a["id"]).status_code, 200)
        self.assertEqual(read_ids(self.demo_dir), [self.b["id"]])

    def test_clean_up(self) -> None:
        self.old()
        service = self.env.app.state.platform.deployments
        service.db.execute("UPDATE deployments SET state='stopped' WHERE id=?", (self.a["id"],))
        service.finalize_kills(None)
        self.assertEqual(read_ids(self.demo_dir), [self.b["id"]])

    def test_flatten(self) -> None:
        self.old()
        r = self.stop(self.a["id"], flatten=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            read_ids(self.demo_dir), sorted([r.json()["deployment"]["id"], self.b["id"]])
        )

    def test_another_strategy_in_the_old_file_stays(self) -> None:
        self.old()
        self.assertEqual(self.stop(self.b["id"]).status_code, 200)
        self.assertEqual(read_ids(self.demo_dir), [self.a["id"]])


class TestTheOldActiveJsonAndAKill(test_kill_switch.KillBase):
    def test_a_finished_kill(self) -> None:
        a = self.ok(BTC)
        folder = self.env.config.deploy_dir
        os.replace(folder / "active" / f"{a['id']}.json", folder / "active.json")
        self.publish(a)
        with no_audit(self.env):
            self.kill(a["id"])
        self.publish(a, kill=test_kill_switch.node_kill())
        self.assertEqual(self.listing()["active"], [])
        self.assertEqual(read_ids(folder), [])


def start_as_the_demo_node_does(db: Database, folder: Path) -> None:
    """The demo node's start: the default engine first (single), then the saved one (multi)."""
    service = deployments.DeploymentService(db, folder, engine="single")
    service.engine = "multi"
    service.engine_housekeeping()


class TestTheDoubleStartWithALeftOverActiveJson(TwoRunning):
    """An ended Y in `active/` replaces X, which a left-over `active.json` holds and whose row is active."""

    def ended(self, deployment_id: str, replaces: str, like: str) -> None:
        """Writes the manifest of an ended deployment that replaces `replaces`, and adds its row."""
        source = self.demo_dir / "active.json"
        if not source.exists():
            source = self.demo_dir / "active" / f"{like}.json"
        doc = json.loads(source.read_text())
        (self.demo_dir / "active" / f"{deployment_id}.json").write_text(
            json.dumps({**doc, "deployment_id": deployment_id, "replaces": replaces})
        )
        db = self.env.app.state.platform.db
        row = db.one("SELECT * FROM deployments WHERE id=?", (like,))
        row.update(id=deployment_id, state="stopped", manifest_sha256=deployment_id)
        row.update(created_at=row["created_at"] + 1)
        db.execute(
            f"INSERT INTO deployments ({','.join(row)}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
            tuple(row.values()),
        )

    def old(self) -> str:
        a = self.a["id"]
        os.replace(self.demo_dir / "active" / f"{a}.json", self.demo_dir / "active.json")
        return a

    def test_the_older_one_does_not_come_back(self) -> None:
        a = self.old()
        self.ended(ENDED, a, a)
        self.assertEqual(node_runs(self.demo_dir), sorted([ENDED, self.b["id"]]))
        start_as_the_demo_node_does(self.env.app.state.platform.db, self.demo_dir)
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])

    def test_nor_over_two_ended_ones(self) -> None:
        a = self.old()
        self.ended(ENDED, a, a)
        self.ended(ENDED_TOO, ENDED, a)
        start_as_the_demo_node_does(self.env.app.state.platform.db, self.demo_dir)
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])

    def test_nor_without_an_old_active_json(self) -> None:
        a = self.a["id"]
        self.ended(ENDED, a, a)
        start_as_the_demo_node_does(self.env.app.state.platform.db, self.demo_dir)
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])

    def test_the_single_engine_leaves_the_old_active_json(self) -> None:
        a = self.old()
        self.ended(ENDED, a, a)
        db = self.env.app.state.platform.db
        for _start in (1, 2):
            deployments.DeploymentService(db, self.demo_dir, engine="single").engine_housekeeping()
        self.assertTrue((self.demo_dir / "active.json").exists())

    def test_a_multi_start_alone(self) -> None:
        a = self.old()
        self.ended(ENDED, a, a)
        db = self.env.app.state.platform.db
        deployments.DeploymentService(db, self.demo_dir, engine="multi")
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])


@contextlib.contextmanager
def unreadable_active_json():
    """Reading the old `active.json` fails."""
    real = Path.read_text

    def read_text(path: Path, *args: Any, **kwargs: Any):
        if path.name == "active.json":
            raise OSError(5, "Input/output error")
        return real(path, *args, **kwargs)

    with mock.patch.object(Path, "read_text", read_text):
        yield


class TestAKillRequestAndAnOldActiveJsonThatCannotBeRead(TwoRunning):
    """The request of an ended row goes only when `active.json` was read and does not hold it."""

    def killed_and_ended(self) -> str:
        deployment_id = self.a["id"]
        manifest.write_kill_request(
            self.demo_dir,
            deployment_id,
            "00000000-0000-4000-8000-00000000000c",
            "2026-01-01T00:00:00Z",
        )
        self.env.app.state.platform.db.execute(
            "UPDATE deployments SET state='stopped' WHERE id=?", (deployment_id,)
        )
        (self.demo_dir / "active" / f"{deployment_id}.json").unlink()
        return deployment_id

    def ask(self, deployment_id: str) -> bool:
        """`GET .../kill`; True when the request file is still there."""
        r = self.c.get(f"/api/deployments/{deployment_id}/kill")
        self.assertEqual(r.status_code, 200, r.text)
        return manifest.read_kill_request(self.demo_dir, deployment_id) is not None

    def test_it_stays_while_the_file_cannot_be_read(self) -> None:
        deployment_id = self.killed_and_ended()
        (self.demo_dir / "active.json").write_text("{}")
        with unreadable_active_json():
            self.assertTrue(self.ask(deployment_id))
        self.assertFalse(self.ask(deployment_id))  # readable, and it does not hold it

    def test_it_stays_while_the_file_is_damaged(self) -> None:
        deployment_id = self.killed_and_ended()
        legacy = self.demo_dir / "active.json"
        for content in (b"{", b"", b"\xff\xfe"):
            with self.subTest(content):
                legacy.write_bytes(content)
                self.assertTrue(self.ask(deployment_id))
        legacy.write_text("{}")
        self.assertFalse(self.ask(deployment_id))

    def test_it_stays_while_the_file_holds_the_deployment(self) -> None:
        deployment_id = self.killed_and_ended()
        legacy = self.demo_dir / "active.json"
        legacy.write_text(json.dumps({"action": "deploy", "deployment_id": deployment_id}))
        self.assertTrue(self.ask(deployment_id))
        legacy.unlink()
        self.assertFalse(self.ask(deployment_id))  # no such file: it holds nothing


@contextlib.contextmanager
def no_request_removal():
    """A kill request file cannot be removed."""
    real = Path.unlink

    def unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.parent.name == "kill":
            raise OSError(5, "Input/output error")
        real(path, *args, **kwargs)

    with mock.patch.object(Path, "unlink", unlink):
        yield


class TestAKillRequestThatCannotBeRemoved(TwoRunning):
    """The Kill is answered as finished all the same; the request goes at a later look."""

    def look(self, deployment_id: str) -> None:
        r = self.c.get(f"/api/deployments/{deployment_id}/kill")
        self.assertEqual((r.status_code, r.json().get("state")), (200, "done"), r.text)

    def request(self, deployment_id: str) -> dict | None:
        return manifest.read_kill_request(self.demo_dir, deployment_id)

    def write_request(self, deployment_id: str) -> str:
        kill_id = "00000000-0000-4000-8000-00000000000c"
        manifest.write_kill_request(self.demo_dir, deployment_id, kill_id, "2026-01-01T00:00:00Z")
        return kill_id

    def done_by_the_node(self, deployment_id: str) -> None:
        kill = test_kill_switch.node_kill(kill_id=self.write_request(deployment_id))
        record = {"id": deployment_id, "deployment_id": deployment_id, "instrument_id": BTC}
        self.demo(deployments=[{**record, "state": "killed", "kill": kill}])

    def test_of_a_row_that_has_ended(self) -> None:
        deployment_id = self.a["id"]
        self.done_by_the_node(deployment_id)
        self.look(deployment_id)  # finished once, so the audit log has the report
        self.write_request(deployment_id)
        with no_request_removal():
            self.look(deployment_id)
            self.assertIsNotNone(self.request(deployment_id))
        self.look(deployment_id)
        self.assertIsNone(self.request(deployment_id))

    def test_when_the_kill_finishes(self) -> None:
        deployment_id = self.a["id"]
        self.done_by_the_node(deployment_id)
        with no_request_removal():
            self.look(deployment_id)
            row = self.c.get(f"/api/deployments/{deployment_id}").json()
            self.assertEqual(row["state"], "stopped")
            self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])
            self.assertIsNotNone(self.request(deployment_id))
            self.assertEqual(self.active(), [self.b["id"]])
        self.look(deployment_id)
        self.assertIsNone(self.request(deployment_id))


class TestStopWithAnOldActiveJsonThatCannotBeRead(TwoRunning):
    """
    A read fault on a left-over `active.json` never makes a Stop fail, and the answer claims no more
    than is known.
    """

    def legacy(self) -> Path:
        return self.demo_dir / "active.json"

    def only_old(self, deployment_id: str) -> None:
        """The strategy's only file is `active.json`."""
        os.replace(self.demo_dir / "active" / f"{deployment_id}.json", self.legacy())

    def replaced_one_left_in_the_old_file(self) -> str:
        """Resume of A, with A's manifest left in `active.json`; returns the new id."""
        document = (self.demo_dir / "active" / f"{self.a['id']}.json").read_text()
        r = self.c.post(f"/api/deployments/{self.a['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.legacy().write_text(document)
        return r.json()["deployment"]["id"]

    def stopped(self, r: Any) -> list[str]:
        """The answer of a Stop that worked; returns its warnings."""
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["stopped"])
        return r.json().get("engine_warnings") or []

    def after_a_start(self) -> list[str]:
        """What the node runs after the demo node's double start, the file readable again."""
        start_as_the_demo_node_does(self.env.app.state.platform.db, self.demo_dir)
        return node_runs(self.demo_dir)

    def test_a_strategy_that_replaced_another_can_be_stopped(self) -> None:
        new = self.replaced_one_left_in_the_old_file()
        with unreadable_active_json():
            warnings = self.stopped(self.stop(new))
            self.assertEqual(self.active(), [self.b["id"]])
        self.assertTrue(any("put it aside" in w for w in warnings), warnings)
        self.assertFalse(self.legacy().exists())
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])
        self.assertEqual(self.after_a_start(), [self.b["id"]])

    def test_a_plain_stop_says_what_was_done(self) -> None:
        self.legacy().write_text("{}")
        with unreadable_active_json():
            self.stopped(self.stop(self.a["id"]))
            self.assertEqual(self.active(), [self.b["id"]])
        self.assertEqual(self.files(self.demo_dir), [f"{self.b['id']}.json"])

    def test_a_strategy_that_only_the_old_file_holds(self) -> None:
        self.only_old(self.a["id"])
        with unreadable_active_json():
            self.stopped(self.stop(self.a["id"]))
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])
        self.assertEqual(self.after_a_start(), [self.b["id"]])

    def test_the_file_stays_while_another_strategy_may_be_in_it(self) -> None:
        self.only_old(self.b["id"])
        with unreadable_active_json():
            warnings = self.stopped(self.stop(self.a["id"]))
        self.assertTrue(any("may start it again" in w for w in warnings), warnings)
        self.assertTrue(self.legacy().exists())
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])

    def test_the_warning_stays_when_the_file_cannot_be_put_aside(self) -> None:
        self.legacy().write_text("{}")
        with unreadable_active_json(), no_rename("set_aside"):
            warnings = self.stopped(self.stop(self.a["id"]))
        self.assertTrue(any("may start it again" in w for w in warnings), warnings)
        self.assertTrue(self.legacy().exists())

    def test_stop_all(self) -> None:
        self.only_old(self.a["id"])
        with unreadable_active_json():
            r = self.c.post("/api/deployments/stop", json={"all": True}, headers=self.env.mh)
            self.assertEqual((r.status_code, r.json()["count"]), (200, 2), r.text)
            self.assertTrue(r.json()["engine_warnings"], r.text)
        self.assertEqual(self.after_a_start(), [])

    def test_a_strategy_without_a_row_that_only_the_old_file_holds(self) -> None:
        deployment_id = self.a["id"]
        self.only_old(deployment_id)
        self.env.app.state.platform.db.execute(
            "DELETE FROM deployments WHERE id=?", (deployment_id,)
        )
        record = {"id": deployment_id, "instrument_id": BTC, "state": "loaded"}
        self.demo(deployments=[record])
        with unreadable_active_json():
            self.stopped(self.stop(deployment_id))
        self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])

    def test_flatten_goes_through(self) -> None:
        self.legacy().write_text("{}")
        with unreadable_active_json():
            r = self.stop(self.a["id"], flatten=True)
            self.assertEqual((r.status_code, r.json().get("flattening")), (200, True), r.text)
            self.stopped(self.stop(r.json()["deployment"]["id"]))
        self.assertEqual(self.after_a_start(), [self.b["id"]])


class TestSingleStopWithAnActiveJsonThatCannotBeRead(unittest.TestCase):
    setUp = TestStopSingleEngine.setUp
    loaded = TestStopSingleEngine.loaded

    def post_stop(self, **body: Any):
        path = f"/api/deployments/{self.id}/stop"
        return self.c.post(path, json=body, headers=self.env.mh)

    def test_stop(self) -> None:
        with unreadable_active_json():
            r = self.post_stop()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.loaded()["action"], "stop")

    def test_stop_of_a_strategy_without_a_row(self) -> None:
        self.env.app.state.platform.db.execute("DELETE FROM deployments")
        self.env.publish_node_status(
            key_pairs=self.keys,
            deployment={"id": self.id, "instrument_id": BTC, "state": "loaded"},
        )
        with unreadable_active_json():
            r = self.post_stop()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.loaded()["action"], "stop")


class TestAKillThatFinishesBesideADamagedActiveJson(TwoRunning):
    """The request goes only when `active.json` was read and does not hold the deployment."""

    write_request = TestAKillRequestThatCannotBeRemoved.write_request
    done_by_the_node = TestAKillRequestThatCannotBeRemoved.done_by_the_node
    request = TestAKillRequestThatCannotBeRemoved.request
    look = TestAKillRequestThatCannotBeRemoved.look

    def test_the_request_stays(self) -> None:
        deployment_id = self.a["id"]
        legacy = self.demo_dir / "active.json"
        legacy.write_bytes(b"{")
        self.done_by_the_node(deployment_id)
        self.look(deployment_id)
        row = self.c.get(f"/api/deployments/{deployment_id}").json()
        self.assertEqual(row["state"], "stopped")
        self.assertIsNotNone(self.request(deployment_id))
        legacy.write_text("{}")
        self.look(deployment_id)
        self.assertIsNone(self.request(deployment_id))

    def test_also_at_the_stop_after_an_incomplete_kill(self) -> None:
        deployment_id = self.a["id"]
        legacy = self.demo_dir / "active.json"
        legacy.write_bytes(b"{")
        self.write_request(deployment_id)
        self.assertEqual(self.stop(deployment_id).status_code, 200)
        self.assertIsNotNone(self.request(deployment_id))
        legacy.write_text("{}")
        self.active()
        self.assertIsNone(self.request(deployment_id))


class TestAKillRequestWithoutARow(TwoRunning):
    """An older database is back: the request stays as long as the node can run the strategy."""

    write_request = TestAKillRequestThatCannotBeRemoved.write_request
    request = TestAKillRequestThatCannotBeRemoved.request

    def setUp(self) -> None:
        super().setUp()
        self.lost = self.a["id"]
        self.file = self.demo_dir / "active" / f"{self.lost}.json"
        self.env.app.state.platform.db.execute("DELETE FROM deployments WHERE id=?", (self.lost,))
        self.write_request(self.lost)

    def report(self, state: str) -> list:
        self.demo(deployments=[{"id": self.lost, "instrument_id": BTC, "state": state}])
        return self.c.get("/api/deployments").json().get("unlisted", [])

    def test_it_stays_while_the_file_is_there(self) -> None:
        for _look in (1, 2):
            self.active()
            self.assertIsNotNone(self.request(self.lost))
        self.file.unlink()
        self.active()
        self.assertIsNone(self.request(self.lost))

    def test_it_stays_while_the_old_file_holds_or_may_hold_it(self) -> None:
        legacy = self.demo_dir / "active.json"
        os.replace(self.file, legacy)
        self.active()
        self.assertIsNotNone(self.request(self.lost))
        with unreadable_active_json():
            self.active()
            self.assertIsNotNone(self.request(self.lost))
        legacy.write_bytes(b"{")
        self.active()
        self.assertIsNotNone(self.request(self.lost))
        legacy.unlink()
        self.active()
        self.assertIsNone(self.request(self.lost))

    def test_the_killed_one_is_named_and_its_stop_clears_everything(self) -> None:
        named = self.report("killed")
        self.assertEqual([u["id"] for u in named], [self.lost])
        r = self.stop(self.lost)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(self.file.exists())
        self.assertIsNone(self.request(self.lost))
        self.demo()
        self.assertEqual(self.post(BTC, "demo").status_code, 200)

    def test_a_killed_one_without_its_request_is_not_named(self) -> None:
        (self.demo_dir / "kill" / f"{self.lost}.json").unlink()
        self.assertEqual(self.report("killed"), [])

    def test_a_new_strategy_is_not_blocked(self) -> None:
        self.assertEqual(self.post("SOLUSDT-LINEAR.BYBIT", "demo").status_code, 200)
        self.assertIsNotNone(self.request(self.lost))

    def test_a_request_that_cannot_be_removed_does_not_break_the_list(self) -> None:
        self.file.unlink()
        with no_request_removal():
            r = self.c.get("/api/deployments")
            self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNotNone(self.request(self.lost))
        self.active()
        self.assertIsNone(self.request(self.lost))


@contextlib.contextmanager
def unreadable_inside_the_removal():
    """`active.json` cannot be read inside `_remove_one` only: a short fault."""
    real = deployments.DeploymentService._remove_one

    def remove_one(service: Any, *args: Any, **kwargs: Any) -> bool:
        with unreadable_active_json():
            return real(service, *args, **kwargs)

    with mock.patch.object(deployments.DeploymentService, "_remove_one", remove_one):
        yield


class TestAShortReadFaultDuringAStop(TwoRunning):
    """The Stop never says "stopped" while the file still holds the strategy."""

    def only_old(self, deployment_id: str) -> None:
        os.replace(
            self.demo_dir / "active" / f"{deployment_id}.json", self.demo_dir / "active.json"
        )

    def assert_removed_or_warned(self, r: Any) -> None:
        self.assertEqual(r.status_code, 200, r.text)
        if (self.demo_dir / "active.json").exists():
            self.assertTrue(r.json().get("engine_warnings"), r.text)
        else:
            self.assertEqual(node_runs(self.demo_dir), [self.b["id"]])

    def test_a_strategy_without_a_row(self) -> None:
        deployment_id = self.a["id"]
        self.only_old(deployment_id)
        db = self.env.app.state.platform.db
        db.execute("DELETE FROM deployments WHERE id=?", (deployment_id,))
        self.demo(deployments=[{"id": deployment_id, "instrument_id": BTC, "state": "loaded"}])
        with unreadable_inside_the_removal():
            r = self.stop(deployment_id)
        self.assert_removed_or_warned(r)

    def test_a_row_that_cannot_be_written(self) -> None:
        self.only_old(self.a["id"])
        with unreadable_inside_the_removal(), no_row(self.env):
            r = self.stop(self.a["id"])
        self.assert_removed_or_warned(r)


class TestWhatGuardsTheOldFile(TwoRunning):
    def only_old(self, deployment_id: str) -> None:
        os.replace(
            self.demo_dir / "active" / f"{deployment_id}.json", self.demo_dir / "active.json"
        )

    def test_stop_all_does_not_contradict_itself(self) -> None:
        self.only_old(self.a["id"])  # the other one is stopped first and cannot put the file aside
        with unreadable_active_json():
            r = self.c.post("/api/deployments/stop", json={"all": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        warnings = " ".join(r.json()["engine_warnings"])
        self.assertIn("put it aside", warnings)
        self.assertNotIn("may start it again", warnings)

    def test_a_strategy_without_a_row_that_the_node_reports_keeps_the_file(self) -> None:
        other = self.b["id"]
        self.only_old(other)
        self.env.app.state.platform.db.execute("DELETE FROM deployments WHERE id=?", (other,))
        self.demo(deployments=[{"id": other, "instrument_id": ETH, "state": "loaded"}])
        with unreadable_active_json():
            r = self.stop(self.a["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("may start it again", " ".join(r.json()["engine_warnings"]))
        self.assertTrue((self.demo_dir / "active.json").exists())

    def test_an_automatic_removal_stops_at_a_read_fault(self) -> None:
        older = self.a["id"]
        r = self.c.post(f"/api/deployments/{self.b['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        newer = "00000000-0000-4000-8000-0000000000e1"
        document = json.loads((self.demo_dir / "active" / f"{older}.json").read_text())
        (self.demo_dir / "active" / f"{newer}.json").write_text(
            json.dumps({**document, "deployment_id": newer, "replaces": older})
        )
        db = self.env.app.state.platform.db
        row = db.one("SELECT * FROM deployments WHERE id=?", (older,))
        row.update(id=newer, state="stopped", manifest_sha256=newer)
        db.execute(
            f"INSERT INTO deployments ({','.join(row)}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
            tuple(row.values()),
        )
        (self.demo_dir / "active.json").write_text("{}")
        with unreadable_active_json():
            self.env.app.state.platform.deployments.finalize_kills(None)
        self.assertIn(f"{newer}.json", self.files(self.demo_dir))


class TestSwitchOnAFullDisk(test_engine_switch.SwitchBase):
    engine = "single"

    def test_stop_after_a_switch_whose_migration_failed(self) -> None:
        dep = self.ok(BTC)
        self.status()
        with no_file("/active/"):
            self.assertEqual(self.switch("multi").status_code, 200)
        folder = self.env.config.deploy_dir
        self.assertEqual(read_ids(folder), [dep["id"]])
        self.status(engine="multi")
        r = self.c.post(f"/api/deployments/{dep['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(read_ids(folder), [])

    def test_the_start_cleans_up_with_the_engine_of_the_settings(self) -> None:
        dep = self.ok(BTC)
        self.status()
        with no_file("/active/"):
            self.switch("multi")
        service = self.env.app.state.platform.deployments
        service.db.execute("UPDATE deployments SET state='stopped' WHERE id=?", (dep["id"],))
        with no_file("/active/"):
            service.engine_housekeeping()
        self.assertEqual(read_ids(self.env.config.deploy_dir), [])


class TestWithoutARow(TwoRunning):
    """Manifests without a row: a cut-off Flatten, or a restored database."""

    def stray(self, source: str, *, flatten: bool) -> str:
        new = f"00000000-0000-4000-8000-{int(flatten):012d}"
        folder = self.demo_dir / "active"
        doc = json.loads((folder / f"{source}.json").read_text())
        doc.update(deployment_id=new, state_id=new, flatten_only=flatten)
        manifest.write_deployment(self.demo_dir, doc)
        return new

    def test_a_stop_removes_a_flatten_only_leftover_of_the_same_coin_only(self) -> None:
        flat, full = self.stray(self.a["id"], flatten=True), self.stray(self.a["id"], flatten=False)
        self.assertEqual(self.stop(self.b["id"]).status_code, 200)
        self.assertIn(flat, read_ids(self.demo_dir))  # another coin
        self.assertEqual(self.stop(self.a["id"]).status_code, 200)
        self.assertEqual(read_ids(self.demo_dir), [full])  # never removed silently

    def report(self, deployment_id: str, state: str = "loaded") -> None:
        record = {"id": deployment_id, "instrument_id": BTC, "state": state}
        self.demo(deployments=[record])

    def test_the_page_names_it_and_its_stop_removes_exactly_this_one(self) -> None:
        full = self.stray(self.a["id"], flatten=False)
        self.report(full)
        listing = self.c.get("/api/deployments").json()
        self.assertEqual(
            listing["unlisted"], [{"id": full, "instrument_ids": [BTC], "node": "demo"}]
        )
        r = self.c.post(f"/api/deployments/{full}/stop", json={"node": "demo"}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assert_nothing_happened()

    def test_on_the_mainnet_node(self) -> None:
        full = self.stray(self.a["id"], flatten=False)
        target = self.main_dir / "active"
        target.mkdir(parents=True, exist_ok=True)
        os.replace(self.demo_dir / "active" / f"{full}.json", target / f"{full}.json")
        self.up(deployments=[{"id": full, "instrument_id": BTC, "state": "loaded"}])
        self.assertEqual(self.c.get("/api/deployments").json()["unlisted"][0]["node"], "mainnet")
        r = self.c.post(
            f"/api/deployments/{full}/stop", json={"node": "mainnet"}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.files(self.main_dir), [])

    def test_only_what_runs_and_has_no_row_is_named(self) -> None:
        full = self.stray(self.a["id"], flatten=False)
        for deployment_id, state in ((self.a["id"], "loaded"), (full, "error")):
            self.report(deployment_id, state)
            self.assertNotIn("unlisted", self.c.get("/api/deployments").json())

    def test_the_stop_of_the_line_warns_about_open_positions(self) -> None:
        full = self.stray(self.a["id"], flatten=False)
        r = self.stop(full)
        self.assertTrue(r.json()["warning"].endswith("UNPROTECTED. Close it on Bybit."), r.text)

    def test_an_unknown_id_is_still_not_found(self) -> None:
        r = self.stop("00000000-0000-4000-8000-0000000000ff")
        self.assertEqual(r.status_code, 404, r.text)


class TestWithoutARowSingle(unittest.TestCase):
    setUp = TestStopSingleEngine.setUp
    loaded = TestStopSingleEngine.loaded

    def test_the_page_names_it_and_its_stop_stops_it(self) -> None:
        self.env.app.state.platform.db.execute("DELETE FROM deployments")
        self.env.publish_node_status(
            key_pairs=self.keys,
            deployment={"id": self.id, "instrument_id": BTC, "state": "loaded"},
        )
        listing = self.c.get("/api/deployments").json()
        self.assertEqual(
            listing["unlisted"], [{"id": self.id, "instrument_ids": [BTC], "node": "demo"}]
        )
        r = self.c.post(f"/api/deployments/{self.id}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.loaded()["action"], "stop")

    def post_stop(self, deployment_id: str):
        return self.c.post(f"/api/deployments/{deployment_id}/stop", json={}, headers=self.env.mh)

    def test_the_stop_of_an_old_line_does_not_stop_a_later_deploy(self) -> None:
        old = self.id
        self.env.app.state.platform.db.execute("DELETE FROM deployments")
        r = test_api.TestDeploymentHardening.deploy(self)
        new = r.json()["deployment"]["id"]
        r = self.post_stop(old)
        self.assertEqual((r.status_code, r.json()["error"]), (404, "not_active"), r.text)
        self.assertEqual(self.loaded()["deployment_id"], new)

    def test_a_file_in_active_without_a_row_is_removed_alone(self) -> None:
        other = "00000000-0000-4000-8000-000000000000"
        doc = {**self.loaded(), "deployment_id": other, "state_id": other}
        manifest.write_deployment(self.env.config.deploy_dir, doc)
        self.assertEqual(self.post_stop(other).status_code, 200)
        self.assertEqual(manifest.list_deployment_files(self.env.config.deploy_dir), [])
        self.assertEqual(self.loaded()["deployment_id"], self.id)


@unittest.skipUnless(os.environ.get("ZEVS_FULL_DISK_DIR"), "needs a small tmpfs of its own")
class TestReallyFullDisk(unittest.TestCase):
    """Every folder of the API on one small file system that is filled to the last byte."""

    def setUp(self) -> None:
        self.folder = Path(os.environ["ZEVS_FULL_DISK_DIR"])
        patcher = mock.patch.object(tempfile, "tempdir", str(self.folder))
        patcher.start()
        self.addCleanup(patcher.stop)

    def fill(self) -> None:
        filler = self.folder / "filler"
        self.addCleanup(filler.unlink, missing_ok=True)
        handle = os.open(filler, os.O_WRONLY | os.O_CREAT, 0o600)
        for size in (1 << 20, 4096, 512, 1):
            with contextlib.suppress(OSError):
                while os.write(handle, b"x" * size) == size:
                    pass
        os.close(handle)
        with self.assertRaises(OSError):
            (self.folder / "probe").write_bytes(b"x" * 100)
        (self.folder / "probe").unlink(missing_ok=True)

    def running(self) -> Any:
        case = TwoRunning()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def test_with_little_room_the_node_runs_nothing_that_is_not_shown(self) -> None:
        for free in (0, 4, 16, 48, 64):
            for order in ("deploy", "resume", "stop", "flatten"):
                with self.subTest(free=free, order=order):
                    case = self.running()
                    self.fill()
                    filler = self.folder / "filler"
                    os.truncate(filler, max(0, filler.stat().st_size - free * 1024))
                    r = None
                    try:
                        if order == "deploy":
                            r = case.post("SOLUSDT-LINEAR.BYBIT", "demo")
                        elif order == "resume":
                            r = case.c.post(
                                f"/api/deployments/{case.a['id']}/resume",
                                json={},
                                headers=case.env.mh,
                            )
                        else:
                            r = case.stop(case.a["id"], flatten=order == "flatten")
                    except (OSError, sqlite3.Error):
                        pass  # an answer 500: what runs is what counts first
                    finally:
                        filler.unlink()
                    root = Path(case.env.tmp.name)
                    self.assertEqual(unseen(root, "multi", newer_wins=True), [])
                    self.assertIsNotNone(r, "no answer")
                    self.assertIn(r.status_code, (200, 503), r.text)
                    case.doCleanups()

    def test_a_stop_works_after_a_flatten_that_was_refused(self) -> None:
        case = self.running()
        self.fill()
        r = case.stop(case.a["id"], flatten=True)
        self.assertEqual((r.status_code, r.json()["message"]), (503, FLATTEN_SENTENCE), r.text)
        self.assertEqual(case.stop(case.a["id"]).status_code, 200)
        self.assertEqual(case.files(case.demo_dir), [f"{case.b['id']}.json"])

    def test_stop_and_stop_all_work(self) -> None:
        for everything in (False, True):
            with self.subTest(all=everything):
                case = self.running()
                self.fill()
                if everything:
                    r = case.c.post(
                        "/api/deployments/stop", json={"all": True}, headers=case.env.mh
                    )
                    left = []
                else:
                    r = case.stop(case.a["id"])
                    left = [f"{case.b['id']}.json"]
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(case.files(case.demo_dir), left)
                (self.folder / "filler").unlink()
                self.assertEqual(len(case.active()), len(left))


class TestReset(unittest.TestCase):
    def test_reset_says_only_what_is_true_about_the_old_file(self) -> None:
        env = Env()
        self.addCleanup(env.close)
        env.client.get("/api/auth/state")  # there is a file
        folder = env.config.data_dir
        before = (folder / sign_in.FILE).read_bytes()
        with (
            mock.patch.object(sign_in, "atomic_write_private", side_effect=full_fs()),
            contextlib.redirect_stderr(io.StringIO()) as said,
            self.assertRaises(OSError),
        ):
            sign_in.reset(folder)
        self.assertEqual(said.getvalue(), "The old file could not be copied.\n")
        self.assertEqual((folder / sign_in.FILE).read_bytes(), before)


class TestTransaction(unittest.TestCase):
    def test_a_commit_that_fails_leaves_no_transaction_open(self) -> None:
        env = Env()
        self.addCleanup(env.close)
        db = env.app.state.platform.db
        real = db._conn  # noqa: SLF001

        class Full:
            def __getattr__(self, name: str) -> Any:
                return getattr(real, name)

            def execute(self, sql: str, *args: Any) -> Any:
                if sql == "COMMIT":
                    raise full_db()
                return real.execute(sql, *args)

        db._conn = Full()  # noqa: SLF001
        try:
            with self.assertRaises(sqlite3.OperationalError), db.transaction():
                db.kv_set("a", 1)
        finally:
            db._conn = real  # noqa: SLF001
        self.assertFalse(real.in_transaction)
        self.assertIsNone(db.kv_get("a"))


if __name__ == "__main__":
    unittest.main()
