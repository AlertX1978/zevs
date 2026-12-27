"""
Two node services side by side (Patch D62a): the demo node (local paper trading, the node that has
always run) and the mainnet node (real money, a second service started on request).

What lives where
----------------
* Each node has its OWN deployment folder: the demo node's `platform_deployments` volume (as before) and
  the mainnet node's `platform_deployments_mainnet` volume. Manifests, kill requests and `settings.json`
  of one node are therefore invisible to the other, by construction.
* Each node has its OWN trader id, so its Redis keys (status, paper account, cache scope, streams) never
  meet the other's.
* The Settings the platform writes (`settings.json` of the demo node's folder) stay the one source of
  truth. This module derives the small document the mainnet node needs from it
  (`mainnet_settings_document`) and keeps the mainnet folder's copy in step (`sync_mainnet_settings`).
  The copy carries the paper section only because the document needs it (a paper reset therefore rewrites
  the file), but the mainnet node's fingerprint ignores it, and the copy has NO market-data choices, so a
  paper reset or a recorded-candle change on the demo side can never restart the mainnet node.
* Patch D70: the "Real-money trading" switch lives in the MAINNET node's file only (`mainnet_trading`). The
  demo side's `settings.json` never holds it, so nothing on the demo node can change with it. The mirror
  carries the current value across every rewrite (`sync_mainnet_settings`); only `set_mainnet_trading`
  changes it.

Standard library only (plus the shared `runtime_settings` module).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import runtime_settings

DEMO = "demo"
MAINNET = "mainnet"
NODE_IDS = (DEMO, MAINNET)


def mainnet_settings_document(
    main: Mapping[str, Any], environment: str, *, trading: bool = False
) -> dict[str, Any]:
    """
    The settings document of the mainnet node, derived from the platform settings `main`.

    * `mode`: the node's own environment (`mainnet`, or `testnet`), never the global mode;
    * `key_revisions`: copied, so a key replaced in Settings restarts the node that uses it;
    * `forecast`: copied, so the Kronos "every N bars" setting applies to both nodes;
    * `deployment_engine`: always `multi` (the API runs the mainnet node with the multi engine only);
    * `paper`: copied only because the document needs it; a real-money node never reads it;
    * NO `market_data` and NO `record_instruments`: the node builds every second candle it needs and
      streams the deployed coins, whatever the demo side records;
    * `mainnet_trading` (Patch D70): the "Real-money trading" switch, given by the caller (`trading`), never
      taken from `main`.
    """
    if environment not in runtime_settings.REAL_MODES:
        raise ValueError(f"the mainnet node cannot be set to {environment!r}")
    doc: dict[str, Any] = {
        "version": runtime_settings.SETTINGS_VERSION,
        "mode": environment,
        "paper": dict(main["paper"]),
        "key_revisions": dict(main.get("key_revisions") or {}),
        "deployment_engine": "multi",
        "updated_at": str(main.get("updated_at", "")),
        "updated_by": "platform-api",
    }
    if main.get("forecast") is not None:
        doc["forecast"] = main["forecast"]
    if trading:
        doc[runtime_settings.MAINNET_TRADING_KEY] = True
    return runtime_settings.validate_settings(doc)


def mainnet_switch(directory: Path) -> tuple[bool, str | None]:
    """
    The "Real-money trading" switch stored in the mainnet node's `settings.json`: ``(on, error)``. A missing
    file is off without an error; an unreadable or invalid file is off WITH an error text. Never raises.
    """
    try:
        loaded = runtime_settings.read_settings(directory)
    except runtime_settings.SettingsFileError as exc:
        return False, str(exc)
    except OSError as exc:
        return False, f"cannot read the mainnet settings: {exc.strerror or 'error'}"
    return (runtime_settings.mainnet_switch_on(loaded[0]) if loaded else False), None


def _comparable(doc: Mapping[str, Any]) -> str:
    return json.dumps({k: v for k, v in doc.items() if k != "updated_at"}, sort_keys=True)


def sync_mainnet_settings(
    directory: Path, main: Mapping[str, Any] | None, environment: str
) -> bool:
    """
    Make the mainnet folder's `settings.json` match `main`. Returns True when the file was written.
    Nothing is written when the content (the time stamp aside) is already right, so the file only
    changes when a setting the mainnet node cares about changed. `main` None (no platform settings
    yet) writes nothing.
    """
    if main is None:
        return False
    try:
        current = runtime_settings.read_settings(directory)
    except runtime_settings.SettingsFileError:
        current = None
    # Patch D70: the switch is not derived from `main`: the value in the mainnet file is carried over
    wanted = mainnet_settings_document(
        main,
        environment,
        trading=runtime_settings.mainnet_switch_on(current[0]) if current else False,
    )
    if current is not None and _comparable(current[0]) == _comparable(wanted):
        return False
    directory.mkdir(parents=True, exist_ok=True)
    runtime_settings.write_settings(directory, wanted)
    return True


def write_mainnet_switch(
    directory: Path, main: Mapping[str, Any] | None, environment: str, enabled: bool
) -> tuple[bool, bool]:
    """
    Set the switch in the mainnet node's `settings.json` (atomic: the same `write_settings` as every other
    change). Returns ``(previous, written)``. `main` None (no platform settings yet) uses the defaults for
    the parts the mainnet node does not read anyway. Nothing is written when the value is already right.
    """
    previous, _error = mainnet_switch(directory)
    if previous == enabled:
        return previous, False  # already right (a missing or unusable file is "off")
    base = main if main is not None else runtime_settings.default_settings("not-initialised", "")
    directory.mkdir(parents=True, exist_ok=True)
    wanted = mainnet_settings_document(base, environment, trading=enabled)
    runtime_settings.write_settings(directory, wanted)
    return previous, True
