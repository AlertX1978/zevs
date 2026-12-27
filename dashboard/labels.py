"""
Strategy labels (Patch D20): the real name and version behind a Nautilus strategy id.

The node already publishes them in its status document (`trader-<ID>:platform:node_status`, which the
dashboard polls read-only for the trading epoch): the multi engine lists one entry per deployment
instance with its `nautilus_strategy_id`, the single engine runs its one deployment under the
positional id `GraphStrategy-001`. Nothing new is read or written for this.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

SINGLE_ENGINE_STRATEGY_ID = "GraphStrategy-001"
SINGLE_ENGINE_ID_RE = re.compile(r"^GraphStrategy-\d{3}$")
MAX_LABELS = 64
MAX_NAME = 80
MAX_ID = 64
LOADED_STATES = frozenset({"loaded", "loading", "needs_restart"})


def _text(value: Any, limit: int) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:limit]
    return None


def _version(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _label(entry: Mapping[str, Any], deployment_id: Any) -> dict[str, Any] | None:
    name = _text(entry.get("strategy_name"), MAX_NAME)
    if name is None:
        return None
    label: dict[str, Any] = {"name": name, "version": _version(entry.get("strategy_version"))}
    dep = _text(deployment_id, MAX_ID)
    if dep is not None:
        label["deployment_id"] = dep
    instrument = _text(entry.get("instrument_id"), MAX_ID)
    if instrument is not None:
        label["instrument_id"] = instrument
    return label


def extract_strategy_labels(status: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """
    Map each Nautilus strategy id to `{name, version, deployment_id?, instrument_id?}` from the
    node status. Unknown or malformed shapes give fewer (or no) labels, never an error.
    """
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(status, Mapping):
        return out
    deployments = status.get("deployments")
    if status.get("engine") == "multi" and isinstance(deployments, list):
        for entry in deployments:
            if not isinstance(entry, Mapping) or entry.get("state") not in LOADED_STATES:
                continue
            sid = _text(entry.get("nautilus_strategy_id"), MAX_ID)
            label = _label(entry, entry.get("deployment_id") or entry.get("id"))
            if sid is not None and label is not None and len(out) < MAX_LABELS:
                out[sid] = label
        return out
    single = status.get("deployment")
    if isinstance(single, Mapping) and single.get("state") in {"loaded", "paused_restart"}:
        label = _label(single, single.get("id"))
        if label is not None:
            out[SINGLE_ENGINE_STRATEGY_ID] = label
    return out


def labels_complete(status: Mapping[str, Any] | None) -> bool:
    """
    Whether the status document lists the deployments in a shape this module understands (Patch D53).

    Only then does a deployment that is missing from `extract_strategy_labels` mean it was stopped. A
    document of an unknown shape gives no labels as well, and that must never end a strategy run.
    """
    if not isinstance(status, Mapping):
        return False
    if status.get("engine") == "multi":
        return isinstance(status.get("deployments"), list)
    if "deployment" not in status:
        return False
    return status["deployment"] is None or isinstance(status["deployment"], Mapping)


def departed_states(status: Mapping[str, Any] | None) -> dict[str, str]:
    """
    The deployments the status still names but no longer lists as running (Patch D53): deployment id ->
    its state (`error`, `killed`, `kill_incomplete`, `paused_restart`, `stopped`, ...). A run whose
    deployment is in here ended for that reason; one that is not in the status at all was removed.
    """
    out: dict[str, str] = {}
    if not isinstance(status, Mapping):
        return out
    if status.get("engine") == "multi":
        entries = status.get("deployments")
        entries = entries if isinstance(entries, list) else []
        loaded = LOADED_STATES
    else:
        single = status.get("deployment")
        entries = [single] if isinstance(single, Mapping) else []
        loaded = frozenset({"loaded", "paused_restart"})
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        state = entry.get("state")
        dep = _text(entry.get("deployment_id") or entry.get("id"), MAX_ID)
        if (
            dep is not None
            and isinstance(state, str)
            and state not in loaded
            and len(out) < MAX_LABELS
        ):
            out[dep] = state[:32]
            # the multi engine lists one entry per instance (strategy id) of a deployment, each with its own state
            sid = _text(entry.get("nautilus_strategy_id"), MAX_ID)
            if sid is not None and len(out) < MAX_LABELS:
                out[f"{sid}@{dep}"] = state[:32]
    return out
