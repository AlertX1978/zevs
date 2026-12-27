"""
Patch D73, part A: live candle recording on the Settings screen (`PUT /api/settings/market-data/recording`
and the `recording` part of `GET /api/settings/market-data`).

The API never reads `.env`: it learns the defaults from the node's published status. A save never restarts the
node (the keys are not part of the settings fingerprint), needs no password and is audited.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

from platform_api import market_data, nodes, runtime_settings

from .helpers import ORIGIN
from .test_two_nodes import TwoNodes

URL = "/api/settings/market-data"
PUT_URL = "/api/settings/market-data/recording"
ENV = {"enabled": True, "bar_spec": "1-MINUTE-LAST", "second_bars": True}


def node_recording(
    enabled: bool = True,
    bar_spec: str = "1-MINUTE-LAST",
    second_bars: bool = True,
    env_default: dict[str, Any] | None = ENV,
    **more: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "enabled": enabled,
        "bar_spec": bar_spec,
        "bar_types": [],
        "second_candles": {"enabled": enabled, "feature_enabled": second_bars, "intervals": {}},
        **more,
    }
    if env_default is not None:
        record["env_default"] = env_default
    return record


class Recording(TwoNodes):
    def setUp(self) -> None:
        super().setUp()
        self.publish()

    def publish(self, **kw: Any) -> None:
        self.demo(record_bars=node_recording(**kw))

    def put(self, body: dict[str, Any], headers: dict[str, str] | None = None):
        return self.c.put(PUT_URL, json=body, headers=self.env.mh if headers is None else headers)

    def view(self) -> dict[str, Any]:
        r = self.c.get(URL)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["recording"]

    def stored(self) -> dict[str, Any]:
        loaded = runtime_settings.read_settings(self.demo_dir)
        assert loaded is not None
        return loaded[0]

    def audit(self) -> list[dict[str, Any]]:
        rows = self.env.app.state.platform.db.list_audit(500)
        return [r for r in rows if r["action"] == "settings_recording"]


class TestTheView(Recording):
    def test_with_nothing_stored_the_values_are_the_defaults_the_node_published(self) -> None:
        self.publish(enabled=False, env_default={**ENV, "enabled": False})
        rec = self.view()
        self.assertEqual(rec["stored"], {"enabled": None, "bar_spec": None, "second_bars": None})
        self.assertEqual(
            rec["effective"], {"enabled": False, "bar_spec": "1-MINUTE-LAST", "second_bars": True}
        )
        self.assertEqual(set(rec["sources"].values()), {"env"})
        self.assertEqual(
            rec["running"], {"enabled": False, "bar_spec": "1-MINUTE-LAST", "second_bars": True}
        )
        self.assertFalse(rec["pending"])
        self.assertEqual(rec["waiting"], {})
        self.assertEqual(rec["applies"], "next_start")
        self.assertIn("1-MINUTE-LAST", rec["bar_specs"])
        self.assertIn("1-DAY-LAST", rec["bar_specs"])
        self.assertNotIn("2-MINUTE-LAST", rec["bar_specs"])

    def test_a_saved_value_that_the_node_does_not_run_yet_is_waiting(self) -> None:
        self.assertEqual(self.put({"enabled": False, "bar_spec": "5-MINUTE-LAST"}).status_code, 200)
        rec = self.view()
        self.assertTrue(rec["pending"])
        self.assertEqual(rec["waiting"], {"enabled": False, "bar_spec": "5-MINUTE-LAST"})
        self.assertEqual(rec["running"]["enabled"], True)
        self.assertEqual(rec["effective"]["enabled"], False)
        # the node starts with it: nothing waits any more
        self.publish(enabled=False, bar_spec="5-MINUTE-LAST")
        rec = self.view()
        self.assertFalse(rec["pending"])
        self.assertEqual(rec["sources"]["enabled"], "settings")
        self.assertEqual(rec["sources"]["second_bars"], "env")

    def test_a_node_of_older_code_publishes_no_defaults(self) -> None:
        self.publish(env_default=None)
        rec = self.view()
        self.assertIsNone(rec["env_default"])
        self.assertEqual(rec["effective"], {"enabled": None, "bar_spec": None, "second_bars": None})
        self.assertFalse(rec["pending"])  # nothing can be said to differ
        self.assertEqual(rec["running"]["bar_spec"], "1-MINUTE-LAST")
        self.assertEqual(self.put({"bar_spec": "1-HOUR-LAST"}).status_code, 200)
        rec = self.view()
        self.assertEqual(rec["effective"]["bar_spec"], "1-HOUR-LAST")
        self.assertTrue(rec["pending"])

    def test_no_node_status_at_all(self) -> None:
        self.env.redis.values.pop(self.cfg.node_status_key, None)
        rec = self.view()
        self.assertIsNone(rec["running"])
        self.assertIsNone(rec["env_default"])
        self.assertFalse(rec["pending"])

    def test_a_malformed_stored_value_falls_back_to_the_default_and_is_reported(self) -> None:
        path = self.demo_dir / runtime_settings.SETTINGS_FILE
        raw = json.loads(path.read_text())
        raw["recording"] = {"enabled": "yes", "bar_spec": "5-MINUTE-LAST"}
        path.write_text(json.dumps(raw))
        rec = self.view()
        self.assertEqual(rec["effective"]["enabled"], True)  # the default
        self.assertEqual(rec["effective"]["bar_spec"], "5-MINUTE-LAST")
        self.assertEqual(len(rec["problems"]), 1)
        self.assertIn("enabled", rec["problems"][0])

    def test_the_api_decides_with_the_one_function_and_never_reads_the_environment(self) -> None:
        source = inspect.getsource(market_data)
        self.assertNotIn("os.environ", source)
        self.assertNotIn("getenv", source)
        self.assertIn("runtime_settings.recording_effective", source)
        # the view equals what the node's own function says for the same inputs
        self.assertEqual(self.put({"enabled": False}).status_code, 200)
        expected = runtime_settings.recording_effective(ENV, self.stored())
        rec = self.view()
        self.assertEqual(
            rec["effective"], {k: expected[k] for k in runtime_settings.RECORDING_KEYS}
        )


class TestAnOldWebAgainstTheNewApi(Recording):
    def test_every_field_an_old_page_reads_is_still_there_and_the_new_one_is_extra(self) -> None:
        doc = self.c.get(URL).json()
        old = {
            "pending",
            "intervals",
            "live_interval",
            "retention",
            "instruments",
            "record",
            "node",
            "recorder",
            "restart",
            "notes",
        }
        self.assertTrue(old <= set(doc), old - set(doc))
        self.assertEqual(
            set(doc["node"]), {"available", "recording", "second_candles_enabled", "applied"}
        )
        self.assertTrue(doc["node"]["recording"])  # the running node's own state, as before
        self.assertIn("recording", doc)

    def test_an_old_market_data_save_still_works_and_keeps_the_recording_section(self) -> None:
        self.put({"enabled": False})
        r = self.c.put(URL, json={"second_intervals": {}, "retention_days": 9}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.stored()["recording"], {"enabled": False})


class TestTheSave(Recording):
    def test_it_stores_only_what_was_sent_and_audits_it(self) -> None:
        r = self.put({"enabled": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["changed"], r.json()["node_restarts"]), (True, False))
        self.assertEqual(self.stored()["recording"], {"enabled": False})
        r = self.put({"bar_spec": " 15-minute-last "})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            self.stored()["recording"], {"enabled": False, "bar_spec": "15-MINUTE-LAST"}
        )
        rows = self.audit()
        self.assertEqual(len(rows), 2)
        self.assertFalse(
            json.loads(
                rows[0]["detail"]
                if isinstance(rows[0]["detail"], str)
                else json.dumps(rows[0]["detail"])
            )["node_restarts"]
        )

    def test_it_never_changes_what_the_supervisor_watches(self) -> None:
        before = runtime_settings.effective_fingerprint(self.stored(), environment="demo", env={})
        for body in (
            {"enabled": False},
            {"bar_spec": "1-HOUR-LAST"},
            {"second_bars": False},
            {"reset": True},
        ):
            self.assertEqual(self.put(body).status_code, 200)
            after = runtime_settings.effective_fingerprint(
                self.stored(), environment="demo", env={}
            )
            self.assertEqual(after, before, body)
        self.assertEqual(
            runtime_settings.read_fingerprint(self.demo_dir, environment="demo", env={}), before
        )

    def test_null_goes_back_to_the_default_for_that_key_and_reset_clears_all(self) -> None:
        self.put({"enabled": False, "bar_spec": "5-MINUTE-LAST", "second_bars": False})
        self.assertEqual(self.put({"enabled": None}).status_code, 200)
        self.assertEqual(
            self.stored()["recording"], {"bar_spec": "5-MINUTE-LAST", "second_bars": False}
        )
        self.assertEqual(self.put({"reset": True}).status_code, 200)
        self.assertNotIn("recording", self.stored())

    def test_the_same_value_again_writes_and_audits_nothing(self) -> None:
        self.put({"enabled": False})
        before = (self.demo_dir / runtime_settings.SETTINGS_FILE).read_bytes()
        r = self.put({"enabled": False})
        self.assertEqual((r.status_code, r.json()["changed"]), (200, False))
        self.assertEqual((self.demo_dir / runtime_settings.SETTINGS_FILE).read_bytes(), before)
        self.assertEqual(len(self.audit()), 1)
        self.assertEqual(self.put({}).json()["changed"], False)

    def test_strict_bodies(self) -> None:
        bad_bodies: list[dict[str, Any]] = [
            {"enabled": "true"},
            {"enabled": 1},
            {"second_bars": "no"},
            {"bar_spec": "2-MINUTE-LAST"},
            {"bar_spec": "1-SECOND-LAST"},
            {"bar_spec": "nonsense"},
            {"bar_spec": ""},
            {"bar_spec": 5},
            {"bar_spec": "x" * 200},
            {"colour": "red"},
            {"reset": "yes"},
        ]
        for body in bad_bodies:
            r = self.put(body)
            self.assertIn(r.status_code, (400, 422), (body, r.text))
        self.assertNotIn("recording", self.stored())
        self.assertEqual(self.audit(), [])
        r = self.put({"bar_spec": "7-HOUR-LAST"})
        self.assertEqual((r.status_code, r.json()["error"]), (422, "bad_recording"))

    def test_session_csrf_and_origin_are_needed(self) -> None:
        body = {"enabled": False}
        no_csrf = self.c.put(PUT_URL, json=body, headers=ORIGIN)
        bad_csrf = self.c.put(PUT_URL, json=body, headers={**ORIGIN, "X-CSRF-Token": "nope"})
        evil = self.c.put(
            PUT_URL,
            json=body,
            headers={"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf},
        )
        for response in (no_csrf, bad_csrf, evil):
            self.assertEqual(response.status_code, 403)
        self.assertNotIn("recording", self.stored())

    def test_it_needs_a_session(self) -> None:
        from .helpers import Env

        env = Env()
        self.addCleanup(env.close)
        self.assertEqual(
            env.client.put(PUT_URL, json={"enabled": False}, headers=ORIGIN).status_code, 401
        )

    def test_a_save_leaves_the_other_market_data_values_alone(self) -> None:
        self.put({"enabled": False})
        doc = self.stored()
        self.assertNotIn("market_data", doc)
        self.assertEqual(doc["mode"], "demo")


class TestTheMainnetNodeIsLeftAlone(Recording):
    def mainnet_doc(self) -> dict[str, Any]:
        loaded = runtime_settings.read_settings(self.main_dir)
        assert loaded is not None
        return loaded[0]

    def test_the_mirror_never_carries_the_section_and_the_file_does_not_change(self) -> None:
        before = (self.main_dir / runtime_settings.SETTINGS_FILE).read_bytes()
        self.assertEqual(self.put({"enabled": False, "bar_spec": "1-HOUR-LAST"}).status_code, 200)
        self.assertNotIn("recording", self.mainnet_doc())
        self.assertEqual((self.main_dir / runtime_settings.SETTINGS_FILE).read_bytes(), before)

    def test_the_derived_document_has_no_recording_even_when_the_source_has_it(self) -> None:
        main = {**self.stored(), "recording": {"enabled": True}}
        doc = nodes.mainnet_settings_document(main, "mainnet")
        self.assertNotIn("recording", doc)
        self.assertNotIn("recording_problems", doc)

    def test_a_save_made_by_the_market_data_form_keeps_the_section(self) -> None:
        self.put({"enabled": False})
        r = self.c.put(
            URL,
            json={"second_intervals": {}, "retention_days": 9},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.stored()["recording"], {"enabled": False})
        self.assertEqual(self.stored()["market_data"]["retention_days"], 9)


class TestTheChecksAndTexts(Recording):
    def test_the_deploy_check_points_at_settings_and_not_at_the_env_file(self) -> None:
        text = (
            Path(inspect.getsourcefile(market_data) or "")
            .parent.joinpath("deployments.py")
            .read_text()
        )
        i = text.index("def _second_bars")
        body = text[i : text.index("def _effective_leverage", i)]
        self.assertNotIn(".env", body)
        self.assertNotIn("RECORD_BARS", body)
        self.assertNotIn("RECORD_SECOND_BARS", body)
        self.assertIn("Settings (Market data, Recording)", body)

    def test_the_recording_page_note_points_at_settings(self) -> None:
        r = self.c.get("/api/data/recording")
        self.assertEqual(r.status_code, 200, r.text)
        note = r.json()["note"]
        self.assertNotIn(".env", note)
        self.assertNotIn("RECORD_BARS", note)
        self.assertIn("Settings", note)
