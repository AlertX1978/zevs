"""
Patch D81: the routes of the backtest cleanup (Settings screen, "Storage" block).

* `GET  /api/storage/backtests`          what is stored, every group with count and size, the cleanup's progress
* `POST /api/storage/backtests/cleanup`  start the cleanup of the groups named (web session only; 409 while one runs)

Web only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import security
from .backtest_cleanup import REMOVE_GROUPS, CleanupBusy, CleanupService, PlanChanged


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


RemoveGroup = Literal["deleted_strategies", "stuck", "orphan_files"]


class CleanupBody(BaseModel):
    """
    The groups to remove (any non-empty subset of the three; the same name twice is read once) and, for each,
    `expected`: how many the page showed and the owner confirmed. It is only an upper bound: when the fresh plan
    holds more in a chosen group the answer is `409 plan_changed` and nothing is removed.
    """

    model_config = ConfigDict(extra="forbid")
    groups: list[RemoveGroup] = Field(min_length=1, max_length=3)
    expected: dict[RemoveGroup, int] = Field(max_length=3)

    @model_validator(mode="after")
    def _every_group_has_a_figure(self) -> CleanupBody:
        if any(g not in self.expected for g in self.groups) or any(
            n < 0 for n in self.expected.values()
        ):
            raise ValueError("expected needs a count of at least 0 for every group in groups")
        return self


def service_of(request: Request) -> CleanupService:
    return request.app.state.backtest_cleanup  # type: ignore[no-any-return]


def register_cleanup_routes(
    app: FastAPI,
    *,
    auth: Callable[..., security.Session],
    mutation: Callable[..., security.Session],
) -> None:
    @app.get("/api/storage/backtests")
    async def storage_summary(
        request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        service = service_of(request)
        doc = service.cached_summary()  # while a cleanup runs the plan is never made again
        if doc is None:
            plan = await asyncio.to_thread(service.plan)
            doc = plan.summary()
            service.store_summary(doc)
        return {**doc, "cleanup": service.status()}

    @app.post("/api/storage/backtests/cleanup", status_code=202)
    async def storage_cleanup(
        body: CleanupBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        service = service_of(request)
        try:
            return {"cleanup": await service.start(list(body.groups), dict(body.expected))}
        except CleanupBusy:
            raise HTTPException(
                409,
                detail=error_body(
                    "cleanup_running", "a cleanup is already running", cleanup=service.status()
                ),
            ) from None
        except PlanChanged as exc:
            counts = {g: exc.counts.get(g) for g in REMOVE_GROUPS if g in exc.counts}
            raise HTTPException(
                409,
                detail=error_body(
                    "plan_changed",
                    "there is more to remove than you confirmed; nothing was removed",
                    counts=counts,
                ),
            ) from None
