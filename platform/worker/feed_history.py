"""
Patch D45b: the other coins of a backtest (Market bars blocks).

A compiled strategy with supplementary coins (`feeds_plan` / `feeds_set`, see `compiler/feeds.py`) reads the
bars of other instruments. The runner asks the strategy what it needs (`feeds_plan(first main bar's open)`),
this module reads it from the catalog and hands it over:

* per feed: the instrument definition (data only: it is added to the engine, nothing is ever ordered on it),
  the closed bars of its BASE series with a close at or before the cut (the history: the window the plan
  asks for, `bars` = need + margin, handed over through `feeds_set` before the strategy starts) and the
  bars after the cut up to the last main bar (the data: `add_data`, delivered by the engine in simulated
  time next to the main series);
* everything is checked HERE, because a strategy that cannot use what it was given does not fail: an
  unusable history is "not handed over" (a backtest then runs cold) and a missing instrument ends the
  strategy `STOPPED` with no evaluation. Neither may become a silent empty or cold result, so a missing
  instrument, a series with no bar in the range, a history that is shorter than the plan's need or has a
  row that cannot be turned into a real bar, are job errors that name the coin.

Bounded: one feed series may hold `MAX_FEED_BARS` bars and the main series plus every feed at most
`MAX_TOTAL_BARS` (the sandbox holds them all in memory). With 1-minute bars that is
about 277 days for a traded coin and ONE other coin, about 138 days with three other coins (5-minute bars: five times that;
days = cap / number of coins / 1,440 bars a day, rounded down, as `cap_hint` computes).
The bars are read by the sandbox from the catalog: the job carries only the feeds' names (a few hundred
bytes), so the 2 MiB job limit is unaffected.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

NS = 1_000_000_000
MAX_FEEDS = 3
# The worker gives a job a limit on its address space, and the engine's own arenas already take most of it. The
# bound on the bars below was tried out in the backtester image with the block trace on and keeps a good distance
# to the largest run that completed.
MAX_FEED_BARS = 800_000  # one feed series (it can never be more than the total)
MAX_TOTAL_BARS = 800_000  # the main series and every feed together


class FeedError(Exception):
    """
    A user-correctable problem with the other coins' data (the runner turns it into a job error).
    """


@dataclass
class FeedData:
    """
    What one feed needs in the engine: its instrument, the bars after the cut, and the history rows.
    """

    number: int
    instrument_id: str
    bar_type: str
    base_ns: int
    cut_ns: int
    instrument: Any = None
    # closes after the cut, ascending, one per close (a duplicate close: the LAST stored bar wins, as in the
    # history); the runner empties it once the engine has the bars (only the counters below stay)
    bars: list[Any] = field(default_factory=list)
    history: list[list[float]] = field(default_factory=list)  # [close_ns, o, h, l, c, v]
    count: int = 0  # bars after the cut
    last_ts_init: int = 0
    # base-grid closes in (cut, last main close] that the series lacks: all of them, and the parts of that
    # before the coin's first bar and after its last bar (those are stale or absent values, not isolated holes)
    holes: int = 0
    missing_before_first: int = 0
    missing_after_last: int = 0

    @property
    def payload(self) -> dict[str, Any]:
        return {"cut_ns": self.cut_ns, "bars": self.history}


# (instrument_id, bar_type, start_ns, end_ns) -> (instrument or None, bars of the series in [start, end])
Reader = Callable[[str, str, int, int], tuple[Any, list[Any]]]


def coin_of(instrument_id: str) -> str:
    return str(instrument_id).split("-")[0]


def label(plan_row: dict[str, Any], names: dict[int, str]) -> str:
    """
    How a message names a feed: the coin and the Market bars block that reads it.
    """
    block = names.get(int(plan_row["feed"]))
    coin = coin_of(plan_row["instrument_id"])
    return (
        f"{coin} (Market bars block '{block}')"
        if block
        else f"{coin} (other coin {plan_row['feed']})"
    )


def check_job_feeds(plan: dict[str, Any], job_feeds: Any) -> dict[int, str]:
    """
    The job's own list of feeds (what the API read from the compile: instrument and base series per block)
    must agree with the module's; the module is the authority. Returns feed number -> block id.
    """
    names: dict[int, str] = {}
    if job_feeds is None:
        raise FeedError(
            "the job has no list of the strategy's other coins (`feeds`): compile the strategy again"
        )
    if not isinstance(job_feeds, list):
        raise FeedError("the job's list of other coins is malformed")
    by_number = {int(f["feed"]): f for f in plan["feeds"]}
    seen: set[int] = set()
    for row in job_feeds:
        try:
            number = int(row["index"])
            mine = by_number[number]
            same = (
                str(row["instrument_id"]) == mine["instrument_id"]
                and str(row["bar_type"]) == mine["bar_type"]
            )
        except (KeyError, TypeError, ValueError):
            raise FeedError("the job's list of other coins is malformed") from None
        if not same:
            raise FeedError(
                f"the job names {row.get('instrument_id')} ({row.get('bar_type')}) as other coin "
                f"{number} but the strategy reads {mine['instrument_id']} ({mine['bar_type']}): "
                "compile the strategy again"
            )
        seen.add(number)
        if isinstance(row.get("node_id"), str):
            names[number] = row["node_id"][:40]
    if seen != set(by_number):
        raise FeedError(
            "the job's list of other coins does not match the strategy's: compile it again"
        )
    return names


def expected_bars(span_ns: int, base_ns: int) -> int:
    return max(0, span_ns // base_ns) + 1


def cap_hint(series: int) -> str:
    """
    What the total cap means for `series` series (the traded coin plus its other coins), in 1-minute days.
    """
    per = MAX_TOTAL_BARS // max(1, series)
    return (
        f"with {series} coins in all that is about {per:,} bars each, about {per // 1440:,} days of "
        "1-minute bars (5 times as many days of 5-minute bars)"
    )


def check_caps(plan: dict[str, Any], from_ns: int, last_close_ns: int, main_bars: int) -> None:
    """
    Refuse before anything is read when the series cannot fit (an upper bound from the time span).
    """
    if len(plan["feeds"]) > MAX_FEEDS:
        raise FeedError(f"a backtest reads at most {MAX_FEEDS} other coins")
    total = main_bars
    for row in plan["feeds"]:
        # each series from its OWN reach (what `load` reads: its cut minus its history), not from the
        # earliest reach of any feed; a plan row without a cut (a unit test) counts from `from_ns`
        reach = from_ns
        if "cut_ns" in row and "bars" in row:
            reach = int(row["cut_ns"]) - int(row["bars"]) * int(row["base_ns"])
        count = expected_bars(last_close_ns - reach, int(row["base_ns"]))
        if count > MAX_FEED_BARS:
            raise FeedError(
                f"{coin_of(row['instrument_id'])} would need about {count:,} bars of "
                f"{row['bar_type'].rsplit('-LAST', 1)[0].split('.BYBIT-')[-1]} for this period; "
                f"one series is limited to {MAX_FEED_BARS:,}: use a shorter period or a longer interval"
            )
        total += count
    if total > MAX_TOTAL_BARS:
        raise FeedError(
            f"this period needs about {total:,} bars over the traded coin and its other coins; the "
            f"limit is {MAX_TOTAL_BARS:,} ({cap_hint(1 + len(plan['feeds']))}): use a "
            "shorter period or longer intervals"
        )


def _history_rows(
    row: dict[str, Any], who: str, bars: list[Any], instrument: Any
) -> list[list[float]]:
    """
    The plan's history window as payload rows, every one proved to be a real bar (`make_price` /
    `make_qty` of the instrument, like the strategy's own conversion), or a FeedError naming the coin.
    """
    base_ns, cut, count, need = (
        int(row["base_ns"]),
        int(row["cut_ns"]),
        int(row["bars"]),
        int(row["need"]),
    )
    lo = cut - count * base_ns
    by_close: dict[int, Any] = {}
    for bar in bars:
        ts = int(bar.ts_event)
        if lo < ts <= cut:
            by_close[ts] = bar  # a duplicate close: the last one stored wins
    out: list[list[float]] = []
    for ts in sorted(by_close):
        bar = by_close[ts]
        if ts % base_ns:
            raise FeedError(
                f"{who}: a history bar closes at {ts // NS} (epoch s), which is not on the "
                f"{base_ns // NS}-second bar grid; the stored series is not usable"
            )
        values = [
            float(bar.open),
            float(bar.high),
            float(bar.low),
            float(bar.close),
            float(bar.volume),
        ]
        try:
            if not all(math.isfinite(v) for v in values):
                raise ValueError("a value is not a finite number")
            if min(values[:4]) <= 0 or values[4] < 0:
                raise ValueError("a price is not positive or the volume is negative")
            for v in values[:4]:
                instrument.make_price(v)
            instrument.make_qty(values[4])
        except Exception as exc:
            raise FeedError(
                f"{who}: the history bar closing at {ts // NS} (epoch s) cannot be turned into a bar "
                f"({type(exc).__name__}: {str(exc)[:120]}); re-download that series"
            ) from None
        out.append([ts, *values])
    if len(out) < need:
        raise FeedError(
            f"{who} has {len(out)} of the {need} bars of history it needs before the start "
            f"(the {base_ns // NS}-second bars up to {cut // NS}, epoch s; holes in them count): "
            "download that coin's data for the period and the time before it, then run again"
        )
    return out


def load(
    reader: Reader,
    plan: dict[str, Any],
    names: dict[int, str],
    last_close_ns: int,
    main_bars: int,
) -> dict[int, FeedData]:
    """
    Read every feed of `plan` (see the module text). `last_close_ns` is the close of the last main bar.
    """
    check_caps(plan, int(plan["from_ns"]), last_close_ns, main_bars)
    out: dict[int, FeedData] = {}
    total = main_bars
    for row in plan["feeds"]:
        who = label(row, names)
        number, base_ns, cut = int(row["feed"]), int(row["base_ns"]), int(row["cut_ns"])
        start = cut - int(row["bars"]) * base_ns
        instrument, found = reader(row["instrument_id"], row["bar_type"], start, last_close_ns)
        if instrument is None:
            raise FeedError(
                f"{who}: instrument {row['instrument_id']} is not in the data catalog; download data "
                "for that coin first (Run backtest on the Backtest page does it, as the coverage check does)"
            )
        found.sort(key=lambda b: int(b.ts_event))  # in place: no second copy of the series
        data = FeedData(
            number, row["instrument_id"], row["bar_type"], base_ns, cut, instrument=instrument
        )
        lo = cut - int(row["bars"]) * base_ns
        window = [b for b in found if lo < int(b.ts_event) <= cut]
        for bar in found:
            if int(bar.ts_event) <= cut:
                continue
            if data.bars and int(data.bars[-1].ts_event) == int(bar.ts_event):
                data.bars[-1] = bar  # a duplicate close: the last stored wins (as in the history)
            else:
                data.bars.append(bar)
        found = []  # the catalog's list is not needed any more (it is the biggest object of the load)
        if not data.bars:
            raise FeedError(
                f"{who}: no {row['bar_type'].rsplit('-LAST', 1)[0].split('.BYBIT-')[-1]} bars in the "
                "catalog for the requested period; download them first"
            )
        data.count = len(data.bars)
        data.last_ts_init = int(data.bars[-1].ts_init)
        first, last = int(data.bars[0].ts_event), int(data.bars[-1].ts_event)
        data.missing_before_first = max(0, (first - cut) // base_ns - 1)
        data.missing_after_last = max(0, last_close_ns // base_ns - last // base_ns)
        on_grid = sum(1 for b in data.bars if int(b.ts_event) % base_ns == 0)
        data.holes = max(0, last_close_ns // base_ns - cut // base_ns - on_grid)
        data.history = _history_rows(row, who, window, instrument)
        total += data.count
        if data.count > MAX_FEED_BARS or total > MAX_TOTAL_BARS:
            raise FeedError(
                f"too many bars over the traded coin and its other coins ({total:,}); the limit is "
                f"{MAX_TOTAL_BARS:,}: use a shorter period or longer intervals"
            )
        out[number] = data
    return out


def catalog_reader(catalog_path: str) -> Reader:
    """
    A reader of the Parquet catalog (read-only, under the writers' shared lock).
    """

    def read(
        instrument_id: str, bar_type: str, start_ns: int, end_ns: int
    ) -> tuple[Any, list[Any]]:
        from nautilus_trader.model import NautilusDataType
        from nautilus_trader.persistence import ParquetDataCatalog

        from .runner import _shared_catalog_lock

        catalog = ParquetDataCatalog(catalog_path)
        with _shared_catalog_lock(catalog_path):
            instruments = catalog.instruments(instrument_ids=[instrument_id])
            if not instruments:
                return None, []
            instrument = max(instruments, key=lambda i: i.ts_init)
            bars = catalog.query(
                NautilusDataType.Bar, identifiers=[bar_type], start=max(0, start_ns), end=end_ns
            )
        return instrument, bars if isinstance(bars, list) else list(bars)

    return read


def status_doc(
    plan: dict[str, Any], data: dict[int, FeedData], names: dict[int, str], status: dict[str, Any]
) -> dict[str, Any]:
    """
    The result's `meta.feeds`: the other coins used and the strategy's counters (late, timeouts, ignored, holes).
    """
    coins = []
    for row in plan["feeds"]:
        d = data[int(row["feed"])]
        coins.append(
            {
                "feed": d.number,
                "node_id": names.get(d.number),
                "instrument_id": d.instrument_id,
                "bar_type": d.bar_type,
                "bars": d.count,
                "history_bars": len(d.history),
                "holes": d.holes,
                "missing_before_first": d.missing_before_first,
                "missing_after_last": d.missing_after_last,
                "late": int((status.get("late") or {}).get(d.number, 0)),
            }
        )
    return {
        "coins": coins,
        "deferred": int(status.get("deferred", 0)),
        "timeouts": int(status.get("timeouts", 0)),
        "ignored": int(status.get("ignored", 0)),
        "holes": sum(c["holes"] for c in coins),
        "late": sum(c["late"] for c in coins),
    }


def warnings_for(doc: dict[str, Any] | None) -> list[dict[str, str]]:
    """
    One result warning when the other coins had gaps or late bars (nothing otherwise). It says what is
    missing per coin: bars missing in the middle, none at the start of the period, none at its end (stale
    values), late bars; and never claims that nothing was missing when a wait ran out.
    """
    if not doc or not (doc["holes"] or doc["late"] or doc["timeouts"]):
        return []
    parts = []
    for c in doc["coins"]:
        bits = []
        before, after = int(c.get("missing_before_first", 0)), int(c.get("missing_after_last", 0))
        inner = int(c["holes"]) - before - after
        if inner > 0:
            bits.append(f"{inner} bar(s) missing inside the period")
        if before:
            bits.append(f"no bar for the first {before} bar(s) of the period")
        if after:
            bits.append(
                f"no bar for the last {after} bar(s) of the period (its last values were held)"
            )
        if c["late"]:
            bits.append(f"{c['late']} bar(s) late")
        if bits:
            parts.append(f"{c['instrument_id'].split('-')[0]}: {', '.join(bits)}")
    return [
        {
            "severity": "warning",
            "code": "supplementary_coin_gaps",
            "message": (
                "the other coins' data has gaps: "
                + ("; ".join(parts) or "bars of another coin arrived after their wait ran out")
                + f". The traded coin's bar then waited up to the sync limit ({doc['timeouts']} "
                "time(s) it ran out) and was evaluated with that coin's previous values."
            ),
        }
    ]
