"""
Layouts of the Monitor's strategy tabs (Patch D75): where the blocks sit on the page of ONE deployed strategy.

Every deployed strategy has its own tab on the Monitor. A tab is drawn on the same 24-column grid as the "All" tab
(see `layouts.py`), but its blocks show that strategy only. This module stores the layout of a strategy tab:

* one layout per PLATFORM strategy id (the uuid of the strategy, which is the same for every version and every
  redeploy, and for the Demo and the Mainnet node), and
* one SHARED layout, used by every strategy that has no layout of its own ("save for all strategies").

The table is new (`monitor_tab_layouts`); the named layouts of the "All" tab (`monitor_layouts`) are not touched.

    GET    /api/monitor/tab-layouts/{strategy_id}   the strategy's own layout, the shared one and how many own layouts exist (login)
    PUT    /api/monitor/tab-layouts/{strategy_id}   store the strategy's own layout (login + CSRF)
    DELETE /api/monitor/tab-layouts/{strategy_id}   remove the strategy's own layout: "use the shared layout" (login + CSRF)
    PUT    /api/monitor/tab-layouts/shared          store the shared layout, optionally in the same step removing every own layout (login + CSRF)
    DELETE /api/monitor/tab-layouts/shared          remove the shared layout, back to the generated default; own layouts stay (login + CSRF)

A layout is DATA, never code: a strictly validated JSON document (`TabSpec`). A chart panel names no coin (the same
layout must fit every strategy): it names a `slot`, the position of the coin in the deployment (0 = its first coin).
Mutations are audited by strategy id only (never the document). Nothing here can place an order or change a setting.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from . import security
from .layouts import (
    LIMITS,
    MAX_PANELS,
    MAX_SPEC_BYTES,
    PANEL_ID_PATTERN,
    V3_LIMITS,
    Interval,
    error_body,
)

if TYPE_CHECKING:
    from .db import Database

log = logging.getLogger(__name__)

TAB_VERSION = 1
MAX_STRATEGY_LAYOUTS = 200  # layouts of their own; the shared layout does not count
MAX_SLOT = 19  # a deployment has at most 20 coins
SHARED = "shared"  # the key of the shared layout (a strategy id is a 36-character uuid, so they never meet)

# the blocks a strategy tab can hold, in page order. A block kind is added here (and in the web page) when one is built;
# the chart of a strategy's indicators (Patch D77) is the `indicators` block, which names a coin slot like a chart. Not offered because the data is the whole account's or is a paged
# list of the whole session: equity, balances, ledger, sessions.
TAB_INFO_KINDS = ("deployments", "pnl", "decision", "positions", "history", "orders", "events")
TabInfoKind = Literal["deployments", "pnl", "decision", "positions", "history", "orders", "events"]

_STRATEGY_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_LIM = LIMITS[3]


class TabPanel(BaseModel):
    """
    One block and where it sits. A chart (`kind` "chart") has a `slot`, an interval, a chart type and volume; an
    `indicators` block (Patch D77) has only a `slot` (the coin it charts); an info block has only its kind and `fit`
    (the block is as high as its content needs, at most `h`; absent = on).
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=PANEL_ID_PATTERN)
    kind: Literal["chart", "indicators"] | TabInfoKind
    slot: StrictInt | None = Field(default=None, ge=0, le=MAX_SLOT)
    interval: Interval | None = None
    chart: Literal["candles", "line"] | None = None
    volume: StrictBool | None = None
    fit: StrictBool | None = None
    x: StrictInt = Field(ge=0, le=V3_LIMITS.cols - V3_LIMITS.min_w)
    y: StrictInt = Field(ge=0, le=V3_LIMITS.max_rows - V3_LIMITS.min_h)
    w: StrictInt = Field(ge=V3_LIMITS.min_w, le=V3_LIMITS.cols)
    h: StrictInt = Field(ge=V3_LIMITS.min_h, le=V3_LIMITS.max_h)

    @model_validator(mode="before")
    @classmethod
    def _no_explicit_nulls(cls, data: Any) -> Any:
        # an absent key and a null are not the same document: the web page refuses a null, so does the server
        if isinstance(data, dict) and any(
            k in data and data[k] is None for k in ("slot", "interval", "chart", "volume", "fit")
        ):
            raise ValueError("omit a key instead of sending null")
        return data

    @model_validator(mode="after")
    def _kind_fields(self) -> TabPanel:
        chart_fields = (self.slot, self.interval, self.chart, self.volume)
        if self.kind == "chart":
            if any(v is None for v in chart_fields):
                raise ValueError("a chart block needs slot, interval, chart and volume")
            if self.fit is not None:
                raise ValueError("a chart block has no fit (it has no natural height)")
        elif self.kind == "indicators":
            if self.slot is None:
                raise ValueError("an indicators block needs a slot")
            if any(v is not None for v in (self.interval, self.chart, self.volume)):
                raise ValueError("an indicators block has no interval, chart or volume")
            if self.fit is not None:
                raise ValueError("an indicators block has no fit (it has no natural height)")
        elif any(v is not None for v in chart_fields):
            raise ValueError(f"a {self.kind} block has no slot, interval, chart or volume")
        if self.x + self.w > _LIM.cols:
            raise ValueError(f"x + w must not exceed {_LIM.cols}")
        if self.y + self.h > _LIM.max_rows:
            raise ValueError(f"y + h must not exceed {_LIM.max_rows}")
        return self


class TabSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    compact: StrictBool | None = None  # absent = on
    panels: list[TabPanel] = Field(max_length=MAX_PANELS)

    @model_validator(mode="before")
    @classmethod
    def _checks_before(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "compact" in data and data["compact"] is None:
                raise ValueError("omit compact instead of sending null")
            v = data.get("version")
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError("version must be the integer 1")
        return data

    @model_validator(mode="after")
    def _checks(self) -> TabSpec:
        ids = [p.id for p in self.panels]
        if len(set(ids)) != len(ids):
            raise ValueError("block ids must be unique")
        kinds = [p.kind for p in self.panels if p.kind not in ("chart", "indicators")]
        if len(set(kinds)) != len(kinds):
            raise ValueError("a block kind can be on a layout only once")
        slots = [p.slot for p in self.panels if p.kind == "indicators"]
        if len(set(slots)) != len(slots):
            raise ValueError("a coin can have only one indicators block")
        if len(json.dumps(spec_doc(self), separators=(",", ":")).encode()) > MAX_SPEC_BYTES:
            raise ValueError(f"layout is larger than {MAX_SPEC_BYTES} bytes")
        return self


def spec_doc(spec: TabSpec) -> dict[str, Any]:
    """
    The stored / returned form: keys that are absent stay absent.
    """
    return spec.model_dump(exclude_none=True)


class TabLayoutPut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: TabSpec


class SharedLayoutPut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: TabSpec
    # also remove the layout of every strategy that has one of its own, so that every strategy really shows this one
    replace_own: StrictBool = False


class TabLayoutError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _public(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    A stored row as the API shows it; a row whose document is unreadable is returned with `"spec": null,
    "invalid": true` (never an error), so it can be replaced by saving over it.
    """
    if row is None:
        return None
    try:
        spec: Any = spec_doc(TabSpec.model_validate(json.loads(row["spec_json"])))
        invalid = False
    except (ValueError, RecursionError):
        log.warning("monitor tab layout %s has an unreadable document", row["scope"])
        spec, invalid = None, True
    return {"spec": spec, "invalid": invalid, "updated_at": row["updated_at"]}


class TabLayoutStore:
    """
    The `monitor_tab_layouts` table (key `scope`: a strategy id or `shared`). Every statement is parameterised; the
    table is created with `CREATE TABLE IF NOT EXISTS` in db.py's SCHEMA (additive: an old database simply gains it).
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def valid_id(strategy_id: str) -> bool:
        return isinstance(strategy_id, str) and bool(_STRATEGY_ID_RE.fullmatch(strategy_id))

    def own_count(self) -> int:
        row = self.db.one(
            "SELECT COUNT(*) AS n FROM monitor_tab_layouts WHERE scope != ?", (SHARED,)
        )
        return int(row["n"]) if row else 0

    def get(self, strategy_id: str) -> dict[str, Any]:
        own = self.db.one("SELECT * FROM monitor_tab_layouts WHERE scope=?", (strategy_id,))
        shared = self.db.one("SELECT * FROM monitor_tab_layouts WHERE scope=?", (SHARED,))
        return {
            "strategy_id": strategy_id,
            "own": _public(own),
            "shared": _public(shared),
            "own_count": self.own_count(),
            "max_own_layouts": MAX_STRATEGY_LAYOUTS,
        }

    def shared(self) -> dict[str, Any] | None:
        return _public(self.db.one("SELECT * FROM monitor_tab_layouts WHERE scope=?", (SHARED,)))

    def put_own(self, strategy_id: str, spec: TabSpec) -> None:
        text = json.dumps(spec_doc(spec), separators=(",", ":"))
        with self.db._lock:
            if self.db.one("SELECT 1 AS x FROM strategies WHERE id=?", (strategy_id,)) is None:
                raise TabLayoutError(404, "strategy_not_found", "No such strategy")
            exists = self.db.one(
                "SELECT 1 AS x FROM monitor_tab_layouts WHERE scope=?", (strategy_id,)
            )
            if exists is None and self.own_count() >= MAX_STRATEGY_LAYOUTS:
                raise TabLayoutError(
                    409,
                    "layout_limit",
                    f"At most {MAX_STRATEGY_LAYOUTS} strategies can have a layout of their own. "
                    "Use the shared layout for this one, or remove another strategy's own layout first.",
                )
            self._upsert(strategy_id, text)

    def delete_own(self, strategy_id: str) -> bool:
        return self.db.execute("DELETE FROM monitor_tab_layouts WHERE scope=?", (strategy_id,)) > 0

    def delete_shared(self) -> bool:
        """
        Remove the shared layout (the strategies without one of their own then show the generated default). The
        own layouts are not touched.
        """
        return self.db.execute("DELETE FROM monitor_tab_layouts WHERE scope=?", (SHARED,)) > 0

    def put_shared(self, spec: TabSpec, *, replace_own: bool) -> int:
        """
        Store the shared layout; with `replace_own` every strategy's own layout is removed in the same
        transaction. Returns how many own layouts were removed.
        """
        text = json.dumps(spec_doc(spec), separators=(",", ":"))
        with self.db.transaction():
            self._upsert(SHARED, text)
            if not replace_own:
                return 0
            return self.db.execute("DELETE FROM monitor_tab_layouts WHERE scope != ?", (SHARED,))

    def _upsert(self, scope: str, text: str) -> None:
        self.db.execute(
            "INSERT INTO monitor_tab_layouts (scope, spec_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(scope) DO UPDATE SET spec_json=excluded.spec_json, updated_at=excluded.updated_at",
            (scope, text, time.time()),
        )


def register_tab_layout_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., security.Session],
    mutation: Callable[..., security.Session],
) -> None:
    """
    Register the routes (the callables are the application's own helpers; this module does not import `main`).
    """

    def store(request: Request) -> TabLayoutStore:
        return TabLayoutStore(get_state(request).db)

    def not_found() -> HTTPException:
        return HTTPException(404, detail=error_body("not_found", "No such strategy layout"))

    def checked(strategy_id: str) -> str:
        if not TabLayoutStore.valid_id(strategy_id):
            raise not_found()
        return strategy_id

    # the shared layout is registered first: its name is not a strategy id, but a route must not shadow it
    @app.put("/api/monitor/tab-layouts/shared")
    async def put_shared(
        body: SharedLayoutPut, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        removed = store(request).put_shared(body.spec, replace_own=body.replace_own)
        get_state(request).db.audit(
            "user",
            "monitor_tab_layout_shared",
            {"replace_own": body.replace_own, "removed_own": removed},
        )
        return {
            "shared": store(request).shared(),
            "removed_own": removed,
            "own_count": store(request).own_count(),
        }

    @app.delete("/api/monitor/tab-layouts/shared", status_code=204)
    async def delete_shared(request: Request, _: security.Session = Depends(mutation)) -> Response:
        if not store(request).delete_shared():
            raise not_found()
        get_state(request).db.audit("user", "monitor_tab_layout_shared_delete", {})
        return Response(status_code=204)

    @app.get("/api/monitor/tab-layouts/{strategy_id}")
    async def get_tab_layout(
        strategy_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        return store(request).get(checked(strategy_id))

    @app.put("/api/monitor/tab-layouts/{strategy_id}")
    async def put_tab_layout(
        strategy_id: str,
        body: TabLayoutPut,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        try:
            store(request).put_own(checked(strategy_id), body.spec)
        except TabLayoutError as exc:
            raise HTTPException(exc.status, detail=error_body(exc.code, str(exc))) from None
        get_state(request).db.audit("user", "monitor_tab_layout_save", {"strategy_id": strategy_id})
        return store(request).get(strategy_id)

    @app.delete("/api/monitor/tab-layouts/{strategy_id}", status_code=204)
    async def delete_tab_layout(
        strategy_id: str, request: Request, _: security.Session = Depends(mutation)
    ) -> Response:
        if not store(request).delete_own(checked(strategy_id)):
            raise not_found()
        get_state(request).db.audit(
            "user", "monitor_tab_layout_delete", {"strategy_id": strategy_id}
        )
        return Response(status_code=204)
