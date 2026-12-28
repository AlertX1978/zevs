"""
Invariants of docker-compose.yml: the two node services (paper and real money), and what every service starts.

Reads the compose file as YAML (needs PyYAML; the test is skipped where it is not installed). It never
runs compose.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class TestTwoNodeCompose(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        cls.services = cls.doc["services"]
        cls.node = cls.services["node"]
        cls.main = cls.services["node-mainnet"]

    def test_every_image_of_ours_is_named_and_labelled_with_the_version(self) -> None:
        version = (COMPOSE.parent / "IMAGES_VERSION").read_text(encoding="ascii").strip()
        release = (COMPOSE.parent / "VERSION").read_text(encoding="ascii").strip()
        # a release may keep the images of an earlier one, never of a later one
        numbers = [[int(part) for part in text.split(".")] for text in (version, release)]
        self.assertLessEqual(*numbers)
        for name, service in self.services.items():
            build = service.get("build")
            if not build or name == "node-base":
                continue
            image = service["image"].removeprefix("${FORECASTER_IMAGE:-").removesuffix("}")
            self.assertRegex(image, rf"^ghcr\.io/alertx1978/zevs-[a-z]+:{version}$", name)
            self.assertEqual(build["args"]["ZEVS_VERSION"], version, name)
            text = (COMPOSE.parent / build["dockerfile"]).read_text(encoding="utf-8")
            self.assertIn(
                "COPY LICENSE COPYRIGHT THIRD-PARTY-NOTICES.md /usr/share/licenses/zevs/", text
            )
            for label in ("source", "version", "licenses"):
                self.assertIn(f"org.opencontainers.image.{label}=", text, name)

    def test_every_built_service_has_something_to_start(self) -> None:
        for name, service in self.services.items():
            build = service.get("build")
            if not build or name in ("node-base", "platform-web"):
                continue
            if "command" in service or "entrypoint" in service:
                continue
            dockerfile = COMPOSE.parent / build["dockerfile"]
            self.assertRegex(
                dockerfile.read_text(encoding="utf-8"), r"(?m)^(CMD|ENTRYPOINT) ", name
            )

    def test_a_changed_network_makes_both_nodes_again_so_the_question_is_asked(self) -> None:
        """Compose leaves a container alone, but restarts it, when only the network changes."""
        config = self.doc["networks"]["zevs-network"]["ipam"]["config"]
        used = re.findall(r"\$\{[^}]*\}", " ".join(v for entry in config for v in entry.values()))
        self.assertTrue(used)
        for node in (self.node, self.main):
            label = node.get("labels", {}).get("zevs.network", "")
            for variable in used:
                self.assertIn(variable, label)

    def test_only_this_computer_can_reach_the_published_port(self) -> None:
        published = [p for s in self.services.values() for p in s.get("ports", [])]
        self.assertEqual(published, ["127.0.0.1:${PLATFORM_WEB_PORT:-3400}:8080"])

    def test_no_service_of_the_two_nodes_is_under_a_profile(self) -> None:
        # Patch D70: the mainnet node and its Monitor backend start with the lab (they were under the
        # profile `mainnet` before), so they start like the demo node does
        for name in (
            "node",
            "node-mainnet",
            "dashboard",
            "dashboard-mainnet",
            "platform-api",
            "recorder",
            "redis",
        ):
            self.assertNotIn("profiles", self.services[name], name)

    def test_no_new_published_port(self) -> None:
        for name in ("node-mainnet", "dashboard-mainnet"):
            self.assertNotIn("ports", self.services[name], name)
        self.assertEqual(self.services["dashboard-mainnet"]["expose"], ["8080"])

    def test_the_two_node_services_differ_only_in_the_named_fields(self) -> None:
        same = (
            "build",
            "image",
            "working_dir",
            "command",
            "user",
            "tmpfs",
            "cap_drop",
            "security_opt",
            "init",
            "stop_grace_period",
            "logging",
            "restart",
            "networks",
        )
        for key in same:
            self.assertEqual(self.node.get(key), self.main.get(key), key)
        self.assertEqual(set(self.node) - set(self.main), set())
        self.assertEqual(set(self.main) - set(self.node), {"secrets"})

    def test_mounts_are_read_only_except_the_logs_and_each_node_has_its_own_folder(self) -> None:
        def mounts(service: dict) -> dict[str, str]:
            return {v.split(":")[1]: v for v in service["volumes"]}

        demo, main = mounts(self.node), mounts(self.main)
        for target in ("/deployments", "/secrets", "/catalog"):
            self.assertTrue(main[target].endswith(":ro"), target)
        for target in ("/deployments", "/catalog"):
            self.assertTrue(demo[target].endswith(":ro"), target)
        self.assertNotIn("/secrets", demo)  # the paper node has no key store
        # the mainnet logs are a sibling folder, not inside the demo node's writable logs mount
        demo_logs = demo["/app_logs"].split(":")[0].rstrip("/")
        main_logs = main["/app_logs"].split(":")[0].rstrip("/")
        self.assertFalse(main_logs.startswith(demo_logs + "/"), (demo_logs, main_logs))
        self.assertFalse(main["/app_logs"].endswith(":ro"))
        self.assertTrue(demo["/deployments"].startswith("platform_deployments:"))
        self.assertTrue(main["/deployments"].startswith("platform_deployments_mainnet:"))
        self.assertNotEqual(demo["/app_logs"], main["/app_logs"])
        self.assertIn("platform_deployments_mainnet", self.doc["volumes"])
        # nothing but the API writes the mainnet folder, and no other service mounts it
        owners = [
            n
            for n, s in self.services.items()
            if any(str(v).startswith("platform_deployments_mainnet:") for v in s.get("volumes", []))
        ]
        self.assertEqual(sorted(owners), ["node-mainnet", "platform-api"])
        api = [v for v in self.services["platform-api"]["volumes"] if "mainnet" in v]
        self.assertEqual(api, ["platform_deployments_mainnet:/deployments_mainnet"])

    def test_no_service_runs_code_mounted_from_the_program_folder(self) -> None:
        """Unpacking a new version must not change a running container: only folders of data are mounted."""
        mounted = {
            (name, str(volume))
            for name, service in self.services.items()
            for volume in service.get("volumes", [])
            if not re.match(r"[a-z]", str(volume))
        }
        # exports: the strategy files the API writes and reads for Premium (spec 5.1), no code
        self.assertEqual(
            mounted,
            {
                ("node", "./logs:/app_logs"),
                ("node-mainnet", "./logs-mainnet:/app_logs"),
                ("platform-api", "./exports:/exports"),
            },
        )
        dockerfile = (COMPOSE.parent / "docker" / "node.Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY node/ /app/", dockerfile)

    def test_environment_trader_id_and_keys(self) -> None:
        d, m = self.node["environment"], self.main["environment"]
        self.assertEqual(d["NODE_ENVIRONMENT"], "demo")
        self.assertIn("MAINNET_NODE_ENVIRONMENT", m["NODE_ENVIRONMENT"])
        self.assertIn("MAINNET_TRADER_ID", m["TRADER_ID"])
        self.assertNotIn("MAINNET", d["TRADER_ID"])
        self.assertIn("TRADER_ID", m["PEER_TRADER_ID"])
        # the mainnet node never receives the Bybit demo-trading keys or any platform secret
        for name in m:
            self.assertFalse(name.startswith("BYBIT_DEMO_"), name)
        for name in ("PLATFORM_PASSWORD", "PLATFORM_SECRET_KEY"):
            self.assertNotIn(name, m)
        self.assertEqual(m["DEPLOYMENT_ENGINE"], "multi")
        self.assertEqual(m["DEPLOYMENT_ENGINE_FROM_ENV"], "true")

    def test_the_paper_node_holds_no_key_material(self) -> None:
        sys.path.insert(0, str(COMPOSE.parent / "node"))
        try:
            import node_identity
        finally:
            sys.path.pop(0)
        env = self.node["environment"]
        for name in env:
            self.assertNotIn(name, node_identity.ALL_KEY_VARS, name)
            self.assertFalse(name.startswith("PLATFORM_SECRETS"), name)
        self.assertNotIn("secrets", self.node)
        self.assertIn(
            "BYBIT_MAINNET_CONFIRM", env
        )  # the old web reads the gate state from this node
        # the mainnet node keeps what it needs
        self.assertIn("platform_secrets_key", self.main["secrets"])
        self.assertIn("BYBIT_API_KEY", self.main["environment"])

    def test_the_dashboard_of_the_mainnet_node_has_its_own_trader_id_and_no_journal(self) -> None:
        env = self.services["dashboard-mainnet"]["environment"]
        self.assertIn("MAINNET_TRADER_ID", env["TRADER_ID"])
        self.assertEqual(env["DASHBOARD_PAPER_JOURNAL"], "false")
        self.assertEqual(
            self.services["dashboard-mainnet"]["image"], self.services["dashboard"]["image"]
        )

    def test_the_recorder_and_the_demo_dashboard_keep_the_demo_trader_id(self) -> None:
        for name in ("recorder", "dashboard"):
            self.assertEqual(
                self.services[name]["environment"]["TRADER_ID"], "${TRADER_ID:-TRADER-001}", name
            )

    def test_the_forecaster_has_no_profile_since_d73_and_the_download_keeps_its_own(self) -> None:
        self.assertNotIn("profiles", self.services["forecaster"])
        self.assertEqual(self.services["forecaster-download"]["profiles"], ["forecast"])

    def test_d70_the_two_mainnet_services_have_no_profile_and_keep_their_hardening(self) -> None:
        """
        Patch D70 removed `profiles: ["mainnet"]` from `node-mainnet` and `dashboard-mainnet` and nothing
        else. The profile is gone, and what protects the real-money node stays exactly as it was.
        """
        for name in ("node-mainnet", "dashboard-mainnet"):
            self.assertNotIn("profiles", self.services[name], name)
        main = self.main
        self.assertEqual(main["user"], "10001:10001")
        self.assertEqual(main["cap_drop"], ["ALL"])
        self.assertEqual(main["tmpfs"], ["/tmp"])
        self.assertEqual(main["restart"], "unless-stopped")
        self.assertEqual(main["stop_grace_period"], "45s")
        self.assertTrue(main["init"])
        self.assertEqual(main["secrets"], ["platform_secrets_key"])
        self.assertEqual(
            main["volumes"],
            [
                "./logs-mainnet:/app_logs",
                "platform_deployments_mainnet:/deployments:ro",
                "platform_secrets:/secrets:ro",
                "catalog:/catalog:ro",
            ],
        )
        self.assertNotIn("ports", main)
        self.assertNotIn("healthcheck", main)  # none before the patch, none now
        self.assertEqual(main["environment"]["DEPLOYMENT_ENGINE"], "multi")
        self.assertIn(
            "BYBIT_MAINNET_CONFIRM", main["environment"]
        )  # the legacy line is still honoured
        dash = self.services["dashboard-mainnet"]
        self.assertTrue(dash["read_only"])
        self.assertEqual(dash["cap_drop"], ["ALL"])
        self.assertEqual(dash["expose"], ["8080"])
        self.assertEqual(dash["restart"], "unless-stopped")
        self.assertEqual(dash["healthcheck"]["interval"], "15s")
        self.assertEqual(dash["healthcheck"]["retries"], 3)
        self.assertIn("/healthz", " ".join(dash["healthcheck"]["test"]))
        self.assertEqual(dash["environment"]["DASHBOARD_PAPER_JOURNAL"], "false")
        # the services the profiles still guard are still guarded (Patch D73: the forecaster and the lab left them)
        self.assertEqual(self.services["forecaster-download"]["profiles"], ["forecast"])
        self.assertEqual(self.services["node-base"]["profiles"], ["build"])


if __name__ == "__main__":
    unittest.main()
