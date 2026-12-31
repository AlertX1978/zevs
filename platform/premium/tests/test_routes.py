"""
`/api/premium/*` against the real free API (its own login, CSRF, Origin and deployments) and the real
agent with the invented shop. Runs where the API's libraries are, that is in the free API image.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from zevs_premium import agent as agent_module
from zevs_premium import keys, launcher

from tests import contract, packages
from tests.fakeshop import Shop

PLATFORM = Path(__file__).resolve().parents[2]
CODE = "CONN-01ABC-DEFGH-JKMNP-QRSTV"
BTC = "BTCUSDT-LINEAR.BYBIT"
POSTS = {
    "connect": {},
    "connect/finish": {"code": CODE, "state": None},
    "connect/cancel": {},
    "check": {},
    "restart": {},
    "disconnect": {},
    "remove": {},
}

try:
    import fastapi  # noqa: F401

    import platform_worker  # noqa: F401
except ImportError:
    main = None
else:
    # the API of this worktree, not the one baked into the image
    _link = tempfile.mkdtemp()
    os.symlink(PLATFORM / "api", Path(_link) / "platform_api")
    sys.path.insert(0, _link)
    os.environ["GOLDEN_DIR"] = str(PLATFORM / "golden")
    from platform_api import main, manifest, premium_routes
    from platform_api.tests import helpers
    from platform_api.tests.test_api import golden_graph


class Probe:
    def api(self):
        return {"package": "free", "up_seconds": 9999}

    def web(self):
        return "free"

    def lab(self):
        return True

    def tools(self):
        return True


@unittest.skipIf(main is None, "needs the libraries of the free API image")
class Routes(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.premium, self.inbox = root / "premium", root / "inbox"
        (self.premium / "run").mkdir(parents=True)
        self.inbox.mkdir()
        self.agent_dir = root / "agent"
        self.shop = Shop()
        self.shop.now = int(time.time())
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

        # `main.build` registers the routes itself and reads these two names then
        self.node_hangs = False
        read_status = main._read_node_status

        async def read_node_status(*args, **kw):
            if self.node_hangs:
                await asyncio.sleep(8)
            return await read_status(*args, **kw)

        with (
            mock.patch.object(main, "_read_node_status", read_node_status),
            mock.patch.object(premium_routes, "PREMIUM", self.premium),
            mock.patch.object(premium_routes, "INBOX", self.inbox),
        ):
            # the second node, for real money, only where a test asks about it
            mainnet = self._testMethodName.endswith("_without_a_row")
            self.env = helpers.logged_in_env(engine="multi", mainnet=mainnet)
        self.addCleanup(self.env.close)
        self.client = self.env.client

    def start_agent(self) -> None:
        self.agent = agent_module.Agent(
            agent_dir=self.agent_dir,
            premium=self.premium,
            inbox=self.inbox,
            free_version="1.1.0",
            env={
                keys.TEST_SHOP_URL: "http://shop.test",
                keys.TEST_RELEASE_KEY: base64.b64encode(contract.public("release")).decode(),
            },
            probe=Probe(),
            transport=self.shop.transport,
            background=False,
        )
        self.agent.tick()

        def loop() -> None:
            while not self.stop.wait(0.05):
                self.agent.tick()

        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 10)
        self.addCleanup(self.stop.set)

    def post(self, name: str, body: dict | None = None, headers: dict | None = None):
        return self.client.post(
            f"/api/premium/{name}",
            json=POSTS[name] if body is None else body,
            headers=self.env.mh if headers is None else headers,
        )

    def status(self) -> dict:
        reply = self.client.get("/api/premium/status")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def connect(self) -> str:
        url = self.post("connect").json()["url"]
        data = base64.urlsafe_b64decode(url.rsplit("/", 1)[1] + "==")
        state = base64.urlsafe_b64encode(data[36:52]).decode().rstrip("=")
        self.shop.codes.add(CODE)
        reply = self.post("connect/finish", {"code": CODE, "state": state})
        self.assertEqual(reply.status_code, 200, reply.text)
        return state

    def ready(self) -> str:
        files = {"api/platform_api/__init__.py": b"# invented\n", "web/files.sha256": b"x\n"}
        self.shop.release = packages.make(files, "1.1.0.1")
        self.start_agent()
        self.connect()
        self.assertEqual(self.status()["package"]["state"], "ready")
        return packages.sha(self.shop.release[0])[:16]

    def deploy(self) -> str:
        sid = self.client.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.env.publish_node_status(
            key_pairs={"demo": True, "testnet": True, "mainnet": True}, mainnet_confirm_set=True
        )
        reply = self.client.post(
            "/api/deployments",
            json={
                "strategy_id": sid,
                "instrument_id": BTC,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=self.env.mh,
        )
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()["deployment"]["id"]

    def commands(self) -> list[Path]:
        return list(self.inbox.glob("cmd-*.json"))

    # ---------------------------------------------------------------------------------------------

    def test_every_endpoint_needs_the_session_and_posts_need_origin_and_csrf(self) -> None:
        no_csrf = {"Origin": "http://localhost"}
        other = self.env.mh | {"Origin": "http://evil.example"}
        for name in POSTS:
            for headers in (no_csrf, other):
                self.assertEqual(self.post(name, headers=headers).status_code, 403, name)
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/premium/status").status_code, 401)
        for name in POSTS:
            self.assertEqual(self.post(name).status_code, 401, name)
        self.assertEqual(self.commands(), [])

    def test_a_silent_agent(self) -> None:
        status = self.status()
        self.assertEqual((status["agent"], status["package"]["state"]), ("silent", "none"))
        folder = "0123456789abcdef"
        package = self.premium / "packages" / folder
        package.mkdir(parents=True)
        (package / "PACKAGE.json").write_text(json.dumps({"version": "1.1.0.7"}))
        note = {"folder": folder, "number": 2, "reason": "start_api", "lasting": True}
        (self.inbox / launcher.NOTE).write_text(json.dumps(note))
        old = {"agent": "ok", "updated_at": time.time() - 61, "package": {"state": "active"}}
        (self.premium / "run" / "status.json").write_text(json.dumps(old))
        status = self.status()
        self.assertEqual(status["agent"], "silent")
        self.assertEqual(status["package"]["state"], "rolled_back")
        self.assertEqual(status["package"]["version"], "1.1.0.7")
        # the page reads the same fields as from a live agent
        self.assertIs(status["connection"]["trying_again"], False)
        self.assertIs(status["package"]["repairing"], False)
        for name in POSTS:
            reply = self.post(name)
            self.assertEqual(
                (reply.status_code, reply.json()["error"]), (503, "agent_silent"), name
            )
        self.assertEqual(self.commands(), [], "nothing is left for a later day")

    def test_an_agent_that_does_not_answer(self) -> None:
        status = {"agent": "ok", "updated_at": time.time(), "package": {"state": "ready"}}
        (self.premium / "run" / "status.json").write_text(json.dumps(status))
        with mock.patch.object(premium_routes, "ANSWER_WAIT", 0.3):
            reply = self.post("check")
        self.assertEqual((reply.status_code, reply.json()["error"]), (503, "agent_busy"))
        self.assertEqual(self.commands(), [], "withdrawn: it is never carried out")

    def test_a_command_that_the_agent_has_taken_is_waited_for(self) -> None:
        status = {"agent": "ok", "updated_at": time.time(), "package": {"state": "ready"}}
        path = self.premium / "run" / "status.json"
        path.write_text(json.dumps(status))

        def take(answer: bool) -> None:
            end = time.monotonic() + 5
            while not (found := self.commands()) and time.monotonic() < end:
                time.sleep(0.02)
            ident = found[0].stem.removeprefix("cmd-")
            found[0].unlink()
            if answer:
                time.sleep(2.5)  # longer than the first wait
                new = path.with_suffix(".new")
                new.write_text(json.dumps(status | {"request": ident}))
                os.replace(new, path)

        for answer, wanted in ((True, 200), (False, 503)):
            thread = threading.Thread(target=take, args=(answer,))
            thread.start()
            with (
                # wide enough for a busy computer: the command is taken well within the first wait
                mock.patch.object(premium_routes, "ANSWER_WAIT", 1.5),
                mock.patch.object(premium_routes, "ANSWER_WAIT_TAKEN", 4.0),
            ):
                reply = self.post("check")
            thread.join(10)
            self.assertEqual(reply.status_code, wanted, reply.text)
        self.assertEqual(reply.json()["error"], "agent_slow", "it lives: no restart is advised")

        def take_and_die() -> None:
            take(False)
            path.write_text(json.dumps(status | {"updated_at": time.time() - 61}))

        path.write_text(json.dumps(status | {"updated_at": time.time()}))
        thread = threading.Thread(target=take_and_die)
        thread.start()
        with (
            mock.patch.object(premium_routes, "ANSWER_WAIT", 1.5),
            mock.patch.object(premium_routes, "ANSWER_WAIT_TAKEN", 4.0),
        ):
            reply = self.post("check")
        thread.join(10)
        self.assertEqual((reply.status_code, reply.json()["error"]), (503, "agent_silent"))

    def answer_one_command(self, status: dict, **said) -> tuple[threading.Thread, list]:
        """A stand-in agent: takes the next command and answers it with `said`."""
        path = self.premium / "run" / "status.json"
        path.write_text(json.dumps(status))
        sent: list[dict] = []

        def agent() -> None:
            end = time.monotonic() + 5
            while not (found := self.commands()) and time.monotonic() < end:
                time.sleep(0.02)
            sent.append(json.loads(found[0].read_text()))
            found[0].unlink()
            ident = sent[0]["id"]
            answer = {key: ident if value is True else value for key, value in said.items()}
            new = path.with_suffix(".new")
            new.write_text(json.dumps(status | {"request": ident} | answer))
            os.replace(new, path)

        thread = threading.Thread(target=agent)
        thread.start()
        return thread, sent

    def test_a_click_for_a_state_that_is_gone_is_answered_so(self) -> None:
        status = {"agent": "ok", "updated_at": time.time(), "package": {"state": "ready"}}
        (self.premium / "run" / "status.json").write_text(json.dumps(status))
        reply = self.post("restart", {"state": "rolled_back"})
        self.assertEqual((reply.status_code, reply.json()["error"]), (409, "state_changed"))
        self.assertEqual(self.commands(), [], "nothing was asked of the agent")
        # the agent finds another state than the API has read
        thread, sent = self.answer_one_command(status, ignored=True)
        reply = self.post("restart", {"state": "ready"})
        thread.join(10)
        self.assertEqual((reply.status_code, reply.json()["error"]), (409, "state_changed"))
        self.assertEqual(sent[0]["seen"], "ready")
        self.assertNotIn("ignored", self.status())

    def test_try_again_on_a_damaged_package_restarts_nothing(self) -> None:
        status = {
            "agent": "ok",
            "updated_at": time.time(),
            "package": {"state": "rolled_back", "repairing": True},
        }
        thread, sent = self.answer_one_command(status)
        reply = self.post("restart")
        thread.join(10)
        self.assertEqual((reply.status_code, reply.json()["error"]), (409, "fetching_first"))
        self.assertEqual((sent[0]["command"], sent[0]["fetch_only"]), ("try_again", True))

    def test_nginx_waits_longer_than_the_longest_command(self) -> None:
        conf = (PLATFORM / "web" / "nginx" / "default.conf").read_text(encoding="utf-8")
        block = conf[conf.index("location /api/ {") :]
        found = re.search(r"proxy_read_timeout (\d+)s;", block[: block.index("}")])
        self.assertIsNotNone(found, "the /api/ location names its time limit")
        longest = (
            2 * premium_routes.NODE_WAIT
            + premium_routes.ANSWER_WAIT
            + premium_routes.ANSWER_WAIT_TAKEN
        )
        self.assertGreaterEqual(int(found.group(1)), longest + 5)

    def test_a_node_status_that_never_comes_is_busy_after_a_kill_request(self) -> None:
        self.ready()
        deployment = self.deploy()
        deploy_dir = self.env.config.deploy_dir
        manifest.write_kill_request(deploy_dir, deployment, "kill-0001", "2026-01-01T00:00:00Z", "")
        self.node_hangs = True
        start = time.monotonic()
        reply = self.post("restart", {"strategies_seen": True})
        self.assertLess(time.monotonic() - start, 6)
        self.assertEqual((reply.status_code, reply.json()["error"]), (409, "busy"))

    def test_connecting(self) -> None:
        self.start_agent()
        reply = self.post("connect")
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(sorted(reply.json()), ["check", "expires_at", "url"])
        self.assertTrue(reply.json()["url"].startswith("http://shop.test/connect/"))
        link = base64.urlsafe_b64decode(reply.json()["url"].rsplit("/", 1)[1] + "==")
        self.assertEqual(link[1], 2, "the way back is the host of this request: localhost")
        sent = len(self.shop.requests)
        refused = self.post("connect/finish", {"code": CODE, "state": "A" * 22})
        self.assertEqual((refused.status_code, refused.json()["error"]), (409, "state_unknown"))
        self.assertEqual((len(self.shop.requests), self.commands()), (sent, []))
        state = self.connect()
        status = self.status()
        self.assertEqual(status["connection"]["state"], "connected")
        text = json.dumps(status)
        for secret in (CODE, state, "state_sha256", '"request"', "updated_at"):
            self.assertNotIn(secret, text)
        again = self.post("connect/finish", {"code": CODE, "state": state})
        self.assertEqual(again.status_code, 409, "a state is good once")
        self.assertEqual(self.post("disconnect").status_code, 200)
        self.assertNotEqual(self.status()["connection"]["state"], "connected")

    def test_restart_asks_before_it_stops_running_strategies(self) -> None:
        folder = self.ready()
        self.deploy()
        for name in ("restart", "remove"):
            reply = self.post(name)
            self.assertEqual(reply.status_code, 409, reply.text)
            self.assertEqual(reply.json()["error"], "strategies_running")
            self.assertEqual([r["real_money"] for r in reply.json()["running"]], [False])
            self.assertTrue(reply.json()["running"][0]["name"])
        self.assertEqual(launcher.read_current(self.premium)[0], "free")
        self.assertEqual(self.status()["running"], reply.json()["running"])
        # "seen" without the names is no answer while something runs
        for name in ("restart", "remove"):
            reply = self.post(name, {"strategies_seen": True})
            self.assertEqual(
                (reply.status_code, reply.json()["error"]), (409, "strategies_running")
            )
        # a question that did not name this deployment is asked again
        for name in ("restart", "remove"):
            reply = self.post(name, {"strategies_seen": True, "seen_ids": ["another"]})
            self.assertEqual(
                (reply.status_code, reply.json()["error"]), (409, "strategies_running")
            )
        self.assertEqual(launcher.read_current(self.premium)[0], "free")
        named = [r["id"] for r in reply.json()["running"]]
        reply = self.post("restart", {"strategies_seen": True, "seen_ids": named})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(launcher.read_current(self.premium)[0], folder)

    def test_the_question_names_a_strategy_that_runs_without_a_row(self) -> None:
        self.ready()
        deployment = self.deploy()
        self.env.app.state.platform.db.execute("DELETE FROM deployments")
        record = {"id": deployment, "instrument_id": BTC, "state": "loaded"}
        self.env.publish_node_status(engine="multi", deployments=[record])
        reply = self.post("restart")
        self.assertEqual(reply.status_code, 409, reply.text)
        (named,) = reply.json()["running"]
        self.assertEqual((named["id"], named["real_money"]), (deployment, False))
        self.assertIn("EMA", named["name"])
        self.assertEqual(self.status()["running"], [named])
        # without its file no name is known: it says so, with the coin
        for path in self.env.app.state.platform.deployments.dir.glob(f"active/{deployment}*"):
            path.unlink()
        reply = self.post("remove")
        self.assertEqual(reply.status_code, 409, reply.text)
        self.assertEqual(
            [r["name"] for r in reply.json()["running"]],
            ["a strategy without a name on BTCUSDT"],
        )
        # on the node for real money a strategy that nothing is known about counts as real money
        self.env.publish_node_status(engine="multi", deployments=[])
        self.env.publish_mainnet_status(environment="mainnet", deployments=[record])
        self.assertEqual([r["real_money"] for r in self.status()["running"]], [True])
        reply = self.post("restart", {"strategies_seen": True, "seen_ids": [deployment]})
        self.assertEqual(reply.status_code, 200, reply.text)

    def test_a_running_strategy_says_whether_it_uses_a_trained_model(self) -> None:
        self.ready()
        self.deploy()
        self.assertEqual([r["trained_model"] for r in self.status()["running"]], [False])
        block = {"type": "kronos_forecast", "params": {"model": "fork:0123456789abcdef"}}
        with (
            mock.patch.object(
                main.DeploymentService,
                "active",
                lambda service: [
                    {
                        "id": "d1",
                        "label": "Trained",
                        "environment": "demo",
                        "places_orders": True,
                        "dry_run": False,
                        "strategy_id": "s",
                        "strategy_version": 1,
                    }
                ],
            ),
            mock.patch.object(
                type(self.env.client.app.state.platform.deployments.db),
                "get_version",
                lambda *_: {"graph_json": json.dumps({"nodes": [block]})},
            ),
        ):
            self.assertTrue(all(r["trained_model"] for r in self.status()["running"]))
            self.assertTrue(self.status()["running"])
            # a graph that cannot be read, or one with odd entries, is no trained model and no error
            for graph in (
                "not json",
                "[]",
                json.dumps({"nodes": ["text", {"type": "kronos_forecast"}]}),
            ):
                with mock.patch.object(
                    type(self.env.client.app.state.platform.deployments.db),
                    "get_version",
                    lambda *_, graph=graph: {"graph_json": graph},
                ):
                    self.assertEqual(
                        [r["trained_model"] for r in self.status()["running"]], [False]
                    )

    def test_busy_while_a_kill_is_under_way(self) -> None:
        self.ready()
        deployment = self.deploy()
        deploy_dir = self.env.config.deploy_dir
        manifest.write_kill_request(deploy_dir, deployment, "kill-0001", "2026-01-01T00:00:00Z", "")
        self.env.publish_node_status(deployments=[{"id": deployment, "state": "loaded"}])
        reply = self.post("restart", {"strategies_seen": True})
        self.assertEqual((reply.status_code, reply.json()["error"]), (409, "busy"))
        self.assertEqual(launcher.read_current(self.premium)[0], "free")
        done = {"kill_id": "kill-0001", "state": "done"}
        self.env.publish_node_status(deployments=[{"id": deployment, "kill": done}])
        seen = {"strategies_seen": True, "seen_ids": [deployment]}
        self.assertEqual(self.post("restart", seen).status_code, 200)

    def test_busy_while_a_stop_is_being_answered(self) -> None:
        self.ready()
        deployment = self.deploy()
        entered = threading.Event()

        async def slow(*_):
            entered.set()
            await asyncio.sleep(1.5)

        replies = []
        with mock.patch.object(main, "_open_positions", slow):
            stop = threading.Thread(
                target=lambda: replies.append(
                    self.client.post(
                        f"/api/deployments/{deployment}/stop", json={}, headers=self.env.mh
                    )
                )
            )
            stop.start()
            self.assertTrue(entered.wait(5))
            reply = self.post("restart", {"strategies_seen": True})
            stop.join(10)
        self.assertEqual((reply.status_code, reply.json()["error"]), (409, "busy"))
        self.assertEqual(replies[0].status_code, 200, replies[0].text)
        self.assertEqual(self.post("restart", {"strategies_seen": True}).status_code, 200)

    def test_try_again_is_the_restart_button_of_a_failed_package(self) -> None:
        folder = self.ready()
        self.post("restart")
        note = {"folder": folder, "number": 1, "reason": "start_api", "lasting": True}
        note["number"] = launcher.read_current(self.premium)[1]
        (self.inbox / launcher.NOTE).write_text(json.dumps(note))
        end = time.monotonic() + 10
        while self.status()["package"]["state"] != "rolled_back" and time.monotonic() < end:
            time.sleep(0.1)
        self.assertEqual(self.status()["package"]["state"], "rolled_back")
        (self.inbox / launcher.NOTE).unlink()
        self.assertEqual(self.post("restart").status_code, 200)
        self.assertEqual(launcher.read_current(self.premium)[0], folder)


if __name__ == "__main__":
    unittest.main()
