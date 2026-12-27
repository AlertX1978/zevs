"""
Strategy telemetry (Patch 4.2 + 4.3): what the compiled strategies publish, kept in bounded memory.

A strategy built by compiler v25 or later publishes JSON messages as `Signal` data named `tlm<slot>`;
the node's message bus streams them to Redis as `data.Signal<Name>`, one stream per deployment.
Three message kinds (`k`): `meta` (the table of blocks and actions of the strategy), `bar` (once per
processed bar: block values, the actions that fired, the position and the exit levels) and `ev`
(entry / exit / skip / denial events). The exact wire format is documented in
`platform/api/compiler/telemetry.py`; `parse_telemetry` validates and bounds it here (the dashboard
never trusts a stream entry).

Everything is memory only and bounded (`TelemetryBook`):

* the latest `meta` and `bar` per strategy,
* a decision log per strategy: at most `LOG_MAX` entries and `hours` of history,
* a series per indicator output of the strategy's block table (for chart overlays and the Indicators
  block): at most `SERIES_KEYS` keys per strategy (the keys are chosen from the table, in table order, not
  from whatever is a number on one bar) and `SERIES_POINTS` points per key, kept as pairs of doubles,
* at most `MAX_STRATEGIES` strategies (a new one evicts the one silent longest, counted in `evicted`).

Nothing here talks to Redis or can change anything on the node.
"""

from __future__ import annotations

import math
import re
from array import array
from collections import deque
from typing import Any

from .config import TELEMETRY_TOPIC_PREFIX
from .safe import loads_checked

MAX_STRATEGIES = 24
LOG_MAX = 1500
# Patch D77: every `ind` row a block table can name. The compiler tracks at most 80 outputs per strategy
# (`MAX_BLOCKS` in platform/api/compiler/telemetry.py) and `parse_telemetry` takes at most MAX_BLOCKS (100) rows.
SERIES_KEYS = 100
SERIES_POINTS = 1000
MAX_BLOCKS = 100
MAX_VALUES = 120
MAX_TEXT = 300
MAX_MESSAGE_CHARS = 20_000
DEFAULT_HOURS = 6.0
RECENT = 12  # log entries returned with the latest evaluation
EVENT_KINDS = frozenset({"entry", "exit", "skip", "denied", "noentry", "act"})
LOG_KINDS = EVENT_KINDS | {"signal", "flip"}
BLOCK_KINDS = frozenset({"ind", "cond", "var", "src"})

STRATEGY_ID_RE = re.compile(r"^[A-Za-z0-9_.:()@-]{1,64}$")
KEY_RE = re.compile(r"^[0-9]{1,3}\.[A-Za-z0-9_]{1,24}$")


def telemetry_topic(topic: str) -> bool:
    """
    Return whether a stream topic carries strategy telemetry (`data.Signal<Name>`, name `tlm...`).
    """
    return topic.lower().startswith(TELEMETRY_TOPIC_PREFIX)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # an integer of 400 digits
        return None
    return number if math.isfinite(number) else None


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _value(value: Any) -> float | bool | None:
    if isinstance(value, bool):
        return value
    return _num(value)


def _int(value: Any, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _blocks(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for row in raw[:MAX_BLOCKS]:
        if not isinstance(row, dict) or not isinstance(row.get("k"), str):
            continue
        if not KEY_RE.fullmatch(row["k"]):
            continue
        wires = []
        for wire in row.get("o") or []:
            if (
                isinstance(wire, list)
                and len(wire) == 2
                and isinstance(wire[0], str)
                and isinstance(wire[1], str)
                and KEY_RE.fullmatch(wire[1])
            ):
                wires.append([wire[0][:24], wire[1]])
        kind = row.get("c") if row.get("c") in BLOCK_KINDS else "var"
        out.append(
            {
                "k": row["k"],
                "c": kind,
                "l": _text(row.get("l"), 60),
                "n": _text(row.get("n"), 40),
                "p": "price" if row.get("p") == "price" else "osc",
                "o": wires[:6],
            }
        )
    return out


def _actions(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for row in raw[:40]:
        if not isinstance(row, dict):
            continue
        wires = []
        for wire in row.get("o") or []:
            if (
                isinstance(wire, list)
                and len(wire) == 2
                and isinstance(wire[0], str)
                and isinstance(wire[1], str)
                and KEY_RE.fullmatch(wire[1])
            ):
                wires.append([wire[0][:24], wire[1]])
        out.append(
            {
                "x": _int(row.get("x"), len(out)),
                "n": _text(row.get("n"), 40),
                "l": _text(row.get("l"), 60),
                "o": wires[:6],
            }
        )
    return out


def parse_telemetry(value: Any) -> dict[str, Any] | None:
    """
    Validate one telemetry message (the JSON text of the Signal value, or its decoded object) and
    return a bounded normalized dict, or `None` when it is not a well formed v1 message (Patch DB1:
    also when a field has the wrong type, such as `"g": 5`; this function never raises).
    """
    try:
        return _parse_telemetry(value)
    except (AttributeError, LookupError, TypeError, ValueError, ArithmeticError):
        return None


def _parse_telemetry(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        if len(value) > MAX_MESSAGE_CHARS:
            return None
        try:
            value = loads_checked(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or value.get("v") != 1:
        return None
    sid = value.get("s")
    if not isinstance(sid, str) or not STRATEGY_ID_RE.fullmatch(sid):
        return None
    instrument = _text(value.get("i"), 40)
    kind = value.get("k")
    if kind == "meta":
        return {
            "t": "meta",
            "s": sid,
            "i": instrument,
            "m": _text(value.get("m"), 16),
            "cv": _int(value.get("cv")),
            "bs": _int(value.get("bs")),
            "b": _blocks(value.get("b")),
            "a": _actions(value.get("a")),
        }
    if kind == "bar":
        stamp = _num(value.get("t"))
        if stamp is None:
            return None
        raw_x = value.get("x")
        values: dict[str, float | bool | None] = {}
        if isinstance(raw_x, dict):
            for key, item in list(raw_x.items())[:MAX_VALUES]:
                if isinstance(key, str) and KEY_RE.fullmatch(key):
                    values[key] = _value(item)
        position = None
        raw_p = value.get("p")
        if isinstance(raw_p, list) and len(raw_p) == 3 and raw_p[0] in ("LONG", "SHORT"):
            position = [raw_p[0], _text(raw_p[1], 32), _num(raw_p[2])]
        levels: dict[str, float | bool | None] = {}
        raw_l = value.get("l")
        if isinstance(raw_l, dict):
            for key in ("sl", "tp", "tr", "ta", "be", "ba"):
                if key in raw_l:
                    levels[key] = _value(raw_l[key])
        fired = [
            i for i in (value.get("g") or []) if isinstance(i, int) and not isinstance(i, bool)
        ]
        counters = [_int(c) for c in (value.get("q") or [])[:3]]
        return {
            "t": "bar",
            "s": sid,
            "i": instrument,
            "m": _text(value.get("m"), 16),
            "ts": stamp,
            "n": _int(value.get("n")),
            "c": _num(value.get("c")),
            "x": values,
            "g": fired[:40],
            "p": position,
            "l": levels,
            "q": counters + [0] * (3 - len(counters)),
            "tc": _int(value.get("tc")),
        }
    if kind == "ev":
        event = value.get("e")
        stamp = _num(value.get("t"))
        if event not in EVENT_KINDS or stamp is None:
            return None
        return {
            "t": "ev",
            "s": sid,
            "i": instrument,
            "ts": stamp,
            "bt": _num(value.get("bt")) or stamp,
            "e": event,
            "r": _text(value.get("r"), 80),
            "d": _text(value.get("d")),
            "p": _num(value.get("p")),
        }
    return None


class _Points:
    """
    The newest `SERIES_POINTS` `(time, value)` points of one value, oldest first, as two arrays of doubles
    (16 bytes a point; a deque of float tuples costs about 110). Reads like a sequence of pairs.
    """

    __slots__ = ("t", "v")

    def __init__(self) -> None:
        self.t = array("d")
        self.v = array("d")

    def __len__(self) -> int:
        return len(self.t)

    def __iter__(self) -> Any:
        return zip(self.t, self.v, strict=True)

    def __getitem__(self, index: int) -> tuple[float, float]:
        return (self.t[index], self.v[index])

    def append(self, point: tuple[float, float]) -> None:
        self.t.append(point[0])
        self.v.append(point[1])
        if len(self.t) > SERIES_POINTS:
            del self.t[0]
            del self.v[0]


def ind_keys(meta: dict[str, Any] | None) -> list[str]:
    """
    The keys that get a series: the `ind` rows of the block table in table order, at most `SERIES_KEYS`.
    """
    if not meta:
        return []
    keys: list[str] = []
    for row in meta["b"]:
        if row["c"] == "ind" and row["k"] not in keys:
            keys.append(row["k"])
    return keys[:SERIES_KEYS]


class _Strategy:
    """
    The telemetry of one strategy.
    """

    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id
        self.instrument_id = ""
        self.meta: dict[str, Any] | None = None
        self.bar: dict[str, Any] | None = None
        self.bar_rx = 0.0  # wall clock when the last bar message arrived
        self.log: deque[dict[str, Any]] = deque(maxlen=LOG_MAX)
        self.series: dict[str, _Points] = {}
        self.plan: frozenset[str] = frozenset()  # the keys that get a series (from the block table)
        self.last_conds: dict[str, bool | None] = {}
        self.seq = 0
        self.bars = 0
        self.events = 0
        self.last_rx = 0.0  # wall clock of the last message (the oldest strategy is evicted first)

    def reset_graph(self) -> None:
        """
        A different graph runs under this strategy id now (a redeploy on the same coin): what was
        learned about the old one (series, condition states, block table) no longer applies.
        """
        self.series.clear()
        self.last_conds.clear()
        self.meta = None
        self.plan = frozenset()

    def set_meta(self, meta: dict[str, Any]) -> None:
        """
        A block table arrived (or was sent again). The keys that get a series are planned from it; a key that
        stays keeps its points, a key that left the table loses them.
        """
        self.meta = meta
        self.plan = frozenset(ind_keys(meta))
        for key in [k for k in self.series if k not in self.plan]:
            del self.series[key]


class TelemetryBook:
    """
    Bounded in-memory store of the telemetry of every strategy the dashboard hears from.
    """

    def __init__(self, hours: float = DEFAULT_HOURS) -> None:
        self.hours = min(max(float(hours), 0.1), 48.0)
        self.strategies: dict[str, _Strategy] = {}
        self.messages = 0
        self.dropped = 0
        self.evicted = 0

    def clear(self) -> None:
        """
        Forget everything (the trading state was reset).
        """
        self.strategies.clear()

    # ---------------------------------------------------------------- reducer

    def apply(self, msg: dict[str, Any], now: float) -> None:
        """
        Fold one parsed message (`parse_telemetry`) into the book.
        """
        sid = msg["s"]
        strategy = self.strategies.get(sid)
        if strategy is None:
            if len(self.strategies) >= MAX_STRATEGIES:
                # the strategy that has been silent longest makes room (a stopped deployment)
                oldest = min(self.strategies.values(), key=lambda s: s.last_rx)
                del self.strategies[oldest.strategy_id]
                self.evicted += 1
            strategy = self.strategies[sid] = _Strategy(sid)
        strategy.last_rx = now
        self.messages += 1
        if msg["i"]:
            strategy.instrument_id = msg["i"]
        kind = msg["t"]
        if kind == "meta":
            if strategy.meta is not None and strategy.meta["m"] != msg["m"]:
                strategy.reset_graph()
            strategy.set_meta(msg)
        elif kind == "bar":
            self._bar(strategy, msg, now)
        else:
            self._event(strategy, msg, now)

    def _add(self, strategy: _Strategy, now: float, entry: dict[str, Any]) -> None:
        if entry["ts"] < now - self.hours * 3600.0:
            return  # older than the history that is kept (a replayed stream entry)
        strategy.seq += 1
        entry["n"] = strategy.seq
        entry["s"] = strategy.strategy_id
        entry["i"] = strategy.instrument_id
        strategy.log.append(entry)
        horizon = now - self.hours * 3600.0
        while strategy.log and strategy.log[0]["ts"] < horizon:
            strategy.log.popleft()

    def _event(self, strategy: _Strategy, msg: dict[str, Any], now: float) -> None:
        strategy.events += 1
        self._add(
            strategy,
            now,
            {
                "ts": msg["ts"],
                "bt": msg["bt"],
                "kind": msg["e"],
                "text": msg["r"],
                "detail": msg["d"],
                "price": msg["p"],
            },
        )

    def _labels(self, strategy: _Strategy) -> dict[str, dict[str, Any]]:
        meta = strategy.meta
        return {row["k"]: row for row in meta["b"]} if meta else {}

    def _bar(self, strategy: _Strategy, msg: dict[str, Any], now: float) -> None:
        if strategy.meta is not None and msg["m"] and msg["m"] != strategy.meta["m"]:
            strategy.reset_graph()  # a bar of another graph: wait for its block table
        strategy.bar = msg
        strategy.bar_rx = now
        strategy.bars += 1
        stamp = msg["ts"]
        labels = self._labels(strategy)
        for key, value in msg["x"].items():
            if isinstance(value, bool) or value is None:
                continue
            if key not in strategy.plan:
                continue  # only the indicator outputs of the block table are kept (no table yet: nothing)
            points = strategy.series.get(key)
            if points is None:
                points = strategy.series[key] = _Points()
            if not len(points) or points[-1][0] < stamp:
                points.append((stamp, value))
        meta = strategy.meta
        if meta is not None:
            for index in msg["g"]:
                action = next((a for a in meta["a"] if a["x"] == index), None)
                if action is not None:
                    self._add(
                        strategy,
                        now,
                        {
                            "ts": stamp,
                            "bt": stamp,
                            "kind": "signal",
                            "text": f"{action['l'] or action['n']} signal: condition true",
                            "detail": self._why(strategy, action["o"], msg["x"], labels),
                            "price": msg["c"],
                        },
                    )
        flips = 0
        for key, row in labels.items():
            if row["c"] != "cond" or key not in msg["x"]:
                continue
            value = msg["x"][key]
            before = strategy.last_conds.get(key, "unset")
            strategy.last_conds[key] = value if isinstance(value, bool) else None
            if before == "unset" or before == strategy.last_conds[key] or flips >= 5:
                continue
            flips += 1
            self._add(
                strategy,
                now,
                {
                    "ts": stamp,
                    "bt": stamp,
                    "kind": "flip",
                    "text": f"{row['l'] or row['n']}: {_word(before)} -> {_word(value)}",
                    "detail": self.explain(strategy, row["o"], msg["x"]),
                    "price": msg["c"],
                },
            )

    def _why(
        self,
        strategy: _Strategy,
        wires: list[list[str]],
        values: dict[str, Any],
        labels: dict[str, dict[str, Any]],
    ) -> str:
        """
        What an action reads, and (one level down) what the condition it reads compared.
        """
        text = self.explain(strategy, wires, values)
        for _port, key in wires[:1]:
            row = labels.get(key)
            if row is not None and row["o"]:
                text += " | " + self.explain(strategy, row["o"], values)
        return text

    def explain(self, strategy: _Strategy, wires: list[list[str]], values: dict[str, Any]) -> str:
        """
        "<input> = <value>" for the wires of a block, e.g. `a EMA (10) = 101.2; b EMA (30) = 100.9`.
        """
        labels = self._labels(strategy)
        parts = []
        for port, key in wires[:4]:
            row = labels.get(key)
            name = (row["l"] or row["n"]) if row else key
            parts.append(f"{port} {name} = {_show(values.get(key))}")
        return "; ".join(parts)

    # ---------------------------------------------------------------- queries

    def latest(self, strategy_id: str | None = None, *, now: float) -> dict[str, Any]:
        """
        The latest evaluation of one strategy (with its block table), or a light summary of every
        strategy.
        """
        if strategy_id is not None:
            strategy = self.strategies.get(strategy_id)
            return self._latest(strategy, now, full=True) if strategy else {}
        return {
            "strategies": [self._latest(s, now, full=False) for s in self.strategies.values()],
            "dropped": self.dropped,
        }

    def _latest(self, strategy: _Strategy, now: float, *, full: bool) -> dict[str, Any]:
        bar = strategy.bar
        out: dict[str, Any] = {
            "strategy_id": strategy.strategy_id,
            "instrument_id": strategy.instrument_id,
            "bars": strategy.bars,
            "events": strategy.events,
            "age_s": (now - strategy.bar_rx) if bar is not None else None,
            "bar": None
            if bar is None
            else {
                "t": bar["ts"],
                "c": bar["c"],
                "g": bar["g"],
                "p": bar["p"],
                "l": bar["l"],
                "q": bar["q"],
                "tc": bar["tc"],
                **({"x": bar["x"]} if full else {}),
            },
        }
        if full:
            meta = strategy.meta
            out["meta"] = (
                None if meta is None else {k: meta[k] for k in ("m", "cv", "bs", "b", "a")}
            )
            out["recent"] = list(strategy.log)[-RECENT:]
        return out

    def log(
        self,
        strategy_id: str | None,
        *,
        since: float | None = None,
        limit: int = 200,
        kinds: frozenset[str] | None = None,
        now: float,
    ) -> list[dict[str, Any]]:
        """
        The log entries of one strategy (or of all), oldest first, newest `limit` of those after
        `since` (a UNIX time) of the wanted `kinds`.
        """
        horizon = now - self.hours * 3600.0
        sources = (
            [self.strategies[strategy_id]]
            if strategy_id is not None and strategy_id in self.strategies
            else ([] if strategy_id is not None else list(self.strategies.values()))
        )
        entries = [
            e
            for s in sources
            for e in s.log
            if e["ts"] >= horizon
            and (since is None or e["ts"] > since)
            and (kinds is None or e["kind"] in kinds)
        ]
        entries.sort(key=lambda e: (e["ts"], e["s"], e["n"]))
        return entries[-limit:]

    def series(
        self, strategy_id: str, keys: list[str], *, since: float | None = None
    ) -> dict[str, list[list[float]]]:
        """
        The `[time s, value]` points of the wanted block values, oldest first.
        """
        strategy = self.strategies.get(strategy_id)
        out: dict[str, list[list[float]]] = {}
        if strategy is None:
            return out
        for key in keys:
            points = strategy.series.get(key)
            if points is not None:
                out[key] = [[t, v] for t, v in points if since is None or t > since]
        return out

    def summary(self) -> dict[str, Any]:
        """
        Sizes, for the health of the book.
        """
        return {
            "strategies": len(self.strategies),
            "messages": self.messages,
            "dropped": self.dropped,
            "evicted": self.evicted,
            "log_entries": sum(len(s.log) for s in self.strategies.values()),
            "series_points": sum(
                len(p) for s in self.strategies.values() for p in s.series.values()
            ),
        }


def _word(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "no value"


def _show(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "no value"
    return f"{value:.6g}"
