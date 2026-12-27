"""
Patch 5.3: the API's side of the Kronos block - the forecaster client, the disk cache, the Settings status,
the backtest pre-flight and the background task that computes a backtest's forecasts.

`ForecastService` is created once per API process (`State.forecasts`). Everything that waits (the forecaster,
the catalog, SQLite) runs in a worker thread; the event loop only awaits.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import sqlite3
import time
from typing import Any

from . import forecast_prep as fp
from .backtests import BacktestService
from .config import Config
from .forecaster_client import (
    ForecasterClient,
    ForecasterError,
    engine_id,
    engine_label,
    engine_of,
    model_pin,
)

LOG = logging.getLogger("forecast")
HEALTH_TTL_S = 10.0  # a Settings page / deploy check reuses an answer this young


class ForecastService:
    """
    Forecaster status, backtest pre-flight and the forecast preparation tasks.
    """

    def __init__(
        self, cfg: Config, backtests: BacktestService, client: ForecasterClient | None = None
    ):
        self.cfg = cfg
        self.backtests = backtests
        self._config_error: str | None = None
        if client is not None:
            self.client = client
        else:
            try:
                self.client = ForecasterClient(cfg.forecaster_url, cfg.forecaster_token)
            except ValueError as exc:  # an optional feature must never stop the API from starting
                LOG.warning(
                    "FORECASTER_URL is invalid (%s); the Kronos forecaster is disabled", exc
                )
                self._config_error = f"FORECASTER_URL is invalid: {exc}"
                self.client = ForecasterClient("", "")
        self._cache: fp.ForecastCache | None = None
        self._health: tuple[float, dict[str, Any]] | None = None
        # Patch D58: one preparation that NEEDS NEW forecasts at a time, in the order they asked (a
        # semaphore wakes its waiters first come, first served). A preparation with nothing to compute
        # never takes it.
        self._gate = asyncio.Semaphore(1)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel: set[str] = set()
        self._tokens = itertools.count()  # unique cancel tokens of the run precomputations
        self._live: set[str] = set()  # Patch D29: run precomputations in progress
        backtests.prep_cancel = self.cancel

    # ---- cache / status -------------------------------------------------------------------------
    @property
    def cache(self) -> fp.ForecastCache:
        if self._cache is None:
            self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
            self._cache = fp.open_cache(self.cfg.data_dir / fp.CACHE_FILE)
        return self._cache

    async def health(self, *, fresh: bool = False) -> dict[str, Any]:
        """
        `{"configured", "reachable", "message", "model"}` of the forecaster (cached for a few seconds).
        """
        if self._config_error:
            return {
                "configured": True,
                "reachable": False,
                "message": self._config_error,
                "model": None,
            }
        now = time.monotonic()
        if not fresh and self._health and now - self._health[0] < HEALTH_TTL_S:
            return self._health[1]
        answer = await asyncio.to_thread(self.client.health)
        self._health = (time.monotonic(), answer)
        return answer

    async def pin(
        self, cache: fp.ForecastCache | None = None
    ) -> tuple[dict[str, Any] | None, bool]:
        """
        `(pin, live)`: the model pin of the running forecaster (stored for later), else the last one seen
        (`live` False), else None.
        """
        cache = cache or self.cache
        try:
            info = await asyncio.to_thread(self.client.info)
            pin = model_pin(info)  # a fast engine that is not ready has no pin (ForecasterError)
        except ForecasterError:
            return await asyncio.to_thread(cache.last_pin), False
        previous = await asyncio.to_thread(cache.remember_pin, pin)
        if previous is not None and previous != pin:
            # said once: the next call finds the new pin remembered
            changed = ", ".join(
                sorted(k for k in {*pin, *previous} if pin.get(k) != previous.get(k))
            )
            LOG.warning(
                "the forecaster's pin changed (%s): %s -> %s; the forecasts stored under the old pin "
                "are kept but not used (their keys differ)",
                changed,
                engine_id(previous) or "unknown",
                engine_id(pin),
            )
        return pin, True

    async def engine_view(self, health: dict[str, Any]) -> dict[str, Any]:
        """
        Patch D61: which engine the forecasts of the running forecaster come from, in plain words, whether
        it is ready, how many stored forecasts belong to it and how many to other engines (kept, not used),
        and whether the pin changed since the last time (and from what).
        """
        reachable = bool(health.get("reachable"))
        pin: dict[str, Any] | None = None
        live = False
        previous: dict[str, Any] | None = None
        counts: dict[str, int] = {}
        try:
            cache = self.cache
            if reachable:
                pin, live = await self.pin(cache)
            else:
                pin = await asyncio.to_thread(cache.last_pin)
            previous = await asyncio.to_thread(cache.previous_pin)
            counts = await asyncio.to_thread(cache.counts_by_engine)
        except (sqlite3.DatabaseError, OSError):
            LOG.exception("the forecast engine view could not read the cache")
        current = engine_id(pin)
        mine = counts.get(current, 0) if current else 0
        others = {k: v for k, v in counts.items() if k != current}
        label = engine_label(pin)
        ready = bool(reachable and live)
        return {
            "name": engine_of(pin) if pin else None,
            "label": label or None,
            "text": (
                f"Forecast engine: {label}"
                + ("" if ready else " (not ready: the forecaster is not answering)")
                if label
                else "Forecast engine: not known yet (the forecaster has not answered)"
            ),
            "ready": ready,
            "fingerprint": str(pin.get("fingerprint") or "")[:12] if pin else "",
            "batch_workers": int(health.get("batch_workers") or 0),
            "stored_current": mine,
            "stored_other": sum(others.values()),
            "stored_other_by_engine": [
                {"label": k, "count": v} for k, v in sorted(others.items(), key=lambda kv: -kv[1])
            ][:5],
            "changed_from": engine_label(previous) if previous and previous != pin else None,
        }

    # ---- plan / pre-flight ------------------------------------------------------------------------
    def _reset_cache(self, failed: fp.ForecastCache | None) -> None:
        """
        The handle `failed` turned out to be unusable after it was opened (corrupt file): drop it; the next
        access goes through `open_cache`, which sets a file it cannot read aside and starts a fresh one.
        A failure of a handle that was already replaced (a stale one, or one closed by an earlier reset
        raises `ProgrammingError`, also a `DatabaseError`) must NOT touch the current, fresh handle.
        """
        if failed is None or self._cache is not failed:
            return
        self._cache = None
        with contextlib.suppress(Exception):
            failed.close()
        LOG.error("the forecast cache failed (corrupt file?); it is reopened on the next request")

    async def plan(self, **kwargs: Any) -> tuple[fp.Plan, dict[str, Any]]:
        cache: fp.ForecastCache | None = None
        try:
            try:
                cache = self.cache  # one handle for the whole pre-flight
            except OSError as exc:  # even the fresh file could not be created (disk full)
                raise sqlite3.DatabaseError(str(exc)) from None
            return await self._plan(cache=cache, **kwargs)
        except sqlite3.DatabaseError:
            self._reset_cache(cache)
            raise fp.PrepError(
                "forecast_cache_error",
                "the forecast cache was damaged and has been reset: try again",
                503,
            ) from None

    async def _plan(
        self,
        *,
        cache: fp.ForecastCache,
        kronos_info: list[dict[str, Any]],
        settings_doc: dict[str, Any] | None,
        interval: str,
        bar_type: str,
        bar_ns: int,
        start: str,
        end: str,
        instrument_id: str | None = None,
    ) -> tuple[fp.Plan, dict[str, Any]]:
        """
        Plan a run and assess it. Raises `PrepError` (a refusal or a problem the user must fix); the plan
        is returned with its assessment (`plan.assessment` is NOT stored: use the returned document).
        `instrument_id` (Patch D44, derived from `bar_type` when omitted) names the market the blocks on
        other timeframes of the Bars block read their own candles from.
        Patch D79: the plan is one backtest, so its size limit applies to it.
        """
        if instrument_id is None:
            instrument_id = bar_type.split(f"-{interval}-LAST-")[0] or None
        blocks = fp.resolve_blocks(kronos_info, settings_doc, interval, instrument_id)
        try:
            start_ns, end_ns = fp.parse_ts(start), fp.parse_ts(end)
        except ValueError:
            raise fp.PrepError("bad_period", "start and end must be ISO-8601 timestamps") from None
        if end_ns <= start_ns:
            raise fp.PrepError("bad_period", "end must be after start")
        cheap = sum(
            fp.estimate_count(start_ns, end_ns, b.bar_ns or bar_ns, b.every) for b in blocks
        )
        # Patch D79: this early look cannot know what is stored, so it refuses only what is certain: a period
        # that alone carries more forecasts than one backtest can (with 5 % to spare for the rough count).
        # What is stored decides the compute limit later, in the assessment.
        if cheap > fp.MAX_BACKTEST_FORECASTS * 1.05:
            refuse = fp.size_refusal(cheap, blocks, None)
            assert refuse is not None
            raise fp.PrepError(
                refuse["code"], refuse["message"], forecast=limits_doc(cheap, approximate=True)
            )
        health = await self.health()
        pin, live = (
            await self.pin(cache)
            if health["reachable"]
            else (await asyncio.to_thread(cache.last_pin), False)
        )
        if pin is None:
            raise fp.PrepError(
                "forecaster_unavailable",
                "the Kronos forecaster is not running and has never answered here, so the forecasts "
                "cannot be looked up or computed. It starts with the lab by itself, so it may still be "
                "starting: try again in a minute.",
                503,
                forecast={"forecaster": {"reachable": False, "message": health["message"]}},
            )
        history = max((b.lookback for b in blocks if not b.bar_type), default=1)
        rows, run_first = await asyncio.to_thread(
            fp.read_series, self.cfg.catalog_dir, bar_type, bar_ns, start_ns, end_ns, history
        )
        extra: dict[str, tuple[list[fp.Row], int]] = {}
        series_info: dict[str, dict[str, Any]] = {}
        for other in {b.bar_type: b for b in blocks if b.bar_type}.values():
            # Patch D44: a block on another timeframe of the Bars block reads that timeframe's candles
            lookback = max(b.lookback for b in blocks if b.bar_type == other.bar_type)
            got_rows, first, info = await asyncio.to_thread(
                fp.read_block_series,
                self.cfg.catalog_dir,
                other,
                other.src_bar_type or bar_type,  # Patch D45b: another coin's own base series
                other.src_ns or bar_ns,
                start_ns,
                end_ns,
                lookback,
            )
            extra[other.bar_type] = (got_rows, first)
            series_info[other.bar_type] = info
        plan = await asyncio.to_thread(
            fp.build_plan,
            series=rows,
            run_first=run_first,
            bar_type=bar_type,
            bar_ns=bar_ns,
            blocks=blocks,
            pin=pin,
            cache=cache,
            extra=extra,
        )
        plan.series_info = series_info
        doc = fp.assess(
            plan,
            cache,
            {**health, "reachable": bool(health["reachable"] and live)},
        )
        return plan, doc

    # ---- preparation task -------------------------------------------------------------------------
    def start(self, job_id: str, plan: fp.Plan) -> None:
        """
        Compute the plan's forecasts in the background, then release the backtest job to the sandbox.
        """
        plan.compact()  # a preparation waiting for its turn must not hold the whole series
        self._tasks[job_id] = asyncio.create_task(self._run(job_id, plan))

    def cancel(self, job_id: str) -> bool:
        if job_id in self._tasks:
            self._cancel.add(job_id)
            return True
        return False

    async def _run(self, job_id: str, plan: fp.Plan) -> None:
        cache: fp.ForecastCache | None = None
        try:
            if not plan.missing():
                # Patch D58: every forecast is cached already. The job does not wait for the forecaster or
                # for the jobs in front of it that compute new forecasts.
                if job_id in self._cancel:
                    raise fp.PrepCancelled
                table = await asyncio.to_thread(fp.table_of, plan)
                self.backtests.release(job_id, table)
                return
            async with self._gate:
                if job_id in self._cancel:
                    raise fp.PrepCancelled
                loop = asyncio.get_running_loop()
                last = 0.0

                def progress(done: int, total: int) -> None:
                    nonlocal last
                    now = time.monotonic()
                    if now - last < 1.0 and done < total:
                        return
                    last = now
                    frac = (done / total) if total else 1.0
                    loop.call_soon_threadsafe(
                        self.backtests.set_prep_progress, job_id, min(0.99, frac)
                    )

                cache = self.cache  # the handle this preparation uses from start to end
                table = await asyncio.to_thread(
                    fp.execute,
                    plan,
                    self.client,
                    cache,
                    progress,
                    lambda: job_id in self._cancel,
                )
            self.backtests.release(job_id, table)
        except fp.PrepCancelled:
            self.backtests.fail_prep(job_id, "cancelled by user", state="cancelled")
        except fp.PrepError as exc:
            self.backtests.fail_prep(job_id, exc.message)
        except sqlite3.DatabaseError:
            self._reset_cache(cache)
            self.backtests.fail_prep(
                job_id,
                "the forecast cache was damaged and has been reset; run the backtest again",
            )
        except asyncio.CancelledError:
            self.backtests.fail_prep(job_id, "interrupted by an API shutdown")
            raise
        except Exception as exc:  # never leave a job stuck in "forecasting"
            LOG.exception("forecast preparation failed")
            self.backtests.fail_prep(job_id, f"forecast preparation failed: {type(exc).__name__}")
        finally:
            self._tasks.pop(job_id, None)
            self._cancel.discard(job_id)
            pruned: fp.ForecastCache | None = None
            try:  # the row cap holds between restarts too
                pruned = self.cache
                await asyncio.to_thread(pruned.prune)
            except sqlite3.DatabaseError:
                self._reset_cache(pruned)
            except Exception:
                LOG.exception("forecast cache prune failed")

    async def shutdown(self) -> None:
        self._cancel.update(self._live)
        for job_id, task in list(self._tasks.items()):
            self._cancel.add(job_id)
            task.cancel()
        for task in list(self._tasks.values()):
            try:
                await task
            except BaseException:  # noqa: BLE001, S110 - shutting down
                pass
        if self._cache is not None:
            self._cache.close()


def limits_doc(forecasts: int, *, approximate: bool = False) -> dict[str, Any]:
    """
    Patch D79: the `forecast` object of a refusal made before the plan is read (a rough count: nothing is known
    about what is stored). It names the limits so the page can show them.
    """
    return {
        "forecasts": forecasts,
        "max_forecasts": fp.MAX_FORECASTS,
        "max_seconds": fp.MAX_SECONDS,
        "max_backtest_forecasts": fp.MAX_BACKTEST_FORECASTS,
        **({"approximate": True} if approximate else {}),
    }


def summary_json(plan: fp.Plan, assessment: dict[str, Any]) -> dict[str, Any]:
    """
    The compact record stored in the backtest's parameters (what the run used), no forecasts.
    """
    return json.loads(
        json.dumps(
            {
                "blocks": [b.to_json() for b in plan.blocks],
                "model": f"{plan.pin.get('model')}@{str(plan.pin.get('revision'))[:12]}",
                "code_version": plan.pin.get("code_version"),
                **(
                    {"engine": engine_of(plan.pin), "engine_id": fp.plan_engine_id(plan)}
                    if plan.pin
                    else {}
                ),
                "forecasts": assessment["forecasts"],
                "cached": assessment["cached"],
            }
        )
    )
