"""deployment_report: what the installer is told about the strategies of a node."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import deployment_report as report

import manifest
import node_status
import redis_min

BTC, ETH = "BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"


def deploy(deployment_id: str, name: str, coins: tuple[str, ...] = ()) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "action": "deploy",
        "deployment_id": deployment_id,
        "strategy": {"name": name},
    }
    if coins:
        doc["instruments"] = [{"instrument_id": coin} for coin in coins]
    return doc


def record(deployment_id: str, state: str, coin: str = "") -> dict[str, Any]:
    key = f"{deployment_id}:{manifest.slot_for(coin)}" if coin else deployment_id
    return {"id": key, "deployment_id": deployment_id, "state": state}


class TestDeploymentReport(unittest.TestCase):
    def run_report(
        self, manifests: dict[str, Any], child: dict[str, Any] | None
    ) -> tuple[int, str]:
        """The program as the installer runs it: the manifests of the node and its own status file."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "active").mkdir()
            for name, doc in manifests.items():
                (root / name).write_text(json.dumps(doc), encoding="utf-8")
            status = root / "child.json"
            if child is not None:
                status.write_text(json.dumps(child), encoding="utf-8")
            out = io.StringIO()
            # Redis holds a copy that is older or newer than the node's own file: it must not matter
            published = (
                json.dumps({**(child or {}), "node": {"started_at": 4e9}}) if child else None
            )
            with (
                mock.patch.dict(os.environ, {"PLATFORM_DEPLOY_DIR": folder}),
                mock.patch.object(node_status, "CHILD_STATUS_FILE", str(status)),
                mock.patch.object(redis_min, "get_text", return_value=published),
                contextlib.redirect_stdout(out),
            ):
                code = report.main()
        return code, out.getvalue()

    def multi(self, *records: dict[str, Any], state: str = "running") -> dict[str, Any]:
        return {"engine": "multi", "state": state, "deployments": list(records)}

    def test_a_deployment_is_loaded_only_with_all_its_coins(self) -> None:
        files = {"active/a.json": deploy("dep-a", "Two coins", (BTC, ETH))}
        one = self.multi(record("dep-a", "loaded", BTC), record("dep-a", "error", ETH))
        code, out = self.run_report(files, one)
        self.assertEqual(code, 0, out)
        self.assertIn("missing dep-a Two coins\n", out)
        self.assertIn("report wanted=1 loaded=0\n", out)
        both = self.multi(record("dep-a", "loaded", BTC), record("dep-a", "loaded", ETH))
        _code, out = self.run_report(files, both)
        self.assertIn("loaded dep-a Two coins\n", out)
        self.assertIn("report wanted=1 loaded=1\n", out)

    def test_names_of_what_is_wanted_and_stop_manifests_are_not(self) -> None:
        files = {
            "active/a.json": {**deploy("dep-a", "First\nstrategy"), "label": "slow"},
            "active/b.json": {"action": "stop", "deployment_id": "dep-b"},
            "active.json": deploy("dep-c", "Old place"),
        }
        code, out = self.run_report(files, self.multi(record("dep-a", "loaded")))
        self.assertEqual(code, 0, out)
        self.assertIn("loaded dep-a First strategy (slow)\n", out)
        self.assertIn("missing dep-c Old place\n", out)
        self.assertIn("report wanted=2 loaded=1\n", out)
        self.assertNotIn("dep-b", out)

    def test_the_single_engine_reads_its_one_file(self) -> None:
        files = {"active.json": deploy("dep-x", "Only one")}
        child = {
            "engine": "single",
            "state": "running",
            "deployment": {"state": "loaded", "id": "dep-x"},
        }
        _code, out = self.run_report(files, child)
        self.assertIn("loaded dep-x Only one\n", out)
        self.assertIn("report wanted=1 loaded=1\n", out)

    def test_a_node_that_is_not_running_has_loaded_nothing(self) -> None:
        files = {"active/a.json": deploy("dep-a", "S")}
        for state in ("starting", "error"):
            _code, out = self.run_report(files, self.multi(record("dep-a", "loaded"), state=state))
            self.assertIn("report wanted=1 loaded=0\n", out, state)

    def test_without_the_nodes_own_file_nothing_is_claimed(self) -> None:
        code, out = self.run_report({"active/a.json": deploy("dep-a", "S")}, None)
        self.assertNotEqual(code, 0)
        self.assertNotIn("report wanted", out)


if __name__ == "__main__":
    unittest.main()
