"""
A deploy request with `flatten_only` only closes a position: it is never refused for a reason that
does not matter for closing. The node needs no other coin, no extra ability and no second candles for
it: the strategy closes on the next price of the traded coin.
"""

from __future__ import annotations

import hashlib
import json
import unittest
from unittest import mock

from platform_api.compiler import kronos

from .d45_graphs import ETH
from .helpers import setUpModule  # noqa: F401 - the socket guard
from .test_d45c_deploy import Base45c
from .test_d73_round2_api import Round2
from .test_inputs_api import input_graph
from .test_multi_deployments import RISK, MultiBase
from .test_multi_instrument_deployments import ADA, BTC, MultiInstrumentBase
from .test_second_intervals import IID


class TestAnExitNeedsNoAbilityAndNoOtherCoin(Base45c):
    def exit_is_taken(self, sid: str) -> None:
        r = self.post(sid, flatten_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["deployment"]["flatten_only"])

    def test_a_node_without_the_capability(self) -> None:
        sid = self.feed_strategy()
        self.env.publish_node_status(key_pairs=self.keys)
        self.refused(self.post(sid), 409, "node_needs_restart")
        self.exit_is_taken(sid)

    def test_a_coin_of_the_feeds_that_is_missing(self) -> None:
        sid = self.feed_strategy()
        self.db.execute("DELETE FROM instruments WHERE instrument_id=?", (ETH,))
        self.refused(self.post(sid), 422, "feed_instrument_unavailable")
        self.exit_is_taken(sid)


class TestAnExitNeedsNoRecording(Round2):
    def test_recording_switched_off_on_the_node_and_in_settings(self) -> None:
        for node_off, saved_off, code in (
            (True, False, "second_candles_not_recorded"),
            (False, True, "second_candles_switched_off_in_settings"),
        ):
            with self.subTest(code):
                self.status(enabled=not node_off, feature=not node_off)
                self.save_raw(enabled=not saved_off)
                refused = self.deploy(dry_run=False)
                self.assertEqual((refused.status_code, refused.json()["error"]), (422, code))
                taken = self.deploy(dry_run=False, flatten_only=True)
                self.assertEqual(taken.status_code, 200, taken.text)

    def test_an_interval_that_the_coin_does_not_record(self) -> None:
        self.status()
        doc = self.env.settings_doc()
        doc["market_data"] = {"second_intervals": {IID: ["30-SECOND"]}, "retention_days": 7}
        from platform_api import runtime_settings

        runtime_settings.write_settings(self.env.config.deploy_dir, doc)
        self.assertEqual(self.deploy(dry_run=False).json()["error"], "second_candles_not_recorded")
        taken = self.deploy(dry_run=False, flatten_only=True)
        self.assertEqual(taken.status_code, 200, taken.text)


class TestAnExitIsNotCheckedAsANewStart(MultiInstrumentBase):
    def refused_then_taken(self, code: str, status: int, coins: list[str], **kw: object) -> None:
        refused = self.deploy_many(coins, **kw)
        self.assertEqual((refused.status_code, refused.json()["error"]), (status, code))
        taken = self.deploy_many(coins, flatten_only=True, **kw)
        self.assertEqual(taken.status_code, 200, taken.text)
        self.assertTrue(taken.json()["deployment"]["flatten_only"])

    def test_one_of_the_coins_is_missing_from_the_registry(self) -> None:
        self.refused_then_taken("instrument_not_in_registry", 422, [BTC, ADA])

    def test_one_of_the_coins_is_closed(self) -> None:
        self.refused_then_taken("instrument_not_in_registry", 422, [BTC, "LTCUSDT-LINEAR.BYBIT"])

    def test_the_version_was_stored_by_an_older_compiler(self) -> None:
        row = self.db.get_version(self.ema, 1)
        code = row["code"] + "# an older compiler wrote this\n"
        self.db.execute(
            "UPDATE strategy_versions SET code=?, code_sha256=?, compiler_version=? "
            "WHERE strategy_id=? AND version=1",
            (code, hashlib.sha256(code.encode()).hexdigest(), 1, self.ema),
        )
        self.refused_then_taken("hash_mismatch", 409, [BTC])

    def test_another_sizing_leverage_in_demo(self) -> None:
        self.env.set_mode("demo")
        self.refused_then_taken(
            "sizing_leverage_paper", 422, [BTC], environment="demo", sizing_leverage=7
        )


class TestTodaysRulesAreOnlyForANewStart(MultiBase):
    def setUp(self) -> None:
        super().setUp()
        self.db = self.env.app.state.platform.db
        self.sid = self.c.post(
            "/api/strategies", json={"name": "IN", "graph": input_graph()}, headers=self.env.mh
        ).json()["id"]

    def go(self, **kw: object):  # noqa: ANN202
        body = {"strategy_id": self.sid, "instrument_id": BTC, "risk": RISK, **kw}
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def change_the_stored_graph(self, change) -> None:  # noqa: ANN001
        graph = input_graph()
        change(graph)
        self.db.execute(
            "UPDATE strategy_versions SET graph_json=? WHERE strategy_id=?",
            (json.dumps(graph), self.sid),
        )

    def refused_as_new_and_closed(self, code: str) -> None:
        refused = self.go()
        self.assertEqual((refused.status_code, refused.json()["error"]), (422, code))
        taken = self.go(flatten_only=True)
        self.assertEqual(taken.status_code, 200, taken.text)

    def test_a_kronos_model_that_is_refused_today(self) -> None:
        node = {"id": "k9", "type": "kronos_forecast", "position": {"x": 0, "y": 0}}
        self.change_the_stored_graph(
            lambda g: g["nodes"].append(node | {"params": {"model": "small"}})
        )
        self.refused_as_new_and_closed(kronos.MODEL_REFUSED_CODE)

    def test_a_parameter_that_todays_rules_do_not_know(self) -> None:
        def change(graph: dict) -> None:
            block = next(n for n in graph["nodes"] if n["type"] in ("ema", "sma", "rsi", "atr"))
            block["params"]["old_option"] = 1

        self.change_the_stored_graph(change)
        # as before, a new start is refused already when the graph is compiled
        self.refused_as_new_and_closed("compile_failed")

    def test_a_new_rule_for_the_combination(self) -> None:
        with mock.patch(
            "platform_api.deployments.check_input_combination", return_value="a new rule"
        ):
            self.refused_as_new_and_closed("bad_inputs")

    def test_a_wrong_input_value_is_refused_also_for_an_exit(self) -> None:
        for flatten_only in (False, True):
            refused = self.go(flatten_only=flatten_only, inputs={"fast": 99})
            self.assertEqual((refused.status_code, refused.json()["error"]), (422, "bad_inputs"))


if __name__ == "__main__":
    unittest.main()
