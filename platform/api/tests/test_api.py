"""
API tests: configuration fail-fast, authentication/CSRF/origin protection, strategies, backtest
job submission/result handling, deployment gates, audit log, health.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import unittest
from pathlib import Path
from unittest import mock

from platform_api import manifest
from platform_api.compiler import compile_graph
from platform_api.config import ConfigError, load_config
from platform_api.security import SESSION_COOKIE, LoginLimiter, issue_session, parse_session

from .helpers import ORIGIN, PASSWORD, SECRETS_KEY, Env, logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def golden_graph(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


class TestConfig(unittest.TestCase):
    def test_fails_fast_without_password_or_secret(self) -> None:
        with self.assertRaises(ConfigError):
            load_config({"PLATFORM_SECRET_KEY": "x" * 40, "PLATFORM_SECRETS_KEY": SECRETS_KEY})
        with self.assertRaises(ConfigError):
            load_config(
                {"PLATFORM_PASSWORD": "long-enough-password", "PLATFORM_SECRETS_KEY": SECRETS_KEY}
            )
        with self.assertRaises(ConfigError):
            load_config(
                {
                    "PLATFORM_PASSWORD": "short",
                    "PLATFORM_SECRET_KEY": "x" * 40,
                    "PLATFORM_SECRETS_KEY": SECRETS_KEY,
                }
            )

    def test_master_key_can_come_from_a_compose_secret_file(self) -> None:
        import tempfile

        base = {"PLATFORM_PASSWORD": "long-enough-password", "PLATFORM_SECRET_KEY": "x" * 40}
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp, "key")
            key_file.write_text(SECRETS_KEY + chr(10))
            cfg = load_config({**base, "PLATFORM_SECRETS_KEY_FILE": str(key_file)})
            self.assertEqual(cfg.secrets_keys, (SECRETS_KEY,))
            old_file = Path(tmp, "old")
            old_file.write_text("")  # an unset optional secret is an empty file
            cfg = load_config(
                {
                    **base,
                    "PLATFORM_SECRETS_KEY_FILE": str(key_file),
                    "PLATFORM_SECRETS_KEY_OLD_FILE": str(old_file),
                }
            )
            self.assertEqual(len(cfg.secrets_keys), 1)
            with self.assertRaises(ConfigError):
                load_config({**base, "PLATFORM_SECRETS_KEY_FILE": str(Path(tmp, "missing"))})

    def test_fails_fast_without_a_valid_secrets_key(self) -> None:
        base = {"PLATFORM_PASSWORD": "long-enough-password", "PLATFORM_SECRET_KEY": "x" * 40}
        for bad in (None, "", "short", "!" * 44, SECRETS_KEY[:-4]):
            env = dict(base)
            if bad is not None:
                env["PLATFORM_SECRETS_KEY"] = bad
            with self.assertRaises(ConfigError, msg=repr(bad)):
                load_config(env)
        with self.assertRaises(ConfigError):
            load_config(
                {**base, "PLATFORM_SECRETS_KEY": SECRETS_KEY, "PLATFORM_SECRETS_KEY_OLD": "nope"}
            )
        cfg = load_config(
            {**base, "PLATFORM_SECRETS_KEY": SECRETS_KEY, "PLATFORM_SECRETS_KEY_OLD": SECRETS_KEY}
        )
        self.assertEqual(len(cfg.secrets_keys), 2)
        self.assertNotIn(SECRETS_KEY, repr(cfg))

    def test_loads_and_never_reads_exchange_keys(self) -> None:
        cfg = load_config(
            {
                "PLATFORM_PASSWORD": "long-enough-password",
                "PLATFORM_SECRET_KEY": "x" * 40,
                "PLATFORM_SECRETS_KEY": SECRETS_KEY,
                "BYBIT_API_KEY": "must-be-ignored",
            }
        )
        self.assertNotIn("must-be-ignored", repr(cfg))
        self.assertIn("localhost", cfg.allowed_hosts)


class TestSessions(unittest.TestCase):
    def setUp(self) -> None:
        self.env = Env()
        self.addCleanup(self.env.close)

    def test_cookie_signature_and_expiry(self) -> None:
        session, cookie = issue_session(self.env.config, "g")
        self.assertEqual(parse_session(self.env.config, "g", cookie).session_id, session.session_id)
        self.assertIsNone(parse_session(self.env.config, "g", cookie + "x"))
        self.assertIsNone(parse_session(self.env.config, "g", "a.b.c"))
        self.assertIsNone(parse_session(self.env.config, "g", None))
        self.assertIsNone(parse_session(self.env.config, "g", cookie, now=time.time() + 10**7))
        head, expires, sig = cookie.split(".")
        forged = f"{head}.{int(expires) + 99999}.{sig}"
        self.assertIsNone(parse_session(self.env.config, "g", forged))

    def test_limiter(self) -> None:
        lim = LoginLimiter(per_key=3, global_limit=100, window_secs=60, lockout_secs=60)
        for _ in range(3):
            self.assertEqual(lim.retry_after("a", now=1000), 0)
            lim.record_failure("a", now=1000)
        self.assertGreater(lim.retry_after("a", now=1001), 0)
        self.assertEqual(lim.retry_after("b", now=1001), 0)
        self.assertEqual(lim.retry_after("a", now=1000 + 200), 0)


class TestAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.env = Env()
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def test_login_logout_session(self) -> None:
        self.assertFalse(self.c.get("/api/auth/session").json()["authenticated"])
        bad = self.c.post("/api/auth/login", json={"password": "nope"}, headers=ORIGIN)
        self.assertEqual(bad.status_code, 401)
        ok = self.c.post("/api/auth/login", json={"password": PASSWORD}, headers=ORIGIN)
        self.assertEqual(ok.status_code, 200)
        set_cookie = ok.headers["set-cookie"].lower()
        self.assertIn("httponly", set_cookie)
        self.assertIn("samesite=strict", set_cookie)
        self.assertIn(SESSION_COOKIE, set_cookie)
        session = self.c.get("/api/auth/session").json()
        self.assertTrue(session["authenticated"])
        self.assertEqual(session["csrf_token"], ok.json()["csrf_token"])
        stolen = self.c.cookies.get(SESSION_COOKIE)
        out = self.c.post("/api/auth/logout", headers=ORIGIN)
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.c.get("/api/strategies").status_code, 401)
        # the cookie is revoked server-side too: replaying it after logout does not work
        self.c.cookies.set(SESSION_COOKIE, stolen)
        self.assertEqual(self.c.get("/api/strategies").status_code, 401)
        self.assertFalse(self.c.get("/api/auth/session").json()["authenticated"])

    def test_login_rate_limit(self) -> None:
        for _ in range(5):
            self.assertEqual(
                self.c.post("/api/auth/login", json={"password": "x"}, headers=ORIGIN).status_code,
                401,
            )
        locked = self.c.post("/api/auth/login", json={"password": PASSWORD}, headers=ORIGIN)
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked.headers)

    def test_login_requires_allowed_origin(self) -> None:
        r = self.c.post("/api/auth/login", json={"password": PASSWORD})
        self.assertEqual(r.status_code, 403)
        r = self.c.post(
            "/api/auth/login",
            json={"password": PASSWORD},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(r.status_code, 403)

    def test_everything_but_health_needs_a_session(self) -> None:
        self.assertEqual(self.c.get("/api/health").status_code, 200)
        for path in (
            "/api/nodes",
            "/api/strategies",
            "/api/data/catalog",
            "/api/backtests",
            "/api/deployments",
            "/api/audit",
        ):
            self.assertEqual(self.c.get(path).status_code, 401, path)

    def test_auth_check_is_a_cheap_session_probe_for_the_proxy(self) -> None:
        self.assertEqual(self.c.get("/api/auth/check").status_code, 401)
        self.c.post("/api/auth/login", json={"password": PASSWORD}, headers=ORIGIN)
        r = self.c.get("/api/auth/check")
        self.assertEqual((r.status_code, r.content), (204, b""))
        self.c.cookies.clear()
        self.c.cookies.set(SESSION_COOKIE, "abc.9999999999.forged")
        self.assertEqual(self.c.get("/api/auth/check").status_code, 401)

    def test_forged_cookie_is_rejected(self) -> None:
        self.c.cookies.set(SESSION_COOKIE, "abc.9999999999.forged")
        self.assertEqual(self.c.get("/api/nodes").status_code, 401)

    def test_unknown_host_is_rejected(self) -> None:
        r = self.c.get("/api/health", headers={"Host": "evil.example"})
        self.assertEqual(r.status_code, 403)
        r = self.c.get("/api/health", headers={"Host": "127.0.0.1:8081"})
        self.assertEqual(r.status_code, 200)


class TestMutationGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def test_csrf_origin_and_host_required(self) -> None:
        body = {"name": "x"}
        no_csrf = self.c.post("/api/strategies", json=body, headers=ORIGIN)
        self.assertEqual(no_csrf.status_code, 403)
        bad_csrf = self.c.post(
            "/api/strategies", json=body, headers={**ORIGIN, "X-CSRF-Token": "bad"}
        )
        self.assertEqual(bad_csrf.status_code, 403)
        no_origin = self.c.post(
            "/api/strategies", json=body, headers={"X-CSRF-Token": self.env.csrf}
        )
        self.assertEqual(no_origin.status_code, 403)
        evil = self.c.post(
            "/api/strategies",
            json=body,
            headers={"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf},
        )
        self.assertEqual(evil.status_code, 403)
        ok = self.c.post("/api/strategies", json=body, headers=self.env.mh)
        self.assertEqual(ok.status_code, 201)

    def test_csrf_failure_is_machine_readable(self) -> None:
        # Patch D28: the SPA refreshes its token on exactly this code; the status stays 403
        body = {"name": "x"}
        for headers in (ORIGIN, {**ORIGIN, "X-CSRF-Token": "stale"}):
            r = self.c.post("/api/strategies", json=body, headers=headers)
            self.assertEqual(r.status_code, 403)
            self.assertEqual(
                r.json(),
                {"error": "csrf_invalid", "message": "missing or invalid CSRF token"},
            )
        # the Origin rejection keeps its own code
        evil = self.c.post(
            "/api/strategies",
            json=body,
            headers={"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf},
        )
        self.assertEqual(evil.status_code, 403)
        self.assertEqual(evil.json()["error"], "http_403")

    def test_all_mutating_routes_are_guarded(self) -> None:
        guarded = [
            ("post", "/api/strategies", {"name": "x"}),
            ("put", "/api/strategies/abc", {"name": "y"}),
            ("delete", "/api/strategies/abc", None),
            ("post", "/api/strategies/abc/compile", {}),
            ("post", "/api/compile", {"graph": {}}),
            ("post", "/api/data/download", {}),
            ("post", "/api/data/jobs/abc/cancel", None),
            ("post", "/api/backtests", {}),
            ("post", "/api/backtests/abc/cancel", None),
            ("delete", "/api/backtests/abc", None),
            ("post", "/api/deployments", {}),
            ("post", "/api/deployments/stop", {}),
            ("post", "/api/deployments/abc/resume", {}),
        ]
        for method, path, body in guarded:
            kwargs = {"json": body} if body is not None else {}
            r = getattr(self.c, method)(path, headers=ORIGIN, **kwargs)  # CSRF header missing
            self.assertEqual(r.status_code, 403, (method, path, r.text))


class TestStrategies(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def create(self, graph: dict | None = None, name: str = "EMA") -> dict:
        r = self.c.post(
            "/api/strategies",
            json={"name": name, "graph": graph or golden_graph("ema_cross")},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_palette(self) -> None:
        r = self.c.get("/api/nodes")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(
            {n["category"] for n in data["nodes"]},
            {
                "source",
                "variable",
                "indicator",
                "math",
                "condition",
                "logic",
                "direction",
                "action",
                "risk",
            },
        )

    def test_crud_versions_and_compile(self) -> None:
        created = self.create()
        sid = created["id"]
        self.assertTrue(created["version"]["compile_ok"])
        self.assertEqual(created["version"]["version"], 1)
        listing = self.c.get("/api/strategies").json()["strategies"]
        self.assertEqual([s["id"] for s in listing], [sid])
        self.assertEqual(listing[0]["places_orders"], True)
        got = self.c.get(f"/api/strategies/{sid}").json()
        self.assertTrue(got["compile_ok"])
        self.assertEqual(got["code_sha256"], created["version"]["code_sha256"])
        self.assertEqual(got["instrument_id"], "BTCUSDT-LINEAR.BYBIT")

        # saving the identical graph is a no-op; a change makes version 2
        same = self.c.put(
            f"/api/strategies/{sid}",
            json={"graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        )
        self.assertEqual(same.json()["version"]["version"], 1)
        changed = golden_graph("ema_cross")
        changed["nodes"][2]["params"]["period"] = 12
        v2 = self.c.put(
            f"/api/strategies/{sid}", json={"graph": changed}, headers=self.env.mh
        ).json()
        self.assertEqual(v2["version"]["version"], 2)

        compiled = self.c.post(
            f"/api/strategies/{sid}/compile", json={}, headers=self.env.mh
        ).json()
        self.assertTrue(compiled["ok"])
        self.assertIn(compiled["graph_sha256"], compiled["code"])
        self.assertEqual(len(compiled["code_sha256"]), 64)
        old = self.c.get(f"/api/strategies/{sid}/versions/1").json()
        self.assertNotEqual(old["code_sha256"], compiled["code_sha256"])
        self.assertEqual(len(self.c.get(f"/api/strategies/{sid}/versions").json()["versions"]), 2)

        self.assertEqual(
            self.c.delete(f"/api/strategies/{sid}", headers=self.env.mh).status_code, 204
        )
        self.assertEqual(self.c.get(f"/api/strategies/{sid}").status_code, 404)

    def test_invalid_graph_is_stored_with_errors_mapped_to_nodes(self) -> None:
        graph = golden_graph("ema_cross")
        graph["edges"] = [
            e for e in graph["edges"] if not (e["target"] == "up" and e["target_port"] == "b")
        ]
        created = self.create(graph)["version"]
        self.assertFalse(created["compile_ok"])
        err = next(e for e in created["errors"] if e["code"] == "missing_input")
        self.assertEqual((err["node_id"], err["port"]), ("up", "b"))

    def test_stateless_compile(self) -> None:
        r = self.c.post(
            "/api/compile", json={"graph": golden_graph("log_only")}, headers=self.env.mh
        )
        self.assertTrue(r.json()["ok"])
        r = self.c.post(
            "/api/compile",
            json={"graph": {"nodes": [{"id": "a", "type": "nope", "params": {}}]}},
            headers=self.env.mh,
        )
        self.assertFalse(r.json()["ok"])
        self.assertEqual(r.json()["errors"][0]["code"], "unknown_type")

    def test_huge_number_compiles_to_an_error_not_a_500(self) -> None:
        graph = golden_graph("log_only")
        const = {"id": "huge", "type": "constant", "params": {"value": 10**400}}
        graph["nodes"].append(const)
        r = self.c.post("/api/compile", json={"graph": graph}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["ok"])
        err = next(e for e in body["errors"] if e["code"] == "bad_param")
        self.assertEqual(err["node_id"], const["id"])
        self.assertIn("number out of range", err["message"])

    def test_validation_errors_have_a_stable_shape(self) -> None:
        r = self.c.post("/api/strategies", json={"name": ""}, headers=self.env.mh)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "validation_error")


class TestBacktestSubmission(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        graph = golden_graph("ema_cross")
        self.sid = self.c.post(
            "/api/strategies", json={"name": "EMA", "graph": graph}, headers=self.env.mh
        ).json()["id"]
        # a catalog containing the bar type (an empty marker is not enough: write real bars)
        from platform_api import catalog_ops
        from platform_worker import fixtures

        inst = fixtures.make_instrument()
        bars = fixtures.make_bars(inst, 50)
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([inst])
        cat.write_bars(bars)

    def request(self, **kw: object) -> dict:
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
            **kw,
        }
        return self.c.post("/api/backtests", json=body, headers=self.env.mh)

    def test_submit_writes_job_for_the_sandbox(self) -> None:
        r = self.request(starting_balance=5000, leverage=3, options={"max_order_notional": 500})
        self.assertEqual(r.status_code, 202, r.text)
        job = r.json()
        inbox = self.env.config.jobs_dir / "inbox" / f"{job['id']}.json"
        payload = json.loads(inbox.read_text())
        self.assertEqual(payload["kind"], "backtest")
        self.assertEqual(payload["bar_type"], "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(payload["starting_balance"], 5000)
        self.assertEqual(payload["options"], {"max_order_notional": 500})
        self.assertIn("graph_sha256", payload["code"])
        self.assertEqual(job["state"], "queued")
        # no secrets/env ever travel in a job
        self.assertNotIn("PLATFORM_PASSWORD", inbox.read_text())

    def test_no_data_is_a_clear_error(self) -> None:
        r = self.request(instrument_id="ETHUSDT-LINEAR.BYBIT")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "no_data")

    def test_bad_parameters(self) -> None:
        self.assertEqual(self.request(starting_balance=1).status_code, 422)
        self.assertEqual(self.request(leverage=500).status_code, 422)
        self.assertEqual(self.request(interval="7-MINUTE").status_code, 422)
        self.assertEqual(self.request(bogus=1).status_code, 422)

    def test_huge_number_strategy_is_a_clean_4xx(self) -> None:
        graph = golden_graph("ema_cross")
        graph["nodes"].append({"id": "huge", "type": "constant", "params": {"value": 10**400}})
        sid = self.c.post(
            "/api/strategies", json={"name": "Huge", "graph": graph}, headers=self.env.mh
        )
        self.assertEqual(sid.status_code, 201, sid.text)
        self.sid = sid.json()["id"]
        r = self.request()
        self.assertTrue(400 <= r.status_code < 500, r.text)
        self.assertNotEqual(r.status_code, 500)

    def test_unsafe_custom_code_is_rejected(self) -> None:
        r = self.c.post(
            "/api/backtests",
            json={
                "source": "custom",
                "code": "import os\ndef create_strategy(a, b, c): ...",
                "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                "interval": "1-MINUTE",
                "start": "2025-10-01T00:00:00Z",
                "end": "2025-12-01T00:00:00Z",
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "unsafe_code")

    def test_status_and_result_follow_the_worker_files(self) -> None:
        job = self.request().json()
        jid = job["id"]
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{jid}.json").unlink()  # claimed by the worker
        (jobs / "status" / f"{jid}.json").write_text(
            json.dumps({"state": "running", "phase": "running", "progress": 0.4}),
        )
        running = self.c.get(f"/api/backtests/{jid}").json()
        self.assertEqual((running["state"], running["phase"]), ("running", "running"))
        self.assertEqual(self.c.get(f"/api/backtests/{jid}/result").status_code, 409)
        result = {
            "status": "completed",
            "summary": {"net_pnl": 12.5, "trades": 3},
            "equity": [{"t": 1, "v": 1.0}],
            "bars": [],
            "bars_downsampled": False,
            "markers": [{"time": 1}],
            "trades": [{"id": 1}],
            "orders": [{"id": "O-1"}],
            "nautilus": {},
            "meta": {},
        }
        (jobs / "results" / f"{jid}.json").write_text(json.dumps(result))
        done = self.c.get(f"/api/backtests/{jid}").json()
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["summary"]["net_pnl"], 12.5)
        for part, key in (
            ("equity", "equity"),
            ("trades", "trades"),
            ("orders", "orders"),
            ("chart", "markers"),
        ):
            self.assertIn(key, self.c.get(f"/api/backtests/{jid}/{part}").json())
        full = self.c.get(f"/api/backtests/{jid}/result").json()
        self.assertEqual(full["job"]["id"], jid)
        # the result survives the worker pruning its copy
        (jobs / "results" / f"{jid}.json").unlink()
        self.assertEqual(self.c.get(f"/api/backtests/{jid}/trades").status_code, 200)
        self.assertEqual(
            self.c.delete(f"/api/backtests/{jid}", headers=self.env.mh).status_code, 204
        )

    def test_by_side_is_additive_in_the_result_and_the_equity_part(self) -> None:
        # Patch D14: results carry `by_side`; older ones do not and must still be served unchanged
        stats = {side: {"trades": n} for side, n in (("all", 3), ("long", 2), ("short", 1))}
        curves = {side: [{"t": 1, "v": 1.0}] for side in stats}
        for with_side in (True, False):
            jid = self.request().json()["id"]
            jobs = self.env.config.jobs_dir
            (jobs / "inbox" / f"{jid}.json").unlink()
            result: dict = {
                "status": "completed",
                "summary": {"net_pnl": 1.0, "trades": 3},
                "equity": [{"t": 1, "v": 1.0}],
                "bars": [],
                "markers": [],
                "trades": [],
                "orders": [],
            }
            if with_side:
                result["by_side"] = {"basis": "realised_at_close", "stats": stats, "curves": curves}
            (jobs / "results" / f"{jid}.json").write_text(json.dumps(result))
            full = self.c.get(f"/api/backtests/{jid}/result").json()
            part = self.c.get(f"/api/backtests/{jid}/equity").json()
            self.assertEqual(("by_side" in full), with_side)
            self.assertEqual(("by_side" in part), with_side)
            if with_side:
                self.assertEqual(full["by_side"]["curves"], curves)
                self.assertEqual(part["by_side"], {"basis": "realised_at_close", "stats": stats})
            self.assertEqual(part["equity"], [{"t": 1, "v": 1.0}])

    def test_failed_job_reports_the_error(self) -> None:
        jid = self.request().json()["id"]
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{jid}.json").unlink()
        (jobs / "results" / f"{jid}.json").write_text(
            json.dumps({"status": "timeout", "error": "too slow"})
        )
        job = self.c.get(f"/api/backtests/{jid}").json()
        self.assertEqual((job["state"], job["error"]), ("timeout", "too slow"))

    def test_cancel_queued_job(self) -> None:
        jid = self.request().json()["id"]
        r = self.c.post(f"/api/backtests/{jid}/cancel", headers=self.env.mh)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get(f"/api/backtests/{jid}").json()["state"], "cancelled")
        self.assertEqual(
            self.c.post(f"/api/backtests/{jid}/cancel", headers=self.env.mh).status_code, 409
        )


class TestDeployments(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.ema = self._strategy("EMA", "ema_cross")
        self.log = self._strategy("LOG", "log_only")
        self.env.publish_node_status()

    def _strategy(self, name: str, golden: str) -> str:
        return self.c.post(
            "/api/strategies",
            json={"name": name, "graph": golden_graph(golden)},
            headers=self.env.mh,
        ).json()["id"]

    def deploy(self, **kw: object):
        body = {
            "strategy_id": self.ema,
            "environment": "demo",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            **kw,
        }
        self.env.set_mode(str(body["environment"]))  # deployments follow the active mode
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def manifest_file(self) -> Path:
        return self.env.config.deploy_dir / "active.json"

    def audit_actions(self) -> list[str]:
        return [e["action"] for e in self.c.get("/api/audit").json()["entries"]]

    def test_no_node_status_blocks_deploy(self) -> None:
        del self.env.redis.values[self.env.config.node_status_key]
        r = self.deploy()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"], "node_status_unavailable")
        self.assertFalse(self.manifest_file().exists())

    def test_stale_node_status_blocks_deploy(self) -> None:
        self.env.publish_node_status(ts=time.time() - 120)
        self.assertEqual(self.deploy().status_code, 503)

    def test_order_strategy_without_keys_is_refused_with_clear_message(self) -> None:
        r = self.deploy(environment="testnet")
        self.assertEqual(r.status_code, 409)
        body = r.json()
        self.assertEqual(body["error"], "no_api_keys")
        self.assertIn("Settings", body["message"])
        self.assertFalse(self.manifest_file().exists())

    def test_demo_paper_deploy_needs_no_keys(self) -> None:
        r = self.deploy()  # key_pairs are all false, mode demo = local paper trading
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["orders_enabled"])
        self.assertEqual(
            manifest.read_manifest(self.env.config.deploy_dir)[0]["environment"], "demo"
        )

    def test_legacy_env_mode_demo_still_needs_the_demo_keys(self) -> None:
        self.env.publish_node_status(mode_source="env")
        r = self.deploy()
        self.assertEqual((r.status_code, r.json()["error"]), (409, "no_api_keys"))

    def test_deployment_follows_the_active_mode(self) -> None:
        self.env.set_mode("testnet")
        body = {
            "strategy_id": self.ema,
            "environment": "demo",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "environment_mismatch"))
        self.assertEqual(r.json()["active_mode"], "testnet")
        del body["environment"]  # omitted: it just follows the mode
        self.env.publish_node_status(key_pairs={"demo": False, "testnet": True, "mainnet": False})
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            manifest.read_manifest(self.env.config.deploy_dir)[0]["environment"], "testnet"
        )

    def test_paper_orders_are_limited_to_usdt_contracts(self) -> None:
        r = self.deploy(instrument_id="BTCPERP-LINEAR.BYBIT")
        self.assertEqual((r.status_code, r.json()["error"]), (422, "paper_currency"))

    def test_risk_limits_are_mandatory_for_order_strategies(self) -> None:
        self.env.publish_node_status(key_pairs={"demo": True, "testnet": False, "mainnet": False})
        r = self.deploy(risk={"max_order_notional": 500})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "risk_limits_required")

    def test_successful_demo_deploy_writes_verified_manifest_and_audit(self) -> None:
        self.env.publish_node_status(key_pairs={"demo": True, "testnet": False, "mainnet": False})
        r = self.deploy()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["written"] and body["orders_enabled"])
        loaded, _ = manifest.read_manifest(self.env.config.deploy_dir)
        self.assertEqual(loaded["environment"], "demo")
        self.assertEqual(loaded["risk"]["max_position_qty"], 0.02)
        self.assertEqual(
            loaded["strategy"]["module_sha256"],
            manifest.sha256_text(loaded["strategy"]["module_source"]),
        )
        self.assertTrue(loaded["strategy"]["places_orders"])
        current = self.c.get("/api/deployments").json()
        self.assertEqual(current["current"]["id"], loaded["deployment_id"])
        audit = self.c.get("/api/audit").json()["entries"]
        self.assertIn("deploy", [e["action"] for e in audit])
        self.assertTrue((self.env.config.deploy_dir / "audit.jsonl").exists())

    def test_tampered_manifest_is_detected_by_the_node_side_check(self) -> None:
        self.env.publish_node_status(key_pairs={"demo": True, "testnet": False, "mainnet": False})
        self.assertEqual(self.deploy().status_code, 200)
        path = self.manifest_file()
        data = json.loads(path.read_text())
        data["strategy"]["module_source"] += "\nimport os\n"
        path.write_text(json.dumps(data))
        with self.assertRaises(manifest.ManifestError):
            manifest.read_manifest(self.env.config.deploy_dir)

    def test_log_only_strategy_deploys_without_keys(self) -> None:
        r = self.deploy(strategy_id=self.log, risk={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["orders_enabled"])
        self.assertFalse(
            manifest.read_manifest(self.env.config.deploy_dir)[0]["strategy"]["places_orders"]
        )

    def test_dry_run_of_order_strategy_needs_no_keys_and_disables_orders(self) -> None:
        r = self.deploy(dry_run=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["orders_enabled"])
        self.assertTrue(manifest.read_manifest(self.env.config.deploy_dir)[0]["dry_run"])

    def test_validate_only_writes_nothing(self) -> None:
        r = self.deploy(validate_only=True, dry_run=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["validated"])
        self.assertFalse(r.json()["written"])
        self.assertFalse(r.json()["confirm_phrase_required"])
        self.assertNotIn("module_source", r.json()["manifest_preview"]["strategy"])
        self.assertFalse(self.manifest_file().exists())

    def test_validate_only_runs_the_node_and_key_gates_too(self) -> None:
        # orders enabled without keys: the real deploy would be a 409, so validate says so as well
        r = self.deploy(validate_only=True, environment="testnet")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "no_api_keys"))
        # a node that does not publish its status
        self.env.publish_node_status(ts=time.time() - 120)
        r = self.deploy(validate_only=True, dry_run=True)
        self.assertEqual((r.status_code, r.json()["error"]), (503, "node_status_unavailable"))
        del self.env.redis.values[self.env.config.node_status_key]
        r = self.deploy(validate_only=True, dry_run=True)
        self.assertEqual(r.status_code, 503)
        self.assertFalse(self.manifest_file().exists())

    def test_mainnet_validate_only_needs_no_phrase_but_runs_the_env_gate(self) -> None:
        keys = {"demo": False, "testnet": False, "mainnet": True}
        self.env.publish_node_status(key_pairs=keys, mainnet_confirm_set=False)
        r = self.deploy(environment="mainnet", validate_only=True)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mainnet_env_gate"))
        self.env.publish_node_status(key_pairs=keys, mainnet_confirm_set=True)
        rejected = self.audit_actions().count("deploy_rejected")
        r = self.deploy(environment="mainnet", validate_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        # a plain validation leaves no "rejected" audit entry behind
        self.assertEqual(self.audit_actions().count("deploy_rejected"), rejected)
        self.assertTrue(r.json()["validated"])
        self.assertFalse(r.json()["confirm_phrase_required"])  # Patch D63: no phrase any more
        self.assertFalse(self.manifest_file().exists())
        # the real deployment needs no phrase either
        real = self.deploy(environment="mainnet")
        self.assertEqual(real.status_code, 200, real.text)

    def test_hash_mismatch_is_refused(self) -> None:
        r = self.deploy(code_sha256="0" * 64, dry_run=True)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "hash_mismatch")

    def test_uncompilable_version_is_refused(self) -> None:
        bad = golden_graph("ema_cross")
        bad["edges"].pop()
        sid = self.c.post(
            "/api/strategies", json={"name": "bad", "graph": bad}, headers=self.env.mh
        ).json()["id"]
        r = self.deploy(strategy_id=sid, dry_run=True)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "compile_failed")

    def test_mainnet_needs_the_env_gate_and_no_phrase(self) -> None:
        self.env.publish_node_status(
            key_pairs={"demo": False, "testnet": False, "mainnet": True},
            mainnet_confirm_set=False,
        )
        no_phrase = self.deploy(environment="mainnet")  # Patch D63: no phrase is needed ...
        self.assertEqual(no_phrase.status_code, 409)
        self.assertEqual(no_phrase.json()["error"], "mainnet_env_gate")  # ... the .env line is
        wrong = self.deploy(environment="mainnet", confirm_phrase="yes please")
        self.assertEqual(wrong.status_code, 409)
        env_gate = self.deploy(environment="mainnet", confirm_phrase=manifest.MAINNET_PHRASE)
        self.assertEqual(env_gate.status_code, 409)
        self.assertEqual(env_gate.json()["error"], "mainnet_env_gate")
        self.assertFalse(self.manifest_file().exists())
        self.env.publish_node_status(
            key_pairs={"demo": False, "testnet": False, "mainnet": True},
            mainnet_confirm_set=True,
        )
        ok = self.deploy(environment="mainnet")
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertFalse(manifest.read_manifest(self.env.config.deploy_dir)[0]["mainnet_confirmed"])
        actions = [e["action"] for e in self.c.get("/api/audit").json()["entries"]]
        self.assertIn("deploy_rejected", actions)

    def test_stop_replaces_the_manifest_and_is_audited(self) -> None:
        self.assertEqual(self.deploy(strategy_id=self.log, risk={}).status_code, 200)
        r = self.c.post("/api/deployments/stop", json={"reason": "test"}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200)
        loaded, _ = manifest.read_manifest(self.env.config.deploy_dir)
        self.assertEqual(loaded["action"], "stop")
        self.assertIsNone(self.c.get("/api/deployments").json()["current"])
        actions = [e["action"] for e in self.c.get("/api/audit").json()["entries"]]
        self.assertEqual(actions[:2], ["stop", "deploy"])

    def test_new_deployment_supersedes_the_old_one(self) -> None:
        self.assertEqual(self.deploy(strategy_id=self.log, risk={}).status_code, 200)
        first = self.c.get("/api/deployments").json()["current"]["id"]
        self.assertEqual(self.deploy(strategy_id=self.log, risk={}, dry_run=True).status_code, 200)
        data = self.c.get("/api/deployments").json()
        self.assertNotEqual(data["current"]["id"], first)
        self.assertIn("superseded", [h["state"] for h in data["history"]])

    def test_extra_fields_are_rejected(self) -> None:
        self.assertEqual(self.deploy(command="rm -rf /").status_code, 422)


class TestDeploymentHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.ema = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.keys = {"demo": True, "testnet": False, "mainnet": True}
        self.env.publish_node_status(key_pairs=self.keys, mainnet_confirm_set=True)

    def deploy(self, **kw: object):
        body = {
            "strategy_id": self.ema,
            "environment": "demo",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            **kw,
        }
        self.env.set_mode(str(body["environment"]))  # deployments follow the active mode
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def active(self) -> dict:
        loaded, _ = manifest.read_manifest(self.env.config.deploy_dir)
        return loaded

    def test_invalid_instrument_is_a_422_not_a_500(self) -> None:
        for bad in (
            "nope",
            "BTCUSDT-PERP.BINANCE",
            "BTCUSDT-LINEAR.BYBIT\n",
            "btcusdt-linear.bybit",
        ):
            r = self.deploy(instrument_id=bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))
            self.assertEqual(r.json()["error"], "bad_market")

    def test_submit_rate_below_the_chunked_exit_minimum_is_rejected(self) -> None:
        for slow in ("1/00:00:01", "9/00:00:01", "5/00:00:01", "0/00:00:01"):
            r = self.deploy(
                risk={
                    "max_order_notional": 500,
                    "max_position_qty": 0.02,
                    "max_order_submit_rate": slow,
                }
            )
            self.assertEqual(r.status_code, 422, slow)
            self.assertEqual(r.json()["error"], "validation_error")
        r = self.deploy(
            risk={
                "max_order_notional": 500,
                "max_position_qty": 0.02,
                "max_order_submit_rate": "20/00:00:01",
            }
        )
        self.assertEqual(r.status_code, 200, r.text)

    def test_dry_run_of_order_strategy_still_needs_risk_limits(self) -> None:
        r = self.deploy(dry_run=True, risk={})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "risk_limits_required")

    def test_order_deployments_are_limited_to_linear(self) -> None:
        r = self.deploy(instrument_id="BTCUSDT-SPOT.BYBIT")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "product_not_supported")
        r = self.deploy(instrument_id="BTCUSD-INVERSE.BYBIT")
        self.assertEqual(r.json()["error"], "product_not_supported")
        # a dry run (no orders) may target another product
        self.assertEqual(
            self.deploy(instrument_id="BTCUSDT-SPOT.BYBIT", dry_run=True).status_code, 200
        )

    def test_resume_rearms_a_mainnet_deployment_with_a_new_manifest(self) -> None:
        phrase = manifest.MAINNET_PHRASE
        self.assertEqual(self.deploy(environment="mainnet", confirm_phrase=phrase).status_code, 200)
        first = self.active()["deployment_id"]
        # the node reports the cold-start pause (an older node process; Patch D63: a new one never pauses)
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            deployment={"state": "paused_restart", "id": first},
        )
        cur = self.c.get("/api/deployments").json()["current"]
        self.assertTrue(cur["paused_restart"])
        r = self.c.post(
            f"/api/deployments/{first}/resume", json={}, headers=self.env.mh
        )  # no phrase
        self.assertEqual(r.status_code, 200, r.text)
        new = self.active()
        self.assertNotEqual(new["deployment_id"], first)
        self.assertEqual(new["environment"], "mainnet")
        self.assertEqual(new["risk"]["max_position_qty"], 0.02)
        self.assertFalse(new["mainnet_confirmed"])
        r = self.c.post(
            f"/api/deployments/{first}/resume", json={"confirm_phrase": phrase}, headers=self.env.mh
        )
        self.assertEqual((r.status_code, r.json()["error"]), (409, "not_active"))
        actions = [e["action"] for e in self.c.get("/api/audit").json()["entries"]]
        self.assertIn("resume", actions)

    def test_strategy_state_id_is_new_for_deploy_and_flatten_and_carried_by_resume(self) -> None:
        # Patch D7: the persisted state of Counter / Latch / Bars since / Once per day is keyed by
        # `state_id`; a resume (new deployment id) must find the state of the deployment it resumes
        self.assertEqual(self.deploy().status_code, 200)
        first = self.active()
        self.assertEqual(first["state_id"], first["deployment_id"])
        r = self.c.post(
            f"/api/deployments/{first['deployment_id']}/resume", json={}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        second = self.active()
        self.assertNotEqual(second["deployment_id"], first["deployment_id"])
        self.assertEqual(second["state_id"], first["state_id"])
        r = self.c.post(
            f"/api/deployments/{second['deployment_id']}/resume", json={}, headers=self.env.mh
        )
        self.assertEqual(self.active()["state_id"], first["state_id"])  # a chain of resumes
        # a legacy row (no state_id) falls back to its own id
        cur = self.active()
        with sqlite3.connect(self.env.config.data_dir / "platform.db") as conn:
            conn.execute("UPDATE deployments SET state_id=NULL WHERE id=?", (cur["deployment_id"],))
        self.c.post(f"/api/deployments/{cur['deployment_id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(self.active()["state_id"], cur["deployment_id"])
        # a flatten and a normal redeploy start a new state
        old = self.active()["state_id"]
        r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        flat = self.active()
        self.assertEqual(flat["state_id"], flat["deployment_id"])
        self.assertNotEqual(flat["state_id"], old)
        self.assertEqual(self.deploy().status_code, 200)
        fresh = self.active()
        self.assertEqual(fresh["state_id"], fresh["deployment_id"])

    def test_resume_reruns_the_node_gates(self) -> None:
        phrase = manifest.MAINNET_PHRASE
        self.assertEqual(self.deploy(environment="mainnet", confirm_phrase=phrase).status_code, 200)
        first = self.active()["deployment_id"]
        self.env.publish_node_status(key_pairs=self.keys, mainnet_confirm_set=False)
        r = self.c.post(
            f"/api/deployments/{first}/resume", json={"confirm_phrase": phrase}, headers=self.env.mh
        )
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mainnet_env_gate"))

    def test_stop_reports_open_positions_and_warns_that_stops_are_not_exchange_orders(self) -> None:
        self.assertEqual(self.deploy().status_code, 200)
        self.env.report_positions(
            [{"instrument_id": "BTCUSDT-LINEAR.BYBIT", "side": "LONG", "quantity": "0.01"}],
            key_pairs=self.keys,
            mainnet_confirm_set=True,
        )
        body = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh).json()
        self.assertEqual(body["open_positions"]["count"], 1)
        self.assertIn("UNPROTECTED", body["warning"])
        self.assertEqual(self.active()["action"], "stop")

    def _churn_versions(self, count: int) -> None:
        graph = golden_graph("ema_cross")
        for i in range(count):
            graph["nodes"][2]["params"]["period"] = 3 + (i % 2)
            r = self.c.put(
                f"/api/strategies/{self.ema}", json={"graph": graph}, headers=self.env.mh
            )
            self.assertEqual(r.status_code, 200, r.text)

    def test_deployed_versions_survive_the_version_cap(self) -> None:
        phrase = manifest.MAINNET_PHRASE
        self.assertEqual(self.deploy(environment="mainnet", confirm_phrase=phrase).status_code, 200)
        first = self.active()["deployment_id"]
        self._churn_versions(205)
        versions = self.c.get(f"/api/strategies/{self.ema}/versions").json()["versions"]
        numbers = [v["version"] for v in versions]
        self.assertIn(1, numbers)  # the deployed version is kept ...
        self.assertLessEqual(len(numbers), 201)  # ... on top of the 200 newest
        self.assertNotIn(2, numbers)  # ordinary old versions are pruned
        # emergency flatten and resume still work: they need the deployed version
        # (the versions take a while to save: the node status of the start may be too old by now)
        self.env.publish_node_status(key_pairs=self.keys, mainnet_confirm_set=True)
        r = self.c.post(
            "/api/deployments/stop",
            json={"flatten": True, "confirm_phrase": phrase},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        flat = self.active()
        self.assertTrue(flat["flatten_only"])
        r = self.c.post(
            f"/api/deployments/{flat['deployment_id']}/resume",
            json={"confirm_phrase": phrase},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotEqual(self.active()["deployment_id"], first)

    def test_flatten_and_resume_publish_the_stored_module_without_recompiling(self) -> None:
        self.assertEqual(self.deploy().status_code, 200)
        original = self.active()["strategy"]["module_sha256"]
        with mock.patch(
            "platform_api.deployments.compile_graph", side_effect=AssertionError("recompiled")
        ):
            r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
            self.assertEqual(r.status_code, 200, r.text)
            flat = self.active()
            self.assertEqual(flat["strategy"]["module_sha256"], original)
            r = self.c.post(
                f"/api/deployments/{flat['deployment_id']}/resume", json={}, headers=self.env.mh
            )
            self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["strategy"]["module_sha256"], original)

    def test_compiling_a_deployed_version_never_changes_its_stored_module(self) -> None:
        self.assertEqual(self.deploy(dry_run=True).status_code, 200)
        stored = self.c.get(f"/api/strategies/{self.ema}/versions/1").json()["code_sha256"]
        real = compile_graph

        def changed(graph):  # a "compiler upgrade": same graph, different output
            result = real(graph)
            result.code = (result.code or "") + "\n# new compiler\n"
            result.code_sha256 = "f" * 64
            return result

        with mock.patch("platform_api.main.compile_graph", side_effect=changed):
            r = self.c.post(
                f"/api/strategies/{self.ema}/compile", json={"version": 1}, headers=self.env.mh
            )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["persisted"])
        self.assertEqual(r.json()["code_sha256"], "f" * 64)
        after = self.c.get(f"/api/strategies/{self.ema}/versions/1").json()["code_sha256"]
        self.assertEqual(after, stored)
        # an identical recompile (the normal case) is persisted
        r = self.c.post(
            f"/api/strategies/{self.ema}/compile", json={"version": 1}, headers=self.env.mh
        )
        self.assertTrue(r.json()["persisted"])
        # and a version that was never deployed is always overwritten
        graph = golden_graph("ema_cross")
        graph["nodes"][2]["params"]["period"] = 11
        v2 = self.c.put(
            f"/api/strategies/{self.ema}", json={"graph": graph}, headers=self.env.mh
        ).json()["version"]["version"]
        with mock.patch("platform_api.main.compile_graph", side_effect=changed):
            r = self.c.post(
                f"/api/strategies/{self.ema}/compile", json={"version": v2}, headers=self.env.mh
            )
        self.assertTrue(r.json()["persisted"])

    def test_a_strategy_of_the_active_deployment_cannot_be_deleted(self) -> None:
        self.assertEqual(self.deploy(dry_run=True).status_code, 200)
        r = self.c.delete(f"/api/strategies/{self.ema}", headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "strategy_deployed"))
        self.assertEqual(self.c.get(f"/api/strategies/{self.ema}").status_code, 200)
        self.c.post("/api/deployments/stop", json={}, headers=self.env.mh)
        self.assertEqual(
            self.c.delete(f"/api/strategies/{self.ema}", headers=self.env.mh).status_code, 204
        )

    def test_stop_without_positions_has_no_warning(self) -> None:
        self.assertEqual(self.deploy().status_code, 200)
        self.env.report_positions([], key_pairs=self.keys, mainnet_confirm_set=True)
        body = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh).json()
        self.assertEqual(body["open_positions"]["count"], 0)
        self.assertNotIn("warning", body)

    def test_stop_with_flatten_redeploys_in_flatten_only_mode(self) -> None:
        self.assertEqual(self.deploy().status_code, 200)
        first = self.active()["deployment_id"]
        r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["flattening"])
        flat = self.active()
        self.assertEqual(flat["action"], "deploy")
        self.assertTrue(flat["flatten_only"])
        self.assertNotEqual(flat["deployment_id"], first)
        self.assertEqual(flat["risk"]["max_order_notional"], 500.0)
        stopped = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh).json()
        self.assertTrue(stopped["stopped"])

    def test_flatten_needs_an_active_order_deployment_and_no_mainnet_phrase(self) -> None:
        r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "nothing_to_flatten"))
        phrase = manifest.MAINNET_PHRASE
        self.assertEqual(self.deploy(environment="mainnet", confirm_phrase=phrase).status_code, 200)
        r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)  # Patch D63: no phrase to flatten either
        self.assertTrue(self.active()["flatten_only"])


class TestHealth(unittest.TestCase):
    def test_health_components(self) -> None:
        env = Env()
        self.addCleanup(env.close)
        body = env.client.get("/api/health").json()
        self.assertEqual(body["status"], "ok")
        self.assertFalse(body["components"]["node"]["ok"])
        env.publish_node_status()
        self.assertTrue(env.client.get("/api/health").json()["components"]["node"]["ok"])


class TestNoExchangeKeysInThisProcess(unittest.TestCase):
    def test_config_has_no_bybit_fields(self) -> None:
        from dataclasses import fields

        from platform_api.config import Config

        names = " ".join(f.name for f in fields(Config)).lower()
        self.assertNotIn("bybit_api", names)
        # exchange keys are never configuration: they live in the encrypted store, decrypted on demand
        self.assertNotIn("api_secret", names)
        self.assertNotIn("api_key", names)
        self.assertTrue(all(f.repr is False for f in fields(Config) if f.name == "secrets_keys"))


if __name__ == "__main__":
    unittest.main()
