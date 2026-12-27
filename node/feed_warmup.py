"""
Patch D45c: the live node's side of supplementary coins (Market bars blocks).

A strategy with Market bars blocks reads the bars of OTHER coins (`FEEDS` of its module). Before it starts
live it needs each of those coins' recent history, and the node must see to it, in the style of Patch 2.4d-2
(`native_warmup`): prepare on a worker thread, hand over on the strategy's own thread right before it starts.

Contract with the generated strategy (compiler v28, `compiler/feeds.py`)
-----------------------------------------------------------------------
* `strategy.feeds_plan(ref_ns)` -> `{"feeds": [{"feed", "instrument_id", "bar_type", "base_ns", "need", "bars",
  "cut_ns"}], "span_ns", "main_bars", "from_ns"}` (pure). Called with `now - 2 s`, as late as possible.
* `build_payload(plan, ...)` -> `{"feeds": {feed: {"cut_ns", "bars": [(close_ns, o, h, l, c, v)]}}}`: the closed BASE
  bars of each coin, oldest first, on its grid, ending at or before the coin's cut. Catalog first (the series
  of the SAME bar type: the recorder's / the Data page's klines), the gaps from Bybit's public kline endpoint.
  Rule per coin (the backtest's rule, `platform/worker/feed_history.py`): at least `need` of the `need + 2`
  bars of the window must exist (up to two holes are tolerated: the aggregator handles holes); ALL OR NOTHING
  per coin and for the strategy: a strategy never starts with half its coins.
* `strategy.feeds_set(payload)` BEFORE `on_start`; the strategy validates it again.

Refusing the start (the node does not rely on the module's own refusal)
-----------------------------------------------------------------------
A coin whose instrument the node does not know, or whose history cannot be had within the budget, makes the
start FAIL with a message naming the coin (`FeedStartError`: the deployment shows state `error` with it, and
nothing trades). A flatten-only start ("Stop & flatten") skips everything: a position must always be closable.
Only paper and mainnet read the market data the catalog holds (testnet's prices are not the catalog's): on
another environment a strategy with other coins is refused here, plainly.

Budget (bounded per coin and in total): `DEADLINE_S` seconds for everything, `MAX_REQUESTS_PER_FEED` /
`MAX_KLINES_PER_FEED` per coin, `MAX_REQUESTS` / `MAX_KLINES` in total (only the part the catalog lacks
costs requests); a coin that needs more than `MAX_KLINES_PER_FEED` bars is refused with the figures. Catalog
read-only (shared lock), Bybit's PUBLIC klines only (no key, no redirect, host checked, body capped:
`volume_prewarm`'s hardened client).

The cut is taken as late as possible: planned when the preparation begins, then, when the worker is done,
extended by the bars that closed meanwhile (at most `TOP_UP_MAX_BARS`, one more request per coin); what is
still missing when the strategy starts is the gap between the payload's cut and the subscription, logged and
published (`history.gap_bars`).

Patch D45d: the start top-up (`start_top_up`) runs on the node's event loop, so it has a hard budget (1 s per
start, 5 s for a whole burst of starts, nothing at all when nothing is behind), never takes a kline that closed
less than `SAFETY_S` ago (it waits for it inside the budget or leaves it as a published hole, so an unfinished
candle never stays in the history) and publishes what it did and how long it took (`history.start_top_up`). A
module that refuses its own start is reported by `refusal()` (the engine turns it into an error).

Status and the stale-stream alert
---------------------------------
`status()` is the document of the instance (`feeds`, next to `watchdog` and `forecast`): the strategy's
`feed_status()` counters, per coin the bars it is behind, the history preparation's figures and the alert.
`Watch.update()` raises the alert (no automatic stop, nothing is ever closed) when
* a coin's stream is `STALE_BARS` (3) or more expected bars behind, or
* `RATE_EVENTS` (3) or more bars of the other coins were late or timed out within `RATE_WINDOW_S` (15 min);
and clears it when bars flow again / the window has passed.

Standard library only (plus `volume_prewarm`'s helpers); every clock and fetcher is injectable for tests.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import volume_prewarm as vp

LOG = logging.getLogger("feed_warmup")

NS = vp.NS
# One rule for the user: at most MAX_HISTORY_BARS bars of history per other coin for a live start (the API refuses
# more with `feed_history_too_long`, `supplementary.MAX_FEED_HISTORY_BARS` is the same number: a test pins it).
# The budgets below are sized so that 3 coins x MAX_HISTORY_BARS always fit: Bybit pages hold 1,000 klines, so a
# coin needs 10 pages and three coins 30; a retry of one failed answer per coin and the start top-up add a few
# (the limits below). The deadline covers all these requests when the exchange answers slowly, and a coin that is in the catalog costs no request at
# all (the usual case: the recorder / Data page keep the klines), so the margin is for a cold catalog.
MAX_HISTORY_BARS = 10000
DEADLINE_S = 40.0
MAX_REQUESTS = 36
MAX_REQUESTS_PER_FEED = 14
MAX_KLINES = 36000
MAX_KLINES_PER_FEED = 12000
SAFETY_S = 2.0  # the newest kline must have closed this long ago before it is asked for
TOP_UP_MAX_BARS = 5  # bars that closed while the worker ran, added to the payload
HOLES_TOLERATED = (
    2  # the strategy asks need + 2 bars (FEED_MARGIN): a window with up to 2 holes is enough
)
STALE_BARS = 3  # a coin this many expected bars behind raises the alert
RATE_EVENTS = 3  # late / timed-out bars of the other coins within RATE_WINDOW_S raise it
RATE_WINDOW_S = 900.0
LABEL = "Other coins' history"


class FeedStartError(RuntimeError):
    """
    The strategy cannot start: the history of one of its other coins cannot be had (the message names the coin).
    """


def _interval_name(size_ns: int) -> str:
    entry = vp.INTERVALS.get(size_ns // NS)
    return entry[0] if entry else f"{size_ns // NS}-SECOND"


def _fmt(ns: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ns / NS))


def _coin(row: dict[str, Any]) -> str:
    return str(row["instrument_id"])


# ---- the history ------------------------------------------------------------------------------
def build_payload(
    plan: dict[str, Any],
    *,
    reader: vp.Reader | None = None,
    catalog_dir: str = vp.CATALOG_DIR,
    fetch: vp.Fetcher = vp.default_fetch,
    clock: Callable[[], float] = time.monotonic,
    now_ns: Callable[[], int] = time.time_ns,
    use_catalog: bool = True,
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """
    `(payload, outcome, info)` for `plan` (from `strategy.feeds_plan`). `payload` is None when a coin cannot
    deliver (the outcome then names the coin and why); `info` carries the per-coin figures.
    """
    began = clock()
    deadline = began + DEADLINE_S
    info: dict[str, Any] = {"coins": []}
    try:
        wanted = [
            (
                int(f["feed"]),
                str(f["instrument_id"]),
                str(f["bar_type"]),
                int(f["base_ns"]),
                int(f["need"]),
                int(f["bars"]),
                int(f["cut_ns"]),
            )
            for f in plan["feeds"]
        ]
    except (KeyError, TypeError, ValueError):
        return None, "not available: bad plan", info
    if not wanted:
        return None, "not needed: no other coin", info
    read = reader
    if read is None:

        def read(
            bar_type: str, a: int, b: int
        ) -> list[tuple[int, float, float, float, float, float]]:
            return vp.read_catalog_bars(catalog_dir, bar_type, a, b)

    requests_left = MAX_REQUESTS
    klines_left = MAX_KLINES
    feeds: dict[int, dict[str, Any]] = {}
    notes: list[str] = []
    for number, instrument_id, bar_type, size, need, count, cut in wanted:
        name = _interval_name(size)
        if size // NS not in vp.INTERVALS or cut % size or need < 1 or count < need:
            return (
                None,
                f"{instrument_id}: {name} is not a kline size Bybit offers; its history cannot be prepared",
                info,
            )
        if count > MAX_HISTORY_BARS:
            return (
                None,
                f"{instrument_id} needs {count:,} {name} bars of history, more than the node prepares "
                f"for one coin ({MAX_HISTORY_BARS:,}): shorten the lookbacks or use longer "
                "timeframes on that Market bars block",
                info,
            )
        first_open = cut - count * size
        last_open = cut - size
        got: dict[int, vp.Kline] = {}
        from_catalog = from_bybit = 0
        if use_catalog and clock() < deadline:
            got = _read_series(read, bar_type, size, first_open, last_open)
            from_catalog = len(got)
        bybit = RetryingKlines(
            instrument_id,
            fetch=fetch,
            clock=clock,
            deadline=deadline,
            max_requests=min(MAX_REQUESTS_PER_FEED, requests_left),
            max_klines=min(MAX_KLINES_PER_FEED, klines_left),
        )
        missing = [o for o in range(first_open, last_open + 1, size) if o not in got]
        if missing:
            for opened, k in bybit.get(size, min(missing), max(missing)).items():
                if opened not in got:
                    got[opened] = k
                    from_bybit += 1
        # a top-up of the bars that closed while the history was being prepared
        top = _top_up(bybit, size, cut, got, now_ns)
        requests_left -= bybit.requests
        klines_left -= bybit.klines
        new_cut = cut + top * size
        window_first = new_cut - count * size
        present = sorted(o for o in got if window_first <= o <= new_cut - size)
        # the plan's own window (ending at the ORIGINAL cut) decides sufficiency, like the backtest's rule
        in_window = [o for o in range(first_open, last_open + 1, size) if o in got]
        if len(in_window) < need:
            why = f"; Bybit: {bybit.errors[-1]}" if bybit.errors else ""
            return (
                None,
                f"{instrument_id}: only {len(in_window)} of the {need} {name} bars of history it "
                f"needs could be had (catalog {from_catalog}, Bybit {from_bybit}{why}); "
                f"{count - len(in_window)} missing in the window ending {_fmt(cut)}",
                info,
            )
        rows = [
            (got[o][0] + size, got[o][2], got[o][3], got[o][4], got[o][5], got[o][6])
            for o in present
            if o in got
        ]
        feeds[number] = {"cut_ns": new_cut, "bars": rows}
        info["coins"].append(
            {
                "feed": number,
                "instrument_id": instrument_id,
                "bars": len(rows),
                "need": need,
                "catalog": from_catalog,
                "bybit": from_bybit,
                "holes": count - len(in_window),
                "top_up_bars": top,
                "cut_ns": new_cut,
            }
        )
        notes.append(
            f"{instrument_id.split('-')[0]} {name} x{len(rows)} (catalog {from_catalog}, Bybit {from_bybit}"
            f"{f', +{top} newest' if top else ''})"
        )
    info["requests"] = MAX_REQUESTS - requests_left
    info["klines"] = MAX_KLINES - klines_left
    return {"feeds": feeds}, f"{', '.join(notes)}; {clock() - began:.2f} s", info


def _read_series(
    read: vp.Reader, bar_type: str, size: int, first_open: int, last_open: int
) -> dict[int, vp.Kline]:
    """
    Catalog klines of `bar_type` with an open in `[first_open, last_open]` (empty on any problem). Rows that
    are not on the grid or cannot be a bar are dropped; a duplicate keeps the last stored.
    """
    try:
        rows = read(bar_type, first_open + size, last_open + size)
    except Exception as exc:
        LOG.warning("Other coins: catalog series %s unreadable: %s", bar_type, exc)
        return {}
    found: dict[int, vp.Kline] = {}
    for ts, o, h, lo, c, v in rows:
        opened = int(ts) - size
        if opened % size or opened < first_open or opened > last_open:
            continue
        if vp._valid(o, h, lo, c, v):
            found[opened] = (opened, size, o, h, lo, c, v)
    return found


class RetryingKlines(vp.BybitKlines):
    """
    `BybitKlines` that retries ONE failed answer (a transient error must not refuse a start), within the same
    request / kline / time budget; the errors of both attempts are kept.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retried = False

    def get(self, size_ns: int, first_open_ns: int, last_open_ns: int) -> dict[int, vp.Kline]:
        out = super().get(size_ns, first_open_ns, last_open_ns)
        if (
            self.failed
            and not self.retried
            and self.requests < self.max_requests
            and self.deadline - self.clock() > 0.5
        ):
            self.retried = True
            self.failed = False
            left = [o for o in range(first_open_ns, last_open_ns + 1, size_ns) if o not in out]
            if left:
                out.update(super().get(size_ns, min(left), max(left)))
        return out


def _top_up(
    bybit: vp.BybitKlines,
    size: int,
    cut: int,
    got: dict[int, vp.Kline],
    now_ns: Callable[[], int],
) -> int:
    """
    Add the klines that closed after `cut` (up to now - 2 s, at most TOP_UP_MAX_BARS, contiguous from the
    cut) to `got`; returns how many. Never raises; nothing is added when Bybit fails.
    """
    try:
        newest_close = (now_ns() - int(SAFETY_S * NS)) // size * size
        count = min(TOP_UP_MAX_BARS, (newest_close - cut) // size)
        if count < 1 or bybit.failed:
            return 0
        extra = bybit.get(size, cut, cut + (count - 1) * size)
        taken = 0
        while taken < count and (cut + taken * size) in extra:
            got[cut + taken * size] = extra[cut + taken * size]
            taken += 1
        return taken
    except Exception:
        LOG.exception("Other coins: the top-up of the newest bars failed (ignored)")
        return 0


# ---- the preparation ----------------------------------------------------------------------------
class FeedPrep:
    """
    The preparation of one strategy's other coins: the payload is built on a worker thread; `finish()` runs on
    the thread that owns the strategy (rc9's Strategy is `unsendable`), hands the payload over and RAISES
    `FeedStartError` when the start must be refused. `done()` / `wait()` / `label` like `vp.PendingPrep`.
    """

    label = LABEL

    def __init__(
        self,
        strategy: Any,
        plan: dict[str, Any] | None,
        *,
        build: Callable[[], tuple[dict[str, Any] | None, str, dict[str, Any]]] | None,
        refusal: str | None,
        clock: Callable[[], float],
        join_timeout: float,
        instrument_of: Callable[[str], Any] | None = None,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.strategy = strategy
        self.plan = plan
        self._refusal = refusal
        self._clock = clock
        self._join_timeout = join_timeout
        self._began = clock()
        self._deadline = self._began + join_timeout
        self._instrument_of = instrument_of
        self._now_ns = now_ns
        result: list[tuple[dict[str, Any] | None, str, dict[str, Any]]] = []
        self._result = result
        self._thread: threading.Thread | None = None
        if refusal is None and build is not None:
            # Patch D47: the worker holds `build` and the result box ONLY, never `self` and so never the strategy:
            # the last reference to a Strategy (unsendable) must not be dropped by this thread

            def work() -> None:
                try:
                    result.append(build())
                except Exception as exc:  # reported by finish()
                    result.append((None, f"failed: {type(exc).__name__}: {exc}", {}))

            self._thread = threading.Thread(target=work, name="feed-warmup", daemon=True)
            self._thread.start()

    def done(self) -> bool:
        if self._refusal is not None:
            return True
        assert self._thread is not None
        return bool(self._result) or not self._thread.is_alive() or self._clock() >= self._deadline

    def wait(self) -> None:
        if self._thread is not None:
            self._thread.join(self._join_timeout)

    def finish(self) -> str:
        """
        Hand the history to the strategy (call on its own thread); raises `FeedStartError` when it cannot start.
        """
        if self._refusal is not None:
            raise FeedStartError(self._refusal)
        if not self._result:
            raise FeedStartError(
                f"the history of the other coins did not arrive within {self._join_timeout:.0f} s; "
                "the strategy was not started"
            )
        payload, outcome, info = self._result[0]
        if payload is None:
            raise FeedStartError(f"{outcome}; the strategy was not started")
        self._check_rows(payload)
        gap = self._gap(payload)
        info["gap_bars"] = gap
        info["prepared_s"] = round(self._clock() - self._began, 2)
        self.strategy.feeds_set(payload)
        try:
            self.strategy._feed_node = {"history": info}
        except Exception:
            pass
        install_start_top_up(
            self.strategy
        )  # the cut is taken again when the strategy really starts
        LOG.info("%s ready: %s", LABEL, outcome)
        return outcome + (
            f"; the cut is {sum(gap.values())} bar(s) behind now (those bars are missed)"
            if any(gap.values())
            else ""
        )

    # the strategy replays these rows as real bars on each instrument's price / size grid: prove each now
    def _check_rows(self, payload: dict[str, Any]) -> None:
        if self._instrument_of is None or self.plan is None:
            return
        for f in self.plan["feeds"]:
            inst = self._instrument_of(str(f["instrument_id"]))
            if inst is None:
                continue
            for row in payload["feeds"][int(f["feed"])]["bars"]:
                try:
                    for value in row[1:5]:
                        inst.make_price(value)
                    inst.make_qty(row[5])
                except Exception as exc:
                    raise FeedStartError(
                        f"{f['instrument_id']}: the history bar closing {_fmt(int(row[0]))} cannot be "
                        f"turned into a bar ({type(exc).__name__}: {exc}); the strategy was not started"
                    ) from None

    def _gap(self, payload: dict[str, Any]) -> dict[int, int]:
        """
        Per coin, the base bars that closed between the payload's cut and now - 2 s (the cut is re-planned on
        the strategy's own thread immediately before the start): published, logged, never fatal.
        """
        out: dict[int, int] = {}
        try:
            fresh = self.strategy.feeds_plan(self._now_ns() - int(SAFETY_S * NS))
            for f in fresh["feeds"]:
                have = payload["feeds"][int(f["feed"])]["cut_ns"]
                out[int(f["feed"])] = max(0, (int(f["cut_ns"]) - int(have)) // int(f["base_ns"]))
        except Exception:
            LOG.exception("Other coins: the cut could not be compared with now")
        return out


def begin(
    strategy: object,
    *,
    environment_ok: bool,
    instrument_id: str = "",
    flatten_only: bool = False,
    instrument_of: Callable[[str], Any] | None = None,
    now_ns: int | None = None,
    catalog_dir: str = vp.CATALOG_DIR,
    reader: vp.Reader | None = None,
    fetch: vp.Fetcher = vp.default_fetch,
    clock: Callable[[], float] = time.monotonic,
    now_fn: Callable[[], int] = time.time_ns,
    join_timeout: float = DEADLINE_S + 5.0,
) -> FeedPrep | str:
    """
    Start the preparation of a strategy's other coins: a `FeedPrep` to finish on the strategy's own thread, or
    a final one-line outcome (nothing to do). Never raises: a problem becomes a `FeedPrep` whose `finish()`
    refuses the start. `instrument_of(text)` (the node's instrument cache) names an unknown coin at once.
    """
    del instrument_id  # the traded coin: the strategy's own checks cover it
    plan_fn = getattr(strategy, "feeds_plan", None)
    set_fn = getattr(strategy, "feeds_set", None)
    if not callable(plan_fn) or not callable(set_fn):
        return "none (the strategy has no other coin)"
    if flatten_only:
        return "skipped: a flatten-only start needs no other coin"
    read_clock = clock
    try:
        if not environment_ok:
            return FeedPrep(
                strategy,
                None,
                build=None,
                refusal=(
                    "this strategy reads other coins, whose history is prepared from Bybit's mainnet market "
                    "data: only paper and mainnet nodes can start it (this node's environment cannot); "
                    "the strategy was not started"
                ),
                clock=read_clock,
                join_timeout=join_timeout,
            )
        ref = (time.time_ns() if now_ns is None else now_ns) - int(SAFETY_S * NS)
        plan = plan_fn(ref)
        if instrument_of is not None:
            for f in plan["feeds"]:
                if instrument_of(str(f["instrument_id"])) is None:
                    return FeedPrep(
                        strategy,
                        plan,
                        build=None,
                        refusal=(
                            f"{_coin(f)} (other coin of the strategy, Market bars block) is not in the node's "
                            "instrument cache (unknown or delisted symbol, or its product type is not "
                            "loaded); the strategy was not started"
                        ),
                        clock=read_clock,
                        join_timeout=join_timeout,
                    )
        return FeedPrep(
            strategy,
            plan,
            build=lambda: build_payload(
                plan,
                reader=reader,
                catalog_dir=catalog_dir,
                fetch=fetch,
                clock=clock,
                now_ns=now_fn,
            ),
            refusal=None,
            clock=read_clock,
            join_timeout=join_timeout,
            instrument_of=instrument_of,
            now_ns=now_fn,
        )
    except Exception as exc:
        LOG.exception("Other coins: the preparation could not start")
        return FeedPrep(
            strategy,
            None,
            build=None,
            refusal=f"the history of the other coins could not be planned ({type(exc).__name__}: {exc}); "
            "the strategy was not started",
            clock=read_clock,
            join_timeout=join_timeout,
        )


def attach(strategy: object, **kwargs: Any) -> str:
    """
    Blocking form for the start-up path: prepare and hand over; raises `FeedStartError` when the start must fail.
    """
    pending = begin(strategy, **kwargs)
    if isinstance(pending, str):
        return pending
    pending.wait()
    return pending.finish()


# ---- the cut at the start --------------------------------------------------------------------
# Replaced by tests (the exchange, the clocks)
HOOKS: dict[str, Any] = {
    "fetch": vp.default_fetch,
    "clock": time.monotonic,
    "now": time.time_ns,
    "sleep": time.sleep,
}

# Patch D45d: the start top-up runs on the node's event loop (the strategy's `on_start`), so everything it
# can block is bounded, per start and for a burst of starts:
START_TOP_UP_BUDGET_S = (
    1.0  # ONE start: the wait for a young bar, every request and the retry together
)
# the longest wait for the newest bar to become `SAFETY_S` old. Only a NODE START can wait (the strategies are
# started by the trader, which the engine cannot defer): the wait is on the loop, counted in the burst budget, and one
# wait serves every deployment of the burst (the clock moves). A runtime deploy never waits: the engine defers that one
# strategy until the offset in its base bar is `SAFETY_S` (`start_delay_s`).
START_TOP_UP_WAIT_MAX_S = SAFETY_S
START_TOP_UP_MIN_FETCH_S = 0.2  # a request is not started with less than this left
START_BURST_BUDGET_S = (
    5.0  # ALL starts within START_BURST_WINDOW_S (a node start with many deployments)
)
START_BURST_WINDOW_S = 60.0
# a RUNTIME start is also deferred when the NEXT boundary of another coin is closer than this: finishing the
# preparation and registering the strategy take time, and `on_start` must not run across a boundary
START_LEAD_S = 1.0
FETCHED_TTL_S = (
    60.0  # finished klines fetched by one start are reused by the next one for the same coin
)
# Patch D47: the one-bar hole of a start that crossed a boundary is closed after the start (`heal_tick`): the bar is
# asked for once it is final (`SAFETY_S` after its close), off the loop, at most this many times per coin, never
# later than this long after its close, with the same 1 s of request time per coin as the start top-up
HEAL_TRIES = 3
HEAL_RETRY_S = 1.0  # between two tries at one coin (the exchange did not serve the candle yet)
HEAL_GIVE_UP_S = 15.0
FETCHED_MAX = 64


class _Spent:
    """
    The blocking time the start top-ups spent in the last `START_BURST_WINDOW_S` seconds (shared by every
    deployment of this process): the many deployments of a node start cannot block the loop for more than
    `START_BURST_BUDGET_S` in all, and later starts get their budget back as the window moves on. Also
    keeps the finished klines one start fetched, so the next deployment on the same coin asks nothing.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: collections.deque[list[float]] = (
            collections.deque()
        )  # [time, seconds], settled in place
        self._klines: dict[tuple[str, int, int], tuple[float, vp.Kline]] = {}

    def reset(self) -> None:
        with self._lock:
            self._items.clear()
            self._klines.clear()

    def left(self, now: float) -> float:
        with self._lock:
            while self._items and now - self._items[0][0] > START_BURST_WINDOW_S:
                self._items.popleft()
            return max(0.0, START_BURST_BUDGET_S - sum(s for _, s in self._items))

    def add(self, now: float, seconds: float) -> None:
        if seconds > 0:
            with self._lock:
                self._items.append([now, seconds])

    def reserve(self, now: float, seconds: float) -> list[float]:
        """
        Patch D47: charge `seconds` NOW for a request that is about to start off the loop (so the next request of
        the same tick sees it), and return the entry; `settle` lowers it to what the request really took.
        """
        entry = [now, max(0.0, seconds)]
        with self._lock:
            self._items.append(entry)
        return entry

    def settle(self, entry: list[float], seconds: float) -> None:
        with self._lock:
            entry[1] = max(0.0, min(entry[1], seconds))

    def get(self, now: float, key: tuple[str, int, int]) -> vp.Kline | None:
        with self._lock:
            hit = self._klines.get(key)
            if hit is None or now - hit[0] > FETCHED_TTL_S:
                return None
            return hit[1]

    def put(self, now: float, key: tuple[str, int, int], kline: vp.Kline) -> None:
        with self._lock:
            self._klines[key] = (now, kline)
            while len(self._klines) > FETCHED_MAX:
                self._klines.pop(next(iter(self._klines)))


SPENT = _Spent()


def reset_start_budget() -> None:
    """
    Forget the shared start budget and the reused klines (tests; a new node process starts empty anyway).
    """
    SPENT.reset()


def start_delay_s(strategy: Any, now_ns: int | None = None) -> float:
    """
    Patch D45d: how long a RUNTIME start of this strategy must still wait so that every other coin's newest base
    bar is at least `SAFETY_S` old when `on_start` fetches it, and no boundary falls between the check and
    `on_start`: per other coin `SAFETY_S - (now modulo the base bar)` in the first `SAFETY_S` after a boundary and
    `(time to the next boundary) + SAFETY_S` in the last `START_LEAD_S` before one (the start itself takes a moment
    and must not cross it); the largest over its coins (0 for a strategy without other coins, a flatten-only start,
    or when neither applies). It depends on the offset inside the base bar, not on the bar's length (a 1-hour coin
    only makes a start in the first 2 s after the hour or the last second before it wait), so it is at most
    `SAFETY_S + START_LEAD_S`. The engine keeps the item `loading` and asks again on its next tick; nothing else is
    blocked. Plain reads only; never raises.
    """
    return start_delay_info(strategy, now_ns)[0]


def start_delay_info(strategy: Any, now_ns: int | None = None) -> tuple[float, str]:
    """
    `(start_delay_s, text)`: the delay and ONE plain sentence saying why, naming EVERY coin that shares the boundary
    that decides it ("starting in about 1.4 s: bars of BTCUSDT and ETHUSDT closed a moment ago and are not final yet"
    after a boundary, "... a bar of BTCUSDT is about to close" in the lead before one; one coin: "a bar of ... is"). A coin is named once, even
    when it has several timeframes. `(0.0, "")` when nothing waits. Never raises.
    """
    try:
        plan_fn = getattr(strategy, "feeds_plan", None)
        if not callable(plan_fn) or getattr(strategy, "_flatten_only", False) is True:
            return 0.0, ""
        now = int(HOOKS["now"]() if now_ns is None else now_ns)
        worst, closed, coins = (
            0,
            True,
            [],
        )  # `coins`: every coin whose bar decides the wait, in feed order
        for f in plan_fn(0)["feeds"]:
            size = int(f["base_ns"])
            pos = now % size
            coin = str(f.get("instrument_id") or "another coin").split("-")[0]
            for wait, just_closed in (
                (int(SAFETY_S * NS) - pos, True),
                (
                    size - pos + int(SAFETY_S * NS) if size - pos < int(START_LEAD_S * NS) else 0,
                    False,
                ),
            ):
                if wait > worst:  # a later boundary decides: the coins of the earlier one are out
                    worst, closed, coins = wait, just_closed, [coin]
                elif (
                    wait == worst and wait > 0 and coin not in coins
                ):  # the same boundary: named too
                    coins.append(coin)
        if worst <= 0:
            return 0.0, ""
        if len(coins) > 1:
            named = ", ".join(coins[:-1]) + " and " + coins[-1]
        else:
            named = coins[0]
        many = len(coins) > 1
        if closed:
            why = (
                f"bars of {named} closed a moment ago and are not final yet"
                if many
                else f"a bar of {named} closed a moment ago and is not final yet"
            )
        else:
            why = (
                f"bars of {named} are about to close"
                if many
                else f"a bar of {named} is about to close"
            )

        return worst / NS, f"starting in about {worst / NS:.1f} s: {why}"
    except Exception:
        LOG.exception("Other coins: the start delay could not be computed (no delay)")
        return 0.0, ""


def _bounded(fetch: Any, clock: Callable[[], float], deadline: float) -> Any:
    """
    `fetch` that cannot take longer than the time left until `deadline` (Patch D45d: `urllib`'s timeout is per
    socket operation, DNS is not covered, so a slow server could hold the loop for ten times the budget). Each
    call runs on a daemon thread that does HTTP ONLY (never the strategy or the cache) and is waited for at most
    the time left; on a timeout it raises, the thread is abandoned and whatever it brings later is DISCARDED (never
    stored, never reused: a late answer is not a timely one).
    """

    def run(url: str, timeout: float) -> Any:
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError("no answer within the start budget")
        box: list[tuple[bool, Any]] = []

        def work() -> None:
            try:
                box.append((True, fetch(url, min(timeout, remaining))))
            except BaseException as exc:  # handed back to the caller's thread
                box.append((False, exc))

        thread = threading.Thread(target=work, name="feed-top-up-fetch", daemon=True)
        thread.start()
        thread.join(remaining)
        if not box:
            raise TimeoutError("no answer within the start budget")
        ok, value = box[0]
        if not ok:
            raise value
        return value

    return run


def _record_top_up(
    node: dict[str, Any],
    result: dict[str, Any],
    note: str,
    elapsed: float,
    waited: float,
    requests: int,
) -> None:
    history = node.get("history") or {}
    history["gap_bars_at_hand_over"] = history.get("gap_bars")
    history["gap_bars"] = result["gap_bars"]
    history["start_top_up_bars"] = result["start_top_up_bars"]
    history["start_top_up"] = {
        "note": note,
        "ms": round(elapsed * 1000),
        "waited_ms": round(waited * 1000),
        "requests": requests,
    }
    node["history"] = history
    result["start_top_up"] = history["start_top_up"]


def start_top_up(strategy: Any) -> dict[str, Any]:
    """
    Immediately before the strategy's `on_start` (the node is connected; the strategy subscribes right after):
    re-plan with `feeds_plan(now)` and, for a coin whose handed-over history ends 1..`TOP_UP_MAX_BARS` bars
    behind, fetch exactly those klines. A bar is appended only when the run from the cut is contiguous and the
    instrument accepts every value; the coin's `cut_ns` moves. What remains (a failed fetch, a bar Bybit does
    not serve yet, a gap longer than the top-up) is a hole, never blind trading: the strategy starts anyway
    and the figures are published (`history.gap_bars` per coin = bars still missing, `start_top_up_bars`,
    `start_top_up` = what it did and how long it blocked) and logged as a warning when above 0. Never raises.

    Patch D45d, it runs on the node's event loop, so:
    * nothing is fetched when nothing is behind (the usual runtime start: the hand-over was a moment ago);
    * the requests of ONE start are bounded by `START_TOP_UP_BUDGET_S` (1 s, retry included) in REAL time: each
      request runs on a daemon thread that is waited for at most the time left (`_bounded`), and all starts within `START_BURST_WINDOW_S` by `START_BURST_BUDGET_S` (a node start with many
      deployments: 5 s at the very most); a start that finds that budget used up fetches nothing and
      publishes the gap; coins read by several deployments are fetched once (the finished klines are reused);
    * a kline is only taken from the exchange when it closed at least `SAFETY_S` (2 s) ago, so an unfinished
      candle never enters the history. A newest bar younger than that is waited for at a NODE START (at most
      `START_TOP_UP_WAIT_MAX_S` = 2 s, once for the whole burst, counted in the burst budget); a RUNTIME start
      (`strategy._fd_runtime_start`, set by the engine, which defers it until no boundary is near: `start_delay_s`)
      never sleeps: a young bar there means the start crossed a boundary and is left out and published as a hole.
      The same happens at a node start when the burst budget has less than the wait left.
    """
    result: dict[str, Any] = {"gap_bars": {}, "start_top_up_bars": {}}
    young_rows: list[tuple[dict[str, Any], int, int]] = []
    try:
        payload = getattr(strategy, "_fd_payload", None)
        node = getattr(strategy, "_feed_node", None)
        if not payload or not node or getattr(strategy, "_flatten_only", False):
            return result
        clock, fetch, now_fn, sleep = HOOKS["clock"], HOOKS["fetch"], HOOKS["now"], HOOKS["sleep"]
        began = clock()
        now0 = int(now_fn())
        safety_ns = int(SAFETY_S * NS)
        plan = strategy.feeds_plan(now0)
        rows: list[tuple[dict[str, Any], int, int, int, int, int]] = []
        for f in plan["feeds"]:
            number, size = int(f["feed"]), int(f["base_ns"])
            have = int(payload["feeds"][number]["cut_ns"])
            behind = max(0, (int(f["cut_ns"]) - have) // size)
            result["start_top_up_bars"][number] = 0
            if 0 < behind <= TOP_UP_MAX_BARS:
                rows.append((f, number, size, have, behind, now0 - int(f["cut_ns"])))
        note = "nothing to add"
        waited = 0.0
        fetch_began = began
        requests = 0
        if rows:
            burst_left = SPENT.left(began)
            if burst_left < START_TOP_UP_MIN_FETCH_S:
                note = "skipped: the shared start budget is used up"
            else:
                young = max((safety_ns - r[5] for r in rows if r[5] < safety_ns), default=0)
                young_rows = [(r[0], r[1], r[2]) for r in rows if r[5] < safety_ns]
                left_out = False
                if young > 0:
                    wait_s = young / NS
                    # an engine-started (runtime) strategy NEVER sleeps on the loop: the engine deferred it, so a
                    # young bar here means the start crossed a boundary: published as a hole
                    runtime = getattr(strategy, "_fd_runtime_start", False) is True
                    if (
                        not runtime
                        and wait_s <= START_TOP_UP_WAIT_MAX_S
                        and (wait_s <= burst_left - START_TOP_UP_MIN_FETCH_S)
                    ):
                        sleep(wait_s)
                        waited = wait_s
                    else:  # no time to wait: a bar younger than the margin is not taken
                        left_out = True
                        rows = [
                            (f, n, sz, hv, bh - (1 if age < safety_ns else 0), age)
                            for f, n, sz, hv, bh, age in rows
                        ]
                fetch_began = clock()
                # the requests of ONE start: at most START_TOP_UP_BUDGET_S, and what the burst has left after the wait
                deadline = fetch_began + max(0.0, min(START_TOP_UP_BUDGET_S, burst_left - waited))
                hard = _bounded(fetch, clock, deadline)
                errors: list[str] = []
                for f, number, size, have, behind, _age in rows:
                    if behind >= 1:
                        done, errs = _fetch_missing(
                            strategy,
                            payload["feeds"][number],
                            f,
                            number,
                            size,
                            have,
                            behind,
                            result,
                            hard,
                            clock,
                            deadline,
                        )
                        requests += done
                        errors += errs
                note = (
                    "added what was missing"
                    if any(result["start_top_up_bars"].values())
                    else "nothing could be fetched"
                )
                if any("no answer within" in e for e in errors):
                    note += "; the exchange did not answer within the budget (timed out)"
                if left_out:
                    note += (
                        "; start crossed a boundary: a bar that closed under 2 s ago was left out (a runtime start never sleeps on the loop)"
                        if getattr(strategy, "_fd_runtime_start", False) is True
                        else "; a bar that closed under 2 s ago was left out (no time to wait for it)"
                    )
                if waited:
                    note += f"; waited {waited:.2f} s for the newest bar to be final"
        elapsed = (
            clock() - fetch_began
        ) + waited  # the wait is added by hand: a test clock does not move
        SPENT.add(began, elapsed)
        for f in plan["feeds"]:
            number = int(f["feed"])
            now_have = int(payload["feeds"][number]["cut_ns"])
            result["gap_bars"][number] = max(0, (int(f["cut_ns"]) - now_have) // int(f["base_ns"]))
        _record_top_up(node, result, note, elapsed, waited, requests)
        if young_rows and getattr(strategy, "_fd_runtime_start", False) is True:
            # Patch D47: a runtime start that crossed a boundary leaves ONE young bar per coin out; close that hole
            # after the start (only a coin that is missing exactly that bar)
            _plan_heal(
                strategy, [r for r in young_rows if result["gap_bars"].get(r[1]) == 1], clock
            )
        if any(result["gap_bars"].values()):
            LOG.warning(
                "Other coins: %s base bar(s) closed between the history and the subscription and could "
                "not be had (a hole in %s); the strategy starts anyway (start top-up: %s, %d ms, "
                "%d request(s))",
                result["gap_bars"],
                [str(f["instrument_id"]) for f in plan["feeds"]],
                note,
                round(elapsed * 1000),
                requests,
            )
        else:
            LOG.info(
                "Other coins: start top-up: %s %s, %d ms (waited %d ms), %d request(s)",
                note,
                result["start_top_up_bars"],
                round(elapsed * 1000),
                round(waited * 1000),
                requests,
            )
    except Exception:
        LOG.exception("Other coins: the start top-up failed (the strategy starts with what it has)")
    return result


def _fetch_missing(
    strategy: Any,
    entry: dict[str, Any],
    f: dict[str, Any],
    number: int,
    size: int,
    have: int,
    behind: int,
    result: dict[str, Any],
    fetch: Any,
    clock: Callable[[], float],
    deadline: float,
) -> tuple[int, list[str]]:
    """
    Append the `behind` klines after `have` to one coin's payload entry (the reused ones first, then at most
    one bounded request and its retry); returns the requests made and the exchange's errors. Moves `entry["cut_ns"]`.
    """
    instrument_id = str(f["instrument_id"])
    opens = [have + i * size for i in range(behind)]
    got: dict[int, vp.Kline] = {}
    for o in opens:
        hit = SPENT.get(clock(), (instrument_id, size, o))
        if hit is not None:
            got[o] = hit
    requests = 0
    errors: list[str] = []
    missing = [o for o in opens if o not in got]
    if missing:
        bybit = RetryingKlines(
            instrument_id,
            fetch=fetch,
            clock=clock,
            deadline=deadline,
            max_requests=2,
            max_klines=2 * TOP_UP_MAX_BARS,
        )
        got.update(bybit.get(size, min(missing), max(missing)))
        requests = bybit.requests
        errors = list(bybit.errors)
    inst = None
    try:
        inst = strategy.cache.instrument(strategy._fd_ids[number])
    except Exception:
        inst = None
    taken = 0
    while taken < behind and (have + taken * size) in got:
        k = got[have + taken * size]
        try:
            if inst is not None:
                for v in k[2:6]:
                    inst.make_price(v)
                inst.make_qty(k[6])
        except Exception:
            break
        entry["bars"].append((k[0] + size, k[2], k[3], k[4], k[5], k[6]))
        SPENT.put(clock(), (instrument_id, size, k[0]), k)
        taken += 1
    if taken:
        entry["cut_ns"] = have + taken * size
        del entry["bars"][: max(0, len(entry["bars"]) - int(f["bars"]))]
    result["start_top_up_bars"][number] = taken
    return requests, errors


# ---- the hole of a start that crossed a boundary is closed afterwards (Patch D47) ------------------
class _Request:
    """
    One kline request on a daemon thread that does HTTP ONLY: it gets the instrument text, the bar's size and
    open and the exchange function, never the strategy or the cache. The tick reads `box` without waiting; what
    arrives after `deadline` is discarded.
    """

    def __init__(
        self,
        fetch: Any,
        clock: Callable[[], float],
        instrument_id: str,
        size: int,
        opened: int,
        timeout: float,
    ) -> None:
        self.began = clock()
        self.timeout = timeout
        self.deadline = self.began + timeout
        self.box: list[tuple[dict[int, vp.Kline], list[str], float]] = []
        deadline = self.deadline

        def work() -> None:
            try:
                bybit = vp.BybitKlines(
                    instrument_id,
                    fetch=fetch,
                    clock=clock,
                    deadline=deadline,
                    max_requests=1,
                    max_klines=1,
                )
                got = bybit.get(size, opened, opened)
                self.box.append((got, list(bybit.errors), clock()))
            except BaseException as exc:  # read by the tick, never raised on this thread
                self.box.append(({}, [f"{type(exc).__name__}: {exc}"[:160]], clock()))

        self.thread = threading.Thread(target=work, name="feed-heal-fetch", daemon=True)
        self.thread.start()

    def outcome(self, now: float) -> str:
        """
        "done" (answered in time), "late" (answered after the deadline: discarded), "timeout" (no answer by the
        deadline: the thread is abandoned), or "pending".
        """
        if self.box:
            return "done" if self.box[0][2] <= self.deadline else "late"
        return "timeout" if now >= self.deadline else "pending"


class _HealCoin:
    def __init__(self, f: dict[str, Any], number: int, size: int) -> None:
        self.number = number
        self.instrument_id = str(f["instrument_id"])
        self.size = size
        self.close_ns = int(f["cut_ns"])  # the missing bar closed here
        self.tries = 0
        self.spent = 0.0  # seconds of request time used, of START_TOP_UP_BUDGET_S
        self.next_at = 0.0  # monotonic time of the next try
        self.request: _Request | None = None
        self.reservation: list[float] | None = (
            None  # the shared-budget entry of the request in flight
        )


class _Heal:
    def __init__(self, coins: list[_HealCoin]) -> None:
        self.coins = coins


def _plan_heal(strategy: Any, rows: list[tuple[dict[str, Any], int, int]], clock: Any) -> None:
    """
    Remember which bars (one per coin, the newest one that was left out) are still to be added after the start.
    Nothing is published here: until a bar is added the hole is published exactly as the start top-up left it.
    """
    try:
        needed = ("_fd_last", "_fd_bt", "_fd_ids", "_feed_process")
        if not rows or not all(hasattr(strategy, name) for name in needed):
            return
        coins = [_HealCoin(f, number, size) for f, number, size in rows]
        for c in coins:
            c.next_at = clock()
        strategy._feed_heal = _Heal(coins)
    except Exception:
        LOG.exception("Other coins: the late bar could not be planned (the hole stays)")


def _heal_bar(strategy: Any, c: _HealCoin, k: vp.Kline) -> Any:
    """
    The kline as a real Nautilus bar on the instrument's grid (what `_feeds_real` makes of a history row).
    """
    from nautilus_trader.model import Bar

    inst = strategy.cache.instrument(strategy._fd_ids[c.number])
    if inst is None:
        raise ValueError("the instrument is not in the cache")
    ts = k[0] + c.size
    return Bar(
        strategy._fd_bt[c.number],
        inst.make_price(k[2]),
        inst.make_price(k[3]),
        inst.make_price(k[4]),
        inst.make_price(k[5]),
        inst.make_qty(k[6]),
        ts,
        ts,
    )


def _heal_insert(strategy: Any, c: _HealCoin, bar: Any) -> str | None:
    """
    Hand the bar to the module on the node's own loop, in order: only while it still PRECEDES every bar of its
    series the strategy has processed. None when it went in, else why it did not. A history that has not been
    replayed yet (the strategy still waits for the traded coin's history) takes it at the end of that coin's rows,
    which the module replays first; live bars of the series are held behind it.
    """
    close = c.close_ns
    if int(strategy._fd_last[c.number]) >= close:
        return "a live bar of that coin was processed first"
    rows = getattr(strategy, "_fd_rows", None)
    if rows is not None or getattr(strategy, "_fd_wait", False):
        mine = rows.get(c.number) if isinstance(rows, dict) else None
        if mine is None or (mine and int(mine[-1].ts_event) >= close):
            return "the history of that coin is not in a state to take it"
        mine.append(bar)
        return None
    strategy._feed_process(c.number, bar, False)
    if close <= int(getattr(strategy, "_main_done_ts", 0)):
        strategy._fd_late[c.number] += (
            1  # its main bar was evaluated without it: the next one sees it
        )
    pend = getattr(strategy, "_pend", None)
    if pend is not None and not strategy._feeds_missing(int(pend.ts_event)):
        strategy._flush_pending()
    return None


def _heal_publish(strategy: Any, c: _HealCoin, seconds_after: float, live: bool = False) -> None:
    """
    The bar is in the history now: `gap_bars` of the coin goes down by one and the note says how. `live`: the stream
    delivered the bar itself after the start (there was no hole after all), so nothing was added by us.
    """
    node = getattr(strategy, "_feed_node", None)
    history = node.get("history") if isinstance(node, dict) else None
    if not isinstance(history, dict):
        return
    gaps = dict(history.get("gap_bars") or {})
    gaps[c.number] = max(0, int(gaps.get(c.number, 1)) - 1)
    history["gap_bars"] = gaps
    coin = c.instrument_id.split("-")[0]
    if live:
        said = (
            f"the bar of {coin} that closed at {_fmt(c.close_ns)} was left out at the start and then "
            "arrived from the live stream"
        )
    else:
        bars = dict(history.get("start_top_up_bars") or {})
        bars[c.number] = int(bars.get(c.number, 0)) + 1
        history["start_top_up_bars"] = bars
        said = (
            f"the bar of {coin} that closed at {_fmt(c.close_ns)} was left out at the start and "
            f"added {seconds_after:.1f} s after it closed"
        )
    record = history.get("start_top_up")
    if isinstance(record, dict):
        record["note"] = f"{record.get('note', '')}; {said}"


def _heal_step(strategy: Any, c: _HealCoin, now_ns: int) -> tuple[bool, bool]:
    """
    One look at one missing bar: `(finished, published)`. Never waits.
    """
    clock, fetch = HOOKS["clock"], HOOKS["fetch"]
    age_ns = now_ns - c.close_ns
    name = c.instrument_id
    # an answer that is already in is read and settled FIRST, on every path (also when the plan ends below), so
    # the shared budget is charged what the request really took; a request still out keeps its reservation
    kline: vp.Kline | None = None
    pending = False
    if c.request is not None:
        state = c.request.outcome(clock())
        if state == "pending":
            pending = True
        else:
            request, c.request = c.request, None
            took = request.timeout  # abandoned or late: the whole reserved request time is gone
            if state == "done":
                took = min(max(0.0, request.box[0][2] - request.began), request.timeout)
                kline = request.box[0][0].get(c.close_ns - c.size)
                if c.reservation is not None:
                    SPENT.settle(c.reservation, took)
            c.reservation = None
            c.spent += took
            c.next_at = clock() + HEAL_RETRY_S
    if getattr(strategy, "_fd_refused", False) is True:
        LOG.info(
            "Other coins: the missing %s bar is not looked for: the strategy refused its start",
            name,
        )
        return True, False
    if age_ns > int(HEAL_GIVE_UP_S * NS):
        LOG.warning(
            "Other coins: the missing %s bar was not served within %d s of its close (the hole stays)",
            name,
            int(HEAL_GIVE_UP_S),
        )
        return True, False
    last = int(strategy._fd_last[c.number])
    if last == c.close_ns:  # the stream delivered the bar itself: there is no hole
        _heal_publish(strategy, c, age_ns / NS, live=True)
        LOG.info(
            "Other coins: the missing %s bar (closed %s) arrived from the live stream",
            name,
            _fmt(c.close_ns),
        )
        return True, True
    if last > c.close_ns:
        LOG.warning(
            "Other coins: the missing %s bar was not added: a live bar of that coin was processed first (the hole stays)",
            name,
        )
        return True, False
    if pending:
        return False, False
    if age_ns < int(SAFETY_S * NS):
        return False, False  # not final yet: never asked for
    if kline is None:
        kline = SPENT.get(clock(), (name, c.size, c.close_ns - c.size))  # another start fetched it
    if kline is None:
        if c.tries >= HEAL_TRIES:
            LOG.warning(
                "Other coins: the missing %s bar was not served after %d tries (the hole stays)",
                name,
                c.tries,
            )
            return True, False
        own = START_TOP_UP_BUDGET_S - c.spent
        if own < START_TOP_UP_MIN_FETCH_S:  # this coin's own second is used up
            LOG.warning(
                "Other coins: the missing %s bar was not asked for: no request time left (the hole stays)",
                name,
            )
            return True, False
        shared = SPENT.left(clock())
        if shared < START_TOP_UP_MIN_FETCH_S or c.next_at > clock():
            return (
                False,
                False,
            )  # the shared budget frees as its window moves: look again (until the give-up)
        left = min(own, shared)
        c.tries += 1
        c.reservation = SPENT.reserve(
            clock(), left
        )  # charged now: the next request of this tick sees it
        c.request = _Request(fetch, clock, name, c.size, c.close_ns - c.size, left)
        return False, False
    try:
        why = _heal_insert(strategy, c, _heal_bar(strategy, c, kline))
    except Exception as exc:
        why = f"the bar was not accepted ({type(exc).__name__}: {exc})"
    if why is not None:
        LOG.warning("Other coins: the missing %s bar was not added: %s (the hole stays)", name, why)
        return True, False
    SPENT.put(clock(), (name, c.size, kline[0]), kline)
    _heal_publish(strategy, c, age_ns / NS)
    LOG.info(
        "Other coins: the missing %s bar (closed %s) was added %.1f s after it closed",
        name,
        _fmt(c.close_ns),
        age_ns / NS,
    )
    return True, True


def heal_tick(strategy: Any) -> bool:
    """
    Patch D47, once per engine tick and on the node's own loop: close the one-bar hole a RUNTIME start left when it
    crossed a boundary (`start_top_up` planned it). Per missing bar:
    * nothing is asked for before the bar is final (`SAFETY_S` after its close);
    * the request runs on a daemon thread (`_Request`: HTTP only, never the strategy) and is only POLLED here: this
      tick never waits. Its time is the coin's 1 s of request time (`START_TOP_UP_BUDGET_S`, at most
      `HEAL_TRIES` tries) and is charged to the shared start budget; a request that has not answered by its
      deadline is abandoned and a late answer is discarded;
    * an answer becomes a bar and is handed to the module HERE, on the loop, in order (`_heal_insert`), and the
      published status says so (`gap_bars` of that coin back to 0 and a note);
    * the hole stays, as published at the start, when a live bar of the series was processed first, the
      exchange did not serve the bar in time, the budget is used up, or `HEAL_GIVE_UP_S` have passed.
    Returns True when the published status changed. Never raises.
    """
    heal = getattr(strategy, "_feed_heal", None)
    if not isinstance(heal, _Heal):  # nothing planned (a mock strategy has any attribute)
        return False
    changed = False
    try:
        now_ns = int(HOOKS["now"]())
        for c in list(heal.coins):
            finished, published = _heal_step(strategy, c, now_ns)
            changed = changed or published
            if finished:
                heal.coins.remove(c)
        if not heal.coins:
            strategy._feed_heal = None
    except Exception:
        LOG.exception("Other coins: the late bar failed (the hole stays as published)")
        try:
            strategy._feed_heal = None
        except Exception:
            pass
    return changed


def install_start_top_up(strategy: Any) -> None:
    """
    Wrap THIS module's private `GraphStrategy.on_start` (every deployment executes its own copy of the module,
    the pattern of `isolation.install` / `catalog_warmup`) so that `start_top_up` runs right before it, on the
    strategy's own thread, whatever path started it (node start, runtime add). Once per class.
    """
    cls = type(strategy)
    original = getattr(cls, "on_start", None)
    if original is None or cls.__dict__.get("_feed_start_wrapped"):
        return

    def on_start(self: Any) -> None:
        start_top_up(self)
        original(self)

    try:
        cls.on_start = on_start
        cls._feed_start_wrapped = True
    except Exception:
        LOG.exception(
            "Other coins: the start top-up could not be installed (the cut stays as handed over)"
        )


# ---- the module's own refusal (Patch D45d) ------------------------------------------------------
def refusal(strategy: Any) -> str | None:
    """
    The reason, when the strategy's own start refused (`_fd_refused`: a coin missing from the cache, or no
    history handed over; the module then ends STOPPED with no evaluation), else None. The node checks
    most of this before it starts, so this is the net under that check: a deployment must never be listed
    as loaded when it does nothing. Plain reads only; never raises.
    """
    try:
        if strategy is None or getattr(strategy, "_fd_refused", False) is not True:
            return None
        detail = "it did not accept the history of its other coins (the strategy's own log line says why)"
        try:
            missing = [
                str(f["instrument_id"])
                for f in strategy.feeds_plan(0)["feeds"]
                if strategy.cache.instrument(strategy._fd_ids[int(f["feed"])]) is None
            ]
        except Exception:
            missing = []
        if missing:
            detail = f"{', '.join(missing)} (other coin of the strategy) is not in the node's instrument cache"
        elif getattr(strategy, "_feed_node", None) is None:
            detail = "the history of its other coins was never handed over to it"
        return f"the strategy refused to start itself: {detail}; it was stopped and nothing trades"
    except Exception:
        LOG.exception("Other coins: the strategy's refusal could not be read")
        return (
            "the strategy refused to start itself (other coins); it was stopped and nothing trades"
        )


# ---- status and the stale-stream alert -----------------------------------------------------------
def coin_rows(strategy: Any, now_ns: int) -> list[dict[str, Any]]:
    """
    Per other coin: the number, the instrument, the bars it is behind (None before its first bar) and the
    late counter. `[]` for a strategy without other coins. Plain Python reads only.
    """
    plan_fn = getattr(strategy, "feeds_plan", None)
    last = getattr(strategy, "_fd_last", None)
    if not callable(plan_fn) or not isinstance(last, dict):
        return []
    status = strategy.feed_status()
    late = status.get("late") or {}
    rows = []
    for f in plan_fn(0)["feeds"]:
        number = int(f["feed"])
        size = int(f["base_ns"])
        closed = int(last.get(number) or 0)
        newest = (now_ns - int(SAFETY_S * NS)) // size * size
        rows.append(
            {
                "feed": number,
                "instrument_id": f["instrument_id"],
                "behind_bars": max(0, (newest - closed) // size) if closed else None,
                "last_bar_ns": closed or None,
                "late": int(late.get(number, late.get(str(number), 0)) or 0),
            }
        )
    return rows


class Watch:
    """
    Raises and clears the stale-stream alert of ONE deployment instance (see the module doc). `update()` is
    called every few seconds by the engine; `alert` is the current text (None: fine).
    """

    def __init__(
        self,
        *,
        stale_bars: int = STALE_BARS,
        rate_events: int = RATE_EVENTS,
        window_s: float = RATE_WINDOW_S,
    ) -> None:
        self.stale_bars = stale_bars
        self.rate_events = rate_events
        self.window_s = window_s
        self.alert: str | None = None
        self._samples: collections.deque[tuple[float, int]] = collections.deque()

    def update(self, strategy: Any, now_s: float, now_ns: int | None = None) -> str | None:
        """
        Re-evaluate; returns the alert text (None when everything is fine). Never raises.
        """
        try:
            ns = int(now_s * NS) if now_ns is None else now_ns
            rows = coin_rows(strategy, ns)
            status = strategy.feed_status() if rows else {}
        except Exception:
            LOG.exception("Other coins: the status could not be read")
            return self.alert
        if not rows:
            self.alert = None
            return None
        stale = [
            r for r in rows if r["behind_bars"] is not None and r["behind_bars"] >= self.stale_bars
        ]
        total = sum(int(v or 0) for v in (status.get("late") or {}).values()) + int(
            status.get("timeouts") or 0
        )
        self._samples.append((now_s, total))
        while len(self._samples) > 1 and now_s - self._samples[0][0] > self.window_s:
            self._samples.popleft()
        grew = total - self._samples[0][1]
        text = None
        if stale:
            parts = [
                f"{str(r['instrument_id']).split('-')[0]}: {r['behind_bars']} bars behind"
                + (f" (last bar closed {_fmt(r['last_bar_ns'])})" if r["last_bar_ns"] else "")
                for r in stale
            ]
            text = "no new bars from " + "; ".join(parts)
        elif grew >= self.rate_events:
            text = (
                f"{grew} bars of the other coins were late or missing in the last "
                f"{int(self.window_s // 60)} minutes"
            )
        self.alert = text
        return text


def status(
    strategy: Any, watch: Watch | None = None, now_ns: int | None = None
) -> dict[str, Any] | None:
    """
    The instance document `feeds` (None for a strategy without other coins). `watch.alert` is reported as it
    stands (the engine's watchdog tick updates it).
    """
    if strategy is None or not callable(getattr(strategy, "feed_status", None)):
        return None
    try:
        counters = strategy.feed_status()
        coins = coin_rows(strategy, time.time_ns() if now_ns is None else now_ns)
    except Exception:
        LOG.exception("Other coins: the status could not be read")
        return None
    if not coins:
        return None
    alert = watch.alert if watch is not None else None
    node = getattr(strategy, "_feed_node", None) or {}
    return {
        "state": "stale" if alert else "ok",
        "alert": alert,
        "coins": coins,
        "deferred": int(counters.get("deferred") or 0),
        "timeouts": int(counters.get("timeouts") or 0),
        "ignored": int(counters.get("ignored") or 0),
        "held": int(counters.get("held") or 0),
        "held_dropped": int(counters.get("held_dropped") or 0),
        "waiting_for_history": bool(counters.get("waiting_for_history")),
        "history": node.get("history"),
    }


__all__ = [
    "LABEL",
    "FeedPrep",
    "FeedStartError",
    "Watch",
    "attach",
    "begin",
    "build_payload",
    "coin_rows",
    "heal_tick",
    "refusal",
    "reset_start_budget",
    "status",
]
