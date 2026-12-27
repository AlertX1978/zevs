"""
Patch D83: the refusal of a version stored by another compiler says so in plain words, and the
recompile in place of a never-deployed version is written to the audit log.
"""

import unittest
from typing import Any

from platform_api.compiler.codegen import COMPILER_VERSION

from .helpers import logged_in_env
from .test_api import golden_graph


class TestRecompileD83(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.env.publish_node_status()
        self.env.set_mode("demo")
        self.db = self.c.app.state.platform.db

    def age(self, compiler: int | None) -> None:
        self.db.execute(
            "UPDATE strategy_versions SET code_sha256=?, compiler_version=? "
            "WHERE strategy_id=? AND version=1",
            ("0" * 64, compiler, self.sid),
        )

    def deploy(self, **extra: Any) -> Any:
        body = {
            "strategy_id": self.sid,
            "environment": "demo",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            "dry_run": True,
            **extra,
        }
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def compile(self) -> Any:
        r = self.c.post(
            f"/api/strategies/{self.sid}/compile",
            json={"version": 1, "as_new_version": True},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def recompiles(self) -> list[dict[str, Any]]:
        entries = self.c.get("/api/audit").json()["entries"]
        return [e for e in entries if e["action"] == "strategy_recompile"]

    def test_the_refusal_names_both_compilers_and_keeps_its_payload(self) -> None:
        self.age(12)
        for extra in ({}, {"validate_only": True}):
            r = self.deploy(**extra)
            self.assertEqual(r.status_code, 409)
            self.assertEqual(
                r.json(),
                {
                    "error": "hash_mismatch",
                    "message": "This version was stored by an older compiler (12); the lab now uses "
                    f"compiler {COMPILER_VERSION}. Compile the version again, then deploy.",
                    "stored_compiler_version": 12,
                    "compiler_version": COMPILER_VERSION,
                    "deployed_before": False,
                    "remedy": "recompile",
                },
            )

    def test_the_refusal_does_not_call_a_newer_or_unknown_compiler_older_by_number(self) -> None:
        self.age(COMPILER_VERSION + 1)
        self.assertTrue(
            self.deploy()
            .json()["message"]
            .startswith(
                f"This version was stored by a different compiler ({COMPILER_VERSION + 1});"
            )
        )
        self.age(None)
        self.assertTrue(
            self.deploy()
            .json()["message"]
            .startswith("This version was stored by an older compiler; the lab now uses")
        )

    def test_the_refusal_with_the_compiler_in_use_names_it_once(self) -> None:
        self.age(COMPILER_VERSION)
        r = self.deploy()
        self.assertEqual((r.status_code, r.json()["error"]), (409, "hash_mismatch"))
        self.assertEqual(
            r.json()["message"],
            f"The stored code of this version is not what the lab's compiler ({COMPILER_VERSION}) "
            "makes now. Compile the version again, then deploy.",
        )
        self.assertEqual(r.json()["stored_compiler_version"], COMPILER_VERSION)

    def test_a_recompile_in_place_is_audited_once(self) -> None:
        fresh = self.db.get_version(self.sid, 1)["code_sha256"]
        self.compile()  # nothing changed: nothing written
        self.assertEqual(self.recompiles(), [])
        self.age(28)
        self.compile()
        self.compile()
        entries = self.recompiles()
        self.assertEqual(len(entries), 1, entries)
        self.assertEqual(entries[0]["actor"], "user")
        self.assertEqual(
            entries[0]["detail"],
            {
                "strategy_id": self.sid,
                "from_version": 1,
                "to_version": 1,
                "old_code_sha256": "0" * 64,
                "new_code_sha256": fresh,
                "old_compiler_version": 28,
                "new_compiler_version": COMPILER_VERSION,
                "in_place": True,
            },
        )


if __name__ == "__main__":
    unittest.main()
