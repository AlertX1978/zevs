"""
Host-side tests for the stream classes and limits (Patch D55): `streams.py` (pure rules), the report that
the state and `/healthz` carry, and the setting that raises or lowers the limit.

The consumer's use of the rules (discovery against a fake Redis, late event streams) is in
`test_stream_limit.py`.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import json
import random
import unittest
from typing import Any

from dashboard.config import MAX_STREAMS, ConfigError, load_config
from dashboard.parser import topic_wanted
from dashboard.state import DashboardState
from dashboard.streams import (
    CLASS_LIMITS,
    CLASS_NAMES,
    MAX_NAMES,
    NAME_CHARS,
    NOTE_CANDLES,
    NOTE_NAMES,
    StreamReport,
    candle_instrument,
    clean_name,
    plan_streams,
    price_instrument,
    report_names,
    stream_class,
    stream_priority,
)

BTC = "BTCUSDT-LINEAR.BYBIT"
INTERVALS = ("1-SECOND", "5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-MINUTE")


def candle_topic(instrument: str, interval: str) -> str:
    source = "EXTERNAL" if interval == "1-MINUTE" else "INTERNAL"
    return f"data.bars.{instrument}-{interval}-LAST-{source}"


def price_topics(symbol: str, *, derivative: bool = True) -> list[str]:
    product = "LINEAR" if derivative else "SPOT"
    name = f"BYBIT.{symbol}-{product}"
    out = [f"data.quotes.{name}", f"data.trades.{name}"]
    if derivative:
        out += [f"data.{kind}.{name}" for kind in ("mark_prices", "index_prices", "funding_rates")]
    return out


def lab(coins: int = 16, strategies: int = 10, spot: int = 4) -> dict[str, str]:
    """
    The wanted streams of a busy lab: `coins` coins (each a linear
    contract; `spot` of them also a spot market), a heartbeat, one account stream, two event streams
    and one telemetry stream per strategy. Keys equal topics (no trader prefix).
    """
    topics = ["health:heartbeat", "events.account.BYBIT-PAPER-001"]
    symbols = [f"COIN{i}USDT" for i in range(coins)]
    for symbol in symbols:
        topics += price_topics(symbol)
        topics += [candle_topic(f"{symbol}-LINEAR.BYBIT", i) for i in INTERVALS]
    for symbol in symbols[:spot]:
        topics += price_topics(symbol, derivative=False)
        topics += [candle_topic(f"{symbol}-SPOT.BYBIT", i) for i in INTERVALS]
    for n in range(strategies):
        topics += [
            f"events.order.GraphStrategy-{n:03d}",
            f"events.position.GraphStrategy-{n:03d}",
            f"data.SignalTlmab{n:02d}",
        ]
    return {t: t for t in topics}


def by_class(keys: dict[str, str] | list[str]) -> dict[str, int]:
    out = dict.fromkeys(CLASS_NAMES, 0)
    for key in keys:
        name = stream_class(key)
        assert name is not None
        out[name] += 1
    return out


class TestClasses(unittest.TestCase):
    def test_every_wanted_topic_has_a_class_and_the_others_have_none(self) -> None:
        samples = {
            "health:heartbeat": "heartbeat",
            "events.account.BYBIT-PAPER-001": "events",
            "events.order.GraphStrategy-001": "events",
            "events.position.GraphStrategy-001": "events",
            "data.SignalTlmab12": "telemetry",
            "data.quotes.BYBIT.BTCUSDT-LINEAR": "prices",
            "data.trades.BYBIT.BTCUSDT-LINEAR": "prices",
            "data.mark_prices.BYBIT.BTCUSDT-LINEAR": "prices",
            "data.index_prices.BYBIT.BTCUSDT-LINEAR": "prices",
            "data.funding_rates.BYBIT.BTCUSDT-LINEAR": "prices",
            candle_topic(BTC, "1-SECOND"): "candles",
            candle_topic(BTC, "1-MINUTE"): "candles",
        }
        for topic, name in samples.items():
            self.assertEqual(stream_class(topic), name, topic)
            self.assertTrue(topic_wanted(topic), topic)
        for topic in (
            "events.order_filled.BTCUSDT-LINEAR.BYBIT",  # the fan-out topics are not followed
            "events.order_fill_declined.BTCUSDT-LINEAR.BYBIT",
            f"data.bars.{BTC}-5-MINUTE-LAST-EXTERNAL",  # a strategy's own bars
            f"data.bars.{BTC}-5-SECOND-LAST-EXTERNAL",  # wrong source
            "data.SignalOther",
            "data.instrument.BTC",
            "",
        ):
            self.assertIsNone(stream_class(topic), topic)
            if topic:
                self.assertEqual(stream_class(topic) is not None, topic_wanted(topic), topic)

    def test_the_class_agrees_with_topic_wanted_on_a_whole_lab(self) -> None:
        for topic in lab():
            self.assertTrue(topic_wanted(topic), topic)
            self.assertIsNotNone(stream_class(topic), topic)

    def test_priority_orders_heartbeat_events_telemetry_prices_candles(self) -> None:
        topics = [
            candle_topic(BTC, "5-SECOND"),
            "data.quotes.BYBIT.BTCUSDT-LINEAR",
            "data.SignalTlmab12",
            "events.order.S-1",
            "events.account.A-1",
            "health:heartbeat",
        ]
        ordered = sorted(topics, key=lambda t: stream_priority(t, t))
        self.assertEqual(
            [stream_class(t) for t in ordered],
            ["heartbeat", "events", "events", "telemetry", "prices", "candles"],
        )

    def test_the_instrument_of_a_price_or_candle_topic(self) -> None:
        self.assertEqual(price_instrument("data.quotes.BYBIT.BTCUSDT-LINEAR"), BTC)
        self.assertEqual(
            price_instrument("data.funding_rates.BYBIT.ETHUSDT-SPOT"), "ETHUSDT-SPOT.BYBIT"
        )
        self.assertIsNone(price_instrument("data.quotes.BYBIT"))
        self.assertIsNone(price_instrument("events.order.S-1"))
        self.assertEqual(candle_instrument(candle_topic(BTC, "30-SECOND")), (BTC, "30-SECOND"))
        self.assertIsNone(candle_instrument("data.quotes.BYBIT.BTCUSDT-LINEAR"))

    def test_the_class_bounds_fit_inside_the_total_and_the_node(self) -> None:
        self.assertEqual(tuple(CLASS_LIMITS), CLASS_NAMES)
        self.assertLessEqual(sum(CLASS_LIMITS.values()), MAX_STREAMS)
        # the most the node can publish: at most 20 strategy instances, at most 40 instruments
        # (20 recorded plus 20 deployed), 5 price and 6 candle streams per instrument
        instances, instruments = 20, 40
        self.assertGreaterEqual(CLASS_LIMITS["events"], 4 + 2 * instances)
        self.assertGreaterEqual(CLASS_LIMITS["telemetry"], instances)
        self.assertGreaterEqual(CLASS_LIMITS["prices"], 5 * instruments)
        self.assertGreaterEqual(CLASS_LIMITS["candles"], 6 * instruments)
        self.assertGreaterEqual(CLASS_LIMITS["heartbeat"], 1)
        self.assertGreater(MAX_STREAMS, 200)  # a lab with many instances


class TestPlan(unittest.TestCase):
    def test_a_lab_like_the_live_one_is_followed_whole_at_the_default_limit(self) -> None:
        found = lab()
        plan = plan_streams(found, [])
        self.assertEqual(sorted(plan.follow), sorted(found))
        self.assertEqual((plan.drop, plan.forget, plan.ignored, plan.unused), ([], [], {}, []))
        self.assertGreater(len(found), 200)  # more than the old limit

    def test_the_streams_are_listed_in_the_order_they_should_be_seeded(self) -> None:
        plan = plan_streams(lab(), [])
        classes = [stream_class(k) for k in plan.follow]
        self.assertEqual(classes, sorted(classes, key=CLASS_NAMES.index))
        # order streams come before position streams: the fills are known when a close arrives
        events = [k for k in plan.follow if k.startswith("events.")]
        self.assertEqual(events, sorted(events))

    def test_a_second_pass_over_the_same_streams_changes_nothing(self) -> None:
        found = lab()
        first = plan_streams(found, [])
        again = plan_streams(found, first.follow)
        self.assertEqual((again.follow, again.drop, again.forget, again.ignored), ([], [], [], {}))

    def test_an_event_stream_that_appears_when_all_places_are_taken_is_followed(self) -> None:
        # the live defect: 200 places taken by data streams, then the first order of a strategy
        found = lab()
        old_event = {k for k in found if k.startswith("events.") and "-008" in k}
        before = {k: t for k, t in found.items() if k not in old_event}
        first = plan_streams(before, [], limit=len(before))
        self.assertEqual(first.ignored, {})
        followed = set(first.follow)
        plan = plan_streams(found, followed, limit=len(before))
        self.assertEqual(sorted(plan.follow), sorted(old_event))
        self.assertEqual(len(plan.drop), len(old_event))  # as many streams gave up their place
        self.assertTrue(all(stream_class(k) == "candles" for k in plan.drop))
        self.assertEqual(set(plan.ignored), set(plan.drop))
        after = (followed - set(plan.drop)) | set(plan.follow)
        self.assertEqual(len(after), len(before))
        self.assertTrue(old_event <= after)

    def test_candles_give_up_their_place_in_a_fixed_order(self) -> None:
        found = {t: t for t in price_topics("AAAUSDT") + price_topics("BBBUSDT")}
        for symbol in ("AAAUSDT", "BBBUSDT"):
            for interval in INTERVALS:
                topic = candle_topic(f"{symbol}-LINEAR.BYBIT", interval)
                found[topic] = topic
        traded = {"BBBUSDT-LINEAR.BYBIT"}
        followed = set(found)
        sequence = []
        for squeeze in range(1, 13):
            plan = plan_streams(found, followed, limit=len(found) - squeeze, traded=traded)
            (victim,) = plan.drop  # one more place is gone: exactly one stream gives it up
            self.assertEqual(stream_class(victim), "candles")
            followed.discard(victim)
            sequence.append(victim)
        # the coin nobody trades first, the shortest candles first, 1 s (the default chart and the
        # base of the forming candles) and 1 min (its history is filled from Bybit) last
        order = ("5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-SECOND", "1-MINUTE")
        expect = [candle_topic(f"{s}USDT-LINEAR.BYBIT", i) for s in ("AAA", "BBB") for i in order]
        self.assertEqual(sequence, expect)
        # only the prices are left, and a further squeeze would have to take them
        self.assertEqual(by_class(followed), {**dict.fromkeys(CLASS_NAMES, 0), "prices": 10})

    def test_a_stream_of_a_less_important_class_never_takes_a_place_from_a_better_one(self) -> None:
        found = {k: k for k in lab(coins=2, strategies=2, spot=0)}
        events = [k for k in found if stream_class(k) == "events"]
        for limit in range(len(events) + 2, len(found)):
            plan = plan_streams(found, [], limit=limit)
            followed = set(plan.follow)
            self.assertEqual(len(followed), limit)
            self.assertTrue(set(events) <= followed, limit)
            self.assertIn("health:heartbeat", followed)
            ignored_classes = {name for name in plan.ignored.values()}
            self.assertLessEqual(ignored_classes, {"prices", "candles", "telemetry"})
            if "telemetry" in ignored_classes:
                self.assertEqual(
                    {n for n in plan.ignored.values()} - {"telemetry"}, {"prices", "candles"}
                )

    def test_each_class_gets_its_share_and_no_class_takes_the_share_of_another(self) -> None:
        limits = {"heartbeat": 1, "events": 5, "telemetry": 2, "prices": 5, "candles": 7}
        found = lab()
        # the total is exactly the sum of the shares: every class gets its share and nothing more
        plan = plan_streams(found, [], limit=sum(limits.values()), class_limits=limits)
        self.assertEqual(by_class(plan.follow), limits)
        self.assertEqual(len(plan.ignored), len(found) - sum(limits.values()))
        self.assertEqual(by_class(list(plan.ignored))["heartbeat"], 0)

    def test_the_bounds_are_shares_not_caps_free_places_go_to_whoever_is_left(self) -> None:
        # the review's repro: 75 strategy ids, 55 telemetry streams, 18 quote streams, default limit
        found = {"health:heartbeat": "health:heartbeat", "events.account.A-1": "events.account.A-1"}
        for n in range(75):
            for kind in ("order", "position"):
                found[f"events.{kind}.GraphStrategy-{n:05d}"] = (
                    f"events.{kind}.GraphStrategy-{n:05d}"
                )
        for n in range(55):
            found[f"data.SignalTlm{n:04d}"] = f"data.SignalTlm{n:04d}"
        for n in range(18):
            found[f"data.quotes.BYBIT.C{n}USDT-LINEAR"] = f"data.quotes.BYBIT.C{n}USDT-LINEAR"
        self.assertEqual(len(found), 225)
        plan = plan_streams(found, [])
        self.assertEqual(plan.ignored, {})
        self.assertEqual(len(plan.follow), 225)
        self.assertGreater(by_class(plan.follow)["events"], CLASS_LIMITS["events"] - 1)
        self.assertGreater(by_class(plan.follow)["telemetry"], CLASS_LIMITS["telemetry"])

    def test_the_order_and_position_stream_of_a_strategy_are_followed_or_left_out_together(
        self,
    ) -> None:
        found = {"health:heartbeat": "health:heartbeat"}
        for n in range(10):
            for kind in ("order", "position"):
                found[f"events.{kind}.S-{n}"] = f"events.{kind}.S-{n}"
        for limit in range(1, 24):
            plan = plan_streams(found, [], limit=limit)
            followed = set(plan.follow)
            for n in range(10):
                pair = {f"events.order.S-{n}" in followed, f"events.position.S-{n}" in followed}
                self.assertEqual(len(pair), 1, (limit, n))
            self.assertLessEqual(len(followed), limit)
            self.assertGreaterEqual(len(followed), min(limit - 1, 21), limit)
        # and a pair that was followed is let go as a whole
        first = plan_streams(found, [], limit=21)
        later = plan_streams(found, first.follow, limit=20)
        gone = {k for k in later.drop}
        self.assertEqual(len({k.rsplit(".", 1)[1] for k in gone}), len(gone) // 2)

    def test_a_strategy_the_node_lists_beats_a_stale_one_when_there_is_room_for_one(self) -> None:
        found = {"health:heartbeat": "health:heartbeat", "events.account.A-1": "events.account.A-1"}
        for n in range(4):
            for kind in ("order", "position"):
                found[f"events.{kind}.S-{n}"] = f"events.{kind}.S-{n}"
        plan = plan_streams(found, [], limit=4, live_ids={"S-3"})
        self.assertEqual(
            sorted(plan.follow),
            ["events.account.A-1", "events.order.S-3", "events.position.S-3", "health:heartbeat"],
        )
        # the same when the stale one is already followed: the live one takes its place
        stale = ["events.order.S-0", "events.position.S-0"]
        later = plan_streams(
            found, ["health:heartbeat", "events.account.A-1", *stale], limit=4, live_ids={"S-3"}
        )
        self.assertEqual(sorted(later.drop), stale)
        self.assertEqual(sorted(later.follow), ["events.order.S-3", "events.position.S-3"])

    def test_a_full_event_class_ignores_the_newcomer_and_says_so(self) -> None:
        found = {f"events.order.S-{n:03d}": f"events.order.S-{n:03d}" for n in range(6)}
        found["health:heartbeat"] = "health:heartbeat"
        first = plan_streams({k: t for k, t in found.items() if "S-005" not in k}, [], limit=6)
        plan = plan_streams(found, first.follow, limit=6)
        self.assertEqual(plan.ignored, {"events.order.S-005": "events"})
        self.assertEqual((plan.follow, plan.drop), ([], []))

    def test_a_followed_stream_keeps_its_place_against_an_equal_newcomer(self) -> None:
        found = {candle_topic(f"C{n}USDT-LINEAR.BYBIT", "1-MINUTE"): "" for n in range(4)}
        found = {k: k for k in found}
        for n in range(4):
            for topic in price_topics(f"C{n}USDT"):
                found[topic] = topic
        candles = sorted(k for k in found if k.startswith("data.bars."))
        followed = set(candles[1:]) | {k for k in found if not k.startswith("data.bars.")}
        plan = plan_streams(found, followed, limit=len(followed))
        # the newcomer sorts before the others by name but is no more valuable: it does not push one out
        self.assertEqual(plan.drop, [])
        self.assertEqual(plan.ignored, {candles[0]: "candles"})

    def test_candles_of_a_coin_nobody_trades_go_before_those_of_a_traded_coin(self) -> None:
        found = {t: t for t in price_topics("AAAUSDT") + price_topics("BBBUSDT")}
        for symbol in ("AAAUSDT", "BBBUSDT"):
            topic = candle_topic(f"{symbol}-LINEAR.BYBIT", "1-MINUTE")
            found[topic] = topic
        plan = plan_streams(
            found, set(found), limit=len(found) - 1, traded={"AAAUSDT-LINEAR.BYBIT"}
        )
        self.assertEqual(plan.drop, [candle_topic("BBBUSDT-LINEAR.BYBIT", "1-MINUTE")])

    def test_a_candle_stream_without_a_price_stream_is_not_followed_at_all(self) -> None:
        found = {t: t for t in price_topics("AAAUSDT")}
        mine = candle_topic("AAAUSDT-LINEAR.BYBIT", "1-MINUTE")
        orphan = candle_topic("ZZZUSDT-LINEAR.BYBIT", "1-MINUTE")
        found[mine] = mine
        found[orphan] = orphan
        plan = plan_streams(found, [])
        self.assertIn(mine, plan.follow)
        self.assertNotIn(orphan, plan.follow)
        self.assertEqual(plan.unused, [orphan])
        self.assertEqual(plan.ignored, {})  # not a loss: nothing can show it
        # one the dashboard already follows is let go when its coin has no card any more
        later = plan_streams(found, {orphan}, known_instruments=[])
        self.assertEqual(later.drop, [orphan])
        # but a coin the dashboard shows a card for counts (its price stream may be momentarily absent)
        known = plan_streams({orphan: orphan}, [], known_instruments=["ZZZUSDT-LINEAR.BYBIT"])
        self.assertEqual(known.follow, [orphan])

    def test_a_stream_that_is_gone_from_redis_frees_its_place(self) -> None:
        found = lab(coins=1, strategies=1, spot=0)
        followed = set(found) | {"events.order.GraphStrategy-099"}
        plan = plan_streams(found, followed)
        self.assertEqual(plan.forget, ["events.order.GraphStrategy-099"])
        self.assertEqual(plan.drop, [])

    def test_the_plan_does_not_depend_on_the_order_of_the_input(self) -> None:
        found = lab()
        keys = list(found)
        followed = set(random.Random(1).sample(keys, 60))
        reference = plan_streams(found, followed, limit=150)
        for seed in range(5):
            random.Random(seed).shuffle(keys)
            shuffled = plan_streams({k: found[k] for k in keys}, followed, limit=150)
            self.assertEqual(shuffled, reference)

    def test_random_worlds_keep_the_invariants(self) -> None:
        rng = random.Random(55)
        for _ in range(60):
            found = lab(
                coins=rng.randint(1, 12), strategies=rng.randint(0, 20), spot=rng.randint(0, 3)
            )
            keys = list(found)
            followed = set(rng.sample(keys, rng.randint(0, len(keys))))
            limit = rng.randint(8, len(keys) + 20)
            traded = {f"COIN{rng.randint(0, 11)}USDT-LINEAR.BYBIT"}
            plan = plan_streams(found, followed, limit=limit, traded=traded)
            after = (followed - set(plan.drop)) | set(plan.follow)
            self.assertLessEqual(len(after), limit)
            self.assertEqual(after | set(plan.ignored) | set(plan.unused), set(found))
            self.assertFalse(after & set(plan.ignored))
            if plan.ignored:
                # nothing is left out while two or more places are free (a pair needs two)
                self.assertGreaterEqual(len(after), limit - 1, limit)
                # a class that has a stream left out holds at least its share, or no lower class
                # holds more than its own share (a lower class never takes a better one's place)
                worst_left_out = min(CLASS_NAMES.index(n) for n in plan.ignored.values())
                held = by_class(after)
                for name in CLASS_NAMES[worst_left_out + 1 :]:
                    self.assertLessEqual(held[name], CLASS_LIMITS[name], (limit, name))
            # a stream that was followed and still fits is not pushed out
            again = plan_streams(found, after, limit=limit, traded=traded)
            self.assertEqual((again.follow, again.drop), ([], []))


class TestReport(unittest.TestCase):
    def report(self, **over: Any) -> StreamReport:
        base: dict[str, Any] = {
            "limit": 640,
            "followed": 600,
            "ignored": {"heartbeat": 0, "events": 2, "telemetry": 0, "prices": 0, "candles": 30},
            "names": [f"events.order.S-{n}" for n in range(12)],
            "candles_off": [[BTC, "5-SECOND"]] * 40,
            "unused": 3,
            "dropped": 7,
        }
        base.update(over)
        return StreamReport(**base)

    def test_nothing_ignored_gives_no_note(self) -> None:
        self.assertIsNone(StreamReport().note())
        self.assertIsNone(StreamReport(followed=200).clean().note())

    def test_the_note_is_compact_and_has_every_class(self) -> None:
        note = self.report().clean().note()
        assert note is not None
        self.assertEqual(list(note), ["limit", "followed", "ignored", "names", "candles_off"])
        self.assertEqual(list(note["ignored"]), list(CLASS_NAMES))
        self.assertEqual(len(note["names"]), NOTE_NAMES)
        self.assertEqual(len(note["candles_off"]), NOTE_CANDLES)
        self.assertLess(len(json.dumps(note)), 3000)

    def test_the_health_keys_and_their_order(self) -> None:
        health = self.report().clean().health()
        self.assertEqual(
            list(health),
            [
                "stream_limit",
                "streams_ignored",
                "streams_ignored_names",
                "streams_unused",
                "streams_dropped",
            ],
        )
        self.assertEqual(health["stream_limit"], 640)
        self.assertEqual(list(health["streams_ignored"]), list(CLASS_NAMES))
        self.assertEqual(len(health["streams_ignored_names"]), MAX_NAMES)
        self.assertEqual((health["streams_unused"], health["streams_dropped"]), (3, 7))

    def test_malformed_values_are_cleaned_never_raised(self) -> None:
        bad = self.report(
            limit="x",
            followed=True,
            ignored={"events": "3", "candles": -4, "telemetry": 2.5, "prices": 10**30, "other": 5},
            names=["ok", 5, None, "x" * 500, "bad\x00name\ud800"],
            candles_off=[["a", "b"], ["a"], "xy", [1, 2], ["c", "d", "e"]],
            unused=None,
            dropped=[],
        ).clean()
        self.assertEqual((bad.limit, bad.followed, bad.unused, bad.dropped), (0, 0, 0, 0))
        self.assertEqual(
            bad.ignored,
            {"heartbeat": 0, "events": 0, "telemetry": 0, "prices": 10_000_000, "candles": 0},
        )
        self.assertEqual(bad.names[0], "ok")
        self.assertTrue(all(len(n) <= NAME_CHARS for n in bad.names))
        self.assertTrue(all(isinstance(n, str) and n.isprintable() for n in bad.names))
        self.assertEqual(bad.candles_off, [["a", "b"], ["", ""]])
        json.dumps(bad.note(), allow_nan=False)
        json.dumps(bad.health(), allow_nan=False)

    def test_clean_name_is_text_printable_and_bounded(self) -> None:
        self.assertEqual(clean_name("events.order.S-1"), "events.order.S-1")
        self.assertEqual(clean_name(5), "")
        self.assertEqual(clean_name("a\nb"), "a?b")
        self.assertEqual(len(clean_name("y" * 1000)), NAME_CHARS)

    def test_report_names_list_the_most_important_class_first(self) -> None:
        ignored = {
            "p:data.bars.X": "candles",
            "p:events.order.S-2": "events",
            "p:data.quotes.B": "prices",
            "p:events.order.S-1": "events",
        }
        self.assertEqual(
            report_names(ignored, 2),
            ["events.order.S-1", "events.order.S-2", "data.quotes.B", "data.bars.X"],
        )
        many = {f"p:data.bars.{n}": "candles" for n in range(100)}
        self.assertEqual(len(report_names(many, 2)), MAX_NAMES)


class TestStateReport(unittest.TestCase):
    def test_the_status_carries_the_note_last_and_none_when_all_is_followed(self) -> None:
        state = DashboardState()
        status = state.status(1.0)
        self.assertIsNone(status["streams_note"])
        self.assertEqual(list(status)[-1], "streams_note")
        self.assertEqual(list(status)[-2], "messages")

    def test_a_report_with_ignored_streams_reaches_the_snapshot_and_the_update(self) -> None:
        state = DashboardState()
        state.flush(1.0, force=True)
        state.set_stream_report(
            StreamReport(
                limit=200,
                followed=200,
                ignored={"heartbeat": 0, "events": 2, "telemetry": 0, "prices": 0, "candles": 0},
                names=["events.order.S-1"],
            )
        )
        self.assertTrue(state.has_changes())  # the status changed: the browsers are told
        update = state.flush(2.0)
        assert update is not None
        note = update["status"]["streams_note"]
        self.assertEqual(note["ignored"]["events"], 2)
        self.assertEqual(note["names"], ["events.order.S-1"])
        self.assertEqual(state.snapshot(3.0)["status"]["streams_note"], note)
        # the same report again is no change
        state.set_stream_report(state.stream_report)
        self.assertFalse(state.has_changes())

    def test_a_bad_report_is_replaced_by_an_empty_one(self) -> None:
        state = DashboardState()
        for bad in (None, 5, "x", {"limit": 1}, object()):
            state.set_stream_report(bad)
            self.assertIsNone(state.status(1.0)["streams_note"])
        broken = StreamReport(ignored=5)  # type: ignore[arg-type]
        state.set_stream_report(broken)
        self.assertIsNone(state.status(1.0)["streams_note"])
        json.dumps(state.snapshot(2.0), allow_nan=False)


class TestConfig(unittest.TestCase):
    def test_the_default_and_the_setting(self) -> None:
        self.assertEqual(load_config({}).max_streams, MAX_STREAMS)
        self.assertEqual(load_config({"DASHBOARD_MAX_STREAMS": "300"}).max_streams, 300)
        self.assertEqual(load_config({"DASHBOARD_MAX_STREAMS": "999999"}).max_streams, 5000)
        self.assertEqual(load_config({"DASHBOARD_MAX_STREAMS": " "}).max_streams, MAX_STREAMS)
        for bad in ("abc", "0", "-5", "7"):
            with self.assertRaises(ConfigError):
                load_config({"DASHBOARD_MAX_STREAMS": bad})


try:
    import fastapi  # noqa: F401

    HAVE_APP = True
except ImportError:  # the host running the tests may lack the dashboard's dependencies
    HAVE_APP = False


@unittest.skipUnless(HAVE_APP, "needs the dashboard's dependencies (run in the image)")
class TestHealthz(unittest.TestCase):
    HEALTH_KEYS = [
        "stream_limit",
        "streams_ignored",
        "streams_ignored_names",
        "streams_unused",
        "streams_dropped",
    ]

    def test_healthz_reports_the_limit_and_what_is_ignored(self) -> None:
        import asyncio

        from dashboard.app import create_app
        from dashboard.test_journal import asgi_get

        app = create_app(load_config({}), start_consumer=False)
        state: DashboardState = app.state.dashboard
        # no lifespan runs here, so the tasks are not alive (503); the body is what is under test
        _, body = asyncio.run(asgi_get(app, "/healthz"))
        self.assertEqual(body["stream_limit"], MAX_STREAMS)
        self.assertEqual(body["streams_ignored"], dict.fromkeys(CLASS_NAMES, 0))
        self.assertEqual(body["streams_ignored_names"], [])
        self.assertEqual((body["streams_unused"], body["streams_dropped"]), (0, 0))
        keys = list(body)
        self.assertEqual(keys[-5:], self.HEALTH_KEYS)
        self.assertEqual(keys[-6], "scrubbed_values")  # every older key is where it was
        state.set_stream_report(
            StreamReport(
                limit=640,
                followed=640,
                ignored={"heartbeat": 0, "events": 1, "telemetry": 0, "prices": 0, "candles": 4},
                names=["events.order.S-9"],
                dropped=2,
            )
        )
        _, body = asyncio.run(asgi_get(app, "/healthz"))
        self.assertEqual(body["streams_ignored"]["events"], 1)
        self.assertEqual(body["streams_ignored"]["candles"], 4)
        self.assertEqual(body["streams_ignored_names"], ["events.order.S-9"])
        self.assertEqual(body["streams_dropped"], 2)
        _, snapshot = asyncio.run(asgi_get(app, "/api/state"))
        self.assertEqual(snapshot["status"]["streams_note"]["ignored"]["events"], 1)
        self.assertEqual(snapshot["status"]["streams"], 0)  # the old key keeps its meaning


if __name__ == "__main__":
    unittest.main()
