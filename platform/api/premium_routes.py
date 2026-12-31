"""
`/api/premium/*` (spec 2.5 and 5.6). The API does nothing by itself here: it leaves command files
for the agent in `/premium-inbox` and reads what the agent and the launcher wrote. It adds what only
the API knows: the strategies that run now and the AutoPilot searches.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from zevs_premium import launcher

from . import manifest as manifest_lib
from .compiler import kronos
from .deployments import _short_coin

LOG = logging.getLogger("premium_routes")

PREMIUM = Path("/premium")
INBOX = Path("/premium-inbox")
AGENT_SILENT_AFTER = 60
ANSWER_WAIT = 20.0
ANSWER_WAIT_TAKEN = 30.0  # more, once the agent has taken the command
NODE_WAIT = 2.0
ANSWER_EVERY = 0.1

# a deploy, stop, kill or resume that is being answered right now
_DEPLOYING = re.compile(r"^/api/deployments(/stop|/[^/]+/(stop|kill|resume))?$")


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Finish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(max_length=64)
    state: str | None = Field(default=None, max_length=64)


class Seen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategies_seen: StrictBool = False
    state: str | None = Field(default=None, max_length=32)  # the package state the page shows
    # the deployments the question named: one that it did not name is asked about first
    seen_ids: list[str] | None = Field(default=None, max_length=1000)


def _refused(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status, detail={"error": code, "message": message, **extra})


def _state_changed() -> HTTPException:
    return _refused(
        409,
        "state_changed",
        "Something changed in the meantime, so nothing was restarted. Please look at this page again.",
    )


def register_premium_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., Any],
    mutation: Callable[..., Any],
    read_node_status: Callable[[Any, str], Awaitable[dict[str, Any] | None]],
    autopilot_running: Callable[[Any], int] | None = None,
    premium: Path | None = None,
    inbox: Path | None = None,
) -> None:
    premium = premium or PREMIUM  # read now, so that a test can patch the two names
    inbox = inbox or INBOX
    in_flight = [0]

    @app.middleware("http")
    async def count_deploys(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.method != "POST" or not _DEPLOYING.match(request.url.path):
            return await call_next(request)
        in_flight[0] += 1
        try:
            return await call_next(request)
        finally:
            in_flight[0] -= 1

    # ---- what the files say ---------------------------------------------------------------------

    def agent_status() -> dict[str, Any] | None:
        """`run/status.json`, or None when the agent has not written it for a minute."""
        try:
            status = json.loads(launcher.read_small(premium / "run" / "status.json", 65536) or b"")
            if time.time() - status["updated_at"] > AGENT_SILENT_AFTER:
                return None
        except (ValueError, KeyError, TypeError, RecursionError):
            return None
        return status

    def silent_status() -> dict[str, Any]:
        package: dict[str, Any] = {
            "state": "none",
            "version": "",
            "previous": "",
            "done": 0,
            "total": 0,
            "error": "",
            "numbers": {},
            "parts_down": [],
            "to": "",
            "repairing": False,
            "removed": False,
        }
        note = launcher.read_note(inbox)
        if note:
            folder = str(note.get("folder", ""))
            version = ""
            if re.fullmatch(r"[0-9a-f]{16}", folder):
                try:
                    text = launcher.read_small(
                        premium / "packages" / folder / "PACKAGE.json", 8 * 1024 * 1024
                    )
                    version = str(json.loads(text or b"")["version"])
                except (ValueError, KeyError, TypeError, RecursionError):
                    pass
            package |= {
                "state": "rolled_back",
                "version": version,
                "error": "start_api",
                "to": "free",
            }
        return {
            "agent": "silent",
            "test_shop": False,
            "clock_off_seconds": 0,
            "connection": {
                "state": "none",
                "url": "",
                "check": "",
                "expires_at": None,
                "name": "",
                "account": "",
                "error": "",
                "trying_again": False,
                "next_at": None,
            },
            "licence": {"state": "none", "reason": "", "renewed_at": None, "valid_until": None},
            "order": "none",
            "package": package,
        }

    # ---- what runs ------------------------------------------------------------------------------

    def services(st: Any) -> list[Any]:
        return [s for s in (st.deployments, st.deployments_mainnet) if s is not None]

    def trained_model(service: Any, row: dict[str, Any]) -> bool:
        # this file is the same in the free and the Premium tree: only names that both have
        version = service.db.get_version(row["strategy_id"], row["strategy_version"])
        try:
            nodes = json.loads(version["graph_json"])["nodes"]
            return any(
                node.get("type") == kronos.NODE_TYPE
                and (node.get("params") or {}).get("model") not in (None, "", kronos.MODEL_BASE)
                for node in nodes
                if isinstance(node, dict)
            )
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return False  # a graph that cannot be read

    def without_row(service: Any, item: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
        """A strategy the node runs that has no row in the list: what its file and the node say."""
        try:
            doc = service._unlisted_manifest(item["id"]) or {}
        except (OSError, ValueError):
            doc = {}  # a file that cannot be read
        strategy = doc.get("strategy") or {}
        name = doc.get("label") or strategy.get("name")
        if not name:
            coins = ", ".join(_short_coin(i) for i in item["instrument_ids"])
            name = "a strategy without a name" + (f" on {coins}" if coins else "")
        return {
            "id": item["id"],
            "name": name,
            # what nothing says about counts as real money on the node for real money
            "real_money": (doc.get("environment") or status.get("environment")) == "mainnet"
            and bool(strategy.get("places_orders", True))
            and not doc.get("dry_run"),
            "trained_model": False,
        }

    async def running_without_row(st: Any) -> list[dict[str, Any]]:
        found = []
        for service in services(st):
            try:
                status = await asyncio.wait_for(read_node_status(st, service.node), NODE_WAIT)
                found += [without_row(service, item, status) for item in service.unlisted(status)]
            except Exception:  # the question is asked in any case, never an error instead of it
                LOG.warning("what else the %s node runs is not known", service.node, exc_info=True)
        return found

    async def running(st: Any) -> list[dict[str, Any]]:
        listed = [
            {
                "id": str(row["id"]),
                "name": row["label"],
                "real_money": row["environment"] == "mainnet"
                and bool(row["places_orders"])
                and not row["dry_run"],
                "trained_model": trained_model(service, row),
            }
            for service in services(st)
            for row in service.active()
        ]
        return listed + await running_without_row(st)

    def searches(st: Any) -> int:
        return autopilot_running(st) if autopilot_running else 0

    async def kill_under_way(st: Any) -> bool:
        for service in services(st):
            waiting = [
                row["id"]
                for row in service.active()
                if manifest_lib.read_kill_request(service.dir, row["id"]) is not None
            ]
            if not waiting:
                continue
            try:
                status = await asyncio.wait_for(read_node_status(st, service.node), NODE_WAIT)
            except TimeoutError:
                return True  # a kill was asked for and nothing says that it is over
            for record in (status or {}).get("deployments") or []:
                name = str(record.get("deployment_id") or record.get("id") or "")
                if name.split(":")[0] not in waiting:
                    continue
                if (record.get("kill") or {}).get("state") not in ("done", "incomplete"):
                    return True
        return False

    async def may_restart(st: Any, seen: bool, seen_ids: list[str] | None) -> None:
        if in_flight[0] or await kill_under_way(st):
            raise _refused(409, "busy", "A deployment is being started or stopped. Try again.")
        found = await running(st)
        unnamed = any(row["id"] not in (seen_ids or []) for row in found)
        if found and (not seen or unnamed):
            raise _refused(
                409,
                "strategies_running",
                "Strategies are running.",
                running=found,
                autopilot_running=searches(st),
            )

    # ---- commands -------------------------------------------------------------------------------

    def alive() -> dict[str, Any]:
        status = agent_status()
        if status is None:
            raise _refused(503, "agent_silent", "The licence service does not answer.")
        return status

    async def command(name: str, **fields: Any) -> dict[str, Any]:
        """Leaves the command and waits until the agent has done it. Returns the status then."""
        alive()
        # the agent takes them in name order and names the last one it did
        ident = f"{time.time_ns():020d}-{secrets.token_hex(4)}"
        text = json.dumps({"command": name, "at": time.time(), "id": ident, **fields})
        path = inbox / f"cmd-{ident}.json"
        new = path.with_name(path.name + ".new")
        try:
            new.write_text(text, encoding="utf-8")
            os.replace(new, path)
        except OSError:
            new.unlink(missing_ok=True)
            raise _refused(503, "inbox", "The request could not be saved.") from None

        async def answered(seconds: float) -> dict[str, Any] | None:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                status = agent_status()
                if status and str(status.get("request", "")) >= ident:
                    return status
                await asyncio.sleep(ANSWER_EVERY)
            return None

        status = await answered(ANSWER_WAIT)
        if status is None:
            try:
                path.unlink()  # not taken yet: it is never carried out
            except FileNotFoundError:
                status = await answered(ANSWER_WAIT_TAKEN)  # the agent has it
            else:
                raise _refused(
                    503,
                    "agent_busy",
                    "Zevs is waiting for zevs.app. Nothing was changed. Try again in a minute.",
                )
        if status is None:
            if agent_status() is not None:  # it lives and has the command: no reason to restart
                raise _refused(
                    503,
                    "agent_slow",
                    "Zevs is still working on it. Look at this page again in a minute.",
                )
            raise _refused(503, "agent_silent", "The licence service does not answer.")
        if status.get("ignored") == ident:
            raise _state_changed()
        return status

    # ---- the endpoints --------------------------------------------------------------------------

    @app.get("/api/premium/status")
    async def premium_status(request: Request, _: Any = Depends(auth)) -> dict[str, Any]:
        st = get_state(request)
        status = agent_status() or silent_status()
        status.pop("request", None)
        status.pop("ignored", None)
        status.pop("updated_at", None)
        status.get("connection", {}).pop("state_sha256", None)
        return status | {"running": await running(st), "autopilot_running": searches(st)}

    @app.post("/api/premium/connect")
    async def premium_connect(
        body: Empty, request: Request, _: Any = Depends(mutation)
    ) -> dict[str, Any]:
        status = await command("connect", host=request.headers.get("host", ""))
        connection = status["connection"]
        return {
            "url": connection["url"],
            "check": connection["check"],
            "expires_at": connection["expires_at"],
        }

    @app.post("/api/premium/connect/finish")
    async def premium_finish(body: Finish, _: Any = Depends(mutation)) -> dict[str, Any]:
        connection = alive().get("connection", {})
        if body.state is not None:
            known = str(connection.get("state_sha256", ""))
            given = hashlib.sha256(body.state.encode()).hexdigest()
            expires = connection.get("expires_at")
            if (
                not secrets.compare_digest(given, known)
                or not isinstance(expires, int)
                or time.time() >= expires
            ):
                raise _refused(409, "state_unknown", "This link was not started by this Zevs.")
        await command("finish", code=body.code, state=body.state)
        return {"accepted": True}

    @app.post("/api/premium/connect/cancel")
    async def premium_cancel(body: Empty, _: Any = Depends(mutation)) -> dict[str, Any]:
        await command("cancel")
        return {"accepted": True}

    @app.post("/api/premium/check")
    async def premium_check(body: Empty, _: Any = Depends(mutation)) -> dict[str, Any]:
        await command("check")
        return {"accepted": True}

    @app.post("/api/premium/disconnect")
    async def premium_disconnect(body: Empty, _: Any = Depends(mutation)) -> dict[str, Any]:
        await command("disconnect")
        return {"accepted": True}

    @app.post("/api/premium/restart")
    async def premium_restart(
        body: Seen, request: Request, _: Any = Depends(mutation)
    ) -> dict[str, Any]:
        package = alive().get("package", {})
        state_word = package.get("state")
        if body.state is not None and body.state != state_word:
            raise _state_changed()
        # "Try again" is this same button on a failed or rolled back package
        again = state_word in ("failed", "rolled_back")
        if state_word == "rolled_back" and package.get("repairing"):
            # a damaged package: the agent fetches a good copy and restarts nothing
            await command("try_again", seen=state_word, fetch_only=True)
            raise _refused(
                409,
                "fetching_first",
                "Zevs fetches a good copy first. Nothing was restarted. "
                "Press Try again when the download is done.",
            )
        if state_word != "failed":
            await may_restart(get_state(request), body.strategies_seen, body.seen_ids)
        # `seen`: the agent does nothing when the package is in another state by now
        await command("try_again" if again else "restart", seen=state_word)
        return {"accepted": True}

    @app.post("/api/premium/remove")
    async def premium_remove(
        body: Seen, request: Request, _: Any = Depends(mutation)
    ) -> dict[str, Any]:
        await may_restart(get_state(request), body.strategies_seen, body.seen_ids)
        await command("remove")
        return {"accepted": True}
