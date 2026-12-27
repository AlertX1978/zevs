"""
Which of the node's message bus streams the dashboard follows (Patch D55).

The dashboard follows streams with one blocking `XREAD`. The set of streams is limited, and the limit
used to be one number for everything: when it was full, a stream that appeared later (the first order of
a strategy creates `events.order.<id>` and `events.position.<id>`) was ignored for good. This module
decides, from the stream keys found in Redis, which ones to follow:

* every wanted stream has a CLASS (`CLASS_NAMES`, most important first): the node heartbeat, the account,
  order and position events, the strategy telemetry, the prices (quotes, trades, mark, index, funding)
  and the candles;
* every class has a guaranteed share (`CLASS_LIMITS`), so no class can use the places of another, and the
  whole has one limit (`MAX_STREAMS`); places still free under the total go to the streams left;
* when a stream of a more important class appears and there is no free place, a followed stream of the
  least important class gives up its place; among candles the ones that matter least go first (the
  coins nobody trades, then the 5 s, 10 s, 15 s, 30 s candles, then 1 s, then 1 min);
* a candle stream of a coin that has no price stream (so no Monitor card, so no chart) is not followed at
  all: nothing can show it.

Everything here is pure (no Redis, no state): `plan_streams` takes the keys found and the keys followed
and returns what to do, so the rules are unit tested without a server.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .config import (
    CANDLE_TOPIC_PREFIX,
    DATA_TOPIC_PREFIXES,
    EVENT_TOPIC_PREFIXES,
    HEARTBEAT_TOPIC,
    MAX_STREAMS,
)
from .parser import candle_series
from .telemetry import telemetry_topic

CLASS_NAMES = ("heartbeat", "events", "telemetry", "prices", "candles")
# The most each class may follow. Worst case the node can publish: 20 strategy
# instances, at most 40 instruments (20 recorded plus 20 deployed), 6 candle series and up to 5 price
# streams per instrument. Their sum is below `MAX_STREAMS`, so by default nothing ever has to give up a place.
CLASS_LIMITS = {
    "heartbeat": 2,
    "events": 144,  # 4 account streams + 2 per strategy id: 20 live ones and 50 that ran earlier
    "telemetry": 48,  # 1 per deployment
    "prices": 200,  # 40 instruments x 5
    "candles": 240,  # 40 instruments x 6
}
# What each candle interval is worth, least valuable first to be given up (see module text).
_CANDLE_GIVE_UP_ORDER = (
    "5-SECOND",
    "10-SECOND",
    "15-SECOND",
    "30-SECOND",
    "1-SECOND",
    "1-MINUTE",
)
_PRICE_KIND_ORDER = ("data.quotes.", "data.mark_prices.", "data.trades.", "data.funding_rates.")
MAX_NAMES = 10  # names listed by /healthz
NOTE_NAMES = 6  # names listed by the snapshot note
NOTE_CANDLES = 24  # candle series listed by the snapshot note
NAME_CHARS = 120


def stream_class(topic: str) -> str | None:
    """
    Return the class of a stream topic the dashboard wants (`CLASS_NAMES`), else `None`.
    """
    if topic == HEARTBEAT_TOPIC:
        return "heartbeat"
    if topic.startswith(EVENT_TOPIC_PREFIXES):
        return "events"
    if telemetry_topic(topic):
        return "telemetry"
    if topic.startswith(CANDLE_TOPIC_PREFIX):
        return "candles" if candle_series(topic[len(CANDLE_TOPIC_PREFIX) :]) is not None else None
    if topic.startswith(DATA_TOPIC_PREFIXES):
        return "prices"
    return None


def class_index(topic: str) -> int:
    """
    Return the position of a topic's class in `CLASS_NAMES` (unknown topics sort last).
    """
    name = stream_class(topic)
    return CLASS_NAMES.index(name) if name is not None else len(CLASS_NAMES)


def price_instrument(topic: str) -> str | None:
    """
    Return the instrument id of a price stream (`data.quotes.BYBIT.BTCUSDT-LINEAR` is
    `BTCUSDT-LINEAR.BYBIT`), else `None`.
    """
    for prefix in DATA_TOPIC_PREFIXES:
        if topic.startswith(prefix):
            venue, _, symbol = topic[len(prefix) :].partition(".")
            return f"{symbol}.{venue}" if venue and symbol else None
    return None


def candle_instrument(topic: str) -> tuple[str, str] | None:
    """
    Return `(instrument id, interval)` of a candle stream topic, else `None`.
    """
    if not topic.startswith(CANDLE_TOPIC_PREFIX):
        return None
    return candle_series(topic[len(CANDLE_TOPIC_PREFIX) :])


def event_id(topic: str) -> str | None:
    """
    The strategy id of an order or position event stream (`events.order.<id>`), else `None`.
    """
    for prefix in ("events.order.", "events.position."):
        if topic.startswith(prefix):
            return topic[len(prefix) :] or None
    return None


def _value(
    topic: str, name: str, traded: Collection[str], live_ids: Collection[str]
) -> tuple[int, int]:
    """
    How much a stream matters inside its class (smaller is more valuable).
    """
    if name == "candles":
        series = candle_instrument(topic)
        if series is None:
            return (2, 0)
        instrument, interval = series
        rank = len(_CANDLE_GIVE_UP_ORDER) - 1 - _CANDLE_GIVE_UP_ORDER.index(interval)
        return (0 if instrument in traded else 1, rank)
    if name == "prices":
        instrument = price_instrument(topic)
        kind = next((i for i, p in enumerate(_PRICE_KIND_ORDER) if topic.startswith(p)), 4)
        return (0 if instrument in traded else 1, kind)
    if name == "events":
        if topic.startswith("events.account."):
            return (0, 0)
        return (1 if event_id(topic) in live_ids else 2, 0)
    return (0, 0)


def stream_priority(topic: str, key: str) -> tuple[int, str]:
    """
    Sort key of a stream: heartbeat first, then account / order / position events, then telemetry,
    prices and quotes, and the candles last. (Kept for callers that only need the order.)
    """
    return (class_index(topic), key)


@dataclass
class Plan:
    """
    What a discovery pass has to do. `follow` is in the order the streams should be seeded.
    """

    follow: list[str] = field(default_factory=list)  # new streams to seed, most important first
    drop: list[str] = field(default_factory=list)  # followed streams that give up their place
    forget: list[str] = field(default_factory=list)  # followed streams no longer in Redis
    ignored: dict[str, str] = field(default_factory=dict)  # key -> class, wanted but not followed
    unused: list[str] = field(default_factory=list)  # candle streams nothing can show


def plan_streams(
    found: Mapping[str, str],
    followed: Collection[str],
    *,
    limit: int = MAX_STREAMS,
    class_limits: Mapping[str, int] = CLASS_LIMITS,
    traded: Collection[str] = (),
    known_instruments: Collection[str] = (),
    live_ids: Collection[str] = (),
) -> Plan:
    """
    Decide which streams to follow.

    `found` maps every wanted stream key in Redis to its topic; `followed` are the keys followed now;
    `traded` the instruments with an open position or a deployed strategy; `known_instruments` the
    ones the dashboard already shows a card for; `live_ids` the strategy ids the node status lists.

    The class bounds are guaranteed SHARES, not caps: in the first pass every class gets up to its
    share (most important class first, so a lower class never takes a place from a higher one when the
    total is short); in the second pass the places still free under the total go to the streams left,
    in the same order. The order and the position stream of one strategy id are one unit: both are
    followed or both are left out. Inside the events, streams of strategies the node status lists
    come before the others; a stream that is followed stays when it ties with a newcomer.
    """
    plan = Plan()
    followed_set = set(followed)
    plan.forget = sorted(k for k in followed_set if k not in found)
    priced = {price_instrument(t) for t in found.values()} | set(known_instruments)
    units: dict[tuple[str, str], list[str]] = {}
    unit_name: dict[tuple[str, str], str] = {}
    unit_value: dict[tuple[str, str], tuple[int, int]] = {}
    for key, topic in found.items():
        name = stream_class(topic)
        if name is None:
            continue
        if name == "candles":
            series = candle_instrument(topic)
            if series is None or series[0] not in priced:
                plan.unused.append(key)
                continue
        sid = event_id(topic) if name == "events" else None
        unit = (name, f"{sid}" if sid is not None else key)
        units.setdefault(unit, []).append(key)
        unit_name[unit] = name
        value = _value(topic, name, traded, live_ids)
        unit_value[unit] = min(unit_value.get(unit, value), value)
    plan.unused.sort()
    ranked = sorted(
        units,
        key=lambda u: (
            CLASS_NAMES.index(unit_name[u]),
            *unit_value[u],
            0 if any(k in followed_set for k in units[u]) else 1,
            u[1],
        ),
    )
    counts = dict.fromkeys(CLASS_NAMES, 0)
    total = 0
    taken: set[tuple[str, str]] = set()
    for second in (False, True):
        for unit in ranked:
            if unit in taken:
                continue
            need, name = len(units[unit]), unit_name[unit]
            fits = total + need <= limit
            if not second:
                fits = fits and counts[name] + need <= class_limits.get(name, 0)
            if fits:
                taken.add(unit)
                counts[name] += need
                total += need
    for unit in ranked:
        for key in sorted(units[unit]):
            if unit in taken:
                if key not in followed_set:
                    plan.follow.append(key)
            else:
                plan.ignored[key] = unit_name[unit]
                if key in followed_set:
                    plan.drop.append(key)
    # follow the streams in seeding order: class first, order streams before position streams
    plan.follow.sort(key=lambda k: (class_index(found[k]), k))
    # a followed stream left out of every class (now unused) is dropped as well
    listed = {k for keys in units.values() for k in keys}
    plan.drop.extend(sorted(k for k in followed_set if k in found and k not in listed))
    return plan


def clean_name(value: Any) -> str:
    """
    A stream name as shown to people: text only, printable, bounded.
    """
    text = value if isinstance(value, str) else ""
    text = "".join(ch if ch.isprintable() else "?" for ch in text)
    return text[:NAME_CHARS]


def count_of(value: Any) -> int:
    """
    A non-negative whole number, else 0 (a bool is not a number here).
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, min(value, 10_000_000))


@dataclass
class StreamReport:
    """
    What the dashboard says about its streams (`/healthz` and the snapshot's status note).
    """

    limit: int = MAX_STREAMS
    followed: int = 0
    ignored: dict[str, int] = field(default_factory=lambda: dict.fromkeys(CLASS_NAMES, 0))
    names: list[str] = field(default_factory=list)
    candles_off: list[list[str]] = field(default_factory=list)
    unused: int = 0
    dropped: int = 0  # cumulative: followed streams that gave up their place

    def total_ignored(self) -> int:
        return sum(self.ignored.values())

    def clean(self) -> StreamReport:
        """
        A copy holding only values of the right type and size (the report is shown to browsers).
        """
        raw = self.ignored if isinstance(self.ignored, Mapping) else {}
        names = self.names if isinstance(self.names, list) else []
        off = self.candles_off if isinstance(self.candles_off, list) else []
        series = [
            [clean_name(item[0]), clean_name(item[1])]
            for item in off
            if isinstance(item, (list, tuple)) and len(item) == 2
        ]
        return StreamReport(
            limit=count_of(self.limit),
            followed=count_of(self.followed),
            ignored={name: count_of(raw.get(name)) for name in CLASS_NAMES},
            names=[clean_name(n) for n in names if isinstance(n, str)][:MAX_NAMES],
            candles_off=series[:NOTE_CANDLES],
            unused=count_of(self.unused),
            dropped=count_of(self.dropped),
        )

    def note(self) -> dict[str, Any] | None:
        """
        The compact note of the snapshot's status: `None` while nothing is ignored.
        """
        if self.total_ignored() == 0:
            return None
        return {
            "limit": self.limit,
            "followed": self.followed,
            "ignored": dict(self.ignored),
            "names": self.names[:NOTE_NAMES],
            "candles_off": self.candles_off[:NOTE_CANDLES],
        }

    def health(self) -> dict[str, Any]:
        """
        The `/healthz` keys (all five classes always listed, in `CLASS_NAMES` order).
        """
        return {
            "stream_limit": self.limit,
            "streams_ignored": dict(self.ignored),
            "streams_ignored_names": list(self.names),
            "streams_unused": self.unused,
            "streams_dropped": self.dropped,
        }


def report_names(ignored: Mapping[str, str], prefix_len: int) -> list[str]:
    """
    The topics of the ignored streams, the most important class first, bounded.
    """
    ordered: Iterable[str] = sorted(ignored, key=lambda k: (CLASS_NAMES.index(ignored[k]), k))
    return [clean_name(k[prefix_len:]) for k in ordered][:MAX_NAMES]
