"""
Patch D63 - fewer confirmation steps for mainnet, with the protection that works by itself.

CUT (these now work without a typed phrase, an acknowledgement or a password): a mainnet deploy, stop,
stop all, flatten, kill and resume. KEPT (these still refuse): the password for exchange keys with its
lockout, the `.env` line, the size limits, keys, the demo-node pin, the per-node routing and the rules of
the two nodes. Also here: cross-site safety of every state-changing deployment route (C8), the remembered
limits route (C7) and the node's `order_limits` in the status of a deployment (C6).
"""

from __future__ import annotations

import json
import time
import unittest
from typing import Any

from platform_api import instruments_sync, manifest

from .helpers import ORIGIN, PASSWORD
from .test_instruments_sync import item
from .test_two_nodes import BTC, ETH, RISK, TwoNodes

PHRASE = manifest.MAINNET_PHRASE


class Mainnet(TwoNodes):
    """
    Posts to the mainnet node the way the new page does: no phrase at all.
    """

    def bare(self, instrument: str = BTC, **kw: Any):
        body: dict[str, Any] = {
            "strategy_id": self.ema,
            "instrument_id": instrument,
            "risk": RISK,
            "environment": self.environment,
            **kw,
        }
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def live(self, instrument: str = BTC, **kw: Any) -> dict[str, Any]:
        r = self.bare(instrument, **kw)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["deployment"]

    def register(self, *symbols: str) -> None:
        """
        Put coins into the instrument registry (a multi-coin request is checked against it).
        """
        db = self.env.app.state.platform.db
        rows = [instruments_sync.parse_instrument("LINEAR", item(s)) for s in symbols]
        db.instruments_apply("LINEAR", [r for r in rows if r], time.time())

    def status_of(self, node_id: str) -> dict[str, Any]:
        return self.c.get(f"/api/deployments/{node_id}").json()


# ---- C1, C3: the cut gates ---------------------------------------------------------------------
class TestCutGates(Mainnet):
    def test_a_mainnet_deploy_needs_no_phrase_and_no_flag(self) -> None:
        dep = self.live()
        self.assertEqual((dep["node"], dep["environment"]), ("mainnet", self.environment))
        loaded = manifest.read_deployments(self.main_dir)
        self.assertEqual(len(loaded), 1)
        # the API no longer writes the typed-confirmation flag
        self.assertFalse(loaded[0].manifest["mainnet_confirmed"])

    def test_a_phrase_an_old_page_sends_is_accepted_and_ignored(self) -> None:
        for phrase in (PHRASE, "wrong", "", None):
            r = self.bare(confirm_phrase=phrase)
            self.assertEqual(r.status_code, 200, (phrase, r.text))
            stop = self.c.post(
                f"/api/deployments/{r.json()['deployment']['id']}/stop",
                json={},
                headers=self.env.mh,
            )
            self.assertEqual(stop.status_code, 200)

    def test_validate_only_does_not_ask_for_a_phrase(self) -> None:
        r = self.bare(validate_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIs(r.json()["confirm_phrase_required"], False)
        self.assertEqual(self.files(self.main_dir), [])  # and nothing was written

    def test_the_deployments_answer_no_longer_says_a_phrase_is_required(self) -> None:
        self.assertIs(
            self.c.get("/api/deployments").json()["mainnet_confirm_phrase_required"], False
        )

    def test_stop_flatten_stop_all_and_kill_need_no_phrase_and_no_password(self) -> None:
        a = self.live(BTC)
        b = self.live(ETH)
        flat = self.c.post(
            f"/api/deployments/{a['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(flat.status_code, 200, flat.text)
        self.assertTrue(flat.json()["flattening"])
        new_id = flat.json()["deployment"]["id"]
        self.env.publish_mainnet_status(
            engine="multi",
            deployments=[
                {"id": b["id"], "deployment_id": b["id"], "state": "loaded", "instrument_id": ETH}
            ],
        )
        killed = self.c.post(f"/api/deployments/{b['id']}/kill", json={}, headers=self.env.mh)
        self.assertIn(killed.status_code, (200, 202), killed.text)
        stop_all = self.c.post(
            "/api/deployments/stop", json={"all": True, "node": "mainnet"}, headers=self.env.mh
        )
        self.assertEqual(stop_all.status_code, 200, stop_all.text)
        self.assertEqual(self.files(self.main_dir), [])
        self.assertTrue(new_id)

    def test_a_single_stop_needs_no_phrase(self) -> None:
        dep = self.live()
        r = self.c.post(f"/api/deployments/{dep['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.files(self.main_dir), [])

    def test_resume_needs_no_phrase(self) -> None:
        dep = self.live()
        r = self.c.post(f"/api/deployments/{dep['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.files(self.main_dir)), 1)  # the new manifest replaced the old one
        self.assertNotEqual(r.json()["deployment"]["id"], dep["id"])

    def test_a_stopped_deployment_leaves_nothing_for_the_node_to_restart(self) -> None:
        dep = self.live()
        self.c.post(f"/api/deployments/{dep['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(manifest.read_deployments(self.main_dir), [])
        self.assertEqual(self.status_of(dep["id"])["state"], "stopped")


# ---- C4: what still refuses --------------------------------------------------------------------
class TestKeptGates(Mainnet):
    def refused(self, code: str, status: int, **kw: Any) -> None:
        r = self.bare(**kw)
        self.assertEqual((r.status_code, r.json()["error"]), (status, code), r.text)
        self.assertEqual(self.files(self.main_dir), [])

    def test_a_mainnet_node_without_the_size_check_refuses_an_order_placing_deploy(self) -> None:
        # B3: the node publishes `order_limits` in its capabilities only when it enforces the limits itself
        for caps in ([], ["timeframe_blocks", "extra_feeds"]):
            self.up(capabilities=caps)
            r = self.bare()
            self.assertEqual((r.status_code, r.json()["error"]), (409, "node_lacks_size_check"))
            self.assertIn("must be restarted before a mainnet deployment", r.json()["message"])
            self.assertNotIn("docker", r.json()["message"])
            self.assertEqual(self.files(self.main_dir), [])
        # a dry run places no orders, and the demo node is never asked about it
        self.assertEqual(self.bare(dry_run=True).status_code, 200)
        self.ok(ETH, "demo")
        self.up(capabilities=["order_limits"])
        self.assertEqual(self.bare(ETH).status_code, 200)

    def test_a_flatten_is_never_refused_for_a_missing_size_check(self) -> None:
        # the exit path: Stop & flatten publishes a flatten-only manifest and must not be blocked
        dep = self.live()
        self.up(capabilities=[])
        r = self.c.post(
            f"/api/deployments/{dep['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["flattening"])

    def test_the_env_line_is_still_required(self) -> None:
        self.up(mainnet_confirm_set=False)
        self.refused("mainnet_env_gate", 409)

    def test_both_size_limits_are_still_required_on_mainnet(self) -> None:
        self.refused("risk_limits_required", 422, risk={"max_order_notional": 500})
        self.refused("risk_limits_required", 422, risk={"max_position_qty": 0.02})
        self.refused("risk_limits_required", 422, risk={})

    def test_a_multi_coin_deploy_still_needs_a_position_cap_for_every_coin(self) -> None:
        self.register("BTCUSDT", "ETHUSDT")
        self.refused(
            "position_cap_required",
            422,
            instrument_ids=[BTC, ETH],
            risk={"max_order_notional": 500, "max_position_qty": 0.02},
            risk_by_instrument={BTC: {"max_position_qty": 0.02}},
        )

    def test_keys_are_still_required(self) -> None:
        self.up(key_pairs={"demo": False, "testnet": False, "mainnet": False})
        self.refused("no_api_keys", 409)

    def test_the_demo_node_must_still_be_pinned(self) -> None:
        self.env.publish_node_status(engine="multi")  # a demo node that was never recreated
        self.refused("demo_node_not_pinned", 409)

    def test_another_node_trading_the_account_still_refuses(self) -> None:
        self.env.publish_node_status(
            engine="multi", pinned_environment="demo", environment=self.environment
        )
        self.refused("another_node_trades_this_account", 409)

    def test_no_node_for_the_environment_still_refuses(self) -> None:
        other = "testnet" if self.environment == "mainnet" else "mainnet"
        self.refused("no_node_for_environment", 409, environment=other)

    def test_a_node_that_publishes_nothing_still_refuses_a_blind_deploy(self) -> None:
        del self.env.redis.values[self.cfg.mainnet_node_status_key]
        self.refused("node_status_unavailable", 503)

    def test_the_settings_still_cannot_move_the_paper_node_to_mainnet(self) -> None:
        r = self.c.put(
            "/api/settings/mode",
            json={"mode": "mainnet", "password": PASSWORD, "confirm_phrase": PHRASE},
            headers=self.env.mh,
        )
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mode_moved_to_mainnet_node"))

    def test_saving_keys_still_needs_the_password_and_has_its_lockout(self) -> None:
        wrong = self.env.put_keys("mainnet", password="not the password", confirm_phrase=PHRASE)
        self.assertEqual((wrong.status_code, wrong.json()["error"]), (403, "invalid_password"))
        for _ in range(4):
            self.env.put_keys("mainnet", password="still not it", confirm_phrase=PHRASE)
        locked = self.env.put_keys(
            "mainnet", confirm_phrase=PHRASE
        )  # the RIGHT password, locked out
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked.headers)

    def test_deleting_keys_still_needs_the_password(self) -> None:
        r = self.c.request(
            "DELETE",
            "/api/settings/keys/mainnet",
            json={"password": "nope nope nope", "confirm_phrase": PHRASE},
            headers=self.env.mh,
        )
        self.assertEqual((r.status_code, r.json()["error"]), (403, "invalid_password"))
        r = self.c.request("DELETE", "/api/settings/keys/mainnet", json={}, headers=self.env.mh)
        self.assertGreaterEqual(r.status_code, 400)


# ---- C8: nothing a website can trigger -----------------------------------------------------------
class TestCrossSite(Mainnet):
    def routes(self) -> list[tuple[str, dict[str, Any]]]:
        a = self.live(BTC)
        return [
            (
                "/api/deployments",
                {
                    "strategy_id": self.ema,
                    "instrument_id": ETH,
                    "risk": RISK,
                    "environment": self.environment,
                },
            ),
            ("/api/deployments/stop", {"all": True, "node": "mainnet"}),
            (f"/api/deployments/{a['id']}/stop", {"flatten": True}),
            (f"/api/deployments/{a['id']}/stop", {}),
            (f"/api/deployments/{a['id']}/kill", {}),
            (f"/api/deployments/{a['id']}/resume", {}),
        ]

    def count(self) -> int:
        return len(self.files(self.main_dir))

    def test_the_session_cookie_cannot_travel_with_a_request_from_another_site(self) -> None:
        r = self.c.post("/api/auth/login", json={"password": PASSWORD}, headers=ORIGIN)
        cookie = r.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=strict", cookie)

    def test_without_a_session_every_route_answers_401(self) -> None:
        for path, body in self.routes():
            self.env.client.cookies.clear()
            r = self.c.post(path, json=body, headers=self.env.mh)
            self.assertEqual(r.status_code, 401, path)
        self.assertEqual(self.count(), 1)  # nothing changed

    def test_without_the_csrf_token_every_route_answers_403(self) -> None:
        routes = self.routes()
        before = self.count()
        for path, body in routes:
            r = self.c.post(path, json=body, headers=ORIGIN)
            self.assertEqual(r.status_code, 403, path)
            self.assertIn("csrf_invalid", r.text, path)
            r = self.c.post(path, json=body, headers={**ORIGIN, "X-CSRF-Token": "x" * 40})
            self.assertEqual(r.status_code, 403, path)
        self.assertEqual(self.count(), before)

    def test_an_origin_of_another_site_or_none_is_refused_even_with_a_valid_token(self) -> None:
        routes = self.routes()
        before = self.count()
        token = {"X-CSRF-Token": self.env.csrf}
        for headers in (
            {**token, "Origin": "https://evil.example"},
            {**token, "Origin": "http://localhost.evil.example"},
            {**token, "Origin": "null"},
            {**token},  # no Origin at all
            {**token, "Origin": "http://localhost", "Host": "evil.example"},
        ):
            for path, body in routes:
                r = self.c.post(path, json=body, headers=headers)
                self.assertEqual(r.status_code, 403, (path, headers))
        self.assertEqual(self.count(), before)

    def test_a_form_post_or_a_text_body_cannot_carry_the_action(self) -> None:
        routes = self.routes()
        before = self.count()
        for path, body in routes:
            for content_type, data in (
                ("application/x-www-form-urlencoded", "all=true&node=mainnet"),
                ("text/plain", json.dumps(body)),
                ("multipart/form-data; boundary=x", "--x--"),
            ):
                r = self.c.post(
                    path, content=data, headers={**self.env.mh, "Content-Type": content_type}
                )
                self.assertGreaterEqual(r.status_code, 400, (path, content_type))
        self.assertEqual(self.count(), before)

    def test_a_get_never_changes_anything(self) -> None:
        a = self.live(BTC)
        before = self.count()
        for path in (
            "/api/deployments",
            f"/api/deployments/{a['id']}",
            f"/api/deployments/{a['id']}/kill",
            "/api/deployments/remembered-limits?strategy_id=x&instrument_id=BTCUSDT-LINEAR.BYBIT",
        ):
            self.c.get(path)
        for path in (
            f"/api/deployments/{a['id']}/stop",
            "/api/deployments/stop",
            f"/api/deployments/{a['id']}/resume",
        ):
            # a GET never reaches the action: 405, or 404 where `/{id}` would read it as an id
            self.assertIn(self.c.get(path, headers=self.env.mh).status_code, (404, 405), path)
        self.assertEqual(self.count(), before)


# ---- C7: remembered limits ---------------------------------------------------------------------
class TestRememberedLimits(Mainnet):
    def ask(self, *coins: str, strategy: str | None = None) -> dict[str, Any]:
        query = [("strategy_id", strategy or self.ema), *[("instrument_id", c) for c in coins]]
        r = self.c.get("/api/deployments/remembered-limits", params=query)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_nothing_is_remembered_before_a_first_mainnet_deployment(self) -> None:
        self.assertEqual(self.ask(BTC), {"found": False})
        self.ok(BTC, "demo")  # a deployment on the demo node never counts
        self.assertEqual(self.ask(BTC), {"found": False})

    def test_the_last_mainnet_deployment_of_the_strategy_on_the_coin_is_remembered(self) -> None:
        first = self.live(
            BTC,
            risk={"max_order_notional": 100, "max_position_qty": 0.01},
            sizing_leverage=2,
        )
        self.c.post(f"/api/deployments/{first['id']}/stop", json={}, headers=self.env.mh)
        second = self.live(
            BTC, risk={"max_order_notional": 250, "max_position_qty": 0.05}, sizing_leverage=3
        )
        got = self.ask(BTC)
        self.assertTrue(got["found"])
        self.assertEqual(got["deployment_id"], second["id"])
        self.assertEqual(got["risk"]["max_order_notional"], 250)
        self.assertEqual(got["risk"]["max_position_qty"], 0.05)
        self.assertEqual(got["sizing_leverage"], 3.0)
        self.assertEqual(got["caps"], {BTC: 0.05})
        self.assertRegex(got["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(got["environment"], self.environment)

    def test_it_is_per_strategy_and_per_coin_and_survives_a_stop(self) -> None:
        dep = self.live(BTC)
        self.c.post(f"/api/deployments/{dep['id']}/stop", json={}, headers=self.env.mh)
        self.assertTrue(self.ask(BTC)["found"])  # remembered after the stop
        self.assertEqual(self.ask(ETH), {"found": False})  # another coin
        other = self.c.post("/api/strategies", json={"name": "Other"}, headers=self.env.mh).json()[
            "id"
        ]
        self.assertEqual(self.ask(BTC, strategy=other), {"found": False})

    def test_several_coins_report_each_coins_own_cap(self) -> None:
        self.register("BTCUSDT", "ETHUSDT")
        self.live(
            BTC,
            instrument_ids=[BTC, ETH],
            risk={"max_order_notional": 500, "max_position_qty": 0.02},
            risk_by_instrument={BTC: {"max_position_qty": 0.02}, ETH: {"max_position_qty": 0.3}},
        )
        got = self.ask(ETH, BTC)
        self.assertEqual(got["caps"], {BTC: 0.02, ETH: 0.3})
        self.assertTrue(got["found"])

    def test_the_route_is_read_only_and_needs_a_session(self) -> None:
        self.env.client.cookies.clear()
        r = self.c.get("/api/deployments/remembered-limits", params={"strategy_id": self.ema})
        self.assertEqual(r.status_code, 401)

    def test_an_api_without_a_second_node_remembers_nothing(self) -> None:
        from .helpers import logged_in_env

        env = logged_in_env(engine="multi")
        self.addCleanup(env.close)
        r = env.client.get("/api/deployments/remembered-limits", params={"strategy_id": "x"})
        self.assertEqual(r.json(), {"found": False})


# ---- C6: the node's size limits in the status ----------------------------------------------------
class TestOrderLimitsInTheStatus(Mainnet):
    def test_the_nodes_order_limits_reach_the_deployment_and_become_an_alert(self) -> None:
        dep = self.live()
        limits = {
            "enforced_by": "node",
            "max_order_notional": 500.0,
            "max_position_qty": 0.02,
            "checked": 4,
            "passed": 2,
            "denied_notional": 1,
            "denied_position": 1,
            "denied_price_unknown": 0,
            "alert": "2 order(s) refused by the node in the last 60 s: order refused by the node: x",
            "last_denied": {"at": "2026-11-21T10:00:00Z", "reason": "x"},
        }
        self.env.publish_mainnet_status(
            engine="multi",
            deployments=[
                {
                    "id": dep["id"],
                    "deployment_id": dep["id"],
                    "state": "loaded",
                    "instrument_id": BTC,
                    "order_limits": limits,
                }
            ],
        )
        listed = self.c.get("/api/deployments").json()
        row = next(d for d in listed["active_all"] if d["id"] == dep["id"])
        self.assertEqual(row["instances"][0]["order_limits"], limits)
        alerts = [a for a in row["alerts"] if a["kind"] == "order_limits"]
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0]["text"].startswith("BTCUSDT: 2 order(s) refused by the node"))

    def test_no_limits_in_the_status_is_none_not_an_error(self) -> None:
        dep = self.live()
        listed = self.c.get("/api/deployments").json()
        row = next(d for d in listed["active_all"] if d["id"] == dep["id"])
        self.assertIsNone(row["instances"][0]["order_limits"])
        self.assertEqual([a for a in row["alerts"] if a["kind"] == "order_limits"], [])


if __name__ == "__main__":
    unittest.main()
