"""
Candle history with automatic gap fill for the Monitor charts (Patch D22), read-only.

`GET /api/candles/history` returns closed candles of one native Bybit interval (1/3/5/15/30-minute,
1/4-hour, 1-day) for one instrument:

1. the catalog first (what the recorder or a download stored, `...-LAST-EXTERNAL`), read exactly like
   `monitor_bars` (shared lock with a short timeout, bounded concurrency, a small time window);
2. then the gap check of the Data downloads (`gaps.plan_from_indices`): only the ranges the catalog
   lacks are asked from Bybit's PUBLIC kline API (no key), through the downloader's own request code
   (`downloader._get_json`), newest ranges first;
3. what Bybit answers is kept in a small in-memory cache and NEVER written to the catalog: the catalog
   is the user's Data set (a download job is an explicit action, the recorder is its only automatic
   writer); a chart that is merely opened must not change it, take the write lock, or grow it.

Caps (every one is a constant below): candles per request, Bybit pages and ranges per request, a time
limit for the whole fill, a budget of Bybit calls per coin and minute, concurrent fills, and the size
of the cache. A fill that fails or runs out of budget never fails the request: the candles found so
far are returned with `fill.status` saying what happened.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from . import downloader, monitor_bars
from .compiler import registry
from .gaps import (
    GapPlan,
    MissingRange,
    describe_ranges,
    expected_window,
    plan_from_indices,
    ranges_from_indices,
)

LOG = logging.getLogger("candle_history")

NS_PER_SEC = 1_000_000_000
MAX_CANDLES = monitor_bars.MAX_CANDLES  # candles per request
MAX_PAGES = 4  # Bybit pages (1000 klines each) per request
MAX_RANGES = 8  # missing ranges asked per request (newest first)
FILL_TIMEOUT = 15.0  # seconds for the whole fill of one request
CALLS_PER_MINUTE = 30  # Bybit calls per coin and minute
GLOBAL_CALLS_PER_MINUTE = (
    120  # soft cap over all coins (the node shares this IP): past it only a request's FIRST page
)
GLOBAL_HARD_CALLS_PER_MINUTE = 180  # hard cap: nothing more at all
MAX_COINS = 200  # coins whose call history and lock are kept
MAX_FILLS = 2  # fills running at the same time
GAP_MEMORY_SECS = (
    120.0  # a range Bybit answered without these candles is not asked again for this long
)
MAX_CACHE_SERIES = 40
MAX_CACHE_ROWS = 3000  # per series
MAX_LISTED_MISSING = 20

# the chart intervals served here: all native Bybit sizes of the platform's interval list
NATIVE_INTERVALS: tuple[str, ...] = (
    "1-MINUTE",
    "3-MINUTE",
    "5-MINUTE",
    "15-MINUTE",
    "30-MINUTE",
    "1-HOUR",
    "4-HOUR",
    "1-DAY",
)
# the Monitor's chart ids of the longer sizes (used by the saved layouts as well)
LONG_INTERVALS = NATIVE_INTERVALS[1:]

Candle = dict[str, float]
Series = tuple[str, str, str]  # (product, symbol, interval)


def bybit_interval_code(interval: str) -> str:
    """
    Bybit's `interval` parameter of a chart interval (`3-MINUTE` -> `3`, `1-HOUR` -> `60`, `1-DAY` -> `D`).
    """
    return registry.INTERVALS[interval][2]


def split_instrument(instrument_id: str) -> tuple[str, str]:
    """
    `BTCUSDT-LINEAR.BYBIT` -> (`LINEAR`, `BTCUSDT`); the id must already match `INSTRUMENT_ID_RE`.
    """
    head = instrument_id.split(".", 1)[0]
    symbol, product = head.rsplit("-", 1)
    return product, symbol


class KlineCache:
    """
    Closed klines fetched from Bybit, kept in memory (bounded), plus the per-coin call budget.

    Closed candles never change, so a cached row is good until it is evicted. Ranges that Bybit
    answered without some candles are remembered for `GAP_MEMORY_SECS` so a chart that is opened
    again does not ask for the same hole each time.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.rows: collections.OrderedDict[Series, dict[int, Candle]] = collections.OrderedDict()
        self.holes: collections.OrderedDict[Series, list[tuple[int, int, float]]] = (
            collections.OrderedDict()
        )
        self.calls: collections.OrderedDict[tuple[str, str], collections.deque[float]] = (
            collections.OrderedDict()
        )
        self.global_calls: collections.deque[float] = collections.deque()
        self.locks: collections.OrderedDict[tuple[str, str], asyncio.Lock] = (
            collections.OrderedDict()
        )

    def lock_for(self, coin: tuple[str, str]) -> asyncio.Lock:
        lock = self.locks.get(coin)
        if lock is None:
            lock = self.locks[coin] = asyncio.Lock()
            # bounded: the least recently used idle locks go (a held lock is never dropped)
            for old in list(self.locks):
                if len(self.locks) <= MAX_COINS:
                    break
                if old != coin and not self.locks[old].locked():
                    del self.locks[old]
        self.locks.move_to_end(coin)
        return lock

    def get(self, series: Series, first: int, last: int, step: int) -> dict[int, Candle]:
        """
        Cached candles with open time `t` such that `first <= t // step <= last`.
        """
        rows = self.rows.get(series)
        if rows is None:
            return {}
        self.rows.move_to_end(series)
        return {t: c for t, c in rows.items() if first <= t // step <= last}

    def put(self, series: Series, candles: list[Candle]) -> None:
        rows = self.rows.setdefault(series, {})
        self.rows.move_to_end(series)
        for c in candles:
            rows[int(c["t"])] = c
        if len(rows) > MAX_CACHE_ROWS:
            for t in sorted(rows)[: len(rows) - MAX_CACHE_ROWS]:
                del rows[t]
        while len(self.rows) > MAX_CACHE_SERIES:
            evicted, _ = self.rows.popitem(last=False)
            self.holes.pop(evicted, None)

    def _prune_holes(self) -> None:
        now = self.clock()
        for series in list(self.holes):
            live = [h for h in self.holes[series] if h[2] > now]
            if live:
                self.holes[series] = live
            else:
                del self.holes[series]

    def remember_hole(self, series: Series, first: int, last: int) -> None:
        self._prune_holes()
        now = self.clock()
        live = self.holes.pop(series, [])
        live.append((first, last, now + GAP_MEMORY_SECS))
        self.holes[series] = live[-50:]
        while len(self.holes) > MAX_CACHE_SERIES:
            self.holes.popitem(last=False)

    def is_known_hole(self, series: Series, first: int, last: int) -> bool:
        self._prune_holes()
        return any(a <= first and last <= b for a, b, _ in self.holes.get(series, []))

    def _trim(self, calls: collections.deque[float]) -> None:
        cutoff = self.clock() - 60.0
        while calls and calls[0] <= cutoff:
            calls.popleft()

    def global_budget_left(self, first_page: bool = False) -> int:
        """
        Calls left over all coins: up to the soft cap for any page, up to the hard cap for the first page
        of a request only (so every chart's newest gap is still filled after a sweep).
        """
        self._trim(self.global_calls)
        cap = GLOBAL_HARD_CALLS_PER_MINUTE if first_page else GLOBAL_CALLS_PER_MINUTE
        return cap - len(self.global_calls)

    def budget_left(self, coin: tuple[str, str]) -> int:
        calls = self.calls.get(coin)
        if calls is None:
            return CALLS_PER_MINUTE
        self._trim(calls)
        if not calls:
            del self.calls[coin]  # no entry for a coin that has not called lately
            return CALLS_PER_MINUTE
        return CALLS_PER_MINUTE - len(calls)

    def spend(self, coin: tuple[str, str]) -> None:
        """
        Charge one Bybit HTTP call to the coin and to the overall budget.
        """
        now = self.clock()
        self.global_calls.append(now)
        self.calls.setdefault(coin, collections.deque()).append(now)
        self.calls.move_to_end(coin)
        while len(self.calls) > MAX_COINS:
            self.calls.popitem(last=False)


def parse_kline(row: list[Any], step_ms: int, now_ms: int) -> Candle | None:
    """
    One Bybit kline row `[startMs, o, h, l, c, volume, turnover]` as a chart candle; None when it is
    malformed, off the interval grid, or still forming.
    """
    try:
        open_ms = int(row[0])
        o, h, low, c, v = (float(row[i]) for i in (1, 2, 3, 4, 5))
    except (TypeError, ValueError, IndexError):
        return None
    if open_ms <= 0 or open_ms % step_ms != 0 or open_ms + step_ms > now_ms:
        return None
    if not all(x == x and abs(x) != float("inf") for x in (o, h, low, c, v)):
        return None
    return {"t": open_ms // 1000, "o": o, "h": h, "l": low, "c": c, "v": v}


def read_catalog_candles(
    catalog_dir: Path | str, instrument_id: str, interval: str, first: int, last: int
) -> tuple[list[Candle], bool]:
    """
    Stored candles whose open index (`open // step`) is within `[first, last]` and whether the series
    exists at all (blocking: call it from a worker thread). Raises `monitor_bars.BarsBusy` when the
    catalog is locked by a writer or all read slots are taken.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_dir)
    if not path.exists():
        return [], False
    seconds = registry.INTERVAL_SECONDS[interval]
    bar_type = registry.bar_type_for(instrument_id, interval)
    first_close_ns = (first + 1) * seconds * NS_PER_SEC
    last_close_ns = (last + 1) * seconds * NS_PER_SEC
    with monitor_bars.read_slot(), monitor_bars.shared_lock_or_give_up(path):
        catalog = ParquetDataCatalog(str(path))
        intervals = list(catalog.get_intervals(NautilusDataType.Bar, bar_type))
        if not intervals:
            return [], False
        # files that do not overlap the window cannot hold bars of it: skip the query
        if not any(
            int(end) >= first_close_ns and int(begin) <= last_close_ns for begin, end in intervals
        ):
            return [], True
        bars = catalog.query(
            NautilusDataType.Bar, identifiers=[bar_type], start=first_close_ns, end=last_close_ns
        )
    rows = monitor_bars.candle_rows(bars, seconds, len(bars) or 1)
    return [r for r in rows if r["t"] % seconds == 0 and first <= r["t"] // seconds <= last], True


class FillResult:
    def __init__(self) -> None:
        self.candles: list[Candle] = []
        self.calls = 0
        self.status = "complete"
        self.message: str | None = None


async def _fetch_range(
    http: httpx.AsyncClient,
    cache: KlineCache,
    series: Series,
    rng: MissingRange,
    step_ms: int,
    now_ms: int,
    pages_left: int,
    out: FillResult,
) -> int:
    """
    Ask Bybit for the klines of one missing range, newest page first, at most `pages_left` pages.
    Returns the pages used. The fetched candles are appended to `out` and put into the cache.
    """
    product, symbol, interval = series
    coin = (product, symbol)
    cursor_end = rng.last_open_ms
    used = 0
    reached_start = False
    got: dict[int, Candle] = {}
    while used < pages_left:
        if cache.global_budget_left(first_page=out.calls == 0) <= 0:
            out.status = "rate_limited"
            out.message = "Bybit call budget of the platform is used up; try again in a minute"
            break
        if cache.budget_left(coin) <= 0:
            out.status = "rate_limited"
            out.message = "Bybit call budget for this coin is used up; try again in a minute"
            break
        cache.spend(coin)
        used += 1
        out.calls += 1
        data = await downloader._get_json(
            http,
            "/v5/market/kline",
            {
                "category": downloader.CATEGORY[product],
                "symbol": symbol,
                "interval": bybit_interval_code(interval),
                "start": rng.first_open_ms,
                "end": cursor_end,
                "limit": downloader.KLINE_LIMIT,
            },
            retries=0,  # one HTTP call = one charge; the next request is the retry
            sleep_after_last=False,  # a 429 raises at once, the chart request does not wait
        )
        batch = data["result"].get("list") or []
        if not batch:
            reached_start = True
            break
        oldest = cursor_end
        for row in batch:
            candle = parse_kline(row, step_ms, now_ms)
            try:
                oldest = min(oldest, int(row[0]))
            except (TypeError, ValueError, IndexError):
                continue
            if candle is not None and rng.first_open_ms <= candle["t"] * 1000 <= rng.last_open_ms:
                got[int(candle["t"])] = candle
        if len(batch) < downloader.KLINE_LIMIT or oldest <= rng.first_open_ms:
            reached_start = True
            break
        cursor_end = oldest - 1
        await asyncio.sleep(downloader.REQUEST_PAUSE_SECS)
    if got:
        cache.put(series, list(got.values()))
        out.candles.extend(got.values())
    # what was asked and not answered is a hole for a while (an exchange gap, or maintenance)
    asked_first = rng.first_open_ms if reached_start else cursor_end + 1
    if used and asked_first <= rng.last_open_ms and out.status != "rate_limited":
        first_idx, last_idx = asked_first // step_ms, rng.last_open_ms // step_ms
        newest_closed = now_ms // step_ms - 1  # Bybit may lag on it: not a hole to remember
        absent = [
            i
            for i in range(first_idx, last_idx + 1)
            if i * step_ms // 1000 not in got and i != newest_closed
        ]
        for r in ranges_from_indices(absent, step_ms):
            cache.remember_hole(series, r.first_open_ms // step_ms, r.last_open_ms // step_ms)
    return used


async def fill_gaps(
    http: httpx.AsyncClient,
    cache: KlineCache,
    series: Series,
    missing: tuple[MissingRange, ...],
    step_ms: int,
    now_ms: int,
    slots: asyncio.Semaphore,
) -> FillResult:
    """
    Fetch `missing` (newest ranges first) from Bybit within the caps. Never raises: a failure is
    reported in the result and the candles fetched before it are kept.
    """
    out = FillResult()
    product, symbol, _ = series
    wanted = [
        r
        for r in sorted(missing, key=lambda r: r.first_open_ms, reverse=True)
        if not cache.is_known_hole(series, r.first_open_ms // step_ms, r.last_open_ms // step_ms)
    ]
    if not wanted:
        out.status = "none"
        return out
    if len(wanted) > MAX_RANGES:
        wanted = wanted[:MAX_RANGES]
        out.status = "partial"
    pages = MAX_PAGES

    async def run() -> None:
        nonlocal pages
        async with slots, cache.lock_for((product, symbol)):
            # a request that waited for the lock may find its candles in the cache by now
            todo: list[MissingRange] = []
            step_s = step_ms // 1000
            for rng in wanted:
                first, last = rng.first_open_ms // step_ms, rng.last_open_ms // step_ms
                have = cache.get(series, first, last, step_s)
                out.candles.extend(have.values())
                absent = [i for i in range(first, last + 1) if i * step_s not in have]
                todo.extend(
                    sorted(ranges_from_indices(absent, step_ms), key=lambda r: -r.first_open_ms)
                )
            for rng in todo:
                if pages <= 0:
                    out.status = "partial"
                    return
                pages -= await _fetch_range(http, cache, series, rng, step_ms, now_ms, pages, out)
                if out.status == "rate_limited":
                    return

    try:
        await asyncio.wait_for(run(), FILL_TIMEOUT)
    except TimeoutError:
        out.status, out.message = "error", "Bybit did not answer in time"
    except downloader.DownloadError as exc:
        out.status, out.message = "error", str(exc)[:160]
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        out.status, out.message = "error", "Bybit answered with something unusable"
    return out


async def history(
    *,
    catalog_dir: Path | str,
    http: httpx.AsyncClient,
    cache: KlineCache,
    slots: asyncio.Semaphore,
    instrument_id: str,
    interval: str,
    start: int | None,
    end: int | None,
    limit: int,
    now: float | None = None,
    fill: bool = True,
    unknown_instrument: bool = False,
) -> dict[str, Any]:
    """
    The response of `GET /api/candles/history` (inputs already validated: `interval` native,
    `1 <= limit <= MAX_CANDLES`, `start <= end` when both are given, times in UNIX seconds).
    """
    now_s = time.time() if now is None else now
    now_ms = int(now_s * 1000)
    seconds = registry.INTERVAL_SECONDS[interval]
    step_ms = seconds * 1000
    product, symbol = split_instrument(instrument_id)
    series: Series = (product, symbol, interval)
    base: dict[str, Any] = {
        "instrument_id": instrument_id,
        "interval": interval,
        "bar_type": registry.bar_type_for(instrument_id, interval),
        "limit": limit,
    }
    window = expected_window(
        0 if start is None else start * 1000,
        now_ms if end is None else end * 1000,
        step_ms,
        now_ms,
    )
    if window is None:
        return {
            **base,
            "count": 0,
            "candles": [],
            "found": False,
            "sources": _sources(0, 0),
            "missing": [],
            "fill": _fill_info("none", 0),
        }
    last = window[1]
    first = max(window[0], last - limit + 1)

    stored, found = await asyncio.to_thread(
        read_catalog_candles, catalog_dir, instrument_id, interval, first, last
    )
    catalog_times = {int(c["t"]) for c in stored}
    by_time: dict[int, Candle] = {}
    cached = cache.get(series, first, last, seconds)
    by_time.update(cached)
    for c in stored:
        by_time[int(c["t"])] = c  # the catalog wins a clash
    present = [t // seconds for t in by_time]
    plan: GapPlan = plan_from_indices(first, last, present, step_ms)
    result = FillResult()
    result.status = "none"
    if plan.missing and unknown_instrument:
        result.status = "unknown_instrument"
        result.message = "the platform's instrument list does not know this instrument"
    elif plan.missing and fill:
        result = await fill_gaps(http, cache, series, plan.missing, step_ms, now_ms, slots)
        for c in result.candles:
            by_time.setdefault(int(c["t"]), c)
        plan = plan_from_indices(first, last, [t // seconds for t in by_time], step_ms)
    candles = [by_time[t] for t in sorted(by_time)][-limit:]
    status = result.status
    if status == "complete" and plan.missing:
        status = "partial"
    return {
        **base,
        "found": found,
        "count": len(candles),
        "candles": candles,
        "sources": _sources(
            sum(1 for c in candles if int(c["t"]) in catalog_times),
            sum(1 for c in candles if int(c["t"]) not in catalog_times),
        ),
        "missing": describe_ranges(plan.missing, step_ms)[:MAX_LISTED_MISSING],
        "fill": _fill_info(status, result.calls, result.message),
    }


def _sources(catalog: int, bybit: int) -> dict[str, int]:
    return {"catalog": catalog, "bybit": bybit}


def _fill_info(status: str, calls: int, message: str | None = None) -> dict[str, Any]:
    info: dict[str, Any] = {"status": status, "bybit_calls": calls}
    if message:
        info["message"] = message
    return info
