"""
Patch 2.4d-1: the multi-timeframe Bars block.

One `bars` node can carry up to four timeframes of the SAME instrument. They are fixed slots, so the
node spec (and with it the validator and the web builder) keeps static ports:

    slot 1  param `interval`    output port `bar`     (the original single-interval Bars block)
    slot 2  param `interval_2`  output port `bar_2`   ("" = unused)
    slot 3  param `interval_3`  output port `bar_3`
    slot 4  param `interval_4`  output port `bar_4`

`trigger_interval` picks the timeframe that drives the strategy ("" = slot 1's, which is exactly the
old behaviour). Rules and actions are evaluated on every CLOSED bar of the trigger timeframe; a
block fed by another timeframe shows the value of that timeframe's last bar that had closed at or
before the trigger bar's close (no look-ahead).

Production of the bars: the strategy subscribes to ONE series, the shortest selected timeframe (the
"base"), and builds every longer timeframe itself from the closed base bars, aligned to the UTC
epoch (see `AGGREGATOR_SOURCE`). Backtest and live therefore run the same code on the same series.
Every timeframe must be a whole multiple of the base so the buckets are exact.

A graph with one timeframe (all extra params at their defaults) takes none of these paths: it
compiles exactly as before.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SLOT_PARAMS = ("interval", "interval_2", "interval_3", "interval_4")
SLOT_PORTS = ("bar", "bar_2", "bar_3", "bar_4")
EXTRA_PARAMS = ("interval_2", "interval_3", "interval_4", "trigger_interval")
MAX_TIMEFRAMES = len(SLOT_PARAMS)

# Patch D45: supplementary Market bars blocks (another coin's bars). Feed `f` (1..MAX_FEEDS, in the order of
# the node ids of the USED blocks) timeframe slot `s` has the clock `FEED_CLOCK_BASE * f + s`; the main
# Bars block keeps the clocks 1-4, so every number below 10 is a main slot and every number from 11 up is
# a feed timeframe. The same machinery (clock, held values, `_process_tf<clock>`) serves both.
FEED_TYPE = "market_bars"
MAX_FEEDS = 3
FEED_CLOCK_BASE = 10


def configured(params: dict[str, Any]) -> list[tuple[int, str]]:
    """
    The configured timeframes as (slot, interval) in slot order. Slot 1 is always present.
    """
    return [(i + 1, params[p]) for i, p in enumerate(SLOT_PARAMS) if params.get(p)]


def is_multi(params: dict[str, Any]) -> bool:
    return len(configured(params)) > 1


def port_slot(port: str) -> int | None:
    return SLOT_PORTS.index(port) + 1 if port in SLOT_PORTS else None


def trigger_slot(params: dict[str, Any]) -> int:
    """
    The slot of the trigger timeframe ("" = slot 1). Only valid for a graph that passed `validate`.
    """
    trig = params.get("trigger_interval") or ""
    if not trig:
        return 1
    for slot, interval in configured(params):
        if interval == trig:
            return slot
    return 1


def base_slot(params: dict[str, Any]) -> int:
    """
    The slot of the shortest timeframe (ties impossible: duplicates are rejected).
    """
    from .registry import interval_seconds

    return min(configured(params), key=lambda s: interval_seconds(s[1]))[0]


def interval_of(params: dict[str, Any], slot: int) -> str:
    return params[SLOT_PARAMS[slot - 1]]


def ratio(params: dict[str, Any], slot: int) -> int:
    """
    How many base bars make one bar of `slot`'s timeframe.
    """
    from .registry import interval_seconds

    base = interval_seconds(interval_of(params, base_slot(params)))
    return interval_seconds(interval_of(params, slot)) // base


def is_slower(params: dict[str, Any], slot: int, than: int) -> bool:
    """
    Whether timeframe `slot` is strictly longer than timeframe `than` (Patch D44).
    """
    from .registry import interval_seconds

    return interval_seconds(interval_of(params, slot)) > interval_seconds(interval_of(params, than))


def validate(params: dict[str, Any], label: str = "bars") -> list[tuple[str, str, str | None]]:
    """
    Rules of one Bars block as (code, message, param). Run on cleaned parameters. `label` (Patch D45) is
    the block's name in the messages: a Market bars block has the same rules (and no trigger).
    """
    from .registry import interval_seconds

    issues: list[tuple[str, str, str | None]] = []
    cfg = configured(params)
    seen: dict[str, int] = {}
    for slot, interval in cfg:
        if interval in seen:
            issues.append(
                (
                    "duplicate_timeframe",
                    f"{label}: timeframe {interval} is selected twice (slots {seen[interval]} and "
                    f"{slot}); every timeframe may appear once",
                    SLOT_PARAMS[slot - 1],
                )
            )
        else:
            seen[interval] = slot
    trig = params.get("trigger_interval") or ""
    if trig and trig not in seen:
        issues.append(
            (
                "trigger_not_selected",
                f"{label}: trigger_interval {trig} is not one of the selected timeframes "
                f"({', '.join(i for _, i in cfg)})",
                "trigger_interval",
            )
        )
    if not issues and len(cfg) > 1:
        base = min(interval_seconds(i) for _, i in cfg)
        for slot, interval in cfg:
            if interval_seconds(interval) % base:
                shortest = next(i for _, i in cfg if interval_seconds(i) == base)
                issues.append(
                    (
                        "timeframe_not_multiple",
                        f"{label}: {interval} is not a whole multiple of the shortest timeframe "
                        f"({shortest}); pick timeframes that divide evenly (for example 1m, 15m, 1h)",
                        SLOT_PARAMS[slot - 1],
                    )
                )
    return issues


@dataclass(frozen=True)
class Feed:
    """
    A used Market bars block (Patch D45): its number (1..MAX_FEEDS, by node id), node id and clean params.
    """

    index: int
    node_id: str
    params: dict[str, Any]

    @property
    def instrument_id(self) -> str:
        return str(self.params["instrument_id"])

    def clock(self, slot: int) -> int:
        return FEED_CLOCK_BASE * self.index + slot

    def timeframes(self) -> list[tuple[int, str]]:
        return configured(self.params)

    @property
    def base(self) -> int:
        """
        The slot of the feed's shortest timeframe: the series subscribed for this coin.
        """
        return base_slot(self.params)


def feeds_of(analysis: Any) -> list[Feed]:
    """
    The USED Market bars blocks of a graph, numbered from 1 in the order of their node ids (an unused
    block costs nothing and has no number).
    """
    if analysis.graph is None:
        return []
    ids = sorted(
        n.id for n in analysis.graph.nodes if n.type == FEED_TYPE and n.id in analysis.used
    )
    return [Feed(i + 1, nid, analysis.params[nid]) for i, nid in enumerate(ids[:MAX_FEEDS])]


def is_feed_clock(clock: int) -> bool:
    return clock >= FEED_CLOCK_BASE


def feed_of_clock(feeds: list[Feed], clock: int) -> Feed:
    return next(f for f in feeds if f.index == clock // FEED_CLOCK_BASE)


def clock_interval(bars_params: dict[str, Any], feeds: list[Feed], clock: int) -> str:
    """
    The interval (like "1-HOUR") of a clock: a slot of the main Bars block or a feed timeframe.
    """
    if clock < FEED_CLOCK_BASE:
        return interval_of(bars_params, clock)
    return interval_of(feed_of_clock(feeds, clock).params, clock % FEED_CLOCK_BASE)


def clock_seconds(bars_params: dict[str, Any], feeds: list[Feed], clock: int) -> int:
    from .registry import interval_seconds

    return interval_seconds(clock_interval(bars_params, feeds, clock))


def clock_port(clock: int) -> str:
    """
    The Bars / Market bars output port of a clock.
    """
    return SLOT_PORTS[clock % FEED_CLOCK_BASE - 1]


NEUTRAL = 0  # clock of a stateless constant: evaluated wherever it is needed
_NEUTRAL_VARIABLE_KINDS = ("constant", "input")


def compute_clocks(analysis: Any) -> dict[str, int]:
    """
    The clock of every node of a valid graph: the slot (1-4) whose closed bars drive it, or NEUTRAL.

    * a node fed only by one timeframe's bars (directly or through blocks of that timeframe) runs
      when that timeframe's bar closes, and nothing else changes its state;
    * a node that mixes timeframes, or reads the strategy's own state (built-ins such as `position_qty`,
      calculated / state variables), runs on the trigger timeframe, reading the held last-closed
      values of the others;
    * constants and constant / input variables are NEUTRAL; actions and risk blocks run on the trigger.

    A single-timeframe graph puts every node on slot 1 (= the trigger).
    """
    from . import conditions_pack, direction_pack, kronos
    from .registry import NODE_SPECS

    assert analysis.graph is not None
    nodes = {n.id: n for n in analysis.graph.nodes}
    bars_id = next(nid for nid, n in nodes.items() if n.type == "bars")
    trig = trigger_slot(analysis.params[bars_id])
    feeds = feeds_of(analysis)
    feed_by_node = {f.node_id: f for f in feeds}
    incoming: dict[str, list[tuple[str, str]]] = {nid: [] for nid in nodes}
    for e in analysis.graph.edges:
        incoming[e.target].append((e.source, e.source_port))
    implicit: dict[str, list[str]] = {nid: [] for nid in nodes}
    for src, dst in analysis.implicit:
        implicit[dst].append(src)
    clock: dict[str, int] = {}
    for nid in analysis.order:
        node = nodes[nid]
        spec = NODE_SPECS[node.type]
        if node.type in ("bars", FEED_TYPE):
            clock[nid] = NEUTRAL
            continue
        if spec.category in ("action", "risk") or node.type in direction_pack.TYPES:
            clock[nid] = trig  # Patch 2.6: Direction / Filter / Bias are gates of the trigger clock
            continue
        if node.type == "variable":
            kind = analysis.variables[analysis.params[nid]["name"]].kind
            clock[nid] = NEUTRAL if kind in _NEUTRAL_VARIABLE_KINDS else trig
            continue
        if node.type in conditions_pack.TYPES and conditions_pack.persistent(
            node.type, analysis.params[nid]
        ):
            # Patch D7: state the node saves and restores is stored per TRIGGER bar (one `ts`), so
            # these blocks count trigger bars and read the held values of other timeframes
            clock[nid] = trig
            continue
        found: set[int] = set()
        for src, port in incoming[nid]:
            if nodes[src].type == "bars":
                found.add(port_slot(port) or trig)
            elif nodes[src].type == FEED_TYPE:
                feed = feed_by_node.get(src)  # an unused block has no clock (nothing reads it)
                found.add(feed.clock(port_slot(port) or 1) if feed else trig)
            elif clock[src] != NEUTRAL:
                found.add(clock[src])
        for src in implicit[nid]:
            if clock[src] != NEUTRAL:
                found.add(clock[src])
        parsed = analysis.exprs.get(nid)
        if parsed is not None and parsed.builtins:
            found.add(trig)
        if not found:
            stateless = node.type in ("constant", "get_variable")
            clock[nid] = NEUTRAL if stateless else trig
        else:
            clock[nid] = found.pop() if len(found) == 1 else trig
        if (
            node.type == kronos.NODE_TYPE
            and clock[nid] != trig
            and clock_seconds(analysis.params[bars_id], feeds, clock[nid])
            > clock_seconds(analysis.params[bars_id], feeds, trig)
        ):
            # Patch D44: a Kronos block on a timeframe SLOWER than the trigger keeps its window on its
            # own bars (`_kr_push`, in that timeframe's function) but its outputs are looked up at
            # every TRIGGER evaluation (a forecast made at the close of its bar is usable from the
            # first trigger bar that opens after that close), so the block runs on the trigger clock
            # (Patch D45: the same for a block on a supplementary coin's timeframe)
            clock[nid] = trig
    return clock


# The runtime embedded in a generated multi-timeframe strategy (plain builtins only, no imports).
# `_Aggregator.push` takes one CLOSED base bar (ts_event = close time) and returns the closed bars of
# the coarser timeframe that this base bar completes:
#   * buckets are aligned to the UTC epoch: bucket k covers [k*step, (k+1)*step) by OPEN time;
#   * a bucket is emitted the moment its last base bar closes (ts_event == bucket end), never earlier,
#     so a higher-timeframe bar is only ever visible after it has closed;
#   * a bucket whose last base bar is missing (data gap) is emitted when the next bucket begins;
#   * the first bucket seen is dropped if it started mid-way (start-up / history that starts inside a
#     bucket): an incomplete bar is never used.
AGGREGATOR_SOURCE = '''
class _AggBar:
    """
    A closed bar of a timeframe built from base bars (same fields the graph reads from a Bar).
    """

    __slots__ = ("open", "high", "low", "close", "volume", "ts_event", "ts_init")

    def __init__(self, open_, high, low, close, volume, ts_event):
        self.open = open_
        self.high = high
        self.low = low
        self.close = close
        self.volume = volume
        self.ts_event = ts_event
        self.ts_init = ts_event


class _Aggregator:
    """
    Builds the closed bars of a coarser timeframe from closed base bars (epoch-aligned buckets).
    """

    def __init__(self, step_ns: int, base_ns: int) -> None:
        self.step_ns = step_ns
        self.base_ns = base_ns
        self.bucket = None
        self.count = 0
        self.skip = False
        self.fresh = True
        self.open = self.high = self.low = self.close = self.volume = 0.0

    def push(self, bar) -> list:
        ts = int(bar.ts_event)
        start = ts - self.base_ns
        bucket = start // self.step_ns
        done = []
        if bucket != self.bucket:
            if self.count:
                done.append(self._emit())
            self.bucket = bucket
            self.count = 0
            self.skip = self.fresh and start != bucket * self.step_ns
            self.fresh = False
        if self.skip:
            return done
        high, low = float(bar.high), float(bar.low)
        if self.count == 0:
            self.open, self.high, self.low, self.volume = float(bar.open), high, low, 0.0
        else:
            self.high = max(self.high, high)
            self.low = min(self.low, low)
        self.close = float(bar.close)
        self.volume += float(bar.volume)
        self.count += 1
        if ts == (bucket + 1) * self.step_ns:
            done.append(self._emit())
        return done

    def _emit(self) -> _AggBar:
        self.count = 0
        end = (self.bucket + 1) * self.step_ns
        return _AggBar(self.open, self.high, self.low, self.close, self.volume, end)
'''
