"""
platform-api: FastAPI application (single uvicorn process).

Everything under `/api` except `/api/health` and `/api/auth/*` requires the signed session cookie;
every state-changing request additionally needs the Host/Origin allowlist and the CSRF header.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.exceptions import HTTPException as StarletteHTTPException
from zevs_premium.launcher import health_field

from . import (
    backtest_export,
    backtest_prep,
    catalog_ops,
    comparison_routes,
    coverage,
    data_version,
    instruments_sync,
    layouts,
    monitor_bars,
    runtime_settings,
    security,
    sizing_check,
    strategy_io,
    supplementary,
    tab_layouts,
)
from . import backtests as backtests_module
from . import (
    feeds_backtest as fb,
)
from . import (
    forecast_prep as fp,
)
from .backtest_cleanup import CleanupService, copy_keys
from .backtest_cleanup_routes import register_cleanup_routes
from .backtests import BacktestError, BacktestRequest, BacktestService, validate_market
from .candle_routes import register_candle_routes
from .compiler import compile_graph, kronos, registry, timeframes
from .compiler.codegen import COMPILER_VERSION
from .compiler.registry import SECOND_INTERVALS
from .compiler.variables import check_input_combination, check_input_values
from .compiler.volume_profile import PRECISE_BACKTEST_MESSAGE
from .config import Config, load_config
from .coverage_routes import register_coverage_routes
from .data_jobs import DataJobService
from .db import (
    Database,
)
from .deployments import (
    NODE_STATUS_MAX_AGE_SECS,
    DeployError,
    DeploymentService,
    DeployRequest,
    KillRequest,
    ResumeRequest,
    StopRequest,
    node_status_age,
)
from .downloader import (
    CATEGORY,
    DownloadError,
    list_public_instruments,
    parse_request,
)
from .forecast_prep import PrepError
from .forecast_service import ForecastService, summary_json
from .funding import FundingService
from .instruments_routes import register_instrument_routes
from .nodes import MAINNET as MAINNET_NODE
from .premium_routes import register_premium_routes
from .safefs import read_json_nofollow
from .settings_routes import parse_paper_state, register_settings_routes
from .settings_service import SettingsService
from .sign_in import SignIn
from .sign_in_routes import SignInState, register_sign_in_routes
from .update_check import Checker, register_update_routes

VERSION = "1.1.4"


def _engine_version() -> str | None:
    """
    The NautilusTrader version installed in this image (distribution metadata).
    """
    try:
        from importlib import metadata

        return metadata.version("nautilus-trader")
    except Exception:
        return None


@dataclass
class State:
    config: Config
    db: Database
    backtests: BacktestService
    data_jobs: DataJobService
    deployments: DeploymentService
    limiter: security.LoginLimiter
    revoked: security.Revocations
    http: httpx.AsyncClient
    redis: Any | None
    instruments_cache: dict[str, tuple[float, list[dict[str, str]]]]
    settings: SettingsService
    # synchronized Bybit instrument registry (Patch 1.2)
    instruments: instruments_sync.InstrumentRegistry
    # serialises settings mutations (mode, keys, paper account)
    settings_lock: asyncio.Lock
    # wrong password re-entries for settings changes (separate from the login limiter)
    reauth_limiter: security.LoginLimiter
    # test hook: transport for the signed exchange "Test connection" request (None = real network)
    exchange_transport: httpx.AsyncBaseTransport | None = None
    # Patch 5.3: the optional Kronos forecaster (status, backtest pre-flight and forecast preparation)
    forecasts: ForecastService | None = None
    # Patch D62a: the second node (real money). None = not configured (MAINNET_DEPLOY_DIR empty) or its
    # folder could not be opened (`mainnet_error` says why); the demo node is not affected by either.
    deployments_mainnet: DeploymentService | None = None
    mainnet_error: str | None = None
    # Patch D64: the data a backtest waits for before it is queued (mark price candles, the series of its
    # higher timeframes and Kronos blocks)
    data_prep: backtest_prep.BacktestPrep | None = None
    # Patch D65: test hook, replaces the reader of the dashboards in a deployment comparison (None = the real one)
    comparison_live: Any | None = None


# Patch 5.4: a node status older than this says nothing about which strategies run (see `_live_kronos_active`)
KRONOS_STATUS_MAX_AGE_S = 60.0


def _state(request: Request) -> State:
    return request.app.state.platform


def auth(request: Request) -> security.Session:
    st = _state(request)
    return security.require_session(st.config, request, st.revoked)


def mutation(request: Request) -> security.Session:
    st = _state(request)
    return security.require_mutation(st.config, request, st.revoked)


# ---- request models ----------------------------------------------------------------------------
class StrategyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    graph: dict[str, Any] | None = None


class StrategyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    graph: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=200)


class CompileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int | None = Field(default=None, ge=1)
    # D2: for a version that was deployed (its stored module is kept), save the fresh compile as a
    # NEW version instead of refusing; the deployed version's row is never modified
    as_new_version: bool = False


class CatalogDeleteBody(BaseModel):
    """
    Patch D9: `DELETE /api/data/catalog/{bar_type}`; `confirm_recorded` acknowledges that a
    live-recorded series cannot be downloaded again.
    """

    model_config = ConfigDict(extra="forbid")
    confirm_recorded: StrictBool = False


BAR_TYPE_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
CATALOG_DELETE_LOCK_SECS = 10.0


class StatelessCompile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    graph: dict[str, Any]
    include_code: bool = True


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


# ---- helpers -----------------------------------------------------------------------------------
def _compile_summary(result: Any, *, include_code: bool) -> dict[str, Any]:
    body = result.to_json()
    if not include_code:
        body.pop("code", None)
    return body


def _version_public(row: dict[str, Any], *, include_code: bool = False) -> dict[str, Any]:
    issues = json.loads(row["issues_json"] or "{}")
    out = {
        "strategy_id": row["strategy_id"],
        "version": row["version"],
        "graph": json.loads(row["graph_json"]),
        "graph_sha256": row["graph_sha256"],
        "code_sha256": row["code_sha256"],
        "compiler_version": row["compiler_version"],
        "compile_ok": bool(row["compile_ok"]),
        "errors": issues.get("errors", []),
        "warnings": issues.get("warnings", []),
        "info": json.loads(row["info_json"] or "{}"),
        "created_at": row["created_at"],
        "note": row["note"],
    }
    if include_code:
        out["code"] = row["code"]
    return out


def _strategy_public(row: dict[str, Any]) -> dict[str, Any]:
    info = json.loads(row.get("info_json") or "{}") if row.get("info_json") else {}
    return {
        "id": row["id"],
        "name": row["name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "current_version": row["current_version"],
        "compile_ok": bool(row.get("compile_ok")) if row.get("compile_ok") is not None else None,
        "code_sha256": row.get("code_sha256"),
        "graph_sha256": row.get("graph_sha256"),
        "instrument_id": info.get("instrument_id"),
        "interval": info.get("interval"),
        "places_orders": info.get("places_orders"),
        # Patch D45c: the other coins its Market bars blocks read (only present when there are any)
        **(
            {"other_coins": [f["instrument_id"] for f in feeds]}
            if (feeds := supplementary.feed_summary(info))
            else {}
        ),
    }


def _store_version(
    st: State, sid: str, graph: dict[str, Any], note: str | None = None
) -> dict[str, Any]:
    result = compile_graph(graph)
    version = st.db.add_version(sid, graph, result.to_json(), note)
    row = st.db.get_version(sid, version)
    assert row is not None
    return _version_public(row)


def _empty_graph(name: str) -> dict[str, Any]:
    return {"schema_version": registry.SCHEMA_VERSION, "name": name, "nodes": [], "edges": []}


def _graphs_equal(a: Any, b: Any) -> bool:
    return bool(a == b)


def _refuse_model(graph: Any) -> None:
    """
    This version forecasts with the base Kronos model only: a graph that names another one is refused
    before it is saved, imported, backtested or deployed.
    """
    message = kronos.refused_model(graph)
    if message:
        raise HTTPException(422, detail=error_body(kronos.MODEL_REFUSED_CODE, message))


def _export_document(
    st: State, sid: str, version: int
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    """
    Patch D17: the export document of one stored version as `(strategy row, version row,
    pretty JSON text, file name)`.
    """
    row = st.db.get_strategy(sid)
    if row is None:
        raise HTTPException(404, detail=error_body("not_found", "strategy not found"))
    vrow = st.db.get_version(sid, version)
    if vrow is None:
        raise HTTPException(404, detail=error_body("not_found", "version not found"))
    graph = json.loads(vrow["graph_json"])
    desc = graph.get("description") if isinstance(graph, dict) else None
    doc = strategy_io.build_export(
        name=row["name"],
        row=vrow,
        description=desc if isinstance(desc, str) else None,
        now=time.time(),
    )
    return row, vrow, json.dumps(doc, indent=2), strategy_io.safe_filename(row["name"], version)


async def _read_node_status(st: State, node: str = "demo") -> dict[str, Any] | None:
    """
    The status a node service publishes to Redis (Patch D62a: `node` is "demo" or "mainnet"; each has its
    own key, named by its own trader id). None when there is none (node down) or it cannot be read.
    """
    if st.redis is None:
        return None
    key = st.config.mainnet_node_status_key if node == MAINNET_NODE else st.config.node_status_key
    try:
        raw = await st.redis.get(key)
    except Exception:
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _service_for_environment(st: State, environment: str | None) -> DeploymentService:
    """
    Patch D62a: the node service a deployment request goes to. No environment or `demo`: the demo node
    (what it always meant). The environment the second node is set to (`mainnet`, or `testnet`): the
    mainnet node. Anything else is refused. An API without a second node (MAINNET_DEPLOY_DIR empty)
    answers exactly as before.
    """
    if environment in (None, "demo"):
        return st.deployments
    configured = st.config.mainnet_deploy_dir is not None
    if not configured:
        return st.deployments  # one node: the old rules decide
    if environment != st.config.mainnet_environment:
        raise DeployError(
            409,
            "no_node_for_environment",
            f"no node runs {str(environment).upper()}: the second node is set to "
            f"{st.config.mainnet_environment.upper()}, the paper node runs Demo. Nothing was deployed.",
            {"environment": environment, "mainnet_node_environment": st.config.mainnet_environment},
        )
    if st.deployments_mainnet is None:
        raise DeployError(
            503,
            "mainnet_node_unavailable",
            "the mainnet node's deployment folder could not be opened"
            + (f" ({st.mainnet_error})" if st.mainnet_error else "")
            + ". Nothing was deployed.",
            {"node": MAINNET_NODE},
        )
    return st.deployments_mainnet


def _service_for_node(st: State, node: str | None) -> DeploymentService:
    if node in (None, "demo"):
        return st.deployments
    if st.deployments_mainnet is None:
        raise DeployError(
            503,
            "mainnet_node_unavailable",
            "the mainnet node is not configured on this API"
            + (f" ({st.mainnet_error})" if st.mainnet_error else ""),
            {"node": MAINNET_NODE},
        )
    return st.deployments_mainnet


def _service_for_deployment(
    st: State, deployment_id: str, node: str | None = None
) -> DeploymentService:
    """
    The node service a deployment belongs to (by its row; an id that is unknown goes to the demo node,
    which answers "not found" as it always did).
    """
    row = st.db.one("SELECT node FROM deployments WHERE id=?", (deployment_id,))
    return _service_for_node(st, row.get("node") if row else node)


def _services(st: State) -> list[DeploymentService]:
    second = getattr(st, "deployments_mainnet", None)
    return [st.deployments, *([second] if second else [])]


async def _initialize_settings(st: State) -> None:
    """
    Create `settings.json` once the starting mode can be decided SAFELY (see
    `SettingsService.seed_decision`): a node that runs a real environment in legacy .env mode is
    never silently moved to paper. Retries until it succeeds; until then the node keeps its legacy
    mode and Settings shows "choose the mode".
    """
    try:
        while True:
            if st.settings.try_initialize(await _read_node_status(st)):
                return
            if st.settings.read_optional() is not None:
                return
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        raise
    except Exception:  # never take the API down: the user can still choose the mode by hand
        return


async def _read_spec(
    st: State, instrument_id: str, bar_type: str | None
) -> tuple[dict[str, Any] | None, float | None]:
    """
    Sizing limits and latest close for the pre-run checks: the data catalog first; an
    instrument that has no catalog data yet falls back to the synced registry limits
    (Patch 1.2, last price of the last sync). `(None, None)` when neither knows it.
    """
    found = await asyncio.to_thread(
        sizing_check.read_instrument, st.config.catalog_dir, instrument_id, bar_type
    )
    row = st.db.instrument_get(instrument_id)
    if found is None:
        found = instruments_sync.spec_from_row(row)
    elif row is not None and row.get("max_mkt_qty") and not found[0].get("max_market_quantity"):
        # Patch D80: the catalog's instrument has no market-order maximum; the synced registry does
        found = ({**found[0], "max_market_quantity": row["max_mkt_qty"]}, found[1])
    return found if found else (None, None)


async def _read_paper_state(st: State) -> dict[str, Any] | None:
    """
    The last stored paper account (written by the node's supervisor), or None.
    """
    if st.redis is None:
        return None
    try:
        raw = await st.redis.get(st.config.paper_state_key)
    except Exception:
        return None
    return parse_paper_state(raw)


async def _open_positions(st: State, node: str = "demo") -> dict[str, Any]:
    """
    Open positions as reported by the node's reporter actor (paper account and real venue
    account alike). The Redis cache index is NOT used: it is empty with CACHE_BACKEND=none, after
    a scope purge or before the cache flushes, so a count from it can wrongly say "0". When the
    node does not report positions (old node, stale report) the count is unknown (None) and
    callers must treat it as such. Patch D62a: `node` picks the node service that is asked.
    """
    status = await _read_node_status(st, node)
    account = (status or {}).get("account") or {}
    if (
        status
        and account.get("positions_known")
        and not account.get("stale")
        and isinstance(account.get("positions"), list)
    ):
        ids = sorted(f"{p.get('instrument_id')} {p.get('side')}" for p in account["positions"])
        source = (
            "paper account (node status)" if account.get("paper") else "venue account (node status)"
        )
        # Patch D25: working + in-flight orders of the venue (the engine switch needs both at zero);
        # None when the node does not report them (an older node)
        orders = account.get("orders_open") if account.get("orders_known") else None
        return {"count": len(ids), "ids": ids[:50], "source": source, "orders_open": orders}
    return {
        "count": None,
        "ids": [],
        "source": "unavailable (node reports no positions)",
        "orders_open": None,
    }


def deployment_state_of(states: list[str | None]) -> str | None:
    """
    Patch 3.1: the overall state of a deployment from the node states of its instances: `running` (all
    loaded), `degraded` (some loaded, some not), otherwise the common state (`loading`,
    `paused_restart`, `needs_restart`, `error`). None when the node reports nothing for it.
    """
    known = [s for s in states if s]
    if not known:
        return None
    if "kill_incomplete" in known:  # Patch 3.3: the exit did not finish, the strategy keeps trying
        return "kill_incomplete"
    if all(s == "killed" for s in known):  # Patch 3.3: killed, waiting for the API to finalise it
        return "killed"
    loaded = sum(1 for s in known if s == "loaded")
    if loaded == len(states):
        return "running"
    if loaded:
        return "degraded"
    for state in ("loading", "needs_restart", "paused_restart"):
        if state in known:
            return state if len(set(known)) == 1 or state == "loading" else "error"
    return "error"


def _with_node_state(row: dict[str, Any], status: dict[str, Any] | None) -> dict[str, Any]:
    """
    An active deployment plus what the node reports for it (Patch 3.0): the multi engine publishes a
    list (`deployments`), the single engine one entry (`deployment`). Patch 3.1: one entry per instance
    (`instances`: coin, strategy id, state, error, risk cap) and the overall `deployment_state`; a
    multi-instrument deployment's instances are reported under the key `<deployment id>:<slot>`.
    """
    status = status or {}
    reported = {d.get("id"): d for d in status.get("deployments") or [] if isinstance(d, dict)}
    one = status.get("deployment") or {}
    if one.get("id"):
        reported.setdefault(one["id"], one)
    multi = int(row.get("instrument_count") or 1) > 1
    instances = []
    for inst in row.get("instances") or []:
        node = reported.get(f"{row['id']}:{inst['slot']}" if multi else row["id"]) or {}
        instances.append(
            {
                **inst,
                "state": node.get("state"),
                "error": node.get("error"),
                "risk_cap": node.get("risk_cap"),
                # Patch 3.3: why the cap is what it is, handler timing, order budget, kill report
                "risk_cap_note": node.get("risk_cap_note"),
                "watchdog": node.get("watchdog"),
                "order_budget": node.get("order_budget"),
                # Patch D63: the size limits the node itself enforces and what it refused
                "order_limits": node.get("order_limits"),
                "kill": node.get("kill"),
                # Patch 5.3: the Kronos forecaster as this strategy sees it (None: no Kronos block)
                "forecast": node.get("forecast"),
                # Patch D45c: the other coins' feed status of this instance (None: no Market bars block)
                "feeds": node.get("feeds"),
                # Patch D45d: why a loading instance waits a moment before it starts (None otherwise)
                "start_wait": node.get("start_wait"),
                "since": node.get("since"),
            }
        )
    states = [i["state"] for i in instances]
    overall = deployment_state_of(states)
    if multi:
        node_state = {"running": "loaded"}.get(overall or "", overall)
        errors = [f"{i['instrument_id']}: {i['error']}" for i in instances if i["error"]]
        node_error = "; ".join(errors) if errors else None
    else:
        node = instances[0] if instances else {}
        node_state, node_error = node.get("state"), node.get("error")
    alerts = []
    for inst in instances:
        coin = str(inst["instrument_id"]).split("-", 1)[0]
        for kind, source in (
            ("watchdog", inst.get("watchdog")),
            ("order_budget", inst.get("order_budget")),
            ("order_limits", inst.get("order_limits")),
        ):
            if isinstance(source, dict) and source.get("alert"):
                alerts.append(
                    {
                        "kind": kind,
                        "instrument_id": inst["instrument_id"],
                        "text": f"{coin}: {source['alert']}",
                    }
                )
    for (
        inst
    ) in instances:  # Patch 5.3: a Kronos block without its forecaster (the strategy keeps running)
        forecast = inst.get("forecast")
        if isinstance(forecast, dict) and forecast.get("state") == "unavailable":
            coin = str(inst["instrument_id"]).split("-", 1)[0]
            alerts.append(
                {
                    "kind": "forecast",
                    "instrument_id": inst["instrument_id"],
                    "text": f"{coin}: Kronos forecaster: {forecast.get('message') or 'unavailable'}; "
                    "until it is back, the Kronos block has at most its last forecast, and none once "
                    "that is too old",
                }
            )
    # Patch D45c: an other coin's stream is stale (the strategy keeps running)
    for inst in instances:
        feeds = inst.get("feeds")
        if isinstance(feeds, dict) and feeds.get("alert"):
            coin = str(inst["instrument_id"]).split("-", 1)[0]
            alerts.append(
                {
                    "kind": "feed",
                    "instrument_id": inst["instrument_id"],
                    "text": f"{coin}: other coins: {feeds['alert']}; the blocks on those coins hold their "
                    "last values until bars flow again",
                }
            )
    for inst in instances:  # Patch 3.3: a kill that has not closed everything stays visible
        kill = inst.get("kill")
        if isinstance(kill, dict) and kill.get("state") == "incomplete":
            alerts.append(
                {
                    "kind": "kill_incomplete",
                    "instrument_id": inst["instrument_id"],
                    "text": kill.get("alert")
                    or "KILL INCOMPLETE: positions are still open: close them on Bybit, then Stop this deployment",
                }
            )
    return {
        **row,
        "alerts": alerts,
        "paused_restart": "paused_restart" in states,
        "node_state": node_state,
        "node_error": node_error,
        "deployment_state": overall,
        "instances": instances,
    }


async def _live_kronos_active(st: State) -> bool:
    """
    Patch 5.4: is a deployed strategy running a Kronos block (it asks the forecaster at its bar closes)?
    The Monitor's chart forecasts give way to it. With deployments active but the node status unreadable or stale
    (no redis, an error, a missing key, bad JSON) the answer is yes: unknown protects the live strategies.
    """
    try:
        for service in _services(st):
            active = service.active()
            if not active:
                continue
            status = await _read_node_status(st, getattr(service, "node", "demo"))
            age = node_status_age(status)
            if status is None or age is None or age > KRONOS_STATUS_MAX_AGE_S:
                return True
            for row in active:
                view = _with_node_state(row, status)
                if any(i.get("forecast") for i in view.get("instances") or []):
                    return True
    except Exception:
        return True
    return False


def _node_status_public(status: dict[str, Any] | None) -> dict[str, Any]:
    age = node_status_age(status)
    if status is None:
        return {
            "available": False,
            "reason": "no status published (node down or not yet recreated)",
        }
    return {
        "available": age is not None and age <= NODE_STATUS_MAX_AGE_SECS,
        "age_seconds": age,
        **status,
    }


async def _nodes_public(st: State) -> dict[str, Any]:
    """
    Patch D62a: the status of both node services for the answers that carry a `nodes` object. The old
    fields of those answers keep describing the demo node, as before the patch.
    """
    out: dict[str, Any] = {
        "demo": {
            **_node_status_public(await _read_node_status(st)),
            "node": "demo",
            "environment_of_node": "demo",
        }
    }
    configured = st.config.mainnet_deploy_dir is not None
    if not configured:
        out[MAINNET_NODE] = {
            "node": MAINNET_NODE,
            "configured": False,
            "available": False,
            "reason": "no second node is configured on this API",
        }
        return out
    status = await _read_node_status(st, MAINNET_NODE)
    public = _node_status_public(status)
    if status is None:
        public["reason"] = (
            "no status published: the mainnet node is not started yet. It starts with the lab, so "
            "it is still starting or it is down"
        )
    out[MAINNET_NODE] = {
        **public,
        "node": MAINNET_NODE,
        "configured": st.deployments_mainnet is not None,
        "environment_of_node": st.config.mainnet_environment,
        "trader_id": st.config.mainnet_trader_id,
        "error": st.mainnet_error or st.settings.mirror_error,
    }
    return out


async def _refuse_if_demo_node_trades_real(st: State) -> None:
    """
    Patch D62a, rule "two nodes never trade one exchange account": a deployment to the mainnet node is
    refused while the demo node reports it runs the SAME real environment as live trading (the old global
    mode of a node container that was started before this patch and not recreated since).
    """
    demo = await _read_node_status(st)
    age = node_status_age(demo)
    if (
        demo
        and age is not None
        and age <= NODE_STATUS_MAX_AGE_SECS
        and demo.get("environment") == st.config.mainnet_environment
        and not demo.get("paper")
    ):
        raise DeployError(
            409,
            "another_node_trades_this_account",
            f"the demo node reports it runs {st.config.mainnet_environment.upper()} (an old global "
            "mode): two nodes must never trade one exchange account. Recreate the demo node so it is "
            "paper only, then deploy again. Nothing was deployed.",
            {"node": "demo"},
        )
    try:
        mode = st.settings.current_mode()
    except DeployError:
        mode = None
    if mode in ("testnet", "mainnet") and (demo is None or demo.get("pinned_environment") is None):
        raise DeployError(
            409,
            "another_node_trades_this_account",
            f"the platform settings still name the mode {mode.upper()} and the demo node is not "
            "pinned to Demo: it would follow that mode and trade the same account. Set the mode to "
            "Demo and recreate the demo node first. Nothing was deployed.",
            {"node": "demo", "mode": mode},
        )
    if demo and age is not None and age <= NODE_STATUS_MAX_AGE_SECS:
        # a demo node that is up but still runs with its old settings: it could follow the old global mode.
        # A demo node that is DOWN never blocks the mainnet node for this reason.
        if demo.get("pinned_environment") != "demo":
            raise DeployError(
                409,
                "demo_node_not_pinned",
                "The demo node still runs with its old settings. It must be recreated once before the "
                "first mainnet deployment. Nothing was deployed.",
                {"node": "demo"},
            )


# Patch 3.3: how long the kill endpoint waits for the node's report before it answers 202
KILL_WAIT_SECS = 25.0
KILL_POLL_SECS = 0.4


async def _kill_answer(st: State, deployment_id: str, service: DeploymentService) -> Response:
    """
    Wait for the node to finish a kill and answer with the report (200), or with the progress (202).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + KILL_WAIT_SECS
    while True:
        try:
            progress = service.kill_progress(
                deployment_id, await _read_node_status(st, service.node)
            )
        except DeployError as exc:
            raise HTTPException(exc.status, detail=exc.to_json()) from None
        if progress["state"] in ("done", "incomplete"):
            return JSONResponse(progress)
        if loop.time() >= deadline:
            return JSONResponse(progress, status_code=202)
        await asyncio.sleep(KILL_POLL_SECS)


# ---- application -------------------------------------------------------------------------------
def build(
    config: Config | None = None,
    *,
    redis_client: Any | None = None,
    exchange_transport: httpx.AsyncBaseTransport | None = None,
    public_transport: httpx.AsyncBaseTransport | None = None,
    update_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """
    Application factory (`uvicorn --factory platform_api.main:build`).
    """
    cfg = config or load_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        # reading it makes the file of a new or updated installation; a broken one never stops the start
        store = SignIn(cfg.data_dir, cfg.secrets_keys, cfg.first_link_file)
        store.link_file.unlink(missing_ok=True)  # a restart ends a one-time link
        store.record()
        app.state.sign_in = SignInState(store)
        # before the database is opened: an older version must not touch newer data
        data_version.mark(cfg.data_dir, os.environ.get("ZEVS_VERSION"))
        db = Database(cfg.data_dir / "platform.db")
        # Patch D71: finish or undo a candle-store rewrite that a crash interrupted, and move empty or
        # truncated candle files out of the series folders (never raises: the API must start)
        try:
            await asyncio.to_thread(catalog_ops.self_repair, cfg.catalog_dir, 20.0)
        except Exception as exc:
            logging.getLogger("platform").error(
                "start-up repair of the candle store failed: %s", exc
            )
        redis = redis_client
        if redis is None:
            from redis import asyncio as aioredis

            redis = aioredis.Redis(
                host=cfg.redis_host,
                port=cfg.redis_port,
                password=cfg.redis_password,
                socket_timeout=3,
                socket_connect_timeout=3,
                decode_responses=True,
            )
        deployments = DeploymentService(db, cfg.deploy_dir, engine=cfg.deployment_engine)
        settings_service = SettingsService(db, cfg, deployments)
        deployments.active_mode = settings_service.current_mode
        deployments.paper_leverage = settings_service.paper_leverage
        deployments.second_intervals = settings_service.second_intervals
        # Patch D73 round 2: the demo node's saved recording (the mainnet node never reads it: not wired)
        deployments.recording_saved = lambda: (settings_service.read_optional() or {}).get(
            runtime_settings.RECORDING_KEY
        )
        # Patch D25: the engine is read from the settings on every use (no restart of the API), then
        # the start-up migration runs for the engine really in force
        deployments.engine_resolver = settings_service.current_engine
        deployments.migration_note = None
        deployments.engine_housekeeping()
        # Patch D62a: the second node service (real money). A folder that cannot be opened leaves the
        # demo node and everything it does untouched.
        mainnet_service: DeploymentService | None = None
        mainnet_error: str | None = None
        if cfg.mainnet_deploy_dir is not None:
            deployments.demo_only = True  # the paper node is paper only once a second node exists
            try:
                mainnet_service = DeploymentService(
                    db, cfg.mainnet_deploy_dir, engine="multi", node=MAINNET_NODE
                )
                mainnet_service.active_mode = lambda: cfg.mainnet_environment
                mainnet_service.engine_resolver = lambda: "multi"
                mainnet_service.second_intervals = lambda _instrument: SECOND_INTERVALS
                settings_service.mainnet = mainnet_service
                settings_service.mainnet_dir = cfg.mainnet_deploy_dir
                settings_service.mainnet_environment = cfg.mainnet_environment
                settings_service.sync_mainnet()
            except OSError as exc:
                mainnet_service = None
                settings_service.mainnet = None
                mainnet_error = f"{type(exc).__name__}: {exc.strerror or exc}"
        public_http = httpx.AsyncClient(
            base_url=cfg.bybit_public_url,
            timeout=httpx.Timeout(20.0),
            headers={"User-Agent": "zevs-visual-platform/1"},
            transport=public_transport,
        )
        backtest_service = BacktestService(db, cfg.jobs_dir, cfg.data_dir)
        data_job_service = DataJobService(db, cfg.catalog_dir, cfg.bybit_public_url)
        app.state.platform = State(
            config=cfg,
            db=db,
            backtests=backtest_service,
            forecasts=ForecastService(cfg, backtest_service),
            data_jobs=data_job_service,
            data_prep=backtest_prep.BacktestPrep(
                backtest_service,
                data_job_service,
                cfg.catalog_dir,
                funding=FundingService(db, public_http),  # Patch D66
            ),
            deployments=deployments,
            deployments_mainnet=mainnet_service,
            mainnet_error=mainnet_error,
            settings=settings_service,
            settings_lock=asyncio.Lock(),
            reauth_limiter=security.LoginLimiter(),
            exchange_transport=exchange_transport,
            limiter=security.LoginLimiter(),
            revoked=security.Revocations(),
            http=public_http,
            instruments=instruments_sync.InstrumentRegistry(db, public_http),
            redis=redis,
            instruments_cache={},
        )
        # Patch D81: the cleanup of stored backtests (idle until the owner starts it on the Settings screen)
        app.state.backtest_cleanup = CleanupService(
            db,
            backtest_service.store,
            cfg.jobs_dir,
            pending=lambda: copy_keys(backtest_service._pending),
        )
        init_task = asyncio.create_task(_initialize_settings(app.state.platform))
        sync_task = (
            asyncio.create_task(instruments_sync.run_scheduler(app.state.platform.instruments))
            if cfg.instrument_sync
            else None
        )
        # the daily question for a new version: it waits some minutes first and nothing waits for it
        app.state.updates = Checker(cfg.data_dir, VERSION, transport=update_transport)
        update_task = asyncio.create_task(app.state.updates.run())
        try:
            yield
        finally:
            update_task.cancel()
            init_task.cancel()
            await app.state.backtest_cleanup.shutdown()
            if sync_task is not None:
                sync_task.cancel()
            st: State = app.state.platform
            st.instruments.cancel()
            if st.data_prep is not None:
                await st.data_prep.shutdown()
            await st.data_jobs.shutdown()
            if st.forecasts is not None:
                await st.forecasts.shutdown()
            await st.http.aclose()
            if redis_client is None and st.redis is not None:
                await st.redis.aclose()
            db.close()

    app = FastAPI(
        title="Zevs Strategy Lab and Trader API",
        version=VERSION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # The state object is created in the lifespan; tests using TestClient as a context manager get it.

    @app.middleware("http")
    async def guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        if security.host_only(request.headers.get("host", "")) not in cfg.allowed_hosts:
            return JSONResponse(error_body("host_not_allowed", "Host header is not allowed"), 403)
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > cfg.max_body_bytes:
            return JSONResponse(error_body("body_too_large", "request body too large"), 413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict):
            body = exc.detail
        else:
            body = error_body(f"http_{exc.status_code}", str(exc.detail))
        return JSONResponse(
            body, status_code=exc.status_code, headers=getattr(exc, "headers", None)
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"path": ".".join(str(p) for p in e.get("loc", ())[1:]), "message": e.get("msg")}
            for e in exc.errors()
        ]
        return JSONResponse(
            error_body("validation_error", "request validation failed", details=details),
            status_code=422,
        )

    register_routes(app)
    register_settings_routes(
        app,
        get_state=_state,
        auth=auth,
        mutation=mutation,
        read_node_status=_read_node_status,
        open_positions=_open_positions,
        read_paper_state=_read_paper_state,
    )
    register_instrument_routes(app, get_state=_state, auth=auth, mutation=mutation)
    register_coverage_routes(app, get_state=_state, mutation=mutation)
    register_candle_routes(app, get_state=_state, auth=auth, live_kronos_active=_live_kronos_active)
    register_premium_routes(
        app,
        get_state=_state,
        auth=auth,
        mutation=mutation,
        read_node_status=_read_node_status,
    )
    register_cleanup_routes(app, auth=auth, mutation=mutation)  # Patch D81
    register_update_routes(app, auth=auth, mutation=mutation)
    register_sign_in_routes(app, get_state=_state, auth=auth, mutation=mutation)
    layouts.register_layout_routes(app, get_state=_state, auth=auth, mutation=mutation)
    tab_layouts.register_tab_layout_routes(app, get_state=_state, auth=auth, mutation=mutation)
    return app


def register_routes(app: FastAPI) -> None:  # noqa: C901 - one flat route table is easiest to read
    # ---------------------------------------------------------------- health
    @app.get("/api/health")
    async def health(request: Request) -> dict[str, Any]:
        st = _state(request)
        components: dict[str, Any] = {}
        ok = True
        try:
            st.db.one("SELECT 1 AS ok")
            components["database"] = {"ok": True}
        except Exception as exc:
            components["database"] = {"ok": False, "error": str(exc)}
            ok = False
        components["catalog"] = {
            "ok": st.config.catalog_dir.is_dir(),
            "path": str(st.config.catalog_dir),
        }
        components["jobs"] = {"ok": (st.config.jobs_dir / "inbox").is_dir()}
        try:
            beat = read_json_nofollow(st.config.jobs_dir / "status" / "_worker.json", 4096)
            age = time.time() - float(beat["ts"])
            components["backtester"] = {"ok": age < 30, "age_seconds": round(age, 1)}
        except (OSError, ValueError, KeyError):
            components["backtester"] = {"ok": False, "age_seconds": None}
        try:
            node = await asyncio.wait_for(_read_node_status(st), 1.0)
        except TimeoutError:
            node = None
        age = node_status_age(node)
        components["node"] = {
            "ok": age is not None and age <= NODE_STATUS_MAX_AGE_SECS,
            "age_seconds": age,
            "engine_version": (node or {}).get("engine_version"),
        }
        engine = _engine_version()
        node_engine = (node or {}).get("engine_version")
        if not ok:
            raise HTTPException(
                503, detail=error_body("unhealthy", "database unavailable", components=components)
            )
        return {
            "status": "ok",
            "version": VERSION,
            "engine": {
                "version": node_engine or engine,
                "node": node_engine,
                "platform_api": engine,
                "mismatch": bool(node_engine and engine and node_engine != engine),
            },
            "components": components,
            "premium": health_field(__file__),
        }

    # ---------------------------------------------------------------- auth (sign-in: sign_in_routes.py)
    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        st = _state(request)
        problem = security.origin_allowed(st.config, request)
        if problem:
            raise HTTPException(403, detail=error_body("forbidden_origin", problem))
        session = security.current_session(st.config, request, st.revoked)
        if session is not None:
            st.revoked.add(session)
        response.delete_cookie(security.SESSION_COOKIE, path="/")
        return {"authenticated": False}

    @app.get("/api/auth/session")
    async def session_info(request: Request) -> dict[str, Any]:
        st = _state(request)
        session = security.current_session(st.config, request, st.revoked)
        if session is None:
            return {"authenticated": False}
        return {
            "authenticated": True,
            "csrf_token": session.csrf_token(st.config.secret_key),
            "expires_at": session.expires,
        }

    @app.get("/api/auth/check", status_code=204)
    async def auth_check(_: security.Session = Depends(auth)) -> Response:
        """
        Cheap session probe for the reverse proxy (nginx `auth_request` on /monitor/*): 204 when the
        session cookie is valid, 401 otherwise. No body, no side effects.
        """
        return Response(status_code=204)

    # ---------------------------------------------------------------- palette
    @app.get("/api/nodes")
    async def nodes(_: security.Session = Depends(auth)) -> dict[str, Any]:
        # Patch D45d: the two limits the web only SHOWS (the block limit and the live node's history limit) come
        # from here, not from a copy in the web. Added to the route's answer, NOT to `catalog_json()` (that text is
        # the web's e2e fixture: it must not change).
        return {
            **registry.catalog_json(),
            "limits": {
                "max_market_bars": timeframes.MAX_FEEDS,
                "live_feed_history_limit": supplementary.MAX_FEED_HISTORY_BARS,
            },
        }

    # ---------------------------------------------------------------- strategies
    @app.get("/api/strategies")
    async def list_strategies(
        request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        db = _state(request).db
        return {"strategies": [_strategy_public(r) for r in db.list_strategies()]}

    @app.post("/api/strategies", status_code=201)
    async def create_strategy(
        body: StrategyCreate,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = _state(request)
        graph = body.graph if body.graph is not None else _empty_graph(body.name)
        _refuse_model(graph)
        sid = st.db.create_strategy(body.name)
        version = _store_version(st, sid, graph)
        st.db.audit("user", "strategy_create", {"strategy_id": sid})
        return {"id": sid, "name": body.name, "version": version}

    def _get_strategy(st: State, sid: str) -> dict[str, Any]:
        row = st.db.get_strategy(sid)
        if row is None:
            raise HTTPException(404, detail=error_body("not_found", "strategy not found"))
        return row

    @app.get("/api/strategies/{sid}")
    async def get_strategy(
        sid: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = _state(request)
        row = _get_strategy(st, sid)
        version = st.db.get_version(sid, row["current_version"])
        summary = _strategy_public(
            {
                **row,
                "compile_ok": version["compile_ok"] if version else None,
                "code_sha256": version["code_sha256"] if version else None,
                "graph_sha256": version["graph_sha256"] if version else None,
                "info_json": version["info_json"] if version else None,
            },
        )
        return {**summary, "version": _version_public(version) if version else None}

    @app.put("/api/strategies/{sid}")
    async def update_strategy(
        sid: str,
        body: StrategyUpdate,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = _state(request)
        row = _get_strategy(st, sid)
        _refuse_model(body.graph)
        current = None
        same = False
        if body.graph is not None:
            current = st.db.get_version(sid, row["current_version"])
            same = current is not None and _graphs_equal(
                json.loads(current["graph_json"]), body.graph
            )
        if body.name:
            st.db.rename_strategy(sid, body.name)
        version_doc = None
        if body.graph is not None:
            version_doc = (
                _version_public(current)
                if same and current is not None
                else _store_version(st, sid, body.graph, body.note)
            )
            if not same:
                st.db.audit(
                    "user", "strategy_save", {"strategy_id": sid, "version": version_doc["version"]}
                )
        return {"id": sid, "name": body.name or row["name"], "version": version_doc}

    @app.delete("/api/strategies/{sid}", status_code=204)
    async def delete_strategy(
        sid: str, request: Request, _: security.Session = Depends(mutation)
    ) -> Response:
        st = _state(request)
        _get_strategy(st, sid)
        if st.deployments.strategy_is_deployed(sid):
            raise HTTPException(
                409,
                detail=error_body(
                    "strategy_deployed",
                    "this strategy is part of the active deployment: stop the deployment first "
                    "(Stop & flatten / Resume need the deployed version to exist)",
                ),
            )
        st.db.delete_strategy(sid)
        st.db.audit("user", "strategy_delete", {"strategy_id": sid})
        return Response(status_code=204)

    @app.get("/api/strategies/{sid}/versions")
    async def list_versions(
        sid: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = _state(request)
        _get_strategy(st, sid)
        return {"versions": st.db.list_versions(sid)}

    @app.get("/api/strategies/{sid}/versions/{version}")
    async def get_version(
        sid: str,
        version: int,
        request: Request,
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        st = _state(request)
        _get_strategy(st, sid)
        row = st.db.get_version(sid, version)
        if row is None:
            raise HTTPException(404, detail=error_body("not_found", "version not found"))
        return _version_public(row, include_code=True)

    @app.get("/api/strategies/{sid}/versions/{version}/export")
    async def export_version(
        sid: str,
        version: int,
        request: Request,
        _: security.Session = Depends(auth),
    ) -> Response:
        """
        Patch D17: download one version as a `.zsl.json` strategy file.
        """
        st = _state(request)
        _, _, content, filename = _export_document(st, sid, version)
        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    def _import_parsed(st: State, parsed: strategy_io.ParsedImport) -> dict[str, Any]:
        """
        Create a NEW strategy from a parsed `.zsl.json` / `.nsl.json` (an upload).
        """
        _refuse_model(parsed.graph)
        existing = {r["name"] for r in st.db.list_strategies()}
        name = strategy_io.unique_name(parsed.name, existing)
        graph = {**parsed.graph, "name": name}
        sid = st.db.create_strategy(name)
        vdoc = _store_version(st, sid, graph, "imported from file")
        warnings: list[str] = []
        file_cv = parsed.file_compiler_version
        if file_cv is not None and file_cv != vdoc["compiler_version"]:
            warnings.append(
                f"compiled with v{vdoc['compiler_version']}; the file was exported with "
                f"v{file_cv}, results may differ"
            )
        if parsed.file_graph_sha256 and vdoc["graph_sha256"] != parsed.file_graph_sha256:
            warnings.append("the graph hash differs from the one recorded in the file")
        if not vdoc["compile_ok"]:
            warnings.append(
                f"the graph has {len(vdoc['errors'])} error(s): imported as a draft that cannot "
                "be backtested or deployed until fixed"
            )
        detail: dict[str, Any] = {
            "strategy_id": sid,
            "file_compiler_version": file_cv,
            "compile_ok": vdoc["compile_ok"],
        }
        st.db.audit("user", "strategy_import", detail)
        return {
            "id": sid,
            "name": name,
            "renamed": name != parsed.name,
            "version": vdoc["version"],
            "compile_ok": vdoc["compile_ok"],
            "compiler_version": vdoc["compiler_version"],
            "graph_sha256": vdoc["graph_sha256"],
            "code_sha256": vdoc["code_sha256"],
            "errors": vdoc["errors"],
            "compile_warnings": vdoc["warnings"],
            "warnings": warnings,
        }

    @app.post("/api/strategies/import", status_code=201)
    async def import_strategy(
        request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        """
        Patch D17: create a NEW strategy from a `.zsl.json` (or old `.nsl.json`) file. Only the graph and the name are
        used; the embedded code is ignored and the graph is validated and compiled by this platform.
        """
        st = _state(request)
        try:
            parsed = strategy_io.parse_import(await request.body())
        except strategy_io.StrategyFileError as exc:
            raise HTTPException(exc.status, detail=error_body(exc.code, exc.message)) from exc
        return _import_parsed(st, parsed)

    @app.post("/api/strategies/{sid}/compile")
    async def compile_strategy(
        sid: str,
        body: CompileBody,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = _state(request)
        row = _get_strategy(st, sid)
        version = body.version or row["current_version"]
        vrow = st.db.get_version(sid, version)
        if vrow is None:
            raise HTTPException(404, detail=error_body("not_found", "version not found"))
        result = compile_graph(json.loads(vrow["graph_json"]))
        # A version that was ever deployed keeps its stored module: "Stop & flatten" and "Resume"
        # re-publish it and verify its hash. If a compiler change would alter the code, return the
        # fresh compile for information but do not overwrite the stored one.
        deployed = st.db.one(
            "SELECT 1 AS x FROM deployments WHERE strategy_id=? AND strategy_version=? LIMIT 1",
            (sid, version),
        )
        if (
            deployed
            and vrow["code_sha256"]
            and result.code_sha256 != vrow["code_sha256"]
            and body.as_new_version
            and result.ok
        ):
            current = st.db.get_version(sid, row["current_version"])
            if (
                current is not None
                and current["graph_sha256"] == result.graph_sha256
                and current["code_sha256"] == result.code_sha256
            ):
                new_row, created = current, False  # idempotent: already recompiled
            else:
                recompiled = st.db.add_version(
                    sid,
                    json.loads(vrow["graph_json"]),
                    result.to_json(),
                    f"recompiled from v{version} with compiler v{result.compiler_version}",
                )
                new_row = st.db.get_version(sid, recompiled)
                created = True
                st.db.audit(
                    "user",
                    "strategy_recompile",
                    {
                        "strategy_id": sid,
                        "from_version": version,
                        "to_version": new_row["version"],
                        "old_code_sha256": vrow["code_sha256"],
                        "new_code_sha256": result.code_sha256,
                        "old_compiler_version": vrow["compiler_version"],
                        "new_compiler_version": result.compiler_version,
                    },
                )
            return {
                "strategy_id": sid,
                "version": new_row["version"],
                **result.to_json(),
                "persisted": True,
                "new_version": True,
                "created": created,
                "from_version": version,
            }
        if deployed and vrow["code_sha256"] and result.code_sha256 != vrow["code_sha256"]:
            return {
                "strategy_id": sid,
                "version": version,
                **result.to_json(),
                "persisted": False,
                "persist_note": "this version was deployed: its stored module is kept unchanged "
                "(save the graph as a new version to use the new compiler output)",
            }
        # a version made with a Kronos fork: this compiler cannot build it, which says nothing about the module
        # that is stored (and may be running). The refusal is answered, never stored over it.
        if any(i.code == kronos.MODEL_REFUSED_CODE for i in result.issues):
            return {
                "strategy_id": sid,
                "version": version,
                **result.to_json(),
                "persisted": False,
                "persist_note": "this version uses a trained model, which this version of Zevs cannot compile: "
                "what is stored for it stays as it is",
            }
        # persist the (deterministic) compile result on that version
        st.db.execute(
            "UPDATE strategy_versions SET graph_sha256=?, code=?, code_sha256=?, compiler_version=?, "
            "compile_ok=?, issues_json=?, info_json=? WHERE strategy_id=? AND version=?",
            (
                result.graph_sha256,
                result.code,
                result.code_sha256,
                result.compiler_version,
                1 if result.ok else 0,
                json.dumps(
                    {
                        "errors": [i.to_json() for i in result.issues if i.severity == "error"],
                        "warnings": [i.to_json() for i in result.issues if i.severity == "warning"],
                    },
                ),
                json.dumps(result.info),
                sid,
                version,
            ),
        )
        # Patch D83: this changes the stored code of a version, so it is written down
        if result.code_sha256 != vrow["code_sha256"]:
            st.db.audit(
                "user",
                "strategy_recompile",
                {
                    "strategy_id": sid,
                    "from_version": version,
                    "to_version": version,
                    "old_code_sha256": vrow["code_sha256"],
                    "new_code_sha256": result.code_sha256,
                    "old_compiler_version": vrow["compiler_version"],
                    "new_compiler_version": result.compiler_version,
                    "in_place": True,
                },
            )
        return {"strategy_id": sid, "version": version, **result.to_json(), "persisted": True}

    @app.post("/api/compile")
    async def compile_stateless(
        body: StatelessCompile, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        return _compile_summary(compile_graph(body.graph), include_code=body.include_code)

    # ---------------------------------------------------------------- data
    @app.get("/api/data/catalog")
    async def data_catalog(request: Request, _: security.Session = Depends(auth)) -> dict[str, Any]:
        st = _state(request)
        return await asyncio.to_thread(catalog_ops.list_catalog, st.config.catalog_dir)

    @app.delete("/api/data/catalog/{bar_type}")
    async def data_catalog_delete(
        bar_type: str,
        request: Request,
        body: CatalogDeleteBody | None = None,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        """
        Patch D9: delete one bar series (all rows of `bar_type`) from the catalog. The instrument
        definition and other series stay. Refused while a download or backtest uses the series;
        a live-recorded series also needs `{"confirm_recorded": true}`.
        """
        st = _state(request)
        confirm = bool(body and body.confirm_recorded)
        if not BAR_TYPE_PATH_RE.fullmatch(bar_type):
            raise HTTPException(
                422, detail=error_body("bad_bar_type", "bar_type is not a valid bar type")
            )
        listing = await asyncio.to_thread(
            catalog_ops.list_catalog, st.config.catalog_dir, count_rows=False
        )
        series = next((b for b in listing["bar_types"] if b["bar_type"] == bar_type), None)
        if series is None:
            raise HTTPException(
                404, detail=error_body("not_found", f"{bar_type} is not in the data catalog")
            )
        recorded = series["aggregation_source"] == "INTERNAL"
        if not recorded and st.redis is not None:  # a series the recorder is writing right now
            try:
                raw = await st.redis.get(st.config.recorder_status_key)
                recorded = bar_type in (json.loads(raw).get("bar_types") or {}) if raw else False
            except Exception:
                pass
        if recorded and not confirm:
            raise HTTPException(
                422,
                detail=error_body(
                    "confirm_recorded_required",
                    "this series is recorded live; confirm to delete it (recording continues)",
                    recorded=True,
                ),
            )

        def job_conflict() -> None:
            if st.data_jobs.active_for(bar_type):
                raise HTTPException(
                    409,
                    detail=error_body(
                        "download_running",
                        f"a download for {bar_type} is queued or running; cancel it or wait first",
                    ),
                )
            if st.backtests.active_for(bar_type):
                raise HTTPException(
                    409,
                    detail=error_body(
                        "backtest_running",
                        f"a backtest using {bar_type} is queued or running; cancel it or wait first",
                    ),
                )

        await asyncio.to_thread(job_conflict)  # fast refusal; re-checked under the lock below
        try:
            result = await asyncio.to_thread(
                catalog_ops.delete_series,
                st.config.catalog_dir,
                bar_type,
                CATALOG_DELETE_LOCK_SECS,
                job_conflict,
            )
        except TimeoutError:
            raise HTTPException(
                409,
                detail=error_body(
                    "catalog_busy",
                    "the catalog is being written (download or recorder); nothing was deleted, "
                    "try again in a moment",
                ),
                headers={"Retry-After": "5"},
            ) from None
        except catalog_ops.SeriesNotFound:
            raise HTTPException(
                404, detail=error_body("not_found", f"{bar_type} is not in the data catalog")
            ) from None
        except catalog_ops.RecoveryPending:
            raise HTTPException(
                409,
                detail=error_body(
                    "recovery_pending",
                    "a repair of this series after a crash could not be finished; nothing was "
                    "deleted. Download the history again, or ask for help",
                ),
            ) from None
        st.db.audit(
            "user",
            "catalog_delete",
            {"bar_type": bar_type, "rows": result["rows"], "recorded": recorded},
        )
        return {"deleted": bar_type, "rows": result["rows"]}

    @app.get("/api/data/instruments")
    async def data_instruments(
        request: Request,
        product: str = "LINEAR",
        q: str = "",
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        st = _state(request)
        product = product.upper()
        if product not in CATEGORY:
            raise HTTPException(
                422,
                detail=error_body("bad_product", f"product must be one of {', '.join(CATEGORY)}"),
            )
        needle = q.strip().upper()
        # Patch 1.2: served from the synchronized registry (same shape as before); the live
        # Bybit fetch below is only the fallback while the registry has not been filled yet
        rows, _total = st.db.instruments_list(
            product=product, status="Trading", query=needle, sort="symbol", limit=500
        )
        if rows or st.db.instruments_list(product=product, limit=1)[1]:
            return {
                "product": product,
                "instruments": [
                    {
                        "symbol": r["symbol"],
                        "base": r["base_coin"],
                        "quote": r["quote_coin"],
                        "instrument_id": r["instrument_id"],
                    }
                    for r in rows
                ],
            }
        cached = st.instruments_cache.get(product)
        if cached is None or time.time() - cached[0] > 3600:
            try:
                items = await list_public_instruments(st.http, product)
            except (DownloadError, httpx.HTTPError) as exc:
                raise HTTPException(
                    502, detail=error_body("bybit_unavailable", f"Bybit request failed: {exc}")
                ) from None
            st.instruments_cache[product] = (time.time(), items)
            cached = st.instruments_cache[product]
        items = [i for i in cached[1] if not needle or needle in i["symbol"]][:500]
        return {"product": product, "instruments": items}

    @app.get("/api/data/instruments/{instrument_id}")
    async def data_instrument(
        instrument_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        """
        Sizing limits of one instrument from the catalog (read-only): 404 when it is not there.
        """
        st = _state(request)
        if not registry.INSTRUMENT_ID_RE.fullmatch(instrument_id):
            raise HTTPException(
                422,
                detail=error_body(
                    "bad_instrument", "instrument_id must look like BTCUSDT-LINEAR.BYBIT"
                ),
            )
        try:
            found = await asyncio.to_thread(
                sizing_check.read_instrument, st.config.catalog_dir, instrument_id
            )
        except Exception:
            raise HTTPException(
                503, detail=error_body("catalog_unavailable", "the data catalog could not be read")
            ) from None
        if found is None:
            raise HTTPException(
                404, detail=error_body("not_found", f"{instrument_id} is not in the data catalog")
            )
        return found[0]

    @app.get("/api/data/bars")
    async def data_bars(
        request: Request,
        instrument_id: str,
        interval: str,
        limit: int = Query(monitor_bars.MAX_CANDLES, ge=1, le=monitor_bars.MAX_CANDLES),
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        """
        Recent stored candles for the Monitor charts (read-only; 1-second candles are live only).
        """
        st = _state(request)
        if not registry.INSTRUMENT_ID_RE.fullmatch(instrument_id):
            raise HTTPException(
                422,
                detail=error_body(
                    "bad_instrument", "instrument_id must look like BTCUSDT-LINEAR.BYBIT"
                ),
            )
        if interval == monitor_bars.LIVE_ONLY_INTERVAL:
            raise HTTPException(
                422,
                detail=error_body(
                    "live_only", "1-SECOND candles are live only and never stored (no history)"
                ),
            )
        if interval not in monitor_bars.HISTORY_SERIES:
            raise HTTPException(
                422,
                detail=error_body(
                    "bad_interval",
                    f"interval must be one of {', '.join(monitor_bars.HISTORY_SERIES)}",
                ),
            )
        try:
            return await asyncio.to_thread(
                monitor_bars.read_recent_bars, st.config.catalog_dir, instrument_id, interval, limit
            )
        except monitor_bars.BarsBusy as exc:
            raise HTTPException(
                503, detail=error_body("catalog_busy", str(exc)), headers={"Retry-After": "2"}
            ) from None
        except Exception:
            raise HTTPException(
                503, detail=error_body("catalog_unavailable", "the data catalog could not be read")
            ) from None

    @app.post("/api/data/download", status_code=202)
    async def data_download(
        body: dict[str, Any],
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = _state(request)
        try:
            parsed = parse_request(body)
        except DownloadError as exc:
            raise HTTPException(422, detail=error_body("bad_request", str(exc))) from None
        job = st.data_jobs.create(parsed, body)
        st.db.audit("user", "data_download", {"job_id": job["id"], "symbols": list(parsed.symbols)})
        return job

    @app.get("/api/data/jobs")
    async def data_jobs(request: Request, _: security.Session = Depends(auth)) -> dict[str, Any]:
        return {"jobs": _state(request).data_jobs.list()}

    @app.get("/api/data/jobs/{job_id}")
    async def data_job(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        job = _state(request).data_jobs.get(job_id)
        if job is None:
            raise HTTPException(404, detail=error_body("not_found", "data job not found"))
        return job

    @app.post("/api/data/jobs/{job_id}/cancel")
    async def data_job_cancel(
        job_id: str, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        if not _state(request).data_jobs.cancel(job_id):
            raise HTTPException(
                409, detail=error_body("not_cancellable", "job is not queued or running")
            )
        return {"cancelling": True}

    @app.get("/api/data/recording")
    async def data_recording(
        request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = _state(request)
        node = await _read_node_status(st)
        recorder: dict[str, Any] = {"alive": False}
        streams: list[dict[str, Any]] = []
        if st.redis is not None:
            try:
                raw = await st.redis.get(st.config.recorder_status_key)
                if raw:
                    recorder = {"alive": True, **json.loads(raw)}
                prefix = f"{st.config.streams_prefix}:stream:data.bars."
                async for key in st.redis.scan_iter(match=prefix + "*", count=200):
                    length = await st.redis.xlen(key)
                    streams.append({"bar_type": key[len(prefix) :], "entries": length})
            except Exception:
                pass
        # Patch D71: damaged candle files moved to quarantine and repairs applied, read from the
        # catalog's own log so they show even when the recorder is down
        try:
            notice = await asyncio.to_thread(catalog_ops.repair_notice, st.config.catalog_dir)
        except Exception:
            notice = {"quarantined": [], "recovered": [], "recovery_failed": []}
        recorder.setdefault("recovery_failed", notice["recovery_failed"])
        recorder.setdefault("quarantined", notice["quarantined"])
        recorder.setdefault("recovered", notice["recovered"])
        recorder.setdefault("flush_failing", [])
        rec_cfg = (node or {}).get("record_bars") or {"enabled": False}
        return {
            "node_recording": rec_cfg,
            "recorder": recorder,
            "streams": streams,
            "note": "recording needs candle recording switched on (Settings, Market data, Recording) and the recorder service",
        }

    # ---------------------------------------------------------------- backtests
    @app.post("/api/backtests", status_code=202)
    async def create_backtest(
        body: BacktestRequest,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = _state(request)
        features: list[str] = []
        try:
            if body.mode == "realistic":
                # Patch D64: an older backtester ignores the mode and would run the job as Fast without saying so
                alive, features = backtests_module.worker_features(st.config.jobs_dir)
                if not alive:
                    raise BacktestError(
                        409,
                        error_body(
                            "backtester_outdated",
                            "The backtester is not running (no recent heartbeat), so a Realistic backtest "
                            "cannot be started. Use Fast, or start the backtester.",
                        ),
                    )
                if "realistic" not in features:
                    raise BacktestError(
                        409,
                        error_body(
                            "backtester_outdated",
                            "The backtester does not support Realistic mode yet; use Fast or update the "
                            "backtester.",
                        ),
                    )
            if body.source == "strategy":
                if not body.strategy_id:
                    raise BacktestError(422, "strategy_id is required for source 'strategy'")
                row = _get_strategy(st, body.strategy_id)
                version = body.version or row["current_version"]
                vrow = st.db.get_version(body.strategy_id, version)
                if vrow is None:
                    raise BacktestError(404, "version not found")
                graph_json: str | None = vrow["graph_json"]
                _refuse_model(json.loads(vrow["graph_json"]))
                result = compile_graph(json.loads(vrow["graph_json"]))
                if not result.ok or result.code is None or result.code_sha256 is None:
                    raise BacktestError(
                        422,
                        error_body(
                            "compile_failed",
                            "the strategy graph does not compile",
                            errors=[i.to_json() for i in result.issues if i.severity == "error"],
                        ),
                    )
                info = result.info
                kronos_rows = fb.kronos_rows(
                    info
                )  # Patch 5.3 (D45b: rows of another coin's blocks)
                if info.get("precise_poc"):  # Patch 2.5: trades are not stored, live only
                    raise BacktestError(
                        422, error_body("precise_poc_needs_live", PRECISE_BACKTEST_MESSAGE)
                    )
                instrument_id, interval = validate_market(
                    body.instrument_id or info["instrument_id"],
                    body.interval or info["interval"],
                )
                feed_problem = fb.override_problem(info, body.instrument_id)  # Patch D45b
                if feed_problem:
                    raise BacktestError(422, error_body(fb.CODE_OVERRIDE, feed_problem))
                inputs, problem = check_input_values(info.get("inputs", []), body.inputs)
                problem = problem or check_input_combination(json.loads(vrow["graph_json"]), inputs)
                if problem:
                    raise BacktestError(422, error_body("bad_inputs", problem))
                code, code_sha, origin = result.code, result.code_sha256, "compiled"
                name = body.name or f"{row['name']} v{version}"
                sid, sver = body.strategy_id, version
                graph_sha, compiler_ver = result.graph_sha256, result.compiler_version
                trace_nodes = backtest_export.node_order(json.loads(vrow["graph_json"]))
                job_feeds = fb.job_feeds(info)  # Patch D45b
                guard_info: dict[str, Any] | None = info
                rest_entries: list[str] | None = sorted(  # Patch D66: which resting entries it has
                    {
                        n.get("type")
                        for n in json.loads(vrow["graph_json"]).get("nodes", [])
                        if n.get("type") in ("limit_entry", "stop_entry")
                    }
                )
            else:
                if not body.code:
                    raise BacktestError(422, "code is required for source 'custom'")
                from .compiler import safety, sha256_text

                problems = safety.check_source(body.code, strict_names=True)
                if problems:
                    raise BacktestError(
                        422,
                        error_body(
                            "unsafe_code",
                            "custom code failed the static safety checks",
                            problems=[p.to_json() for p in problems],
                        ),
                    )
                instrument_id, interval = validate_market(body.instrument_id, body.interval)
                if body.inputs:
                    raise BacktestError(
                        422, error_body("bad_inputs", "custom code has no input parameters")
                    )
                inputs = {}
                graph_json = None
                kronos_rows = None
                code, code_sha, origin = body.code, sha256_text(body.code), "custom"
                name = body.name or "Custom code"
                sid = sver = None
                graph_sha = compiler_ver = None
                trace_nodes = None
                job_feeds = []
                guard_info = None
                rest_entries = None
            slippage_source: dict[str, Any] | None = None
            if body.mode == "realistic":
                # Patch D65: no slippage in the request = the coin's measured numbers, else the defaults
                body, slippage_source = comparison_routes.resolve_slippage(st, body, instrument_id)
            await _require_data(st, instrument_id, interval, body.start, body.end)
            if (
                job_feeds
            ):  # Patch D45b: the other coins' series (a 409 / 422 before anything exists)
                await _require_feeds(st, info, interval, body.start, body.end, instrument_id)
            # Patch D64: the data this backtest needs (the mark price of a realistic one, the series of its
            # higher timeframes and Kronos blocks) is downloaded first; a series that still does not cover the
            # period fails the job.
            prep_plan = await _prepare_data(
                st,
                body,
                guard_info,
                instrument_id,
                interval,
                funding_wanted=body.mode == "realistic"
                and backtests_module.FEATURE_FUNDING in features
                and (body.funding is None or body.funding),
            )
            kronos_plan = kronos_doc = None
            if kronos_rows:  # Patch 5.3: the forecasts are computed first, then the sandbox runs
                kronos_plan, kronos_doc = await _kronos_plan(
                    st, body, kronos_rows, instrument_id, interval
                )
            waits_for_data = prep_plan is not None and prep_plan.waits
            job = st.backtests.submit(
                body,
                code=code,
                code_sha256=code_sha,
                instrument_id=instrument_id,
                interval=interval,
                origin=origin,
                name=name,
                strategy_id=sid,
                strategy_version=sver,
                inputs=inputs,
                graph_sha256=graph_sha,
                compiler_version=compiler_ver,
                trace_nodes=trace_nodes,
                feeds=job_feeds,
                kronos=summary_json(kronos_plan, kronos_doc)
                if kronos_plan is not None and kronos_doc is not None
                else None,
                defer=kronos_plan is not None or waits_for_data,
                defer_phase=backtest_prep.PHASE if waits_for_data else "forecasting",
                slippage_source=slippage_source,
                features=features,
                rest_entries=rest_entries,
            )
            if waits_for_data and prep_plan is not None and st.data_prep is not None:

                async def after_data(
                    job_id: str,
                    body: BacktestRequest = body,
                    rows: list[dict[str, Any]] | None = kronos_rows,
                    instrument_id: str = instrument_id,
                    interval: str = interval,
                ) -> None:
                    # the data is in: the Kronos forecasts are planned again on it, or the job goes to the sandbox
                    if rows and st.forecasts is not None:
                        plan, doc = await _kronos_plan(st, body, rows, instrument_id, interval)
                        st.backtests.set_kronos(job_id, summary_json(plan, doc))
                        st.backtests.set_phase(job_id, "forecasting")
                        st.forecasts.start(job_id, plan)
                    else:
                        st.backtests.release(job_id, None)

                st.data_prep.start(job["id"], prep_plan, after_data)
            elif kronos_plan is not None and st.forecasts is not None:
                st.forecasts.start(job["id"], kronos_plan)
            guard_warnings = (
                prep_plan.warnings if prep_plan is not None and not waits_for_data else []
            )
            if guard_warnings:  # what the data guard let through: shown with the result and now
                st.backtests.add_params(job["id"], guard_warnings=guard_warnings)
        except BacktestError as exc:
            detail = (
                exc.detail
                if isinstance(exc.detail, dict)
                else error_body("bad_request", str(exc.detail))
            )
            raise HTTPException(exc.status, detail=detail) from None
        st.db.audit(
            "user",
            "backtest_create",
            {
                "job_id": job["id"],
                "origin": origin,
                "code_sha256": code_sha,
                "inputs": inputs,
                "mode": body.mode,
                **(
                    {
                        "kronos_forecasts": kronos_doc["forecasts"],
                        "kronos_missing": kronos_doc["missing"],
                    }
                    if kronos_doc
                    else {}
                ),
            },
        )
        # D2: non-blocking order-size warnings (additive field; never fails the request)
        warnings = await _sizing_warnings(st, body, instrument_id, interval, graph_json)
        warnings = [*warnings, *guard_warnings]
        if kronos_doc:
            kronos_warning = fp.warning_for(kronos_doc)
            warnings = [*warnings, *([kronos_warning] if kronos_warning else [])]
        return {**job, "warnings": warnings}

    async def _prepare_data(
        st: State,
        body: BacktestRequest,
        info: dict[str, Any] | None,
        instrument_id: str,
        interval: str,
        funding_wanted: bool = False,
    ) -> backtest_prep.Plan | None:
        """
        Patch D64: what the catalog lacks for this backtest (the mark price candles of a realistic one, the series
        of its higher timeframes and Kronos blocks) and the downloads that bring it. Refuses (422) a realistic
        backtest that cannot run (a coin without a mark price, a period over the limit). None: nothing to look at.
        Patch D66: `funding_wanted` (a realistic job that asks for funding payments, on a backtester that has them)
        adds the fetching of the funding history to what the job waits for.
        """
        realistic = body.mode == "realistic"
        try:
            start_ms, end_ms = coverage.parse_iso_ms(body.start), coverage.parse_iso_ms(body.end)
        except ValueError:
            if realistic:
                raise BacktestError(
                    422, error_body("bad_request", "start and end must be ISO-8601 timestamps")
                ) from None
            return None  # (the sandbox reports it, as before)
        now_ms = int(time.time() * 1000)
        if realistic:
            problem = backtest_prep.realistic_problem(instrument_id, start_ms, end_ms, now_ms)
            if problem:
                raise BacktestError(422, error_body("realistic_not_possible", problem))
        try:
            plan = await asyncio.to_thread(
                backtest_prep.make_plan,
                st.config.catalog_dir,
                info=info,
                instrument_id=instrument_id,
                interval=interval,
                start_ms=start_ms,
                end_ms=end_ms,
                realistic=realistic,
                now_ms=now_ms,
            )
            if funding_wanted and backtest_prep.product_of(instrument_id) == "LINEAR":
                plan.funding = (instrument_id.split("-")[0], "LINEAR", plan.start_ms, plan.end_ms)
            return plan
        except Exception:
            if not realistic:
                # a fast backtest never needed this look at the catalog: go on without it, as before
                backtest_prep.LOG.exception("the catalog could not be checked for a fast backtest")
                return None
            raise BacktestError(
                503, error_body("catalog_unavailable", "the data catalog could not be read")
            ) from None

    async def _kronos_plan(
        st: State,
        body: BacktestRequest,
        rows: list[dict[str, Any]],
        instrument_id: str,
        interval: str,
    ) -> tuple[Any, dict[str, Any]]:
        """
        Patch 5.3: plan and assess the Kronos forecasts of a backtest (shared by create and pre-flight).
        Raises `BacktestError` for a refusal (too many forecasts, forecaster not running).
        """
        if st.forecasts is None:
            raise BacktestError(
                503,
                error_body("forecaster_unavailable", "the forecast service is not available"),
            )
        try:
            doc = st.settings.read_optional()
        except DeployError:
            doc = None
        try:
            plan, assessment = await st.forecasts.plan(
                kronos_info=rows,
                settings_doc=doc,
                interval=interval,
                bar_type=registry.bar_type_for(instrument_id, interval),
                bar_ns=registry.interval_seconds(interval) * 1_000_000_000,
                start=body.start,
                end=body.end,
            )
        except PrepError as exc:
            raise BacktestError(
                exc.status, error_body(exc.code, exc.message, **exc.extra)
            ) from None
        refuse = assessment.get("refuse")
        if refuse:
            raise BacktestError(
                503 if refuse["code"] == "forecaster_unavailable" else 422,
                error_body(refuse["code"], refuse["message"], forecast=assessment),
            )
        return plan, assessment

    async def _sizing_warnings(
        st: State,
        body: BacktestRequest,
        instrument_id: str,
        interval: str,
        graph_json: str | None,
    ) -> list[dict[str, Any]]:
        if graph_json is None:
            return []  # custom code: no graph to check
        try:
            inputs = sizing_check.sizing_inputs(json.loads(graph_json), body.inputs)
            spec, price = await _read_spec(
                st, instrument_id, registry.bar_type_for(instrument_id, interval)
            )
            return sizing_check.check_sizing(
                inputs,
                spec,
                price=price,
                starting_balance=body.starting_balance,
                leverage=body.leverage,
                max_order_notional=body.options.max_order_notional,
                max_position_qty=body.options.max_position_qty,
            )
        except Exception:
            return [sizing_check.unchecked_warning("the catalog could not be read")]

    @app.post("/api/backtests/preflight")
    async def preflight_backtest(
        body: BacktestRequest,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        """
        Non-blocking pre-flight order-size check for a backtest request (writes nothing).
        """
        st = _state(request)
        if body.source != "strategy" or not body.strategy_id:
            return {"warnings": [], "checked": False}
        row = _get_strategy(st, body.strategy_id)
        vrow = st.db.get_version(body.strategy_id, body.version or row["current_version"])
        if vrow is None:
            raise HTTPException(404, detail=error_body("not_found", "version not found"))
        graph = json.loads(vrow["graph_json"])
        _refuse_model(graph)
        inputs = sizing_check.sizing_inputs(graph, body.inputs)
        if inputs is not None and inputs.get("precise_poc"):  # Patch 2.5 (same rule as create)
            raise HTTPException(
                422, detail=error_body("precise_poc_needs_live", PRECISE_BACKTEST_MESSAGE)
            )
        try:
            instrument_id, interval = validate_market(
                body.instrument_id or (inputs or {}).get("instrument_id"),
                body.interval or (inputs or {}).get("interval"),
            )
        except BacktestError as exc:
            raise HTTPException(
                exc.status, detail=error_body("bad_request", str(exc.detail))
            ) from None
        warnings = await _sizing_warnings(st, body, instrument_id, interval, vrow["graph_json"])
        out: dict[str, Any] = {"warnings": warnings, "checked": True}
        compiled = compile_graph(graph)  # Patch 5.3: the Kronos forecast estimate
        if compiled.ok and fb.feeds_of(compiled.info):  # Patch D45b: the other coins
            feed_problem = fb.override_problem(compiled.info, body.instrument_id)
            if feed_problem:
                raise HTTPException(422, detail=error_body(fb.CODE_OVERRIDE, feed_problem))
            try:
                out["other_coins"] = await _feeds_preflight(
                    st, compiled.info, interval, body.start, body.end, instrument_id
                )
            except BacktestError as exc:
                raise HTTPException(exc.status, detail=exc.detail) from None
            out["warnings"] = warnings = [*warnings, *out["other_coins"]["warnings"]]
        kronos_rows = fb.kronos_rows(compiled.info) if compiled.ok else None
        if kronos_rows:
            try:
                _plan, assessment = await _kronos_plan(
                    st, body, kronos_rows, instrument_id, interval
                )
            except BacktestError as exc:
                detail = (
                    exc.detail
                    if isinstance(exc.detail, dict)
                    else error_body("bad_request", str(exc.detail))
                )
                raise HTTPException(exc.status, detail=detail) from None
            warning = fp.warning_for(assessment)
            out["forecast"] = {k: v for k, v in assessment.items() if k != "refuse"}
            out["warnings"] = [
                *warnings,
                *([warning] if warning else []),
            ]
        return out

    def _period_ms(start: str, end: str) -> tuple[int, int]:
        try:
            return coverage.parse_iso_ms(start), coverage.parse_iso_ms(end)
        except ValueError:
            raise BacktestError(
                422, error_body("bad_request", "start and end must be ISO-8601 timestamps")
            ) from None

    async def _feeds_preflight(
        st: State, info: dict[str, Any], interval: str, start: str, end: str, instrument_id: str
    ) -> dict[str, Any]:
        """
        Patch D45b: what the other coins of a strategy need for this period, for the pre-flight: the size
        limit is refused (422, as a backtest does); missing data is reported as warnings (the backtest
        itself refuses it with a 409 `feed_data_missing`).
        """
        start_ms, end_ms = _period_ms(start, end)
        now_ms = int(time.time() * 1000)
        over = fb.bars_problem(info, interval, start_ms, min(end_ms, now_ms))
        if over:
            raise BacktestError(
                422,
                error_body(fb.CODE_BARS, over["message"], bars=over["bars"], limit=over["limit"]),
            )
        delisted = {
            str(f["instrument_id"])
            for f in info.get("feeds") or []
            if (st.db.instrument_get(str(f["instrument_id"])) or {}).get("delisted")
        }
        problems = await asyncio.to_thread(
            fb.data_problems,
            st.config.catalog_dir,
            info,
            start_ms,
            end_ms,
            now_ms,
            instrument_id,
            interval,
            delisted,
        )
        edges = (
            []
            if problems
            else await asyncio.to_thread(
                fb.edge_warnings, st.config.catalog_dir, info, start_ms, end_ms, now_ms
            )
        )
        return {
            "coins": [
                {k: f[k] for k in ("index", "node_id", "instrument_id", "base_interval")}
                for f in fb.feeds_of(info)
            ],
            "data_ok": not problems,
            "problems": problems,
            "warnings": [
                {"severity": "warning", "code": fb.CODE_DATA, "message": p["message"]}
                for p in problems
            ]
            + edges,
        }

    async def _require_feeds(
        st: State, info: dict[str, Any], interval: str, start: str, end: str, instrument_id: str
    ) -> None:
        """
        Patch D45b: a backtest of a strategy with other coins needs each coin's base series for the period
        and its history before the start (409 `feed_data_missing`, naming the coin and the range); the size
        limits of the sandbox are checked first (422).
        """
        doc = await _feeds_preflight(st, info, interval, start, end, instrument_id)
        if doc["problems"]:
            raise BacktestError(409, fb.data_refusal(doc["problems"]))

    async def _require_data(
        st: State, instrument_id: str, interval: str, start: str, end: str
    ) -> None:
        bar_type = registry.bar_type_for(instrument_id, interval)
        listing = await asyncio.to_thread(
            catalog_ops.list_catalog, st.config.catalog_dir, count_rows=False
        )
        series = {b["bar_type"]: b for b in listing["bar_types"]}
        if registry.is_second_interval(interval):
            # Patch 1.1b: second candles are recorded by the node (Settings -> Market data), never
            # downloaded, and exist only for the recorded (retention-limited) window
            found = series.get(bar_type)
            if found is None:
                raise BacktestError(
                    422,
                    error_body(
                        "no_data",
                        f"no recorded {interval} candles for {instrument_id}; second candles are "
                        "recorded live by the node (Settings -> Market data) and cannot be downloaded",
                    ),
                )
            problem = catalog_ops.second_window_problem(found, interval, start, end)
            if problem:
                raise BacktestError(422, error_body("outside_coverage", problem))
            return
        if bar_type not in series:
            raise BacktestError(
                422,
                error_body(
                    "no_data",
                    f"no data for {bar_type} in the catalog; press Run backtest on the Backtest page: it downloads it first",
                ),
            )

    @app.get("/api/backtests")
    async def list_backtests(
        request: Request,
        include_comparisons: bool = False,
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        # Patch D65: the backtests of a deployment comparison belong to that deployment; they are listed on request
        return {
            "backtests": _state(request).backtests.list(include_comparisons=include_comparisons)
        }

    # Patch D65: a deployment against a backtest of its period, and the measured slippage of a coin
    comparison_routes.register_comparison_routes(
        app,
        get_state=_state,
        auth=auth,
        mutation=mutation,
        start_backtest=create_backtest,
    )

    def _backtest(st: State, job_id: str) -> dict[str, Any]:
        job = st.backtests.get(job_id)
        if job is None:
            raise HTTPException(404, detail=error_body("not_found", "backtest not found"))
        return job

    @app.get("/api/backtests/{job_id}")
    async def get_backtest(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        return _backtest(_state(request), job_id)

    def _result(st: State, job_id: str) -> dict[str, Any]:
        job = _backtest(st, job_id)
        if job["state"] not in ("completed",):
            raise HTTPException(
                409,
                detail=error_body(
                    "not_ready",
                    f"backtest is {job['state']}",
                    state=job["state"],
                    error=job["error"],
                ),
            )
        result = st.backtests.result(job_id)
        if result is None:
            raise HTTPException(
                410, detail=error_body("result_gone", "the result file is no longer available")
            )
        return result

    @app.get("/api/backtests/{job_id}/result")
    async def backtest_result(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = _state(request)
        return {"job": _backtest(st, job_id), **_result(st, job_id)}

    @app.get("/api/backtests/{job_id}/export")
    async def backtest_export_bundle(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> Response:
        """
        Patch 2.9: one JSON file with everything about a finished run (metadata, graph, metrics,
        KPIs by side, equity and drawdown, engine stats, orders, trades, block snapshots and the full
        trace if it was recorded), made to be kept.
        """
        st = _state(request)
        job = _backtest(st, job_id)
        result = _result(st, job_id)
        graph_doc: dict[str, Any] | None = None
        strategy_name: str | None = None
        if job["strategy_id"]:
            srow = st.db.get_strategy(job["strategy_id"])
            strategy_name = srow["name"] if srow else None
            vrow = st.db.get_version(job["strategy_id"], job["strategy_version"] or 0)
            if vrow is not None:
                graph_doc = json.loads(vrow["graph_json"])
        doc = backtest_export.build_export(
            job=job,
            result=result,
            trace=st.backtests.trace(job_id),
            graph_doc=graph_doc,
            strategy_name=strategy_name or job["name"],
            compiler_version_now=COMPILER_VERSION,
        )
        filename = backtest_export.export_filename(strategy_name or job["name"], job_id)
        return Response(
            content=json.dumps(doc, separators=(",", ":"), allow_nan=False),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/backtests/{job_id}/equity")
    async def backtest_equity(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        r = _result(_state(request), job_id)
        out: dict[str, Any] = {"equity": r["equity"], "summary": r["summary"]}
        by_side = r.get("by_side")  # Patch D14: additive, absent in results stored before it
        if isinstance(by_side, dict) and "stats" in by_side:
            out["by_side"] = {"basis": by_side.get("basis"), "stats": by_side["stats"]}
        return out

    @app.get("/api/backtests/{job_id}/trades")
    async def backtest_trades(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        return {"trades": _result(_state(request), job_id)["trades"]}

    @app.get("/api/backtests/{job_id}/orders")
    async def backtest_orders(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        return {"orders": _result(_state(request), job_id)["orders"]}

    @app.get("/api/backtests/{job_id}/chart")
    async def backtest_chart(
        job_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        r = _result(_state(request), job_id)
        return {
            "bars": r["bars"],
            "bars_downsampled": r["bars_downsampled"],
            "markers": r["markers"],
        }

    @app.post("/api/backtests/{job_id}/cancel")
    async def cancel_backtest(
        job_id: str, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = _state(request)
        _backtest(st, job_id)
        if not st.backtests.cancel(job_id):
            raise HTTPException(
                409, detail=error_body("not_cancellable", "backtest already finished")
            )
        return {"cancelling": True}

    @app.delete("/api/backtests/{job_id}", status_code=204)
    async def delete_backtest(
        job_id: str, request: Request, _: security.Session = Depends(mutation)
    ) -> Response:
        st = _state(request)
        _backtest(st, job_id)
        if not st.backtests.delete(job_id):
            raise HTTPException(
                409, detail=error_body("not_deletable", "backtest is still running")
            )
        return Response(status_code=204)

    # ---------------------------------------------------------------- node + deployments
    @app.get("/api/node/status")
    async def node_status(request: Request, _: security.Session = Depends(auth)) -> dict[str, Any]:
        st = _state(request)
        # the old fields describe the demo node; `nodes` carries both (Patch D62a)
        return {
            **_node_status_public(await _read_node_status(st)),
            "nodes": await _nodes_public(st),
        }

    @app.get("/api/deployments")
    async def deployments(request: Request, _: security.Session = Depends(auth)) -> dict[str, Any]:
        st = _state(request)
        status = await _read_node_status(st)
        # Patch 3.3: a kill the node finished while nobody was waiting is finalised here
        st.deployments.finalize_kills(status)
        node = _node_status_public(status)
        active = [_with_node_state(row, status) for row in st.deployments.active()]
        # Patch D62a: the old fields above describe the demo node only; the mainnet node's deployments
        # are in `nodes.mainnet` and, with the demo node's, in `active_all` / `history_all`
        mainnet_service = st.deployments_mainnet
        mainnet_status = await _read_node_status(st, MAINNET_NODE) if mainnet_service else None
        mainnet_active: list[dict[str, Any]] = []
        if mainnet_service is not None:
            mainnet_service.finalize_kills(mainnet_status)
            mainnet_active = [
                _with_node_state(row, mainnet_status) for row in mainnet_service.active()
            ]
        nodes_view: dict[str, Any] = {
            "demo": {
                "engine": st.deployments.engine,
                "environment": "demo",
                "current": active[0] if active else None,
                "active": active,
                "node": node,
                "history": st.deployments.history(),
                "migration_note": st.deployments.migration_note,
            },
            MAINNET_NODE: {
                "configured": mainnet_service is not None,
                "engine": "multi",
                "environment": st.config.mainnet_environment,
                "current": mainnet_active[0] if mainnet_active else None,
                "active": mainnet_active,
                "node": _node_status_public(mainnet_status),
                "history": mainnet_service.history() if mainnet_service else [],
                "migration_note": mainnet_service.migration_note if mainnet_service else None,
                "error": st.mainnet_error,
            },
        }
        unlisted = st.deployments.unlisted(status)
        if mainnet_service is not None:
            unlisted += mainnet_service.unlisted(mainnet_status)
        return {
            # only when there is one: strategies the node runs that are in no list
            **({"unlisted": unlisted} if unlisted else {}),
            "engine": st.deployments.engine,
            # compatibility with the single-deployment UI/API: the newest active deployment
            "current": active[0] if active else None,
            # Patch 3.0: every active deployment, newest first, with what the node reports for it
            "active": active,
            "node": node,
            "history": st.deployments.history(),
            # Patch D63: no typed phrase for a mainnet deployment any more (the field stays for old pages)
            "mainnet_confirm_phrase_required": False,
            "migration_note": st.deployments.migration_note,
            "nodes": nodes_view,
            "active_all": sorted(
                [*active, *mainnet_active], key=lambda row: row["created_at"], reverse=True
            ),
            "history_all": st.deployments.history(all_nodes=True),
        }

    @app.get("/api/deployments/remembered-limits")
    async def deployments_remembered_limits(
        request: Request,
        strategy_id: str,
        instrument_id: list[str] = Query([], max_length=20),
        _: security.Session = Depends(auth),
    ) -> dict[str, Any]:
        """
        Patch D63: the size limits of the last real-money deployment of this strategy on the first of the
        coins (and the position cap of each coin), so the deploy form can fill them in. Read only: it
        never applies anything.
        """
        st = _state(request)
        service = st.deployments_mainnet
        if service is None:
            return {"found": False}
        return service.remembered_limits(strategy_id, [c for c in instrument_id if c])

    @app.post("/api/deployments")
    async def deploy(
        body: DeployRequest, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = _state(request)
        try:
            service = _service_for_environment(st, body.environment)
            status = await _read_node_status(st, service.node)
            if service.node == MAINNET_NODE:
                await _refuse_if_demo_node_trades_real(st)
            result = service.deploy(body, status)
        except DeployError as exc:
            raise HTTPException(exc.status, detail=exc.to_json()) from None
        if body.validate_only:  # D2: non-blocking order-size warnings in the wizard's Review step
            result = {
                **result,
                "warnings": await _deploy_forecast_warnings(st, body),
                "sizing_warnings": await _deploy_sizing_warnings(st, body, result),
                "sizing_summary": await _deploy_sizing_summary(st, body, result, status),
            }
        return result

    @app.post("/api/deployments/sizing")
    async def deployment_sizing(
        body: DeployRequest, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        """
        Order-size warnings for the deploy wizard's Review step: no gates, writes nothing, no audit.
        """
        st = _state(request)
        try:
            node = _service_for_environment(st, body.environment).node
        except DeployError:
            node = "demo"
        return {
            "warnings": await _deploy_forecast_warnings(st, body),
            "sizing_warnings": await _deploy_sizing_warnings(st, body, {}),
            "sizing_summary": await _deploy_sizing_summary(
                st, body, {}, await _read_node_status(st, node)
            ),
        }

    async def _deploy_sizing_summary(
        st: State, body: DeployRequest, result: dict[str, Any], status: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """
        Patch D4: effective size / margin of the sizing leverage for the confirm dialog (non-blocking).
        """
        try:
            preview = result.get("manifest_preview") or {}
            service = _service_for_environment(st, body.environment)
            environment = preview.get("environment") or service.resolve_environment(body, status)
            paper = service._paper(environment, status)
            leverage = float(preview.get("sizing_leverage") or 0)
            if not leverage:
                leverage = (
                    float((service.paper_leverage or st.deployments.paper_leverage)() or 1)
                    if paper
                    else body.sizing_leverage
                )
            strategy = st.db.get_strategy(body.strategy_id)
            vrow = st.db.get_version(
                body.strategy_id, body.version or (strategy or {})["current_version"]
            )
            inputs = sizing_check.sizing_inputs(json.loads(vrow["graph_json"]), body.inputs)
            instrument_id = (
                preview.get("instrument_id")
                or body.instrument_id
                or (inputs or {}).get("instrument_id")
            )
            interval = (inputs or {}).get("interval")
            bar_type = registry.bar_type_for(instrument_id, interval) if interval else None
            spec, price = await _read_spec(st, instrument_id, bar_type)
            balance = None
            if (
                paper
            ):  # the running paper account's balance (it may be carried over), else the setting
                running = ((status or {}).get("paper_info") or {}).get("starting_balance")
                balance = float(running) if running else st.settings.paper_balance()
            summary = sizing_check.leverage_summary(
                inputs,
                spec,
                leverage=leverage,
                price=price,
                balance=balance,
                max_order_notional=body.risk.max_order_notional,
                max_position_qty=body.risk.max_position_qty,
            )
            if summary is not None:
                summary["paper"] = paper
            coins = body.instrument_ids or []
            if len(coins) > 1:
                # Patch 3.1: sizing applies to each of the N instances, with each coin's own spec,
                # price and position cap (never the first coin's figures times N)
                caps = body.risk_by_instrument or {}
                per_coin: dict[str, dict[str, Any] | None] = {}
                for coin in coins:
                    coin_bar = registry.bar_type_for(coin, interval) if interval else None
                    coin_spec, coin_price = await _read_spec(st, coin, coin_bar)
                    per_coin[coin] = sizing_check.leverage_summary(
                        inputs,
                        coin_spec,
                        leverage=leverage,
                        price=coin_price,
                        balance=balance,
                        max_order_notional=body.risk.max_order_notional,
                        max_position_qty=(caps[coin].max_position_qty if coin in caps else None),
                    )
                summary = {
                    **(summary or {"sizes": []}),
                    "exposure": sizing_check.exposure_summary(
                        per_coin, body.risk.max_order_notional
                    ),
                }
            return summary
        except Exception:
            return None

    async def _deploy_forecast_warnings(st: State, body: DeployRequest) -> list[dict[str, Any]]:
        """
        Patch 5.3: a strategy with a Kronos forecast block needs the optional forecaster service; when
        it is not reachable the deployment still works (the block's outputs have no value) - say so.
        Non-blocking, never raises.
        """
        try:
            strategy = st.db.get_strategy(body.strategy_id)
            vrow = st.db.get_version(
                body.strategy_id, body.version or (strategy or {})["current_version"]
            )
            compiled = compile_graph(json.loads(vrow["graph_json"]))
            if not compiled.ok or not compiled.info.get("kronos"):
                return []
            if st.forecasts is None:
                return []
            health = await st.forecasts.health()
            if health["reachable"]:
                return []
            return [
                {
                    "severity": "warning",
                    "code": "kronos_forecaster_unreachable",
                    "message": (
                        "this strategy has a Kronos forecast block but the forecaster is not "
                        f"reachable ({health['message'] or 'no answer'}): the block's outputs "
                        "will have no value, except fresh, which is false (so a rule on not fresh is true then), until it is running. It "
                        "starts with the lab by itself; the strategy picks it up by itself."
                    ),
                }
            ]
        except Exception:
            return []

    async def _deploy_sizing_warnings(
        st: State, body: DeployRequest, result: dict[str, Any]
    ) -> list[dict[str, Any]]:
        try:
            preview = result.get("manifest_preview") or {}
            strategy = st.db.get_strategy(body.strategy_id)
            vrow = st.db.get_version(
                body.strategy_id, body.version or (strategy or {})["current_version"]
            )
            inputs = sizing_check.sizing_inputs(json.loads(vrow["graph_json"]), body.inputs)
            instrument_id = (
                preview.get("instrument_id")
                or body.instrument_id
                or (inputs or {}).get("instrument_id")
            )
            interval = (inputs or {}).get("interval")
            bar_type = registry.bar_type_for(instrument_id, interval) if interval else None
            spec, price = await _read_spec(st, instrument_id, bar_type)
            return sizing_check.check_sizing(
                inputs,
                spec,
                price=price,
                max_order_notional=body.risk.max_order_notional,
                max_position_qty=body.risk.max_position_qty,
            )
        except Exception:
            return [sizing_check.unchecked_warning("the catalog could not be read")]

    @app.post("/api/deployments/stop")
    async def deployments_stop(
        body: StopRequest, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = _state(request)
        try:
            service = _service_for_node(st, body.node)  # Patch D62a: no node named = the demo node
            positions = await _open_positions(st, service.node)
            return service.stop(
                body.model_copy(update={"node": None}),
                await _read_node_status(st, service.node),
                positions,
            )
        except DeployError as exc:
            raise HTTPException(exc.status, detail=exc.to_json()) from None

    @app.post("/api/deployments/{deployment_id}/stop")
    async def deployment_stop(
        deployment_id: str,
        body: StopRequest,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        """
        Patch 3.0: stop (or, with `flatten`, flatten) ONE deployment by id.
        """
        st = _state(request)
        try:
            # `node` matters only for an id without a row (a strategy the node runs, not listed)
            service = _service_for_deployment(st, deployment_id, body.node)
            positions = await _open_positions(st, service.node)
            return service.stop(
                body.model_copy(update={"all": False, "node": None}),
                await _read_node_status(st, service.node),
                positions,
                deployment_id,
            )
        except DeployError as exc:
            raise HTTPException(exc.status, detail=exc.to_json()) from None

    @app.post("/api/deployments/{deployment_id}/kill")
    async def deployment_kill(
        deployment_id: str,
        body: KillRequest,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> Response:
        """
        Patch 3.3: the emergency stop of ONE deployment (multi engine). No phrase and no arming, on
        mainnet too: it only reduces risk. Waits up to `KILL_WAIT_SECS` for the node's report (200 with
        the report); when the node is still working it answers 202 with the progress and
        `GET /api/deployments/<id>/kill` gives the rest.
        """
        st = _state(request)
        try:
            service = _service_for_deployment(st, deployment_id)
            service.kill(deployment_id, await _read_node_status(st, service.node), body.reason)
        except DeployError as exc:
            raise HTTPException(exc.status, detail=exc.to_json()) from None
        return await _kill_answer(st, deployment_id, service)

    @app.get("/api/deployments/{deployment_id}/kill")
    async def deployment_kill_status(
        deployment_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = _state(request)
        try:
            service = _service_for_deployment(st, deployment_id)
            return service.kill_progress(deployment_id, await _read_node_status(st, service.node))
        except DeployError as exc:
            raise HTTPException(exc.status, detail=exc.to_json()) from None

    @app.post("/api/deployments/{deployment_id}/resume")
    async def deployment_resume(
        deployment_id: str,
        body: ResumeRequest,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st = _state(request)
        try:
            service = _service_for_deployment(st, deployment_id)
            if service.node == MAINNET_NODE:
                await _refuse_if_demo_node_trades_real(st)
            return service.resume(
                deployment_id, body.confirm_phrase, await _read_node_status(st, service.node)
            )
        except DeployError as exc:
            raise HTTPException(exc.status, detail=exc.to_json()) from None

    @app.get("/api/deployments/{deployment_id}")
    async def deployment(
        deployment_id: str, request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        row = _state(request).deployments.get(deployment_id)
        if row is None:
            raise HTTPException(404, detail=error_body("not_found", "deployment not found"))
        return row

    @app.get("/api/audit")
    async def audit(
        request: Request, limit: int = 200, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        return {"entries": _state(request).db.list_audit(max(1, min(limit, 1000)))}
