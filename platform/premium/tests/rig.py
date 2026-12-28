"""An agent on temporary folders, with a fake shop, fake services and clocks that a test moves."""

from __future__ import annotations

import base64
import itertools
import json
import tempfile
import unittest
from pathlib import Path

from zevs_premium import agent as agent_module
from zevs_premium import keys, launcher
from zevs_premium.signing import b64u_decode

from tests import contract, packages
from tests.fakeshop import T0, Shop

CODE = "CONN-01ABC-DEFGH-JKMNP-QRSTV"
FILES = {
    "api/platform_api/__init__.py": b"# invented\n",
    "web/files.sha256": b"x\n",
    "lab/kronoslab/__init__.py": b"",
}


class Services:
    """What the API, the web page, the lab and the helpers answer."""

    def __init__(self) -> None:
        self.api_answer: dict | None = {"package": "free", "up_seconds": 100}
        self.web_answer: str | None = "free"
        self.lab_up = self.tools_up = True

    def api(self):
        return self.api_answer

    def web(self):
        return self.web_answer

    def lab(self):
        return self.lab_up

    def tools(self):
        return self.tools_up

    def serve(self, folder: str, up: int = 20) -> None:
        self.api_answer = {"package": folder, "up_seconds": up}
        self.web_answer = folder


class Rig(unittest.TestCase):
    version = "1.1.0"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "inbox").mkdir()
        self.shop = Shop()
        self.services = Services()
        self.wall = float(T0)
        self.steady = 1000.0
        self.pauses: list[float] = []
        self.ids = itertools.count(1)
        self.env = {
            keys.TEST_SHOP_URL: "http://shop.test",
            keys.TEST_RELEASE_KEY: base64.b64encode(contract.public("release")).decode(),
        }
        self.agent = self.start()

    def start(self, version: str | None = None) -> agent_module.Agent:
        """A new agent on the same volumes: the first start, or the one after a kill."""
        return agent_module.Agent(
            agent_dir=self.root / "agent",
            premium=self.root / "premium",
            inbox=self.root / "inbox",
            free_version=version or self.version,
            env=self.env,
            clock=lambda: self.wall,
            monotonic=lambda: self.steady,
            probe=self.services,
            transport=self.shop.transport,
            background=False,
            pause=self.pause,
        )

    def pause(self, seconds: float) -> bool:
        self.pauses.append(seconds)
        return len(self.pauses) > 20

    def later(self, seconds: float) -> None:
        self.wall += seconds
        self.steady += seconds
        self.shop.now += int(seconds)

    def command(self, name: str, **fields) -> None:
        number = next(self.ids)
        value = {"command": name, "at": self.wall, "id": str(number)} | fields
        (self.root / "inbox" / f"cmd-{number:06d}.json").write_text(json.dumps(value))

    def tick(self) -> dict:
        self.agent.tick()
        return self.agent.status()

    def current(self) -> tuple:
        return launcher.read_current(self.root / "premium")

    def note(self, folder: str, number: int, lasting: bool = True) -> None:
        value = {"folder": folder, "number": number, "reason": "start_api", "lasting": lasting}
        (self.root / "inbox" / "fallback.json").write_text(json.dumps(value))

    def publish(self, version: str, files: dict | None = None) -> str:
        """A release in the shop; returns the folder it unpacks to."""
        files = dict(files or FILES) | {"api/platform_api/version.py": version.encode()}
        self.shop.release = packages.make(files, version)
        return packages.sha(self.shop.release[0])[:16]

    def link_state(self) -> str:
        url = self.agent.status()["connection"]["url"]
        data = b64u_decode(url.rsplit("/", 1)[1])
        return base64.urlsafe_b64encode(data[36:52]).decode().rstrip("=")

    def connect(self) -> dict:
        self.command("connect", host="127.0.0.1:3400")
        self.tick()
        self.shop.codes.add(CODE)
        self.command("finish", code=CODE, state=self.link_state())
        return self.tick()

    def turn_on(self, version: str = "1.1.0.1") -> str:
        """Connected, fetched, restarted: Premium is on. Returns the folder."""
        folder = self.publish(version)
        self.connect()
        self.command("restart")
        self.tick()
        self.services.serve(folder)
        self.tick()
        return folder
