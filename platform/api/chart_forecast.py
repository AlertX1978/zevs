"""
Patch 5.4: Kronos "ghost candles" for the Monitor charts - `GET /api/forecast/chart`.

The Monitor asks, per chart card whose Forecast toggle is on, for the predicted candles that follow the last
CLOSED real candle of the chart's coin and interval. This module is the whole server side:

* **Input = closed bars only.** The candles are read exactly like the Monitor history (`candle_history`:
  catalog first, Bybit gap fill under the D22 budgets). The history only returns bars that have closed, the
  forming bar is never part of the input, and the forecast is anchored to the LAST closed bar (5.2a look-ahead
  rule: bars up to and including the anchor, nothing after). The last `lookback` closed bars must be
  consecutive and end at the newest closed bar of the interval; otherwise the answer is a state, not a guess.
* **Cache.** Full forecasts (every predicted candle) live in the 5.3 forecast cache file in a second table,
  under the 5.3 key scheme (`forecast_prep.make_key`: model pin, bar type, anchor bar, lookback, horizon,
  samples, seed and a digest of the window). Any repeat request on the same closed bar is a cache read with
  no forecaster call, so a chart is refreshed at most once per newly closed bar of its interval.
* **Live strategies come first.** The forecaster computes one forecast at a time and has no priorities, so
  the Monitor stays out of the way instead of queueing: (1) a Monitor forecast has a cost cap (by the 5.2a
  estimate), (2) ONE Monitor forecast runs at a time over the whole API and one per (instrument, interval,
  params); everything else gets `state: "busy"` at once, nothing waits in a queue, (3) while a deployed
  strategy has a Kronos block the Monitor does not START a forecast in the first seconds of a minute (when
  bar closes happen and the node asks), (4) a busy / timeout answer from the forecaster pauses all Monitor
  forecasts for a while, (5) a short timeout.
* **Never a 500.** Forecaster off or not answering: `503 forecaster_unavailable` (the `command` field is kept with a neutral value);
  catalog problems: `503 catalog_busy` / `catalog_unavailable`; a damaged cache file is reset (`503
  forecast_cache_error`, try again).
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from . import candle_history, monitor_bars
from . import forecast_prep as fp
from .compiler import registry
from .compiler.kronos import (
    DEFAULT_SEED,
    MAX_CONTEXT,
    MAX_HORIZON,
    MAX_LOOKBACK,
    MAX_SAMPLES,
)
from .forecast_service import ForecastService
from .forecaster_client import (
    ForecasterClient,
    ForecasterError,
    answer_matches_pin,
    engine_of,
    estimate_seconds,
    summarize,
)

LOG = logging.getLogger("chart_forecast")

MIN_LOOKBACK = 16
DEFAULT_LOOKBACK = 256
DEFAULT_HORIZON = 20
DEFAULT_SAMPLES = 1
SEED = DEFAULT_SEED  # fixed: the same bar always gives the same ghost candles
MAX_ESTIMATED_SECONDS = (
    10.0  # a Monitor forecast dearer than this (5.2a estimate) is refused with 422
)
CALL_TIMEOUT_S = 25.0  # the forecaster has this long for one Monitor forecast
RETRY_AFTER_S = 5  # what a busy answer tells the page to wait
BACKOFF_S = (
    15.0  # no Monitor forecast is started this long after the forecaster said busy / timed out
)
LIVE_GUARD_S = (
    15.0  # while a Kronos strategy runs: no new Monitor forecast in the first seconds of a minute
)
GLOBAL_SLOTS = 1  # Monitor forecasts computing at the same time, over the whole API
# Patch D73: the forecaster starts with the lab, so there is no command to run. The payload field `command` is kept
# (an older web tab still shows it after "Start it with") with this neutral value.
START_COMMAND = "nothing: it starts with the lab by itself"

Rows = list[tuple[int, float, float, float, float, float]]


class ChartError(Exception):
    """
    An HTTP error answer (`status`, API error `code`, `message`, extra fields).
    """

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra


def validate(instrument_id: str, interval: str, lookback: int, horizon: int, samples: int) -> None:
    """
    Strict input checks beyond the query ranges; raises `ChartError(422, ...)`.
    """
    if not registry.INSTRUMENT_ID_RE.fullmatch(instrument_id):
        raise ChartError(422, "bad_instrument", "instrument_id must look like BTCUSDT-LINEAR.BYBIT")
    if interval not in candle_history.NATIVE_INTERVALS:
        raise ChartError(
            422,
            "bad_interval",
            "forecasts need a candle interval of 1 minute or more: "
            f"{', '.join(candle_history.NATIVE_INTERVALS)}",
        )
    if not MIN_LOOKBACK <= lookback <= MAX_LOOKBACK:
        raise ChartError(
            422, "bad_lookback", f"lookback must be {MIN_LOOKBACK}-{MAX_LOOKBACK} candles"
        )
    if not 1 <= horizon <= MAX_HORIZON:
        raise ChartError(422, "bad_horizon", f"horizon must be 1-{MAX_HORIZON} candles")
    if not 1 <= samples <= MAX_SAMPLES:
        raise ChartError(422, "bad_samples", f"samples must be 1-{MAX_SAMPLES}")
    if lookback + horizon > MAX_CONTEXT:
        raise ChartError(
            422,
            "bad_context",
            f"lookback + horizon must be at most {MAX_CONTEXT} (the model's context); "
            f"got {lookback} + {horizon}",
        )
    cost = estimate_seconds(lookback, horizon, samples)
    if cost > MAX_ESTIMATED_SECONDS:
        raise ChartError(
            422,
            "too_expensive",
            f"this forecast would take about {cost:.0f} s on the forecaster; the Monitor allows at "
            f"most {MAX_ESTIMATED_SECONDS:.0f} s (shorter lookback / horizon or fewer samples)",
        )


def check_steps(response: dict[str, Any], horizon: int) -> None:
    """
    Every predicted candle (finite, positive prices, finite volume) and every quantile row must be sound before
    anything is cached: `summarize` only checks the aggregates. Raises `ForecasterError("bad_response")`.
    """
    bad = ForecasterError("bad_response", "the forecast answer holds an unusable candle")
    try:
        for p in response["predicted"]:
            prices = [float(p[k]) for k in ("open", "high", "low", "close")]
            if not all(math.isfinite(v) and v > 0 for v in prices) or not math.isfinite(
                float(p["volume"])
            ):
                raise bad
        quantiles = response.get("quantiles")
        if quantiles is not None:
            if len(quantiles) != horizon:
                raise bad
            for q in quantiles:
                if not all(math.isfinite(float(q[k])) for k in ("p10", "p50", "p90")):
                    raise bad
    except (KeyError, TypeError, ValueError):
        raise bad from None


def unavailable(health: dict[str, Any]) -> ChartError:
    why = health.get("message") or "no answer"
    return ChartError(
        503,
        "forecaster_unavailable",
        f"The Kronos forecaster is not running or not reachable ({why}). It starts with the lab by "
        "itself, so it may still be starting: try again in a minute.",
        command=START_COMMAND,
        forecaster={"reachable": False, "message": health.get("message") or ""},
    )


def model_doc(pin: dict[str, Any]) -> dict[str, Any]:
    """
    What the panel shows of the model pin (`/info`).
    """
    rev = str(pin.get("revision") or "")
    return {
        "name": pin.get("model"),
        "revision": rev[:12],
        "tokenizer": pin.get("tokenizer"),
        "kronos_commit": str(pin.get("kronos_commit") or "")[:12],
        "torch": pin.get("torch_version"),
        "code_version": pin.get("code_version"),
        "engine": engine_of(pin),
    }


class ChartForecaster:
    """
    One per API process (created by the route on first use; it holds the in-flight set, the slot count and the back-off).
    """

    def __init__(
        self,
        svc: ForecastService,
        *,
        live_kronos_active: Callable[[], Awaitable[bool]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.svc = svc
        self.live_kronos_active = live_kronos_active
        self.clock = clock or (lambda: time.time())
        self._inflight: set[tuple[str, str, int, int, int]] = set()
        self._running = 0
        self._backoff_until = 0.0
        self._monotonic: Callable[[], float] = lambda: time.monotonic()

    # ---- answers ------------------------------------------------------------------------------
    @staticmethod
    def _busy(base: dict[str, Any], reason: str, message: str) -> dict[str, Any]:
        return {
            **base,
            "state": "busy",
            "reason": reason,
            "message": message,
            "retry_after": RETRY_AFTER_S,
        }

    def _client(self) -> ForecasterClient:
        """
        A client with the Monitor's short timeout (same URL and token as the service's).
        """
        src = self.svc.client
        return ForecasterClient(src.url, src.token, timeout_s=CALL_TIMEOUT_S)

    async def _live_guard(self, now: float, seconds: float = 0.0) -> bool:
        """
        True when a Monitor forecast must not START now: a deployed Kronos strategy asks the forecaster at its bar
        closes (the first LIVE_GUARD_S of a minute), and a forecast of `seconds` started late in the minute would run
        into the next minute's closes.
        """
        into = now % 60.0
        if self.live_kronos_active is None or (
            into >= LIVE_GUARD_S and into + seconds + 2.0 <= 60.0
        ):
            return False
        try:
            return bool(await self.live_kronos_active())
        except Exception:
            return True  # unknown: protect the live strategies

    # ---- the request --------------------------------------------------------------------------
    async def get(
        self,
        *,
        catalog_dir: Path | str,
        http: httpx.AsyncClient,
        kline_cache: candle_history.KlineCache,
        slots: asyncio.Semaphore,
        unknown_instrument: bool,
        instrument_id: str,
        interval: str,
        lookback: int,
        horizon: int,
        samples: int,
    ) -> dict[str, Any]:
        validate(instrument_id, interval, lookback, horizon, samples)
        health = await self.svc.health()
        if not health["reachable"]:
            raise unavailable(health)
        now = self.clock()
        step = registry.INTERVAL_SECONDS[interval]
        bar_type = registry.bar_type_for(instrument_id, interval)
        base: dict[str, Any] = {
            "instrument_id": instrument_id,
            "interval": interval,
            "bar_type": bar_type,
            "lookback": lookback,
            "horizon": horizon,
            "samples": samples,
            "seed": SEED,
            "interval_seconds": step,
            "server_time": int(now),
        }
        try:
            history = await candle_history.history(
                catalog_dir=catalog_dir,
                http=http,
                cache=kline_cache,
                slots=slots,
                instrument_id=instrument_id,
                interval=interval,
                start=None,
                end=None,
                limit=lookback,
                now=now,
                unknown_instrument=unknown_instrument,
            )
        except monitor_bars.BarsBusy as exc:
            raise ChartError(503, "catalog_busy", str(exc)) from None
        except Exception:
            raise ChartError(
                503, "catalog_unavailable", "the data catalog could not be read"
            ) from None
        candles = history["candles"]
        newest_closed = int(now) // step - 1  # open index of the newest closed bar
        if candles and int(candles[-1]["t"]) // step != newest_closed:
            return {
                **base,
                "state": "waiting_for_candles",
                "reason": "last_bar_missing",
                "message": "the newest closed candle is not available yet; trying again",
                "retry_after": RETRY_AFTER_S,
            }
        rows = self._window(candles, lookback, step)
        if rows is None:
            return {
                **base,
                "state": "insufficient_data",
                "message": f"fewer than {lookback} consecutive closed {interval} candles are "
                "available for this coin (catalog and Bybit gap fill)",
            }

        cache = self.svc.cache
        try:
            pin, pin_live = await self.svc.pin(cache)
            if pin is None:
                raise unavailable(health)
            block = fp.Block(0, "chart", lookback, horizon, samples, SEED, 1, "chart")
            digest = fp.window_digest(rows)
            key = fp.make_key(pin, bar_type, block, rows[-1][0], digest)
            hit = await asyncio.to_thread(cache.get_chart, key)
            if hit is not None:
                return self._ready(base, hit, pin, rows, cached=True)
            if not pin_live:  # /info did not answer: a new forecast would be cached under a model that may have changed
                raise unavailable({"message": "the forecaster's /info did not answer"})
        except sqlite3.DatabaseError:
            self.svc._reset_cache(cache)
            raise ChartError(
                503, "forecast_cache_error", "the forecast cache was damaged and reset: try again"
            ) from None

        flight = (instrument_id, interval, lookback, horizon, samples)
        # the live-strategy guard awaits (node status): ask it BEFORE the checks, so that nothing awaits between a
        # check and the reservation of the slot (two charts can never both pass)
        live_blocked = await self._live_guard(
            now, estimate_seconds(lookback, horizon, samples, engine_of(pin))
        )
        mono = self._monotonic()
        if flight in self._inflight:
            return self._busy(base, "in_flight", "this forecast is being computed")
        if self._running >= GLOBAL_SLOTS:
            return self._busy(base, "monitor_busy", "another Monitor forecast is being computed")
        if mono < self._backoff_until:
            return self._busy(
                base, "forecaster_busy", "the forecaster is busy (live strategies come first)"
            )
        if live_blocked:
            return self._busy(
                base,
                "live_priority",
                "a deployed Kronos strategy is asking for its forecast now; the Monitor waits",
            )

        self._inflight.add(flight)
        self._running += 1
        task = asyncio.create_task(
            self._compute(flight, key, cache, pin, rows, step, horizon, samples, now)
        )
        outcome = await asyncio.shield(task)
        if outcome["kind"] == "busy":
            return self._busy(base, outcome["reason"], outcome["message"])
        return self._ready(base, outcome["payload"], pin, rows, cached=False)

    @staticmethod
    def _window(candles: list[dict[str, float]], lookback: int, step: int) -> Rows | None:
        """
        The last `lookback` candles as forecaster rows when they are consecutive, else None.
        """
        if len(candles) < lookback:
            return None
        tail = candles[-lookback:]
        for a, b in zip(tail, tail[1:], strict=False):
            if int(b["t"]) - int(a["t"]) != step:
                return None
        return [(int(c["t"]) * 1_000_000_000, c["o"], c["h"], c["l"], c["c"], c["v"]) for c in tail]

    async def _compute(
        self,
        flight: tuple[str, str, int, int, int],
        key: str,
        cache: fp.ForecastCache,
        pin: dict[str, Any],
        rows: Rows,
        step: int,
        horizon: int,
        samples: int,
        now: float,
    ) -> dict[str, Any]:
        """
        Ask the forecaster (owns the slots: they are released here, whatever the page does).
        """
        try:
            t0 = self._monotonic()
            try:
                response = await asyncio.to_thread(
                    self._client().forecast, rows, step, horizon, samples, SEED
                )
                if not answer_matches_pin(response, pin):  # Patch D61: the engine was switched
                    return {
                        "kind": "busy",
                        "reason": "forecaster_busy",
                        "message": "the forecaster switched its engine; try again",
                    }
                close, high, low, spread = summarize(response, horizon)
                check_steps(response, horizon)
            except ForecasterError as exc:
                if exc.kind in ("busy", "timeout"):
                    self._backoff_until = self._monotonic() + BACKOFF_S
                    return {
                        "kind": "busy",
                        "reason": "forecaster_busy" if exc.kind == "busy" else "timeout",
                        "message": exc.message,
                    }
                if exc.kind == "rejected":
                    raise ChartError(422, "forecast_rejected", exc.message) from None
                if exc.kind == "bad_response":
                    raise ChartError(502, "forecaster_bad_response", exc.message) from None
                health = {"message": exc.message}
                raise unavailable(health) from None
            seconds = self._monotonic() - t0
            anchor_open = rows[-1][0] // 1_000_000_000
            base_close = rows[-1][4]
            payload = {
                "candles": [
                    {
                        "t": anchor_open + step * (k + 1),
                        "o": p["open"],
                        "h": p["high"],
                        "l": p["low"],
                        "c": p["close"],
                        "v": p["volume"],
                    }
                    for k, p in enumerate(response["predicted"])
                ],
                "band": (
                    [
                        {
                            "t": anchor_open + step * (k + 1),
                            "p10": q["p10"],
                            "p50": q["p50"],
                            "p90": q["p90"],
                        }
                        for k, q in enumerate(response["quantiles"])
                    ]
                    if response.get("quantiles")
                    else None
                ),
                "summary": {
                    "close": close,
                    "high": high,
                    "low": low,
                    "spread": spread,
                    "base_close": base_close,
                    "pct": (close / base_close - 1.0) * 100.0,
                    "high_pct": (high / base_close - 1.0) * 100.0,
                    "low_pct": (low / base_close - 1.0) * 100.0,
                },
                "elapsed_ms": response.get("elapsed_ms"),
                "computed_at": int(now),
            }
            try:
                await asyncio.to_thread(cache.put_chart, key, payload)
                suffix = "@fast" if engine_of(pin) == "fast" else ""
                await asyncio.to_thread(
                    cache.record_cost, f"{len(rows)}/{horizon}/{samples}{suffix}", seconds
                )
            except sqlite3.DatabaseError:
                self.svc._reset_cache(cache)  # the forecast itself is fine: still returned
            return {"kind": "ready", "payload": payload}
        finally:
            self._running -= 1
            self._inflight.discard(flight)

    @staticmethod
    def _ready(
        base: dict[str, Any],
        payload: dict[str, Any],
        pin: dict[str, Any],
        rows: Rows,
        *,
        cached: bool,
    ) -> dict[str, Any]:
        anchor_open = rows[-1][0] // 1_000_000_000
        step = int(base["interval_seconds"])
        return {
            **base,
            "state": "ready",
            "cached": cached,
            "anchor": {
                "t": anchor_open,  # open time of the last closed bar the forecast was made on
                "closed_at": anchor_open + step,  # when it closed = when the forecast could be made
                "close": rows[-1][4],
            },
            "candles": payload["candles"],
            "band": payload["band"],
            "summary": payload["summary"],
            "elapsed_ms": payload.get("elapsed_ms"),
            "computed_at": payload.get("computed_at"),
            "model": model_doc(pin),
        }
