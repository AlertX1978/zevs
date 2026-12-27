"""
Patch 5.3: the forecast source of a Kronos backtest.

The sandboxed backtester has no network: the API precomputes the forecasts before the run (seeded, cached
on disk, see `platform_api/forecast_prep.py`) and puts them into the job as ONE table:

    "forecasts": {"version": 1,
                  "every": {"<block index>": <every N bars>, ...},
                  "nodes": {"<block index>": [[made_open_ns, base_close, close, high, low, spread|null], ...]}}

`made_open_ns` is the OPEN time of the bar the forecast was made on (built from that bar and the bars
before it only); the rows are strictly ascending. `TableFeed` is what the strategy's `kronos_set` gets:
`get(i, open_ns)` returns the newest row made on a bar BEFORE `open_ns` - the same one-bar-later view a
live run has (the forecast arrives after the bar closed) - and nothing else. No I/O, no clock, no
randomness, so a re-run gives the same trades.

`schedule` is the schedule both sides share (`fire_bars` is its simpler, window-less form, kept for tests): a block requests a forecast on the bars whose open time,
counted in whole bars since the epoch, is a multiple of N, and once on the first bar of a run (live: when
the history replay ends). The API uses the same rule to decide what to precompute.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Callable
from typing import Any

VERSION = 1
MAX_ROWS = (
    20_000  # rows over all blocks of one job (the API caps a run at 5,000; the job file at 2 MiB)
)
MAX_BLOCKS = 16
MAX_EVERY = 1000


def aligned(open_ns: int, bar_ns: int, every: int) -> bool:
    """
    Whether a forecast is due on the bar that opened at `open_ns` (the every-N-bars schedule).
    """
    return (open_ns // bar_ns) % max(1, every) == 0


def fire_bars(open_times: list[int], bar_ns: int, every: int) -> list[int]:
    """
    The bars of a run (open times, ascending) a block requests a forecast on: the first one and every
    aligned one.
    """
    out = []
    for k, t in enumerate(open_times):
        if k == 0 or aligned(t, bar_ns, every):
            out.append(t)
    return out


def schedule(
    open_times: list[int], bar_ns: int, every: int, window_ok: Callable[[int], bool]
) -> tuple[list[int], int]:
    """
    THE schedule of a Kronos block over a run (the strategy's own rule, shared by the API's plan and the
    test stub): `(made, skipped)`. A forecast is made on the first bar with a full window (`window_ok(t)`:
    `lookback` consecutive bars end at the bar opened at `t`), then on every aligned bar that has one.
    `skipped` counts the scheduled bars (the first bar of the run, the aligned ones) with no usable window
    (too little history before the run, or a gap in the bars).
    """
    made: list[int] = []
    skipped = 0
    started = False
    for k, t in enumerate(open_times):
        scheduled = k == 0 or aligned(t, bar_ns, every)
        if started and not scheduled:
            continue
        if not window_ok(t):
            skipped += 1 if scheduled else 0
            continue
        started = True
        made.append(t)
    return made, skipped


class TableFeed:
    """
    The strategy's forecast source in a backtest (see the module text).
    """

    def __init__(self, nodes: dict[int, list[tuple[Any, ...]]]) -> None:
        self._rows = {i: list(rows) for i, rows in nodes.items()}
        self._keys = {i: [int(r[0]) for r in rows] for i, rows in self._rows.items()}
        self.lookups = 0

    @property
    def count(self) -> int:
        return sum(len(rows) for rows in self._rows.values())

    def submit(self, *_args: Any) -> None:
        return None  # everything was computed before the run

    def problem(self) -> str | None:
        return None

    def get(self, i: int, open_ns: int) -> tuple[Any, ...] | None:
        self.lookups += 1
        keys = self._keys.get(i)
        if not keys:
            return None
        pos = bisect.bisect_left(keys, open_ns) - 1  # strictly earlier than this bar
        return self._rows[i][pos] if pos >= 0 else None


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def parse(doc: Any) -> tuple[TableFeed, dict[int, int]]:
    """
    Validate the (untrusted) table of a job. Raises ValueError with the reason.
    """
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        raise ValueError("forecast table: unsupported version")
    nodes_raw, every_raw = doc.get("nodes"), doc.get("every")
    if not isinstance(nodes_raw, dict) or not isinstance(every_raw, dict):
        raise ValueError("forecast table: nodes / every missing")
    if len(nodes_raw) > MAX_BLOCKS:
        raise ValueError("forecast table: too many blocks")
    total = 0
    nodes: dict[int, list[tuple[Any, ...]]] = {}
    for key, rows in nodes_raw.items():
        i = int(key)
        if not isinstance(rows, list):
            raise ValueError("forecast table: rows must be a list")
        total += len(rows)
        if total > MAX_ROWS:
            raise ValueError("forecast table: too many rows")
        clean: list[tuple[Any, ...]] = []
        last = -1
        for row in rows:
            if not isinstance(row, list) or len(row) != 6:
                raise ValueError(
                    "forecast table: a row is not [made, base, close, high, low, spread]"
                )
            made = row[0]
            if isinstance(made, bool) or not isinstance(made, int) or made <= last:
                raise ValueError("forecast table: rows must be strictly ascending by time")
            last = made
            base, close, high, low = (_num(v) for v in row[1:5])
            if None in (base, close, high, low) or not base or base <= 0:
                raise ValueError("forecast table: a price is missing or not finite")
            spread = None if row[5] is None else _num(row[5])
            if row[5] is not None and spread is None:
                raise ValueError("forecast table: spread is not finite")
            clean.append((made, base, close, high, low, spread))
        nodes[i] = clean
    every: dict[int, int] = {}
    for key, n in every_raw.items():
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_EVERY:
            raise ValueError("forecast table: every must be a whole number of bars")
        every[int(key)] = n
    return TableFeed(nodes), every


def attach(strategy: Any, doc: Any) -> dict[str, Any] | None:
    """
    Hand the table of the job to a strategy that has Kronos blocks. Returns None for a strategy without
    them; otherwise a summary for the result: `{"used": bool, "message": str, "forecasts": int}`.
    """
    plan_fn = getattr(strategy, "kronos_plan", None)
    set_fn = getattr(strategy, "kronos_set", None)
    if not callable(plan_fn) or not callable(set_fn):
        return None
    if doc is None:
        return {
            "used": False,
            "message": "the job carried no precomputed forecasts: the Kronos blocks have no value",
            "forecasts": 0,
        }
    try:
        feed, every = parse(doc)
    except (ValueError, TypeError) as exc:
        return {"used": False, "message": str(exc)[:200], "forecasts": 0}
    set_fn(feed, every)
    return {
        "used": True,
        "message": f"{feed.count} precomputed forecasts",
        "forecasts": feed.count,
    }


def warnings_for(info: dict[str, Any] | None) -> list[dict[str, str]]:
    """
    The result warning for a Kronos strategy that ran without its forecasts (nothing otherwise).
    """
    if not info or info.get("used"):
        return []
    return [
        {
            "severity": "warning",
            "code": "kronos_forecasts_missing",
            "message": "The Kronos forecast blocks ran without forecasts (their outputs have no "
            f"value, except fresh, which is false, so a rule on not fresh is true then): {info.get('message', '')}",
        }
    ]
