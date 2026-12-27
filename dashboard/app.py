"""
FastAPI application: read-only REST + WebSocket front for the dashboard state.

Endpoints (all read-only, there is nothing that can place, modify or cancel an order or
change the node's configuration):

* `GET /`            the single-page UI (static files under `/static`)
* `GET /api/state`   full JSON snapshot of the in-memory state
* `GET /api/candles` the buffered candles of one instrument and interval (Monitor charts)
* `GET /api/equity`  the running equity and drawdown series of the account (Patch D20)
* `GET /api/positions/history`      the closed positions of the current trading state, newest first (Patch D43)
* `GET /api/strategies/pnl`         the per-strategy and combined P&L table (Patch 4.4)
* `GET /api/strategies/pnl/series`  the P&L curves of the strategies named in `ids` (Patch 4.4)
* `GET /api/telemetry/latest`      the latest evaluation of a strategy / a summary of all (Patch 4.2 + 4.3)
* `GET /api/telemetry/log`         the timestamped decision log (Patch 4.3)
* `GET /api/telemetry/series`      block value series for the chart overlays (Patch 4.2)
* `GET /api/paper-sessions`        the earlier paper sessions, newest first (Patch D18); with `ledger=runs`
                                   the strategy ledger: the ended strategy runs, newest first (Patch D53)
* `GET /api/paper-sessions/{sid}`  one earlier paper session: fills, closed trades, events; with `run=<id>`
                                   one ledger run of that session with its positions, fills and events
* `GET /healthz`     liveness (503 if the Redis consumer or the update pusher task died)
* `WS  /ws`          one `snapshot` message, then batched `update` messages (<= 4 per second)

Redis is never exposed: the browser only talks to this process. Requests must carry a
`Host` of localhost / 127.0.0.1 / [::1] (plus `DASHBOARD_ALLOWED_HOSTS`) and WebSocket
upgrades must be same-origin, which blocks DNS rebinding and cross-site WebSocket reads.

"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect

from .config import CANDLE_INTERVALS, Config, load_config
from .consumer import StreamConsumer
from .earlier import DEFAULT_SESSIONS as EARLIER_DEFAULT_SESSIONS
from .earlier import KINDS as EARLIER_KINDS
from .earlier import MAX_SESSIONS as EARLIER_MAX_SESSIONS
from .earlier import grand_totals
from .journal import MAX_SESSIONS, SID_RE, JournalStore, PaperJournal
from .ledger import DEFAULT_PAGE as LEDGER_DEFAULT_PAGE
from .ledger import MAX_OFFSET as LEDGER_MAX_OFFSET
from .ledger import MAX_PAGE as LEDGER_MAX_PAGE
from .ledger import MAX_RUNS as LEDGER_MAX_RUNS
from .position_history import DEFAULT_PAGE, MAX_OFFSET, MAX_PAGE
from .safe import STATS as SAFE_STATS
from .safe import Throttle, dumps_compact
from .safe_response import SafeJSONResponse
from .state import DashboardState
from .strategy_pnl import MAX_SERIES
from .telemetry import KEY_RE, LOG_KINDS

# Patch DB1: every answer goes through the safety net of `safe.py`. The routes below build their
# answers with this name, and the app's default response class is the same, so a route that returns a
# plain dict is covered as well.
JSONResponse = SafeJSONResponse

LOG = logging.getLogger("dashboard.app")

STATIC_DIR = Path(__file__).parent / "static"
CLIENT_QUEUE_SIZE = 8
SEND_TIMEOUT = 10.0
KEEPALIVE_SECONDS = 1.0

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

INSTRUMENT_RE = re.compile(r"^[A-Z0-9]{2,20}-(SPOT|LINEAR|INVERSE)\.BYBIT$")
STRATEGY_ID_RE = re.compile(r"^[A-Za-z0-9_.:()@-]{1,64}$")
RUN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
LEDGER_TEXT_MAX = 64
TELEMETRY_STRATEGY_RE = STRATEGY_ID_RE
TELEMETRY_KEY_RE = KEY_RE
TELEMETRY_LOG_KINDS = LOG_KINDS

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


def split_host(host_header: str) -> str:
    """
    Return the host name of a `Host` header value without its port (IPv6 aware).
    """
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[: host.find("]") + 1] if "]" in host else host
    return host.split(":", 1)[0]


def origin_allowed(origin: str | None, host_header: str | None) -> bool:
    """
    Return whether a WebSocket `Origin` is the dashboard's own origin (or absent).

    Non-browser clients send no `Origin`; browsers always do, and it must match `Host`.
    """
    if not origin:
        return True
    if not host_header:
        return False
    return urlsplit(origin).netloc.lower() == host_header.strip().lower()


class HostGuard:
    """
    ASGI middleware rejecting requests whose `Host` is not an allowed local name.
    """

    def __init__(self, app: Any, allowed_hosts: tuple[str, ...]) -> None:
        self.app = app
        self.allowed = frozenset(allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            headers = dict(scope.get("headers") or [])
            host = split_host(headers.get(b"host", b"").decode("latin-1"))
            if host not in self.allowed:
                if scope["type"] == "http":
                    response = Response("Invalid Host header", status_code=400)
                    await response(scope, receive, send)
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self.app(scope, receive, send)


class Client:
    """
    One connected browser: a bounded outgoing queue that is never allowed to back up.
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=CLIENT_QUEUE_SIZE)


class Hub:
    """
    Fan-out of serialized updates to the connected WebSocket clients.
    """

    def __init__(self, max_clients: int) -> None:
        self.max_clients = max_clients
        self.clients: set[Client] = set()

    def add(self) -> Client | None:
        """
        Register a client, or return `None` when the client limit is reached.
        """
        if len(self.clients) >= self.max_clients:
            return None
        client = Client()
        self.clients.add(client)
        return client

    def remove(self, client: Client) -> None:
        """
        Unregister a client.
        """
        self.clients.discard(client)

    def broadcast(self, message: str) -> None:
        """
        Queue `message` for every client; a client that cannot keep up is disconnected.
        """
        for client in list(self.clients):
            try:
                client.queue.put_nowait(message)
            except asyncio.QueueFull:
                self.clients.discard(client)
                with contextlib.suppress(asyncio.QueueEmpty):
                    while True:
                        client.queue.get_nowait()
                client.queue.put_nowait(None)  # tell its writer to close the socket


def dumps(payload: Any) -> str:
    """
    Serialize a payload to compact JSON.
    """
    return dumps_compact(payload)  # Patch DB1: a bad value is replaced, the push is not lost


def create_app(
    cfg: Config | None = None,
    *,
    start_consumer: bool = True,
    journal_client: Any | None = None,
) -> FastAPI:
    """
    Build the application. `start_consumer=False` is for tests that feed the state directly;
    `journal_client` replaces the Redis connection used by the paper-session endpoints (tests).
    """
    cfg = cfg or load_config(os.environ)
    state = DashboardState(
        environment=cfg.environment,
        msgbus_streams=cfg.msgbus_streams,
        history_seconds=cfg.history_seconds,
        candle_buffer=cfg.candle_buffer,
        journal=PaperJournal() if cfg.paper_journal else None,
        telemetry_hours=cfg.telemetry_hours,
        exit_reason_store=cfg.exit_reason_store,
    )
    hub = Hub(cfg.max_clients)
    consumer = StreamConsumer(cfg, state)
    sessions = JournalStore(cfg.trader_key)
    tasks: dict[str, asyncio.Task[None]] = {}

    sample_log = Throttle()

    async def flusher() -> None:
        last_sent = 0.0
        while True:
            await asyncio.sleep(cfg.flush_interval)
            try:
                now = time.time()
                for sample in (state.sample_equity, state.sample_strategy_pnl):
                    try:  # Patch DB1: one failing sampler must not stop the push
                        sample(now)
                    except Exception:
                        if sample_log.due():  # once a minute, not at every tick
                            LOG.exception("Sampling failed (%s)", sample.__name__)
                if state.consume_reset():
                    # the node discarded its trading state: replace what the browsers show
                    state.flush(now, force=True)  # clears the dirty sets
                    if hub.clients:
                        last_sent = now
                        hub.broadcast(dumps(state.snapshot(now)))
                    continue
                keepalive = bool(hub.clients) and now - last_sent >= KEEPALIVE_SECONDS
                update = state.flush(now, force=keepalive)
                if update is None or not hub.clients:
                    continue
                last_sent = now
                hub.broadcast(dumps(update))
            except Exception:  # keep pushing: one bad update must not silence the dashboard
                LOG.exception("Flush failed")

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if start_consumer:
            tasks["consumer"] = asyncio.create_task(consumer.run(), name="consumer")
        tasks["flusher"] = asyncio.create_task(flusher(), name="flusher")
        try:
            yield
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    app = FastAPI(
        title="Zevs dashboard (read-only)",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        default_response_class=SafeJSONResponse,
        lifespan=lifespan,
    )
    app.state.dashboard = state
    app.state.hub = hub

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[..., Awaitable[Response]]):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        consumer_task, flusher_task = tasks.get("consumer"), tasks.get("flusher")
        alive = (
            not start_consumer or (consumer_task is not None and not consumer_task.done())
        ) and (flusher_task is not None and not flusher_task.done())
        now = time.time()
        body = {
            "status": "ok" if alive else "task-stopped",
            "redis_connected": state.redis_connected,
            "streams": state.stream_count,
            "node_age_s": state.node_age(now),
            "node_stale": state.status(now)["node_stale"],
            "clients": len(hub.clients),
            # Patch DB1 (additive): what was refused or replaced since the start
            "dropped": consumer.dropped,
            "rejected_errors": consumer.rejected_errors,
            "history_step_failures": state.history_step_failures,
            "render_failures": SAFE_STATS["render_failures"],
            "scrubbed_values": SAFE_STATS["scrubbed_values"],
            # Patch D55 (additive): the stream limit and what is not followed, by class
            **state.stream_report.health(),
        }
        return JSONResponse(body, status_code=200 if alive else 503)

    @app.get("/api/state")
    async def api_state() -> JSONResponse:
        return JSONResponse(state.snapshot(time.time()))

    @app.get("/api/candles")
    async def api_candles(
        instrument_id: str = "",
        interval: str = "",
        limit: str = "",
    ) -> JSONResponse:
        """
        The buffered candles `[open time s, open, high, low, close, volume]` of one series, oldest
        first. An unknown (not yet seen) series is an empty list, not an error.
        """
        problems = []
        if not INSTRUMENT_RE.fullmatch(instrument_id):
            problems.append("instrument_id must look like BTCUSDT-LINEAR.BYBIT")
        if interval not in CANDLE_INTERVALS:
            problems.append(f"interval must be one of {', '.join(CANDLE_INTERVALS)}")
        count: int | None = None
        if limit:
            if limit.isascii() and limit.isdigit() and 1 <= int(limit) <= cfg.candle_buffer:
                count = int(limit)
            else:
                problems.append(f"limit must be a whole number from 1 to {cfg.candle_buffer}")
        if problems:
            return JSONResponse(
                {"error": "bad_request", "message": "; ".join(problems)}, status_code=422
            )
        return JSONResponse(
            {
                "instrument_id": instrument_id,
                "interval": interval,
                "candles": state.candle_history(instrument_id, interval, count),
                "server_time": time.time(),
            }
        )

    @app.get("/api/equity")
    async def api_equity() -> JSONResponse:
        """
        The running equity and drawdown of the account since the dashboard (or, in paper mode,
        the paper session) started: `points` = `[time s, equity, drawdown %]`, oldest first.
        """
        return JSONResponse(
            {
                **state.equity.summary(),
                "unpriced_positions": state.equity_unpriced,
                "series": state.equity.series(),
                "paper": state.paper,
                "server_time": time.time(),
            }
        )

    @app.get("/api/positions/history")
    async def api_positions_history(
        limit: str = "",
        offset: str = "",
        strategy_id: str = "",
        instrument_id: str = "",
    ) -> JSONResponse:
        """
        The closed positions (round-trip trades) of the current trading state, newest first (Patch D43):
        `limit` 1-500 (default 100), `offset`, optionally only one `strategy_id` and / or one
        `instrument_id`. `total` counts the rows matching the filters, `dropped` the oldest rows the
        1,000-row cap pushed out, `generation` changes when the trading state was discarded.
        """
        problems = []
        count, skip = DEFAULT_PAGE, 0
        if limit:
            if (
                len(limit) <= 3
                and limit.isascii()
                and limit.isdigit()
                and 1 <= int(limit) <= MAX_PAGE
            ):
                count = int(limit)
            else:
                problems.append(f"limit must be a whole number from 1 to {MAX_PAGE}")
        if offset:
            if (
                len(offset) <= 5
                and offset.isascii()
                and offset.isdigit()
                and int(offset) <= MAX_OFFSET
            ):
                skip = int(offset)
            else:
                problems.append(f"offset must be a whole number from 0 to {MAX_OFFSET}")
        if strategy_id and not STRATEGY_ID_RE.fullmatch(strategy_id):
            problems.append("strategy_id has an invalid format")
        if instrument_id and not INSTRUMENT_RE.fullmatch(instrument_id):
            problems.append("instrument_id must look like BTCUSDT-LINEAR.BYBIT")
        if problems:
            return JSONResponse(
                {"error": "bad_request", "message": "; ".join(problems)}, status_code=422
            )
        return JSONResponse(
            state.history_page(
                count,
                skip,
                strategy_id=strategy_id or None,
                instrument_id=instrument_id or None,
                now=time.time(),
            )
        )

    @app.get("/api/strategies/pnl")
    async def api_strategies_pnl() -> JSONResponse:
        """
        Realized, unrealized and total P&L, fees, trade count and win rate per strategy (the
        Nautilus strategy ids), per deployment (instances rolled up) and combined, for the current
        trading state: the paper session, or since the monitor service started in the real modes.
        """
        return JSONResponse(state.pnl_table(time.time()))

    @app.get("/api/strategies/pnl/series")
    async def api_strategies_pnl_series(ids: str = "") -> JSONResponse:
        """
        The P&L curves `[time s, pnl]` of the strategies in `ids` (comma separated, at most 20;
        all curves when omitted), oldest first.
        """
        wanted: list[str] | None = None
        if ids:
            wanted = [item for item in ids.split(",") if item]
            if len(wanted) > MAX_SERIES or not all(STRATEGY_ID_RE.fullmatch(i) for i in wanted):
                return JSONResponse(
                    {
                        "error": "bad_request",
                        "message": f"ids must be at most {MAX_SERIES} strategy ids, comma separated",
                    },
                    status_code=422,
                )
            wanted = list(dict.fromkeys(wanted))
        return JSONResponse(
            {
                **state.pnl_series(wanted),
                "paper": state.paper,
                "server_time": time.time(),
            }
        )

    def telemetry_problem(message: str) -> JSONResponse:
        return JSONResponse({"error": "bad_request", "message": message}, status_code=422)

    @app.get("/api/telemetry/latest")
    async def api_telemetry_latest(strategy_id: str = "") -> JSONResponse:
        """
        Patch 4.2 + 4.3, read only. With `strategy_id`: the latest evaluation of that strategy (block
        values, the actions that fired, position, exit levels), its block table and its newest log
        entries; unknown strategy = `{}`. Without: a light summary of every strategy that sent
        telemetry (`age_s` = seconds since its last bar message).
        """
        if strategy_id and not TELEMETRY_STRATEGY_RE.fullmatch(strategy_id):
            return telemetry_problem("strategy_id has an invalid format")
        body = state.telemetry.latest(strategy_id or None, now=time.time())
        return JSONResponse({**body, "server_time": time.time(), "hours": state.telemetry.hours})

    @app.get("/api/telemetry/log")
    async def api_telemetry_log(
        strategy_id: str = "", since: str = "", limit: str = "", kind: str = ""
    ) -> JSONResponse:
        """
        The decision log, oldest first: the newest `limit` (1-500, default 200) entries after the UNIX
        time `since`, of one strategy or all, optionally only the comma separated `kind`s.
        """
        problems = []
        if strategy_id and not TELEMETRY_STRATEGY_RE.fullmatch(strategy_id):
            problems.append("strategy_id has an invalid format")
        after: float | None = None
        if since:
            try:
                after = float(since)
            except ValueError:
                after = None
            if after is None or after != after or after in (float("inf"), float("-inf")):
                problems.append("since must be a UNIX time in seconds")
                after = None
        count = 200
        if limit:
            if len(limit) <= 3 and limit.isascii() and limit.isdigit() and 1 <= int(limit) <= 500:
                count = int(limit)
            else:
                problems.append("limit must be a whole number from 1 to 500")
        kinds: frozenset[str] | None = None
        if kind:
            wanted = frozenset(item for item in kind.split(",") if item)
            if not wanted or not wanted <= TELEMETRY_LOG_KINDS:
                problems.append(f"kind must be some of {', '.join(sorted(TELEMETRY_LOG_KINDS))}")
            else:
                kinds = wanted
        if problems:
            return telemetry_problem("; ".join(problems))
        now = time.time()
        return JSONResponse(
            {
                "entries": state.telemetry.log(
                    strategy_id or None, since=after, limit=count, kinds=kinds, now=now
                ),
                "hours": state.telemetry.hours,
                "server_time": now,
            }
        )

    @app.get("/api/telemetry/series")
    async def api_telemetry_series(
        strategy_id: str = "", key: str = "", since: str = ""
    ) -> JSONResponse:
        """
        The `[time s, value]` points of block values of one strategy (`key` = `<index>.<port>`, comma
        separated, at most 8), oldest first; a key without data is left out.
        """
        problems = []
        if not TELEMETRY_STRATEGY_RE.fullmatch(strategy_id):
            problems.append("strategy_id is required and must have a valid format")
        keys = [item for item in key.split(",") if item]
        if not keys or len(keys) > 8 or not all(TELEMETRY_KEY_RE.fullmatch(k) for k in keys):
            problems.append("key must be 1-8 block values like 3.value, comma separated")
        after: float | None = None
        if since:
            try:
                after = float(since)
            except ValueError:
                after = None
            if after is None or not math.isfinite(after):
                problems.append("since must be a UNIX time in seconds")
                after = None
        if problems:
            return telemetry_problem("; ".join(problems))
        keys = list(dict.fromkeys(keys))
        return JSONResponse(
            {
                "strategy_id": strategy_id,
                "series": state.telemetry.series(strategy_id, keys, since=after),
                "server_time": time.time(),
            }
        )

    @contextlib.asynccontextmanager
    async def journal_connection() -> AsyncIterator[Any]:
        if journal_client is not None:
            yield journal_client
            return
        client = consumer._client(decode=True)
        try:
            yield client
        finally:
            await client.aclose()

    def ledger_page(
        limit: str, offset: str, instrument_id: str, q: str, idle: str, session: str
    ) -> JSONResponse:
        """
        The strategy ledger (Patch D53): the ended strategy runs of the paper sessions, newest first, from
        memory (the dashboard holds the summaries; nothing is read from Redis per request).
        """
        problems = []
        count, skip = LEDGER_DEFAULT_PAGE, 0
        if limit:
            if (
                len(limit) <= 3
                and limit.isascii()
                and limit.isdigit()
                and 1 <= int(limit) <= LEDGER_MAX_PAGE
            ):
                count = int(limit)
            else:
                problems.append(f"limit must be a whole number from 1 to {LEDGER_MAX_PAGE}")
        if offset:
            if (
                len(offset) <= 4
                and offset.isascii()
                and offset.isdigit()
                and int(offset) <= LEDGER_MAX_OFFSET
            ):
                skip = int(offset)
            else:
                problems.append(f"offset must be a whole number from 0 to {LEDGER_MAX_OFFSET}")
        if instrument_id and not INSTRUMENT_RE.fullmatch(instrument_id):
            problems.append("instrument_id must look like BTCUSDT-LINEAR.BYBIT")
        if len(q) > LEDGER_TEXT_MAX:
            problems.append(f"q must be at most {LEDGER_TEXT_MAX} characters")
        if idle not in {"", "0", "1"}:
            problems.append("idle must be 0 or 1")
        if session and SID_RE.fullmatch(session) is None:
            problems.append("session has an invalid format")
        if problems:
            return JSONResponse(
                {"error": "bad_request", "message": "; ".join(problems)}, status_code=422
            )
        journal = state.journal
        if journal is None:  # Patch D62a: no paper journal on this monitor
            return JSONResponse(
                {
                    "ledger": "runs",
                    "ready": True,
                    "paper": state.paper,
                    "runs": [],
                    "stored": 0,
                    "capacity": LEDGER_MAX_RUNS,
                    "limit": count,
                    "offset": skip,
                    "paper_session": None,
                    "server_time": time.time(),
                }
            )
        page = journal.ledger.page(
            count,
            skip,
            instrument_id=instrument_id or None,
            q=q.strip() or None,
            include_idle=idle == "1",
            session=session or None,
        )
        return JSONResponse(
            {
                "ledger": "runs",
                "ready": journal.loaded,
                "paper": state.paper,
                **page,
                "stored": len(journal.ledger),
                "capacity": LEDGER_MAX_RUNS,
                "limit": count,
                "offset": skip,
                "paper_session": state.session_info(),
                "server_time": time.time(),
            }
        )

    async def earlier_answer(kind: str, limit: str, after: str) -> JSONResponse:
        """
        Earlier paper sessions for the Monitor's main blocks (Patch D57). `kind` `positions` (the rows
        of the Position history block) or `fills` (the Orders block): the stored sessions, newest first,
        `limit` 1-5 sessions (default 3) after session `after`, with the totals of all earlier sessions.
        `totals`: only the totals (from memory, no Redis read). Outside paper mode: nothing to list.
        """
        problems = []
        count = EARLIER_DEFAULT_SESSIONS
        if kind != "totals" and limit:
            if (
                len(limit) <= 2
                and limit.isascii()
                and limit.isdigit()
                and 1 <= int(limit) <= EARLIER_MAX_SESSIONS
            ):
                count = int(limit)
            else:
                problems.append(f"limit must be a whole number from 1 to {EARLIER_MAX_SESSIONS}")
        if kind != "totals" and after and SID_RE.fullmatch(after) is None:
            problems.append("after has an invalid format")
        if problems:
            return JSONResponse(
                {"error": "bad_request", "message": "; ".join(problems)}, status_code=422
            )
        journal = state.journal
        info = state.session_info()
        live = info["sid"] if info else None
        head = {"earlier": kind, "ready": journal.loaded if journal else True, "paper": state.paper}
        tail = {"paper_session": info, "server_time": time.time()}
        if journal is None or not state.paper:
            body = {"sessions": [], "next": None, "stored": 0, "skipped": 0, "pending": 0}
            return JSONResponse(
                {**head, **({} if kind == "totals" else body), "totals": None, **tail}
            )
        if kind == "totals":
            # while the journal is not loaded the ledger is empty: no totals, not wrong ones
            totals = grand_totals(journal.ledger.entries.values(), live) if journal.loaded else None
            return JSONResponse({**head, "totals": totals, **tail})
        unsaved = (
            journal.unsaved_sessions()
        )  # asked before the read: what is stored after it is not missed
        try:
            async with journal_connection() as client:
                page = await sessions.earlier_page(client, kind, after or None, count)
        except Exception as exc:
            LOG.warning("Earlier paper sessions unavailable: %s: %s", type(exc).__name__, exc)
            return JSONResponse(
                {"error": "unavailable", "message": "The paper session history cannot be read."},
                status_code=503,
            )
        listed = page.pop("listed")
        totals = (
            grand_totals(journal.ledger.entries.values(), live, listed) if journal.loaded else None
        )
        return JSONResponse({**head, **page, "pending": unsaved, "totals": totals, **tail})

    @app.get("/api/paper-sessions")
    async def api_paper_sessions(
        ledger: str = "",
        limit: str = "",
        offset: str = "",
        instrument_id: str = "",
        q: str = "",
        idle: str = "",
        session: str = "",
        earlier: str = "",
        after: str = "",
        run: str = "",
    ) -> JSONResponse:
        """
        The earlier paper sessions (finished ones), newest first, as summaries. Read-only. With
        `ledger=runs` (Patch D53) the strategy ledger instead: `limit` 1-200 (default 50), `offset`,
        `instrument_id`, a text `q`, `idle=1` to include runs without a fill, `session` to list one
        session's runs. With `earlier=positions|fills|totals` (Patch D57) the earlier sessions' closed
        positions or fills for the Monitor's main blocks, `limit` 1-5 sessions after session `after`.
        """
        if earlier:
            if ledger or earlier not in (*EARLIER_KINDS, "totals"):
                return JSONResponse(
                    {
                        "error": "bad_request",
                        "message": "earlier must be positions, fills or totals, and not with ledger",
                    },
                    status_code=422,
                )
            unused = [
                name
                for name, value in (
                    ("offset", offset),
                    ("instrument_id", instrument_id),
                    ("q", q),
                    ("idle", idle),
                    ("session", session),
                    ("run", run),
                    *((("limit", limit), ("after", after)) if earlier == "totals" else ()),
                )
                if value
            ]
            if unused:
                return JSONResponse(
                    {
                        "error": "bad_request",
                        "message": f"{', '.join(unused)} cannot be used with earlier={earlier}",
                    },
                    status_code=422,
                )
            return await earlier_answer(earlier, limit, after)
        if ledger:
            if ledger != "runs":
                return JSONResponse(
                    {"error": "bad_request", "message": "ledger must be runs"}, status_code=422
                )
            return ledger_page(limit, offset, instrument_id, q, idle, session)
        if state.journal is None:  # Patch D62a: nothing is stored on this monitor
            return JSONResponse(
                {"sessions": [], "max_sessions": MAX_SESSIONS, "server_time": time.time()}
            )
        try:
            async with journal_connection() as client:
                items = await sessions.list_sessions(client)
        except Exception as exc:
            LOG.warning("Paper sessions unavailable: %s: %s", type(exc).__name__, exc)
            return JSONResponse(
                {"error": "unavailable", "message": "The paper session history cannot be read."},
                status_code=503,
            )
        return JSONResponse(
            {"sessions": items, "max_sessions": MAX_SESSIONS, "server_time": time.time()},
        )

    @app.get("/api/paper-sessions/{sid}")
    async def api_paper_session(sid: str, events: str = "", run: str = "") -> JSONResponse:
        """
        One earlier paper session: summary, fills, closed trades, balance snapshots, events.
        `events` (1-5000, default 1000) limits the events to the newest N. With `run=<id>` (Patch D53)
        one ledger run of that session instead: its closed positions, fills, events and P&L curve.
        """
        if SID_RE.fullmatch(sid) is None:
            return JSONResponse(
                {"error": "bad_request", "message": "invalid session id"}, status_code=422
            )
        if state.journal is None:  # Patch D62a: no paper journal on this monitor
            return JSONResponse(
                {"error": "not_found", "message": "no such session"}, status_code=404
            )
        if run:
            if RUN_ID_RE.fullmatch(run) is None:
                return JSONResponse(
                    {"error": "bad_request", "message": "invalid run id"}, status_code=422
                )
            entry = state.journal.ledger.get(run)
            if entry is None or entry["session"] != sid:
                return JSONResponse(
                    {"error": "not_found", "message": "no such run"}, status_code=404
                )
            try:
                async with journal_connection() as client:
                    detail = await sessions.get_run_detail(
                        client, entry, segments=state.journal.live_segments(sid)
                    )
            except Exception as exc:
                LOG.warning("Ledger run unavailable: %s: %s", type(exc).__name__, exc)
                return JSONResponse(
                    {"error": "unavailable", "message": "The strategy ledger cannot be read."},
                    status_code=503,
                )
            return JSONResponse({"ledger": "run", **detail, "server_time": time.time()})
        limit = 1000
        if events:
            if events.isascii() and events.isdigit() and 1 <= int(events) <= 5000:
                limit = int(events)
            else:
                return JSONResponse(
                    {
                        "error": "bad_request",
                        "message": "events must be a whole number from 1 to 5000",
                    },
                    status_code=422,
                )
        try:
            async with journal_connection() as client:
                detail = await sessions.get_session(client, sid, limit)
        except Exception as exc:
            LOG.warning("Paper session unavailable: %s: %s", type(exc).__name__, exc)
            return JSONResponse(
                {"error": "unavailable", "message": "The paper session history cannot be read."},
                status_code=503,
            )
        if detail is None:
            return JSONResponse(
                {"error": "not_found", "message": "no such session"}, status_code=404
            )
        detail["server_time"] = time.time()
        return JSONResponse(detail)

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        if not origin_allowed(ws.headers.get("origin"), ws.headers.get("host")):
            await ws.close(code=1008)
            return
        client = hub.add()
        if client is None:
            await ws.close(code=1013)
            return
        # Register and enqueue the snapshot in one synchronous step so no update is missed.
        client.queue.put_nowait(dumps(state.snapshot(time.time())))
        await ws.accept()

        async def writer() -> None:
            while (message := await client.queue.get()) is not None:
                await asyncio.wait_for(ws.send_text(message), timeout=SEND_TIMEOUT)

        async def reader() -> None:
            # Read-only: anything the browser sends is ignored; this only detects a close.
            with contextlib.suppress(WebSocketDisconnect):
                while True:
                    await ws.receive_text()

        pending = {asyncio.create_task(writer()), asyncio.create_task(reader())}
        try:
            _, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        finally:
            hub.remove(client)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            with contextlib.suppress(Exception):
                await ws.close()

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.add_middleware(HostGuard, allowed_hosts=cfg.allowed_hosts)
    return app


def build() -> FastAPI:
    """
    Application factory for uvicorn (`uvicorn --factory dashboard.app:build`).
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    return create_app()
