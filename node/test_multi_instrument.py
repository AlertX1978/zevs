"""
Host-side tests (no Nautilus needed) of multi-instrument deployments (Patch 3.1): the manifest's
`instruments` list, its expansion into one engine entry per instrument, and the engine with a fake
host (N instances, independent start failures, whole-file refusal on a conflicting coin, stop and
flatten acting on every instance, unchanged single-instrument behaviour, stable ids across restarts).

Run from the `node/` directory with `python -m unittest -v test_multi_instrument`.
"""

from __future__ import annotations

import json
from typing import Any

import deployment_engine as engine_mod
import strategy_state
from test_deployment_engine import BTC, ETH, SOL, EngineCase, FakeHost, dep, open_gate

import manifest

XRP = "XRPUSDT-LINEAR.BYBIT"
DOGE = "DOGEUSDT-LINEAR.BYBIT"
# a position cap is in the coin's own units
CAPS = {BTC: 0.02, ETH: 0.5, DOGE: 5000.0}


def bar(instrument: str) -> str:
    return f"{instrument}-1-MINUTE-LAST-EXTERNAL"


def multi(n: int, coins: tuple[str, ...] | list[str], **overrides: Any) -> dict[str, Any]:
    """
    A multi-instrument deploy manifest: `dep(n)` on the first coin plus the `instruments` list.
    """
    m = dep(n, coins[0], **overrides)
    m["instruments"] = [
        {"instrument_id": c, "bar_type": bar(c), "max_position_qty": CAPS.get(c, 5.0)}
        for c in coins
    ]
    return m


def did(n: int) -> str:
    return dep(n)["deployment_id"]


def key(n: int, instrument: str) -> str:
    return manifest.instance_key(did(n), manifest.slot_for(instrument))


def sids(*coins: str) -> set[str]:
    return {f"GraphStrategy-{manifest.slot_for(c)}" for c in coins}


class TestInstrumentsInTheManifest(EngineCase):
    def test_a_valid_list_is_kept_and_a_single_manifest_has_none(self) -> None:
        good = manifest.validate_manifest(multi(1, (BTC, ETH, SOL)))
        self.assertEqual([i["instrument_id"] for i in good["instruments"]], [BTC, ETH, SOL])
        self.assertNotIn("instruments", manifest.validate_manifest(dep(1)))

    def test_the_list_is_checked(self) -> None:
        for broken in (
            [],  # empty
            [{"instrument_id": ETH, "bar_type": bar(ETH)}],  # first entry is not the top-level one
            [
                {"instrument_id": BTC, "bar_type": bar(BTC)},
                {"instrument_id": BTC, "bar_type": bar(BTC)},  # twice
            ],
            [
                {"instrument_id": BTC, "bar_type": bar(BTC)},
                {"instrument_id": ETH, "bar_type": bar(SOL)},  # bar type of another coin
            ],
            [{"instrument_id": BTC, "bar_type": bar(BTC)}, "ETH"],
            "BTC",
        ):
            with self.subTest(broken=broken), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest({**dep(1), "instruments": broken})

    def test_each_coin_gets_its_own_position_cap_in_its_units(self) -> None:
        self.put(multi(1, (BTC, DOGE, ETH)))
        entries = {e.manifest["instrument_id"]: e for e in manifest.read_deployments(self.dir)}
        self.assertEqual(entries[BTC].manifest["risk"]["max_position_qty"], 0.02)
        self.assertEqual(entries[DOGE].manifest["risk"]["max_position_qty"], 5000.0)
        self.assertEqual(entries[ETH].manifest["risk"]["max_position_qty"], 0.5)
        # everything else of the risk section is shared
        self.assertEqual(entries[BTC].manifest["risk"]["max_order_notional"], 500.0)
        self.assertEqual(entries[DOGE].manifest["risk"]["max_order_notional"], 500.0)

    def test_an_order_placing_deployment_needs_a_cap_for_every_coin(self) -> None:
        m = multi(1, (BTC, ETH))
        del m["instruments"][1]["max_position_qty"]
        with self.assertRaises(manifest.ManifestError) as caught:
            manifest.validate_manifest(m)
        self.assertIn(ETH, str(caught.exception))
        # a deployment that places no orders may leave it out
        m["strategy"]["places_orders"] = False
        manifest.validate_manifest(m)

    def test_a_bad_position_cap_is_refused(self) -> None:
        for bad in (0, -1, "5", 1e12, True, float("nan")):
            m = multi(1, (BTC, ETH))
            m["instruments"][1]["max_position_qty"] = bad
            with self.subTest(bad=bad), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest(m)

    def test_more_than_the_cap_is_refused(self) -> None:
        coins = [f"A{i:02d}USDT-LINEAR.BYBIT" for i in range(21)]
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest(multi(1, coins))
        manifest.validate_manifest(multi(1, coins[:20]))

    def test_expansion_gives_one_entry_per_instrument_with_its_own_state_id(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        entries = manifest.read_deployments(self.dir)
        self.assertEqual([e.deployment_id for e in entries], [key(1, BTC), key(1, ETH)])
        for entry, coin in zip(entries, (BTC, ETH), strict=True):
            m = entry.manifest
            assert m is not None
            self.assertEqual(entry.parent_id, did(1))
            self.assertEqual(m["deployment_id"], did(1))
            self.assertEqual((m["instrument_id"], m["bar_type"]), (coin, bar(coin)))
            self.assertEqual(m["slot"], manifest.slot_for(coin))
            self.assertNotIn("instruments", m)
            self.assertEqual(m["state_id"], f"{did(1)}-{manifest.slot_for(coin)}")
        self.assertEqual(len({e.sha for e in entries}), 1)  # arming is per file

    def test_a_single_instrument_manifest_expands_to_itself(self) -> None:
        self.put(dep(1))
        entries = manifest.read_deployments(self.dir)
        self.assertEqual([e.deployment_id for e in entries], [did(1)])
        self.assertIsNone(entries[0].parent_id)
        assert entries[0].manifest is not None
        self.assertEqual(entries[0].manifest["state_id"], did(1))

    def test_the_d7_state_of_two_instances_never_collides(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        idents = [
            strategy_state.identity(e.manifest)
            for e in manifest.read_deployments(self.dir)
            if e.manifest
        ]
        self.assertNotEqual(idents[0]["deployment_id"], idents[1]["deployment_id"])
        keys = {strategy_state.state_key("T-1", i["deployment_id"]) for i in idents}
        self.assertEqual(len(keys), 2)
        # a resume carries the state id over: the same instances get the same keys again
        self.put(multi(2, (BTC, ETH), state_id=did(1), replaces=did(1)))
        again = {
            strategy_state.identity(e.manifest)["deployment_id"]
            for e in manifest.read_deployments(self.dir)
            if e.manifest and e.parent_id == did(2)
        }
        self.assertEqual(again, {i["deployment_id"] for i in idents})

    def test_replaces_is_pointed_at_the_instance_of_the_same_coin(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        self.put(multi(2, (BTC, ETH), replaces=did(1)))
        by_key = {e.deployment_id: e for e in manifest.read_deployments(self.dir)}
        self.assertEqual(by_key[key(2, BTC)].manifest["replaces"], key(1, BTC))
        self.assertEqual(by_key[key(2, ETH)].manifest["replaces"], key(1, ETH))
        # a multi deployment replacing a single-instrument one of the same coin
        self.put(dep(3, SOL))
        self.put(multi(4, (SOL, XRP), replaces=did(3)))
        by_key = {e.deployment_id: e for e in manifest.read_deployments(self.dir)}
        self.assertEqual(by_key[key(4, SOL)].manifest["replaces"], did(3))


class TestEngineWithSeveralInstruments(EngineCase):
    def running(self) -> set[str]:
        return {
            i.strategy_id for i in self.engine.items.values() if i.state == engine_mod.STATE_LOADED
        }

    def test_n_coins_create_n_instances_each_with_its_own_id_and_state(self) -> None:
        self.put(multi(1, (BTC, ETH, SOL)))
        self.tick(2)
        self.assertEqual(self.running(), sids(BTC, ETH, SOL))
        self.assertEqual(
            sorted(c[1] for c in self.host.calls if c[0] == "start"), sorted([BTC, ETH, SOL])
        )
        records = self.host.published[-1][0]
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertEqual(record["deployment_id"], did(1))
            self.assertTrue(record["instance"])
            self.assertEqual(record["state"], engine_mod.STATE_LOADED)
            self.assertEqual(record["nautilus_strategy_id"], "GraphStrategy-" + record["slot"])
        self.assertEqual({r["id"] for r in records}, {key(1, c) for c in (BTC, ETH, SOL)})
        for item in self.engine.items.values():
            self.assertTrue(item.saver.started)  # every instance has its own state saver

    def test_one_instance_that_fails_to_start_leaves_the_others_running(self) -> None:
        self.host.fail_start = {ETH}
        self.put(multi(1, (BTC, ETH, SOL)))
        self.tick(2)
        self.assertEqual(self.running(), sids(BTC, SOL))
        failed = self.engine.items[key(1, ETH)]
        self.assertEqual(failed.state, engine_mod.STATE_ERROR)
        self.assertIn("claim refused", failed.error or "")
        # the failed coin is not held: another deployment may take it
        self.host.fail_start = set()
        self.put(dep(2, ETH))
        self.tick(2)
        self.assertEqual(self.running(), sids(BTC, SOL, ETH))

    def test_an_instance_that_fails_to_load_leaves_the_others_running(self) -> None:
        self.host.fail_build = {SOL}
        self.put(multi(1, (BTC, SOL, ETH)))
        self.tick(2)
        self.assertEqual(self.running(), sids(BTC, ETH))
        self.assertEqual(self.engine.items[key(1, SOL)].state, engine_mod.STATE_ERROR)

    def test_a_conflict_on_any_coin_refuses_the_whole_file(self) -> None:
        self.put(dep(1, ETH))
        self.tick(2)
        self.put(multi(2, (BTC, ETH, SOL)))
        self.tick(2)
        # the holder is untouched; none of the new deployment's coins ran, not even the free ones
        self.assertEqual(self.running(), sids(ETH))
        self.assertEqual(self.engine.items[did(1)].state, engine_mod.STATE_LOADED)
        for coin in (BTC, ETH, SOL):
            item = self.engine.items[key(2, coin)]
            self.assertEqual(item.state, engine_mod.STATE_ERROR)
            self.assertIn("refused as a whole", item.error or "")
            self.assertIn(ETH, item.error or "")
            self.assertIn(did(1)[:8], item.error or "")
        self.assertNotIn(("start", BTC), self.host.calls)
        # the free coins are really free: a deployment on them is accepted
        self.put(dep(3, BTC))
        self.tick(2)
        self.assertEqual(self.running(), sids(ETH, BTC))

    def test_every_conflicting_coin_is_listed(self) -> None:
        self.put(dep(1, ETH))
        self.put(dep(2, SOL))
        self.tick(2)
        self.put(multi(3, (BTC, ETH, SOL)))
        self.tick(2)
        note = self.engine.items[key(3, BTC)].error or ""
        for expected in (ETH, SOL, did(1)[:8], did(2)[:8]):
            self.assertIn(expected, note)

    def test_two_multi_deployments_sharing_a_coin_keep_the_older_one(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        self.put(multi(2, (ETH, SOL)))
        self.tick(3)
        self.assertEqual(self.running(), sids(BTC, ETH))
        # the refused file's free coin (SOL) did not run and does not block a third deployment
        self.assertEqual(self.engine.items[key(2, SOL)].state, engine_mod.STATE_ERROR)
        self.put(dep(3, SOL))
        self.tick(2)
        self.assertEqual(self.running(), sids(BTC, ETH, SOL))

    def test_the_cap_counts_instances_and_refuses_a_file_as_a_whole(self) -> None:
        engine = engine_mod.Engine(self.dir, self.host, open_gate, max_active=3, min_readd_secs=0)
        self.put(dep(1, BTC))
        self.put(multi(2, (ETH, SOL, XRP)))
        engine.tick()
        engine.tick()
        running = {i.instrument_id for i in engine.items.values() if i.state == "loaded"}
        self.assertEqual(running, {BTC})
        self.assertIn("more than 3", engine.items[key(2, ETH)].error or "")

    def test_removing_the_file_stops_every_instance(self) -> None:
        self.put(multi(1, (BTC, ETH, SOL)))
        self.put(dep(2, XRP))
        self.tick(2)
        manifest.remove_deployment(self.dir, did(1))
        self.tick()
        self.assertEqual(self.running(), sids(XRP))
        self.assertEqual({c[1] for c in self.host.calls if c[0] == "stop"}, sids(BTC, ETH, SOL))
        self.assertEqual(set(self.engine.items), {did(2)})

    def test_flatten_replaces_every_instance_and_never_runs_two_with_one_id(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        self.tick(2)
        # flatten / resume: the new file first, the old one removed after
        self.put(multi(2, (BTC, ETH), replaces=did(1), flatten_only=True))
        manifest.remove_deployment(self.dir, did(1))
        self.tick(3)
        self.assertEqual(self.running(), sids(BTC, ETH))
        per_id: dict[str, list[str]] = {}
        for kind, value in (c for c in self.host.calls if c[0] in ("start", "stop")):
            sid = value if kind == "stop" else "GraphStrategy-" + manifest.slot_for(value)
            per_id.setdefault(sid, []).append(kind)
        for sequence in per_id.values():
            self.assertEqual(sequence, ["start", "stop", "start"])
        self.assertEqual({i.parent_id for i in self.engine.items.values()}, {did(2)})

    def test_a_replacement_while_the_old_file_is_still_present_takes_over(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        self.tick(2)
        self.put(multi(2, (BTC, ETH), replaces=did(1)))
        self.tick(3)
        self.assertEqual(self.running(), sids(BTC, ETH))
        self.assertEqual(
            {i.parent_id for i in self.engine.items.values() if i.strategy_id}, {did(2)}
        )

    def test_a_single_instrument_deployment_is_unchanged(self) -> None:
        self.put(dep(1, BTC))
        self.tick(2)
        record = self.host.published[-1][0][0]
        self.assertEqual(record["id"], did(1))
        self.assertEqual(record["deployment_id"], did(1))
        self.assertFalse(record["instance"])
        self.assertEqual(record["instrument_id"], BTC)
        self.assertEqual(self.host.calls[0], ("build", BTC))

    def test_instance_ids_are_stable_across_node_restarts(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        self.tick(2)
        first = self.running()
        again = engine_mod.Engine(self.dir, FakeHost(), open_gate, min_readd_secs=0)
        again.tick()
        again.tick()
        second = {i.strategy_id for i in again.items.values() if i.state == "loaded"}
        self.assertEqual(first, second)
        self.assertEqual(first, sids(BTC, ETH))

    def test_an_unreadable_file_keeps_every_instance_running(self) -> None:
        self.put(multi(1, (BTC, ETH)))
        self.tick(2)
        manifest.deployment_path(self.dir, did(1)).write_text("{ not json")
        self.tick(2)
        self.assertEqual(self.running(), sids(BTC, ETH))
        for coin in (BTC, ETH):
            self.assertIn("keeps running", self.engine.items[key(1, coin)].warning or "")
        self.assertNotIn("stop", self.host.names())
        manifest.remove_deployment(self.dir, did(1))
        self.tick()
        self.assertEqual(self.running(), set())

    def test_a_file_that_turns_unreadable_while_loading_drops_its_instances(self) -> None:
        self.host.prep_ready = False
        self.put(multi(1, (BTC, ETH)))
        self.tick()
        manifest.deployment_path(self.dir, did(1)).write_text("{ not json")
        self.tick()
        self.assertEqual(set(self.engine.items), {did(1)})
        self.assertEqual(self.engine.items[did(1)].state, engine_mod.STATE_ERROR)

    def test_a_shrunk_file_stops_the_dropped_instrument(self) -> None:
        self.put(multi(1, (BTC, ETH, SOL)))
        self.tick(2)
        # same deployment id, other content (the instrument list shrank): remove, then add
        doc = json.loads(manifest.deployment_path(self.dir, did(1)).read_text())
        doc["instruments"] = doc["instruments"][:2]
        manifest.write_deployment(self.dir, doc)
        self.tick(3)
        self.assertEqual(self.running(), sids(BTC, ETH))

    def test_a_paused_mainnet_gate_pauses_every_instance_and_holds_the_coins(self) -> None:
        engine = engine_mod.Engine(
            self.dir, self.host, lambda m, a: ("paused_restart", "needs resume"), min_readd_secs=0
        )
        self.put(multi(1, (BTC, ETH)))
        engine.tick()
        self.assertEqual({i.state for i in engine.items.values()}, {"paused_restart"})
        self.put(dep(2, ETH))
        engine.tick()
        self.assertEqual(engine.items[did(2)].state, engine_mod.STATE_ERROR)


class TestSameStrategyTwice(EngineCase):
    """
    Patch 3.2: one compiled module in two deployments (different coins, inputs and labels): the engine
    keeps them apart and the status record tells them apart.
    """

    def test_two_deployments_of_one_module_are_two_items_with_their_own_inputs_and_state(
        self,
    ) -> None:
        self.put(dep(1, BTC, inputs={"fast": 5}, label="fast BTC"))
        self.put(dep(2, ETH, inputs={"fast": 12}, label="slow ETH"))
        self.tick(3)
        a, b = self.engine.items[did(1)], self.engine.items[did(2)]
        self.assertEqual((a.state, b.state), ("loaded", "loaded"))
        self.assertEqual(
            a.manifest["strategy"]["module_sha256"], b.manifest["strategy"]["module_sha256"]
        )
        self.assertNotEqual(a.manifest["state_id"], b.manifest["state_id"])
        self.assertEqual(
            (a.record()["inputs"], b.record()["inputs"]), ({"fast": 5.0}, {"fast": 12.0})
        )
        self.assertEqual((a.record()["label"], b.record()["label"]), ("fast BTC", "slow ETH"))
        # state keys: one per state id, so the same module twice never shares one
        keys = {
            strategy_state.state_key("T", strategy_state.identity(i.manifest)["deployment_id"])
            for i in (a, b)
        }
        self.assertEqual(len(keys), 2)

    def test_removing_one_leaves_the_other_and_a_label_less_record_is_empty(self) -> None:
        self.put(dep(1, BTC, inputs={"fast": 5}))
        self.put(dep(2, ETH, inputs={"fast": 12}))
        self.tick(3)
        self.assertIsNone(self.engine.items[did(1)].record()["label"])
        manifest.remove_deployment(self.dir, did(1))
        self.tick(3)
        self.assertNotIn(did(1), self.engine.items)
        self.assertEqual(self.engine.items[did(2)].state, "loaded")
        self.assertEqual(self.engine.items[did(2)].record()["inputs"], {"fast": 12.0})

    def test_the_label_and_inputs_reach_every_instance_of_a_multi_coin_deployment(self) -> None:
        self.put(multi(1, (BTC, ETH), inputs={"fast": 5}, label="pair"))
        self.tick(3)
        records = [i.record() for i in self.engine.items.values()]
        self.assertEqual({r["label"] for r in records}, {"pair"})
        self.assertEqual({tuple(r["inputs"].items()) for r in records}, {(("fast", 5.0),)})


class TestStartUpResolution(EngineCase):
    def test_start_up_resolution_refuses_a_conflicting_file_as_a_whole(self) -> None:
        self.put(dep(1, ETH))
        self.put(multi(2, (BTC, ETH)))
        wanted, losers = engine_mod.resolve_entries(
            manifest.read_deployments(self.dir), manifest.MAX_ACTIVE_DEPLOYMENTS
        )
        self.assertEqual(set(wanted), {did(1)})
        self.assertEqual(set(losers), {key(2, BTC), key(2, ETH)})
