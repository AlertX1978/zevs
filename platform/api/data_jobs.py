"""
Background data download jobs (asyncio tasks inside the single API process).

Jobs run one at a time (Bybit's public rate limit is per IP) and persist state in SQLite so the UI
can poll progress. A job interrupted by an API restart is marked failed on the next start.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from .catalog_ops import DISK_FULL, DiskFull, is_disk_full
from .db import Database, new_id
from .downloader import DownloadError, DownloadRequest, run_download
from .gaps import summarize_symbol

LOG = logging.getLogger("data_jobs")


class DataJobService:
    """
    Create, run, list and cancel catalog download jobs.
    """

    def __init__(self, db: Database, catalog_dir: Path, bybit_url: str) -> None:
        self.db = db
        self.catalog_dir = catalog_dir
        self.bybit_url = bybit_url
        self._gate = asyncio.Semaphore(1)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel: set[str] = set()
        # ends that a full disk did not let be saved
        self._unwritten: dict[str, dict[str, Any]] = {}
        db.execute(
            "UPDATE data_jobs SET state='failed', message='interrupted by an API restart', "
            "finished_at=? WHERE state IN ('queued','running')",
            (time.time(),),
        )

    def create(self, request: DownloadRequest, raw: dict[str, Any]) -> dict[str, Any]:
        job_id = new_id()
        self.db.execute(
            "INSERT INTO data_jobs (id, params_json, state, progress, message, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (job_id, json.dumps(raw, default=str), "queued", 0.0, "queued", time.time()),
        )
        self._tasks[job_id] = asyncio.create_task(self._run(job_id, request))
        return self.get(job_id) or {}

    def _set(self, job_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE data_jobs SET {cols} WHERE id=?", (*fields.values(), job_id))

    async def _run(self, job_id: str, request: DownloadRequest) -> None:
        try:
            async with self._gate:
                if job_id in self._cancel:
                    raise DownloadError("cancelled")
                self._set(job_id, state="running", message="starting")

                def progress(frac: float, message: str) -> None:
                    self._set(job_id, progress=round(min(max(frac, 0.0), 1.0), 4), message=message)

                results = await run_download(
                    request,
                    self.catalog_dir,
                    self.bybit_url,
                    progress,
                    lambda: job_id in self._cancel,
                )
                if (
                    job_id in self._cancel
                ):  # "cancelling" was answered: it ends cancelled, not completed
                    error = DownloadError("cancelled")
                    error.results = results  # type: ignore[attr-defined]
                    raise error
            self._save_end(
                job_id,
                state="completed",
                progress=1.0,
                message=" | ".join(summarize_symbol(k, v) for k, v in results.items())[:500]
                or "completed",
                detail_json=json.dumps(results),
                finished_at=time.time(),
            )
        except DownloadError as exc:
            state = "cancelled" if str(exc) == "cancelled" else "failed"
            self._end(job_id, state, str(exc), exc)
        except Exception as exc:  # unexpected: surface it, keep the service alive
            if isinstance(exc, DiskFull):  # says how much is needed, or what to do
                message = str(exc)
            elif is_disk_full(exc):
                message = DISK_FULL
            else:
                message = f"{type(exc).__name__}: {exc}"[:300]
            self._end(job_id, "failed", message, exc)
        finally:
            self._cancel.discard(job_id)
            self._tasks.pop(job_id, None)

    def _end(self, job_id: str, state: str, message: str, exc: BaseException) -> None:
        """
        A job that did not finish: its result says what was stored before and what is still missing.
        """
        self._save_end(
            job_id,
            state=state,
            message=message,
            detail_json=json.dumps(getattr(exc, "results", {})),
            finished_at=time.time(),
        )

    def _save_end(self, job_id: str, **end: Any) -> None:
        try:
            self._set(job_id, **end)
        except Exception:  # most likely a full disk: kept in memory and written at the next look
            LOG.error("the end of download job %s could not be saved", job_id, exc_info=True)
            self._unwritten[job_id] = end

    def _write_ends(self) -> None:
        for job_id, end in list(self._unwritten.items()):
            try:
                self._set(job_id, **end)
            except Exception:
                return  # still no room: the next look tries again
            self._unwritten.pop(job_id, None)

    def _public(self, row: dict[str, Any]) -> dict[str, Any]:
        row = {**row, **self._unwritten.get(row["id"], {})}
        return {
            "id": row["id"],
            "state": row["state"],
            "progress": row["progress"],
            "message": row["message"],
            "params": json.loads(row["params_json"]),
            "results": json.loads(row["detail_json"] or "{}"),
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }

    def get(self, job_id: str) -> dict[str, Any] | None:
        self._write_ends()
        row = self.db.one("SELECT * FROM data_jobs WHERE id=?", (job_id,))
        return self._public(row) if row else None

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        self._write_ends()
        rows = self.db.all("SELECT * FROM data_jobs ORDER BY created_at DESC LIMIT ?", (limit,))
        return [self._public(r) for r in rows]

    def active_for(self, bar_type: str) -> list[str]:
        """
        Patch D9: ids of queued/running download jobs that write `bar_type`
        (`<SYMBOL>-<PRODUCT>.BYBIT-<interval>-LAST-EXTERNAL`; Patch D64: `-MARK-EXTERNAL` for a mark price download).
        """
        self._write_ends()
        found = []
        for row in self.db.all(
            "SELECT id, params_json FROM data_jobs WHERE state IN ('queued','running')"
        ):
            if row["id"] in self._unwritten:  # it has ended
                continue
            try:
                params = json.loads(row["params_json"])
                product = str(params.get("product", "LINEAR")).upper()
                interval = str(params.get("interval", "1-MINUTE")).upper()
                price_type = str(params.get("price_type") or "LAST").upper()
                symbols = params.get("symbols")
                if symbols is None and params.get("symbol"):
                    symbols = [params["symbol"]]
                ids = {f"{str(s).upper().strip()}-{product}.BYBIT" for s in symbols or []}
            except (ValueError, TypeError, AttributeError):
                found.append(row["id"])  # unreadable job: be safe and treat it as a writer
                continue
            if any(bar_type == f"{i}-{interval}-{price_type}-EXTERNAL" for i in ids):
                found.append(row["id"])
        return found

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job["state"] not in ("queued", "running"):
            return False
        self._cancel.add(job_id)
        task = self._tasks.get(job_id)
        if job["state"] == "queued" and task is not None:
            # it waits behind another download: it ends now, not when its turn comes
            self._set(job_id, state="cancelled", message="cancelled", finished_at=time.time())
            task.cancel()
            self._tasks.pop(job_id, None)
            self._cancel.discard(job_id)
        return True

    async def shutdown(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
