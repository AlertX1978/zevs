"""
Patch 2.8: volume pre-warm from klines, for the platform strategy the node loads.

The volume blocks of a generated strategy (Volume Profile POC rolling / session, VWAP, OBV) used to be
warmed up by replaying thousands of strategy-interval candles at every start (about 57 s for four
weekly profiles on 1-minute bars; second candles had no history at all). Here the node prepares them
from WHOLE KLINES of mixed sizes instead: the largest standard kline that fits at each point of the
window, aligned to its UTC boundary (oldest part coarse, newest part fine: a 6 h 56 min window is
4h + 1h + 1h + 30m + 15m + 5m + 5m + 1m), read from the Data catalog and, for whatever the catalog does
not cover up to now, from Bybit's PUBLIC kline endpoint.

Contract with the generated strategy (Patch 2.8 in `compiler/codegen.py`)
-------------------------------------------------------------------------
* `strategy.vol_plan(now_ns)` -> `{"unit_ns", "cut_ns", "starts"}`: pure. `cut_ns` is `now` floored to
  the unit; `starts` are the instants the blocks need klines from.
* `build_payload(plan, ...)` -> `{"cut_ns", "from_ns", "klines", "summary"}` or None. The klines are
  `[open_ns, size_ns, open, high, low, close, volume]`, oldest first, tile `[from_ns, cut_ns)` with no hole.
  `cut_ns` of the payload is where the pre-warm really ends (the plan's cut, or earlier when the
  newest klines could not be had); the strategy's history request then covers everything after it.
* `strategy.vol_set(payload)`; the strategy feeds the volume blocks in `on_start`.

Safety
------
* Reads the catalog read-only (`ParquetDataCatalog`, shared `.write.lock`, never writes).
* The only network use is Bybit's public `GET /v5/market/kline` on the MAINNET host (the same public data
  the paper node streams); no key, no signature, no other host. Capped at `MAX_BYBIT_KLINES` klines /
  `MAX_BYBIT_REQUESTS` requests, and the whole preparation at `DEADLINE_S` seconds: whatever is missing
  then is left out and the strategy falls back to today's history warm-up for it.
* Never raises into the caller: `attach` returns a one-line outcome and leaves the strategy untouched
  on any problem.
* Testnet is skipped: its prices are not the catalog's (mainnet) prices.
* Standard library only at import time; Nautilus is imported when the catalog is read.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from typing import Any

LOG = logging.getLogger("volume_prewarm")

NS = 1_000_000_000
CATALOG_DIR = "/catalog"
BYBIT_HOST = "api.bybit.com"
BYBIT_KLINE_URL = f"https://{BYBIT_HOST}/v5/market/kline"
MAX_BODY = 2_000_000  # a 1000-row page is about 100 KB
DEADLINE_S = 20.0  # the whole preparation; start-up is never blocked longer
REQUEST_TIMEOUT_S = 8.0
MAX_BYBIT_KLINES = 2500
MAX_BYBIT_REQUESTS = 12
BYBIT_PAGE = 1000
LOCK_TIMEOUT_S = 3.0

# size in seconds -> (Nautilus interval name, Bybit `interval` value)
INTERVALS: dict[int, tuple[str, str]] = {
    60: ("1-MINUTE", "1"),
    180: ("3-MINUTE", "3"),
    300: ("5-MINUTE", "5"),
    900: ("15-MINUTE", "15"),
    1800: ("30-MINUTE", "30"),
    3600: ("1-HOUR", "60"),
    7200: ("2-HOUR", "120"),
    14400: ("4-HOUR", "240"),
    21600: ("6-HOUR", "360"),
    43200: ("12-HOUR", "720"),
    86400: ("1-DAY", "D"),
}
SHORT_NAMES = {
    60: "1m",
    180: "3m",
    300: "5m",
    900: "15m",
    1800: "30m",
    3600: "1h",
    7200: "2h",
    14400: "4h",
    21600: "6h",
    43200: "12h",
    86400: "1d",
}
# The kline sizes the pre-warm uses (seconds, largest first). 1 day is left out on purpose: a day
# kline spreads a whole day of volume over one high-low range, too coarse to place volume at a price.
STANDARD_SIZES_S = (14400, 3600, 1800, 900, 300, 60)

Kline = tuple[int, int, float, float, float, float, float]  # open_ns, size_ns, o, h, l, c, v
Reader = Callable[[str, int, int], list[tuple[int, float, float, float, float, float]]]
Fetcher = Callable[[str, float], Any]  # (url, timeout_s) -> parsed JSON


# ---- the window -------------------------------------------------------------------------------
def sizes_for(unit_ns: int) -> tuple[int, ...]:
    """
    Kline sizes (ns, largest first) a pre-warm with this unit may use: the standard sizes that are
    whole multiples of the unit, plus the unit itself (the strategy's own interval at the newest end).
    Empty when the unit is not a kline size Bybit offers.
    """
    if unit_ns <= 0 or unit_ns % NS:
        return ()
    unit_s = unit_ns // NS
    if unit_s not in INTERVALS:
        return ()
    return tuple(
        sorted({s * NS for s in STANDARD_SIZES_S if s % unit_s == 0} | {unit_ns}, reverse=True)
    )


def decompose(
    window_start: int,
    window_end: int,
    sizes: Iterable[int],
    breakpoints: Iterable[int] = (),
) -> list[tuple[int, int]]:
    """
    Tile `[window_start, window_end)` with whole klines: `[(open_ns, size_ns), ...]`, oldest first.

    At each point the LARGEST size whose kline is aligned to its own UTC boundary (`open % size == 0`)
    and still fits is taken, so the old end is coarse and the new end fine. The window is first
    narrowed inward to the finest size (a start or end that is not on its boundary cannot be covered
    by a whole kline: a window shorter than the finest size gives `[]`). No kline crosses a
    breakpoint (an instant a block starts from: a block must never receive part of a kline).
    """
    ordered = sorted({int(s) for s in sizes if int(s) > 0}, reverse=True)
    if not ordered:
        return []
    finest = ordered[-1]
    start = -(-int(window_start) // finest) * finest
    end = int(window_end) // finest * finest
    marks = sorted({int(b) for b in breakpoints if start < int(b) < end})
    out: list[tuple[int, int]] = []
    t = start
    k = 0
    while t < end:
        while k < len(marks) and marks[k] <= t:
            k += 1
        limit = min(end, marks[k]) if k < len(marks) else end
        pick = finest  # a breakpoint inside the finest kline cannot be honoured
        for size in ordered:
            if t % size == 0 and t + size <= limit:
                pick = size
                break
        out.append((t, pick))
        t += pick
    return out


def aggregate(parts: Sequence[Kline]) -> Kline:
    """
    One kline from consecutive finer ones (first open, highest high, lowest low, last close, volume sum).
    """
    return (
        parts[0][0],
        sum(p[1] for p in parts),
        parts[0][2],
        max(p[3] for p in parts),
        min(p[4] for p in parts),
        parts[-1][5],
        sum(p[6] for p in parts),
    )


def mix_text(chunks: Sequence[tuple[int, int]]) -> str:
    """
    `4h x1, 1h x2, ...` (largest first) for the log line.
    """
    counts: dict[int, int] = {}
    for _, size in chunks:
        counts[size] = counts.get(size, 0) + 1
    return ", ".join(
        f"{SHORT_NAMES.get(s // NS, f'{s // NS}s')} x{counts[s]}"
        for s in sorted(counts, reverse=True)
    )


# ---- sources ----------------------------------------------------------------------------------
def read_catalog_bars(
    path: str, bar_type: str, start_ns: int, end_ns: int
) -> list[tuple[int, float, float, float, float, float]]:
    """
    Bars of one series from the Parquet catalog, READ-ONLY: `(ts_event, o, h, l, c, v)` with `ts_event`
    the close time. Empty when the series does not exist.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    with _shared_lock(path):
        catalog = ParquetDataCatalog(path)
        if not list(catalog.get_intervals(NautilusDataType.Bar, bar_type)):
            return []
        bars = catalog.query(
            NautilusDataType.Bar, identifiers=[bar_type], start=start_ns, end=end_ns
        )
    return [
        (
            int(b.ts_event),
            round(float(b.open), b.open.precision),
            round(float(b.high), b.high.precision),
            round(float(b.low), b.low.precision),
            round(float(b.close), b.close.precision),
            round(float(b.volume), b.volume.precision),
        )
        for b in bars
    ]


@contextlib.contextmanager
def _shared_lock(path: str, timeout: float = LOCK_TIMEOUT_S) -> Any:
    """
    The catalog's shared lock (a writer is in the middle of a delete + rewrite merge); works on a
    read-only mount, never blocks longer than `timeout`, and is a no-op where `fcntl` is missing.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        yield
        return
    try:
        handle = open(f"{path}/.write.lock", "rb")  # noqa: SIM115 - closed below
    except OSError:
        yield
        return
    with handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break  # never block the start-up on a stale writer
                time.sleep(0.05)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_UN)


def _bar_type(instrument_id: str, size_ns: int) -> str:
    return f"{instrument_id}-{INTERVALS[size_ns // NS][0]}-LAST-EXTERNAL"


def load_catalog(
    reader: Reader,
    instrument_id: str,
    sizes_ns: Iterable[int],
    start_ns: int,
    end_ns: int,
    *,
    until: Callable[[], bool] = lambda: False,
) -> dict[int, dict[int, Kline]]:
    """
    `{size_ns: {open_ns: kline}}` of the catalog series that exist, for closes in `(start, end]`.
    A bar not on its own UTC boundary is ignored. `until()` True stops reading further series (the
    deadline of the whole preparation).
    """
    out: dict[int, dict[int, Kline]] = {}
    for size in sorted({int(s) for s in sizes_ns}, reverse=True):
        if size // NS not in INTERVALS:
            continue
        if until():
            LOG.warning("Volume pre-warm: deadline reached while reading the catalog")
            break
        try:
            rows = reader(_bar_type(instrument_id, size), start_ns, end_ns)
        except Exception as exc:
            LOG.warning(
                "Volume pre-warm: catalog series %s unreadable: %s", INTERVALS[size // NS][0], exc
            )
            continue
        found: dict[int, Kline] = {}
        for ts, o, h, lo, c, v in rows:
            opened = int(ts) - size
            if opened % size or opened < start_ns or int(ts) > end_ns:
                continue
            if _valid(o, h, lo, c, v):
                found[opened] = (opened, size, o, h, lo, c, v)
        if found:
            out[size] = found
    return out


def _valid(o: float, h: float, lo: float, c: float, v: float) -> bool:
    values = (o, h, lo, c, v)
    if any(x != x or x in (float("inf"), float("-inf")) for x in values):
        return False
    return v >= 0 and lo > 0 and h >= lo and lo <= o <= h and lo <= c <= h


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """
    A redirect is a failure: the data must come from the one Bybit host, never from wherever a 3xx points.
    """

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        raise urllib.error.URLError("redirect refused")


def default_fetch(url: str, timeout: float) -> Any:
    """
    GET a JSON document (Bybit public market data only; the caller builds the URL). No redirects, the
    final host must be the Bybit host, the body is capped at `MAX_BODY` bytes.
    """
    request = urllib.request.Request(
        url, headers={"User-Agent": "zevs-strategy-lab/volume-prewarm"}
    )
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(request, timeout=timeout) as response:  # noqa: S310 - fixed https host
        if urllib.parse.urlparse(response.geturl()).hostname != BYBIT_HOST:
            raise ValueError("answer did not come from the Bybit host")
        body = response.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise ValueError("answer is too large")
    return json.loads(body.decode("utf-8"))


class BybitKlines:
    """
    Bybit PUBLIC klines with a request / kline budget and a deadline. Never raises.
    """

    def __init__(
        self,
        instrument_id: str,
        *,
        fetch: Fetcher = default_fetch,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
        max_requests: int = MAX_BYBIT_REQUESTS,
        max_klines: int = MAX_BYBIT_KLINES,
    ) -> None:
        self.max_requests = max_requests  # Patch 2.4d-2: another caller sets its own budget
        self.max_klines = max_klines
        symbol, _, rest = instrument_id.partition("-")
        product = rest.partition(".")[0]
        self.symbol = symbol
        self.category = {"LINEAR": "linear", "INVERSE": "inverse", "SPOT": "spot"}.get(product)
        self.fetch = fetch
        self.clock = clock
        self.deadline = deadline if deadline is not None else clock() + DEADLINE_S
        self.requests = 0
        self.klines = 0
        self.errors: list[str] = []
        self.failed = False  # one failed answer ends the use of Bybit (no hammering a broken link)

    def get(self, size_ns: int, first_open_ns: int, last_open_ns: int) -> dict[int, Kline]:
        """
        Klines of `size_ns` whose open is in `[first_open, last_open]`, within the budget.
        """
        out: dict[int, Kline] = {}
        interval = INTERVALS.get(size_ns // NS)
        if interval is None or self.category is None or not self.symbol or self.failed:
            return out
        cursor = first_open_ns
        while cursor <= last_open_ns:
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                self.errors.append("deadline reached")
                break
            if self.requests >= self.max_requests or self.klines >= self.max_klines:
                self.errors.append("request budget used up")
                break
            page_last = min(last_open_ns, cursor + (BYBIT_PAGE - 1) * size_ns)
            wanted = (page_last - cursor) // size_ns + 1
            if self.klines + wanted > self.max_klines:
                page_last = cursor + (self.max_klines - self.klines - 1) * size_ns
                wanted = (page_last - cursor) // size_ns + 1
            query = urllib.parse.urlencode(
                {
                    "category": self.category,
                    "symbol": self.symbol,
                    "interval": interval[1],
                    "start": cursor // 1_000_000,
                    "end": page_last // 1_000_000,
                    "limit": BYBIT_PAGE,
                }
            )
            self.requests += 1
            try:
                doc = self.fetch(f"{BYBIT_KLINE_URL}?{query}", min(REQUEST_TIMEOUT_S, remaining))
                rows = _parse_bybit(doc)
            except Exception as exc:
                self.errors.append(f"{type(exc).__name__}: {exc}"[:160])
                self.failed = True
                break
            self.klines += wanted
            for opened, o, h, lo, c, v in rows:
                if cursor <= opened <= page_last and opened % size_ns == 0:
                    out[opened] = (opened, size_ns, o, h, lo, c, v)
            cursor = page_last + size_ns
        return out


def _parse_bybit(doc: Any) -> list[tuple[int, float, float, float, float, float]]:
    """
    `[(open_ns, o, h, l, c, v)]` of a `/v5/market/kline` answer; raises on an error answer. Rows that
    are not plausible candles are dropped.
    """
    if not isinstance(doc, dict) or doc.get("retCode") != 0:
        code = doc.get("retCode") if isinstance(doc, dict) else "?"
        raise ValueError(f"Bybit answered retCode {code}")
    rows = (doc.get("result") or {}).get("list") or []
    out = []
    for row in rows:
        try:
            opened = int(row[0]) * 1_000_000
            o, h, lo, c, v = (float(x) for x in row[1:6])
        except (TypeError, ValueError, IndexError):
            continue
        if _valid(o, h, lo, c, v):
            out.append((opened, o, h, lo, c, v))
    return out


# ---- assembling the payload ------------------------------------------------------------------
def build_payload(
    plan: dict[str, Any],
    instrument_id: str,
    *,
    reader: Reader | None = None,
    catalog_dir: str = CATALOG_DIR,
    fetch: Fetcher = default_fetch,
    clock: Callable[[], float] = time.monotonic,
    use_catalog: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """
    The pre-warm payload for `plan` (from `strategy.vol_plan`) and a one-line outcome for the log.

    Every kline of the decomposed window comes from the first of: the catalog series of the same size;
    the catalog's finer klines of one size that tile it exactly; Bybit's kline of that size; Bybit's
    unit klines that tile it. The payload is the longest run of klines from the window start with no
    hole; None when there is none (the strategy then warms up from history as before).
    """
    began = clock()
    deadline = began + DEADLINE_S
    try:
        unit = int(plan["unit_ns"])
        cut = int(plan["cut_ns"])
        starts = [int(s) for s in plan["starts"]]
    except (KeyError, TypeError, ValueError):
        return None, "not available: bad plan"
    sizes = sizes_for(unit)
    if not sizes or not starts:
        return None, "not available: no whole-kline window for this interval"
    first = min(starts)
    chunks = decompose(first, cut, sizes, starts)
    if not chunks:
        return None, "not needed: window shorter than one kline"
    read = reader
    if read is None:

        def read(
            bar_type: str, a: int, b: int
        ) -> list[tuple[int, float, float, float, float, float]]:
            return read_catalog_bars(catalog_dir, bar_type, a, b)

    got: dict[int, Kline] = {}
    how: dict[int, str] = {}
    catalog: dict[int, dict[int, Kline]] = {}
    if use_catalog:
        catalog = load_catalog(
            read, instrument_id, sizes, chunks[0][0], cut, until=lambda: clock() >= deadline
        )
    for opened, size in chunks:
        k = catalog.get(size, {}).get(opened)
        if k is not None:
            got[opened], how[opened] = k, "catalog"
            continue
        built = _tile(catalog, opened, size, sizes)
        if built is not None:
            got[opened], how[opened] = built, "built"
    # whatever the catalog cannot give: Bybit (oldest first), same size, then unit klines
    bybit = BybitKlines(instrument_id, fetch=fetch, clock=clock, deadline=deadline)
    for size in sorted({s for o, s in chunks if o not in got}, reverse=True):
        for lo_open, hi_open in _runs([o for o, s in chunks if s == size and o not in got], size):
            for k in bybit.get(size, lo_open, hi_open).values():
                got[k[0]], how[k[0]] = k, "bybit"
    for opened, size in chunks:  # a coarse kline Bybit did not give: build it from unit klines
        if opened in got or size == unit:
            continue
        parts = bybit.get(unit, opened, opened + size - unit)
        if len(parts) == size // unit:
            got[opened] = aggregate([parts[o] for o in sorted(parts)])
            how[opened] = "bybit"
    run: list[tuple[int, int]] = []
    for opened, size in chunks:
        if opened not in got:
            break
        run.append((opened, size))
    took = clock() - began
    missing = len(chunks) - len(run)
    notes = []
    if bybit.errors:
        notes.append("Bybit: " + "; ".join(dict.fromkeys(bybit.errors)))
    if not run:
        return (
            None,
            f"not available ({len(chunks)} klines needed, none usable; {'; '.join(notes) or 'catalog empty'})",
        )
    end = run[-1][0] + run[-1][1]
    sources = {
        name: sum(1 for o, _ in run if how[o] == name) for name in ("catalog", "built", "bybit")
    }
    stamp = lambda ns: time.strftime("%Y-%m-%d %H:%M", time.gmtime(ns / NS))  # noqa: E731
    summary = (
        f"{len(run)} klines [{mix_text(run)}] {stamp(run[0][0])} to {stamp(end)} UTC "
        f"(catalog {sources['catalog']}, built from finer {sources['built']}, Bybit {sources['bybit']}); "
        f"loaded in {took:.1f} s"
    )
    if missing:
        summary += (
            f"; {missing} newer kline(s) missing, the history warm-up covers the time after "
            f"{stamp(end)} UTC"
        )
    if notes:
        summary += "; " + "; ".join(notes)
    payload = {
        "cut_ns": end,
        "from_ns": run[0][0],
        "klines": [list(got[o]) for o, _ in run],
        "summary": summary,
    }
    return payload, summary


def _tile(
    catalog: dict[int, dict[int, Kline]], opened: int, size: int, sizes: Sequence[int]
) -> Kline | None:
    """
    A kline built from the catalog's finer klines of ONE size that cover `[opened, opened + size)` exactly.
    """
    for finer in sizes:
        if finer >= size or finer not in catalog:
            continue
        parts = [catalog[finer].get(opened + j * finer) for j in range(size // finer)]
        if all(p is not None for p in parts):
            return aggregate([p for p in parts if p is not None])
    return None


def _runs(opens: Sequence[int], size: int) -> list[tuple[int, int]]:
    """
    Consecutive `(first_open, last_open)` runs of same-size klines.
    """
    out: list[tuple[int, int]] = []
    for o in sorted(opens):
        if out and o == out[-1][1] + size:
            out[-1] = (out[-1][0], o)
        else:
            out.append((o, o))
    return out


# ---- the node's entry point -----------------------------------------------------------------------
class PendingPrep:
    """
    A pre-warm payload being built on a worker thread (Patch 3.0). `done()` says when to call
    `finish()`, which runs on the thread that owns the strategy (rc9's Strategy is `unsendable`: only
    that thread may call `vol_set` / `native_set`) and returns the one-line outcome. The multi
    engine's Controller polls `done()` from its timer instead of blocking the event loop; the
    start-up path simply calls `wait()` first.
    """

    def __init__(
        self,
        *,
        label: str,
        fallback: str,
        thread_name: str,
        set_fn: Callable[[Any], Any],
        build: Callable[[], tuple[dict[str, Any] | None, str]],
        clock: Callable[[], float],
        join_timeout: float,
        began: float,
    ) -> None:
        self.label = label
        self._fallback = fallback
        self._set_fn = set_fn
        self._clock = clock
        self._join_timeout = join_timeout
        self._began = began
        self._deadline = began + join_timeout
        result: list[tuple[dict[str, Any] | None, str]] = []
        self._result = result

        def work() -> (
            None
        ):  # Patch D47: no `self` (so no `set_fn`, a strategy's method): the thread never owns one
            try:
                result.append(build())
            except Exception as exc:  # reported by finish()
                result.append((None, f"failed: {exc}"))

        # a hard wall-clock bound: DNS, a slow-dripping body or a long catalog read cannot hold the
        # start-up longer than this
        self._thread = threading.Thread(target=work, name=thread_name, daemon=True)
        self._thread.start()

    def done(self) -> bool:
        """
        Whether `finish()` can be called: the payload is ready, or the deadline has passed.
        """
        return bool(self._result) or not self._thread.is_alive() or self._clock() >= self._deadline

    def wait(self) -> None:
        """
        Block until the worker ends or the deadline passes (the start-up path).
        """
        self._thread.join(self._join_timeout)

    def finish(self) -> str:
        """
        Hand the payload to the strategy (call on the strategy's own thread). Never raises.
        """
        try:
            if not self._result:
                outcome = f"timed out after {self._join_timeout:.0f} s"
                LOG.warning("%s %s; %s", self.label, outcome, self._fallback)
                return outcome
            payload, outcome = self._result[0]
            if payload is None:
                LOG.warning(
                    "%s %s; %s (%.1f s)",
                    self.label,
                    outcome,
                    self._fallback,
                    self._clock() - self._began,
                )
                return outcome
            self._set_fn(payload)
            LOG.info("%s ready: %s", self.label, outcome)
            return outcome
        except Exception as exc:
            LOG.exception("%s failed; %s", self.label, self._fallback)
            return f"failed: {exc}"


def begin(
    strategy: object,
    *,
    environment_ok: bool,
    instrument_id: str,
    now_ns: int | None = None,
    catalog_dir: str = CATALOG_DIR,
    reader: Reader | None = None,
    fetch: Fetcher = default_fetch,
    clock: Callable[[], float] = time.monotonic,
    join_timeout: float = DEADLINE_S + 5.0,
) -> PendingPrep | str:
    """
    Start the pre-warm for `strategy`: a `PendingPrep` to finish on this thread, or a final one-line
    outcome (nothing to do, skipped, failed). Never raises; the strategy is left untouched.
    """
    plan_fn = getattr(strategy, "vol_plan", None)
    set_fn = getattr(strategy, "vol_set", None)
    if not callable(plan_fn) or not callable(set_fn):
        return "none (the strategy has no volume blocks)"
    began = clock()
    try:
        if not environment_ok:
            outcome = "skipped: only paper and mainnet read the market data the catalog holds"
            LOG.info("Volume pre-warm %s", outcome)
            return outcome
        plan = plan_fn(time.time_ns() if now_ns is None else now_ns)
        return PendingPrep(
            label="Volume pre-warm",
            fallback="falling back to the history warm-up",
            thread_name="volume-prewarm",
            set_fn=set_fn,
            build=lambda: build_payload(
                plan,
                instrument_id,
                reader=reader,
                catalog_dir=catalog_dir,
                fetch=fetch,
                clock=clock,
            ),
            clock=clock,
            join_timeout=join_timeout,
            began=began,
        )
    except Exception as exc:
        LOG.exception("Volume pre-warm failed; falling back to the history warm-up")
        return f"failed: {exc}"


def attach(
    strategy: object,
    *,
    environment_ok: bool,
    instrument_id: str,
    now_ns: int | None = None,
    catalog_dir: str = CATALOG_DIR,
    reader: Reader | None = None,
    fetch: Fetcher = default_fetch,
    clock: Callable[[], float] = time.monotonic,
    join_timeout: float = DEADLINE_S + 5.0,
) -> str:
    """
    Prepare the pre-warm for `strategy` and hand it over with `vol_set`. Returns a one-line outcome
    (also logged). Never raises; the strategy is left untouched unless a payload is ready.

    `environment_ok` is False for testnet (its prices are not the catalog's) and for anything that
    does not read the public mainnet market data.
    """
    pending = begin(
        strategy,
        environment_ok=environment_ok,
        instrument_id=instrument_id,
        now_ns=now_ns,
        catalog_dir=catalog_dir,
        reader=reader,
        fetch=fetch,
        clock=clock,
        join_timeout=join_timeout,
    )
    if isinstance(pending, str):
        return pending
    pending.wait()  # only THIS thread ever calls `vol_set`
    return pending.finish()
