"""
Patch D65: the backtest against the live trades of a deployment, and the measured slippage of a coin.

* `POST /api/deployments/{id}/comparison`            start (or start again) the Realistic backtest that replays the
                                                      deployment (behind `mutation`)
* `GET  /api/deployments/{id}/comparison`            its state and, when ready, the report (behind `auth`)
* `POST /api/deployments/{id}/comparison/slippage`   store the measured slippage as the coin's setting (`mutation`)
* `GET  /api/slippage/{instrument_id}`               the stored slippage of a coin (`auth`)
* `DELETE /api/slippage/{instrument_id}`             clear it (`mutation`)

The live trades are read from the dashboard of the deployment's node over the compose network, read-only
(`LiveReader`). Nothing here places an order, changes a deployment or writes to a node.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request

from . import security
from .backtests import (
    REALISTIC_MAX_DAYS,
    TERMINAL_STATES,
    BacktestRequest,
    SlippageParams,
    ran_mode_of,
)
from .comparison import (
    DEFAULT_SLIPPAGE_BPS,
    MIN_MEASURED_FILLS,
    SLIPPAGE_KINDS,
    build_report,
    number,
    numbers_to_store,
    parse_time,
)
from .compiler import compile_graph
from .compiler.registry import INSTRUMENT_ID_RE, interval_seconds

LOG = logging.getLogger("comparison")

# The dashboards are reached on the compose network by service name. The dashboard accepts only these Host values
# (HostGuard: localhost, 127.0.0.1, [::1] and what DASHBOARD_ALLOWED_HOSTS adds); a request made with the service name
# in its Host header is answered 400, so the reader sends `Host: 127.0.0.1` and no compose change is needed.
DASHBOARD_URLS = {"demo": "http://dashboard:8080", "mainnet": "http://dashboard-mainnet:8080"}
DASHBOARD_HOST_HEADER = "127.0.0.1"
CALL_TIMEOUT_S = 4.0
TOTAL_BUDGET_S = 20.0
MAX_BODY_BYTES = 4 * 1024 * 1024
HISTORY_PAGE = 500
MAX_HISTORY_PAGES = 4
EARLIER_PAGE = 5
MAX_EARLIER_PAGES = 8
# an earlier session that began this much before a deployment (clock differences) is still counted as covering its start
START_SLACK_S = 120.0

BALANCE_SOURCES = {
    "paper_setting": "the paper account's starting balance",
    "default": "the Backtest default",
}
COIN_KEY = "coin_slippage:"


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


def _fail(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status, detail=error_body(code, message, **extra))


# ---- the stored slippage of a coin ----------------------------------------------------------------
def stored_slippage(db: Any, instrument_id: str) -> dict[str, Any] | None:
    """
    The coin's stored slippage setting, or None (never stored, cleared, or a stored value that is not valid).
    """
    raw = db.kv_get(COIN_KEY + instrument_id)
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = dict(raw)
    for kind in SLIPPAGE_KINDS:
        value = number(raw.get(kind))
        if value is None or not 0.0 <= value <= 100.0:
            return None
        out[kind] = value
    return out


def resolve_slippage(
    st: Any, body: BacktestRequest, instrument_id: str
) -> tuple[BacktestRequest, dict[str, Any]]:
    """
    The slippage a Realistic backtest runs with and where it came from: what the request gives (`given`), else the
    coin's stored setting (`measured`), else the defaults (`default`). Numbers that are given but are exactly the
    coin's stored ones (the Backtest page always sends the numbers it shows) are `measured`. A Fast request never gets
    here.
    """
    stored = stored_slippage(st.db, instrument_id)
    if body.slippage_bps is not None:
        same = stored is not None and all(
            getattr(body.slippage_bps, k) == stored[k] for k in SLIPPAGE_KINDS
        )
        if not same:
            return body, {"source": "given", "measured": None}
    elif stored is None:
        return body, {"source": "default", "measured": None}
    assert stored is not None
    numbers = SlippageParams(**{k: stored[k] for k in SLIPPAGE_KINDS})
    return body.model_copy(update={"slippage_bps": numbers}), {
        "source": "measured",
        "measured": {
            "matched": stored.get("matched"),
            "counts": stored.get("counts"),
            "measured_at": stored.get("measured_at"),
            "deployment_id": stored.get("deployment_id"),
        },
    }


# ---- reading the dashboard --------------------------------------------------------------------------
class LiveError(Exception):
    """
    The live trades cannot be read now (the message is shown to the owner as it is).
    """


def dashboard_url(node: str) -> str:
    override = os.environ.get(f"COMPARISON_DASHBOARD_URL_{node.upper()}", "").strip()
    return (override or DASHBOARD_URLS.get(node, DASHBOARD_URLS["demo"])).rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """
    The dashboard never redirects; an answer that does is refused (it would carry the Host header somewhere else).
    """

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def http_get_json(
    node: str, path: str, query: dict[str, str], timeout: float = CALL_TIMEOUT_S
) -> dict[str, Any]:
    """
    One read-only GET of the node's dashboard (blocking: run it in a thread). Sends `Host: 127.0.0.1` (see
    `DASHBOARD_URLS`), uses no proxy, reads at most `MAX_BODY_BYTES`. Raises `LiveError` with a plain message.
    """
    label = "the Mainnet monitor" if node == "mainnet" else "the Demo monitor"
    url = f"{dashboard_url(node)}{path}?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(  # noqa: S310 - a fixed http service of the compose network
        url, headers={"Host": DASHBOARD_HOST_HEADER, "Accept": "application/json"}, method="GET"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    deadline = (
        time.monotonic() + timeout
    )  # the whole call, not one read: a body that drips in cannot hold it longer
    chunks: list[bytes] = []
    size = 0
    try:
        with opener.open(request, timeout=timeout) as response:  # noqa: S310
            while size <= MAX_BODY_BYTES:
                if time.monotonic() > deadline:
                    raise TimeoutError
                chunk = response.read1(min(65536, MAX_BODY_BYTES + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
        raw = b"".join(chunks)
    except urllib.error.HTTPError as exc:
        raise LiveError(f"{label} answered with an error ({exc.code})") from None
    except TimeoutError:
        raise LiveError(f"{label} did not answer in time") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError):
            raise LiveError(f"{label} did not answer in time") from None
        raise LiveError(f"{label} is not running or cannot be reached") from None
    if len(raw) > MAX_BODY_BYTES:
        raise LiveError(f"{label} sent more than {MAX_BODY_BYTES // 1024 // 1024} MB")
    try:
        doc = json.loads(raw)
    except ValueError:
        raise LiveError(f"{label} sent an answer that is not readable") from None
    if not isinstance(doc, dict):
        raise LiveError(f"{label} sent an answer that is not readable")
    return doc


GetJson = Callable[[str, str, dict[str, str]], Awaitable[dict[str, Any]]]


async def default_get_json(node: str, path: str, query: dict[str, str]) -> dict[str, Any]:
    return await asyncio.to_thread(http_get_json, node, path, query)


def _rows(doc: dict[str, Any], key: str) -> list[Any]:
    rows = doc.get(key)
    if not isinstance(rows, list):
        raise LiveError("the monitor sent an answer that is not readable")
    return rows


async def read_live(
    get_json: GetJson,
    node: str,
    deployment_id: str,
    instrument_id: str,
    period_start: float,
    period_end: float,
) -> dict[str, Any]:
    """
    The closed positions of one deployment and coin from the dashboard of its node: the running session, and for the
    paper node the earlier sessions that overlap the period. Returns `{"rows", "sessions", "notes", "known_from"}`.
    Raises `LiveError` when the running session cannot be read at all.
    """
    started = time.monotonic()
    notes: list[str] = []
    collected: dict[str, dict[str, Any]] = {}
    unattributed = 0

    def take(row: Any, session: str) -> None:
        nonlocal unattributed
        if not isinstance(row, dict) or row.get("instrument_id") != instrument_id:
            return
        if row.get("deployment_id") is None:
            unattributed += 1
            return
        if row.get("deployment_id") != deployment_id:
            return
        key = str(row.get("id") or f"{session}:{len(collected)}")
        collected.setdefault(key, {**row, "session": session})

    # 1. the running session
    offset, total, meta, pages = 0, None, {}, 0
    while pages < MAX_HISTORY_PAGES:
        if pages and time.monotonic() - started > TOTAL_BUDGET_S:
            notes.append(
                "Reading the running session took too long; its oldest trades were not read."
            )
            break
        page = await get_json(
            node,
            "/api/positions/history",
            {"limit": str(HISTORY_PAGE), "offset": str(offset), "instrument_id": instrument_id},
        )
        rows = _rows(page, "rows")
        meta = page
        total = page.get("total") if isinstance(page.get("total"), int) else len(rows)
        for row in rows:
            take(row, "running")
        offset += len(rows)
        pages += 1
        if not rows or offset >= total:
            break
    if total is not None and offset < total:
        notes.append(
            f"The monitor holds {total - offset} more closed position(s) of this coin that were not read; "
            "the oldest live trades may be missing."
        )
    if meta.get("dropped"):
        notes.append(
            f"The monitor keeps the newest closed positions only and has dropped {meta['dropped']} older one(s) "
            "of the running session."
        )
    if meta.get("incomplete"):
        notes.append("The monitor says the running session's history may be incomplete.")

    # 2. the earlier sessions (the paper node only; the mainnet monitor keeps no journal)
    sessions: list[dict[str, Any]] = []
    running_start: float | None = None
    if meta.get("paper") is True:
        after: str | None = None
        for _ in range(MAX_EARLIER_PAGES):
            if time.monotonic() - started > TOTAL_BUDGET_S:
                notes.append(
                    "Reading the earlier sessions took too long; the oldest ones were not read."
                )
                break
            query = {"earlier": "positions", "limit": str(EARLIER_PAGE)}
            if after:
                query["after"] = after
            try:
                doc = await get_json(node, "/api/paper-sessions", query)
            except LiveError as exc:
                notes.append(
                    f"The earlier sessions could not be read ({exc}); only the running session is in this report."
                )
                break
            info = doc.get("paper_session")
            if isinstance(info, dict) and running_start is None:
                running_start = parse_time(info.get("started_at"))
            if doc.get("ready") is False:
                notes.append(
                    "The monitor is still loading its paper journal, so the earlier sessions are not in this report. Run it again in a minute."
                )
                break
            listed = doc.get("sessions")
            if not isinstance(listed, list):
                notes.append("The earlier sessions could not be read (the answer is not readable).")
                break
            oldest_end: float | None = None
            for item in listed:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("sid") or "")
                start_at, end_at = (
                    parse_time(item.get("started_at")),
                    parse_time(item.get("ended_at")),
                )
                sessions.append(
                    {
                        "sid": sid,
                        "started_at": start_at,
                        "ended_at": end_at,
                        "end_reason": item.get("end_reason"),
                        "truncated": item.get("truncated") is True,
                        "rows_total": item.get("rows_total"),
                        "rows_read": len(item.get("rows") or []),
                    }
                )
                oldest_end = (
                    end_at
                    if oldest_end is None or (end_at is not None and end_at < oldest_end)
                    else oldest_end
                )
                if end_at is not None and end_at < period_start - START_SLACK_S:
                    continue  # it ended before the deployment began
                for row in item.get("rows") or []:
                    take(row, sid)
                left = (item.get("rows_total") or 0) - len(item.get("rows") or [])
                if isinstance(left, int) and left > 0:
                    notes.append(
                        f"{left} closed position(s) of the session that ended {_when(end_at)} are not in the monitor's answer (it lists the newest 500)."
                    )
                if item.get("truncated") is True:
                    notes.append(
                        f"The session that ended {_when(end_at)} was stored incomplete; some of its trades may be missing."
                    )
            after = doc.get("next") if isinstance(doc.get("next"), str) else None
            if after is None or (
                oldest_end is not None and oldest_end < period_start - START_SLACK_S
            ):
                break
        else:
            notes.append(
                "There are more earlier sessions than this report reads; the oldest ones were not read."
            )
    else:
        notes.append(
            "This node's monitor keeps no earlier sessions: only the trades closed since it last started are known."
            if node == "mainnet"
            else "The monitor keeps no paper journal, so only the running session is in this report."
        )
    if unattributed:
        notes.append(
            f"{unattributed} closed position(s) of this coin carry no deployment name (an older session) and are left out."
        )
    known = [s["started_at"] for s in sessions if s["started_at"] is not None]
    if running_start is not None:
        known.append(running_start)
    return {
        "rows": list(collected.values()),
        "sessions": sessions,
        "running_start": running_start,
        "known_from": min(known) if known else None,
        "paper": meta.get("paper") is True,
        "notes": notes,
    }


def _when(ts: float | None) -> str:
    return (
        datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC")
        if ts
        else "at an unknown time"
    )


def live_notes(live: dict[str, Any], period_start: float, period_end: float) -> list[str]:
    """
    What the owner must know about the live side: node restarts inside the period (the paper position and the
    strategy's warm-up start again there) and a history that does not reach back to the start.
    """
    notes = list(live["notes"])
    restarts = [
        s
        for s in live["sessions"]
        if s["ended_at"] is not None and period_start < s["ended_at"] < period_end
    ]
    if restarts:
        listed = ", ".join(
            f"{_when(s['ended_at'])} ({str(s['end_reason'] or 'restart').replace('_', ' ')})"
            for s in sorted(restarts, key=lambda s: s["ended_at"])[:6]
        )
        more = f" and {len(restarts) - 6} more" if len(restarts) > 6 else ""
        notes.append(
            f"The node restarted {len(restarts)} time(s) inside the period: {listed}{more}. A restart starts a new "
            "paper session: a paper position is lost and the strategy warms up again, which the backtest does not do."
        )
    known = live["known_from"]
    if known is not None and known > period_start + START_SLACK_S:
        notes.append(
            f"The live history is known only from {_when(known)}, after the deployment began "
            f"({_when(period_start)}); live trades before that are missing, so they show as backtest-only."
        )
    if known is None and live["rows"] == [] and not live["paper"]:
        notes.append("The start of the live history is not known.")
    return notes


# ---- the deployment and its backtest ------------------------------------------------------------------
def _epoch(value: Any) -> float | None:
    return parse_time(value)


def deployment_coins(dep: dict[str, Any]) -> list[str]:
    coins = dep.get("instruments")
    return (
        [c for c in coins if isinstance(c, str)]
        if isinstance(coins, list) and coins
        else [dep["instrument_id"]]
    )


def check_deployment(dep: dict[str, Any], instrument_id: str | None) -> tuple[str, str | None]:
    """
    `(coin, problem)`: the coin that is compared and the plain reason this deployment cannot be, or None.
    """
    coins = deployment_coins(dep)
    coin = instrument_id or coins[0]
    if coin not in coins:
        return coin, f"{coin} is not one of the coins of this deployment ({', '.join(coins)})."
    if dep.get("dry_run") or not dep.get("places_orders") or dep.get("flatten_only"):
        return coin, (
            "This deployment placed no orders (it is a dry run, log-only or flatten-only), so it has no trades to "
            "compare with a backtest."
        )
    product = coin.split("-")[-1].split(".")[0]
    if product not in ("LINEAR", "INVERSE"):
        return (
            coin,
            f"{coin} is not a LINEAR or INVERSE coin. A Realistic backtest needs the mark price, which only those have.",
        )
    return coin, None


def comparison_key(deployment_id: str, instrument_id: str) -> str:
    return f"{deployment_id}|{instrument_id}"


def _interval_of(bar_type: Any) -> str | None:
    match = re.search(
        r"-(\d+-(?:SECOND|MINUTE|HOUR|DAY|WEEK|MONTH))-[A-Z]+-[A-Z]+$", str(bar_type or "")
    )
    return match.group(1) if match else None


def _balance(st: Any, node: str) -> tuple[float | None, str]:
    """
    The account balance the lab knows for the node: the demo node's paper starting balance, else none.
    """
    if node == "demo":
        try:
            value = st.settings.paper_balance()
        except Exception:
            value = None
        if value and value > 0:
            return float(value), "paper_setting"
    return None, "default"


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def register_comparison_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., security.Session],
    mutation: Callable[..., security.Session],
    start_backtest: Callable[..., Awaitable[dict[str, Any]]],
) -> None:
    """
    `start_backtest(body, request, None)` is the route function of `POST /api/backtests`: the comparison starts its
    backtest through exactly the same path (data download, guards, slippage default) as a person does.
    """

    def deployment_of(st: Any, deployment_id: str) -> dict[str, Any]:
        dep = st.deployments.get(deployment_id)
        if dep is None:
            raise _fail(404, "not_found", "deployment not found")
        return dep  # type: ignore[no-any-return]

    def reader(st: Any) -> GetJson:
        hook = getattr(st, "comparison_live", None)
        return hook if hook is not None else default_get_json

    def job_view(job: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": job["id"],
            "state": job["state"],
            "phase": job["phase"],
            "progress": job["progress"],
            "error": job["error"],
            "created_at": job["created_at"],
            "finished_at": job["finished_at"],
            "slippage_bps": job.get("slippage_bps"),
            "slippage_source": job.get("slippage_source"),
        }

    def head(st: Any, dep: dict[str, Any], coin: str, problem: str | None) -> dict[str, Any]:
        return {
            "deployment": {
                "id": dep["id"],
                "label": dep["label"],
                "strategy_name": dep["strategy_name"],
                "strategy_version": dep["strategy_version"],
                "node": dep["node"],
                "state": dep["state"],
                "created_at": dep["created_at"],
                "stopped_at": dep["stopped_at"],
                "sizing_leverage": dep["sizing_leverage"],
            },
            "instrument_id": coin,
            "instruments": deployment_coins(dep),
            "eligible": problem is None,
            "problem": problem,
            "stored_slippage": stored_slippage(st.db, coin),
            "default_slippage": DEFAULT_SLIPPAGE_BPS,
            "min_fills": MIN_MEASURED_FILLS,
        }

    # ---- start ----------------------------------------------------------------------------------
    @app.post("/api/deployments/{deployment_id}/comparison", status_code=202)
    async def start_comparison(
        deployment_id: str,
        request: Request,
        instrument_id: str | None = None,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = get_state(request)
        dep = deployment_of(st, deployment_id)
        coin, problem = check_deployment(dep, instrument_id)
        if problem:
            raise _fail(422, "comparison_not_possible", problem)
        key = comparison_key(deployment_id, coin)
        earlier = [st.backtests.get(i) for i in st.backtests.comparison_ids(key)]
        if any(j is not None and j["state"] not in TERMINAL_STATES for j in earlier):
            raise _fail(
                409,
                "comparison_running",
                "A comparison of this deployment and coin is still being prepared or run. Wait for it to finish.",
            )
        row = st.db.get_version(dep["strategy_id"], dep["strategy_version"])
        if row is None:
            raise _fail(
                409,
                "strategy_gone",
                "The strategy version this deployment ran is no longer stored.",
            )
        compiled = compile_graph(json.loads(row["graph_json"]))
        if not compiled.ok or compiled.code is None or compiled.code_sha256 is None:
            raise _fail(
                409,
                "code_changed",
                "The stored strategy version no longer compiles, so it cannot be replayed.",
            )
        if compiled.code_sha256 != dep["code_sha256"]:
            raise _fail(
                409,
                "code_changed",
                "The stored strategy version now compiles to different code than the deployment ran "
                "(the compiler changed since). A backtest of it would not replay this deployment.",
            )
        interval = compiled.info.get("interval")
        step = interval_seconds(interval) if interval else 60
        created = _epoch(dep["created_at"])
        if created is None:
            raise _fail(409, "no_start", "This deployment has no start time.")
        stopped = _epoch(dep["stopped_at"])
        running = stopped is None
        end = stopped if stopped is not None else time.time()
        end = float(int(end // 60) * 60) if running else float(end)
        start = created
        limited = False
        if (end - start) / 86400.0 > REALISTIC_MAX_DAYS:
            start, limited = end - REALISTIC_MAX_DAYS * 86400.0, True
        if end - start < step:
            raise _fail(
                422,
                "period_too_short",
                "The deployment ran for less than one candle of its strategy, so there is nothing to compare.",
            )
        balance, balance_source = _balance(st, dep["node"])
        fields: dict[str, Any] = {
            "source": "strategy",
            "strategy_id": dep["strategy_id"],
            "version": dep["strategy_version"],
            "instrument_id": coin,
            "start": _iso_utc(start),
            "end": _iso_utc(end),
            "leverage": min(100.0, max(1.0, float(dep["sizing_leverage"] or 1.0))),
            "mode": "realistic",
            # Patch D66: the demo node trades on the paper account, which has no funding; the mainnet node pays it
            "funding": dep["node"] == "mainnet",
            "inputs": dep["inputs"] or {},
            "name": f"Comparison of {dep['label']}"[:120],
        }
        if balance is not None:
            fields["starting_balance"] = balance
        body = BacktestRequest(**fields)
        created_job = await start_backtest(body, request, None)
        info = {
            "deployment_id": deployment_id,
            "instrument_id": coin,
            "node": dep["node"],
            "period_start": start,
            "period_end": end,
            "limited": limited,
            "deployment_running": running,
            "starting_balance": body.starting_balance,
            "balance_source": balance_source,
            "interval": interval,
            "leverage": body.leverage,
            "started_at": time.time(),
        }
        st.backtests.mark_comparison(created_job["id"], key, info)
        # The new run replaces the earlier comparison backtest of this deployment and coin, which is deleted.
        for old in earlier:
            if old is not None and old["state"] in TERMINAL_STATES:
                st.backtests.delete(old["id"])
        st.db.audit(
            "user",
            "comparison_start",
            {"deployment_id": deployment_id, "instrument_id": coin, "job_id": created_job["id"]},
        )
        return await comparison_view(st, dep, coin, problem=None)

    # ---- read -----------------------------------------------------------------------------------
    async def comparison_view(
        st: Any, dep: dict[str, Any], coin: str, problem: str | None
    ) -> dict[str, Any]:
        out = head(st, dep, coin, problem)
        ids = st.backtests.comparison_ids(comparison_key(dep["id"], coin))
        job = st.backtests.get(ids[0]) if ids else None
        if job is None:
            return {**out, "state": "none", "message": problem or "No comparison has been run yet."}
        info = (job["params"] or {}).get("comparison") or {}
        out["backtest"] = job_view(job)
        out["period"] = {
            "start": _iso_utc(info["period_start"]) if info.get("period_start") else None,
            "end": _iso_utc(info["period_end"]) if info.get("period_end") else None,
            "limited_to_days": REALISTIC_MAX_DAYS if info.get("limited") else None,
            "deployment_running": bool(info.get("deployment_running")),
            "starting_balance": info.get("starting_balance"),
            "balance_source": BALANCE_SOURCES.get(
                info.get("balance_source"), "the Backtest default"
            ),
        }
        state = job["state"]
        if state in ("failed", "timeout", "cancelled"):
            return {**out, "state": "failed", "message": job["error"] or f"The backtest {state}."}
        if state != "completed":
            if job["phase"] in ("downloading_data", "forecasting"):
                text = (
                    "Downloading the mark price and candle data"
                    if job["phase"] == "downloading_data"
                    else "Preparing the Kronos forecasts"
                )
                return {**out, "state": "preparing", "message": text}
            return {
                **out,
                "state": "running",
                "message": "The backtest is running."
                if state == "running"
                else "The backtest is waiting for the backtester.",
            }
        result = st.backtests.result(job["id"])
        if result is None:
            return {
                **out,
                "state": "failed",
                "message": "The backtest result is no longer stored. Run it again.",
            }
        if ran_mode_of(result) != "realistic":
            return {
                **out,
                "state": "failed",
                "message": "The backtest did not run in Realistic mode, so it cannot be compared. Run it again.",
            }
        report = await make_report(st, dep, coin, job, result, info)
        return {**out, "state": "ready", "message": "", "report": report}

    def funding_view(
        job: dict[str, Any], realistic: dict[str, Any], summary: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Patch D66: whether funding was counted in the comparison backtest. The paper account of the demo node has no
        funding, so its comparison runs without it; the mainnet node's runs with it. `counted` is what the backtest
        says it applied, never what was asked.
        """
        asked = bool(((job.get("params") or {}).get("requested") or {}).get("funding"))
        block = realistic.get("funding") if isinstance(realistic.get("funding"), dict) else {}
        counted = bool(block.get("applied"))
        total = summary.get("funding_total") if counted else None
        if counted:
            note = (
                f"Funding was counted in the backtest ({(total or 0.0):+,.2f} USDT in all). The live trades of the Mainnet "
                "node pay it too."
            )
        elif asked:
            note = (
                "Funding was asked for but the backtest did not count it (see its warnings), so its profit does "
                "not include funding."
            )
        else:
            note = (
                "Funding was not counted in the backtest: the Demo node trades on a paper account, which has no "
                "funding."
            )
        # the totals table adds up each trade's own profit on both sides: the backtest's profit before funding
        # (`comparison.backtest_trade`) and the live position's realised profit (expected to leave funding out: to be
        # confirmed on the first mainnet run)
        note += " The totals above are before funding on both sides (each trade's profit, without the funding line)."
        return {"asked": asked, "counted": counted, "total": total, "note": note}

    async def make_report(
        st: Any,
        dep: dict[str, Any],
        coin: str,
        job: dict[str, Any],
        result: dict[str, Any],
        info: dict[str, Any],
    ) -> dict[str, Any]:
        start, end = float(info["period_start"]), float(info["period_end"])
        trades = result.get("trades") if isinstance(result.get("trades"), list) else []
        summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
        total = summary.get("trades") if isinstance(summary.get("trades"), int) else None
        interval = _interval_of((job["params"] or {}).get("bar_type"))
        live: dict[str, Any] | None = None
        live_problem: str | None = None
        try:
            live = await read_live(reader(st), dep["node"], dep["id"], coin, start, end)
        except LiveError as exc:
            live_problem = f"Live trades cannot be read now: {exc}. The backtest below is complete; run the comparison again later."
        except Exception:
            LOG.exception("reading the live trades failed")
            live_problem = "Live trades cannot be read now (an unexpected error). Run the comparison again later."
        report = build_report(
            live_rows=live["rows"] if live else [],
            backtest_rows=trades,
            period_start=start,
            period_end=end,
            interval_s=interval_seconds(interval) if interval else None,
            backtest_total=total,
            drop_closing_after_end=bool(info.get("deployment_running")),
        )
        notes = list(report["notes"])
        if live is None:
            report["pairs"], report["only_backtest"] = [], []
            report["counts"].update(
                matched=0, only_backtest=0, only_backtest_listed=0, pairs_listed=0
            )
            report["slippage"] = {**report["slippage"], "can_save": False, "ready": []}
            report["totals"]["live"] = None
        else:
            notes = live_notes(live, start, end) + notes
        if info.get("limited"):
            notes.append(
                f"The deployment ran longer than a Realistic backtest holds. Only its last {REALISTIC_MAX_DAYS} days "
                f"are compared, from {_iso_utc(start)}."
            )
        if info.get("deployment_running"):
            notes.append(
                f"The deployment is still running. The period ends at {_iso_utc(end)}, when the comparison was started; "
                "live trades that began later, or that closed after it, are not counted."
            )
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        realistic = meta.get("realistic") if isinstance(meta.get("realistic"), dict) else {}
        report["funding"] = funding_view(job, realistic, summary)
        if realistic.get("mark_holes"):
            notes.append(
                f"The mark price data has {realistic['mark_holes']} hole(s) in the period ({realistic.get('mark_hole_minutes')} minutes); "
                "there the backtest judged stops and targets on the candle high and low."
            )
        if realistic.get("gap_exits"):
            notes.append(
                f"{realistic['gap_exits']} backtest stop exit(s) were priced from the mark price after a gap, not from the stop level; they give no slippage sample."
            )
        if isinstance(summary.get("open_position"), dict):
            notes.append("The backtest ended with a position still open; it is not in the list.")
        notes.append(
            "The backtest starts with no history at the start of the period. A live strategy may have warmed up on "
            "earlier candles, so the first trades can differ for that reason."
        )
        if info.get("balance_source") != "paper_setting":
            notes.append(
                f"The backtest used the Backtest default balance ({info.get('starting_balance'):,.0f} USDT) because the lab does not know this node's balance."
            )
        report["notes"] = notes
        report["live"] = {
            "available": live is not None,
            "message": live_problem,
            "known_from": _iso_utc(live["known_from"]) if live and live["known_from"] else None,
            "sessions": [
                {
                    "sid": s["sid"],
                    "started_at": _iso_utc(s["started_at"]) if s["started_at"] else None,
                    "ended_at": _iso_utc(s["ended_at"]) if s["ended_at"] else None,
                    "end_reason": s["end_reason"],
                }
                for s in (live["sessions"] if live else [])
                if s["ended_at"] is None or s["ended_at"] >= start - START_SLACK_S
            ],
        }
        report["backtest_link"] = f"/backtest?id={job['id']}"
        slip = report["slippage"]
        stored = stored_slippage(st.db, coin)
        slip["stored"] = stored
        slip["would_store"] = numbers_to_store(slip, stored) if live is not None else None
        return report

    @app.get("/api/deployments/{deployment_id}/comparison")
    async def get_comparison(
        deployment_id: str,
        request: Request,
        instrument_id: str | None = None,
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        st = get_state(request)
        dep = deployment_of(st, deployment_id)
        coin, problem = check_deployment(dep, instrument_id)
        return await comparison_view(st, dep, coin, problem)

    # ---- store the measured slippage -------------------------------------------------------------
    @app.post("/api/deployments/{deployment_id}/comparison/slippage")
    async def store_measured(
        deployment_id: str,
        request: Request,
        instrument_id: str | None = None,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = get_state(request)
        dep = deployment_of(st, deployment_id)
        coin, problem = check_deployment(dep, instrument_id)
        if problem:
            raise _fail(422, "comparison_not_possible", problem)
        view = await comparison_view(st, dep, coin, None)
        if view["state"] != "ready":
            raise _fail(
                409, "comparison_not_ready", "There is no finished comparison to take numbers from."
            )
        report = view["report"]
        if not report["live"]["available"]:
            raise _fail(
                409,
                "live_unavailable",
                report["live"]["message"] or "Live trades cannot be read now.",
            )
        chosen = numbers_to_store(report["slippage"], stored_slippage(st.db, coin))
        if chosen is None:
            counts = {k: v["count"] for k, v in report["slippage"]["kinds"].items()}
            raise _fail(
                422,
                "too_few_fills",
                f"At least {MIN_MEASURED_FILLS} matched fills of a kind are needed before its number can be stored "
                f"(found: candle close {counts['candle_close']}, stop {counts['stop']}, target {counts['target']}).",
                counts=counts,
            )
        record = {
            **{k: chosen[k] for k in SLIPPAGE_KINDS},
            "counts": chosen["counts"],
            "assumed": chosen["assumed"],
            "measured_kinds": chosen["measured_kinds"],
            "matched": report["counts"]["matched"],
            "measured_at": _iso_utc(time.time()),
            "deployment_id": deployment_id,
        }
        st.db.kv_set(COIN_KEY + coin, record)
        st.db.audit("user", "coin_slippage_store", {"instrument_id": coin, **record})
        return {"instrument_id": coin, "setting": record}

    # ---- the stored setting of a coin --------------------------------------------------------------
    def valid_coin(instrument_id: str) -> str:
        if not INSTRUMENT_ID_RE.fullmatch(instrument_id):
            raise _fail(422, "bad_request", "instrument_id must look like BTCUSDT-LINEAR.BYBIT")
        return instrument_id

    @app.get("/api/slippage/{instrument_id}")
    async def get_coin_slippage(
        instrument_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = get_state(request)
        coin = valid_coin(instrument_id)
        return {
            "instrument_id": coin,
            "setting": stored_slippage(st.db, coin),
            "defaults": DEFAULT_SLIPPAGE_BPS,
        }

    @app.delete("/api/slippage/{instrument_id}")
    async def clear_coin_slippage(
        instrument_id: str, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = get_state(request)
        coin = valid_coin(instrument_id)
        had = stored_slippage(st.db, coin) is not None
        st.db.kv_delete(COIN_KEY + coin)
        if had:
            st.db.audit("user", "coin_slippage_clear", {"instrument_id": coin})
        return {
            "instrument_id": coin,
            "setting": None,
            "cleared": had,
            "defaults": DEFAULT_SLIPPAGE_BPS,
        }
