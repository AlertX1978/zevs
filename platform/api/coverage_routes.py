"""
Routes of the catalog coverage check and the "download missing data" action (Patch 2.4d-2).

* `POST /api/coverage/check`     which series a backtest / deployment of a stored strategy needs, what the
                                 catalog lacks, how many klines, and whether that is small enough to
                                 download without asking
* `POST /api/coverage/download`  starts the existing Data download jobs (public Bybit klines, no key)
                                 for exactly the missing series; the windows are recomputed on the
                                 server, never taken from the client

Both need the session and the CSRF header (POST). Nothing is written to the catalog by `check`.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import coverage, feeds_backtest, security
from .compiler import compile_graph
from .compiler import registry as compiler_registry
from .compiler.registry import STRATEGY_INTERVALS, bar_type_for
from .downloader import DownloadError, parse_request


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


class CoverageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["backtest", "deploy"] = "backtest"
    # None: custom code, which reads nothing but its own series (`instrument_id` and `interval`)
    strategy_id: str | None = None
    version: int | None = Field(default=None, ge=1)
    instrument_id: str | None = None
    interval: str | None = None
    start: str | None = None
    end: str | None = None
    mode: Literal["fast", "realistic"] | None = None  # "realistic": mark price candles too


def covers(params: dict[str, Any], raw: dict[str, Any], created_at: float) -> bool:
    """
    Whether a queued or running download job fetches the whole window `raw` asks for.
    An end after the job was made fetches only up to then.
    """
    try:
        end = min(coverage.parse_iso_ms(params["end"]), int(created_at * 1000) - 60_000)
        return coverage.parse_iso_ms(params["start"]) <= coverage.parse_iso_ms(
            raw["start"]
        ) and end >= coverage.parse_iso_ms(raw["end"])
    except (KeyError, ValueError):
        return False


def register_coverage_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    mutation: Callable[..., security.Session],
) -> None:
    def strategy_info(st: Any, body: CoverageRequest) -> dict[str, Any]:
        row = st.db.get_strategy(body.strategy_id)
        if row is None:
            raise HTTPException(404, detail=error_body("not_found", "strategy not found"))
        vrow = st.db.get_version(body.strategy_id, body.version or row["current_version"])
        if vrow is None:
            raise HTTPException(404, detail=error_body("not_found", "version not found"))
        result = compile_graph(json.loads(vrow["graph_json"]))
        if not result.ok:
            raise HTTPException(
                422, detail=error_body("compile_failed", "the strategy graph does not compile")
            )
        info = dict(result.info)
        if body.instrument_id:
            # Patch D45b: the instrument override is the traded coin only
            problem = feeds_backtest.override_problem(info, body.instrument_id)
            if problem:
                raise HTTPException(422, detail=error_body(feeds_backtest.CODE_OVERRIDE, problem))
            info["instrument_id"] = body.instrument_id
        # a single-timeframe strategy may be backtested on another interval than its graph's
        if body.interval and "timeframes" not in info and body.purpose == "backtest":
            if body.interval not in STRATEGY_INTERVALS:
                raise HTTPException(
                    422, detail=error_body("bad_request", "interval is not a supported interval")
                )
            info["interval"] = body.interval
        return info

    async def report_for(st: Any, body: CoverageRequest) -> dict[str, Any]:
        if body.strategy_id is not None:
            info = strategy_info(st, body)
        else:
            if (
                body.purpose != "backtest"
                or not body.instrument_id
                or not compiler_registry.INSTRUMENT_ID_RE.fullmatch(body.instrument_id)
                or body.interval not in STRATEGY_INTERVALS
            ):
                raise HTTPException(
                    422,
                    detail=error_body(
                        "bad_request", "without a strategy, instrument_id and interval are required"
                    ),
                )
            info = {"instrument_id": body.instrument_id, "interval": body.interval}
        start_ms = end_ms = None
        if body.purpose == "backtest":
            try:
                if not body.start or not body.end:
                    raise ValueError("start and end are required")
                start_ms, end_ms = (
                    coverage.parse_iso_ms(body.start),
                    coverage.parse_iso_ms(body.end),
                )
            except ValueError as exc:
                raise HTTPException(422, detail=error_body("bad_request", str(exc))) from None
        now_ms = int(time.time() * 1000)
        coins = [info["instrument_id"]]
        coins += [str(f["instrument_id"]) for f in info.get("feeds") or []]
        listed, delisted = {}, set()
        for coin in coins:
            found = st.db.instrument_get(coin)
            if found and found.get("delisted"):
                delisted.add(coin)
            if found and found.get("launch_ms"):
                listed[coin] = int(found["launch_ms"])
        try:
            return await asyncio.to_thread(
                coverage.check,
                st.config.catalog_dir,
                info,
                body.purpose,
                start_ms,
                end_ms,
                now_ms,
                listed=listed,
                delisted=delisted,
                marks=body.mode == "realistic",
            )
        except Exception:
            raise HTTPException(
                503, detail=error_body("catalog_unavailable", "the data catalog could not be read")
            ) from None

    @app.post("/api/coverage/check")
    async def coverage_check(
        body: CoverageRequest, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        return await report_for(get_state(request), body)

    @app.post("/api/coverage/download", status_code=202)
    async def coverage_download(
        body: CoverageRequest, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = get_state(request)
        report = await report_for(st, body)
        bodies = coverage.download_bodies(report)
        parsed_all = []
        for raw in bodies:  # all of them are checked before the first job is made
            try:
                parsed_all.append(parse_request({k: v for k, v in raw.items() if k != "series"}))
            except DownloadError as exc:
                raise HTTPException(422, detail=error_body("bad_request", str(exc))) from None
        jobs = []
        for raw, parsed in zip(bodies, parsed_all, strict=True):
            series = raw.pop("series")
            bar_type = bar_type_for(coverage.body_instrument(report, raw), raw["interval"])
            if raw.get("price_type") == "MARK":
                bar_type = bar_type.replace("-LAST-", "-MARK-")
            # a double click, or another run already fetching this series; one that fetches another period of
            # it does not count (ours is queued behind it and fetches only what is still missing)
            running = [
                job["id"]
                for job in (st.data_jobs.get(i) for i in st.data_jobs.active_for(bar_type))
                if job and covers(job["params"], raw, job["created_at"])
            ]
            if running:
                jobs.append(
                    {
                        "id": running[0],
                        "interval": raw["interval"],
                        "reused": True,
                        "series": series,
                    }
                )
                continue
            # (the Backtest page shows its own downloads again when the user comes back to it)
            job = st.data_jobs.create(parsed, {**raw, "requested_by": body.purpose})
            jobs.append(
                {"id": job["id"], "interval": raw["interval"], "reused": False, "series": series}
            )
        st.db.audit(
            "user",
            "coverage_download",
            {
                "strategy_id": body.strategy_id,
                "purpose": body.purpose,
                "jobs": [j["id"] for j in jobs],
                "missing_bars": report["missing_total_bars"],
            },
        )
        return {"jobs": jobs, "report": report}
