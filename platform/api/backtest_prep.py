"""
Patch D64: the data a backtest needs before it is queued.

* A REALISTIC backtest reads the 1-minute MARK price candles of the traded coin (`...-1-MINUTE-MARK-EXTERNAL`).
  The ones the catalog lacks for the period are downloaded first.
* The coverage guard (both modes; not for a comparison backtest): the candles of every higher timeframe and every Kronos block the strategy reads (inside the period and the
  warm-up before it) are downloaded when missing. If one of those series still does not cover the PERIOD, the job
  fails and names the series and the missing range. A warm-up that is only partly there keeps the warning of the
  sandbox (`native_warmup_unavailable`).

The downloads are ordinary Data jobs (one at a time, public Bybit klines, the catalog write lock), run by a small
task per backtest while the job sits in the phase `downloading_data` (like `forecasting`, a job that has not been
handed to the sandbox yet). `BacktestPrep.start` returns at once; the job is released to the sandbox (or to the
forecast phase) when the data is there, and fails with a message when it is not.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import coverage, gaps
from . import funding as funding_mod
from .backtests import REALISTIC_MAX_DAYS, BacktestError, BacktestService
from .compiler.registry import bar_type_for, is_second_interval
from .data_jobs import DataJobService
from .downloader import MARK_INTERVAL, DownloadError, parse_request

LOG = logging.getLogger("backtest_prep")

PHASE = "downloading_data"
GUARDED_ROLES = (
    "native",
    "kronos",
)  # the base series has its own checks; other coins' bars: `_require_feeds`
POLL_S = 0.4
MAX_MISSING_SHARE = 0.02  # of the candles of a series in the period (see `assess`, `verify`)
GUARD_MAX_HOLE = 24  # candles: a longer single hole in a guarded series fails the backtest
TAIL_FREE_SECS = 900  # a missing tail this short (the newest candles) is no hole yet
MARK_STEP_SECS = 60
DAY_MS = 86_400_000


def mark_bar_type(instrument_id: str) -> str:
    return f"{instrument_id}-{MARK_INTERVAL}-MARK-EXTERNAL"


def product_of(instrument_id: str) -> str:
    return instrument_id.split("-")[-1].split(".")[0]


def product_problem(instrument_id: str) -> str | None:
    """
    Patch D76: why the coin has no mark price (a Realistic backtest or run needs one), or None.
    """
    if product_of(instrument_id) not in ("LINEAR", "INVERSE"):
        return (
            "Realistic mode needs a LINEAR or INVERSE coin (it uses the mark price); "
            f"{instrument_id} is not one. Use Fast mode"
        )
    return None


def realistic_problem(instrument_id: str, start_ms: int, end_ms: int, now_ms: int) -> str | None:
    """
    Why a Realistic backtest cannot be run at all (checked before anything is downloaded), or None.
    """
    problem = product_problem(instrument_id)
    if problem:
        return problem
    days = (min(end_ms, now_ms) - start_ms) / DAY_MS
    if days > REALISTIC_MAX_DAYS:
        return (
            f"the period is {math.ceil(days)} days; Realistic mode holds at most {REALISTIC_MAX_DAYS} days "
            f"(about {REALISTIC_MAX_DAYS // 30} months) because the mark price adds 4 prices for every "
            f"minute. Shorten the period to {REALISTIC_MAX_DAYS} days or less, or use Fast mode"
        )
    return None


@dataclass(frozen=True)
class Series:
    bar_type: str
    instrument_id: str
    symbol: str
    interval: str
    role: str
    step_secs: int

    def label(self) -> str:
        return f"{self.symbol} {self.interval} ({self.bar_type})"


@dataclass
class Plan:
    """
    What a backtest needs from the catalog, and the downloads that would bring it.
    """

    instrument_id: str
    start_ms: int
    end_ms: int  # the end of the period, never after now
    now_ms: int
    guard: tuple[Series, ...]
    mark_first_open_ms: int | None  # None: not a realistic backtest
    bodies: list[dict[str, Any]]
    warnings: list[dict[str, str]] = field(
        default_factory=list
    )  # what the guard found and let through
    # Patch D66: the funding history the job needs, `(symbol, product, start_ms, end_ms)`; None: none wanted
    funding: tuple[str, str, int, int] | None = None
    own: Series | None = (
        None  # the traded coin's own candles (their holes are named with the result)
    )

    @property
    def needs_download(self) -> bool:
        return bool(self.bodies)

    @property
    def waits(self) -> bool:
        """
        Whether the job has to wait in the phase `downloading_data` (candles or marks to download, or funding rows to
        fetch and put in its file).
        """
        return bool(self.bodies) or self.funding is not None

    @property
    def mark_download(self) -> bool:
        return any(b.get("price_type") == "MARK" for b in self.bodies)


@dataclass(frozen=True)
class Assessment:
    """
    What the catalog holds of one series for the period: whether it is good enough to run on, how much is missing
    and where the longest hole is.
    """

    expected: int
    existing: int
    missing: int  # all missing candles
    counted: int  # missing candles that count (a missing tail of a candle or two is not a hole yet)
    longest: int
    bad: bool
    ranges: Any = ()


def tail_free_bars(step_secs: int) -> int:
    """
    The candles at the very end of the period that may be missing without it being a hole: those that closed
    within the last 15 minutes (at least one candle).
    """
    return max(1, TAIL_FREE_SECS // max(1, step_secs))


def assess(
    catalog_dir: Path,
    bar_type: str,
    instrument_id: str,
    step_secs: int,
    first_ms: int,
    end_ms: int,
    now_ms: int,
    *,
    max_hole: int | None,
) -> Assessment:
    """
    Compare one series with the period `[first_ms, end_ms)` (blocking). It is BAD when it has no candle in the
    period, lacks more than MAX_MISSING_SHARE of them (a missing tail of `tail_free_bars` does not count) or, for
    a guarded series (`max_hole` set), has a single hole longer than `max_hole` candles.
    """
    found = gaps.plan_gaps(
        catalog_dir, bar_type, instrument_id, step_secs, first_ms, end_ms - 1, now_ms
    )[0]
    step_ms = step_secs * 1000
    tail = 0
    window = gaps.expected_window(first_ms, end_ms - 1, step_ms, now_ms)
    if found.missing and window is not None:
        last = found.missing[-1]
        if last.last_open_ms == window[1] * step_ms and last.bars <= tail_free_bars(step_secs):
            tail = last.bars
    counted = found.missing_bars - tail
    counted_ranges = found.missing[:-1] if tail else found.missing
    longest = max((r.bars for r in counted_ranges), default=0)
    bad = bool(
        found.expected_bars
        and (
            found.existing_bars == 0
            or counted > MAX_MISSING_SHARE * found.expected_bars
            or (max_hole is not None and longest > max_hole)
        )
    )
    return Assessment(
        found.expected_bars,
        found.existing_bars,
        found.missing_bars,
        counted,
        longest,
        bad,
        found.missing,
    )


def hole_warning(series: Series, found: Assessment) -> dict[str, str]:
    return {
        "severity": "warning",
        "code": "guarded_series_holes",
        "message": (
            f"The {series.label()} series has {found.missing} of {found.expected} candles missing in the period "
            f"(the longest hole is {found.longest} candle(s)). The strategy ran with those holes in its "
            "higher-timeframe or Kronos data."
        ),
    }


def own_series(instrument_id: str, interval: str) -> Series:
    """
    The traded coin's own candles.
    """
    symbol = instrument_id.split("-")[0]
    step = coverage.interval_seconds(interval)
    return Series(
        bar_type_for(instrument_id, interval), instrument_id, symbol, interval, "base", step
    )


def own_warning(
    catalog_dir: Path, series: Series, start_ms: int, end_ms: int, now_ms: int
) -> list[dict[str, str]]:
    """
    The holes of the traded coin's own candles: they never fail a backtest here, but the result always names them.
    """
    found = assess(
        catalog_dir,
        series.bar_type,
        series.instrument_id,
        series.step_secs,
        start_ms,
        end_ms,
        now_ms,
        max_hole=None,
    )
    if not found.counted:
        return []
    return [
        {
            "severity": "warning",
            "code": "candle_holes",
            "message": (
                f"{found.missing:,} of {found.expected:,} {series.interval} candles of {series.symbol} are missing "
                f"in the period, the longest hole is {found.longest:,} candle(s). The test used what there is."
            ),
        }
    ]


def make_plan(
    catalog_dir: Path,
    *,
    info: dict[str, Any] | None,
    instrument_id: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    realistic: bool,
    now_ms: int,
) -> Plan:
    """
    Compare the catalog with what the backtest needs (blocking; run in a thread). `info` is the compile info of a
    strategy (None for custom code, which reads nothing but its own series). Only what `verify` would fail on is
    downloaded (then the warm-up before the period comes with it): a backtest whose data is good enough starts at
    once, whether or not Bybit can be reached.
    """
    end = min(end_ms, now_ms)
    product = product_of(instrument_id)
    guard: list[Series] = []
    bodies: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    if info is not None and end > start_ms:
        seen: set[str] = set()
        view = {**info, "instrument_id": instrument_id}
        if "timeframes" not in info:
            view["interval"] = interval
        # (only the series the guard looks at are read from the catalog: a plain strategy costs nothing here)
        for req in coverage.requirements(view, "backtest", start_ms, end_ms, now_ms):
            if req.role not in GUARDED_ROLES or is_second_interval(req.interval):
                continue
            series_instrument = req.instrument_id or instrument_id
            bar_type = bar_type_for(series_instrument, req.interval)
            if bar_type in seen:
                continue
            seen.add(bar_type)
            step = coverage.interval_seconds(req.interval)
            symbol = series_instrument.split("-")[0]
            series = Series(bar_type, series_instrument, symbol, req.interval, req.role, step)
            guard.append(series)
            found = assess(
                catalog_dir,
                bar_type,
                series_instrument,
                step,
                start_ms,
                end,
                now_ms,
                max_hole=GUARD_MAX_HOLE,
            )
            # a realistic job fetches every missing candle it can (it tolerates the rest if Bybit cannot be
            # reached); a fast job only what `verify` would fail on
            if found.bad or (realistic and found.counted > 0):
                bodies.append(
                    {
                        "symbols": [symbol],
                        "product": product,
                        "interval": req.interval,
                        "start": coverage.iso(req.start_ms),
                        "end": coverage.iso(end),
                        "full_refresh": False,
                    }
                )
            elif found.missing:
                warnings.append(hole_warning(series, found))
    first_open: int | None = None
    if realistic and end > start_ms:
        first_open = (start_ms - coverage.interval_seconds(interval) * 1000) // 60_000 * 60_000
        marks = assess(
            catalog_dir,
            mark_bar_type(instrument_id),
            instrument_id,
            MARK_STEP_SECS,
            first_open,
            end,
            now_ms,
            max_hole=None,
        )
        if marks.bad or marks.counted > 0:  # every missing minute but a tail of 15 minutes
            bodies.append(
                {
                    "symbols": [instrument_id.split("-")[0]],
                    "product": product,
                    "interval": MARK_INTERVAL,
                    "price_type": "MARK",
                    "start": coverage.iso(first_open),
                    "end": coverage.iso(end),
                    "full_refresh": False,
                }
            )
    own = None
    if end > start_ms and not is_second_interval(interval):
        own = own_series(instrument_id, interval)
        if not bodies:
            warnings.extend(own_warning(catalog_dir, own, start_ms, end, now_ms))
    return Plan(
        instrument_id, start_ms, end, now_ms, tuple(guard), first_open, bodies, warnings, own=own
    )


def _range_text(missing: Any, step_ms: int) -> str:
    first = gaps.describe_ranges(missing, step_ms)[0]
    more = f" and {len(missing) - 1} more range(s)" if len(missing) > 1 else ""
    return f"{first['start']} to {first['end']} UTC{more}"


def verify(catalog_dir: Path, plan: Plan) -> tuple[list[str], list[dict[str, str]]]:
    """
    `(problems, warnings)` once the downloads are over (blocking; run in a thread). A problem fails the backtest:
    a guarded series with no candle in the period, with more than MAX_MISSING_SHARE of them missing or with one hole
    longer than GUARD_MAX_HOLE candles; mark price data with no candle or more than MAX_MISSING_SHARE of the
    period's minutes missing (a missing tail of 15 minutes is a hole, not a failure). Any smaller hole of a
    guarded series is a warning (`guarded_series_holes`).
    """
    problems: list[str] = []
    warnings: list[dict[str, str]] = []
    end = plan.end_ms
    for series in plan.guard:
        found = assess(
            catalog_dir,
            series.bar_type,
            series.instrument_id,
            series.step_secs,
            plan.start_ms,
            end,
            plan.now_ms,
            max_hole=GUARD_MAX_HOLE,
        )
        if found.bad:
            problems.append(
                f"the {series.label()} series does not cover the period: {found.missing} of "
                f"{found.expected} candles are missing (the longest hole is {found.longest}), from "
                f"{_range_text(found.ranges, series.step_secs * 1000)}. "
                "A timeframe or Kronos block of the strategy reads it, so the test would trade on nothing. "
                "Press Run backtest again to download it, or pick a period it covers"
            )
        elif found.missing:
            warnings.append(hole_warning(series, found))
    if plan.mark_first_open_ms is not None:
        found = assess(
            catalog_dir,
            mark_bar_type(plan.instrument_id),
            plan.instrument_id,
            MARK_STEP_SECS,
            plan.mark_first_open_ms,
            end,
            plan.now_ms,
            max_hole=None,
        )
        if found.bad and not found.existing:
            problems.append(
                f"there are no mark price candles ({mark_bar_type(plan.instrument_id)}) for the period "
                "and Bybit sent none. Realistic mode needs them; Fast mode does not and still works"
            )
        elif found.bad:
            problems.append(
                f"{found.counted} of {found.expected} minutes ({found.counted / found.expected:.1%}) of the mark "
                "price data are missing after the download, more than the 2 % Realistic mode accepts. "
                "Download it again later, or use Fast mode (it does not need it)"
            )
    if plan.own is not None:
        warnings.extend(own_warning(catalog_dir, plan.own, plan.start_ms, end, plan.now_ms))
    return problems, warnings


def download_failure_message(plan: Plan, reason: str) -> str:
    what = "the mark price and candle data" if plan.mark_download else "the candle data"
    text = f"Could not download {what} this backtest needs from Bybit ({reason})."
    if plan.mark_download:
        text += " Realistic mode needs the mark price data; Fast mode does not and still works."
    return text


AfterFn = Callable[[str], Awaitable[None]]


class BacktestPrep:
    """
    One task per backtest that waits for its data: starts the Data jobs, follows them, then hands over.
    """

    def __init__(
        self,
        backtests: BacktestService,
        data_jobs: DataJobService,
        catalog_dir: Path,
        funding: Any = None,
    ) -> None:
        self.funding = funding  # Patch D66: a `funding.FundingService`
        self.backtests = backtests
        self.data_jobs = data_jobs
        self.catalog_dir = catalog_dir
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._jobs: dict[str, list[str]] = {}  # the Data jobs this task started (not reused ones)
        backtests.download_cancel = self.cancel

    _closing = False

    def start(self, job_id: str, plan: Plan, after: AfterFn) -> None:
        self._tasks[job_id] = asyncio.create_task(self._run(job_id, plan, after))

    def cancel(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        if task is None:
            return False
        for data_job in self._jobs.get(job_id, []):
            self.data_jobs.cancel(data_job)
        task.cancel()
        return True

    async def shutdown(self) -> None:
        self._closing = (
            True  # (the jobs end as interrupted by the shutdown, not as cancelled by the user)
        )
        for task in list(self._tasks.values()):
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def _download(self, job_id: str, plan: Plan) -> str | None:
        """
        Run the downloads one after the other. Returns the reason of the first failure, or None.
        """
        total = len(plan.bodies)
        failure: str | None = None
        for index, raw in enumerate(plan.bodies):
            try:
                parsed = parse_request(raw)
            except DownloadError as exc:
                failure = failure or str(exc)
                continue
            bar_type = (
                f"{parsed.symbols[0]}-{parsed.product}.BYBIT-{parsed.interval}"
                f"-{parsed.price_type}-EXTERNAL"
            )
            # another download of this very series may be on (another backtest's): wait until it is over, then
            # start our own (it fetches only what is still missing), so the period we need is always asked for
            while True:
                running = self.data_jobs.active_for(bar_type)
                if not running:
                    break
                self.backtests.set_phase_progress(job_id, PHASE, index / total)
                await asyncio.sleep(POLL_S)
            data_job_id = self.data_jobs.create(parsed, raw)["id"]
            self._jobs.setdefault(job_id, []).append(data_job_id)
            while True:
                job = self.data_jobs.get(data_job_id)
                if job is None or job["state"] not in ("queued", "running"):
                    break
                self.backtests.set_phase_progress(
                    job_id, PHASE, (index + float(job["progress"])) / total
                )
                await asyncio.sleep(POLL_S)
            final = job or {"state": "failed", "message": "the download job disappeared"}
            if final["state"] != "completed":
                failure = failure or str(final.get("message") or final["state"])
        return failure

    async def _funding(self, job_id: str, plan: Plan) -> None:
        """
        Patch D66: the funding rows of the period go into the job. Whatever goes wrong the job goes on (funding is a
        small cost): its result then says that funding is not counted for the part without data.
        """
        assert plan.funding is not None
        symbol, product, start_ms, end_ms = plan.funding
        try:
            if self.funding is None:
                raise RuntimeError("no funding service")
            found = await self.funding.ensure(
                symbol, product, start_ms, end_ms, int(time.time() * 1000)
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.exception("funding history failed")
            found = funding_mod.Funding(
                uncovered=[(start_ms, end_ms)], error=f"funding data failed ({type(exc).__name__})"
            )
        self.backtests.set_funding(job_id, found)

    async def _run(self, job_id: str, plan: Plan, after: AfterFn) -> None:
        try:
            failure = await self._download(job_id, plan)
            # a download that failed (Bybit cannot be reached, or it was cancelled) matters only if what the catalog
            # holds is not good enough anyway
            problems, warnings = await asyncio.to_thread(verify, self.catalog_dir, plan)
            if problems:
                message = problems[0]
                if failure:
                    message = f"{download_failure_message(plan, failure)} {message}"
                self.backtests.fail_prep(job_id, message)
                return
            if warnings:
                self.backtests.add_params(job_id, guard_warnings=warnings)
            if plan.funding is not None:
                await self._funding(job_id, plan)
            self.backtests.set_phase_progress(job_id, PHASE, 1.0)
            await after(job_id)
        except asyncio.CancelledError:
            if self._closing:
                self.backtests.fail_prep(job_id, "interrupted by an API shutdown")
            else:
                self.backtests.fail_prep(job_id, "cancelled by user", state="cancelled")
            raise
        except BacktestError as exc:
            self.backtests.fail_prep(
                job_id,
                str(exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail),
            )
        except Exception as exc:  # never leave a job stuck in the download phase
            LOG.exception("backtest data preparation failed")
            self.backtests.fail_prep(job_id, f"data preparation failed: {type(exc).__name__}")
        finally:
            self._tasks.pop(job_id, None)
            self._jobs.pop(job_id, None)
