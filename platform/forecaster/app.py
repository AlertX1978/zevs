"""Internal HTTP API of the Kronos forecaster (FastAPI, single process, no host port).

GET  /healthz   liveness/readiness (open; 503 until the model is loaded and, for the fast engine, until
                every process has checked that it computes the same numbers)
GET  /info      model / revision / context / torch / threads (token if configured)
POST /forecast  see schemas.ForecastRequest (token if configured)
POST /forecast/batch  Patch D61, fast engine only: up to `max_batch_items` of those bodies, run by the worker
                      processes in parallel; one answer per item, in order (token if configured)
GET  /models/resolve  Patch K2: what a model reference names (a Kronos fork: id, weights hash, fingerprint, the
                      candle ranges it has seen) without making a forecast (token if configured)

Patch K2: `POST /forecast` and every batch item take an optional `model` (a Kronos fork reference); without it
the answer is exactly what it was before. A fork that cannot be served is refused with its own error code.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import hmac
import logging
import resource
import threading
import time
from contextlib import asynccontextmanager

import numpy as np
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .batchpool import BatchPool, JobResult, JobSpec, PoolBusy, PoolUnavailable
from .engine import Engine, InferenceTimeout, ModelNotReady
from .forks import STATUS as FORK_STATUS
from .forks import ForkRefused, ForkRegistry, is_base
from .schemas import (
    BatchRequest,
    ForecastRequest,
    ForecastResponse,
    ForksRequest,
    PredictedCandle,
    QuantileRow,
    ValidationFailure,
    prepare,
)
from .settings import Settings

log = logging.getLogger("forecaster")


def _rss_mb() -> float:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def forecast_response(
    prep,
    mean,
    samples_close,
    *,
    sample_count: int,
    seed: int,
    model: str,
    elapsed_ms: float,
    queue_ms: float,
) -> ForecastResponse:
    """The answer of one forecast (the same for POST /forecast and for every item of a batch)."""
    predicted = [
        PredictedCandle(
            ts=int(t),
            open=float(r[0]),
            high=float(r[1]),
            low=float(r[2]),
            close=float(r[3]),
            volume=float(r[4]),
            amount=float(r[5]),
        )
        for t, r in zip(prep.y_ts, mean, strict=True)
    ]
    quantiles = None
    if sample_count > 1:
        q = np.percentile(samples_close, [10, 50, 90], axis=0)
        quantiles = [
            QuantileRow(ts=int(t), p10=float(a), p50=float(b), p90=float(c))
            for t, a, b, c in zip(prep.y_ts, q[0], q[1], q[2], strict=True)
        ]
    return ForecastResponse(
        predicted=predicted,
        quantiles=quantiles,
        model=model,
        elapsed_ms=round(elapsed_ms, 1),
        queue_ms=round(queue_ms, 1),
        sample_count=sample_count,
        seed=seed,
    )


def build(
    settings: Settings | None = None,
    engine: Engine | None = None,
    pool: BatchPool | None = None,
    forks: ForkRegistry | None = None,
) -> FastAPI:
    """App factory. `engine` / `pool` / `forks` can be injected (tests); otherwise loaded from the settings."""
    st = settings or Settings.from_env()
    state: dict = {
        "engine": engine,
        "error": None,
        "waiting": 0,
        "warmup_ms": None,
        "pool": pool,
        "batches": 0,
        "forks": forks or ForkRegistry(st),
    }
    sem = asyncio.Semaphore(st.max_concurrency)
    # Patch K2: loading a fork takes seconds. It runs in its own two threads, never in the threads of the
    # live forecasts and never while the live slot (`sem`) is held, so a base request never waits for it.
    fork_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="fork-load")

    # a fork that is already in memory never waits behind the ones that are being loaded
    loaded_pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=2, thread_name_prefix="fork-loaded"
    )

    async def fork_engine(ref: str):
        forks = state["forks"]
        pool = loaded_pool if ref in forks.loaded() else fork_pool
        try:
            return await asyncio.get_running_loop().run_in_executor(pool, forks.get, ref)
        except ForkRefused as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail()) from exc

    def fork_broke(ref: str, why: str) -> dict:
        """A loaded fork that cannot make a forecast is the fork's fault, said with a fork code."""
        return {
            "code": "fork_load_failed",
            "message": f"The Kronos fork {ref.partition(':')[0]} could not make a forecast ({why}).",
            "model": ref,
        }

    def finite(mean, samples_close) -> bool:
        return bool(np.isfinite(mean).all() and np.isfinite(samples_close).all())

    def tagged(eng, doc: dict) -> dict:
        """The fast engine tags every answer with its name and fingerprint, so a caller can see which
        engine made it (the exact engine's answers stay exactly as they were)."""
        if st.engine == "fast":
            doc = {**doc, "engine": "fast", "fingerprint": getattr(eng, "fingerprint", None)}
        return doc

    def not_ready() -> str | None:
        """Why the service cannot serve forecasts right now (None = it can)."""
        eng = state["engine"]
        if eng is None:
            return state["error"] or "model loading"
        if getattr(eng, "fast", None) is None and st.engine != "fast":
            return None  # the exact engine: ready as soon as the model is loaded
        p = state["pool"]
        if p is not None:
            if p.mismatch:
                return p.mismatch
            if not p.initial_check_done:
                return "the batch workers are starting and checking their numbers"
        return None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if state["engine"] is None:
            try:
                if st.engine == "fast" and st.batch_workers > 0 and state["pool"] is None:
                    # the workers load and check themselves while the main process does the same
                    state["pool"] = BatchPool(st)
                    state["pool"].start()
                eng = await asyncio.to_thread(Engine.load, st)
                state["engine"] = eng
                if state["pool"] is not None:
                    state["pool"].set_expected(eng.fingerprint)
                state["warmup_ms"] = await asyncio.to_thread(_warmup, eng, st)
                log.info("model ready: %s (warmup %.0f ms)", eng.model_label, state["warmup_ms"])
                if eng.fast is not None:
                    log.info(
                        "fast engine, %d thread, fingerprint %s",
                        eng.info()["fast_threads"],
                        eng.fingerprint,
                    )
            except ModelNotReady as exc:
                state["error"] = str(exc)
                log.error("model not ready: %s", exc)
            except Exception as exc:  # keep serving /healthz=503 instead of a restart loop
                state["error"] = f"{type(exc).__name__}: {exc}"
                log.exception("model load failed")
        elif state["pool"] is not None:
            state["pool"].start()  # an injected pool (tests)
        yield
        fork_pool.shutdown(wait=False, cancel_futures=True)
        loaded_pool.shutdown(wait=False, cancel_futures=True)
        if state["pool"] is not None:
            await asyncio.to_thread(state["pool"].stop)

    app = FastAPI(
        title="zevs forecaster (Kronos)",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def require_token(x_forecaster_token: str | None = Header(default=None)) -> None:
        # compare as bytes: str compare_digest raises TypeError on non-ASCII header values
        if st.token and not hmac.compare_digest(
            (x_forecaster_token or "").encode("utf-8", "surrogateescape"), st.token.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="missing or invalid X-Forecaster-Token")

    def get_engine() -> Engine:
        eng = state["engine"]
        if eng is None:
            raise HTTPException(status_code=503, detail=state["error"] or "model loading")
        return eng

    class BodyLimit:
        """
        The body cap as a plain ASGI middleware (Patch D61): a wrapping `BaseHTTPMiddleware` hides the
        client's disconnect from the handlers, and the batch route has to see it.
        """

        def __init__(self, inner) -> None:
            self.inner = inner

        async def __call__(self, scope, receive, send) -> None:
            if scope["type"] == "http" and scope["method"] in ("POST", "PUT", "PATCH"):
                # the cap must be real: a body without Content-Length (chunked) is refused outright
                cl = next(
                    (v.decode("latin-1") for k, v in scope["headers"] if k == b"content-length"),
                    None,
                )
                cap = (
                    st.max_batch_body_bytes
                    if scope["path"] == "/forecast/batch"
                    else st.max_body_bytes
                )
                if cl is None:
                    refusal = JSONResponse({"detail": "Content-Length required"}, status_code=411)
                elif not cl.isdigit() or int(cl) > cap:
                    refusal = JSONResponse({"detail": "request body too large"}, status_code=413)
                else:
                    refusal = None
                if refusal is not None:
                    await refusal(scope, receive, send)
                    return
            await self.inner(scope, receive, send)

    app.add_middleware(BodyLimit)

    @app.exception_handler(RequestValidationError)
    async def _schema_error(_request: Request, exc: RequestValidationError):
        errs = [
            {"loc": [str(p) for p in e.get("loc", ())], "msg": e.get("msg", "")}
            for e in exc.errors()
        ]
        return JSONResponse({"detail": errs[:10]}, status_code=422)

    @app.get("/healthz")
    async def healthz():
        reason = not_ready()
        if reason is not None:
            return JSONResponse({"status": "unavailable", "detail": reason}, status_code=503)
        return {"status": "ok"}

    @app.get("/info", dependencies=[Depends(require_token)])
    async def info():
        eng = get_engine()
        extra: dict = {}
        if st.engine == "fast":  # the exact engine's /info stays as it was
            reason = not_ready()
            p = state["pool"]
            extra = {
                "ready": reason is None,
                "not_ready_reason": reason,
                "batch": p.info() if p is not None else None,
            }
        doc = {
            **eng.info(),
            **extra,
            "rss_mb": round(_rss_mb(), 1),
            "warmup_ms": state["warmup_ms"],
            "auth": bool(st.token),
            "features": ["forks"],  # Patch K2: a caller can tell this forecaster from one before K2
        }
        if extra and not extra["ready"]:
            # not ready: say so plainly (the document stays readable, the status makes a prober wait)
            return JSONResponse({**doc, "detail": extra["not_ready_reason"]}, status_code=503)
        return doc

    def forks_state() -> dict:
        """What the fork cache holds and may hold (Patch D73): the answer of GET and PUT /settings/forks-in-memory.
        It is deliberately NOT in `/info`, whose fields (and so every model pin) stay exactly as they were."""
        reg = state["forks"]
        return {
            "limit": reg.limit,
            "max": st.forks_ceiling,
            "env_default": st.forks_in_memory,
            "loaded": len(reg.loaded()),
        }

    @app.get("/settings/forks-in-memory", dependencies=[Depends(require_token)])
    async def get_forks_in_memory():
        """Patch D73: how many Kronos forks are kept in memory now, the most allowed, the default, how many are loaded."""
        return forks_state()

    @app.put("/settings/forks-in-memory", dependencies=[Depends(require_token)])
    def set_forks_in_memory(req: ForksRequest):
        """
        Patch D73: change, while running, how many Kronos forks stay in memory (the number of the Settings screen).
        A smaller number drops the least recently used forks at once; a larger one keeps what is loaded. The
        batch workers follow within a second. Forecasts do not change: only what is kept in memory does.

        A plain `def`, so the framework runs it in a worker thread: freeing the memory of a dropped fork takes
        a few hundred milliseconds and must not stall the event loop. That is safe because the registry is
        already used from several threads (the fork-load threads and this one): every read and change of
        its engine table is under `ForkRegistry._lock`, the limit is changed under the same lock, and an
        engine a running forecast still holds is only freed when that forecast lets go of it.
        """
        if not 1 <= req.count <= st.forks_ceiling:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "forks_too_many" if req.count > 1 else "forks_too_few",
                    "message": (
                        f"The forecaster can keep between 1 and {st.forks_ceiling} forks in memory "
                        f"with its memory limit; {req.count} is not allowed."
                    ),
                    "max": st.forks_ceiling,
                },
            )
        evicted = state["forks"].set_limit(req.count)
        pool = state["pool"]
        if pool is not None:
            pool.set_forks_limit(req.count)
        return {**forks_state(), "evicted": evicted}

    @app.get("/models/resolve", dependencies=[Depends(require_token)])
    async def resolve_model(model: str = Query(max_length=64)):
        """What a model reference names, without a forecast: the same checks as a forecast, the same refusals."""
        eng = get_engine()
        reason = not_ready()
        if reason is not None:
            raise HTTPException(status_code=503, detail=reason)
        if is_base(model):
            return {
                "model": "base",
                "fork": None,
                "engine": "fast" if st.engine == "fast" else "exact",
                "fingerprint": getattr(eng, "fingerprint", None),
                "used_ranges": [],
            }
        try:
            return await asyncio.get_running_loop().run_in_executor(
                fork_pool, state["forks"].resolve, model
            )
        except ForkRefused as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail()) from exc

    @app.post("/forecast", response_model=ForecastResponse, dependencies=[Depends(require_token)])
    async def forecast(req: ForecastRequest):
        eng = get_engine()
        reason = not_ready()
        if reason is not None:  # the fast engine is not ready: fail closed, no other loop
            raise HTTPException(status_code=503, detail=reason)
        try:
            prep = prepare(
                req,
                max_context=st.max_context,
                min_lookback=st.min_lookback,
                max_pred_len=st.max_pred_len,
                max_sample_count=st.max_sample_count,
            )
        except ValidationFailure as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        fork = None if is_base(req.model) else await fork_engine(req.model)
        run = (
            fork or eng
        )  # Patch K2: the engine that makes this forecast (never silently the base model)

        if sem.locked() and state["waiting"] >= st.max_queue:
            raise HTTPException(
                status_code=503, detail="forecaster busy (queue full)", headers={"Retry-After": "5"}
            )
        t_q = time.monotonic()
        state["waiting"] += 1
        try:
            await asyncio.wait_for(sem.acquire(), timeout=st.queue_timeout_s)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=503,
                detail="forecaster busy (queue timeout)",
                headers={"Retry-After": "5"},
            ) from exc
        finally:
            state["waiting"] -= 1
        queue_ms = (time.monotonic() - t_q) * 1000.0
        pool = state["pool"]
        if pool is not None:
            pool.live_begin()  # the batch workers pause at their next decoding step
        try:
            deadline = time.monotonic() + st.request_timeout_s
            cancel = threading.Event()
            fut = asyncio.get_running_loop().run_in_executor(
                None,
                functools.partial(
                    run.forecast,
                    prep,
                    pred_len=req.pred_len,
                    sample_count=req.sample_count,
                    temperature=req.T,
                    top_p=req.top_p,
                    top_k=req.top_k,
                    seed=req.seed,
                    deadline=deadline,
                    cancel=cancel,
                ),
            )
        except BaseException:
            sem.release()
            if pool is not None:
                pool.live_end()
            raise

        def _done(f: asyncio.Future) -> None:
            # the slot is freed when the WORKER finishes (not when the handler returns), so an
            # abandoned request can never run concurrently with the next one
            sem.release()
            if pool is not None:
                pool.live_end()
            if not f.cancelled():
                f.exception()  # mark retrieved

        fut.add_done_callback(_done)
        try:
            out = await asyncio.shield(fut)
        except InferenceTimeout as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except asyncio.CancelledError:
            cancel.set()  # client went away: stop burning CPU at the next decoding step
            raise
        except Exception as exc:
            if fork is None:
                raise
            log.exception("a forecast with the fork %s failed", req.model)
            raise HTTPException(
                status_code=500, detail=fork_broke(req.model, type(exc).__name__)
            ) from exc
        if fork is not None and not finite(out.mean, out.samples_close):
            raise HTTPException(
                status_code=500, detail=fork_broke(req.model, "not a finite number")
            )

        body = forecast_response(
            prep,
            out.mean,
            out.samples_close,
            sample_count=req.sample_count,
            seed=req.seed,
            model=run.model_label,
            elapsed_ms=out.elapsed_ms,
            queue_ms=queue_ms,
        )
        if fork is not None:
            # a fork's answer says which fork made it and (fast engine) the fingerprint of that fork
            return JSONResponse({**tagged(fork, body.model_dump()), "fork": fork.identity()})
        if st.engine == "fast":
            return JSONResponse(tagged(eng, body.model_dump()))
        return body

    if st.engine == "fast":

        @app.post("/forecast/batch", dependencies=[Depends(require_token)])
        async def forecast_batch(req: BatchRequest, request: Request):
            """Many forecasts in one request, run in parallel by the worker processes (fast engine)."""
            eng = get_engine()
            reason = not_ready()
            if reason is not None:
                raise HTTPException(status_code=503, detail=reason)
            pool = state["pool"]
            if pool is None:
                raise HTTPException(status_code=409, detail="the batch workers are switched off")
            if len(req.items) > st.max_batch_items:
                raise HTTPException(
                    status_code=422, detail=f"at most {st.max_batch_items} items in one batch"
                )
            if state["batches"] >= st.max_batch_requests:
                raise HTTPException(
                    status_code=503,
                    detail="forecaster busy (too many batch requests)",
                    headers={"Retry-After": "5"},
                )
            state["batches"] += 1
            try:
                return await _run_batch(eng, pool, req, request)
            finally:
                state["batches"] -= 1

    async def _run_batch(
        eng: Engine, pool: BatchPool, req: BatchRequest, request: Request
    ) -> JSONResponse:
        t0 = time.monotonic()
        results: list[dict | None] = [None] * len(req.items)
        valid: list[tuple[int, ForecastRequest, object, object]] = []
        forks_seen: dict[str, object] = {}

        def fork_of(ref: str):
            """The loaded fork engine, or its refusal (asked once per reference in this request)."""
            if ref not in forks_seen:
                try:
                    forks_seen[ref] = state["forks"].get(ref)
                except ForkRefused as exc:
                    forks_seen[ref] = exc
            return forks_seen[ref]

        def check_all() -> None:
            for pos, raw in enumerate(req.items):
                try:
                    one = ForecastRequest.model_validate(raw)
                    prep = prepare(
                        one,
                        max_context=st.max_context,
                        min_lookback=st.min_lookback,
                        max_pred_len=st.max_pred_len,
                        max_sample_count=st.max_sample_count,
                    )
                except ValidationFailure as exc:
                    results[pos] = {"ok": False, "status": 422, "detail": str(exc)[:300]}
                except ValueError as exc:  # pydantic's ValidationError
                    errs = getattr(exc, "errors", None)
                    detail = "invalid item"
                    if callable(errs):
                        detail = "; ".join(
                            f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg', '')}"
                            for e in errs()[:3]
                        )
                    results[pos] = {"ok": False, "status": 422, "detail": detail[:300]}
                else:
                    fk = None if is_base(one.model) else fork_of(one.model)
                    if isinstance(fk, ForkRefused):
                        results[pos] = {
                            "ok": False,
                            "status": fk.status,
                            "code": fk.code,
                            "detail": fk.message[:300],
                        }
                        continue
                    valid.append((pos, one, prep, fk))

        await asyncio.to_thread(check_all)
        if valid:
            specs = [
                JobSpec(
                    prep,
                    one.pred_len,
                    one.sample_count,
                    one.T,
                    one.top_p,
                    one.top_k,
                    one.seed,
                    model=None if fk is None else one.model,
                    model_fingerprint=None if fk is None else fk.fingerprint,
                )
                for _pos, one, prep, fk in valid
            ]
            deadline = time.monotonic() + st.batch_timeout_s
            try:
                pairs = pool.submit(specs, asyncio.get_running_loop(), deadline)
            except PoolBusy as exc:
                raise HTTPException(
                    status_code=503, detail=str(exc), headers={"Retry-After": "5"}
                ) from exc
            except PoolUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            tasks = [t for t, _f in pairs]
            futures = [f for _t, f in pairs]
            try:
                pending = set(futures)
                while pending:
                    _done, pending = await asyncio.wait(pending, timeout=0.2)
                    if not pending:
                        break
                    # uvicorn does not cancel a handler when the client goes away: look for it here
                    if await request.is_disconnected():
                        pool.cancel(tasks)
                        return JSONResponse({"detail": "client went away"}, status_code=499)
                    if time.monotonic() > deadline + 5.0:
                        break
            except asyncio.CancelledError:
                pool.cancel(tasks)  # the handler was cancelled (server shutdown, test transport)
                raise
            if pending:
                pool.cancel(tasks)
                await asyncio.wait(pending, timeout=5.0)
            for (pos, one, prep, fk), fut in zip(valid, futures, strict=True):
                res: JobResult | None = fut.result() if fut.done() else None
                if res is not None and res.ok and not finite(res.mean, res.samples_close):
                    # one such item would make the answer of the whole batch fail
                    results[pos] = {
                        "ok": False,
                        "status": 500,
                        "detail": "the forecast is not a finite number",
                    }
                    if fk is not None:
                        results[pos]["code"] = "fork_load_failed"
                elif res is not None and res.ok:
                    body = forecast_response(
                        prep,
                        res.mean,
                        res.samples_close,
                        sample_count=one.sample_count,
                        seed=one.seed,
                        model=(fk or eng).model_label,
                        elapsed_ms=res.elapsed_ms,
                        queue_ms=max(0.0, res.queue_ms),
                    )
                    if fk is None:
                        results[pos] = {"ok": True, "forecast": tagged(eng, body.model_dump())}
                    elif st.engine == "fast" and res.fork_fingerprint != fk.fingerprint:
                        # never an answer that carries the name of a fork and the numbers of another model:
                        # the worker must report the fingerprint the main process computed for this fork
                        results[pos] = {
                            "ok": False,
                            "status": FORK_STATUS["fork_fingerprint_mismatch"],
                            "code": "fork_fingerprint_mismatch",
                            "detail": "a batch worker did not answer with the fingerprint of this fork",
                        }
                    else:
                        # the fingerprint the WORKER computed for the fork (a worker whose number differs
                        # from the main process's refuses the fork before it forecasts)
                        doc = tagged(fk, body.model_dump())
                        if st.engine == "fast":
                            doc["fingerprint"] = res.fork_fingerprint
                        results[pos] = {"ok": True, "forecast": {**doc, "fork": fk.identity()}}
                else:
                    kind = res.kind if res is not None else "timeout"
                    status = 504 if kind in ("timeout", "cancelled") else 500
                    results[pos] = {
                        "ok": False,
                        "status": FORK_STATUS.get(kind, status),
                        "detail": (res.detail if res is not None else "batch timeout")[:300],
                    }
                    if kind in FORK_STATUS:
                        results[pos]["code"] = kind
        return JSONResponse(
            {
                "results": results,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "workers": pool.ready_count,
            }
        )

    return app


def _warmup(eng: Engine, st: Settings) -> float:
    """One tiny forecast so the first real request does not pay allocator/thread-pool start-up."""
    from .schemas import PreparedInput

    t0 = time.perf_counter()
    n = st.min_lookback
    ts = 1_700_000_000 + 60 * np.arange(n, dtype=np.int64)
    close = 100.0 + np.sin(np.arange(n))
    x = np.stack([close, close + 1, close - 1, close, np.ones(n), close], axis=1)
    prep = PreparedInput(ts, x, ts[-1] + 60 * np.arange(1, 3, dtype=np.int64))
    eng.forecast(prep, pred_len=2, sample_count=1, temperature=1.0, top_p=0.9, top_k=0, seed=0)
    return (time.perf_counter() - t0) * 1000.0


def build_default() -> FastAPI:  # uvicorn --factory forecaster.app:build_default
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return build()
