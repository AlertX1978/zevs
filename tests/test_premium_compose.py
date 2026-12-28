"""
Spec Z-T6: what the Premium services may mount, reach and use.

`docker compose config` reads docker-compose.yml (only reading; no container is made). Skipped without
Docker.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREMIUM_VOLUMES = {"premium", "premium_agent", "premium_inbox", "premium_lab"}
NEW = ("premium-agent", "premium-lab", "premium-tools")
# nothing of Premium, neither mounted nor named (spec 5.5 "What never stops")
NEVER = (
    "node",
    "node-mainnet",
    "redis",
    "recorder",
    "backtester",
    "dashboard",
    "dashboard-mainnet",
)


def merged(memory: str | None = None, proxies: dict | None = None) -> dict:
    with tempfile.TemporaryDirectory() as temp:
        # an empty env file of our own: the project's .env is never read
        empty = Path(temp) / "env"
        empty.write_text("")
        env = os.environ | {
            "PLATFORM_PASSWORD": "invented-for-this-test",
            "PLATFORM_SECRET_KEY": "s" * 48,
            "PLATFORM_SECRETS_KEY": "dGVzdC1tYXN0ZXIta2V5LXRlc3QtbWFzdGVyLWtleSE=",
            "REDIS_PASSWORD": "invented-for-this-test",
        }
        env.pop("PREMIUM_LAB_MEM", None)
        if memory:
            env["PREMIUM_LAB_MEM"] = memory
        files = ["-f", str(ROOT / "docker-compose.yml")]
        env.pop("HTTPS_PROXY", None)
        env.pop("NO_PROXY", None)
        env |= proxies or {}
        command = ["docker", "compose", "-p", "zpe2e-compose", "--project-directory", str(ROOT)]
        command += [
            "--env-file",
            str(empty),
            *files,
            "--profile",
            "*",
            "config",
            "--format",
            "json",
        ]
        done = subprocess.run(command, capture_output=True, text=True, env=env, timeout=60)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def without_the_folder(service: dict) -> str:
    """The service as text, without the path of the project: a folder may be called anything."""
    text = json.dumps(service)
    for path in (str(ROOT), ROOT.as_posix(), str(ROOT.resolve())):
        text = text.replace(json.dumps(path)[1:-1], "")
    return text.lower()


def volumes(service: dict) -> dict[str, bool]:
    """Named volumes of a service: name -> read only."""
    return {
        v["source"]: bool(v.get("read_only"))
        for v in service.get("volumes", [])
        if v["type"] == "volume"
    }


def seconds(text: str) -> int:
    minutes, _, rest = text.rpartition("m")
    return int(minutes or 0) * 60 + int(rest.rstrip("s") or 0)


@unittest.skipIf(shutil.which("docker") is None, "needs docker compose (nothing is started)")
class PremiumCompose(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = merged()
        cls.services = cls.doc["services"]

    def test_nodes_and_the_others_mount_and_name_nothing_of_premium(self) -> None:
        for name in NEVER:
            service = self.services[name]
            self.assertEqual(set(volumes(service)) & PREMIUM_VOLUMES, set(), name)
            text = without_the_folder(service)
            for word in ("zevs_premium", "/premium", "premium-", "premium_"):
                self.assertNotIn(word, text, name)

    def test_the_forecaster_gets_only_the_forks_and_read_only(self) -> None:
        service = self.services["forecaster"]
        found = {k: v for k, v in volumes(service).items() if k in PREMIUM_VOLUMES}
        self.assertEqual(found, {"premium_lab": True})
        self.assertNotIn("zevs_premium", json.dumps(service))

    def test_who_mounts_which_volume(self) -> None:
        expected = {
            "platform-api": {"premium": True, "premium_inbox": False},
            "platform-web": {"premium": True},
            "premium-agent": {"premium_agent": False, "premium": False, "premium_inbox": False},
            "premium-lab": {"premium": True, "premium_lab": False},
            "premium-tools": {"premium": True},
        }
        for name, wanted in expected.items():
            found = volumes(self.services[name])
            self.assertEqual({k: found[k] for k in found if k in PREMIUM_VOLUMES}, wanted, name)
        for key, name in (
            ("premium", "zevs_free_premium"),
            ("premium_lab", "zevs_free_premium_lab"),
        ):
            self.assertEqual(self.doc["volumes"][key]["name"], name)

    def test_the_agent_publishes_and_exposes_nothing_and_there_is_no_docker_socket(self) -> None:
        for name in NEW:
            self.assertNotIn("ports", self.services[name], name)
            self.assertNotIn("expose", self.services[name], name)
        for name, service in self.services.items():
            self.assertNotIn("docker.sock", json.dumps(service), name)

    def test_every_new_service_is_shut_in(self) -> None:
        for name in NEW:
            service = self.services[name]
            self.assertTrue(service["read_only"], name)
            self.assertEqual(service["cap_drop"], ["ALL"], name)
            self.assertNotIn("cap_add", service, name)
            self.assertIn("no-new-privileges:true", service["security_opt"], name)
            self.assertTrue(service["init"], name)
            self.assertEqual(service["restart"], "unless-stopped", name)

    def test_only_the_agent_gets_the_proxy_settings(self) -> None:
        proxies = {"HTTPS_PROXY": "http://proxy.test:3128", "NO_PROXY": "internal.test"}
        services = merged(proxies=proxies)["services"]
        agent = services["premium-agent"]["environment"]
        self.assertEqual({k: agent[k] for k in proxies}, proxies)
        for name, service in services.items():
            if name != "premium-agent":
                self.assertEqual(set(service.get("environment") or {}) & set(proxies), set(), name)

    def test_the_networks(self) -> None:
        self.assertTrue(self.doc["networks"]["premium-internal"]["internal"])
        on = {n: set(s.get("networks", {})) for n, s in self.services.items()}
        self.assertEqual({n for n in on if "premium-egress" in on[n]}, {"premium-tools"})
        self.assertNotIn("zevs-network", on["premium-tools"])
        self.assertLessEqual({"zevs-network", "premium-internal"}, on["platform-api"])

    def test_grace_periods_and_the_health_check_wait(self) -> None:
        wanted = {"platform-api": 60, "premium-lab": 30, "premium-tools": 15}
        for name, grace in wanted.items():
            self.assertEqual(seconds(self.services[name]["stop_grace_period"]), grace, name)
        health = self.services["platform-api"]["healthcheck"]
        self.assertEqual(seconds(health["start_period"]), 240)
        self.assertIn("test", health)

    def test_the_lab_cannot_take_the_memory_of_the_nodes(self) -> None:
        for given, size in ((None, 2), ("1g", 1), ("6g", 6)):
            lab = merged(given)["services"]["premium-lab"]
            self.assertEqual(int(lab["mem_limit"]), size * 1024**3)
            self.assertEqual(lab["memswap_limit"], lab["mem_limit"], "no swap on top")
            self.assertEqual(lab["oom_score_adj"], 800)
        for name in ("node", "node-mainnet"):
            self.assertNotIn("oom_score_adj", self.services[name])


if __name__ == "__main__":
    unittest.main()
