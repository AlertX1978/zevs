"""
`GET /api/candles/history` (Patch D22): closed candles with automatic gap fill for the Monitor charts.
The logic is in `candle_history`. Login required, read-only (GET).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request

from . import candle_history, chart_forecast, monitor_bars, security
from .compiler import registry


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


LOG = logging.getLogger("candle_routes")
MAX_TIME = 4_102_444_800  # year 2100: a sanity bound for the `start` / `end` seconds


def register_candle_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., security.Session],
    live_kronos_active: Callable[[Any], Awaitable[bool]] | None = None,
) -> None:
    cache = candle_history.KlineCache()
    slots = asyncio.Semaphore(candle_history.MAX_FILLS)
    charts: dict[int, chart_forecast.ChartForecaster] = {}  # one per ForecastService (per app)

    @app.get("/api/candles/history")
    async def candles_history(
        request: Request,
        instrument_id: str,
        interval: str,
        start: int | None = Query(None, ge=0, le=MAX_TIME),
        end: int | None = Query(None, ge=0, le=MAX_TIME),
        limit: int = Query(candle_history.MAX_CANDLES, ge=1, le=candle_history.MAX_CANDLES),
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        """
        Closed candles of a native interval; gaps of the catalog are filled from Bybit's public klines.
        """
        st = get_state(request)
        if not registry.INSTRUMENT_ID_RE.fullmatch(instrument_id):
            raise HTTPException(
                422,
                detail=error_body(
                    "bad_instrument", "instrument_id must look like BTCUSDT-LINEAR.BYBIT"
                ),
            )
        if interval not in candle_history.NATIVE_INTERVALS:
            raise HTTPException(
                422,
                detail=error_body(
                    "bad_interval",
                    f"interval must be one of {', '.join(candle_history.NATIVE_INTERVALS)}",
                ),
            )
        if start is not None and end is not None and start > end:
            raise HTTPException(422, detail=error_body("bad_range", "start must not be after end"))
        # an instrument the (synced) registry does not know costs no Bybit call; an empty registry knows nothing yet
        unknown = (
            st.db.instrument_get(instrument_id) is None
            and st.db.instruments_summary().get("total", 0) > 0
        )
        try:
            return await candle_history.history(
                catalog_dir=st.config.catalog_dir,
                http=st.http,
                cache=cache,
                slots=slots,
                instrument_id=instrument_id,
                interval=interval,
                start=start,
                end=end,
                limit=limit,
                unknown_instrument=unknown,
            )
        except monitor_bars.BarsBusy as exc:
            raise HTTPException(
                503, detail=error_body("catalog_busy", str(exc)), headers={"Retry-After": "2"}
            ) from None
        except Exception:
            raise HTTPException(
                503, detail=error_body("catalog_unavailable", "the data catalog could not be read")
            ) from None

    @app.get("/api/forecast/chart")
    async def forecast_chart(
        request: Request,
        instrument_id: str,
        interval: str,
        lookback: int = Query(chart_forecast.DEFAULT_LOOKBACK),
        horizon: int = Query(chart_forecast.DEFAULT_HORIZON),
        samples: int = Query(chart_forecast.DEFAULT_SAMPLES),
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        """
        Patch 5.4: Kronos ghost candles for a Monitor chart (closed bars only, cached per closed bar).
        """
        st = get_state(request)
        if st.forecasts is None:
            raise HTTPException(
                503,
                detail=error_body(
                    "forecaster_unavailable",
                    "the forecast service is not available",
                    command=chart_forecast.START_COMMAND,
                ),
            )
        svc = st.forecasts
        chart = charts.get(id(svc))
        if chart is None:
            charts.clear()
            guard = None
            if live_kronos_active is not None:

                async def guard() -> bool:
                    return await live_kronos_active(st)

            chart = charts[id(svc)] = chart_forecast.ChartForecaster(svc, live_kronos_active=guard)
        unknown = (
            registry.INSTRUMENT_ID_RE.fullmatch(instrument_id) is not None
            and st.db.instrument_get(instrument_id) is None
            and st.db.instruments_summary().get("total", 0) > 0
        )
        try:
            return await chart.get(
                catalog_dir=st.config.catalog_dir,
                http=st.http,
                kline_cache=cache,
                slots=slots,
                unknown_instrument=unknown,
                instrument_id=instrument_id,
                interval=interval,
                lookback=lookback,
                horizon=horizon,
                samples=samples,
            )
        except chart_forecast.ChartError as exc:
            headers = {"Retry-After": "5"} if exc.status == 503 else None
            raise HTTPException(
                exc.status, detail=error_body(exc.code, exc.message, **exc.extra), headers=headers
            ) from None
        except Exception:
            LOG.exception("forecast chart failed")
            raise HTTPException(
                503,
                detail=error_body("forecast_failed", "the forecast could not be produced"),
                headers={"Retry-After": "5"},
            ) from None
