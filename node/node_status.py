"""
Read-only node status for the platform API.

`run_node.py` writes its own state to a local file (`CHILD_STATUS_FILE`); the supervisor merges it
with facts it can always compute (which key PAIRS are present as booleans, never the keys, and
whether the real-money gate is open) and publishes the result to Redis key
`trader-<TRADER_ID>:platform:node_status` (TTL 30 s). The API reads it to decide whether a
deployment target has keys, and the UI shows it.

Standard library only.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import node_identity
import runtime_settings

CHILD_STATUS_FILE = os.environ.get("NODE_CHILD_STATUS_FILE", "/tmp/node_child_status.json")  # noqa: S108
# Written by the in-node reporter actor (account balances, paper positions); read by the supervisor.
ACCOUNT_STATUS_FILE = os.environ.get("NODE_ACCOUNT_STATUS_FILE", "/tmp/node_account_status.json")  # noqa: S108
ACCOUNT_STALE_SECS = 15
STATUS_TTL_SECS = 30
MAINNET_CONFIRMATION = runtime_settings.MAINNET_CONFIRMATION
KEY_VARS = {
    "demo": ("BYBIT_DEMO_API_KEY", "BYBIT_DEMO_API_SECRET"),
    "testnet": ("BYBIT_TESTNET_API_KEY", "BYBIT_TESTNET_API_SECRET"),
    "mainnet": ("BYBIT_API_KEY", "BYBIT_API_SECRET"),
}


# What this node image can run beyond what every node since compiler v24 runs. The platform refuses to
# deploy a strategy that needs a feature (`info["needs_node"]` of its compile) the running node does not
# list here: a node that was started before the feature existed publishes no `capabilities` at all.
#   timeframe_blocks  Patch D44: Kronos forecast blocks and Volume Profile blocks on any timeframe of a
#                     multi-timeframe Bars block (per-block series in `kronos_feed`, seeded history)
#   extra_feeds       Patch D45c: Market bars blocks (other coins' bars): the node prepares each coin's
#                     history before the start (`feed_warmup`), keys the Kronos hub by series and
#                     publishes the feed status / stale alert per deployment instance
#   order_limits      Patch D63: the node's own size check (`order_limits`) for every deployment. Added to
#                     the published list only while the node runs the multi engine (the single engine
#                     installs no guard), see `build_status`
#   kronos_models     Patch K3: a Kronos block may name a fork of the model; the node's forecast feed asks the
#                     forecaster for that fork, checks the answer's echo and shows a refusal as a problem of
#                     the deployment. Unlike the others it is published only when the running CHILD reports it
#                     (`child["kronos_models"]`, written by the child's own `run_node.child_status` while the
#                     multi engine runs): the child loads the code on disk at its next start, the supervisor
#                     keeps the code it started with, so only a supervisor that has this code AND a child
#                     that says so can publish it (see `build_status`)
CAPABILITIES = ("timeframe_blocks", "extra_feeds")
ORDER_LIMITS_CAPABILITY = "order_limits"
KRONOS_MODELS_CAPABILITY = "kronos_models"


def status_key(trader_id: str) -> str:
    """
    Redis key of the published status.
    """
    return f"trader-{trader_id}:platform:node_status"


def engine_version() -> str | None:
    """
    Installed NautilusTrader version (distribution metadata: no heavy import), None if absent.
    """
    try:
        from importlib import metadata

        return metadata.version("nautilus-trader")
    except Exception:
        return None


def paper_key(trader_id: str) -> str:
    """
    Redis key of the last paper account state (carried over across node restarts).
    """
    return f"trader-{trader_id}:platform:paper_account"


def cache_scope_key(trader_id: str) -> str:
    """
    Redis key naming which trading scope (testnet / mainnet / paper) owns the node's cache keys.
    """
    return f"trader-{trader_id}:platform:cache_scope"


def key_pairs_present(
    env: Mapping[str, str],
    child_pairs: Mapping[str, bool] | None = None,
    only: tuple[str, ...] | None = None,
) -> dict[str, bool]:
    """
    Which environments have a COMPLETE key pair configured (booleans only): in `.env`, or (testnet,
    mainnet) in the encrypted store as reported by the node process that decrypted it.

    Patch D62a: `only` (a node pinned to one environment) limits the answer to the environments the node
    may look at; every other environment reads False, whatever the environment holds.
    """
    out = {
        name: bool((env.get(k) or "").strip() and (env.get(s) or "").strip())
        for name, (k, s) in KEY_VARS.items()
    }
    for name, present in (child_pairs or {}).items():
        if name in out and present:
            out[name] = True
    if only is not None:
        out = {name: present and name in only for name, present in out.items()}
    return out


def mainnet_confirm_set(env: Mapping[str, str], doc: Mapping[str, Any] | None = None) -> bool:
    """
    Whether the real-money gate is open: the `BYBIT_MAINNET_CONFIRM` line holds the acknowledgement phrase
    OR (Patch D70, `doc` = the node's settings document) the "Real-money trading" switch is on. The name is
    historic; the answer is the combined gate of `runtime_settings.mainnet_gate`.
    """
    return runtime_settings.mainnet_gate(env, doc)[0]


def gate_of_status(
    env: Mapping[str, str], child: Mapping[str, Any] | None, doc: Mapping[str, Any] | None
) -> tuple[bool, str | None]:
    """
    The gate to publish: what the node PROCESS reports it used (`child["mainnet_gate"]`, so the status never
    claims an open gate the running process does not have), else the decision of `runtime_settings` from the
    environment and the node's settings document. A malformed report is ignored.
    """
    reported = (child or {}).get("mainnet_gate")
    if isinstance(reported, Mapping) and isinstance(reported.get("open"), bool):
        source = reported.get("source")
        return reported["open"], source if isinstance(source, str) and reported["open"] else None
    return runtime_settings.mainnet_gate(env, doc)


def write_child_status(fields: dict[str, Any], path: str = CHILD_STATUS_FILE) -> None:
    """
    Atomically replace the child status file (called from `run_node.py`).
    """
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps({**fields, "updated_at": time.time()}))
        os.replace(tmp, target)
    except OSError:
        pass


def read_child_status(path: str = CHILD_STATUS_FILE) -> dict[str, Any] | None:
    """
    Read the child status file, or None if absent/corrupt.
    """
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def read_account_status(path: str = ACCOUNT_STATUS_FILE) -> dict[str, Any] | None:
    """
    Read the reporter's account file, or None if absent/corrupt.
    """
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_account_status(fields: dict[str, Any], path: str = ACCOUNT_STATUS_FILE) -> None:
    """
    Atomically replace the account file (called from the reporter actor inside the node).
    """
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(fields))
        os.replace(tmp, target)
    except OSError:
        pass


def build_status(
    env: Mapping[str, str],
    child: dict[str, Any] | None,
    supervisor: dict[str, Any],
    now: float | None = None,
    account: dict[str, Any] | None = None,
    settings_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Compose the published status document. `settings_doc` (Patch D70) is the node's own settings document,
    used for the real-money gate while the node process has not reported one.
    """
    child = child or {}
    ts = time.time() if now is None else now
    try:
        pinned = node_identity.pinned_environment(env)  # Patch D62a: None without the variable
    except node_identity.IdentityError:
        pinned = (
            None  # the node itself refuses an invalid value and exits; the status stays readable
        )
    if account is not None and ts - float(account.get("updated_at") or 0) > ACCOUNT_STALE_SECS:
        account = {**account, "stale": True}
    gate_open, gate_source = gate_of_status(env, child, settings_doc)
    out = {
        "ts": ts,
        "environment": child.get("environment")
        or pinned
        or (env.get("BYBIT_ENVIRONMENT") or "demo").lower(),
        "key_pairs": key_pairs_present(
            env,
            child.get("key_pairs"),
            node_identity.key_environments(pinned) if pinned is not None else None,
        ),
        "key_sources": child.get("key_sources") or {},
        # Patch D70: the COMBINED real-money gate (the `.env` line or the Settings switch); the name is historic
        "mainnet_confirm_set": gate_open,
        "engine_version": child.get("engine_version") or engine_version(),
        # Patch D44: what this image can run (see CAPABILITIES); absent in the status of an older node
        "capabilities": [
            *CAPABILITIES,
            *(
                [ORDER_LIMITS_CAPABILITY]
                if (
                    child.get("engine")
                    or (env.get("DEPLOYMENT_ENGINE") or "single").strip().lower()
                )
                == "multi"
                else []
            ),
            *(
                [KRONOS_MODELS_CAPABILITY]
                if child.get("kronos_models") is True and child.get("engine") == "multi"
                else []
            ),
        ],
        # None = unknown (the child has not reported yet, e.g. right after a restart): consumers must
        # not treat it as the legacy .env mode
        "mode_source": child.get("mode_source"),
        "legacy_reason": child.get("legacy_reason"),
        "paper": bool(child.get("paper", False)),
        "trading_epoch": child.get("trading_epoch"),
        "mode_notice": child.get("mode_notice"),
        "store": child.get("store") or {"ok": None, "error": None},
        "paper_info": child.get("paper_info"),
        "account": account,
        "mode": child.get("mode"),
        "node": {
            "state": child.get("state", "starting"),
            "started_at": child.get("started_at"),
            "last_error": child.get("last_error"),
            "updated_at": child.get("updated_at"),
        },
        "record_bars": child.get("record_bars") or {"enabled": False},
        "deployment": child.get("deployment") or {"state": "none"},
        # Patch 5.3: the Kronos forecaster as the node sees it (None: no strategy uses one)
        "forecaster": child.get("forecaster"),
        # Patch 3.0: the deployment engine the running node uses and, for the multi engine, one entry
        # per deployment (the API merges them by id); a node without the field is a single-engine node
        "engine": child.get("engine") or (env.get("DEPLOYMENT_ENGINE") or "single").strip().lower(),
        "deployments": child.get("deployments") or [],
        # Patch D25: where the engine comes from: "settings" (Settings page), "env" (DEPLOYMENT_ENGINE is
        # the default because the settings name none) or "env_locked" (DEPLOYMENT_ENGINE_FROM_ENV=true)
        "engine_source": supervisor.get("engine_source"),
        "supervisor": supervisor,
    }
    if pinned is not None:
        # Patch D62a: only a node service pinned to an environment says so (the status of a node without
        # the variable is exactly what it was before the patch)
        out["pinned_environment"] = pinned
        out["trader_id"] = (env.get("TRADER_ID") or "TRADER-001").strip()
        if pinned in node_identity.REAL_ENVIRONMENTS:
            # Patch D70: which source opened the real-money gate ("env", "switch", "both"; None = closed).
            # Only a real-money node says it: the demo node's status document is what it was.
            out["mainnet_gate_source"] = gate_source
    return out
