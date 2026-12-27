"""
Named Monitor layouts (Patch 4.1): where the panels of the Monitor page sit and how each one is
configured, saved on the server so they survive a browser change.

A layout is DATA, never code: a strictly validated JSON document (`LayoutSpec`) that the web page
turns into a grid of read-only instrument panels. Nothing here can place an order or change a
setting; the routes only store, list and delete these documents.

    GET    /api/monitor/layouts          list (login)
    GET    /api/monitor/layouts/{id}     one (login)
    POST   /api/monitor/layouts          create (login + CSRF)
    PUT    /api/monitor/layouts/{id}     rename / replace the spec / set the startup layout (login + CSRF)
    DELETE /api/monitor/layouts/{id}     delete (login + CSRF)

Mutations are audited by layout id and name only (never the spec).

Patch 5.4: every panel of the Monitor is part of a layout. A panel has an optional `kind`: absent or "chart" (the 4.1
panels, which keep instrument, interval, chart type and volume) or one of the single-instance info panels
(`INFO_KINDS`: only a place on the grid). Spec `version` 1 is the 4.1 document (charts only); version 2 may hold info
panels, each kind at most once. Old documents keep validating and keep their exact shape on the wire.

Patch D43: one more info panel kind, `history` (Position history), after `positions`. It needs no new spec version: a
layout holding it is a version 2 document, and an older platform-api would refuse it as an unknown kind.

Patch D53: one more info panel kind, `ledger` (Strategy ledger), after `events` and before `sessions`, under the same rules.

Patch D74: spec `version` 3, a finer grid: 24 columns instead of 12 and rows of 14 px instead of 42 px (so a block can be
placed and sized in fine steps). Each version is validated with its OWN limits (`LIMITS`): a version 1 or 2 document that
was stored earlier stays readable exactly as it is (it is not rewritten when it is read; the web page converts it when it
opens it and stores version 3 only when the owner saves). Version 3 adds two optional settings, both version 3 only: `fit` on
an info panel (the panel is drawn as high as its content needs, at most its height) and `compact` on the layout (vertical
gaps close by themselves; false = free placement).

Patch D77: one more block kind, `indicators` (the multi-pane chart of a strategy's indicator values). It is NOT one of
`INFO_KINDS`: it is single-instance like them, but it exists in version 3 documents only, has no `fit` (a chart has no
natural height), names no coin (it follows the Monitor's strategy and coin filter) and keeps its timeframe in the page,
not in the layout. A stored layout without it is read and written exactly as before; an older platform-api refuses a
document that holds it (the layout is then listed as unreadable).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, Literal, NamedTuple

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from . import candle_history, monitor_bars, security
from .compiler import registry

if TYPE_CHECKING:
    from .db import Database

MAX_LAYOUTS = 50
MAX_PANELS = 24
MAX_SPEC_BYTES = 32 * 1024
SPEC_VERSION = 1
KINDS_VERSION = 2  # Patch 5.4: panels may have a kind
GRID_VERSION = 3  # Patch D74: the 24-column grid, `fit` and `compact`


class Limits(NamedTuple):
    """The box a panel must fit in, for one spec version."""

    cols: int
    min_w: int
    min_h: int
    max_h: int
    max_rows: int  # y + h never exceeds this


# versions 1 and 2: 12 columns, rows of 42 px; version 3: 24 columns, rows of 14 px (the web page names the same numbers)
LEGACY_LIMITS = Limits(cols=12, min_w=2, min_h=6, max_h=60, max_rows=200)
V3_LIMITS = Limits(cols=24, min_w=4, min_h=6, max_h=180, max_rows=600)
LIMITS: dict[int, Limits] = {
    SPEC_VERSION: LEGACY_LIMITS,
    KINDS_VERSION: LEGACY_LIMITS,
    GRID_VERSION: V3_LIMITS,
}
# the current version's numbers under their old names
GRID_COLS = V3_LIMITS.cols
MAX_ROWS = V3_LIMITS.max_rows
MIN_W, MIN_H, MAX_H = V3_LIMITS.min_w, V3_LIMITS.min_h, V3_LIMITS.max_h
# the single-instance info panels of the Monitor page, in page order (the web page names the same kinds)
INFO_KINDS = (
    "deployments",
    "pnl",
    "equity",
    "decision",
    "balances",
    "positions",
    "history",
    "orders",
    "events",
    "ledger",
    "sessions",
)
InfoKind = Literal[
    "deployments",
    "pnl",
    "equity",
    "decision",
    "balances",
    "positions",
    "history",
    "orders",
    "events",
    "ledger",
    "sessions",
]

# Patch D77: the block kind of the indicator chart (kept apart from INFO_KINDS: version 3 only, no `fit`)
INDICATORS_KIND = "indicators"

# the intervals of the Monitor charts (Patch 1.1c): the live-only 1 s series plus the stored ones
# plus the longer native sizes of Patch D22
INTERVALS = (
    monitor_bars.LIVE_ONLY_INTERVAL,
    *monitor_bars.HISTORY_SERIES,
    *candle_history.LONG_INTERVALS,
)
Interval = Literal[
    "1-SECOND",
    "5-SECOND",
    "10-SECOND",
    "15-SECOND",
    "30-SECOND",
    "1-MINUTE",
    "3-MINUTE",
    "5-MINUTE",
    "15-MINUTE",
    "30-MINUTE",
    "1-HOUR",
    "4-HOUR",
    "1-DAY",
]

PANEL_ID_PATTERN = r"^[A-Za-z0-9_-]{1,16}$"
_UUID_LEN = 36


class Panel(BaseModel):
    """
    One panel and where it sits on the grid. A chart panel (`kind` absent or "chart") has an instrument
    and chart settings; an info panel (Patch 5.4) has only its kind (and, in version 3, `fit`).

    The box fields are bounded here by the widest limits of any version; the limits of the document's own version
    are checked by `LayoutSpec` (a panel does not know its version).
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=PANEL_ID_PATTERN)
    kind: Literal["chart"] | InfoKind | Literal["indicators"] | None = None
    instrument_id: str | None = Field(default=None, max_length=40)
    interval: Interval | None = None
    chart: Literal["candles", "line"] | None = None
    volume: StrictBool | None = None
    fit: StrictBool | None = None  # Patch D74 (version 3, info panels only)
    x: StrictInt = Field(ge=0, le=V3_LIMITS.cols - LEGACY_LIMITS.min_w)
    y: StrictInt = Field(ge=0, le=V3_LIMITS.max_rows - V3_LIMITS.min_h)
    w: StrictInt = Field(ge=LEGACY_LIMITS.min_w, le=V3_LIMITS.cols)
    h: StrictInt = Field(ge=V3_LIMITS.min_h, le=V3_LIMITS.max_h)

    @model_validator(mode="before")
    @classmethod
    def _no_explicit_nulls(cls, data: Any) -> Any:
        # an absent key and a null are not the same document: the web page refuses a null, so does the server
        if isinstance(data, dict) and any(
            k in data and data[k] is None
            for k in ("kind", "instrument_id", "interval", "chart", "volume", "fit")
        ):
            raise ValueError("omit a key instead of sending null")
        return data

    @field_validator("instrument_id")
    @classmethod
    def _instrument(cls, v: str | None) -> str | None:
        if v is not None and not registry.INSTRUMENT_ID_RE.fullmatch(v):
            raise ValueError("instrument_id must look like BTCUSDT-LINEAR.BYBIT")
        return v

    @model_validator(mode="after")
    def _kind_fields(self) -> Panel:
        fields = (self.instrument_id, self.interval, self.chart, self.volume)
        if self.kind in (None, "chart"):
            if any(v is None for v in fields):
                raise ValueError("a chart panel needs instrument_id, interval, chart and volume")
            if self.fit is not None:
                raise ValueError("a chart panel has no fit (it has no natural height)")
        elif self.kind == INDICATORS_KIND:
            if any(v is not None for v in fields):
                raise ValueError(
                    "an indicators panel has no instrument_id, interval, chart or volume"
                )
            if self.fit is not None:
                raise ValueError("an indicators panel has no fit (it has no natural height)")
        elif any(v is not None for v in fields):
            raise ValueError(f"a {self.kind} panel has no instrument_id, interval, chart or volume")
        return self

    @property
    def is_chart(self) -> bool:
        return self.kind in (None, "chart")

    def check_box(self, version: int) -> None:
        """The box limits of the document's version."""
        lim = LIMITS[version]
        if not lim.min_w <= self.w <= lim.cols:
            raise ValueError(f"w must be between {lim.min_w} and {lim.cols}")
        if not 0 <= self.x <= lim.cols - lim.min_w:
            raise ValueError(f"x must be between 0 and {lim.cols - lim.min_w}")
        if not lim.min_h <= self.h <= lim.max_h:
            raise ValueError(f"h must be between {lim.min_h} and {lim.max_h}")
        if self.x + self.w > lim.cols:
            raise ValueError(f"x + w must not exceed {lim.cols}")
        if self.y + self.h > lim.max_rows:
            raise ValueError(f"y + h must not exceed {lim.max_rows}")


def spec_doc(spec: LayoutSpec) -> dict[str, Any]:
    """
    The stored / returned form of a spec: a 4.1 document keeps its exact shape (no `kind`, no empty keys).
    """
    return spec.model_dump(exclude_none=True)


class LayoutSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1, 2, 3]

    @field_validator("version", mode="before")
    @classmethod
    def _plain_int_version(cls, v: Any) -> Any:
        # strict mode already refuses "2"; `true` and `2.0` would pass a Literal[1, 2, 3], a version is a plain integer
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("version must be the integer 1, 2 or 3")
        return v

    compact: StrictBool | None = None  # Patch D74 (version 3 only): absent = on
    panels: list[Panel] = Field(max_length=MAX_PANELS)

    @model_validator(mode="before")
    @classmethod
    def _no_null_compact(cls, data: Any) -> Any:
        if isinstance(data, dict) and "compact" in data and data["compact"] is None:
            raise ValueError("omit compact instead of sending null")
        return data

    @model_validator(mode="after")
    def _checks(self) -> LayoutSpec:
        ids = [p.id for p in self.panels]
        if len(set(ids)) != len(ids):
            raise ValueError("panel ids must be unique")
        for p in self.panels:
            p.check_box(self.version)
        if self.version < GRID_VERSION:
            if self.compact is not None:
                raise ValueError("compact needs version 3")
            if any(p.fit is not None for p in self.panels):
                raise ValueError("fit needs version 3")
        kinds = [p.kind for p in self.panels if not p.is_chart]
        if kinds and self.version < KINDS_VERSION:
            raise ValueError("info panels need version 2")
        if INDICATORS_KIND in kinds and self.version < GRID_VERSION:
            raise ValueError("an indicators panel needs version 3")
        if len(set(kinds)) != len(kinds):
            raise ValueError("an info panel kind can be on a layout only once")
        size = len(json.dumps(spec_doc(self), separators=(",", ":")).encode())
        if size > MAX_SPEC_BYTES:
            raise ValueError(f"layout is larger than {MAX_SPEC_BYTES} bytes")
        return self


# C0 and C1 controls, DEL and the bidirectional overrides/isolates (they make a name display as another)
_BAD_NAME_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _clean_name(v: str) -> str:
    if _BAD_NAME_CHARS.search(v):
        raise ValueError("the name must not contain control or direction-override characters")
    return v


LayoutName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64),
    AfterValidator(_clean_name),
]


class LayoutCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: LayoutName
    spec: LayoutSpec
    is_default: StrictBool = False


class LayoutUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: LayoutName | None = None
    spec: LayoutSpec | None = None
    is_default: StrictBool | None = None

    @model_validator(mode="after")
    def _something(self) -> LayoutUpdate:
        if self.name is None and self.spec is None and self.is_default is None:
            raise ValueError("send at least one of name, spec, is_default")
        return self


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


class LayoutError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


log = logging.getLogger(__name__)


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """
    A stored row as the API shows it. A row whose document is unreadable (not JSON, or no longer valid)
    is NOT an error: it is returned with `"spec": null, "invalid": true` so it can still be listed and
    deleted (or repaired by saving a new spec over it).
    """
    try:
        spec: Any = spec_doc(LayoutSpec.model_validate(json.loads(row["spec_json"])))
        invalid = False
    except (
        ValueError,
        RecursionError,
    ):  # JSON/validation errors; a hand-edited deep document recurses
        log.warning("monitor layout %s has an unreadable document", row["id"])
        spec, invalid = None, True
    return {
        "id": row["id"],
        "name": row["name"],
        "is_default": bool(row["is_default"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "spec": spec,
        "invalid": invalid,
    }


class LayoutStore:
    """
    The `monitor_layouts` table. Every statement is parameterised; the table is created with
    `CREATE TABLE IF NOT EXISTS` in db.py's SCHEMA (additive, idempotent: an old database simply gains it).
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    def list_all(self) -> list[dict[str, Any]]:
        rows = self.db.all("SELECT * FROM monitor_layouts ORDER BY name COLLATE NOCASE")
        return [_public(r) for r in rows]

    def get(self, layout_id: str) -> dict[str, Any] | None:
        if len(layout_id) != _UUID_LEN:
            return None
        row = self.db.one("SELECT * FROM monitor_layouts WHERE id=?", (layout_id,))
        return _public(row) if row else None

    def name_of(self, layout_id: str) -> str | None:
        if len(layout_id) != _UUID_LEN:
            return None
        row = self.db.one("SELECT name FROM monitor_layouts WHERE id=?", (layout_id,))
        return row["name"] if row else None

    def create(self, name: str, spec: LayoutSpec, *, is_default: bool) -> dict[str, Any]:
        with self.db._lock:
            return self._create(name, spec, is_default=is_default)

    def _create(self, name: str, spec: LayoutSpec, *, is_default: bool) -> dict[str, Any]:
        now = time.time()
        layout_id = str(uuid.uuid4())
        text = json.dumps(spec_doc(spec), separators=(",", ":"))
        try:
            # the count check and the insert are one statement, so two requests cannot pass the limit together
            added = self.db.execute(
                "INSERT INTO monitor_layouts (id, name, spec_json, is_default, created_at, updated_at) "
                "SELECT ?,?,?,0,?,? WHERE (SELECT COUNT(*) FROM monitor_layouts) < ?",
                (layout_id, name, text, now, now, MAX_LAYOUTS),
            )
        except sqlite3.IntegrityError:
            raise LayoutError(
                409, "layout_name_taken", f"A layout named {name!r} already exists"
            ) from None
        if added == 0:
            raise LayoutError(409, "layout_limit", f"At most {MAX_LAYOUTS} layouts can be saved")
        if is_default:
            self._make_default(layout_id)
        created = self.get(layout_id)
        assert created is not None
        return created

    def update(
        self, layout_id: str, *, name: str | None, spec: LayoutSpec | None, is_default: bool | None
    ) -> dict[str, Any]:
        with self.db._lock:
            return self._update(layout_id, name=name, spec=spec, is_default=is_default)

    def _update(
        self, layout_id: str, *, name: str | None, spec: LayoutSpec | None, is_default: bool | None
    ) -> dict[str, Any]:
        if self.name_of(layout_id) is None:
            raise LayoutError(404, "not_found", "No such layout")
        try:
            if name is not None:
                self.db.execute(
                    "UPDATE monitor_layouts SET name=?, updated_at=? WHERE id=?",
                    (name, time.time(), layout_id),
                )
            if spec is not None:
                self.db.execute(
                    "UPDATE monitor_layouts SET spec_json=?, updated_at=? WHERE id=?",
                    (json.dumps(spec_doc(spec), separators=(",", ":")), time.time(), layout_id),
                )
        except sqlite3.IntegrityError:
            raise LayoutError(
                409, "layout_name_taken", f"A layout named {name!r} already exists"
            ) from None
        if is_default is True:
            self._make_default(layout_id)
        elif is_default is False:
            self.db.execute("UPDATE monitor_layouts SET is_default=0 WHERE id=?", (layout_id,))
        updated = self.get(layout_id)
        if updated is None:  # deleted by a concurrent request
            raise LayoutError(404, "not_found", "No such layout")
        return updated

    def delete(self, layout_id: str) -> bool:
        if len(layout_id) != _UUID_LEN:
            return False
        return self.db.execute("DELETE FROM monitor_layouts WHERE id=?", (layout_id,)) > 0

    def _make_default(self, layout_id: str) -> None:
        # one statement: exactly this layout is the startup layout afterwards
        self.db.execute("UPDATE monitor_layouts SET is_default = (id = ?)", (layout_id,))


def register_layout_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., security.Session],
    mutation: Callable[..., security.Session],
) -> None:
    """
    Register the routes (the callables are the application's own helpers; this module does not
    import `main`).
    """

    def store(request: Request) -> LayoutStore:
        return LayoutStore(get_state(request).db)

    def fail(exc: LayoutError) -> HTTPException:
        return HTTPException(exc.status, detail=error_body(exc.code, str(exc)))

    def not_found() -> HTTPException:
        return HTTPException(404, detail=error_body("not_found", "No such layout"))

    @app.get("/api/monitor/layouts")
    async def list_layouts(request: Request, _: security.Session = Depends(auth)) -> dict[str, Any]:
        return {"layouts": store(request).list_all(), "max_layouts": MAX_LAYOUTS}

    @app.get("/api/monitor/layouts/{layout_id}")
    async def get_layout(
        layout_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        found = store(request).get(layout_id)
        if found is None:
            raise not_found()
        return found

    @app.post("/api/monitor/layouts", status_code=201)
    async def create_layout(
        body: LayoutCreate, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        try:
            created = store(request).create(body.name, body.spec, is_default=body.is_default)
        except LayoutError as exc:
            raise fail(exc) from None
        get_state(request).db.audit(
            "user", "monitor_layout_create", {"layout_id": created["id"], "name": created["name"]}
        )
        return created

    @app.put("/api/monitor/layouts/{layout_id}")
    async def update_layout(
        layout_id: str,
        body: LayoutUpdate,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        try:
            updated = store(request).update(
                layout_id, name=body.name, spec=body.spec, is_default=body.is_default
            )
        except LayoutError as exc:
            raise fail(exc) from None
        get_state(request).db.audit(
            "user", "monitor_layout_update", {"layout_id": updated["id"], "name": updated["name"]}
        )
        return updated

    @app.delete("/api/monitor/layouts/{layout_id}", status_code=204)
    async def delete_layout(
        layout_id: str, request: Request, _: security.Session = Depends(mutation)
    ) -> Response:
        name = store(request).name_of(layout_id)
        if name is None or not store(request).delete(layout_id):
            raise not_found()
        get_state(request).db.audit(
            "user", "monitor_layout_delete", {"layout_id": layout_id, "name": name}
        )
        return Response(status_code=204)
