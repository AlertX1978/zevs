"""
Backtest jobs: validation, submission to the sandbox worker through the shared jobs volume, status
and result retrieval.

The API never runs strategy code. It writes `<jobs>/inbox/<id>.json` (atomic rename); the
network-less `backtester` container claims it and writes `<jobs>/results/<id>.json`.
Finished results are copied into `<data>/backtests/<id>.json` so they outlive the worker's
retention window.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from . import catalog_ops
from .compiler.registry import INSTRUMENT_ID_RE, STRATEGY_INTERVALS, bar_type_for
from .db import Database, new_id
from .instruments_sync import market_max_qty
from .manifest import INPUT_NAME_RE, MAX_INPUTS
from .safefs import UnsafeFile, create_marker_nofollow, read_json_nofollow

TERMINAL_STATES = ("completed", "failed", "timeout", "cancelled")
KNOWN_STATES = (*TERMINAL_STATES, "queued", "running")
MAX_CODE_BYTES = 200_000
# the sandbox worker reads a job file of at most 2 MiB (worker.MAX_JOB_BYTES); leave room for the code
MAX_JOB_BYTES = 1_900_000
# Patch D58: how far ahead a released Kronos job's inbox file is dated (see `BacktestService.release`)
KRONOS_QUEUE_DELAY_S = 300.0
CODE_ORIGINS = ("compiled", "custom")
# Patch D64: the longest period a Realistic backtest holds (the mark price adds 4 prices a minute to the engine).
# The sandbox has the same figure (`platform_worker/realistic.py: MAX_PERIOD_DAYS`); a test of each side keeps them equal.
REALISTIC_MAX_DAYS = 270
BACKTEST_MODES = ("fast", "realistic")
# the heartbeat of the backtester (`jobs/status/_worker.json`) must be this fresh, and list the feature, for a
# Realistic job to be accepted (an older backtester would run it as a fast one without saying so)
WORKER_BEAT_MAX_AGE_S = 120.0
# Patch D66: what a realistic request can switch, and the features of the backtester that do it
LIMIT_FILL_MODES = ("through", "touch")
FEATURE_FUNDING = "funding"
FEATURE_LIMIT = "limit_through"
FEATURE_STOP_ENTRY = "stop_entry_slippage"
OUTDATED_RESULT_MESSAGE = (
    "This job was asked for Realistic mode but the backtester ran it as Fast (the backtester is older than the "
    "API). Its numbers are Fast numbers; run it again after the backtester is updated."
)


def worker_features(jobs_dir: Path) -> tuple[bool, list[str]]:
    """
    `(alive, features)` from the backtester's heartbeat: alive when it is recent, and the features it lists.
    """
    try:
        beat = read_json_nofollow(jobs_dir / "status" / "_worker.json", 4096)
        age = time.time() - float(beat["ts"])
        listed = beat.get("features")
    except (OSError, ValueError, KeyError, TypeError):
        return False, []
    features = [f for f in listed if isinstance(f, str)] if isinstance(listed, list) else []
    return age < WORKER_BEAT_MAX_AGE_S, features


def ran_mode_of(result: dict[str, Any]) -> str:
    """
    The mode a result document says it was RUN in: realistic only with `meta.mode` and the `meta.realistic` block.
    """
    meta = result.get("meta")
    if (
        isinstance(meta, dict)
        and meta.get("mode") == "realistic"
        and isinstance(meta.get("realistic"), dict)
    ):
        return "realistic"
    return "fast"


def not_applied_warning(params: dict[str, Any], result: dict[str, Any]) -> dict[str, str] | None:
    """
    Patch D66: a Realistic job asked for funding, resting limit orders that fill only through the price, or priced
    stop entries, and its result does not show them as applied (the backtester that ran it is older than the API).
    Never claims the feature: the result says what it applied (`meta.realistic.applied`); this names what is missing.
    """
    req = params.get("requested")
    meta = result.get("meta")
    real = meta.get("realistic") if isinstance(meta, dict) else None
    if params.get("mode") != "realistic" or not isinstance(req, dict) or not isinstance(real, dict):
        return None
    applied = real.get("applied") if isinstance(real.get("applied"), list) else []
    rests = req.get("rest_entries")
    missing: list[str] = []
    if req.get("funding") and FEATURE_FUNDING not in applied and "funding" not in real:
        missing.append(
            "funding payments"
        )  # (a backtester that has funding says why itself when it cannot)
    if (
        req.get("limit_fill") == "through"
        and FEATURE_LIMIT not in applied
        and (rests is None or "limit_entry" in rests)
    ):
        missing.append("limit orders that fill only when the price trades through them")
    if FEATURE_STOP_ENTRY not in applied and (rests is None or "stop_entry" in rests):
        missing.append("slippage on stop (breakout) entries")
    if not missing:
        return None
    return {
        "severity": "warning",
        "code": "backtester_older",
        "message": (
            "The backtester that ran this job is older than the lab and did NOT apply: "
            + "; ".join(missing)
            + ". The numbers are those of the earlier Realistic mode for these parts. Update the backtester "
            "and run it again."
        ),
    }


class FillParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prob_slippage: float = Field(default=0.0, ge=0.0, le=1.0)
    prob_fill_on_limit: float = Field(default=1.0, ge=0.0, le=1.0)
    random_seed: int = Field(default=42, ge=0, le=2**31 - 1)


class SlippageParams(BaseModel):
    """
    Patch D64: how far, in basis points (1 bp = 0.01 %), a Realistic backtest fills a market order against the order:
    `candle_close` for an order sent at a candle close (entries, signal exits), `stop` for a stop loss, trailing or
    break-even exit, `target` for a take profit. Never in the order's favour (no negative value).
    """

    model_config = ConfigDict(extra="forbid")
    # strict: a number is a number ("5" and true are refused)
    candle_close: float = Field(default=1.0, ge=0.0, le=100.0, strict=True)
    stop: float = Field(default=5.0, ge=0.0, le=100.0, strict=True)
    target: float = Field(default=0.0, ge=0.0, le=100.0, strict=True)


class BacktestOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_order_notional: float | None = Field(default=None, gt=0, le=1e12)
    max_position_qty: float | None = Field(default=None, gt=0, le=1e9)


class TraceOptions(BaseModel):
    """
    Patch 2.9: what the backtest records about the blocks. Block snapshots (the value of every block
    on the bar of each order and on `snapshot_bars` bars before it) are always recorded for graph
    strategies; `full` also records every block on every bar (capped, see worker/trace.py).
    """

    model_config = ConfigDict(extra="forbid")
    snapshot_bars: int = Field(default=5, ge=0, le=50)
    full: bool = False


TRACE_CAP_ROWS = 200_000


def check_inputs_shape(value: dict[str, Any]) -> dict[str, Any]:
    """
    Shape of the `inputs` object of a request (names / count); values are checked against the
    strategy's declared input parameters by `variables.check_input_values`.
    """
    if len(value) > MAX_INPUTS:
        raise ValueError(f"at most {MAX_INPUTS} inputs")
    for name in value:
        if not INPUT_NAME_RE.fullmatch(name):
            raise ValueError("input names are letters, digits and _ (max 32)")
    return value


class BacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["strategy", "custom"] = "strategy"
    strategy_id: str | None = None
    version: int | None = Field(default=None, ge=1)
    code: str | None = None
    name: str | None = Field(default=None, max_length=120)
    instrument_id: str | None = None
    interval: str | None = None
    start: str
    end: str
    starting_balance: float = Field(default=10_000.0, ge=10.0, le=1e9)
    leverage: float = Field(default=1.0, ge=1.0, le=100.0)
    maker_fee: float = Field(default=0.0002, ge=0.0, le=0.01)
    taker_fee: float = Field(default=0.00055, ge=0.0, le=0.01)
    fill_model: FillParams = Field(default_factory=FillParams)
    # Patch D64: "fast" (default; level exits on candle high / low, as always) or "realistic" (the mark price and
    # slippage). `slippage_bps` only counts in realistic mode (it is not stored for a fast one).
    mode: Literal["fast", "realistic"] = "fast"
    slippage_bps: SlippageParams | None = None
    # Patch D66, realistic only (ignored and not stored for a fast job): funding payments (default on) and how a
    # resting limit order fills (default `through`: only when the price trades through it)
    funding: StrictBool | None = None
    limit_fill: Literal["through", "touch"] | None = None
    options: BacktestOptions = Field(default_factory=BacktestOptions)
    trace: TraceOptions = Field(default_factory=TraceOptions)  # Patch 2.9
    # Patch 2.1: values of the strategy's input parameters (name -> number); omitted ones use the
    # defaults of their Variable blocks
    inputs: dict[str, Any] = Field(default_factory=dict)
    timeout_secs: int = Field(default=900, ge=10, le=3600)

    @field_validator("inputs")
    @classmethod
    def _inputs_shape(cls, value: dict[str, Any]) -> dict[str, Any]:
        return check_inputs_shape(value)


class BacktestError(Exception):
    """
    A user-facing request problem (maps to HTTP 4xx).
    """

    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


def validate_market(instrument_id: str | None, interval: str | None) -> tuple[str, str]:
    """
    Validate instrument/interval strings and return them.
    """
    if not instrument_id or not INSTRUMENT_ID_RE.fullmatch(instrument_id):
        raise BacktestError(422, "instrument_id must look like BTCUSDT-LINEAR.BYBIT")
    if interval not in STRATEGY_INTERVALS:
        raise BacktestError(422, f"interval must be one of {', '.join(STRATEGY_INTERVALS)}")
    return instrument_id, interval


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, separators=(",", ":"))
    if (
        len(text) > 1024**2
        and shutil.disk_usage(path.parent).free < len(text) + catalog_ops.FREE_SPACE_EXTRA
    ):
        raise catalog_ops.DiskFull(catalog_ops.DISK_FULL)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def valid_trace(doc: Any) -> bool:
    """
    Shape check of a block trace read from the jobs volume (untrusted input).
    """
    if not isinstance(doc, dict) or doc.get("version") != 1:
        return False
    cols, snaps = doc.get("columns"), doc.get("snapshots")
    if not isinstance(cols, list) or not all(isinstance(c, str) for c in cols):
        return False
    if not isinstance(snaps, list) or not all(isinstance(x, dict) for x in snaps):
        return False
    return isinstance(doc.get("links", []), list)


class BacktestService:
    """
    Submit and track backtest jobs.
    """

    def __init__(self, db: Database, jobs_dir: Path, data_dir: Path) -> None:
        self.db = db
        self.jobs = jobs_dir
        self.store = data_dir / "backtests"
        # Patch 5.3: jobs whose Kronos forecasts are being computed; the sandbox gets the job (its inbox
        # file) only when they are done. `prep_cancel(job_id)` stops that work (set by ForecastService).
        self._pending: dict[str, dict[str, Any]] = {}
        self.prep_cancel: Callable[[str], bool] | None = None
        db.execute(
            "UPDATE backtests SET state='failed', phase='finished', progress=1, error=?, "
            "finished_at=? WHERE state='queued' AND phase='forecasting'",
            (
                "interrupted by an API restart while the Kronos forecasts were computed; run it "
                "again (the finished forecasts are cached)",
                time.time(),
            ),
        )
        # Patch D64: the phase that downloads the mark price / missing candles before the job is handed over
        self.download_cancel: Callable[[str], bool] | None = None
        db.execute(
            "UPDATE backtests SET state='failed', phase='finished', progress=1, error=?, "
            "finished_at=? WHERE state='queued' AND phase='downloading_data'",
            (
                "interrupted by an API restart while the missing data was downloaded; run it again "
                "(what was downloaded is kept)",
                time.time(),
            ),
        )
        for name in ("inbox", "status", "results", "cancel"):
            (jobs_dir / name).mkdir(parents=True, exist_ok=True)
        self.store.mkdir(parents=True, exist_ok=True)

    def submit(
        self,
        req: BacktestRequest,
        *,
        code: str,
        code_sha256: str,
        instrument_id: str,
        interval: str,
        origin: str,
        name: str,
        strategy_id: str | None,
        strategy_version: int | None,
        inputs: dict[str, float] | None = None,
        graph_sha256: str | None = None,
        compiler_version: int | None = None,
        trace_nodes: list[str] | None = None,
        kronos: dict[str, Any] | None = None,
        defer: bool = False,
        feeds: list[dict[str, Any]] | None = None,
        defer_phase: str = "forecasting",
        slippage_source: dict[str, Any] | None = None,
        features: list[str] | None = None,
        rest_entries: list[str] | None = None,
    ) -> dict[str, Any]:
        if len(code.encode()) > MAX_CODE_BYTES:
            raise BacktestError(422, f"strategy code is too large (limit {MAX_CODE_BYTES} bytes)")
        job_id = new_id()
        job = {
            "job_id": job_id,
            "kind": "backtest",
            "code": code,
            "code_sha256": code_sha256,
            "code_origin": origin,
            "instrument_id": instrument_id,
            "bar_type": bar_type_for(instrument_id, interval),
            "start": req.start,
            "end": req.end,
            "starting_balance": req.starting_balance,
            "leverage": req.leverage,
            "maker_fee": req.maker_fee,
            "taker_fee": req.taker_fee,
            "fill_model": req.fill_model.model_dump(),
            "options": {k: v for k, v in req.options.model_dump().items() if v is not None},
            "timeout_secs": req.timeout_secs,
        }
        if req.mode == "realistic":
            # Patch D64: stored with the job and the result. A fast job's file has neither key (as before);
            # the sandbox and the API read a missing mode as fast.
            job["mode"] = "realistic"
            job["slippage_bps"] = (req.slippage_bps or SlippageParams()).model_dump()
            # Patch D66: what was ASKED for. The job file carries a switch only when the backtester says it has the
            # feature (an older one gets the file it always got); the result says what was applied.
            funding_on = True if req.funding is None else bool(req.funding)
            limit_fill = req.limit_fill or "through"
            have = set(features or [])
            if FEATURE_LIMIT in have:
                job["limit_fill"] = limit_fill
            if FEATURE_FUNDING in have:
                job["funding"] = {"on": funding_on}
        # Patch 2.9: the block trace (worker only; custom code has no blocks and records nothing).
        # `node_order` maps the trace columns `o<index>_<port>` back to node ids, whatever the
        # compiler does later; the worker ignores it.
        job["trace"] = {
            "snapshot_bars": req.trace.snapshot_bars,
            "full": req.trace.full,
            "cap_rows": TRACE_CAP_ROWS,
        }
        if trace_nodes:
            job["trace"]["node_order"] = list(trace_nodes)
        if graph_sha256:
            job["graph_sha256"] = graph_sha256
        if compiler_version is not None:
            job["compiler_version"] = compiler_version
        if inputs:  # recorded in the run's params (params_json) and handed to the strategy
            job["inputs"] = dict(inputs)
        if feeds:  # Patch D45b: the other coins (from the compile; the sandbox checks it against the module)
            job["feeds"] = [dict(f) for f in feeds]
        if (
            kronos
        ):  # Patch 5.3: what the Kronos blocks ran with (the table itself is added by `release`)
            job["kronos"] = kronos
        if origin == "compiled":
            # Patch D80: Bybit's largest market order of this coin, when the registry knows it (the worker hands
            # it to the strategy; a job without it, and an older worker, behave as before)
            try:
                market_max = market_max_qty(self.db.instrument_get(instrument_id))
            except Exception:  # never stop a backtest for a missing figure
                market_max = None
            if market_max is not None:
                job["market_max_qty"] = market_max
        params = {k: v for k, v in job.items() if k != "code"}
        if req.mode == "realistic" and slippage_source is not None:
            # Patch D65: where the three numbers came from (`default`, `measured` or `given`); not part of the job file
            params["slippage_source"] = slippage_source
        if req.mode == "realistic":
            params["requested"] = {
                "funding": True if req.funding is None else bool(req.funding),
                "limit_fill": req.limit_fill or "through",
                "rest_entries": rest_entries,  # None: custom code (unknown)
            }
        now = time.time()
        self.db.execute(
            "INSERT INTO backtests (id, source, strategy_id, strategy_version, name, code_sha256, "
            "params_json, state, phase, progress, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id,
                origin,
                strategy_id,
                strategy_version,
                name,
                code_sha256,
                json.dumps(params),
                "queued",
                defer_phase if defer else "queued",
                0.0,
                now,
            ),
        )
        if defer:  # Patch 5.3: the sandbox gets the job once its forecasts exist (`release`)
            self._pending[job_id] = job
        else:
            write_json_atomic(self.jobs / "inbox" / f"{job_id}.json", job)
        return self.get(job_id) or {}

    # ---- Patch 5.3: jobs waiting for their Kronos forecasts ------------------------------------
    def set_prep_progress(self, job_id: str, fraction: float) -> None:
        if job_id in self._pending:
            self.db.execute(
                "UPDATE backtests SET progress=? WHERE id=? AND phase='forecasting'",
                (min(1.0, max(0.0, float(fraction))), job_id),
            )

    def set_phase_progress(self, job_id: str, phase: str, fraction: float) -> None:
        """
        Patch D64: the progress of a job that waits for its data (`downloading_data`).
        """
        if job_id in self._pending:
            self.db.execute(
                "UPDATE backtests SET progress=? WHERE id=? AND phase=?",
                (min(1.0, max(0.0, float(fraction))), job_id, phase),
            )

    def set_phase(self, job_id: str, phase: str) -> None:
        """
        Patch D64: a waiting job goes on to its next waiting phase (data, then forecasts).
        """
        if job_id in self._pending:
            self.db.execute(
                "UPDATE backtests SET phase=?, progress=0 WHERE id=? AND state='queued'",
                (phase, job_id),
            )

    def set_funding(self, job_id: str, funding: Any) -> None:
        """
        Patch D66: the funding rows of the period (a `funding.Funding`) go into the job file of a waiting job; what
        was found (no rows) is kept with its parameters.
        """
        job = self._pending.get(job_id)
        if job is None:
            return
        job["funding"] = funding.job_doc()
        self.add_params(job_id, funding_info=funding.summary())

    def set_kronos(self, job_id: str, kronos: dict[str, Any]) -> None:
        """
        Patch D64: the Kronos plan was made again after the missing data came in; the job carries the new one.
        """
        job = self._pending.get(job_id)
        if job is None:
            return
        job["kronos"] = kronos
        row = self.db.one("SELECT params_json FROM backtests WHERE id=?", (job_id,))
        if row is not None:
            params = json.loads(row["params_json"])
            params["kronos"] = kronos
            self.db.execute(
                "UPDATE backtests SET params_json=? WHERE id=?", (json.dumps(params), job_id)
            )

    def release(self, job_id: str, forecasts: dict[str, Any] | None) -> bool:
        """
        The forecasts are ready: hand the job (with its table) to the sandbox. Patch D64: a job without Kronos
        blocks that only waited for its data is released with `forecasts=None` and no table.
        """
        job = self._pending.pop(job_id, None)
        if job is None:
            return False
        if forecasts is not None:
            job = {**job, "forecasts": forecasts}
        payload = json.dumps(job, separators=(",", ":"))
        if len(payload.encode()) > MAX_JOB_BYTES:
            # Patch D79: the size limit of the forecast planning (`forecast_prep.MAX_BACKTEST_FORECASTS`) keeps a
            # job under this; this is the last guard, for a file that still does not fit
            self._finish_failed(
                job_id,
                "this backtest's job file is too large for the backtester (it holds the strategy code "
                "and the Kronos forecasts). Use a larger 'Every N bars', a longer bar interval, or a "
                "shorter period",
            )
            return False
        tmp = self.jobs / "inbox" / f"{job_id}.json.tmp"
        tmp.write_text(payload)
        # Patch D58: the backtester takes the oldest file of the inbox first and runs one job at a time. A
        # Kronos job runs 20 to 110 s (its table is read and replayed), a plain one 2 to 6 s. Dating the file a
        # little ahead lets the plain jobs submitted in the next minutes go first; it is still served in the
        # order the Kronos jobs were released, and at the latest after KRONOS_QUEUE_DELAY_S.
        later = time.time() + KRONOS_QUEUE_DELAY_S
        try:
            if (
                forecasts is not None
            ):  # (Patch D64: a job that only waited for its data runs in its turn)
                os.utime(tmp, (later, later))
        except OSError:
            pass  # the order is then the plain first come, first served one
        os.replace(tmp, self.jobs / "inbox" / f"{job_id}.json")
        self.db.execute(
            "UPDATE backtests SET state='queued', phase='queued', progress=0 WHERE id=?", (job_id,)
        )
        return True

    def fail_prep(self, job_id: str, message: str, state: str = "failed") -> None:
        if self._pending.pop(job_id, None) is not None:
            self._finish_failed(job_id, message, state)

    def _finish_failed(self, job_id: str, message: str, state: str = "failed") -> None:
        self.db.execute(
            "UPDATE backtests SET state=?, phase='finished', progress=1, error=?, finished_at=? "
            "WHERE id=?",
            (state, message[:500], time.time(), job_id),
        )

    def _public(self, row: dict[str, Any]) -> dict[str, Any]:
        params = json.loads(row["params_json"])
        requested = params.get("mode") or "fast"  # Patch D64 (a job from before it is a fast one)
        return {
            "id": row["id"],
            "name": row["name"],
            "source": row["source"],
            "strategy_id": row["strategy_id"],
            "strategy_version": row["strategy_version"],
            "code_sha256": row["code_sha256"],
            "state": row["state"],
            "phase": row["phase"],
            "progress": row["progress"],
            "error": row["error"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "params": params,
            # the mode the job RAN in once it has finished (what its result document says), else the one asked for
            "mode": params.get("ran_mode") or requested,
            "requested_mode": requested,
            "slippage_bps": params.get("slippage_bps"),
            "slippage_source": (params.get("slippage_source") or {}).get("source")
            if params.get("mode") == "realistic"
            else None,
            "summary": json.loads(row["summary_json"]) if row["summary_json"] else None,
        }

    def refresh(self, job_id: str) -> dict[str, Any] | None:
        """
        Sync one job's DB row with the worker's status/result files.
        """
        row = self.db.one("SELECT * FROM backtests WHERE id=?", (job_id,))
        if row is None:
            return None
        if row["state"] in TERMINAL_STATES:
            return row
        status_path = self.jobs / "status" / f"{job_id}.json"
        result_path = self.jobs / "results" / f"{job_id}.json"
        state, phase, progress = row["state"], row["phase"], row["progress"]
        try:  # everything in the jobs volume is untrusted input: validate before using it
            status = read_json_nofollow(status_path, 1024 * 1024)
            if isinstance(status, dict):
                if status.get("state") in KNOWN_STATES:
                    state = status["state"]
                if isinstance(status.get("phase"), str):
                    phase = status["phase"][:40]
                if isinstance(status.get("progress"), (int, float)) and not isinstance(
                    status.get("progress"), bool
                ):
                    progress = min(1.0, max(0.0, float(status["progress"])))
        except (OSError, ValueError):
            pass
        result: dict[str, Any] | None = None
        if state not in TERMINAL_STATES:
            try:
                candidate = read_json_nofollow(result_path)
                if isinstance(candidate, dict) and candidate.get("status") in TERMINAL_STATES:
                    state = candidate["status"]
                    result = candidate
            except (OSError, ValueError):
                pass
        if state in TERMINAL_STATES:
            summary = error = None
            if result is None:
                try:
                    loaded = read_json_nofollow(result_path)
                    result = loaded if isinstance(loaded, dict) else None
                except (OSError, ValueError):
                    result = None
            if result is not None and result.get("status") in TERMINAL_STATES:
                summary = result.get("summary") if isinstance(result.get("summary"), dict) else None
                err = result.get("error")
                error = err[:500] if isinstance(err, str) else None
                try:  # persist the PARSED object, never a copy of the worker's file
                    write_json_atomic(self.store / f"{job_id}.json", result)
                except OSError:
                    pass
                if state == "completed":
                    self._keep_trace(job_id)
                    state, error, summary = self._note_mode(
                        job_id, row, result, state, error, summary
                    )
            else:
                error = "result file missing or invalid"
                state = "failed" if state == "completed" else state
            self.db.execute(
                "UPDATE backtests SET state=?, phase=?, progress=?, error=?, summary_json=?, "
                "finished_at=? WHERE id=?",
                (
                    state,
                    "finished",
                    1.0,
                    error,
                    json.dumps(summary) if summary else None,
                    time.time(),
                    job_id,
                ),
            )
        else:
            if (self.jobs / "inbox" / f"{job_id}.json").exists():
                state, phase = "queued", "queued"
            self.db.execute(
                "UPDATE backtests SET state=?, phase=?, progress=? WHERE id=?",
                (state, phase, progress, job_id),
            )
        return self.db.one("SELECT * FROM backtests WHERE id=?", (job_id,))

    def _note_mode(
        self,
        job_id: str,
        row: dict[str, Any],
        result: dict[str, Any],
        state: str,
        error: str | None,
        summary: dict[str, Any] | None,
    ) -> tuple[str, str | None, dict[str, Any] | None]:
        """
        Patch D64: remember the mode a finished job RAN in (`params.ran_mode`, what the result document says).
        A job asked for Realistic whose document is not a realistic one (an older backtester ignores the mode and
        runs it as Fast) fails with a message that says so; its numbers are never shown as realistic.
        """
        params = json.loads(row["params_json"])
        ran = ran_mode_of(result)
        params["ran_mode"] = ran  # (also for the job that fails below: it ran as Fast)
        self.db.execute(
            "UPDATE backtests SET params_json=? WHERE id=?", (json.dumps(params), job_id)
        )
        if params.get("mode") == "realistic" and ran != "realistic":
            return "failed", OUTDATED_RESULT_MESSAGE, None
        return state, error, summary

    def add_params(self, job_id: str, **fields: Any) -> None:
        """
        Patch D64: add fields to the stored parameters of a job (not to its job file): what the data guard found.
        """
        row = self.db.one("SELECT params_json FROM backtests WHERE id=?", (job_id,))
        if row is None:
            return
        params = json.loads(row["params_json"])
        params.update(fields)
        self.db.execute(
            "UPDATE backtests SET params_json=? WHERE id=?", (json.dumps(params), job_id)
        )

    def _keep_trace(self, job_id: str) -> None:
        """
        Patch 2.9: copy the worker's block trace (validated, re-serialised) next to the stored result.
        """
        try:
            loaded = read_json_nofollow(self.jobs / "results" / f"{job_id}.trace.json")
        except (OSError, ValueError, UnsafeFile):
            return
        if not valid_trace(loaded):
            return
        try:
            write_json_atomic(self.store / f"{job_id}.trace.json", loaded)
        except OSError:
            pass

    def trace(self, job_id: str) -> dict[str, Any] | None:
        """
        The block trace of a finished run, or None (no trace was recorded, or it is gone).
        """
        job = self.get(job_id)
        if job is None or job["state"] not in TERMINAL_STATES:
            return None
        for path in (
            self.store / f"{job_id}.trace.json",
            self.jobs / "results" / f"{job_id}.trace.json",
        ):
            try:
                loaded = read_json_nofollow(path)
            except (OSError, ValueError, UnsafeFile):
                continue
            if valid_trace(loaded):
                return loaded  # type: ignore[no-any-return]
        return None

    def active_for(self, bar_type: str) -> list[str]:
        """
        Patch D9: ids of queued/running backtests that read `bar_type`. Each candidate is first
        synced with the worker's files, so a run that just finished does not block.
        """
        rows = self.db.all("SELECT id FROM backtests WHERE state NOT IN (?,?,?,?)", TERMINAL_STATES)
        found = []
        for r in rows:
            row = self.refresh(r["id"])
            if row is None or row["state"] in TERMINAL_STATES:
                continue
            try:
                params = json.loads(row["params_json"])
                # Patch D45b: a backtest also reads the base series of its strategy's other coins
                reads = [
                    params.get("bar_type"),
                    *(f.get("bar_type") for f in params.get("feeds") or []),
                ]
                if (
                    params.get("mode") == "realistic"
                ):  # Patch D64: it also reads the coin's mark price series
                    reads.append(f"{params.get('instrument_id')}-1-MINUTE-MARK-EXTERNAL")
                if bar_type in reads:
                    found.append(row["id"])
            except (ValueError, AttributeError):
                found.append(row["id"])
        return found

    def get(self, job_id: str) -> dict[str, Any] | None:
        row = self.refresh(job_id)
        return self._public(row) if row else None

    def list(self, limit: int = 100, *, include_comparisons: bool = False) -> list[dict[str, Any]]:
        """
        The newest runs. Patch D65: the backtests that belong to a deployment's comparison are left out unless
        `include_comparisons` (they are shown with their deployment).
        """
        where = "" if include_comparisons else "WHERE comparison_key IS NULL "
        rows = self.db.all(
            f"SELECT id FROM backtests {where}ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        out = [self.get(r["id"]) for r in rows]
        return [o for o in out if o]

    # ---- Patch D65: the backtest that replays a deployment ---------------------------------------
    def mark_comparison(self, job_id: str, key: str, info: dict[str, Any]) -> None:
        """
        Make the job the comparison backtest `key` (`<deployment id>|<coin>`); `info` is kept in its parameters.
        """
        self.db.execute("UPDATE backtests SET comparison_key=? WHERE id=?", (key, job_id))
        self.add_params(job_id, comparison=info)

    def comparison_ids(self, key: str) -> list[str]:
        """
        The ids of the comparison backtests of `key`, newest first (one, unless a start was interrupted).
        """
        rows = self.db.all(
            "SELECT id FROM backtests WHERE comparison_key=? ORDER BY created_at DESC", (key,)
        )
        return [r["id"] for r in rows]

    def result(self, job_id: str) -> dict[str, Any] | None:
        """
        The full result document of a finished job, or None if not available.
        """
        job = self.get(job_id)
        if job is None or job["state"] not in TERMINAL_STATES:
            return None
        for path in (self.store / f"{job_id}.json", self.jobs / "results" / f"{job_id}.json"):
            try:
                loaded = read_json_nofollow(path)
            except (OSError, ValueError, UnsafeFile):
                continue
            if isinstance(loaded, dict):
                meta = loaded.get("meta")
                if isinstance(meta, dict) and meta.get("mode") != ran_mode_of(loaded):
                    # Patch D64: a fast result document is the sandbox's, unchanged; it says "fast" here. Never
                    # the mode that was asked for, and never "realistic" without the realistic block: the mode
                    # of a document is the one it can show
                    loaded = {**loaded, "meta": {**meta, "mode": ran_mode_of(loaded)}}
                source = (job.get("params") or {}).get("slippage_source")
                if ran_mode_of(loaded) == "realistic" and isinstance(source, dict):
                    # Patch D65: where the slippage numbers of this run came from (a fast result is never touched)
                    meta = loaded.get("meta") or {}
                    loaded = {
                        **loaded,
                        "meta": {
                            **meta,
                            "slippage_source": source.get("source"),
                            "slippage_measured": source.get("measured"),
                        },
                    }
                guard = (job.get("params") or {}).get("guard_warnings")
                if isinstance(guard, list) and guard and isinstance(loaded.get("warnings"), list):
                    loaded = {**loaded, "warnings": [*loaded["warnings"], *guard]}
                older = not_applied_warning(job.get("params") or {}, loaded)
                if older is not None:
                    loaded = {**loaded, "warnings": [*(loaded.get("warnings") or []), older]}
                return loaded
        return None

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job["state"] in TERMINAL_STATES:
            return False
        if job_id in self._pending:  # Patch 5.3: still computing its forecasts
            if self.prep_cancel is not None:
                self.prep_cancel(job_id)
            if self.download_cancel is not None:  # Patch D64: the data phase
                self.download_cancel(job_id)
            self.fail_prep(job_id, "cancelled by user", state="cancelled")
            return True
        inbox = self.jobs / "inbox" / f"{job_id}.json"
        try:
            inbox.unlink()  # still queued: simply withdraw it
            self.db.execute(
                "UPDATE backtests SET state='cancelled', phase='finished', progress=1, "
                "error='cancelled by user', finished_at=? WHERE id=?",
                (time.time(), job_id),
            )
            return True
        except FileNotFoundError:
            pass
        create_marker_nofollow(self.jobs / "cancel" / job_id)
        return True

    def delete(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job["state"] not in TERMINAL_STATES:
            return False
        self.db.execute("DELETE FROM backtests WHERE id=?", (job_id,))
        (self.store / f"{job_id}.json").unlink(missing_ok=True)
        (self.store / f"{job_id}.trace.json").unlink(missing_ok=True)
        return True
