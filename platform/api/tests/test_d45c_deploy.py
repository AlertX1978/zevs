"""
Patch D45c: deploying a strategy that reads other coins' bars (Market bars blocks). The deploy check (the node's
`extra_feeds` capability, the other coins against the instrument registry, a traded coin that is also an other
coin), the deployment documents (other coins, per-instance feed status, the stale alert) and the strategy list. Refusals write nothing.
"""

from __future__ import annotations

import time
import unittest
from typing import Any

from platform_api import instruments_sync, supplementary
from platform_api.deployments import DeployError, DeploymentService
from platform_api.main import _with_node_state

from .d45_graphs import BTC, ETH, SOL, feed_ema_cond, simple
from .helpers import setUpModule  # noqa: F401 - the socket guard
from .test_d45_market_bars import FEED_1M_1H, one_feed
from .test_instruments_sync import item
from .test_multi_deployments import RISK, MultiBase

ADA = "ADAUSDT-LINEAR.BYBIT"  # never in the registry
LTC = "LTCUSDT-LINEAR.BYBIT"  # in the registry, status Closed
CAPS = ["timeframe_blocks", "extra_feeds"]


def feed_graph(main: str = BTC, other: str = ETH, interval: str = "1-MINUTE") -> dict[str, Any]:
    doc = one_feed("bar", feed={"instrument_id": other, "interval": interval})
    for node in doc["nodes"]:
        if node["type"] == "bars":
            node["params"]["instrument_id"] = main
    return doc


class Base45c(MultiBase):
    def setUp(self) -> None:
        super().setUp()
        self.db = self.env.app.state.platform.db
        rows = [
            instruments_sync.parse_instrument("LINEAR", item(s))
            for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT")
        ]
        rows.append(instruments_sync.parse_instrument("LINEAR", item("LTCUSDT", status="Closed")))
        self.db.instruments_apply("LINEAR", [r for r in rows if r], time.time())
        self.env.publish_node_status(key_pairs=self.keys, capabilities=CAPS)

    def feed_strategy(self, name: str = "feeds", **kw: Any) -> str:
        r = self.c.post(
            "/api/strategies",
            json={"name": name, "graph": feed_graph(**kw)},
            headers=self.env.mh,
        )
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()["id"]  # type: ignore[no-any-return]

    def rows(self) -> tuple[int, list[str]]:
        count = self.db.one("SELECT COUNT(*) AS c FROM deployments")["c"]
        return int(count), self.files()

    def post(self, sid: str, **kw: Any):  # noqa: ANN201
        body = {"strategy_id": sid, "risk": RISK, **kw}
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def refused(self, r: Any, status: int, code: str) -> dict[str, Any]:
        body = r.json()
        body = body.get("detail", body)
        self.assertEqual((r.status_code, body["error"]), (status, code), r.text)
        return body  # type: ignore[no-any-return]


class TestTheCapability(Base45c):
    def test_a_node_without_extra_feeds_is_refused_naming_the_coins_and_nothing_is_written(
        self,
    ) -> None:
        sid = self.feed_strategy()
        before = self.rows()
        for caps in (None, ["timeframe_blocks"]):
            self.env.publish_node_status(
                key_pairs=self.keys, **({} if caps is None else {"capabilities": caps})
            )
            body = self.refused(self.post(sid), 409, "node_needs_restart")
            self.assertEqual(body["needs"], ["extra_feeds"])
            self.assertIn("ETHUSDT", body["message"])
            self.assertIn("restart the node", body["message"])
            self.assertIn("Nothing was deployed", body["message"])
            self.assertEqual(self.rows(), before)

    def test_validate_only_is_refused_the_same_way(self) -> None:
        sid = self.feed_strategy()
        self.env.publish_node_status(key_pairs=self.keys)
        self.refused(self.post(sid, validate_only=True), 409, "node_needs_restart")

    def test_a_node_that_publishes_it_accepts(self) -> None:
        sid = self.feed_strategy()
        r = self.post(sid, validate_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["validated"])
        dep = self.post(sid).json()["deployment"]
        self.assertEqual(dep["instrument_id"], BTC)
        self.assertEqual(dep["instruments"], [BTC])

    def test_the_d44_message_is_unchanged_for_the_older_capability(self) -> None:
        with self.assertRaises(DeployError) as ctx:
            DeploymentService._check_node_features({"needs_node": ["timeframe_blocks"]}, {})
        self.assertIn("Kronos forecast or a Volume Profile", ctx.exception.message)

    def test_a_strategy_without_other_coins_needs_nothing_new(self) -> None:
        self.env.publish_node_status(key_pairs=self.keys)
        self.assertEqual(self.deploy(BTC).status_code, 200)


class TestTheOtherCoins(Base45c):
    def test_an_unknown_other_coin_is_refused(self) -> None:
        sid = self.feed_strategy(other=ADA)
        before = self.rows()
        body = self.refused(self.post(sid), 422, "feed_instrument_unavailable")
        self.assertEqual(body["problems"][0]["instrument_id"], ADA)
        self.assertIn("not in the instrument registry", body["problems"][0]["message"])
        self.assertEqual(self.rows(), before)

    def test_a_non_trading_other_coin_is_refused(self) -> None:
        sid = self.feed_strategy(other=LTC)
        body = self.refused(self.post(sid), 422, "feed_instrument_unavailable")
        self.assertIn("not trading", body["message"])
        self.assertEqual(self.rows()[0], 0)

    def test_a_traded_coin_equal_to_an_other_coin_is_refused(self) -> None:
        sid = self.feed_strategy()  # main BTC, reads ETH
        before = self.rows()
        body = self.refused(self.post(sid, instrument_id=ETH), 422, "feed_coin_is_traded")
        self.assertEqual(body["instrument_ids"], [ETH])
        self.assertEqual(body["feed_instrument_ids"], [ETH])
        self.assertIn("Nothing was deployed", body["message"])
        self.assertEqual(self.rows(), before)

    def test_a_multi_coin_deployment_refuses_a_traded_coin_that_is_an_other_coin(self) -> None:
        sid = self.feed_strategy()
        before = self.rows()
        body = self.refused(
            self.post(
                sid,
                instrument_ids=[BTC, ETH, SOL],
                risk_by_instrument={c: {"max_position_qty": 1.0} for c in (BTC, ETH, SOL)},
            ),
            422,
            "feed_coin_is_traded",
        )
        self.assertEqual(body["instrument_ids"], [ETH])
        self.assertEqual(self.rows(), before)  # nothing deployed, not even BTC and SOL

    def test_a_multi_coin_deployment_with_other_traded_coins_is_one_instance_each(self) -> None:
        sid = self.feed_strategy()
        dep = self.post(
            sid,
            instrument_ids=[BTC, SOL],
            risk_by_instrument={BTC: {"max_position_qty": 0.02}, SOL: {"max_position_qty": 5}},
        ).json()["deployment"]
        self.assertEqual(dep["instruments"], [BTC, SOL])
        self.assertEqual([f["instrument_id"] for f in dep["feeds"]], [ETH])

    def test_several_strategies_may_read_one_coin_and_one_may_read_a_traded_coin(self) -> None:
        a = self.feed_strategy("a", main=BTC, other=ETH)
        b = self.feed_strategy("b", main=SOL, other=ETH)
        self.assertEqual(self.post(a).status_code, 200)
        self.assertEqual(self.post(b).status_code, 200)  # both read ETH
        # ETH is only read: its own trading deployment is allowed, and so is a reader of a traded coin
        self.assertEqual(self.deploy(ETH).status_code, 200)
        c = self.feed_strategy("c", main="XRPUSDT-LINEAR.BYBIT", other=BTC)  # BTC is traded by a
        self.assertEqual(self.post(c).status_code, 200, self.post(c).text)

    def test_a_traded_coin_is_still_exclusive(self) -> None:
        sid = self.feed_strategy()
        self.assertEqual(self.post(sid).status_code, 200)
        r = self.post(sid)  # BTC again
        self.assertEqual(r.status_code, 409, r.text)

    def test_the_feed_check_itself(self) -> None:
        info = {"feeds": [{"node_id": "x", "instrument_id": ETH, "base_interval": "1-MINUTE"}]}
        service = self.env.app.state.platform.deployments
        service._check_feeds(info, [BTC])
        with self.assertRaises(DeployError) as ctx:
            service._check_feeds(info, [BTC, ETH])
        self.assertEqual((ctx.exception.status, ctx.exception.code), (422, "feed_coin_is_traded"))
        with self.assertRaises(DeployError) as ctx:
            service._check_feeds(
                info, ["ETHUSDT-SPOT.BYBIT"]
            )  # another product than the other coin
        self.assertEqual(ctx.exception.code, "feed_instrument_unavailable")

    def test_a_feed_row_without_an_instrument_is_refused_clearly_and_never_misaligned(self) -> None:
        """
        Patch D45d, N8: the rows were paired with their summaries by `zip`; a row without an `instrument_id`
        used to shift every later pair (a long history of one coin judged against another's limit).
        """
        service = self.env.app.state.platform.deployments
        long_eth = {
            "node_id": "eth",
            "instrument_id": ETH,
            "base_interval": "1-MINUTE",
            "history_bars": supplementary.MAX_FEED_HISTORY_BARS + 500,
        }
        broken = {"node_id": "gap", "base_interval": "1-MINUTE", "history_bars": 3}
        for rows in ([broken, long_eth], [long_eth, broken], [broken]):
            with self.assertRaises(DeployError) as ctx:
                service._check_feeds({"feeds": rows}, [BTC])
            self.assertEqual(
                (ctx.exception.status, ctx.exception.code), (422, "feed_instrument_unavailable")
            )
            self.assertIn("gap", ctx.exception.message)
            self.assertEqual(
                ctx.exception.extra["problems"],
                [{"code": "feed_instrument_missing", "node_id": "gap"}],
            )
        # without the broken row the long history is the ETH block's, by its own row
        with self.assertRaises(DeployError) as ctx:
            service._check_feeds({"feeds": [long_eth]}, [BTC])
        self.assertEqual(ctx.exception.code, "feed_history_too_long")
        self.assertEqual([c["instrument_id"] for c in ctx.exception.extra["coins"]], [ETH])

    def test_the_pairs_are_built_in_one_pass_by_the_row_itself(self) -> None:
        rows = [
            {"node_id": "a", "instrument_id": BTC, "base_interval": "1-MINUTE", "history_bars": 7},
            {"node_id": "b", "base_interval": "5-MINUTE", "history_bars": 9},
            "not a row",
            {"node_id": "c", "instrument_id": ETH, "base_interval": "5-MINUTE", "history_bars": 11},
        ]
        pairs = supplementary.feed_pairs({"feeds": rows})
        self.assertEqual(
            [(s["node_id"], raw["history_bars"]) for s, raw in pairs], [("a", 7), ("c", 11)]
        )
        self.assertEqual(supplementary.feeds_without_instrument({"feeds": rows}), ["b", "#3"])
        self.assertEqual(supplementary.feeds_without_instrument(None), [])
        self.assertEqual(supplementary.feed_summary({"feeds": rows}), [s for s, _ in pairs])


class TestRefusalsTheNodeAlwaysMakes(Base45c):
    """
    What the node is certain to refuse is refused by the API before anything is written (review round 1, B2).
    """

    def deep_strategy(self, period: int = 200) -> str:
        nodes, edges = feed_ema_cond(("btc", "bar_2"), period)
        doc = simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges))
        r = self.c.post(
            "/api/strategies", json={"name": f"deep{period}", "graph": doc}, headers=self.env.mh
        )
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()["id"]  # type: ignore[no-any-return]

    def test_testnet_is_refused_before_anything_is_written(self) -> None:
        sid = self.feed_strategy()
        self.env.set_mode("testnet")
        before = self.rows()
        for extra in ({}, {"validate_only": True}):
            body = self.refused(self.post(sid, **extra), 422, "feeds_need_market_data")
            self.assertIn("Demo (paper) and Mainnet", body["message"])
            self.assertIn("TESTNET", body["message"])
            self.assertEqual(self.rows(), before)

    def test_demo_paper_and_mainnet_are_accepted(self) -> None:
        sid = self.feed_strategy()
        for mode in ("demo", "mainnet"):
            self.env.set_mode(mode)
            self.env.publish_node_status(
                key_pairs=self.keys, capabilities=CAPS, mainnet_confirm_set=True
            )
            r = self.post(sid, validate_only=True)
            self.assertEqual(r.status_code, 200, (mode, r.text))

    def test_a_strategy_without_other_coins_is_not_refused_on_testnet(self) -> None:
        self.env.set_mode("testnet")
        self.assertEqual(self.deploy(BTC, validate_only=True).status_code, 200)

    def test_too_much_history_for_one_coin_is_refused_with_the_figures(self) -> None:
        sid = self.deep_strategy(200)  # 200 hourly candles = 12,000 minutes of history
        before = self.rows()
        for extra in ({}, {"validate_only": True}):
            body = self.refused(self.post(sid, **extra), 422, "feed_history_too_long")
            self.assertEqual(body["limit"], supplementary.MAX_FEED_HISTORY_BARS)
            self.assertEqual(body["coins"][0]["instrument_id"], BTC)
            self.assertGreater(body["coins"][0]["history_bars"], 10000)
            self.assertIn("backtested but not deployed", body["message"])
            self.assertEqual(self.rows(), before)

    def test_history_just_inside_the_limit_is_accepted(self) -> None:
        sid = self.deep_strategy(100)  # 6,000 minutes
        self.assertEqual(self.post(sid, validate_only=True).status_code, 200)

    def test_the_compile_warning_says_it_cannot_be_deployed(self) -> None:
        from platform_api.compiler import compile_graph

        nodes, edges = feed_ema_cond(("btc", "bar_2"), 200)
        result = compile_graph(simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges)))
        self.assertTrue(result.ok)
        warn = [i for i in result.issues if i.code == "mtf_warmup_long" and i.node_id == "btc"]
        self.assertEqual(len(warn), 1)
        self.assertIn("NOT deployed", warn[0].message)
        nodes, edges = feed_ema_cond(("btc", "bar_2"), 100)  # long but deployable
        result = compile_graph(simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges)))
        warn = [i for i in result.issues if i.code == "mtf_warmup_long" and i.node_id == "btc"]
        self.assertEqual(len(warn), 1)
        self.assertNotIn("NOT deployed", warn[0].message)
        self.assertIn("slow to start", warn[0].message)


class TestTheApiAndTheNodeAgree(unittest.TestCase):
    def test_the_limits_are_the_nodes(self) -> None:
        import importlib
        import sys
        from pathlib import Path

        node_dir = Path("/srv/node")
        if not node_dir.exists():
            self.skipTest("node/ is not mounted")
        sys.path.insert(0, str(node_dir))
        self.addCleanup(sys.path.remove, str(node_dir))
        sys.modules.pop("feed_warmup", None)
        feed_warmup = importlib.import_module("feed_warmup")
        self.assertEqual(feed_warmup.MAX_HISTORY_BARS, supplementary.MAX_FEED_HISTORY_BARS)
        self.assertEqual(
            feed_warmup.MAX_KLINES_PER_FEED >= supplementary.MAX_FEED_HISTORY_BARS, True
        )
        # the strategy asks need + 2 bars (compiler/feeds.py MARGIN)
        from platform_api.compiler import feeds as compiler_feeds

        self.assertEqual(supplementary.FEED_HISTORY_MARGIN, compiler_feeds.MARGIN)


class TestFlattenAndStopAreUnaffected(Base45c):
    def test_flatten_and_stop_need_no_capability_and_no_registry(self) -> None:
        sid = self.feed_strategy()
        dep = self.post(sid).json()["deployment"]
        # the node restarted into an older image and the registry lost the coin: closing must still work
        self.env.publish_node_status(key_pairs=self.keys)
        self.db.execute("DELETE FROM instruments WHERE instrument_id=?", (ETH,))
        r = self.c.post(
            f"/api/deployments/{dep['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["deployment"]["flatten_only"])
        new = r.json()["deployment"]["id"]
        r = self.c.post(f"/api/deployments/{new}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)


class TestTheDocuments(Base45c):
    def test_the_deployment_lists_the_other_coins_and_the_node_status_per_instance(self) -> None:
        sid = self.feed_strategy()
        dep = self.post(sid).json()["deployment"]
        self.assertEqual(
            [(f["instrument_id"], f["intervals"]) for f in dep["feeds"]],
            [(ETH, ["1-MINUTE"])],
        )
        status = {
            "id": dep["id"],
            "state": "loaded",
            "feeds": {
                "state": "ok",
                "alert": None,
                "coins": [{"feed": 1, "instrument_id": ETH, "behind_bars": 0, "late": 0}],
                "timeouts": 0,
            },
        }
        self.env.publish_node_status(key_pairs=self.keys, deployments=[status])
        body = self.listing()
        row = body["active"][0]
        self.assertEqual(row["feeds"][0]["node_id"], dep["feeds"][0]["node_id"])
        self.assertEqual(row["instances"][0]["feeds"]["state"], "ok")
        self.assertEqual(row["alerts"], [])

    def test_the_start_wait_of_a_loading_instance_reaches_the_document(self) -> None:
        sid = self.feed_strategy()
        dep = self.post(sid).json()["deployment"]
        text = "starting in about 1.4 s: a bar of BTCUSDT closed a moment ago and is not final yet"
        self.env.publish_node_status(
            key_pairs=self.keys,
            deployments=[{"id": dep["id"], "state": "loading", "start_wait": text}],
        )
        self.assertEqual(self.listing()["active"][0]["instances"][0]["start_wait"], text)
        # an older node (no key) and a node that no longer waits: nothing
        self.env.publish_node_status(
            key_pairs=self.keys, deployments=[{"id": dep["id"], "state": "loaded"}]
        )
        self.assertIsNone(self.listing()["active"][0]["instances"][0]["start_wait"])

    def test_a_stale_stream_is_an_alert_of_kind_feed_and_clears(self) -> None:
        sid = self.feed_strategy()
        dep = self.post(sid).json()["deployment"]
        node = {
            "id": dep["id"],
            "state": "loaded",
            "feeds": {"state": "stale", "alert": "no new bars from ETHUSDT: 3 bars behind"},
        }
        self.env.publish_node_status(key_pairs=self.keys, deployments=[node])
        alerts = self.listing()["active"][0]["alerts"]
        self.assertEqual([a["kind"] for a in alerts], ["feed"])
        self.assertEqual(alerts[0]["instrument_id"], BTC)
        self.assertIn("3 bars behind", alerts[0]["text"])
        node["feeds"] = {"state": "ok", "alert": None}
        self.env.publish_node_status(key_pairs=self.keys, deployments=[node])
        self.assertEqual(self.listing()["active"][0]["alerts"], [])

    def test_a_plain_deployment_has_no_other_coins_and_no_feed_alert(self) -> None:
        dep = self.deploy(BTC).json()["deployment"]
        self.assertEqual(dep["feeds"], [])
        row = {**dep, "instances": [{"instrument_id": BTC, "slot": "X"}], "instrument_count": 1}
        out = _with_node_state(row, {"deployments": []})
        self.assertIsNone(out["instances"][0]["feeds"])
        self.assertEqual(out["alerts"], [])

    def test_the_strategy_list_names_the_other_coins_only_when_there_are_some(self) -> None:
        sid = self.feed_strategy()
        rows = {s["id"]: s for s in self.c.get("/api/strategies").json()["strategies"]}
        self.assertEqual(rows[sid]["other_coins"], [ETH])
        self.assertNotIn("other_coins", rows[self.ema])

    def test_the_summary_helper(self) -> None:
        self.assertEqual(supplementary.feed_summary(None), [])
        self.assertEqual(supplementary.feed_summary({"feeds": [{"x": 1}, "y"]}), [])
        out = supplementary.feed_summary(
            {
                "feeds": [
                    {
                        "node_id": "a",
                        "instrument_id": ETH,
                        "base_interval": "5-MINUTE",
                        "timeframes": [
                            {"interval": "5-MINUTE", "used": True},
                            {"interval": "1-HOUR", "used": False},
                        ],
                    }
                ]
            }
        )
        self.assertEqual(out, [{"node_id": "a", "instrument_id": ETH, "intervals": ["5-MINUTE"]}])


if __name__ == "__main__":
    unittest.main()
