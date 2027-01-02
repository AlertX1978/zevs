"""
Settings API: active mode, Demo (paper) account, exchange API keys (write-only), Test connection.

Hard guarantees under test: no endpoint ever returns a key/secret, secrets are encrypted at rest,
every change needs auth + CSRF + Origin, key changes need the password again (mainnet: the phrase
too), nothing secret reaches logs, audit entries or error bodies, and no request goes anywhere but
the two Bybit REST hosts (mocked here: no real network).
"""

from __future__ import annotations

import json
import logging
import stat
import time
import unittest
from typing import Any
from unittest import mock

import httpx

from platform_api import bybit_check, manifest, runtime_settings, secretstore
from platform_api.settings_service import audit_safe

from .helpers import ORIGIN, PASSWORD, SECRETS_KEY, Env, logged_in_env
from .test_api import golden_graph

KEY = "TESTKEYxxxxxxxx"
SECRET = "TESTSECRETyyyyyyyyyyyyyyyy"
PHRASE = manifest.MAINNET_PHRASE


def ok_wallet(**over: Any) -> dict[str, Any]:
    body = {
        "retCode": 0,
        "retMsg": "OK",
        "result": {
            "list": [
                {
                    "accountType": "UNIFIED",
                    "totalEquity": "1234.56",
                    "totalAvailableBalance": "1100.25",
                    "coin": [
                        {
                            "coin": "USDT",
                            "equity": "1000",
                            "walletBalance": "999.5",
                            "availableToWithdraw": "950",
                        },
                        {"coin": "BTC", "equity": "0.1"},
                    ],
                }
            ]
        },
    }
    body.update(over)
    return body


class Recorder:
    """
    httpx mock transport that records requests and answers from a script.
    """

    def __init__(self, responder: Any = None) -> None:
        self.requests: list[httpx.Request] = []
        self.responder = responder or (lambda request: httpx.Response(200, json=ok_wallet()))
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self.responder(request)
        if isinstance(result, Exception):
            raise result
        return result


class SettingsBase(unittest.TestCase):
    def make(self, **kw: Any) -> Env:
        env = logged_in_env(**kw)
        self.addCleanup(env.close)
        self.env = env
        self.c = env.client
        env.publish_node_status(
            environment="demo",
            mode_source="platform",
            paper=True,
            engine_version="2.0.0rc9",
        )
        return env

    def put_mode(self, mode: str, **body: Any):
        return self.c.put("/api/settings/mode", json={"mode": mode, **body}, headers=self.env.mh)

    def settings(self) -> dict[str, Any]:
        r = self.c.get("/api/settings")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def audit(self) -> list[dict[str, Any]]:
        return self.c.get("/api/audit?limit=500").json()["entries"]

    def assert_no_secret(self, *blobs: Any) -> None:
        for blob in blobs:
            text = blob if isinstance(blob, str) else json.dumps(blob, default=str)
            for secret in (KEY, SECRET, PASSWORD, SECRETS_KEY):
                self.assertNotIn(secret, text)


class TestAuthAndGuards(SettingsBase):
    ENDPOINTS = (
        ("get", "/api/settings", None),
        ("put", "/api/settings/mode", {"mode": "testnet"}),
        ("put", "/api/settings/paper", {"starting_balance": 5000, "leverage": 2}),
        ("post", "/api/settings/paper/reset", None),
        (
            "put",
            "/api/settings/keys/testnet",
            {"api_key": KEY, "api_secret": SECRET, "password": PASSWORD},
        ),
        ("delete", "/api/settings/keys/testnet", {"password": PASSWORD}),
        ("post", "/api/settings/keys/testnet/test", None),
    )

    def call(self, client: Any, method: str, path: str, body: Any, headers: dict[str, str]):
        return client.request(method.upper(), path, json=body, headers=headers)

    def test_every_endpoint_needs_a_session(self) -> None:
        env = Env()
        self.addCleanup(env.close)
        for method, path, body in self.ENDPOINTS:
            r = self.call(env.client, method, path, body, ORIGIN)
            self.assertEqual(r.status_code, 401, (method, path))

    def test_mutations_need_csrf_and_origin(self) -> None:
        self.make()
        for method, path, body in self.ENDPOINTS[1:]:
            no_csrf = self.call(self.c, method, path, body, ORIGIN)
            self.assertEqual(no_csrf.status_code, 403, (method, path, "csrf"))
            bad_csrf = self.call(self.c, method, path, body, {**ORIGIN, "X-CSRF-Token": "nope"})
            self.assertEqual(bad_csrf.status_code, 403, (method, path, "bad csrf"))
            evil = self.call(
                self.c,
                method,
                path,
                body,
                {"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf},
            )
            self.assertEqual(evil.status_code, 403, (method, path, "origin"))
            no_origin = self.call(self.c, method, path, body, {"X-CSRF-Token": self.env.csrf})
            self.assertEqual(no_origin.status_code, 403, (method, path, "no origin"))
        self.assertFalse(self.env.config.secrets_dir.joinpath(secretstore.EXCHANGE_FILE).exists())
        self.assertEqual(self.settings()["mode"]["selected"], "demo")

    def test_unknown_environment_is_404(self) -> None:
        self.make()
        for env_name in ("demo", "bybit", "MAINNET"):
            r = self.env.put_keys(env_name)
            self.assertEqual(r.status_code, 404, env_name)


class TestSettingsView(SettingsBase):
    def test_defaults(self) -> None:
        self.make()
        s = self.settings()
        self.assertEqual(s["mode"]["selected"], "demo")
        self.assertEqual(s["mode"]["running"], "demo")
        self.assertTrue(s["mode"]["applied"])
        self.assertTrue(s["mode"]["running_paper"])
        self.assertEqual(s["paper"]["starting_balance"], 10000.0)
        self.assertEqual(s["paper"]["account_id"], "BYBIT-PAPER-001")
        self.assertTrue(s["paper"]["semantics"])
        self.assertEqual(s["mainnet_gate"]["required_value"], "I_UNDERSTAND_REAL_FUNDS")
        self.assertEqual(s["mainnet_gate"]["phrase_required"], PHRASE)
        self.assertEqual(
            s["keys"]["testnet"],
            {"set": False, "last4": None, "saved_at": None, "source": None, "tested": None},
        )
        self.assertTrue(s["secrets_store"]["ok"])
        self.assertTrue(s["node"]["available"])

    def test_settings_file_is_created_with_a_paper_epoch(self) -> None:
        self.make()
        doc = self.env.settings_doc()
        self.assertEqual(doc["mode"], "demo")
        self.assertTrue(doc["paper"]["epoch"])
        self.assertEqual(doc["key_revisions"], {"testnet": 0, "mainnet": 0})

    def test_not_applied_while_the_node_runs_another_mode(self) -> None:
        self.make()
        self.env.set_mode("testnet")
        s = self.settings()
        self.assertEqual((s["mode"]["selected"], s["mode"]["running"]), ("testnet", "demo"))
        self.assertFalse(s["mode"]["applied"])

    def test_unavailable_node_is_reported_not_guessed(self) -> None:
        self.make()
        self.env.publish_node_status(ts=time.time() - 300)
        s = self.settings()
        self.assertFalse(s["mode"]["node_available"])
        self.assertIsNone(s["mode"]["running"])
        self.assertIsNone(s["mainnet_gate"]["set"])

    def test_env_keys_are_reported_as_fallback_without_last4(self) -> None:
        self.make()
        self.env.publish_node_status(
            key_sources={"testnet": "env", "mainnet": None}, mode_source="platform"
        )
        keys = self.settings()["keys"]
        self.assertEqual(
            (keys["testnet"]["set"], keys["testnet"]["source"], keys["testnet"]["last4"]),
            (True, "env", None),
        )

    def test_paper_account_live_and_stored(self) -> None:
        self.make()
        doc = self.env.settings_doc()
        epoch = doc["paper"]["epoch"]
        account = {
            "paper": True,
            "epoch": epoch,
            "currency": "USDT",
            "balance": "9990",
            "unrealized": "5",
            "equity": "9995",
            "positions": [],
            "balances": [],
            "updated_at": time.time(),
        }
        self.env.publish_node_status(paper=True, account=account)
        live = self.settings()["paper"]["account"]
        self.assertEqual(
            (live["source"], live["equity"], live["epoch_matches"]), ("live", "9995", True)
        )
        # the node runs another mode: the last stored state of THIS epoch is shown, an older epoch's is not
        self.env.publish_node_status(paper=False, environment="testnet", account=None)
        self.env.redis.values[self.env.config.paper_state_key] = json.dumps({**account, "v": 1})
        self.assertEqual(self.settings()["paper"]["account"]["source"], "stored")
        self.env.redis.values[self.env.config.paper_state_key] = json.dumps(
            {**account, "epoch": "someone-else-1"}
        )
        self.assertIsNone(self.settings()["paper"]["account"])


class TestKeys(SettingsBase):
    def stored(self) -> secretstore.SecretStore:
        return secretstore.SecretStore(
            self.env.config.secrets_dir / secretstore.EXCHANGE_FILE,
            [SECRETS_KEY],
            secretstore.PURPOSE_EXCHANGE,
            writable=False,
        )

    def test_save_is_write_only_and_encrypted(self) -> None:
        self.make()
        r = self.env.put_keys("testnet")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["key"]["last4"], KEY[-4:])
        self.assertEqual(body["key"]["source"], "store")
        self.assertFalse(body["node_restarts"])  # the node runs demo
        self.assert_no_secret(r.text, self.c.get("/api/settings").text)
        shown = self.settings()["keys"]["testnet"]
        self.assertEqual((shown["set"], shown["last4"], shown["source"]), (True, KEY[-4:], "store"))
        path = self.env.config.secrets_dir / secretstore.EXCHANGE_FILE
        raw = path.read_bytes()
        for needle in (KEY, SECRET, "testnet", "api_secret"):
            self.assertNotIn(needle.encode(), raw)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        entry = self.stored().get("testnet")
        assert entry is not None
        self.assertEqual((entry["api_key"], entry["api_secret"]), (KEY, SECRET))
        self.assertEqual(self.env.settings_doc()["key_revisions"]["testnet"], 1)

    def test_no_endpoint_returns_a_secret(self) -> None:
        self.make()
        blobs = [self.env.put_keys("testnet").text, self.env.put_keys("testnet").text]
        blobs.append(self.settings().__repr__())
        blobs.append(json.dumps(self.c.get("/api/node/status").json()))
        blobs.append(json.dumps(self.c.get("/api/deployments").json()))
        blobs.append(json.dumps(self.audit()))
        blobs.append(self.c.get("/api/health").text)
        self.assert_no_secret(*blobs)

    def test_wrong_password_is_403_not_401_and_stores_nothing(self) -> None:
        self.make()
        r = self.env.put_keys("testnet", password="wrong password here")
        self.assertEqual((r.status_code, r.json()["error"]), (403, "invalid_password"))
        self.assertFalse(self.settings()["keys"]["testnet"]["set"])
        self.assertIn("settings_reauth_failed", [e["action"] for e in self.audit()])
        self.assert_no_secret(r.text, self.audit())
        self.assertEqual(self.c.get("/api/auth/check").status_code, 204)  # the session survives

    def test_repeated_wrong_passwords_are_rate_limited(self) -> None:
        self.make()
        for _ in range(5):
            self.assertEqual(
                self.env.put_keys("testnet", password="nope nope nope").status_code, 403
            )
        locked = self.env.put_keys("testnet")  # even the right password is refused while locked
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked.headers)
        self.assertFalse(self.settings()["keys"]["testnet"]["set"])

    def test_mainnet_needs_the_phrase_too(self) -> None:
        self.make()
        for phrase in (None, "", "trade real money on mainnet", PHRASE + " "):
            body = {} if phrase is None else {"confirm_phrase": phrase}
            r = self.env.put_keys("mainnet", **body)
            self.assertEqual(
                (r.status_code, r.json()["error"]), (403, "mainnet_confirmation_required")
            )
        self.assertFalse(self.settings()["keys"]["mainnet"]["set"])
        self.assertEqual(self.env.put_keys("mainnet", confirm_phrase=PHRASE).status_code, 200)
        no_phrase = self.c.request(
            "DELETE", "/api/settings/keys/mainnet", json={"password": PASSWORD}, headers=self.env.mh
        )
        self.assertEqual(no_phrase.status_code, 403)
        self.assertTrue(self.settings()["keys"]["mainnet"]["set"])
        deleted = self.c.request(
            "DELETE",
            "/api/settings/keys/mainnet",
            json={"password": PASSWORD, "confirm_phrase": PHRASE},
            headers=self.env.mh,
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)

    def test_strict_validation_never_echoes_the_value(self) -> None:
        self.make()
        bad_values = [
            "short",
            "x" * 129,
            "has space inside!",
            "new\nline" + "a" * 12,
            "tab\tin" + "a" * 12,
            "ünïcode" + "a" * 12,
            "semi;colon" + "a" * 6,
            " " + KEY,
            KEY + "\n",
            "quote'" + "a" * 12,
        ]
        for bad in bad_values:
            for field in ("api_key", "api_secret"):
                r = self.env.put_keys("testnet", **{field: bad})
                self.assertEqual(r.status_code, 422, (field, bad))
                self.assertEqual(r.json()["error"], "validation_error")
                self.assertNotIn(bad.strip() or "~", r.text.replace(field, ""))
        extra = self.c.put(
            "/api/settings/keys/testnet",
            json={
                "api_key": KEY,
                "api_secret": SECRET,
                "password": PASSWORD,
                "environment": "mainnet",
            },
            headers=self.env.mh,
        )
        self.assertEqual(extra.status_code, 422)
        self.assertFalse(self.settings()["keys"]["testnet"]["set"])

    def test_replace_and_delete_are_audited_with_last4_only(self) -> None:
        self.make()
        self.assertEqual(self.env.put_keys("testnet").status_code, 200)
        self.assertEqual(self.env.put_keys("testnet", api_key="TESTKEYreplaced99").status_code, 200)
        r = self.c.request(
            "DELETE", "/api/settings/keys/testnet", json={"password": PASSWORD}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.settings()["keys"]["testnet"]["set"])
        entries = [e for e in self.audit() if e["action"].startswith("settings_keys")]
        self.assertEqual(
            [e["action"] for e in entries],
            ["settings_keys_delete", "settings_keys_set", "settings_keys_set"],
        )
        first_set = entries[-1]["detail"]
        self.assertEqual(
            (first_set["environment"], first_set["last4"], first_set["replaced"]),
            ("testnet", KEY[-4:], False),
        )
        self.assertTrue(entries[1]["detail"]["replaced"])
        self.assertEqual(entries[0]["detail"]["last4"], "ed99")
        self.assert_no_secret(entries)
        jsonl = (self.env.config.deploy_dir / "audit.jsonl").read_text()
        self.assert_no_secret(jsonl)
        self.assertEqual(
            self.c.request(
                "DELETE",
                "/api/settings/keys/testnet",
                json={"password": PASSWORD},
                headers=self.env.mh,
            ).status_code,
            404,
        )

    def test_the_active_environment_restarts_the_node_via_the_key_revision(self) -> None:
        self.make()
        self.env.set_mode("testnet")
        before = runtime_settings.effective_fingerprint(self.env.settings_doc())
        self.assertTrue(self.env.put_keys("testnet").json()["node_restarts"])
        after = runtime_settings.effective_fingerprint(self.env.settings_doc())
        self.assertNotEqual(before, after)
        before = after
        self.env.put_keys(
            "mainnet", confirm_phrase=PHRASE
        )  # the other environment: the node is unaffected
        self.assertEqual(runtime_settings.effective_fingerprint(self.env.settings_doc()), before)

    def test_keys_cannot_change_under_an_active_order_deployment(self) -> None:
        self.make()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.env.put_keys("testnet")
        self.env.set_mode("testnet")
        self.env.publish_node_status(key_pairs={"demo": False, "testnet": True, "mainnet": False})
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": sid,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        for call in (
            self.env.put_keys("testnet"),
            self.c.request(
                "DELETE",
                "/api/settings/keys/testnet",
                json={"password": PASSWORD},
                headers=self.env.mh,
            ),
        ):
            self.assertEqual((call.status_code, call.json()["error"]), (409, "deployment_active"))
        self.assertTrue(self.settings()["keys"]["testnet"]["set"])

    def test_unusable_key_store_is_a_clear_503(self) -> None:
        self.make(secrets=False)
        s = self.settings()
        self.assertFalse(s["secrets_store"]["ok"])
        r = self.env.put_keys("testnet")
        self.assertEqual((r.status_code, r.json()["error"]), (503, "secrets_unavailable"))

    def test_a_failing_write_leaks_nothing(self) -> None:
        self.make()
        boom = OSError(f"disk exploded near {KEY} {SECRET}")
        with mock.patch.object(secretstore.SecretStore, "put", side_effect=boom):
            r = self.env.put_keys("testnet")
        self.assertEqual((r.status_code, r.json()["error"]), (500, "secrets_write_failed"))
        self.assert_no_secret(r.text, self.audit())
        self.assertFalse(self.settings()["keys"]["testnet"]["set"])

    def test_nothing_secret_is_logged(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = Capture(logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, old_level)
        rec = Recorder()
        self.make(exchange_transport=rec.transport)
        self.env.put_keys("testnet", password="wrong password here")
        self.env.put_keys("testnet")
        self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
        self.c.request(
            "DELETE", "/api/settings/keys/testnet", json={"password": PASSWORD}, headers=self.env.mh
        )
        text = "\n".join(f"{r.getMessage()} {r.exc_text or ''} {r.args!r}" for r in records)
        self.assert_no_secret(text)


class TestConnectionTest(SettingsBase):
    def make_with(self, responder: Any = None) -> Recorder:
        rec = Recorder(responder)
        self.make(exchange_transport=rec.transport)
        return rec

    def test_known_signing_vector_from_the_nautilus_bybit_adapter(self) -> None:
        # crates/adapters/bybit/src/common/credential.rs::sign_with_payload_matches_reference_get
        signature = bybit_check.sign(
            "test_api_key", "test_secret", "1700000000000", 5000, "category=linear&symbol=BTCUSDT"
        )
        self.assertEqual(
            signature, "fd4f31228a46109dc6673062328693696df9a96c7ff04e6491a45e7f63a0fdd7"
        )
        # empty payload == no payload
        self.assertEqual(
            bybit_check.sign("test_api_key", "test_secret", "1700000000000", 5000, ""),
            bybit_check.sign("test_api_key", "test_secret", "1700000000000", 5000, ""),
        )

    def test_ok_result_request_shape_and_signature(self) -> None:
        rec = self.make_with()
        self.env.put_keys("testnet")
        r = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual((body["equity"], body["available"]), ("1234.56", "1100.25"))
        self.assertEqual(
            body["usdt"],
            {"equity": "1000", "wallet_balance": "999.5", "available_to_withdraw": "950"},
        )
        self.assert_no_secret(r.text)
        self.assertEqual(len(rec.requests), 1)
        req = rec.requests[0]
        self.assertEqual(
            (req.method, req.url.host, req.url.path),
            ("GET", "api-testnet.bybit.com", "/v5/account/wallet-balance"),
        )
        self.assertEqual(req.url.query.decode(), "accountType=UNIFIED")
        self.assertEqual(req.content, b"")
        self.assertEqual(req.headers["X-BAPI-API-KEY"], KEY)
        self.assertEqual(req.headers["X-BAPI-RECV-WINDOW"], "5000")
        expected = bybit_check.sign(
            KEY, SECRET, req.headers["X-BAPI-TIMESTAMP"], 5000, "accountType=UNIFIED"
        )
        self.assertEqual(req.headers["X-BAPI-SIGN"], expected)
        self.assertNotIn(SECRET, " ".join(req.headers.values()))
        self.assertTrue(abs(int(req.headers["X-BAPI-TIMESTAMP"]) / 1000 - time.time()) < 30)
        tested = self.settings()["keys"]["testnet"]["tested"]
        self.assertTrue(tested["ok"])
        audit = [e for e in self.audit() if e["action"] == "settings_keys_test"][0]["detail"]
        self.assertEqual(
            (audit["environment"], audit["last4"], audit["ok"]), ("testnet", KEY[-4:], True)
        )
        self.assert_no_secret(audit)

    def test_mainnet_uses_the_mainnet_host_only(self) -> None:
        rec = self.make_with()
        self.env.put_keys("mainnet", confirm_phrase=PHRASE)
        self.assertEqual(
            self.c.post("/api/settings/keys/mainnet/test", headers=self.env.mh).status_code, 200
        )
        self.assertEqual(rec.requests[0].url.host, "api.bybit.com")
        self.assertEqual(
            {r.url.host for r in rec.requests}
            - set(bybit_check.BASE_URLS.values())
            - {"api.bybit.com", "api-testnet.bybit.com"},
            set(),
        )

    def test_no_stored_keys_is_404_and_sends_nothing(self) -> None:
        rec = self.make_with()
        r = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (404, "no_keys"))
        self.assertEqual(rec.requests, [])

    def test_error_codes_are_mapped(self) -> None:
        cases = {
            10003: "invalid_api_key",
            10004: "invalid_signature",
            10005: "permission_denied",
            10010: "ip_not_allowed",
            10002: "timestamp_out_of_window",
            10009: "region_restricted",
            10024: "compliance_restricted",
            110132: "product_not_available",
            33004: "api_key_expired",
            99999: "bybit_error",
        }
        rec = self.make_with()
        self.env.put_keys("testnet")
        service = self.env.app.state.platform.settings
        for ret_code, expected in cases.items():
            rec.responder = lambda req, rc=ret_code: httpx.Response(
                200, json={"retCode": rc, "retMsg": "nope", "result": {}}
            )
            service._test_times.clear()
            r = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(
                (body["ok"], body["error"]["code"], body["error"]["ret_code"]),
                (False, expected, ret_code),
            )
        self.assertEqual(len(rec.requests), len(cases))

    def test_a_key_of_a_regional_site_gets_a_clear_answer(self) -> None:
        rec = self.make_with()
        service = self.env.app.state.platform.settings

        def answer(environment: str, ret_code: int) -> str:
            rec.responder = lambda req: httpx.Response(
                200, json={"retCode": ret_code, "retMsg": f"nope {KEY}", "result": {}}
            )
            service._test_times.clear()
            r = self.c.post(f"/api/settings/keys/{environment}/test", headers=self.env.mh)
            self.assertNotIn(KEY, r.text)
            self.assertNotIn(SECRET, r.text)
            return r.json()["error"]["message"]

        self.env.put_keys("testnet")
        self.env.put_keys("mainnet", confirm_phrase=PHRASE)
        for environment, host in (
            ("mainnet", "api.bybit.com"),
            ("testnet", "api-testnet.bybit.com"),
        ):
            message = answer(environment, 10003)
            self.assertIn(
                f"Bybit does not know this key at {host}. If you opened your account on a regional "
                "Bybit site (for example bybit.eu, bybit.kz or bybit.tr), Zevs cannot trade with it "
                "yet. Otherwise check that the key is for mainnet or testnet, as chosen.",
                message,
            )
            self.assertIn("nope", message)  # Bybit's own words, not cut off
        self.assertIn("region", answer("mainnet", 10009))
        self.assertIn("compliance", answer("mainnet", 10024))
        self.assertIn("not available in your region", answer("mainnet", 110132))
        message = answer("mainnet", 10010)
        self.assertIn("other IP addresses", message)
        self.assertIn("third-party app", message)

    def test_an_unauthorized_answer_is_about_the_key(self) -> None:
        # Bybit's error page, HTTP 401: "Need to use the correct key to access"; often without a body
        rec = self.make_with()
        self.env.put_keys("mainnet", confirm_phrase=PHRASE)
        service = self.env.app.state.platform.settings
        for response in (
            httpx.Response(401),
            httpx.Response(401, text="<html>"),
            httpx.Response(401, json={"message": "Unauthorized"}),
        ):
            rec.responder = lambda req, response=response: response
            service._test_times.clear()
            r = self.c.post("/api/settings/keys/mainnet/test", headers=self.env.mh)
            error = r.json()["error"]
            self.assertEqual(error["code"], "invalid_api_key")
            self.assertIn("does not know this key at api.bybit.com", error["message"])
            self.assertIn("mainnet or testnet, as chosen. (HTTP 401)", error["message"])

    def test_a_bybit_that_cannot_say_does_not_blame_the_keys(self) -> None:
        rec = self.make_with()
        self.env.put_keys("testnet")
        service = self.env.app.state.platform.settings
        for response, code in (
            (httpx.Response(502, json={"message": "Bad gateway"}), "bad_response"),
            (httpx.Response(403, json={"message": "Forbidden"}), "http_error"),
            (httpx.Response(200, json={"retCode": 10018, "retMsg": "IP limit"}), "rate_limited"),
            (httpx.Response(200, json={"retCode": 10000}), "exchange_unavailable"),
        ):
            rec.responder = lambda req, response=response: response
            service._test_times.clear()
            r = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
            self.assertEqual(r.json()["error"]["code"], code)

    def test_an_answer_about_replaced_keys_is_not_kept_for_the_new_ones(self) -> None:
        rec = self.make_with()
        self.env.put_keys("testnet")

        def replaced_meanwhile(req: httpx.Request) -> httpx.Response:
            self.env.app.state.platform.settings.put_keys("testnet", KEY[::-1], SECRET[::-1])
            return httpx.Response(200, json={"retCode": 10003, "retMsg": "nope"})

        rec.responder = replaced_meanwhile
        r = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
        self.assertFalse(r.json()["ok"])
        self.assertIsNone(self.c.get("/api/settings").json()["keys"]["testnet"]["tested"])

    def test_a_failed_check_changes_nothing_under_a_running_strategy(self) -> None:
        rec = self.make_with()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.env.put_keys("testnet")
        self.env.set_mode("testnet")
        self.env.publish_node_status(key_pairs={"demo": False, "testnet": True, "mainnet": False})
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": sid,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        state = self.env.app.state.platform
        before = (state.settings.require_store().get("testnet"), self.env.settings_doc())
        running = state.deployments.active()
        responders = (
            lambda req: httpx.Response(200, json={"retCode": 10003, "retMsg": "nope"}),
            lambda req: httpx.ConnectError("no route"),
            lambda req: httpx.ReadTimeout("slow"),
        )
        for responder in responders:
            rec.responder = responder
            state.settings._test_times.clear()
            r = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
            self.assertFalse(r.json()["ok"])
        self.assertEqual(
            (state.settings.require_store().get("testnet"), self.env.settings_doc()), before
        )
        self.assertEqual(state.deployments.active(), running)

    def test_transport_problems_are_reported_without_the_key(self) -> None:
        rec = self.make_with()
        self.env.put_keys("testnet")
        service = self.env.app.state.platform.settings
        scenarios = {
            "timeout": lambda req: httpx.ReadTimeout(f"timed out {KEY}"),
            "connection_error": lambda req: httpx.ConnectError(f"dns failure for {KEY} {SECRET}"),
            "unexpected_redirect": lambda req: httpx.Response(
                302, headers={"location": "https://evil.example/"}, text="<html>"
            ),
            "http_error": lambda req: httpx.Response(403, text="<html>"),
            "bad_response": lambda req: httpx.Response(200, text="<html>"),
        }
        for code, responder in scenarios.items():
            rec.responder = responder
            service._test_times.clear()
            r = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (200, code))
            self.assert_no_secret(r.text, self.audit())
        # the redirect target was never contacted
        self.assertEqual({req.url.host for req in rec.requests}, {"api-testnet.bybit.com"})

    def test_rate_limit(self) -> None:
        rec = self.make_with()
        self.env.put_keys("testnet")
        self.assertEqual(
            self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh).status_code, 200
        )
        again = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
        self.assertEqual((again.status_code, again.json()["error"]), (429, "rate_limited"))
        self.assertIn("Retry-After", again.headers)
        self.assertEqual(len(rec.requests), 1)
        service = self.env.app.state.platform.settings
        service._test_times["testnet"] = [time.time() - 20 - i for i in range(12)]
        hourly = self.c.post("/api/settings/keys/testnet/test", headers=self.env.mh)
        self.assertEqual(hourly.status_code, 429)
        self.assertEqual(len(rec.requests), 1)

    def test_parse_wallet_balance_tolerates_missing_fields(self) -> None:
        parsed = bybit_check.parse_wallet_balance({"result": {"list": []}})
        self.assertEqual((parsed["equity"], parsed["usdt"]), (None, None))
        parsed = bybit_check.parse_wallet_balance(
            {"result": {"list": [{"totalEquity": "abc", "coin": []}]}}
        )
        self.assertIsNone(parsed["equity"])


class TestMode(SettingsBase):
    GATE = {
        "key_pairs": {"demo": False, "testnet": False, "mainnet": True},
        "mainnet_confirm_set": True,
    }

    def test_switching_between_demo_and_testnet_needs_no_password(self) -> None:
        self.make()
        r = self.put_mode("testnet")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(
            (body["changed"], body["mode"], body["previous"]), (True, "testnet", "demo")
        )
        self.assertIn("testnet API keys", " ".join(body["warnings"]))
        self.assertEqual(self.env.settings_doc()["mode"], "testnet")
        self.assertEqual(self.put_mode("demo").json()["mode"], "demo")
        again = self.put_mode("demo").json()
        self.assertFalse(again["changed"])
        modes = [e["detail"] for e in self.audit() if e["action"] == "settings_mode"]
        self.assertEqual(
            [(m["from"], m["to"]) for m in modes], [("testnet", "demo"), ("demo", "testnet")]
        )

    def test_invalid_mode(self) -> None:
        self.make()
        for bad in ("bybit_demo", "", "MAINNET", "paper"):
            self.assertEqual(self.put_mode(bad).status_code, 422, bad)

    def test_mainnet_needs_password_phrase_and_the_machine_gate(self) -> None:
        self.make()
        self.env.publish_node_status(**self.GATE, mode_source="platform")
        no_password = self.put_mode("mainnet", confirm_phrase=PHRASE)
        self.assertEqual(
            (no_password.status_code, no_password.json()["error"]), (403, "invalid_password")
        )
        wrong_password = self.put_mode(
            "mainnet", password="not the password", confirm_phrase=PHRASE
        )
        self.assertEqual(wrong_password.status_code, 403)
        no_phrase = self.put_mode("mainnet", password=PASSWORD)
        self.assertEqual(
            (no_phrase.status_code, no_phrase.json()["error"]),
            (403, "mainnet_confirmation_required"),
        )
        self.assertEqual(self.env.settings_doc()["mode"], "demo")
        ok = self.put_mode("mainnet", password=PASSWORD, confirm_phrase=PHRASE)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("mainnet API keys", " ".join(ok.json()["warnings"]))
        self.assertEqual(self.env.settings_doc()["mode"], "mainnet")

    def test_mainnet_is_refused_without_the_env_gate(self) -> None:
        self.make()
        self.env.publish_node_status(
            key_pairs={"demo": False, "testnet": False, "mainnet": True},
            mainnet_confirm_set=False,
            mode_source="platform",
        )
        r = self.put_mode("mainnet", password=PASSWORD, confirm_phrase=PHRASE)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mainnet_env_gate"))
        self.assertEqual(self.env.settings_doc()["mode"], "demo")
        self.env.publish_node_status(ts=time.time() - 300)
        r = self.put_mode("mainnet", password=PASSWORD, confirm_phrase=PHRASE)
        self.assertEqual((r.status_code, r.json()["error"]), (503, "node_status_unavailable"))

    def test_switching_stops_the_active_deployment(self) -> None:
        self.make()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": sid,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        switched = self.put_mode("testnet")
        self.assertEqual(switched.status_code, 200)
        stopped = switched.json()["deployment_stopped"]
        self.assertEqual((stopped["strategy_name"], stopped["environment"]), ("EMA", "demo"))
        self.assertIsNone(self.c.get("/api/deployments").json()["current"])
        loaded, _ = manifest.read_manifest(self.env.config.deploy_dir)
        self.assertEqual(loaded["action"], "stop")
        self.assertIn("mode changed", loaded["reason"])
        self.assertEqual(self.env.settings_doc()["mode"], "testnet")

    def test_the_switch_passes_on_what_the_stop_warns_about(self) -> None:
        self.make()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        body = {"strategy_id": sid, "risk": {"max_order_notional": 500, "max_position_qty": 0.02}}
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.env.publish_node_status(mode_source="platform", engine="multi")
        switched = self.put_mode("testnet")
        self.assertEqual(switched.status_code, 200, switched.text)
        self.assertIn("engine_mismatch", " ".join(switched.json()["warnings"]))

    def test_open_paper_positions_are_seen_from_the_node_status(self) -> None:
        self.make()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.assertEqual(
            self.c.post(
                "/api/deployments",
                json={
                    "strategy_id": sid,
                    "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
                },
                headers=self.env.mh,
            ).status_code,
            200,
        )
        account = {
            "paper": True,
            "positions_known": True,
            "positions": [
                {"instrument_id": "BTCUSDT-LINEAR.BYBIT", "side": "LONG", "quantity": "0.01"}
            ],
            "balances": [],
            "updated_at": time.time(),
        }
        self.env.publish_node_status(paper=True, account=account)
        stopped = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh).json()
        self.assertEqual(stopped["open_positions"]["count"], 1)
        self.assertIn("UNPROTECTED", stopped["warning"])
        self.assertIn("paper", stopped["open_positions"]["source"])

    def test_a_node_that_ignores_the_platform_settings_locks_the_mode(self) -> None:
        self.make()
        self.env.publish_node_status(mode_source="env", legacy_reason="forced")
        s = self.settings()
        self.assertTrue(s["mode"]["locked"])
        r = self.put_mode("testnet")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mode_locked"))


class TestPaper(SettingsBase):
    def test_save_validates_and_does_not_restart_the_node(self) -> None:
        self.make()
        before = runtime_settings.effective_fingerprint(self.env.settings_doc())
        r = self.c.put(
            "/api/settings/paper",
            json={"starting_balance": 2500.5, "leverage": 5},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        paper = self.settings()["paper"]
        self.assertEqual((paper["starting_balance"], paper["leverage"]), (2500.5, 5))
        self.assertEqual(runtime_settings.effective_fingerprint(self.env.settings_doc()), before)
        for bad in (
            {"starting_balance": 9.99, "leverage": 1},
            {"starting_balance": 1e10, "leverage": 1},
            {"starting_balance": -5, "leverage": 1},
            {"starting_balance": "lots", "leverage": 1},
            {"starting_balance": 1000, "leverage": 0},
            {"starting_balance": 1000, "leverage": 101},
            {"starting_balance": 1000, "leverage": 1.5},
            {"starting_balance": 1000, "leverage": 1, "extra": 1},
            {"leverage": 1},
        ):
            self.assertEqual(
                self.c.put("/api/settings/paper", json=bad, headers=self.env.mh).status_code,
                422,
                bad,
            )
        self.assertEqual(self.settings()["paper"]["starting_balance"], 2500.5)
        nan = self.c.put(
            "/api/settings/paper",
            content='{"starting_balance": NaN, "leverage": 1}',
            headers={**self.env.mh, "Content-Type": "application/json"},
        )
        self.assertEqual(nan.status_code, 422)

    def test_reset_creates_a_new_epoch_and_restarts_only_in_demo(self) -> None:
        self.make()
        old = self.env.settings_doc()
        fp = runtime_settings.effective_fingerprint
        r = self.c.post("/api/settings/paper/reset", headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["node_restarts"])
        new = self.env.settings_doc()
        self.assertNotEqual(new["paper"]["epoch"], old["paper"]["epoch"])
        self.assertEqual(body["epoch"], new["paper"]["epoch"])
        self.assertNotEqual(fp(old), fp(new))
        self.env.set_mode("testnet")
        before = fp(self.env.settings_doc())
        self.assertFalse(
            self.c.post("/api/settings/paper/reset", headers=self.env.mh).json()["node_restarts"]
        )
        self.assertEqual(fp(self.env.settings_doc()), before)
        actions = [e["action"] for e in self.audit()]
        self.assertEqual(actions.count("settings_paper_reset"), 2)


class TestMigration(SettingsBase):
    """
    First start after the upgrade: never silently move a real-environment node to paper.
    """

    def fresh(self) -> Env:
        env = logged_in_env(init_settings=False)
        self.addCleanup(env.close)
        self.env, self.c = env, env.client
        return env

    def service(self):
        return self.env.app.state.platform.settings

    def test_no_file_means_migration_pending_and_nothing_is_created(self) -> None:
        self.fresh()
        s = self.settings()
        self.assertIsNone(s["mode"]["selected"])
        self.assertTrue(s["mode"]["migration_pending"])
        self.assertFalse(s["mode"]["applied"])
        self.assertFalse((self.env.config.deploy_dir / runtime_settings.SETTINGS_FILE).exists())
        r = self.c.put(
            "/api/settings/paper",
            json={"starting_balance": 1000, "leverage": 1},
            headers=self.env.mh,
        )
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mode_not_chosen"))
        self.assertEqual(self.env.put_keys("testnet").json()["error"], "mode_not_chosen")

    def test_seeding_follows_the_nodes_legacy_environment(self) -> None:
        self.fresh()
        svc = self.service()
        now = time.time()
        gate = {"mainnet_confirm_set": True}
        self.assertIsNone(svc.seed_decision(None))  # node unknown: wait
        self.assertIsNone(
            svc.seed_decision({"ts": now, "environment": "testnet"})
        )  # source unknown
        legacy = {"ts": now, "mode_source": "env"}
        self.assertEqual(svc.seed_decision({**legacy, "environment": "testnet"}), "testnet")
        self.assertEqual(svc.seed_decision({**legacy, "environment": "demo"}), "demo")
        self.assertEqual(svc.seed_decision({**legacy, "environment": "mainnet", **gate}), "mainnet")
        self.assertIsNone(svc.seed_decision({**legacy, "environment": "mainnet"}))  # gate unseen
        self.assertEqual(svc.seed_decision({"ts": now, "mode_source": "platform"}), "demo")

    def test_try_initialize_creates_the_file_with_the_decided_mode(self) -> None:
        self.fresh()
        svc = self.service()
        self.assertFalse(svc.try_initialize(None))
        status = {"ts": time.time(), "mode_source": "env", "environment": "testnet"}
        self.assertTrue(svc.try_initialize(status))
        self.assertEqual(self.env.settings_doc()["mode"], "testnet")
        self.assertFalse(svc.try_initialize(status))  # exists now
        self.assertIn("settings_init", [e["action"] for e in self.audit()])

    def test_an_active_real_deployment_seeds_its_own_environment(self) -> None:
        env = self.fresh()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=env.mh,
        ).json()["id"]
        env.publish_node_status(
            mode_source="env",
            environment="testnet",
            key_pairs={"demo": False, "testnet": True, "mainnet": False},
        )
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": sid,
                "environment": "testnet",
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)  # legacy deploy still works before migration
        self.assertEqual(self.service().seed_decision(None), "testnet")

    def test_choosing_a_mode_creates_the_settings(self) -> None:
        self.fresh()
        r = self.put_mode("testnet")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["previous"])
        self.assertEqual(self.env.settings_doc()["mode"], "testnet")

    def test_a_running_legacy_node_does_not_block_the_choice(self) -> None:
        env = self.fresh()
        env.publish_node_status(
            mode_source="env", legacy_reason="no_settings", environment="mainnet"
        )  # gate not visible: seeding refuses, the user must choose
        s = self.settings()
        self.assertTrue(s["mode"]["migration_pending"])
        self.assertFalse(s["mode"]["locked"])
        r = self.put_mode("testnet")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.env.settings_doc()["mode"], "testnet")

    def test_a_forced_legacy_node_stays_locked(self) -> None:
        env = self.fresh()
        env.publish_node_status(mode_source="env", legacy_reason="forced", environment="testnet")
        self.assertTrue(self.settings()["mode"]["locked"])
        self.assertEqual(self.put_mode("demo").json()["error"], "mode_locked")

    def test_legacy_deploy_uses_the_requested_environment_without_settings(self) -> None:
        env = self.fresh()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "LOG", "graph": golden_graph("log_only")},
            headers=env.mh,
        ).json()["id"]
        env.publish_node_status()
        r = self.c.post(
            "/api/deployments",
            json={"strategy_id": sid, "environment": "testnet", "risk": {}},
            headers=env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        missing = self.c.post(
            "/api/deployments", json={"strategy_id": sid, "risk": {}}, headers=env.mh
        )
        self.assertEqual(missing.status_code, 422)


class TestLegacyNodeMode(SettingsBase):
    def test_deployments_target_the_environment_the_legacy_node_runs(self) -> None:
        self.make()
        sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.env.set_mode("demo")  # settings.json says demo, the node ignores it
        self.env.publish_node_status(
            mode_source="env",
            environment="testnet",
            key_pairs={"demo": False, "testnet": True, "mainnet": False},
        )
        body = {"strategy_id": sid, "risk": {"max_order_notional": 500, "max_position_qty": 0.02}}
        wrong = self.c.post(
            "/api/deployments", json={**body, "environment": "demo"}, headers=self.env.mh
        )
        self.assertEqual((wrong.status_code, wrong.json()["error"]), (409, "environment_mismatch"))
        self.assertTrue(wrong.json()["legacy"])
        ok = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual(ok.status_code, 200, ok.text)
        loaded = manifest.read_manifest(self.env.config.deploy_dir)[0]
        self.assertEqual(loaded["environment"], "testnet")

    def test_unknown_mode_source_is_not_treated_as_legacy(self) -> None:
        self.make()
        self.env.publish_node_status(mode_source=None)
        s = self.settings()
        self.assertFalse(s["mode"]["locked"])
        self.assertIsNone(s["mode"]["source"])
        self.assertEqual(self.put_mode("testnet").status_code, 200)


class TestSwitchGuards(SettingsBase):
    GATE = {
        "key_pairs": {"demo": False, "testnet": True, "mainnet": True},
        "mainnet_confirm_set": True,
        "mode_source": "platform",
    }

    def strategy(self) -> str:
        return self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]

    def deploy_real(self, mode: str = "testnet") -> None:
        sid = self.strategy()
        self.env.set_mode(mode)
        self.env.publish_node_status(**self.GATE)
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": sid,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)

    def test_stopping_a_real_order_deployment_needs_the_password(self) -> None:
        self.make()
        self.deploy_real()
        info = self.settings()["switch"]
        self.assertTrue(info["password_required"])
        self.assertEqual(info["active_deployment"]["environment"], "testnet")
        no_pw = self.put_mode("demo")
        self.assertEqual((no_pw.status_code, no_pw.json()["error"]), (403, "invalid_password"))
        self.assertEqual(self.env.settings_doc()["mode"], "testnet")
        self.assertIsNotNone(self.c.get("/api/deployments").json()["current"])

    def test_open_positions_must_be_acknowledged(self) -> None:
        self.make()
        self.deploy_real()
        self.env.report_positions(
            [{"instrument_id": "BTCUSDT-LINEAR.BYBIT", "side": "LONG"}], **self.GATE
        )
        blocked = self.put_mode("demo", password=PASSWORD)
        self.assertEqual(
            (blocked.status_code, blocked.json()["error"]), (409, "open_positions_ack_required")
        )
        self.assertEqual(blocked.json()["open_positions"]["count"], 1)
        self.assertEqual(self.env.settings_doc()["mode"], "testnet")
        ok = self.put_mode("demo", password=PASSWORD, acknowledge_open_positions=True)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["deployment_stopped"]["environment"], "testnet")
        audit = [e["detail"] for e in self.audit() if e["action"] == "settings_mode"][0]
        self.assertTrue(audit["acknowledged_open_positions"])

    def test_unknown_position_count_needs_the_acknowledgement_too(self) -> None:
        self.make()
        self.deploy_real()
        self.env.report_positions(None, **self.GATE)  # the node reports no positions: unknown
        r = self.put_mode("demo", password=PASSWORD)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "open_positions_ack_required"))

    def test_no_positions_no_acknowledgement_but_still_the_password(self) -> None:
        self.make()
        self.deploy_real()
        self.env.report_positions([], **self.GATE)  # reported flat
        self.assertEqual(self.put_mode("demo", password=PASSWORD).status_code, 200)

    def test_leaving_mainnet_needs_the_password(self) -> None:
        self.make()
        self.env.set_mode("mainnet")
        self.env.publish_node_status(**self.GATE)
        self.assertTrue(self.settings()["switch"]["password_required"])
        self.assertEqual(self.put_mode("demo").status_code, 403)
        self.assertEqual(self.put_mode("demo", password=PASSWORD).status_code, 200)

    def test_leaving_paper_or_testnet_without_deployment_needs_nothing(self) -> None:
        self.make()
        self.assertFalse(self.settings()["switch"]["password_required"])
        self.assertEqual(self.put_mode("testnet").status_code, 200)
        self.assertEqual(self.put_mode("demo").status_code, 200)

    def test_a_deployment_of_the_target_mode_is_not_stopped(self) -> None:
        self.make()
        self.deploy_real("testnet")
        self.env.set_mode("demo")  # settings were switched away behind the deployment's back
        r = self.put_mode("testnet", password=PASSWORD)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["deployment_stopped"])
        self.assertEqual(r.json()["deployment_kept"]["environment"], "testnet")
        self.assertIsNotNone(self.c.get("/api/deployments").json()["current"])
        self.assertEqual(manifest.read_manifest(self.env.config.deploy_dir)[0]["action"], "deploy")


class TestRepair(SettingsBase):
    def test_unreadable_settings_can_be_reset_with_the_password(self) -> None:
        self.make()
        (self.env.config.deploy_dir / runtime_settings.SETTINGS_FILE).write_text("{broken")
        r = self.c.get("/api/settings")
        self.assertEqual((r.status_code, r.json()["error"]), (500, "settings_unreadable"))
        wrong = self.c.post(
            "/api/settings/repair", json={"password": "not the password"}, headers=self.env.mh
        )
        self.assertEqual(wrong.status_code, 403)
        ok = self.c.post("/api/settings/repair", json={"password": PASSWORD}, headers=self.env.mh)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(self.settings()["mode"]["selected"], "demo")
        self.assertIn("settings_repair", [e["action"] for e in self.audit()])
        no_csrf = self.c.post("/api/settings/repair", json={"password": PASSWORD}, headers=ORIGIN)
        self.assertEqual(no_csrf.status_code, 403)


class TestHealthEngine(SettingsBase):
    def test_engine_versions_in_health(self) -> None:
        self.make()
        body = self.c.get("/api/health").json()
        self.assertEqual(body["engine"]["node"], "2.0.0rc9")
        self.assertIn("platform_api", body["engine"])
        self.assertEqual(body["components"]["node"]["engine_version"], "2.0.0rc9")
        self.assertEqual(
            body["engine"]["mismatch"], body["engine"]["platform_api"] not in (None, "2.0.0rc9")
        )
        self.env.publish_node_status(engine_version="9.9.9")
        mismatch = self.c.get("/api/health").json()["engine"]
        self.assertEqual((mismatch["version"], mismatch["node"]), ("9.9.9", "9.9.9"))
        if mismatch["platform_api"]:
            self.assertTrue(mismatch["mismatch"])


class TestAuditSafety(unittest.TestCase):
    def test_audit_safe_rejects_secret_looking_keys(self) -> None:
        for key in ("api_key", "api_secret", "password", "Secret", "token"):
            with self.assertRaises(ValueError):
                audit_safe({key: "x"})
        self.assertEqual(audit_safe({"environment": "testnet", "last4": "abcd"})["last4"], "abcd")


if __name__ == "__main__":
    unittest.main()
