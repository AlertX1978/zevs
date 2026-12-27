"""
Says which strategies this node is told to run and which of them it has loaded, by name.
The installer and Start ask it before an update (to name real money) and after it (did they come back?).
Run inside a node container: python /app/deployment_report.py

    loaded <deployment id> <name>
    missing <deployment id> <name>
    report wanted=<n> loaded=<m>

A deployment is loaded only when all its coins are. The source is the node process's own status file in the
container's /tmp: it is empty again at every start of the container, so nothing left over from before can count.
When the node has not written it yet, the program fails: nothing is claimed.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import manifest
import node_status


def wanted(folder: Path, engine: str) -> dict[str, tuple[str, set[str]]]:
    """deployment id -> (name, the ids its status records must have), from the manifest files."""
    paths = [folder / manifest.ACTIVE_FILE]
    if engine == "multi":
        paths += sorted((folder / manifest.ACTIVE_DIR).glob("*.json"))
    found: dict[str, tuple[str, set[str]]] = {}
    for path in paths:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        if doc.get("action") != "deploy":
            continue
        key = str(doc.get("deployment_id"))
        name = " ".join(str((doc.get("strategy") or {}).get("name") or key).split())[:80]
        if doc.get("label"):
            name += f" ({' '.join(str(doc['label']).split())[:40]})"
        coins = doc.get("instruments") if engine == "multi" else None
        records = {f"{key}:{manifest.slot_for(c['instrument_id'])}" for c in coins or []}
        found[key] = (name, records or {key})
    return found


def loaded_records(status: Mapping[str, Any]) -> set[str]:
    """The ids of the status records that say "loaded"; none while the node does not run."""
    if status.get("state") != "running":
        return set()
    if status.get("engine") == "multi":
        records = status.get("deployments") or []
    else:
        records = [status.get("deployment") or {}]
    return {
        str(record.get("id") or record.get("deployment_id"))
        for record in records
        if record.get("state") == "loaded"
    }


def main() -> int:
    status = node_status.read_child_status(node_status.CHILD_STATUS_FILE)
    if not status:
        print("the node has not written its status yet", file=sys.stderr)
        return 1
    folder = Path(os.environ.get("PLATFORM_DEPLOY_DIR") or "/deployments")
    engine = "multi" if status.get("engine") == "multi" else "single"
    loaded = loaded_records(status)
    count = 0
    strategies = wanted(folder, engine)
    for key, (name, records) in sorted(strategies.items()):
        state = "loaded" if records <= loaded else "missing"
        count += state == "loaded"
        print(f"{state} {key} {name}")
    print(f"report wanted={len(strategies)} loaded={count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
