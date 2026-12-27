"""
Patch 5.3: the forecasts of a Kronos backtest, computed BEFORE the run.

The backtest sandbox has no network and runs strategy code, so it never talks to the forecaster. Instead
platform-api (trusted) does the work first:

1. `resolve_blocks`  the strategy's Kronos blocks with the "every N bars" in force (the block's own N, else
   the Settings default for the interval OF THE BLOCK'S TIMEFRAME) and, Patch D44, the series each block
   reads (a block on a longer timeframe of a multi-timeframe Bars block reads that timeframe's own candles);
2. `build_plan`      reads the bars of the run (and the `lookback` bars before it) from the catalog and lists
   the bars a forecast is made on: the schedule of `platform_worker.kronos_table.schedule` (the first bar
   of the run and every bar whose open time is a multiple of N bars) that have a full window of
   CONSECUTIVE closed bars ending at that bar - a forecast made at bar t sees bars <= t and nothing else;
   Patch D44: a block on a timeframe other than the strategy's subscribed series reads the catalog series
   `<ID>-<TF>-LAST-EXTERNAL` from `lookback` candles before the start (`read_block_series`; what that series
   lacks is aggregated from the base series with the runtime's own aggregator) and is scheduled on its OWN
   clock; its first forecast is the one made on the last candle that closed at or before the start (what
   a live start makes when its history replay ends), so a 1-hour block has a forecast from the first
   evaluation on, as a live run does;
3. `assess`          counts, looks the keys up in the disk cache and estimates the time (the pre-flight; per
   block, per timeframe and in total: the limits apply to the total);
4. `execute`         asks the forecaster for the missing ones, stores them in the cache and returns the table
   the job carries (`platform_worker.kronos_table`), usable from the NEXT bar on. Patch D58: it first looks
   the cache up again (`refresh`), so forecasts another preparation finished while this one waited its turn
   are not computed twice. Patch D61: a forecaster with batch workers (the fast engine) is asked 16
   forecasts per request, two requests in flight; any other one (the exact engine, an older service, a
   pool that gave up) one at a time as before. Both give the same table in the same engine.

Reproducibility: the forecaster is seeded per request and was verified bit-identical for the same input on
the CPU, and every forecast is cached under a key that holds the instrument bar
type, the bar's time, lookback, horizon, samples, seed, the model / tokenizer / Kronos / torch pin and the
forecaster code version, plus a digest of the candles themselves (a re-downloaded catalog never reuses a
forecast made on other candles). A re-run is therefore a pure cache read and gives the same table.
If the forecaster were ever not deterministic, the first result is what the cache keeps, so a run is still
repeatable.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from platform_worker import kronos_table

from . import catalog_ops, forecaster_client
from .compiler import timeframes as _timeframes
from .forecaster_client import ForecasterClient, ForecasterError

NS = 1_000_000_000
CACHE_VERSION = 1
CACHE_FILE = "forecast-cache.sqlite3"
MAX_CACHE_ROWS = 400_000
MAX_CHART_ROWS = 2000  # Patch 5.4: full forecasts kept for the Monitor charts (a few KB each)

# pre-flight thresholds: a run above WARN_* asks for confirmation, above MAX_* is refused
WARN_FORECASTS = 500  # forecasts still to compute
WARN_SECONDS = 900.0  # estimated time still to spend (15 minutes)
# Patch D79: two separate limits (before, one count of ALL forecasts was used for both).
# Compute limit, per run: the forecasts still to compute, and the
# estimated time they take. Forecasts already stored do not count.
MAX_FORECASTS = 5000
MAX_SECONDS = 6 * 3600.0
# Size limit, per backtest: the forecasts one backtest carries in its job
# file, stored or not. Derived from the job file bound (`backtests.MAX_JOB_BYTES`, 1,900,000 bytes) in
# as follows: 400,000 for the largest allowed code (200,000 bytes, every
# byte escaped to two), 100,000 for the rest of the file, and 145 bytes for a table row at most. The backtester
# reads at most 20,000 rows (`kronos_table.MAX_ROWS`).
MAX_BACKTEST_FORECASTS = 9300
CODE_COMPUTE = "kronos_too_many_forecasts"  # the compute limit (the code it always had)
CODE_SIZE = "kronos_backtest_too_large"  # the size limit
MAX_SERIES_BARS = 1_500_000  # the sandbox's own limit
MIN_COST_SAMPLE = 8  # a preparation with fewer computed forecasts says nothing about the speed
BATCH_IN_FLIGHT = (
    2  # Patch D61: batch requests asked at once (keeps every worker of the service busy)
)
LEGACY_ENGINE = "exact:5.2a-1"  # the engine of every forecast stored before D61 (no `engine` value)
BUSY_RETRIES = 12  # 503 / 504 answers of one forecast before giving up
BUSY_WAIT_S = 5.0
LOST_RETRIES = 2  # unreachable / timeout answers of one forecast before giving up
PIN_KEY = "pin"
PREVIOUS_PIN_KEY = "pin_previous"


class PrepError(Exception):
    """
    A problem the user must fix; `code` is the API error code, `status` the HTTP status.
    """

    def __init__(self, code: str, message: str, status: int = 422, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra


class PrepCancelled(Exception):
    """
    The user cancelled the backtest while its forecasts were computed.
    """


# ---- cache ------------------------------------------------------------------------------------
COST_WINDOW = 200  # the measured cost is the mean of about the last 200 forecasts
# Patch D68: no real forecast takes an hour (the slowest benchmark figure, 16 samples of a long window in
# the exact engine, is a few seconds), so a stored mean above this is damage and is ignored
MAX_COST_SECONDS = 3600.0
# Patch D68: a measured figure is used only between the estimate divided by BELOW and the estimate times
# ABOVE. A real figure is often a little under the estimate and can be many times above it (many samples of a
# long window on a busy computer). So there is less room below the estimate than above it.
COST_PLAUSIBLE_BELOW = 10.0
COST_PLAUSIBLE_ABOVE = 30.0
COSTS_RESET_KEY = "costs_reset"
COSTS_RESET_TAG = "d68"


def usable_cost(value: Any) -> bool:
    """
    Patch D68: True for a time per forecast that can be believed: a finite number above 0 and not above
    `MAX_COST_SECONDS`.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and 0.0 < number <= MAX_COST_SECONDS


_OPEN_LOCK = (
    threading.Lock()
)  # Patch D61: handles opened at the same moment set the file up one at a time


class ForecastCache:
    """
    The forecasts on disk (SQLite, one file in the API's data volume) and the measured cost of a forecast
    per configuration. Thread-safe.
    """

    def __init__(self, path: Path | str) -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        with _OPEN_LOCK, self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS forecasts (
                    key TEXT PRIMARY KEY, base REAL NOT NULL, close REAL NOT NULL,
                    high REAL NOT NULL, low REAL NOT NULL, spread REAL, ms REAL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS costs (config TEXT PRIMARY KEY, n INTEGER NOT NULL, mean REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS chart_forecasts (
                    key TEXT PRIMARY KEY, payload TEXT NOT NULL, created REAL NOT NULL);
                """
            )
            # Patch D68: once, drop the batch cost rows: before D68 they were folded with a wrong weight and
            # may hold a wrong figure that still looks fine. The estimate is used until the next large
            # preparation measures again (the other cost rows are written one forecast at a time: correct).
            done = self._conn.execute("SELECT v FROM meta WHERE k=?", (COSTS_RESET_KEY,)).fetchone()
            if not done or done[0] != COSTS_RESET_TAG:
                self._conn.execute("DELETE FROM costs WHERE config LIKE '%@fast/batch'")
                self._conn.execute(
                    "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (COSTS_RESET_KEY, COSTS_RESET_TAG),
                )
            # Patch D61: which engine a stored forecast belongs to (NULL = stored before D61 = the exact
            # engine of 5.2a; nothing is rewritten)
            cols = {row[1] for row in self._conn.execute("PRAGMA table_info(forecasts)")}
            if "engine" not in cols:
                try:
                    self._conn.execute("ALTER TABLE forecasts ADD COLUMN engine TEXT")
                except sqlite3.OperationalError as exc:
                    # another handle added it a moment ago: that is not a damaged file
                    if "duplicate column name" not in str(exc):
                        raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_many(
        self, keys: list[str]
    ) -> dict[str, tuple[float, float, float, float, float | None]]:
        found: dict[str, tuple[float, float, float, float, float | None]] = {}
        with self._lock:
            for i in range(0, len(keys), 400):
                chunk = keys[i : i + 400]
                marks = ",".join("?" * len(chunk))
                for key, base, close, high, low, spread in self._conn.execute(
                    f"SELECT key, base, close, high, low, spread FROM forecasts WHERE key IN ({marks})",  # noqa: S608
                    chunk,
                ):
                    found[key] = (base, close, high, low, spread)
        return found

    def put(
        self,
        key: str,
        row: tuple[float, float, float, float, float | None],
        ms: float | None = None,
        engine: str | None = None,
    ) -> None:
        """
        Store a forecast; an existing key keeps its FIRST value (a re-run never changes a result).
        `engine` (Patch D61) is `forecaster_client.engine_id(pin)` of the forecaster that made it.
        """
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO forecasts "
                "(key, base, close, high, low, spread, ms, created, engine) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (key, *row, ms, time.time(), engine),
            )

    def put_many(
        self,
        rows: list[tuple[str, tuple[float, float, float, float, float | None], float | None]],
        engine: str | None = None,
    ) -> None:
        """
        Patch D61: store many forecasts in ONE transaction (a commit per forecast was one disk write
        each). The first value of a key still wins.
        """
        if not rows:
            return
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO forecasts "
                    "(key, base, close, high, low, spread, ms, created, engine) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    [(key, *row, ms, now, engine) for key, row, ms in rows],
                )
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def counts_by_engine(self) -> dict[str, int]:
        """
        Patch D61: stored forecasts per engine identity (`forecaster_client.engine_id`); the ones stored
        before D61 count as the exact engine of 5.2a.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT COALESCE(engine, ?), COUNT(*) FROM forecasts GROUP BY 1", (LEGACY_ENGINE,)
            ).fetchall()
        return {str(name): int(n) for name, n in rows}

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0])

    def prune(self, keep: int | None = None) -> int:
        """
        Drop the oldest forecasts beyond `keep`; returns how many.
        """
        with self._lock:
            keep = MAX_CACHE_ROWS if keep is None else keep
            extra = self.count() - keep
            if extra <= 0:
                return 0
            self._conn.execute(
                "DELETE FROM forecasts WHERE key IN "
                "(SELECT key FROM forecasts ORDER BY created ASC LIMIT ?)",
                (extra,),
            )
            return extra

    def get_chart(self, key: str) -> dict[str, Any] | None:
        """
        Patch 5.4: the full forecast (every predicted candle) the Monitor chart drew for `key`.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM chart_forecasts WHERE key=?", (key,)
            ).fetchone()
        try:
            value = json.loads(row[0]) if row else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def put_chart(self, key: str, payload: dict[str, Any], keep: int = MAX_CHART_ROWS) -> None:
        """
        Store a chart forecast (the first value of a key wins) and drop the oldest beyond `keep`.
        """
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO chart_forecasts (key, payload, created) VALUES (?,?,?)",
                (key, json.dumps(payload, separators=(",", ":")), time.time()),
            )
            self._conn.execute(
                "DELETE FROM chart_forecasts WHERE key IN (SELECT key FROM chart_forecasts "
                "ORDER BY created DESC LIMIT -1 OFFSET ?)",
                (keep,),
            )

    def record_cost(self, config: str, seconds: float, count: int = 1) -> None:
        """
        Fold `count` forecasts that each took `seconds` into the running mean of `config` (the last ~200).
        Patch D61: the config of the fast engine carries its own suffix (`cost_config`), so a figure
        measured in one engine is never used for the other.
        Patch D68: the weight of the new sample is `min(1, count / n)`, so the mean always lies between the
        old mean and `seconds` (a batch of 200 or more replaces it); a `seconds` that is not a usable time is
        ignored; a stored mean that is not usable (`usable_cost`) is not folded into but replaced.
        """
        if not usable_cost(seconds):
            return
        seconds = float(seconds)
        count = max(1, int(count))
        with self._lock:
            row = self._conn.execute(
                "SELECT n, mean FROM costs WHERE config=?", (config,)
            ).fetchone()
            if row and usable_cost(row[1]):
                try:
                    old_n = max(0, int(row[0]))
                except (TypeError, ValueError, OverflowError):
                    old_n = 0  # a count column that was edited by hand
                n = min(old_n + count, COST_WINDOW)
                weight = min(1.0, count / n)
                mean = float(row[1]) + (seconds - float(row[1])) * weight
            else:
                n, mean = min(count, COST_WINDOW), seconds
            self._conn.execute(
                "INSERT INTO costs (config, n, mean) VALUES (?,?,?) "
                "ON CONFLICT(config) DO UPDATE SET n=excluded.n, mean=excluded.mean",
                (config, n, mean),
            )

    def cost(self, config: str) -> float | None:
        """
        The measured mean seconds of one forecast of `config`, or None when nothing usable is stored
        (Patch D68: a stored figure that is not finite, not above 0 or above `MAX_COST_SECONDS` is ignored).
        """
        with self._lock:
            row = self._conn.execute("SELECT mean FROM costs WHERE config=?", (config,)).fetchone()
        return float(row[0]) if row and usable_cost(row[0]) else None

    def remember_pin(self, pin: dict[str, Any]) -> dict[str, Any] | None:
        """
        Store the pin of the running forecaster; returns the one stored before (Patch D61: the caller says
        once when it changed). A changed pin keeps the old one as the previous pin (`previous_pin`).
        """
        previous = self.last_pin()
        with self._lock:
            if previous is not None and previous != pin:
                self._conn.execute(
                    "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (PREVIOUS_PIN_KEY, json.dumps(previous, sort_keys=True)),
                )
            self._conn.execute(
                "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (PIN_KEY, json.dumps(pin, sort_keys=True)),
            )
        return previous

    def previous_pin(self) -> dict[str, Any] | None:
        """Patch D61: the pin that was in force before the last change of pin (None = never changed)."""
        return self.last_pin(PREVIOUS_PIN_KEY)

    def last_pin(self, key: str = PIN_KEY) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        try:
            value = json.loads(row[0]) if row else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None


def open_cache(path: Path) -> ForecastCache:
    """
    Open the cache; a corrupt or truncated file (disk full, ...) is moved aside as
    `<name>.corrupt-<time>` (with its -wal / -shm) and a fresh cache is created: forecasts can be
    recomputed, the measured costs and the pin are only an optimisation.
    """
    try:
        cache = ForecastCache(path)
        cache.count()
        cache.prune()
        return cache
    except sqlite3.DatabaseError:
        stamp = int(time.time())
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(path) + suffix)
            if src.exists():
                src.replace(Path(f"{path}.corrupt-{stamp}{suffix}"))
        return ForecastCache(path)


# ---- blocks, series, plan -----------------------------------------------------------------------
@dataclass(frozen=True)
class Block:
    index: int
    node_id: str
    lookback: int
    horizon: int
    samples: int
    seed: int
    every: int
    every_source: str  # "node" (the block's own N) | "settings" (the Settings default)
    # Patch D44: the series the block reads. `bar_type` "" = the plan's own (subscribed) series, which is
    # what every block of an older strategy reads; `bar_ns` 0 = the plan's bar length
    slot: int = 1
    interval: str = ""
    bar_type: str = ""
    bar_ns: int = 0
    base: bool = True
    # Patch D45b: a block on ANOTHER coin's series (a Market bars block): the coin, the feed number and the
    # coin's base series its missing candles are rebuilt from ("" / 0 = the run's own base series)
    instrument_id: str = ""
    feed: int = 0
    src_bar_type: str = ""
    src_ns: int = 0

    @property
    def config(self) -> str:
        return f"{self.lookback}/{self.horizon}/{self.samples}"

    def to_json(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "index": self.index,
            "lookback": self.lookback,
            "horizon": self.horizon,
            "samples": self.samples,
            "seed": self.seed,
            "every_n": self.every,
            "every_source": self.every_source,
            **(
                {"slot": self.slot, "interval": self.interval, "bar_type": self.bar_type}
                if not self.base
                else {}
            ),
            **({"feed": self.feed, "instrument_id": self.instrument_id} if self.feed else {}),
        }


Row = tuple[int, float, float, float, float, float]  # (open_ns, o, h, l, c, v)


@dataclass
class Job:
    key: str
    block: int  # position in Plan.blocks
    idx: int  # index in Plan.series (or, for `series`, in Plan.extra[series]) of the bar it is made on
    open_ns: int
    series: str = (
        ""  # Patch D44: the bar type of a series other than the plan's own ("" = the plan's)
    )


@dataclass
class Plan:
    blocks: list[Block]
    bar_type: str
    bar_ns: int
    pin: dict[str, Any]
    series: list[Row]
    jobs: list[Job]
    skipped: dict[int, int] = field(
        default_factory=dict
    )  # block index -> forecasts without a full window
    cached: dict[str, tuple[float, float, float, float, float | None]] = field(default_factory=dict)
    windows: dict[str, list[Row]] = field(default_factory=dict)  # job key -> its window (compact())
    extra: dict[str, list[Row]] = field(default_factory=dict)  # Patch D44: bar type -> other series
    series_info: dict[str, dict[str, Any]] = field(default_factory=dict)  # bar type -> where from

    def rows_of(self, job: Job) -> list[Row]:
        """
        The series a job's bar is in.
        """
        return self.extra.get(job.series, []) if job.series else self.series

    def compact(self) -> None:
        """
        Keep only the windows of the forecasts still to compute and drop the whole series: a preparation
        that waits its turn then holds a few MB instead of up to 1.5 million bars.
        """
        for job in self.missing():
            lb = self.blocks[job.block].lookback
            self.windows[job.key] = self.rows_of(job)[job.idx - lb + 1 : job.idx + 1]
        self.series = []
        self.extra = {}

    def missing(self) -> list[Job]:
        return [j for j in self.jobs if j.key not in self.cached]


def plan_engine_id(plan: Plan) -> str | None:
    """
    The identity of the forecasts of a plan (`engine_id`).
    """
    return forecaster_client.engine_id(plan.pin) if plan.pin else None


def resolve_blocks(
    kronos_info: list[dict[str, Any]],
    settings_doc: dict[str, Any] | None,
    interval: str,
    instrument_id: str | None = None,
) -> list[Block]:
    """
    The Kronos blocks of a compiled graph (`info["kronos"]`) with the "every N bars" in force.

    Patch D44: `interval` is the run's subscribed (base) interval. A row that reads another timeframe of
    the Bars block (`base` False) gets that timeframe's interval, its own series name (from
    `instrument_id`, the run's market) and the Settings default OF THAT INTERVAL; every other row reads
    the run's series as before (`bar_type` "").
    """
    from .compiler.registry import bar_type_for, interval_seconds

    blocks = []
    for row in kronos_info:
        own = int(row.get("every_n") or 0)
        base = bool(row.get("base", True))
        feed = int(row.get("feed") or 0)  # Patch D45b: a block on another coin's series
        block_interval = interval if base else str(row["interval"])
        default = kronos_table_default(settings_doc, block_interval)
        if feed:
            block_type = str(
                row.get("bar_type") or bar_type_for(str(row["instrument_id"]), block_interval)
            )
            block_ns = interval_seconds(block_interval) * NS
        else:
            block_type = (
                bar_type_for(instrument_id or str(row.get("instrument_id")), block_interval)
                if not base
                else ""
            )
            block_ns = 0 if base else interval_seconds(block_interval) * NS
        blocks.append(
            Block(
                index=int(row["index"]),
                node_id=str(row["node_id"]),
                lookback=int(row["lookback"]),
                horizon=int(row["horizon"]),
                samples=int(row["samples"]),
                seed=int(row["seed"]),
                every=own or default,
                every_source="node" if own else "settings",
                slot=int(row.get("slot", 1)),
                interval=block_interval,
                bar_type=block_type,
                bar_ns=block_ns,
                base=base,
                instrument_id=str(row["instrument_id"]) if feed else "",
                feed=feed,
                src_bar_type=str(row.get("src_bar_type") or "") if feed else "",
                src_ns=int(row.get("src_ns") or 0) if feed else 0,
            )
        )
    return blocks


def kronos_table_default(settings_doc: dict[str, Any] | None, interval: str) -> int:
    from . import runtime_settings

    return int(runtime_settings.forecast_every_for(settings_doc, interval) or 1)


def parse_ts(text: str) -> int:
    """
    An ISO-8601 time as nanoseconds, exactly like the sandbox (`runner._parse_ts`): no zone means UTC.
    """
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1_000_000_000)


def read_series(
    catalog_dir: Path | str,
    bar_type: str,
    bar_ns: int,
    start_ns: int | None,
    end_ns: int | None,
    history_bars: int,
) -> tuple[list[Row], int]:
    """
    The stored bars of `bar_type` from `history_bars` bars before the run to its end (blocking: call from a
    thread), oldest first, one per open time, and the index of the first bar OF THE RUN (a close time in
    `[start, end]`, what the sandbox feeds the strategy). Raises `PrepError` when the run has no bars.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_dir)
    if not path.exists():
        raise PrepError("no_data", "the data catalog is not available")
    lo = None if start_ns is None else max(0, start_ns - history_bars * bar_ns)
    with catalog_ops.read_lock(path):
        catalog = ParquetDataCatalog(str(path))
        bars = catalog.query(NautilusDataType.Bar, identifiers=[bar_type], start=lo, end=end_ns)
    rows: list[Row] = []
    run_first = -1
    for bar in sorted(bars, key=lambda b: int(b.ts_event)):
        close_ns = int(bar.ts_event)
        open_ns = close_ns - bar_ns
        if rows and open_ns <= rows[-1][0]:
            continue
        rows.append(
            (
                open_ns,
                float(bar.open),
                float(bar.high),
                float(bar.low),
                float(bar.close),
                float(bar.volume),
            )
        )
        if run_first < 0 and (start_ns is None or close_ns >= start_ns):
            run_first = len(rows) - 1
    if run_first < 0 or not rows:
        raise PrepError("no_data", f"no {bar_type} bars in the catalog for the requested period")
    if len(rows) > MAX_SERIES_BARS:
        raise PrepError("too_many_bars", f"too many bars ({len(rows)}) for a forecast backtest")
    return rows, run_first


def _read_rows(
    catalog_dir: Path | str, bar_type: str, bar_ns: int, lo: int | None, end_ns: int | None
) -> list[Row]:
    """
    The stored bars of `bar_type` between `lo` and `end_ns` as rows, oldest first, one per open time
    (blocking). An absent catalog or series gives an empty list.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_dir)
    if not path.exists():
        return []
    with catalog_ops.read_lock(path):
        catalog = ParquetDataCatalog(str(path))
        bars = catalog.query(NautilusDataType.Bar, identifiers=[bar_type], start=lo, end=end_ns)
    rows: list[Row] = []
    for bar in sorted(bars, key=lambda b: int(b.ts_event)):
        open_ns = int(bar.ts_event) - bar_ns
        if rows and open_ns <= rows[-1][0]:
            continue
        rows.append(
            (
                open_ns,
                float(bar.open),
                float(bar.high),
                float(bar.low),
                float(bar.close),
                float(bar.volume),
            )
        )
    return rows


class _AggInput:
    """
    A closed base bar in the shape the generated runtime's aggregator reads.
    """

    __slots__ = ("open", "high", "low", "close", "volume", "ts_event")

    def __init__(self, row: Row, base_ns: int) -> None:
        self.open, self.high, self.low, self.close, self.volume = row[1:]
        self.ts_event = row[0] + base_ns


def aggregate_rows(base_rows: list[Row], base_ns: int, step_ns: int) -> list[Row]:
    """
    Patch D44: the bars of a longer timeframe built from closed base bars with the generated module's OWN
    aggregator (`timeframes.AGGREGATOR_SOURCE`, run here so the epoch alignment, the dropped partial
    first bucket and the handling of gaps are the runtime's, not a copy of it).
    """
    scope: dict[str, Any] = {}
    exec(_timeframes.AGGREGATOR_SOURCE, scope)  # noqa: S102 - our own static source text
    agg = scope["_Aggregator"](step_ns, base_ns)
    out: list[Row] = []
    for row in base_rows:
        for bar in agg.push(_AggInput(row, base_ns)):
            out.append((bar.ts_event - step_ns, bar.open, bar.high, bar.low, bar.close, bar.volume))
    return out


MAX_HOLE_READS = 40  # more separate holes than this: one read of the whole range is cheaper


def _base_rows_for(
    catalog_dir: Path | str,
    bar_type: str,
    base_ns: int,
    own_ns: int,
    missing: list[int],
    grid_lo: int,
    end_ns: int,
) -> list[Row]:
    """
    The base bars that cover the candles `missing` (open times on the candle grid): one read per run of
    consecutive missing candles (a long backtest with a few holes does not read a year of 1-minute bars),
    or one read of the whole range when there are many runs. Every read starts on a candle boundary, so
    the aggregator's dropped partial first bucket never costs a candle.
    """
    runs: list[tuple[int, int]] = []
    for t in missing:
        if runs and t == runs[-1][1]:
            runs[-1] = (runs[-1][0], t + own_ns)
        else:
            runs.append((t, t + own_ns))
    if len(runs) > MAX_HOLE_READS:
        return _read_rows(catalog_dir, bar_type, base_ns, grid_lo, end_ns)
    rows: list[Row] = []
    for a, b in runs:
        rows.extend(_read_rows(catalog_dir, bar_type, base_ns, a, min(b, end_ns)))
    return rows


def read_block_series(
    catalog_dir: Path | str,
    block: Block,
    base_bar_type: str,
    base_ns: int,
    start_ns: int,
    end_ns: int,
    history_bars: int,
) -> tuple[list[Row], int, dict[str, Any]]:
    """
    Patch D44: the candles of the timeframe a Kronos block reads when it is not the run's own series, from
    `history_bars` candles before the start to the end of the run, and the index of the block's FIRST
    scheduled candle: the last one that closed at or before the start (what a live start forecasts when
    its history replay ends), else the first one after it. Real candles of the timeframe come first (the
    catalog series `<ID>-<TF>-LAST-EXTERNAL`); a candle it lacks is built from the base series (where that
    covers it) with the runtime's aggregator. Returns `(rows, first, info)`; `rows` may be empty (nothing
    to forecast from: the block's forecasts are skipped), `info` says where the candles came from.
    """
    own_ns = block.bar_ns
    lo = max(0, start_ns - history_bars * own_ns)
    rows = _read_rows(catalog_dir, block.bar_type, own_ns, lo, end_ns)
    grid_lo = lo // own_ns * own_ns
    last_open = end_ns // own_ns * own_ns - own_ns
    present = {r[0] for r in rows}
    wanted = range(grid_lo, last_open + 1, own_ns) if last_open >= grid_lo else range(0)
    missing = [t for t in wanted if t not in present]
    source = "catalog"
    from_base = 0
    # (a Market bars block on its coin's own base series has nothing else to rebuild its candles from)
    if missing and base_ns and own_ns % base_ns == 0 and block.bar_type != base_bar_type:
        base_rows = _base_rows_for(
            catalog_dir, base_bar_type, base_ns, own_ns, missing, grid_lo, end_ns
        )
        if base_rows:
            built = {r[0]: r for r in aggregate_rows(base_rows, base_ns, own_ns)}
            merged = {r[0]: r for r in rows}
            for t in missing:
                if t in built:
                    merged[t] = built[t]
                    from_base += 1
            rows = [merged[t] for t in sorted(merged)]
            source = "aggregated" if not present else "mixed" if from_base else "catalog"
    if not rows:
        source = "none"
    cut = start_ns // own_ns * own_ns
    first = next((n for n, r in enumerate(rows) if r[0] + own_ns >= cut), -1)
    if first < 0:
        rows, first = [], 0
    if len(rows) > MAX_SERIES_BARS:
        raise PrepError("too_many_bars", f"too many bars ({len(rows)}) for a forecast backtest")
    return (
        rows,
        first,
        {
            "interval": block.interval,
            "rows": len(rows),
            "source": source,
            "from_base": from_base,
            "missing": len(missing) - from_base,
        },
    )


def window_digest(window: list[Row]) -> str:
    h = hashlib.sha256()
    for row in window:
        h.update(struct.pack("<q5d", *row))
    return h.hexdigest()


def make_key(pin: dict[str, Any], bar_type: str, block: Block, open_ns: int, digest: str) -> str:
    doc = {
        "v": CACHE_VERSION,
        "pin": pin,
        "sampling": forecaster_client.SAMPLING,
        "bar_type": bar_type,
        "bar_open_ns": open_ns,
        "lookback": block.lookback,
        "horizon": block.horizon,
        "samples": block.samples,
        "seed": block.seed,
        "data": digest,
    }
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def contiguous(window: list[Row], bar_ns: int) -> bool:
    return all(window[k][0] - window[k - 1][0] == bar_ns for k in range(1, len(window)))


def estimate_count(start_ns: int, end_ns: int, bar_ns: int, every: int) -> int:
    """
    A cheap upper-ish estimate of the forecasts of one block over a period (no catalog read).
    """
    bars = max(0, (end_ns - start_ns) // bar_ns)
    return bars // max(1, every) + 1


def build_plan(
    *,
    series: list[Row],
    run_first: int,
    bar_type: str,
    bar_ns: int,
    blocks: list[Block],
    pin: dict[str, Any],
    cache: ForecastCache | None,
    extra: dict[str, tuple[list[Row], int]] | None = None,
) -> Plan:
    """
    The forecasts a run needs (see the module text) and which of them the cache already holds.
    `extra` (Patch D44): bar type -> (rows, first scheduled index) of the other timeframes the blocks read.
    """
    extra = extra or {}
    jobs: list[Job] = []
    skipped: dict[int, int] = {}
    for pos, block in enumerate(blocks):
        if block.bar_type:
            rows, first = extra.get(block.bar_type, ([], 0))
            b_ns, b_type, tag = block.bar_ns, block.bar_type, block.bar_type
        else:
            rows, first, b_ns, b_type, tag = series, run_first, bar_ns, bar_type, ""
        open_times = [row[0] for row in rows[first:]]
        index_of = {t: first + n for n, t in enumerate(open_times)}

        def full_window(
            t: int,
            block: Block = block,
            rows: list[Row] = rows,
            b_ns: int = b_ns,
            index_of: dict[int, int] = index_of,
        ) -> bool:
            n = index_of[t]
            window = rows[n - block.lookback + 1 : n + 1] if n + 1 >= block.lookback else []
            return len(window) == block.lookback and contiguous(window, b_ns)

        made, miss = kronos_table.schedule(open_times, b_ns, block.every, full_window)
        for t in made:
            n = index_of[t]
            window = rows[n - block.lookback + 1 : n + 1]
            key = make_key(pin, b_type, block, t, window_digest(window))
            jobs.append(Job(key=key, block=pos, idx=n, open_ns=t, series=tag))
        if miss:
            skipped[block.index] = miss
    plan = Plan(blocks, bar_type, bar_ns, pin, series, jobs, skipped)
    plan.extra = {t: r for t, (r, _first) in extra.items()}
    if cache is not None and jobs:
        plan.cached = cache.get_many([j.key for j in jobs])
    return plan


# ---- assessment (the pre-flight) ----------------------------------------------------------------
def cost_config(block: Block, engine: str = "exact", workers: int = 0) -> str:
    """
    The key of the measured cost of a block's forecasts. Patch D61: the exact engine keeps the key of
    before (`128/10/1`, one forecast at a time); the fast engine has its own (`128/10/1@fast` one at a
    time, `128/10/1@fast/batch` the time per forecast of a whole preparation with batch workers), so a
    figure measured in one engine is never used for the other.
    """
    if engine != "fast":
        return block.config
    return f"{block.config}@fast/batch" if workers > 0 else f"{block.config}@fast"


def seconds_each(
    block: Block, cache: ForecastCache | None, engine: str = "exact", workers: int = 0
) -> tuple[float, str]:
    """
    Seconds one forecast of this block takes and where the figure comes from (measured on this machine
    by earlier runs of the same engine, else scaled from that engine's benchmark; with batch workers the
    benchmark figure is divided by the speed-up measured for that many workers).
    """
    est = forecaster_client.estimate_seconds(
        block.lookback, block.horizon, block.samples, engine
    ) / forecaster_client.batch_speedup(workers)
    measured = cache.cost(cost_config(block, engine, workers)) if cache is not None else None
    # Patch D68: inside the plausible band around the estimate, else the measured figure is damaged
    if (
        measured is not None
        and usable_cost(measured)
        and est / COST_PLAUSIBLE_BELOW <= measured <= est * COST_PLAUSIBLE_ABOVE
    ):
        return measured, "measured"
    return est, "estimated"


def fmt_duration(seconds: float) -> str:
    if not math.isfinite(seconds):  # Patch D68: never print a number that means nothing
        return "an unknown time"
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def assess(
    plan: Plan,
    cache: ForecastCache | None,
    forecaster: dict[str, Any],
) -> dict[str, Any]:
    """
    The pre-flight document of a plan (`forecast` in the API answer): per block counts and time, totals,
    the level (`ok` / `warn`) and, when the run must be refused, `refuse` = `{"code", "message"}`.
    Patch D79: the plan is checked against two limits. The size limit counts every forecast the plan
    carries (it is one backtest's job file); the compute limit counts only the forecasts still to compute
    and their time.
    """
    blocks = []
    total = cached = 0
    est = 0.0
    # the engine the forecasts of this plan are made by (the pin), else the one the forecaster reports
    engine = (
        forecaster_client.engine_of(plan.pin)
        if plan.pin
        else ("fast" if forecaster.get("engine") == "fast" else "exact")
    )
    workers = int(forecaster.get("batch_workers") or 0) if engine == "fast" else 0
    for pos, block in enumerate(plan.blocks):
        mine = [j for j in plan.jobs if j.block == pos]
        have = sum(1 for j in mine if j.key in plan.cached)
        each, source = seconds_each(block, cache, engine, workers)
        stored = cache.cost(cost_config(block, engine, workers)) if cache is not None else None
        blocks.append(
            {
                **block.to_json(),
                "forecasts": len(mine),
                "cached": have,
                "missing": len(mine) - have,
                "skipped": plan.skipped.get(block.index, 0),
                "seconds_each": round(each, 3),
                "seconds_each_source": source,
                # Patch D68: a stored figure outside the plausible band is not used; say so
                **(
                    {"seconds_measured_ignored": stored}
                    if source == "estimated" and stored is not None
                    else {}
                ),
            }
        )
        total += len(mine)
        cached += have
        est += (len(mine) - have) * each
    missing = total - cached
    doc: dict[str, Any] = {
        "blocks": blocks,
        "forecasts": total,
        "cached": cached,
        "missing": missing,
        "est_seconds": round(est, 1),
        "level": "warn" if (missing > WARN_FORECASTS or est > WARN_SECONDS) else "ok",
        "warn_forecasts": WARN_FORECASTS,
        "warn_seconds": WARN_SECONDS,
        "max_forecasts": MAX_FORECASTS,
        "max_seconds": MAX_SECONDS,
        "max_backtest_forecasts": MAX_BACKTEST_FORECASTS,
        "forecaster": {k: forecaster.get(k) for k in ("reachable", "message")},
        # Patch D61: the engine these forecasts belong to (`fast` / `exact`), its identity (what makes two
        # results comparable) and the batch workers the time estimate counted on
        "engine": engine,
        "engine_id": plan_engine_id(plan),
        "batch_workers": workers,
    }
    doc["timeframes"] = _by_timeframe(plan, blocks)
    refuse = refusal(total, est, plan.blocks, plan.bar_ns, cached)
    if refuse is None and missing > 0 and not forecaster.get("reachable"):
        refuse = {
            "code": "forecaster_unavailable",
            "message": (
                f"this run needs {missing} forecast(s) that are not cached yet and the Kronos "
                f"forecaster is not running ({forecaster.get('message') or 'no answer'}). It starts with "
                "the lab by itself, so it may still be starting: try again in a minute."
            ),
        }
    if refuse is not None:
        doc["refuse"] = refuse
    return doc


def _by_timeframe(plan: Plan, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Patch D44: the counts of an assessment per timeframe the blocks read (the totals are what the limits
    apply to), with where the candles of a block's timeframe came from (`plan.series_info`).
    """
    out: dict[str, dict[str, Any]] = {}
    for block, row in zip(plan.blocks, blocks, strict=True):
        key = block.interval or ""
        if block.feed:  # Patch D45b: counted per (coin, timeframe)
            key = f"{block.instrument_id}|{key}"
        entry = out.setdefault(
            key,
            {
                "interval": block.interval or "",
                **({"instrument_id": block.instrument_id} if block.feed else {}),
                "blocks": 0,
                "forecasts": 0,
                "cached": 0,
                "missing": 0,
                "skipped": 0,
                **(
                    {"candles": plan.series_info[block.bar_type]}
                    if block.bar_type in plan.series_info
                    else {}
                ),
            },
        )
        entry["blocks"] += 1
        for k in ("forecasts", "cached", "missing", "skipped"):
            entry[k] += row[k]
    return list(out.values())


def _every_hint(first: Block | None, factor: float) -> str:
    """
    The advice that stays true for both limits: a larger 'Every N bars' (about `factor` times the present
    one fits), a longer bar interval or a shorter period.
    """
    if first is None or factor <= 0:
        return ""
    wanted = math.ceil(first.every * factor)
    return (
        f" Use a larger 'Every N bars' (now {first.every}; about {wanted} or more would fit), a "
        "longer bar interval, or a shorter period."
    )


def size_refusal(
    forecasts: int,
    blocks: list[Block],
    cached: int | None = None,
) -> dict[str, str] | None:
    """
    Patch D79, the size limit: one backtest carries all its forecasts, stored or not, in its job file for the
    backtester, and that file has a size bound. `cached` None = not known (the early check of a plan).
    """
    if forecasts <= MAX_BACKTEST_FORECASTS:
        return None
    split = "" if cached is None else f" ({cached} stored, {forecasts - cached} still to compute)"
    return {
        "code": CODE_SIZE,
        "message": (
            f"this backtest would carry {forecasts} Kronos forecasts{split}. One backtest can carry at most "
            f"{MAX_BACKTEST_FORECASTS} forecasts, stored or not, because they all go into one file for the "
            "backtester. Stored forecasts do not help with this limit."
            + _every_hint(blocks[0] if blocks else None, forecasts / MAX_BACKTEST_FORECASTS)
        ),
    }


def compute_refusal(
    forecasts: int, est_seconds: float, blocks: list[Block], cached: int = 0
) -> dict[str, str] | None:
    """
    Patch D79, the compute limit: the forecasts still to compute (not the stored ones) and the time they take.
    """
    missing = max(0, forecasts - cached)
    if missing <= MAX_FORECASTS and est_seconds <= MAX_SECONDS:
        return None
    if missing > MAX_FORECASTS:
        which = f"the limit is {MAX_FORECASTS} forecasts still to compute per run"
    else:
        which = f"the limit is {fmt_duration(MAX_SECONDS)} of computing per run"
    return {
        "code": CODE_COMPUTE,
        "message": (
            f"this run needs {forecasts} Kronos forecasts: {cached} are stored and {missing} still have "
            f"to be computed (about {fmt_duration(est_seconds)}); {which}. Run a shorter period first: "
            "its forecasts are stored, so the longer run then needs fewer."
            + _every_hint(
                blocks[0] if blocks and forecasts > 0 else None,
                max(missing / MAX_FORECASTS, est_seconds / MAX_SECONDS),
            )
        ),
    }


def refusal(
    forecasts: int,
    est_seconds: float,
    blocks: list[Block],
    bar_ns: int,
    cached: int = 0,
) -> dict[str, str] | None:
    """
    The hard limits (Patch D79: two of them, see `assess`). `forecasts` is the total the plan carries and
    `cached` how many of them are stored. The size limit is named first when both are over.
    """
    return size_refusal(forecasts, blocks, cached) or compute_refusal(
        forecasts, est_seconds, blocks, cached
    )


def warning_for(doc: dict[str, Any]) -> dict[str, Any] | None:
    """
    The non-blocking pre-flight warning (`kronos_many_forecasts`) of an assessment, or None.
    """
    if doc.get("level") != "warn":
        return None
    return {
        "severity": "warning",
        "code": "kronos_many_forecasts",
        "message": (
            f"this run computes {doc['missing']} Kronos forecast(s) first (about "
            f"{fmt_duration(doc['est_seconds'])}; {doc['cached']} of {doc['forecasts']} are already "
            "cached). The backtest starts when they are done; a larger 'Every N bars' or a longer "
            "interval makes it cheaper."
        ),
    }


# ---- execution ------------------------------------------------------------------------------------
def refresh(plan: Plan, cache: ForecastCache) -> list[Job]:
    """
    Patch D58: the jobs of `plan` that are STILL missing after looking the cache up again. A preparation that
    waited for another one (same coin and period) finds what the other computed and does not compute it again;
    a key that occurs twice in a plan is computed once.
    """
    todo: list[Job] = []
    seen: set[str] = set()
    for job in plan.missing():
        if job.key not in seen:
            seen.add(job.key)
            todo.append(job)
    if todo:
        found = cache.get_many([j.key for j in todo])
        plan.cached.update(found)
        todo = [j for j in todo if j.key not in found]
    return todo


def _window(plan: Plan, job: Job) -> list[Row]:
    block = plan.blocks[job.block]
    return (
        plan.windows.get(job.key) or plan.rows_of(job)[job.idx - block.lookback + 1 : job.idx + 1]
    )


Done = tuple[float, float, float, float, float | None]


def execute(
    plan: Plan,
    client: ForecasterClient,
    cache: ForecastCache,
    progress: Callable[[int, int], None],
    cancelled: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """
    Compute the missing forecasts of `plan` (blocking) and return the job's table. Raises
    `PrepCancelled` when `cancelled()` turns true and `PrepError` when the forecaster fails for good (what
    was computed stays cached: running again continues where it stopped). Patch D61: a forecaster with
    batch workers is asked 16 forecasts per request, two requests in flight; any other one, or one whose
    batch route is not available (the pool gave up), one at a time. The numbers are the same either way
    (the same engine), the keys and cost records too. An answer made by another engine than the plan's pin
    (the forecaster was switched while this waited) is never stored: it ends the preparation.
    """
    todo = refresh(plan, cache)
    stats: dict[str, Any] = {"done": 0, "rejected": 0, "computed": 0, "total": len(todo)}
    stats_jobs: list[Job] = stats.setdefault("jobs", [])  # the jobs the batch route computed
    progress(0, len(todo))
    started = time.monotonic()
    capacity = client.batch_capacity() if todo and hasattr(client, "batch_capacity") else 0
    batch_only = (
        False  # every forecast came from the batch route (the speed is then the batch speed)
    )
    if capacity > 0:
        todo = _execute_batches(
            plan, todo, client, cache, progress, cancelled, sleep, capacity, stats
        )
        batch_only = not todo
    if todo:
        _execute_one_by_one(plan, todo, client, cache, progress, cancelled, sleep, stats)
    if batch_only and len(stats_jobs) >= MIN_COST_SAMPLE:
        _record_batch_cost(plan, cache, time.monotonic() - started, stats_jobs)
    if stats["total"] and stats["rejected"] > max(5, stats["total"] // 20):
        raise PrepError(
            "forecaster_rejected",
            f"the forecaster rejected {stats['rejected']} of {stats['total']} requests (see its log); "
            "the bars may hold invalid prices",
        )
    return table_of(plan, rejected=stats["rejected"], computed=stats["computed"])


def _check_engine(plan: Plan, answer: dict[str, Any]) -> None:
    """
    Patch D61: refuse an answer that another engine than the plan's pin made.
    """
    if not forecaster_client.answer_matches_pin(answer, plan.pin):
        raise PrepError(
            "forecaster_changed",
            "the forecaster switched its engine while the forecasts were prepared; the finished "
            "ones are cached under the old engine, run the backtest again to continue",
            503,
        )


def _record_batch_cost(plan: Plan, cache: ForecastCache, wall: float, jobs: list[Job]) -> None:
    """
    The measured time per forecast of a batch preparation (all blocks together), split over the blocks in
    proportion to the benchmark figure, so `assess` can quote it for any block next time. Recorded under
    the fast engine's batch key (`cost_config`): only the fast engine has a batch route.
    """
    weights = {
        plan.blocks[j.block].config: forecaster_client.estimate_seconds(
            plan.blocks[j.block].lookback,
            plan.blocks[j.block].horizon,
            plan.blocks[j.block].samples,
            "fast",
        )
        for j in jobs
    }
    if not weights or wall <= 0:
        return
    mean_weight = sum(weights[plan.blocks[j.block].config] for j in jobs) / len(jobs)
    each = wall / len(jobs)
    own: dict[str, int] = {}
    for j in jobs:  # Patch D68: each block records its own number of forecasts
        config = plan.blocks[j.block].config
        own[config] = own.get(config, 0) + 1
    for block in {plan.blocks[j.block].config: plan.blocks[j.block] for j in jobs}.values():
        cache.record_cost(
            cost_config(block, "fast", 1),
            each * weights[block.config] / mean_weight,
            own[block.config],
        )


def _store(
    plan: Plan,
    cache: ForecastCache,
    done: list[tuple[Job, Done, float]],
) -> None:
    by_engine: dict[str, list[tuple[str, Done, float]]] = {}
    eid = forecaster_client.engine_id(plan.pin)
    for job, row, served in done:
        by_engine.setdefault(eid, []).append((job.key, row, served))
    for eid, rows in by_engine.items():
        cache.put_many(rows, eid)
    for job, row, _ in done:
        plan.cached[job.key] = row


def _execute_one_by_one(
    plan: Plan,
    todo: list[Job],
    client: ForecasterClient,
    cache: ForecastCache,
    progress: Callable[[int, int], None],
    cancelled: Callable[[], bool],
    sleep: Callable[[float], None],
    stats: dict[str, Any],
) -> None:
    total = stats["total"]
    for job in todo:
        if cancelled():
            raise PrepCancelled
        block = plan.blocks[job.block]
        window = _window(plan, job)
        b_ns = block.bar_ns or plan.bar_ns
        answer = None
        spent = 0.0
        busy = lost = 0
        while answer is None:
            attempt = time.monotonic()
            try:
                answer = client.forecast(
                    window, b_ns // NS, block.horizon, block.samples, block.seed
                )
                spent = time.monotonic() - attempt  # the successful call only: no retry sleeps
            except ForecasterError as exc:
                if exc.kind == "busy" and busy < BUSY_RETRIES:
                    busy += 1
                    sleep(BUSY_WAIT_S)
                elif exc.kind in ("unreachable", "timeout") and lost < LOST_RETRIES:
                    lost += 1
                    sleep(BUSY_WAIT_S)
                elif exc.kind == "rejected":
                    stats["rejected"] += 1
                    break
                else:
                    raise PrepError(
                        "forecaster_unavailable",
                        f"the forecaster stopped answering after {stats['done']} of {total} forecasts "
                        f"({exc.message}); the finished ones are cached, run the backtest again to "
                        "continue",
                        503,
                    ) from None
            if cancelled():
                raise PrepCancelled
        if answer is None:
            stats["done"] += 1
            progress(stats["done"], total)
            continue
        try:
            close, high, low, spread = forecaster_client.summarize(answer, block.horizon)
        except ForecasterError as exc:
            raise PrepError("forecaster_unavailable", exc.message, 503) from None
        base = window[-1][4]
        served = float(answer.get("elapsed_ms") or 0.0)
        # the service's own inference time when it says so (no queue wait behind live requests)
        _check_engine(plan, answer)
        engine = forecaster_client.engine_of(plan.pin)
        cache.record_cost(cost_config(block, engine, 0), served / 1000.0 if served > 0 else spent)
        cache.put(
            job.key,
            (base, close, high, low, spread),
            served,
            forecaster_client.engine_id(plan.pin),
        )
        plan.cached[job.key] = (base, close, high, low, spread)
        stats["computed"] += 1
        stats["done"] += 1
        progress(stats["done"], total)


def _execute_batches(
    plan: Plan,
    todo: list[Job],
    client: ForecasterClient,
    cache: ForecastCache,
    progress: Callable[[int, int], None],
    cancelled: Callable[[], bool],
    sleep: Callable[[float], None],
    size: int,
    stats: dict[str, Any],
) -> list[Job]:
    """
    Patch D58: ask for the forecasts `size` at a time, `BATCH_IN_FLIGHT` requests at once. Returns the jobs
    still to do by the one-by-one way (all of them when the service refuses the batch route).
    """
    total = stats["total"]
    queue = list(reversed(todo))  # pop() takes the next job in order
    tries: dict[str, int] = {}
    lost = 0
    abort = threading.Event()

    def ask(chunk: list[Job]) -> list[Any]:
        items = []
        for job in chunk:
            block = plan.blocks[job.block]
            b_ns = block.bar_ns or plan.bar_ns
            item = (_window(plan, job), b_ns // NS, block.horizon, block.samples, block.seed)
            items.append(item)
        return client.forecast_batch(items, abort)

    def take() -> list[Job]:
        chunk: list[Job] = []
        while queue and len(chunk) < size:
            chunk.append(queue.pop())
        return chunk

    from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

    running: dict[Future[list[Any]], list[Job]] = {}
    fallback: list[Job] = []
    pool = ThreadPoolExecutor(BATCH_IN_FLIGHT, thread_name_prefix="forecast-batch")
    try:
        while queue or running:
            if cancelled():
                raise PrepCancelled
            while queue and len(running) < BATCH_IN_FLIGHT and not fallback:
                chunk = take()
                running[pool.submit(ask, chunk)] = chunk
            finished, _ = wait(running, timeout=0.5, return_when=FIRST_COMPLETED)
            for fut in finished:
                chunk = running.pop(fut)
                try:
                    answers = fut.result()
                except ForecasterError as exc:
                    if exc.status in (404, 405, 409):  # no batch route now: one by one from here on
                        client.batch_failed()
                        fallback.extend(chunk)
                        queue_rest = list(reversed(queue))
                        queue.clear()
                        fallback.extend(queue_rest)
                        continue
                    if (
                        exc.kind == "busy"
                        and max(tries.get(j.key, 0) for j in chunk) < BUSY_RETRIES
                    ):
                        for j in chunk:
                            tries[j.key] = tries.get(j.key, 0) + 1
                        queue.extend(reversed(chunk))
                        sleep(BUSY_WAIT_S)
                        continue
                    if exc.kind in ("unreachable", "timeout") and lost < LOST_RETRIES:
                        lost += 1
                        queue.extend(reversed(chunk))
                        sleep(BUSY_WAIT_S)
                        continue
                    raise PrepError(
                        "forecaster_unavailable",
                        f"the forecaster stopped answering after {stats['done']} of {total} forecasts "
                        f"({exc.message}); the finished ones are cached, run the backtest again to "
                        "continue",
                        503,
                    ) from None
                stored: list[tuple[Job, Done, float]] = []
                retry: list[Job] = []
                for job, answer in zip(chunk, answers, strict=True):
                    block = plan.blocks[job.block]
                    if isinstance(answer, ForecasterError):
                        if answer.kind == "rejected":
                            stats["rejected"] += 1
                            stats["done"] += 1
                        elif tries.get(job.key, 0) < BUSY_RETRIES:
                            tries[job.key] = tries.get(job.key, 0) + 1
                            retry.append(job)
                        else:
                            raise PrepError(
                                "forecaster_unavailable",
                                f"the forecaster could not finish a forecast ({answer.message}); the "
                                "finished ones are cached, run the backtest again to continue",
                                503,
                            )
                        continue
                    _check_engine(plan, answer)
                    try:
                        close, high, low, spread = forecaster_client.summarize(
                            answer, block.horizon
                        )
                    except ForecasterError as exc:
                        raise PrepError("forecaster_unavailable", exc.message, 503) from None
                    base = _window(plan, job)[-1][4]
                    stored.append(
                        (
                            job,
                            (base, close, high, low, spread),
                            float(answer.get("elapsed_ms") or 0.0),
                        )
                    )
                _store(plan, cache, stored)
                stats["jobs"].extend(job for job, _row, _ms in stored)
                stats["computed"] += len(stored)
                stats["done"] += len(stored)
                if retry:
                    queue.extend(reversed(retry))
                    sleep(BUSY_WAIT_S)
                progress(stats["done"], total)
    except BaseException:
        abort.set()  # closes the requests still waiting: the service stops their work
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return fallback


def table_of(plan: Plan, *, rejected: int = 0, computed: int = 0) -> dict[str, Any]:
    """
    The `forecasts` table of the job from a plan whose forecasts are all in `plan.cached`.
    """
    nodes: dict[str, list[list[Any]]] = {}
    for pos, block in enumerate(plan.blocks):
        rows = []
        for job in plan.jobs:
            if job.block != pos or job.key not in plan.cached:
                continue
            base, close, high, low, spread = plan.cached[job.key]
            rows.append([job.open_ns, base, close, high, low, spread])
        rows.sort(key=lambda r: r[0])
        nodes[str(block.index)] = rows
    return {
        "version": kronos_table.VERSION,
        "every": {str(b.index): b.every for b in plan.blocks},
        "nodes": nodes,
        "meta": {
            "bar_type": plan.bar_type,
            **(
                {"series": {str(b.index): b.bar_type or plan.bar_type for b in plan.blocks}}
                if any(b.bar_type for b in plan.blocks)
                else {}
            ),
            "forecasts": sum(len(v) for v in nodes.values()),
            "computed": computed,
            "rejected": rejected,
            "skipped": sum(plan.skipped.values()),
            "model": f"{plan.pin.get('model')}@{str(plan.pin.get('revision'))[:12]}",
            "code_version": plan.pin.get("code_version"),
        },
    }
