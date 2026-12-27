"""
Routes of the synchronized instrument registry (Patch 1.2).

* `GET  /api/instruments`            search + filters (the reusable picker)
* `GET  /api/instruments/{id}`       one instrument with its synced limits
* `GET  /api/instruments/sync`       sync status
* `POST /api/instruments/sync`       "Sync now" (session + CSRF like every other POST), 202
* `PUT  /api/instruments/favorites`  star / unstar an instrument

Reads need the session; the two writes need the CSRF header and the Host/Origin allowlist.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from . import instruments_sync, security
from .compiler import registry as compiler_registry
from .downloader import CATEGORY

MAX_LIMIT = 1000


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


class FavoriteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument_id: str = Field(max_length=60)
    favorite: bool


def register_instrument_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., security.Session],
    mutation: Callable[..., security.Session],
) -> None:
    @app.get("/api/instruments")
    async def list_instruments(
        request: Request,
        product: str = "",
        quote: str = "",
        status: str = "",
        min_turnover: float = Query(default=0, ge=0),
        q: str = "",
        favorites: bool = False,
        sort: str = "turnover",
        limit: int = 200,
        offset: int = 0,
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        st = get_state(request)
        product = product.strip().upper()
        if product and product not in CATEGORY:
            raise HTTPException(
                422,
                detail=error_body("bad_product", f"product must be one of {', '.join(CATEGORY)}"),
            )
        if sort not in ("turnover", "symbol"):
            raise HTTPException(
                422, detail=error_body("bad_sort", "sort must be turnover or symbol")
            )
        if not 1 <= limit <= MAX_LIMIT or offset < 0:
            raise HTTPException(
                422, detail=error_body("bad_page", f"limit is 1..{MAX_LIMIT}, offset >= 0")
            )
        favorite_ids = instruments_sync.favorites(st.db)
        rows, total = st.db.instruments_list(
            product=product or None,
            quote=quote.strip().upper() or None,
            status=status.strip() or None,
            min_turnover=float(min_turnover),
            query=q.strip()[:40],
            only=favorite_ids if favorites else None,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        quotes = st.db.all(
            "SELECT DISTINCT quote_coin FROM instruments WHERE quote_coin<>'' "
            + ("AND product=? " if product else "")
            + "ORDER BY quote_coin",
            (product,) if product else (),
        )
        fav = set(favorite_ids)
        return {
            "instruments": [instruments_sync.public_row(r, fav) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
            "quote_coins": [r["quote_coin"] for r in quotes],
            "sync": st.instruments.status(),
        }

    @app.get("/api/instruments/sync")
    async def sync_status(request: Request, _: security.Session = Depends(auth)) -> dict[str, Any]:
        return get_state(request).instruments.status()

    @app.post("/api/instruments/sync", status_code=202)
    async def sync_now(request: Request, _: security.Session = Depends(mutation)) -> dict[str, Any]:
        """
        Start a registry sync in the background; poll `GET /api/instruments/sync`.
        """
        st = get_state(request)
        registry = st.instruments
        if registry.running:
            raise HTTPException(409, detail=error_body("sync_running", "a sync is already running"))
        wait = registry.cooldown_left(time.time())
        if wait > 0:
            raise HTTPException(
                429,
                detail=error_body(
                    "sync_cooldown",
                    f"the registry was synchronised moments ago; try again in {int(wait) + 1} s",
                ),
                headers={"Retry-After": str(int(wait) + 1)},
            )
        registry.start_background()
        st.db.audit("user", "instruments_sync", {"trigger": "manual"})
        return {**registry.status(), "started": True}

    @app.put("/api/instruments/favorites")
    async def put_favorite(
        body: FavoriteBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = get_state(request)
        if not compiler_registry.INSTRUMENT_ID_RE.fullmatch(body.instrument_id):
            raise HTTPException(
                422,
                detail=error_body(
                    "bad_instrument", "instrument_id must look like BTCUSDT-LINEAR.BYBIT"
                ),
            )
        try:
            favorite_ids = instruments_sync.set_favorite(st.db, body.instrument_id, body.favorite)
        except ValueError as exc:
            raise HTTPException(422, detail=error_body("too_many_favorites", str(exc))) from None
        return {"favorites": favorite_ids}

    @app.get("/api/instruments/{instrument_id}")
    async def get_instrument(
        instrument_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = get_state(request)
        if not compiler_registry.INSTRUMENT_ID_RE.fullmatch(instrument_id):
            raise HTTPException(
                422,
                detail=error_body(
                    "bad_instrument", "instrument_id must look like BTCUSDT-LINEAR.BYBIT"
                ),
            )
        row = st.db.instrument_get(instrument_id)
        if row is None:
            raise HTTPException(
                404, detail=error_body("not_found", f"{instrument_id} is not in the registry")
            )
        return instruments_sync.public_row(row, set(instruments_sync.favorites(st.db)))
