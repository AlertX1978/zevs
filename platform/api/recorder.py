"""
Live bar recorder: consumes the node's message bus Redis streams `data.bars.*` and appends the
completed bars to the Parquet catalog in batches.

Data path: Bybit kline WebSocket (completed candles only, `confirm=true`) -> node DataTester
(`subscribe_bars`) -> internal message bus -> external stream
`trader-<TRADER_ID>:stream:data.bars.<bar_type>` (JSON) -> this process -> catalog.

Every start re-reads each (bounded, ~30 min) stream from the beginning; `merge_bars` is idempotent,
so duplicates are skipped and a restart can never double-write or lose recent bars. Gaps longer than
the stream window (recorder down for > 30 min) can be healed with the downloader (merge-safe).
Bars are stored with `ts_init = ts_event` (close time) like the downloader does.

Second candles (Patch 1.1a): besides the completed `...-LAST-EXTERNAL` bars the node publishes
`<ID>-<n>-SECOND-LAST-INTERNAL` bars (built inside the node from the trade ticks). Only n in
5/10/15/30 that are ENABLED for the instrument in `settings.json` (`market_data`, read-only mount)
are stored; the live 1-second bars and everything else are dropped and counted. Once a day (and at
start) second-candle data older than `market_data.retention_days` is deleted from the catalog; the
retention never touches any other bar type.

Patch D71 (crash-safe candle store): at start the catalog is checked and an interrupted rewrite is
finished or undone (`catalog_ops.self_repair`); a flush that fails on the catalog runs the repair for
that series once and tries again; the status carries the files moved to quarantine, the series that
cannot be stored and the recoveries applied, so the Data page can say so.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import catalog_ops, downloader, runtime_settings
from .config import ConfigError

LOG = logging.getLogger("recorder")
SCAN_EVERY_SECS = 30
STATUS_EVERY_SECS = 10
STATUS_TTL_SECS = 60
MAX_BUFFER_PER_TYPE = 20_000
RETENTION_EVERY_SECS = 24 * 3600
RETENTION_RETRY_SECS = 3600
NS_PER_SEC = 1_000_000_000
# `<instrument>-<n>-SECOND-LAST-INTERNAL`: the only INTERNAL bars the recorder understands
SECOND_BAR_RE = re.compile(r"^(?P<instrument>.+)-(?P<step>\d+)-SECOND-LAST-INTERNAL$")


class RecorderConfig:
    """
    Environment settings of the recorder (no secrets besides the Redis password).
    """

    def __init__(self, env: dict[str, str] | None = None) -> None:
        env = dict(os.environ if env is None else env)
        self.redis_host = env.get("REDIS_HOST") or "redis"
        self.redis_port = int(env.get("REDIS_PORT") or 6379)
        self.redis_password = (env.get("REDIS_PASSWORD") or "").strip() or None
        self.trader_id = env.get("TRADER_ID") or "TRADER-001"
        self.catalog_dir = Path(env.get("CATALOG_DIR") or "/catalog")
        # read-only mount of the platform settings (second-candle intervals, retention)
        self.deploy_dir = Path(env.get("DEPLOY_DIR") or "/deployments")
        self.flush_secs = float(env.get("RECORDER_FLUSH_SECS") or 30)
        self.flush_bars = int(env.get("RECORDER_FLUSH_BARS") or 100)
        if self.flush_secs <= 0 or self.flush_bars <= 0:
            raise ConfigError("RECORDER_FLUSH_SECS and RECORDER_FLUSH_BARS must be positive")

    @property
    def stream_prefix(self) -> str:
        return f"trader-{self.trader_id}:stream:data.bars."

    @property
    def status_key(self) -> str:
        return f"trader-{self.trader_id}:platform:recorder_status"


def parse_entry(fields: dict[str, str]) -> Any | None:
    """
    Convert one stream entry into a Nautilus `Bar`, or None if it is not a usable bar.

    The node's JSON `Bar` payload carries string prices/sizes and integer nanosecond timestamps.
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    try:
        payload = json.loads(fields.get("payload", ""))
        bar_type = BarType.from_str(payload["bar_type"])
        ts = int(payload["ts_event"])
        return Bar(
            bar_type,
            Price.from_str(str(payload["open"])),
            Price.from_str(str(payload["high"])),
            Price.from_str(str(payload["low"])),
            Price.from_str(str(payload["close"])),
            Quantity.from_str(str(payload["volume"])),
            ts,
            ts,
        )
    except (KeyError, ValueError, TypeError):
        return None


class Recorder:
    """
    Buffers bars per bar type and flushes them to the catalog.
    """

    def __init__(self, cfg: RecorderConfig, redis: Any) -> None:
        self.cfg = cfg
        self.redis = redis
        self.buffers: dict[str, list[Any]] = {}
        self.cursors: dict[str, str] = {}
        self.instruments: dict[str, Any] = {}
        self.written_total = 0
        self.written_by_type: dict[str, int] = {}
        self.last_bar_ts: dict[str, int] = {}
        self.last_flush = 0.0
        self.last_error: str | None = None
        # Patch D71: series whose flush fails on the catalog (cleared by the next good flush)
        self.failing: dict[str, dict[str, Any]] = {}
        self.dropped = 0
        self.dropped_by_reason: dict[str, int] = {}
        # `market_data` section of settings.json (None = defaults: all four intervals, 7 days)
        self.market_data: dict[str, Any] | None = None
        self.market_data_error: str | None = None
        # True once settings.json was read successfully (an absent file counts: the approved
        # defaults). Retention never deletes before that, so an unreadable file cannot fall back
        # to the 7-day default and delete data the user chose to keep.
        self._settings_ok = False
        self.retention: dict[str, Any] = {
            "retention_days": runtime_settings.DEFAULT_RETENTION_DAYS,
            "last_run": None,
            "last_deleted_rows": 0,
            "deleted_rows_total": 0,
            "series_trimmed_total": 0,
            "last_error": None,
        }
        self._next_retention = 0.0
        self._stop = False

    # ---- settings (second candles) -----------------------------------------------------------
    def load_market_data(self) -> None:
        """
        Re-read the `market_data` section of `settings.json`. A missing file or section means the
        defaults; an unreadable file keeps the last good value (and reports the problem).
        Never raises: any failure (bad encoding, deep nesting, I/O) must not stop the recorder.
        """
        try:
            loaded = runtime_settings.read_settings(self.cfg.deploy_dir)
        except Exception as exc:
            self.market_data_error = f"{type(exc).__name__}: {exc}"[:200]
            return
        self.market_data_error = None
        self._settings_ok = True
        self.market_data = (loaded[0].get("market_data") if loaded else None) or None

    def second_enabled(self, instrument_id: str, interval: str) -> bool:
        """
        Whether stored second candles of `interval` are enabled for the instrument.
        """
        return interval in runtime_settings.second_intervals_for(self.market_data, instrument_id)

    def classify(self, key: str, suffix: str, bar: Any) -> str | None:
        """
        None when the bar may be stored, else the reason it is dropped. Accepted: completed
        EXTERNAL bars (as before) and enabled 5/10/15/30-second INTERNAL candles; always bound to
        the stream they arrived on and never from the future.
        """
        if key != suffix:
            return "stream_mismatch"
        if int(bar.ts_event) > time.time_ns() + 300 * NS_PER_SEC:
            return "future_timestamp"
        if key.endswith("-LAST-EXTERNAL"):
            return None
        match = SECOND_BAR_RE.fullmatch(key)
        if match is None:
            return "unsupported_bar_type"
        step = int(match["step"])
        if step == 1:
            return "one_second_live_only"  # live readings are never stored
        interval = f"{step}-SECOND"
        if interval not in runtime_settings.SECOND_INTERVALS:
            return "unsupported_bar_type"
        if not self.second_enabled(match["instrument"], interval):
            return "interval_disabled"
        return None

    # ---- stream consumption ----------------------------------------------------------------
    def discover(self) -> None:
        for key in self.redis.scan_iter(match=self.cfg.stream_prefix + "*", count=200):
            self.cursors.setdefault(key, "0")

    def poll(self, block_ms: int = 5000) -> int:
        """
        Read new entries from every known stream; returns the number of bars buffered.
        """
        if not self.cursors:
            time.sleep(min(block_ms / 1000, 2.0))
            return 0
        reply = self.redis.xread(dict(self.cursors), count=500, block=block_ms)
        added = 0
        for stream, entries in reply or []:
            for entry_id, fields in entries:
                self.cursors[stream] = entry_id
                bar = parse_entry(fields)
                if bar is None:
                    continue
                key = str(bar.bar_type)
                # Only bars that belong to the stream they arrived on, completed EXTERNAL bars or
                # enabled second candles, and nothing from the future: anything else is dropped
                # (defence against forged entries; 1-second readings are live only).
                suffix = stream.removeprefix(self.cfg.stream_prefix)
                reason = self.classify(key, suffix, bar)
                if reason is not None:
                    self.dropped += 1
                    self.dropped_by_reason[reason] = self.dropped_by_reason.get(reason, 0) + 1
                    continue
                buf = self.buffers.setdefault(key, [])
                if len(buf) < MAX_BUFFER_PER_TYPE:
                    buf.append(bar)
                    added += 1
        return added

    # ---- catalog writes --------------------------------------------------------------------
    def _instrument(self, bar_type: str) -> Any:
        instrument_id = catalog_ops.parse_bar_type(bar_type)["instrument_id"]
        cached = self.instruments.get(instrument_id)
        if cached is not None:
            return cached
        symbol_product = instrument_id.removesuffix(".BYBIT")
        symbol, _, product = symbol_product.rpartition("-")
        instrument = asyncio.run(downloader.fetch_instrument(product, symbol))
        self.instruments[instrument_id] = instrument
        return instrument

    def _write(self, bar_type: str, instrument: Any, bars: list[Any]) -> dict[str, Any] | None:
        """
        Store one series' buffer. When the catalog refuses it, repair that series once (damaged files
        go to quarantine, an interrupted rewrite is finished) and try again. None when it still
        fails: the buffer stays and the series is listed in the status.
        """
        catalog_dir = self.cfg.catalog_dir
        try:
            result = downloader.write_symbol(catalog_dir, instrument, bar_type, bars)
        except Exception as first:
            LOG.error("flush failed for %s: %s", bar_type, first)
            if isinstance(first, TimeoutError):
                # another writer holds the catalog lock (a long download): that is not damage, and a
                # repair would only wait for the same lock; the buffer stays for the next flush
                self.last_error = f"{bar_type}: {type(first).__name__}: {first}"[:300]
                return None
            try:
                if isinstance(first, catalog_ops.DiskFull):
                    raise  # no damage: a repair would read every file under the lock, again and again
                catalog_ops.repair_series(catalog_dir, bar_type)
                result = downloader.write_symbol(catalog_dir, instrument, bar_type, bars)
            except Exception as exc:  # keep the buffer and retry on the next flush
                message = f"{type(exc).__name__}: {exc}"[:300]
                if isinstance(exc, catalog_ops.DiskFull):
                    message = str(exc)
                self.last_error = f"{bar_type}: {message}"
                LOG.error("flush failed again for %s after the repair: %s", bar_type, exc)
                entry = self.failing.setdefault(bar_type, {"since": time.time()})
                entry.update(error=message, last=time.time())
                return None
            LOG.warning("flush of %s worked after the repair", bar_type)
        self.failing.pop(bar_type, None)
        return result

    def self_repair(self) -> None:
        """
        Check the catalog and finish or undo an interrupted rewrite (at start). Never raises.
        """
        try:
            restored = catalog_ops.self_repair(self.cfg.catalog_dir)
            if restored:
                LOG.warning("start-up repair put back %d bar(s)", restored)
        except Exception as exc:
            LOG.error("start-up repair of the catalog failed: %s", exc)

    def flush(self, force: bool = False) -> int:
        """
        Write buffered bars; returns how many new bars reached the catalog.
        """
        total_buffered = sum(len(b) for b in self.buffers.values())
        due = time.time() - self.last_flush >= self.cfg.flush_secs
        if not total_buffered or not (force or due or total_buffered >= self.cfg.flush_bars):
            return 0
        added_total = 0
        for bar_type, bars in list(self.buffers.items()):
            if not bars:
                continue
            try:
                instrument = self._instrument(bar_type)
            except Exception as exc:  # keep the buffer and retry on the next flush
                self.last_error = f"{bar_type}: {type(exc).__name__}: {exc}"[:300]
                LOG.error("flush failed for %s: %s", bar_type, exc)
                continue
            result = self._write(bar_type, instrument, bars)
            if result is None:
                continue
            added = int(result["bars_added"])
            added_total += added
            self.written_by_type[bar_type] = self.written_by_type.get(bar_type, 0) + added
            self.last_bar_ts[bar_type] = max(int(b.ts_event) for b in bars)
            self.buffers[bar_type] = []
            if added:
                LOG.info("recorded %d new %s bar(s)", added, bar_type)
        self.written_total += added_total
        self.last_flush = time.time()
        return added_total

    # ---- retention ---------------------------------------------------------------------------
    def run_retention(self, now_ns: int | None = None) -> dict[str, Any]:
        """
        Delete second-candle data older than the retention period (see `apply_retention`) and
        record the outcome in the status. Never raises: a failure is retried in an hour.
        """
        if not self._settings_ok:
            reason = self.market_data_error or "settings not read yet"
            self.retention["last_error"] = f"skipped: settings.json unreadable ({reason})"[:300]
            LOG.warning("retention %s", self.retention["last_error"])
            self._next_retention = time.time() + RETENTION_RETRY_SECS
            return {"deleted_rows": 0, "series_trimmed": 0, "skipped": True}
        days = runtime_settings.retention_days_for(self.market_data)
        self.retention["retention_days"] = days
        try:
            result = apply_retention(self.cfg.catalog_dir, days, now_ns)
        except Exception as exc:  # lock timeout, I/O error: try again later
            self.retention["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
            LOG.error("retention run failed: %s", exc)
            self._next_retention = time.time() + RETENTION_RETRY_SECS
            return {"deleted_rows": 0, "series_trimmed": 0, "error": self.retention["last_error"]}
        self.retention.update(
            last_run=time.time(),
            last_deleted_rows=result["deleted_rows"],
            last_error=None,
        )
        self.retention["deleted_rows_total"] += result["deleted_rows"]
        self.retention["series_trimmed_total"] += result["series_trimmed"]
        self._next_retention = time.time() + RETENTION_EVERY_SECS
        LOG.info(
            "retention (%d days): deleted %d second-candle row(s) from %d series",
            days,
            result["deleted_rows"],
            result["series_trimmed"],
        )
        return result

    # ---- status ----------------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        def iso(ns: int) -> str:
            return datetime.fromtimestamp(ns / 1e9, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            notice = catalog_ops.repair_notice(self.cfg.catalog_dir)
        except Exception as exc:  # the status must always be publishable
            LOG.warning("repair notice failed: %s", exc)
            notice = {"quarantined": [], "recovered": [], "recovery_failed": []}
        return {
            "ts": time.time(),
            "bars_written_total": self.written_total,
            "last_flush": self.last_flush or None,
            "last_error": self.last_error,
            "dropped_entries": self.dropped,
            "dropped_by_reason": dict(sorted(self.dropped_by_reason.items())),
            # Patch D71: what the owner is told about the candle files
            "quarantined": notice["quarantined"],
            "flush_failing": [
                {
                    "series": bt,
                    "error": info["error"],
                    "since": iso(int(info["since"] * 1e9)),
                    "last": iso(int(info["last"] * 1e9)),
                }
                for bt, info in sorted(self.failing.items())
            ],
            "recovered": notice["recovered"],
            "recovery_failed": notice["recovery_failed"],
            "second_candles": {
                "market_data_error": self.market_data_error,
                "retention": {**self.retention, "next_run": self._next_retention or None},
            },
            "streams": sorted(k.removeprefix(self.cfg.stream_prefix) for k in self.cursors),
            "bar_types": {
                bt: {
                    "written": self.written_by_type.get(bt, 0),
                    "buffered": len(self.buffers.get(bt, [])),
                    "last_bar": iso(self.last_bar_ts[bt]) if bt in self.last_bar_ts else None,
                }
                for bt in sorted({*self.written_by_type, *self.buffers})
            },
        }

    def publish_status(self) -> None:
        try:
            self.redis.set(self.cfg.status_key, json.dumps(self.status()), ex=STATUS_TTL_SECS)
        except Exception as exc:
            LOG.warning("status publish failed: %s", exc)

    def request_stop(self, *_: Any) -> None:
        self._stop = True

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        last_scan = last_status = 0.0
        LOG.info("recorder started: %s* -> %s", self.cfg.stream_prefix, self.cfg.catalog_dir)
        self.load_market_data()
        self.self_repair()
        self.run_retention()  # at start, then once a day
        while not self._stop:
            now = time.time()
            if now - last_scan >= SCAN_EVERY_SECS or not self.cursors:
                try:
                    self.discover()
                except Exception as exc:
                    LOG.warning("stream discovery failed: %s", exc)
                self.load_market_data()
                last_scan = now
            if now >= self._next_retention:
                self.run_retention()
            try:
                self.poll(block_ms=2000)
            except Exception as exc:
                LOG.warning("stream read failed: %s", exc)
                time.sleep(2)
            self.flush()
            if now - last_status >= STATUS_EVERY_SECS:
                self.publish_status()
                last_status = now
        self.flush(force=True)
        LOG.info("recorder stopped")
        return 0


def is_second_bar_type(bar_type: str) -> bool:
    """
    True only for second-candle bar types (`...-<n>-SECOND-LAST-INTERNAL`): the only series the
    retention may ever delete from.
    """
    return SECOND_BAR_RE.fullmatch(bar_type) is not None


def apply_retention(
    catalog_path: Path | str,
    retention_days: int,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """
    Delete second-candle bars older than `retention_days` from the catalog, under the catalog write
    lock. Only bar types matching `is_second_bar_type` are looked at: minute/hour/day series and
    instrument definitions are never touched. Returns ``{"deleted_rows", "series_trimmed",
    "cutoff_ns"}``.
    """
    from nautilus_trader.model import NautilusDataType

    if retention_days < 1:
        raise ValueError("retention_days must be at least 1")
    now = time.time_ns() if now_ns is None else now_ns
    cutoff = now - retention_days * 86_400 * NS_PER_SEC
    deleted_rows = trimmed = 0
    no_room: Exception | None = None
    path = Path(catalog_path)
    if not path.exists():
        return {"deleted_rows": 0, "series_trimmed": 0, "cutoff_ns": cutoff}
    with catalog_ops.write_lock(path):
        catalog = catalog_ops.open_catalog(path)
        catalog_ops.restore_recoveries(path, catalog)
        for identifier in sorted(catalog.list_instruments(NautilusDataType.Bar)):
            if not is_second_bar_type(identifier):
                continue
            intervals = catalog.get_intervals(NautilusDataType.Bar, identifier)
            if not intervals or intervals[0][0] >= cutoff:
                continue
            if catalog_ops.recovery_pending(path, identifier):
                LOG.warning(
                    "retention skips %s: a recovery copy of it could not be applied", identifier
                )
                continue
            first = intervals[0][0]
            old = catalog.query(
                NautilusDataType.Bar, identifiers=[identifier], start=first, end=cutoff
            )
            rows = [b for b in old if int(b.ts_event) < cutoff]
            if not rows:
                continue
            # delete [first, cutoff): a bar exactly at the cutoff is kept (Patch D71: with a recovery
            # copy of the series and the new files forced to disk)
            try:
                catalog_ops.trim_series(path, catalog, identifier, first, cutoff - 1, len(rows))
            except catalog_ops.DiskFull as exc:
                # the other series go on: one that is old as a whole needs no room and gives some back
                LOG.warning("retention could not trim %s: %s", identifier, exc)
                no_room = no_room or exc
                continue
            deleted_rows += len(rows)
            trimmed += 1
    if no_room:
        raise no_room
    return {"deleted_rows": deleted_rows, "series_trimmed": trimmed, "cutoff_ns": cutoff}


def healthcheck() -> int:
    """
    Container health: the status key must have been refreshed recently.
    """
    import redis as redis_lib

    cfg = RecorderConfig()
    client = redis_lib.Redis(
        host=cfg.redis_host,
        port=cfg.redis_port,
        password=cfg.redis_password,
        socket_timeout=3,
        decode_responses=True,
    )
    raw = client.get(cfg.status_key)
    if not raw:
        return 1
    return 0 if time.time() - float(json.loads(raw)["ts"]) < 45 else 1


def main() -> int:
    import redis as redis_lib

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )
    cfg = RecorderConfig()
    client = redis_lib.Redis(
        host=cfg.redis_host,
        port=cfg.redis_port,
        password=cfg.redis_password,
        socket_timeout=15,
        decode_responses=True,
    )
    return Recorder(cfg, client).run()


if __name__ == "__main__":
    sys.exit(healthcheck() if "--health" in sys.argv else main())
