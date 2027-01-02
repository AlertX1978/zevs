"""
Deployment of a compiled strategy to the trading node.

The API has no Docker socket and no exchange keys. A deployment is a manifest published
atomically into the `platform_deployments` volume (read-only for the node); the node's supervisor
notices the change and gracefully restarts the node process, which verifies the module's SHA-256
and loads it. The API learns what the node can do (which environments have API keys, whether the
mainnet confirmation is set) from the read-only status the node publishes to Redis.

Hard gates (all enforced here, the first two again by the node):
* only deterministic compiles whose hash matches the stored/requested one;
* order-placing strategies need explicit risk limits and keys for the target environment;
* mainnet needs the real-money gate open on the mainnet node (Patch D70: the "Real-money trading" switch in
  Settings, or the legacy `BYBIT_MAINNET_CONFIRM` line in `.env`; the API reads only what the node's status
  says, `runtime_settings.status_gate_open`), keys for the environment, and the per-order and per-position
  size limits. Patch D63: no typed phrase and no acknowledgement; `confirm_phrase` is still accepted in a
  request and ignored (an older page sends it).

Patch 3.0 adds the `multi` engine (`DEPLOYMENT_ENGINE=multi`, default `single` = the behaviour above):
several deployments are active at once, one manifest file each (`active/<id>.json`); the node's
Controller adds and removes the strategies WITHOUT restarting the node. A coin (instrument) can be
used by one deployment only, dry runs included. Stop / flatten / resume work per deployment id.
Patch D25: `DEPLOYMENT_ENGINE` is only the default; the engine saved in the platform settings wins and is
read on every use (`DeploymentService.engine`), see `settings_service.SettingsService.set_engine`.

Patch 3.3 (multi engine only): `kill` is the emergency stop of ONE deployment (no new orders, open
orders cancelled, positions closed with reduce-only market orders, strategy removed), allowed on mainnet
without arming or phrase because it only reduces risk. The API writes a request file (`kill/<id>.json`,
the node's volume is read-only) and reads the node's report from its status.

Patch 3.1 (multi engine only): one deployment can run its strategy on N instruments (`instrument_ids`,
at most 20 instances in total across the active deployments): the node runs one independent strategy
instance per coin. The request is validated all-or-nothing (every coin must be in the instrument
registry, free, and compatible with the account mode and the product); a single conflicting coin refuses
the whole request (`409 instrument_in_use`, listing every conflicting coin and its holder). Stop,
flatten and resume act on the whole deployment. A request with several coins on the single engine is
refused (`409 multi_instrument_needs_multi_engine`).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import manifest as manifest_lib
from . import runtime_settings, supplementary
from .backtests import BacktestError, check_inputs_shape, validate_market
from .compiler import compile_graph, kronos
from .compiler.codegen import COMPILER_VERSION
from .compiler.registry import (
    SECOND_INTERVALS,
    bar_type_for,
    interval_seconds,
    is_second_interval,
)
from .compiler.variables import check_input_combination, check_input_values
from .db import Database, new_id
from .instruments_sync import market_max_qty

NODE_STATUS_MAX_AGE_SECS = 30
KEY_VARS = {
    "demo": "BYBIT_DEMO_API_KEY / BYBIT_DEMO_API_SECRET",
    "testnet": "BYBIT_TESTNET_API_KEY / BYBIT_TESTNET_API_SECRET",
    "mainnet": "BYBIT_API_KEY / BYBIT_API_SECRET",
}
# Paper trading simulates a USDT account: USDC-margined contracts (PERP symbols) would have no balance.
PAPER_QUOTE_SUFFIX = "USDT"


class RiskLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_order_notional: float | None = Field(default=None, gt=0, le=1e9)
    max_position_qty: float | None = Field(default=None, gt=0, le=1e9)
    max_order_submit_rate: str = Field(
        default="10/00:00:01", pattern=r"^\d{1,6}/\d{2}:\d{2}:\d{2}$"
    )

    @field_validator("max_order_submit_rate")
    @classmethod
    def _rate_allows_chunked_exits(cls, value: str) -> str:
        try:
            per_second = manifest_lib.submit_rate_per_second(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        if per_second < manifest_lib.MIN_SUBMIT_RATE_PER_SECOND:
            raise ValueError(
                f"max_order_submit_rate must allow at least {manifest_lib.MIN_SUBMIT_RATE_PER_SECOND:g}"
                " orders per second: exits are submitted in chunks of up to 5 reduce-only orders"
            )
        return value


class CoinRisk(BaseModel):
    """
    Patch 3.1: the limits that depend on the coin. A position cap is a quantity in the coin's own units
    (0.02 suits BTC, 1000 suits DOGE), so a multi-coin deployment gives one per coin.
    """

    model_config = ConfigDict(extra="forbid")
    max_position_qty: float = Field(gt=0, le=1e9)


class DeployRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_id: str
    version: int | None = Field(default=None, ge=1)
    code_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Optional: the deployment always follows the ACTIVE MODE (Settings). When given it must equal it.
    environment: Literal["demo", "testnet", "mainnet"] | None = None
    instrument_id: str | None = None
    # Patch 3.1 (multi engine): run the strategy on several coins, one independent instance each. Order is
    # kept; `instrument_id`, when also given, must be one of them. At most one deployment per coin.
    instrument_ids: list[str] | None = Field(
        default=None, min_length=1, max_length=manifest_lib.MAX_ACTIVE_DEPLOYMENTS
    )
    risk: RiskLimits = Field(default_factory=RiskLimits)
    # Patch 3.1: `max_position_qty` per coin (coin -> {max_position_qty}); required for every coin of an
    # order-placing multi-coin deployment (dry runs included). `risk.max_position_qty` is then the first
    # coin's.
    risk_by_instrument: dict[str, CoinRisk] | None = None
    dry_run: bool = False
    validate_only: bool = False
    flatten_only: bool = False
    # Patch D4: multiplies "% of equity" sizing on testnet/mainnet (default 1x = unchanged). The
    # platform never changes the exchange's own leverage. Demo (paper) uses the Settings leverage.
    sizing_leverage: float = Field(
        default=1.0, ge=1.0, le=manifest_lib.MAX_SIZING_LEVERAGE, strict=True
    )
    # Patch 2.1: values of the strategy's input parameters (name -> number); omitted ones use the
    # defaults of their Variable blocks. Checked against the strategy's declared inputs.
    inputs: dict[str, Any] = Field(default_factory=dict)
    # Patch 3.2: the user's name for this deployment (several deployments of one strategy are told apart
    # by it). Omitted/empty: generated from the strategy, version, coins and non-default inputs.
    label: str | None = Field(default=None, max_length=manifest_lib.MAX_LABEL * 2)
    # Patch D63: accepted and IGNORED (an older page still sends it); no typed phrase is needed
    confirm_phrase: str | None = Field(default=None, max_length=100)

    @field_validator("inputs")
    @classmethod
    def _inputs_shape(cls, value: dict[str, Any]) -> dict[str, Any]:
        return check_inputs_shape(value)

    @field_validator("label")
    @classmethod
    def _label_shape(cls, value: str | None) -> str | None:
        try:
            return manifest_lib.clean_label(value)
        except manifest_lib.ManifestError as exc:
            raise ValueError(str(exc)) from None


class StopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=200)
    # Patch 3.0 (multi engine): stop EVERY active deployment (the old endpoint without an id is
    # ambiguous when several are active)
    all: bool = False
    # Re-deploy the active strategy in flatten-only mode (closes open positions, enters nothing)
    # instead of stopping. Patch D63: no phrase on mainnet either (`confirm_phrase` is accepted, ignored).
    flatten: bool = False
    confirm_phrase: str | None = Field(default=None, max_length=100)
    # Patch D62a: the node the request without an id acts on. Omitted = the demo node (what the old
    # endpoint always meant). The by-id routes find the node from the deployment itself.
    node: Literal["demo", "mainnet"] | None = None


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Patch D63: accepted and ignored
    confirm_phrase: str | None = Field(default=None, max_length=100)


class KillRequest(BaseModel):
    """
    Patch 3.3: the kill switch needs nothing but the deployment id (no phrase, no arming: it only
    reduces risk). `reason` is free text for the audit log.
    """

    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=200)


def _older_compile_message(stored: int | None) -> str:
    """
    Patch D83: the refusal of a version whose stored code is not what the compiler in use makes.
    """
    if stored == COMPILER_VERSION:
        return (
            f"The stored code of this version is not what the lab's compiler ({COMPILER_VERSION}) "
            "makes now. Compile the version again, then deploy."
        )
    if stored is None or stored < COMPILER_VERSION:
        who = "an older compiler" + ("" if stored is None else f" ({stored})")
    else:
        who = f"a different compiler ({stored})"
    return (
        f"This version was stored by {who}; the lab now uses compiler {COMPILER_VERSION}. "
        "Compile the version again, then deploy."
    )


log = logging.getLogger("platform")

NOT_WRITTEN = (  # Stop all
    "Zevs could not write to its disk, so it could not stop everything. What was not stopped goes on "
    "and can open new positions. To end it now, stop Zevs in Docker Desktop first, then close the "
    "positions on Bybit. Then free some space."
)
STOP_NOT_WRITTEN = (
    "Zevs could not write to its disk, so nothing was changed. The strategy and its stop loss go on, "
    "and it can open a new position. To end it now, stop Zevs in Docker Desktop first, then close the "
    "position on Bybit. Then free some space."
)
FLATTEN_NOT_WRITTEN = (
    "Zevs could not write to its disk, so nothing was changed. The strategy and its stop loss go on. "
    "To close now, press Stop, then close the position on Bybit. Then free some space."
)
STOPPED_NOT_RECORDED = "It is stopped. The list shows it as active until there is free disk space."
NOT_STARTED = "it could not be written to the trading node"


# what a Stop says when a left-over `active.json` cannot be read
OLD_FILE_SET_ASIDE = (
    "Zevs could not read the old strategy file active.json. It put it aside (active.json.set_aside), "
    "so the node cannot start anything from it."
)
OLD_FILE_UNREADABLE = (
    "Zevs could not read the old strategy file active.json, so it does not know what is in it. If "
    "this strategy, or one that it replaced, is in that file, the node may start it again. Check the "
    "open positions and orders on Bybit."
)


class DeployError(Exception):
    """
    A refused deployment (maps to an HTTP error with a machine-readable code).
    """

    def __init__(
        self, status: int, code: str, message: str, extra: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}

    def to_json(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.extra}


def _not_written(exc: BaseException, message: str = NOT_WRITTEN) -> DeployError:
    """An order (Stop, Flatten, Kill) that could not be written: nothing changed."""
    log.error("the order could not be written: %s", exc)
    return DeployError(503, "disk_write_failed", message)


def _not_started(exc: BaseException, goes_on: bool) -> DeployError:
    """A Deploy or Resume that a full disk stopped: nothing new runs."""
    log.error("a deployment could not be written: %s", exc)
    text = (
        "Zevs could not write to its disk, so it did not start the strategy. "
        "Free some space, then try again."
    )
    if goes_on:
        text += " The strategy that was running goes on."
    return DeployError(503, "disk_write_failed", text)


def _fmt_duration(seconds: int) -> str:
    """
    `150` -> `2.5 minutes`, `45` -> `45 seconds`.
    """
    if seconds < 90:
        return f"{seconds} seconds"
    minutes = seconds / 60
    return f"{minutes:.1f} minutes".replace(".0 ", " ")


def node_status_age(status: dict[str, Any] | None, now: float | None = None) -> float | None:
    """
    Seconds since the node last published its status (None if never).
    """
    if not status or "ts" not in status:
        return None
    return (time.time() if now is None else now) - float(status["ts"])


LABEL_SEP = " · "
LABEL_MAX_COINS = 3
LABEL_MAX_INPUTS = 4


def _short_coin(instrument_id: str) -> str:
    return instrument_id.split("-", 1)[0].split(".", 1)[0]


def default_label(
    name: str,
    version: int | None,
    instruments: list[str],
    inputs: dict[str, Any] | None,
    specs: list[dict[str, Any]] | None = None,
) -> str:
    """
    Patch 3.2: "<strategy> v<version> . <coins> . <short inputs>": what tells two deployments of the same
    strategy apart. Inputs are listed when they differ from the strategy's declared defaults (all of
    them when the defaults are unknown); no inputs, nothing to list.
    """
    parts = [f"{name} v{version}" if version else name]
    coins = [_short_coin(i) for i in instruments]
    if coins:
        shown = ", ".join(coins[:LABEL_MAX_COINS])
        parts.append(
            shown + (f" +{len(coins) - LABEL_MAX_COINS}" if len(coins) > LABEL_MAX_COINS else "")
        )
    if inputs:
        defaults = {s.get("name"): s.get("default") for s in (specs or []) if isinstance(s, dict)}
        changed = [
            (k, v)
            for k, v in sorted(inputs.items())
            if k not in defaults or float(defaults[k]) != float(v)
        ]
        if changed:
            text = " ".join(f"{k}={v:g}" for k, v in changed[:LABEL_MAX_INPUTS])
            if len(changed) > LABEL_MAX_INPUTS:
                text += f" +{len(changed) - LABEL_MAX_INPUTS}"
            parts.append(text)
        elif specs:
            parts.append("default inputs")
    return LABEL_SEP.join(parts)[: manifest_lib.MAX_LABEL]


class DeploymentService:
    """
    Validate, publish and track deployments; keep the audit log.
    """

    def __init__(
        self,
        db: Database,
        deploy_dir: Path,
        active_mode: Callable[[], str | None] | None = None,
        engine: str = "single",
        *,
        node: str = "demo",
        demo_only: bool = False,
    ) -> None:
        if engine not in manifest_lib.ENGINES:
            raise ValueError(f"unknown deployment engine {engine!r}")
        self.db = db
        self.dir = deploy_dir
        # Patch D62a: which node this service belongs to ("demo" or "mainnet"). Every query below is
        # limited to that node's rows, so two services over one database never see each other's
        # deployments. `demo_only` (the API knows a second node service): the demo node is paper only,
        # whatever the old global mode says.
        self.node = node
        self.demo_only = demo_only and node == "demo"
        # Patch 3.0: "single" (one active.json, node restarts) or "multi" (one file per deployment).
        # Patch D25: `engine` below is the DEFAULT (DEPLOYMENT_ENGINE of the environment); the engine
        # in force is read per use from the platform settings through `engine_resolver`.
        self.default_engine = engine
        self.engine_resolver: Callable[[], str] | None = None
        self.migration_note: str | None = None
        self._kill_lock = threading.RLock()
        # stops done on the node whose row could not be written yet: id -> reason
        self._unrecorded: dict[str, str | None] = {}
        # The active mode from the platform settings (None: legacy, the request names the
        # environment itself and the node takes its mode from .env).
        self.active_mode = active_mode
        # The paper account leverage from the platform settings (None: unknown / legacy)
        self.paper_leverage: Callable[[], int | None] | None = None
        # Patch 1.1b: the second-candle intervals recorded for an instrument (Settings -> Market
        # data); None: unknown / legacy, every interval counts as recorded
        self.second_intervals: Callable[[str], tuple[str, ...]] | None = None
        # Patch D73 round 2: the `recording` section SAVED on the Settings screen (None: not wired, which is
        # the case for the mainnet node: it never reads the stored section). A saved "off" is what the node
        # will use at its next start, and a deployment may be what restarts it, so the check looks at it too.
        self.recording_saved: Callable[[], dict[str, Any] | None] | None = None
        deploy_dir.mkdir(parents=True, exist_ok=True)
        self.engine_housekeeping()

    @property
    def engine(self) -> str:
        """
        The deployment engine in force NOW. Patch D25: read on every use (never cached) from the
        platform settings, so a switch in Settings takes effect without restarting the API and a
        stale copy can never disagree with `settings.json`. Any problem reading it falls back to the
        environment default (which is also the answer when no resolver is wired, e.g. in tests).
        """
        if self.engine_resolver is not None:
            try:
                value = self.engine_resolver()
            except Exception:
                return self.default_engine
            if value in manifest_lib.ENGINES:
                return value
        return self.default_engine

    @engine.setter
    def engine(self, value: str) -> None:
        if value not in manifest_lib.ENGINES:
            raise ValueError(f"unknown deployment engine {value!r}")
        self.default_engine = value

    def engine_housekeeping(self) -> None:
        """
        Start-up work for the engine in force: with the multi engine migrate a leftover `active.json`
        into `active/`; with the single engine report manifests the multi engine left behind. Called at
        construction and again once the settings resolver is wired (the engine may come from there).
        """
        self._finish_publish()
        note = manifest_lib.migrate_legacy(self.dir) if self.engine == "multi" else None
        self._finish_rows()
        self._remove_ended_files()
        if self.engine != "multi" and manifest_lib.list_deployment_files(self.dir):
            # rolled back from the multi engine with manifests left behind: the single node ignores them
            note = (
                f"{len(manifest_lib.list_deployment_files(self.dir))} manifest file(s) of the multi "
                "engine remain in active/ and are ignored by the single engine; stop those deployments "
                "(or delete the files) before running it"
            )
        if note:
            self.migration_note = note

    def _platform_mode(self) -> str | None:
        """
        The active platform mode, None when there are no platform settings (legacy).
        """
        return self.active_mode() if self.active_mode else None

    def resolve_environment(self, req: DeployRequest, status: dict[str, Any] | None = None) -> str:
        """
        The environment a deployment targets: always the active mode.

        Legacy modes: without platform settings, or when the node reports that it takes its mode
        from `.env` (`mode_source == "env"`, `PLATFORM_MODE_FROM_ENV=true`), the target is the
        environment the node actually RUNS (a request for another one is refused), never the
        unrelated value in settings.json.
        """
        if self.demo_only:
            if req.environment not in (None, "demo"):
                raise DeployError(
                    409,
                    "environment_mismatch",
                    f"the paper node runs Demo only: a {req.environment.upper()} deployment goes to "
                    "the mainnet node (and needs it started). Nothing was deployed.",
                    {"active_mode": "demo", "node": "demo"},
                )
            age = node_status_age(status)
            if (
                status
                and age is not None
                and age <= NODE_STATUS_MAX_AGE_SECS
                and (
                    status.get("mode_source") == "env"
                    or str(status.get("environment") or "demo") != "demo"
                )
            ):
                # an unpinned paper node that still runs a real environment: it would refuse a demo manifest
                raise DeployError(
                    409,
                    "environment_mismatch",
                    f"the demo node reports it runs {str(status.get('environment')).upper()}"
                    + (" in legacy .env mode" if status.get("mode_source") == "env" else "")
                    + " (an old setting). Recreate the demo node so that it is paper only, then "
                    "deploy again. Nothing was deployed.",
                    {"active_mode": status.get("environment"), "node": "demo"},
                )
            return "demo"
        age = node_status_age(status)
        legacy_env = (
            (status or {}).get("environment")
            if status
            and age is not None
            and age <= NODE_STATUS_MAX_AGE_SECS
            and status.get("mode_source") == "env"
            else None
        )
        mode = self._platform_mode()
        if legacy_env or mode is None:
            if legacy_env:
                if req.environment is not None and req.environment != legacy_env:
                    raise DeployError(
                        409,
                        "environment_mismatch",
                        f"the node runs in legacy .env mode on {legacy_env.upper()} "
                        f"(BYBIT_ENVIRONMENT / PLATFORM_MODE_FROM_ENV): deployments go there "
                        f"(requested {req.environment.upper()}).",
                        {"active_mode": legacy_env, "legacy": True},
                    )
                return legacy_env
            if req.environment is None:
                raise DeployError(422, "validation_error", "environment is required")
            return req.environment
        if req.environment is not None and req.environment != mode:
            raise DeployError(
                409,
                "environment_mismatch",
                f"the active mode is {mode.upper()}: deployments follow it. Change the mode in "
                f"Settings first (requested {req.environment.upper()}).",
                {"active_mode": mode},
            )
        return mode

    # ---- audit -----------------------------------------------------------------------------
    def record(self, action: str, detail: dict[str, Any]) -> None:
        """
        Append an audit entry (SQLite + audit.jsonl). Callers must never pass secret material.
        """
        self._audit(action, detail)

    def _audit(self, action: str, detail: dict[str, Any], *, order: bool = False) -> None:
        """`order`: the line of a Stop, Flatten or Kill, which never fails because of it."""
        save = self.db.audit_if_possible if order else self.db.audit
        save("platform-api", action, detail)
        line = json.dumps({"ts": time.time(), "action": action, **detail}, default=str)
        try:
            with (self.dir / "audit.jsonl").open("a") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    # ---- queries ---------------------------------------------------------------------------
    @staticmethod
    def _row_entries(row: dict[str, Any]) -> list[dict[str, Any]]:
        """
        The coins of a deployment row as `{instrument_id[, max_position_qty]}`: `instruments_json`
        (Patch 3.1; a plain list of ids in its first form, objects since the per-coin position cap),
        else just its instrument.
        """
        try:
            listed = json.loads(row["instruments_json"]) if row.get("instruments_json") else None
        except ValueError:
            listed = None
        if isinstance(listed, list) and listed:
            out = [
                {"instrument_id": i} if isinstance(i, str) else i
                for i in listed
                if isinstance(i, str)
                or (isinstance(i, dict) and isinstance(i.get("instrument_id"), str))
            ]
            if len(out) == len(listed):
                return out
        return [{"instrument_id": row["instrument_id"]}]

    @classmethod
    def _row_instruments(cls, row: dict[str, Any]) -> list[str]:
        return [e["instrument_id"] for e in cls._row_entries(row)]

    @classmethod
    def _row_caps(cls, row: dict[str, Any]) -> dict[str, dict[str, float]]:
        return {
            e["instrument_id"]: {"max_position_qty": e["max_position_qty"]}
            for e in cls._row_entries(row)
            if e.get("max_position_qty") is not None
        }

    def _row_feeds(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        """
        Patch D45c: the other coins of the strategy version a deployment runs (from its stored compile).
        """
        try:
            version = self.db.get_version(row["strategy_id"], row["strategy_version"])
            return supplementary.feed_summary(
                json.loads(version["info_json"] or "{}") if version else {}
            )
        except (ValueError, TypeError, KeyError):
            return []

    def _fallback_label(self, row: dict[str, Any], instruments: list[str]) -> str:
        """
        The label of a row stored before Patch 3.2, built from what the row and its version hold.
        """
        specs: list[dict[str, Any]] = []
        try:
            version = self.db.get_version(row["strategy_id"], row["strategy_version"])
            specs = json.loads(version["info_json"] or "{}").get("inputs", []) if version else []
        except (ValueError, TypeError, KeyError):
            specs = []
        inputs = json.loads(row["inputs_json"]) if row.get("inputs_json") else {}
        return default_label(
            row["strategy_name"], row["strategy_version"], instruments, inputs, specs
        )

    def _public(self, row: dict[str, Any]) -> dict[str, Any]:
        instruments = self._row_instruments(row)
        return {
            "id": row["id"],
            "strategy_id": row["strategy_id"],
            "strategy_version": row["strategy_version"],
            "strategy_name": row["strategy_name"],
            "code_sha256": row["code_sha256"],
            "environment": row["environment"],
            # Patch D62a: the node it runs on ("demo" or "mainnet"; every row before the patch is "demo")
            "node": row.get("node") or "demo",
            "instrument_id": row["instrument_id"],
            "risk": json.loads(row["risk_json"]),
            "dry_run": bool(row["dry_run"]),
            "flatten_only": bool(row.get("flatten_only")),
            "sizing_leverage": float(row.get("sizing_leverage") or 1.0),
            "inputs": json.loads(row["inputs_json"]) if row.get("inputs_json") else {},
            # Patch 3.2: the user's (or generated) label; rows from before it get one on the fly
            "label": row.get("label") or self._fallback_label(row, instruments),
            "places_orders": bool(row["places_orders"]),
            # Patch 3.1: every coin of the deployment (an old row has just its instrument_id) and one
            # entry per instance with the strategy id it runs under
            "instruments": instruments,
            "instrument_count": len(instruments),
            # Patch D45c: the other coins the strategy version reads (Market bars blocks); [] without them
            "feeds": self._row_feeds(row),
            # Patch 3.1: the position cap of each coin (units of that coin); empty for old rows
            "risk_by_instrument": self._row_caps(row),
            "instances": [
                {
                    "instrument_id": i,
                    "slot": manifest_lib.slot_for(i),
                    "nautilus_strategy_id": manifest_lib.strategy_id_for_slot(
                        manifest_lib.slot_for(i)
                    ),
                }
                for i in instruments
            ],
            # Patch 3.0: the deployment's slot (derived from its instrument) and the Nautilus
            # strategy id the multi engine runs it under
            "slot": manifest_lib.slot_for(row["instrument_id"]),
            "nautilus_strategy_id": manifest_lib.strategy_id_for_slot(
                manifest_lib.slot_for(row["instrument_id"])
            ),
            "state": row["state"],
            "created_at": row["created_at"],
            "stopped_at": row["stopped_at"],
            "stop_reason": row["stop_reason"],
        }

    def active(self) -> list[dict[str, Any]]:
        """
        Every active deployment, newest first (the single engine has at most one).
        """
        rows = self.db.all(
            "SELECT * FROM deployments WHERE state='active' AND node=? ORDER BY created_at DESC",
            (self.node,),
        )
        return [self._public(r) for r in rows]

    def current(self) -> dict[str, Any] | None:
        """
        Compatibility shim of the single-deployment API: the newest active deployment. Code that
        must consider ALL active deployments (the multi engine) uses `active()`.
        """
        row = self.db.one(
            "SELECT * FROM deployments WHERE state='active' AND node=? "
            "ORDER BY created_at DESC LIMIT 1",
            (self.node,),
        )
        return self._public(row) if row else None

    def holder_of(self, instrument_id: str, ignore: str | None = None) -> dict[str, Any] | None:
        """
        The active deployment that uses this instrument (a coin has one deployment, dry runs
        included), ignoring the deployment `ignore` (the one being replaced).
        """
        for row in self.active():
            if instrument_id in row["instruments"] and row["id"] != ignore:
                return row
        return None

    def remembered_limits(self, strategy_id: str, instruments: list[str]) -> dict[str, Any]:
        """
        Patch D63: the size limits the owner used the last time this strategy traded the first of
        `instruments` on this node, so the deploy form can fill them in (and show where they come from).
        Read from the stored deployments of THIS node, newest first: no separate store. Only
        order-placing rows count (a row without orders has no limits worth remembering). `caps` holds the
        position cap of each requested coin from the newest row of the strategy that had one for it.
        Nothing is applied by the API: the web puts the values into the form, where they can be changed.
        """
        if not instruments:
            return {"found": False}
        rows = self.db.all(
            "SELECT * FROM deployments WHERE strategy_id=? AND node=? AND places_orders=1 "
            "ORDER BY created_at DESC",
            (strategy_id, self.node),
        )

        def cap_of(row: dict[str, Any], coin: str) -> float | None:
            own = self._row_caps(row).get(coin)
            if own is not None:
                return float(own["max_position_qty"])
            if self._row_instruments(row) == [coin]:
                value = json.loads(row["risk_json"]).get("max_position_qty")
                return float(value) if value is not None else None
            return None

        head = next((r for r in rows if instruments[0] in self._row_instruments(r)), None)
        if head is None:
            return {"found": False}
        caps: dict[str, float] = {}
        for coin in instruments:
            for row in rows:
                if coin in self._row_instruments(row):
                    found = cap_of(row, coin)
                    if found is not None:
                        caps[coin] = found
                        break
        risk = json.loads(head["risk_json"])
        return {
            "found": True,
            "deployment_id": head["id"],
            "created_at": _iso(head["created_at"]),
            "strategy_version": head["strategy_version"],
            "environment": head["environment"],
            "risk": {
                "max_order_notional": risk.get("max_order_notional"),
                "max_position_qty": risk.get("max_position_qty"),
                "max_order_submit_rate": risk.get("max_order_submit_rate"),
            },
            "sizing_leverage": float(head.get("sizing_leverage") or 1.0),
            "caps": caps,
        }

    def strategy_is_deployed(self, strategy_id: str) -> bool:
        """
        Whether the ACTIVE deployment runs a version of this strategy.
        """
        row = self.db.one(
            "SELECT 1 AS x FROM deployments WHERE state='active' AND strategy_id=? LIMIT 1",
            (strategy_id,),
        )
        return row is not None

    def get(self, deployment_id: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM deployments WHERE id=?", (deployment_id,))
        return self._public(row) if row else None

    def history(self, limit: int = 20, *, all_nodes: bool = False) -> list[dict[str, Any]]:
        """
        The newest deployments of THIS node (Patch D62a); `all_nodes` lists every node's, newest first.
        """
        if all_nodes:
            rows = self.db.all(
                "SELECT * FROM deployments ORDER BY created_at DESC LIMIT ?", (limit,)
            )
        else:
            rows = self.db.all(
                "SELECT * FROM deployments WHERE node=? ORDER BY created_at DESC LIMIT ?",
                (self.node, limit),
            )
        return [self._public(r) for r in rows]

    # ---- deploy ----------------------------------------------------------------------------
    def prepare(
        self,
        req: DeployRequest,
        node_status: dict[str, Any] | None,
        *,
        now: float | None = None,
        reuse_stored: bool = False,
        state_id: str | None = None,
        replaces: str | None = None,
    ) -> dict[str, Any]:
        """
        Run every check and build the manifest (without writing it). Raises `DeployError`.

        `reuse_stored` (flatten / resume of the ACTIVE deployment) publishes the stored module of
        the version instead of recompiling it, so a later compiler upgrade can never make an
        emergency flatten fail with `hash_mismatch`; the stored code is still hash-verified.
        A new request with `flatten_only` takes the stored module in the same way: it only closes.
        """
        req = req.model_copy(update={"environment": self.resolve_environment(req, node_status)})
        requested = self._requested_instruments(req)
        if len(requested) > 1 and self.engine != "multi":
            raise DeployError(
                409,
                "multi_instrument_needs_multi_engine",
                f"{len(requested)} coins were requested, but the {self.engine!r} deployment engine runs "
                "one coin per deployment. Set DEPLOYMENT_ENGINE=multi on the node and the API "
                "(testnet checklist first), or deploy one coin.",
                {"engine": self.engine, "instrument_ids": requested},
            )
        strategy = self.db.get_strategy(req.strategy_id)
        if strategy is None:
            raise DeployError(404, "strategy_not_found", "strategy not found")
        version = req.version or strategy["current_version"]
        row = self.db.get_version(req.strategy_id, version)
        if row is None:
            raise DeployError(404, "version_not_found", f"version {version} not found")
        # an exit must always work, whatever the stored strategy holds: flattening is never refused for it
        refused = None if req.flatten_only else kronos.refused_model(json.loads(row["graph_json"]))
        if refused:
            raise DeployError(422, kronos.MODEL_REFUSED_CODE, refused)
        if reuse_stored or req.flatten_only:
            code = row["code"] or ""
            digest = hashlib.sha256(code.encode()).hexdigest()
            if not row["compile_ok"] or not code or digest != row["code_sha256"]:
                raise DeployError(
                    409,
                    "hash_mismatch",
                    "the stored module of this version is missing or corrupt",
                )
            result: Any = SimpleNamespace(
                ok=True,
                issues=[],
                code=code,
                code_sha256=digest,
                graph_sha256=row["graph_sha256"],
                info=json.loads(row["info_json"] or "{}"),
            )
        else:
            result = compile_graph(json.loads(row["graph_json"]))
        if not result.ok:
            raise DeployError(
                422,
                "compile_failed",
                "the strategy graph does not compile",
                {"errors": [i.to_json() for i in result.issues if i.severity == "error"]},
            )
        assert result.code is not None and result.code_sha256 is not None
        if row["code_sha256"] != result.code_sha256:
            deployed_before = (
                self.db.one(
                    "SELECT 1 AS x FROM deployments WHERE strategy_id=? AND strategy_version=? LIMIT 1",
                    (req.strategy_id, version),
                )
                is not None
            )
            raise DeployError(
                409,
                "hash_mismatch",
                _older_compile_message(row["compiler_version"]),
                {
                    "stored_compiler_version": row["compiler_version"],
                    "compiler_version": COMPILER_VERSION,
                    "deployed_before": deployed_before,
                    # a version that was deployed keeps its stored module: recompile as a new version
                    "remedy": "new_version" if deployed_before else "recompile",
                },
            )
        if req.code_sha256 and req.code_sha256 != result.code_sha256:
            raise DeployError(
                409,
                "hash_mismatch",
                "code_sha256 does not match this version's deterministic compile",
                {"expected": result.code_sha256},
            )

        info = result.info
        instruments = requested or [req.instrument_id or info["instrument_id"]]
        instrument_id = instruments[0]
        self._check_slot_collisions(instruments)
        caps = self._position_caps(req, instruments)
        if instrument_id in caps:
            # the top-level cap (what old readers see) is the first coin's; each instance gets its own
            req = req.model_copy(
                update={
                    "risk": req.risk.model_copy(update={"max_position_qty": caps[instrument_id]})
                }
            )
        problems: list[dict[str, str]] = []
        for coin in instruments:
            try:
                validate_market(coin, info["interval"])
            except BacktestError as exc:
                problems.append(
                    {"code": "bad_market", "instrument_id": coin, "message": str(exc.detail)}
                )
        if len(instruments) > 1 and not reuse_stored and not req.flatten_only:
            problems.extend(self._registry_problems(instruments))
        self._raise_problems(problems, len(instruments))
        # Patch D45c: a flatten / resume publishes what already runs; an exit is never refused for it
        if not reuse_stored and not req.flatten_only:
            self._check_feeds(info, instruments, req.environment, node_status)
        bar_type = bar_type_for(instrument_id, info["interval"])
        places_orders = bool(info["places_orders"])
        orders_enabled = places_orders and not req.dry_run

        missing = [c for c in instruments if c not in caps]
        if places_orders and len(instruments) > 1 and missing:
            raise DeployError(
                422,
                "position_cap_required",
                "an order-placing multi-coin deployment needs max_position_qty for EVERY coin, in "
                "that coin's own units (0.02 suits BTC, 1000 suits DOGE; one number cannot suit "
                f"both). Missing: {', '.join(missing)}",
                {"missing": missing},
            )
        if places_orders and (
            req.risk.max_order_notional is None or req.risk.max_position_qty is None
        ):
            raise DeployError(
                422,
                "risk_limits_required",
                "max_order_notional and max_position_qty are required for strategies that place "
                "orders (also for dry runs)",
            )
        problems = []
        for coin in instruments:
            product = coin.split("-")[-1].split(".")[0]
            if orders_enabled and product != "LINEAR":
                problems.append(
                    {
                        "code": "product_not_supported",
                        "instrument_id": coin,
                        "message": "order-placing deployments are limited to LINEAR instruments "
                        f"(got {product}): sizing, notional maths and backtests are only validated "
                        "for linear contracts",
                    }
                )
            elif (
                orders_enabled
                and self._paper(req.environment, node_status)
                and not coin.split("-")[0].endswith(PAPER_QUOTE_SUFFIX)
            ):
                problems.append(
                    {
                        "code": "paper_currency",
                        "instrument_id": coin,
                        "message": "the Demo (paper) account holds USDT only: choose a USDT-quoted "
                        f"contract (got {coin})",
                    }
                )
        self._raise_problems(problems, len(instruments))
        if req.flatten_only and not orders_enabled:
            raise DeployError(
                422,
                "nothing_to_flatten",
                "flatten_only needs an order-placing strategy with orders enabled",
            )

        # Patch D63: no typed phrase for a mainnet deployment; the node/key gates below (keys, the
        # real-money switch, the size limits above) are what protects it
        self._check_node(req, node_status, orders_enabled, now)
        if not reuse_stored and not req.flatten_only:
            self._check_node_features(info, node_status)
        second_bars = None
        if is_second_interval(info["interval"]):
            # Patch D73 round 2: a flatten never looks at recording (an emergency flatten is never refused); a
            # fresh deploy and a resume of an order-placing or dry-run deployment look at the SAVED value too
            check_saved = not req.flatten_only
            for coin in instruments:  # every coin must record the interval (the first refusal wins)
                checked = self._second_bars(
                    info,
                    coin,
                    node_status,
                    check_recording=not reuse_stored and not req.flatten_only,
                    check_saved=check_saved,
                )
                second_bars = second_bars or checked
        sizing_leverage = self._effective_leverage(
            req, node_status, reuse_stored=reuse_stored or req.flatten_only
        )
        if reuse_stored:
            # flatten / resume publish the stored module with the values it already runs with: never
            # refused by checks of a newer compiler (they are shape-checked by the manifest and checked
            # again by the module itself)
            inputs = dict(req.inputs)
        else:
            inputs, problem = check_input_values(info.get("inputs", []), req.inputs)
            if not problem and not req.flatten_only:
                # today's rules for a new start; the stored module checks its own values again
                problem = check_input_combination(json.loads(row["graph_json"]), inputs)
            if problem:
                raise DeployError(422, "bad_inputs", problem)

        deployment_id = new_id()
        manifest = {
            "version": manifest_lib.MANIFEST_VERSION,
            "action": "deploy",
            "deployment_id": deployment_id,
            # Patch D7: the key of the strategy's persisted state. A new deployment and a flatten
            # start a new state; a resume carries the resumed deployment's state_id over.
            "state_id": state_id or deployment_id,
            "created_at": _utc_now(),
            "requested_by": "platform-api",
            "environment": req.environment,
            "instrument_id": instrument_id,
            "bar_type": bar_type,
            "dry_run": req.dry_run,
            "flatten_only": req.flatten_only,
            "sizing_leverage": sizing_leverage,
            "strategy": {
                "strategy_id": req.strategy_id,
                "name": strategy["name"],
                "version": version,
                "graph_sha256": result.graph_sha256,
                "module_sha256": result.code_sha256,
                "module_source": result.code,
                "origin": "compiled",
                "places_orders": places_orders,
            },
            "risk": {
                "max_order_notional": req.risk.max_order_notional,
                "max_position_qty": req.risk.max_position_qty,
                "max_order_submit_rate": req.risk.max_order_submit_rate,
            },
        }
        # Patch D80: Bybit's largest market order of each coin, when the registry knows it. The node hands it to
        # the strategy (compiler 30 and later); an older node or module ignores it. Absent = not known.
        market_max = {
            coin: found
            for coin in instruments
            if (found := market_max_qty(self.db.instrument_get(coin))) is not None
        }
        if instrument_id in market_max:
            manifest["risk"]["max_market_qty"] = market_max[instrument_id]
        if inputs:
            manifest["inputs"] = inputs
        # Patch 3.2: flatten / resume keep the label the deployment had (their request carries it)
        manifest["label"] = req.label or default_label(
            strategy["name"], version, instruments, inputs, info.get("inputs", [])
        )
        if len(instruments) > 1:
            # Patch 3.1: one strategy instance per coin (the first is also the top-level instrument)
            manifest["instruments"] = [
                {"instrument_id": coin, "bar_type": bar_type_for(coin, info["interval"])}
                for coin in instruments
            ]
            for entry in manifest["instruments"]:
                if entry["instrument_id"] in caps:
                    entry["max_position_qty"] = caps[entry["instrument_id"]]
                if entry["instrument_id"] in market_max:
                    entry["max_market_qty"] = market_max[entry["instrument_id"]]
        if replaces and self.engine == "multi":
            # the node lets a newer manifest take an occupied slot only when it names its holder
            manifest["replaces"] = replaces
        try:
            manifest_lib.validate_manifest(manifest)
        except manifest_lib.ManifestError as exc:
            raise DeployError(422, "manifest_invalid", str(exc)) from None
        return {
            "manifest": manifest,
            "strategy_version": version,
            "places_orders": places_orders,
            "orders_enabled": orders_enabled,
            "info": info,
            "second_bars": second_bars,
        }

    @staticmethod
    def _requested_instruments(req: DeployRequest) -> list[str]:
        """
        The coins named by `instrument_ids` (Patch 3.1), in order; [] when the request names none (the
        strategy's own instrument or `instrument_id` is used).
        """
        ids = list(req.instrument_ids or [])
        if not ids:
            return []
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise DeployError(
                422,
                "duplicate_instrument",
                f"instrument_ids lists {', '.join(duplicates)} more than once: a coin runs once per "
                "deployment",
                {"instrument_ids": ids, "duplicates": duplicates},
            )
        if req.instrument_id and req.instrument_id not in ids:
            raise DeployError(
                422,
                "validation_error",
                "instrument_id must be one of instrument_ids (or leave it out)",
            )
        return ids

    @staticmethod
    def _check_slot_collisions(instruments: list[str]) -> None:
        """
        Two different coins can (rarely) share a 5-character slot, hence a strategy id: refuse that
        with a message naming both, not the misleading "already used".
        """
        seen: dict[str, str] = {}
        for coin in instruments:
            slot = manifest_lib.slot_for(coin)
            other = seen.setdefault(slot, coin)
            if other != coin:
                raise DeployError(
                    409,
                    "slot_collision",
                    f"{other} and {coin} map to the same strategy slot {slot}, so they cannot run in "
                    "the same deployment. Deploy one of them alone, or leave one out.",
                    {"slot": slot, "instrument_ids": [other, coin]},
                )

    @staticmethod
    def _position_caps(req: DeployRequest, instruments: list[str]) -> dict[str, float]:
        """
        Patch 3.1: the per-coin position caps of a multi-coin request (the order-placing case needs one
        for every coin, checked once that is known). A cap for a coin that is not requested is refused.
        """
        given = {k: v.max_position_qty for k, v in (req.risk_by_instrument or {}).items()}
        extra = sorted(set(given) - set(instruments))
        if extra:
            raise DeployError(
                422,
                "validation_error",
                f"risk_by_instrument names coins that are not requested: {', '.join(extra)}",
            )
        return given if len(instruments) > 1 else {}

    def _registry_problems(self, instruments: list[str]) -> list[dict[str, str]]:
        """
        Every coin of a multi-instrument request must be in the instrument registry (Settings -> Market
        data) and still trading; the problems of ALL coins are returned together.
        """
        problems: list[dict[str, str]] = []
        for coin in instruments:
            row = self.db.instrument_get(coin)
            if row is None:
                message = (
                    f"{coin} is not in the instrument registry: sync the registry (Data page) "
                    "or pick a listed coin"
                )
            elif row["delisted"] or row["status"] != "Trading":
                message = f"{coin} is not trading (status {row['status']}"
                message += ", delisted)" if row["delisted"] else ")"
            else:
                continue
            problems.append(
                {"code": "instrument_not_in_registry", "instrument_id": coin, "message": message}
            )
        return problems

    def _check_feeds(
        self,
        info: dict[str, Any],
        instruments: list[str],
        environment: str | None = None,
        node_status: dict[str, Any] | None = None,
    ) -> None:
        """
        Patch D45c: a strategy with Market bars blocks. Every other coin must be a known, tradable
        instrument of the same product type as the traded coin (the synced registry), and no TRADED coin may
        be one of them (a coin the strategy reads cannot also be the coin of one of its instances). Several
        strategies may read one coin, and a strategy may read a coin another deployment trades: only traded
        coins are exclusive. Nothing has been written when this raises.
        """
        unnamed = supplementary.feeds_without_instrument(info)
        if unnamed:
            raise DeployError(
                422,
                "feed_instrument_unavailable",
                "this strategy has a Market bars block without an instrument ("
                + ", ".join(unnamed)
                + "): pick a coin for it in the Builder and save a new version. Nothing was deployed.",
                {"problems": [{"code": "feed_instrument_missing", "node_id": n} for n in unnamed]},
            )
        pairs = supplementary.feed_pairs(info)
        feeds = [summary for summary, _ in pairs]
        if not feeds:
            return
        others = [f["instrument_id"] for f in feeds]
        clash = [c for c in instruments if c in others]
        if clash:
            raise DeployError(
                422,
                "feed_coin_is_traded",
                f"{', '.join(clash)} is one of this strategy's other coins (a Market bars block reads it), "
                "so it cannot also be a coin this deployment trades: pick another coin to trade, or change "
                "the strategy's Market bars blocks. Nothing was deployed.",
                {"instrument_ids": clash, "feed_instrument_ids": others},
            )
        if environment is not None and not (
            environment == "mainnet" or self._paper(environment, node_status)
        ):
            # the node prepares the other coins' history from Bybit's MAINNET market data: it can only do
            # that for Demo (paper) and Mainnet (feed_warmup.begin refuses any other environment)
            raise DeployError(
                422,
                "feeds_need_market_data",
                "only Demo (paper) and Mainnet can run a strategy with other coins (Market bars blocks): the "
                "node prepares their history from Bybit's mainnet market data, which Testnet's prices are "
                f"not (the active mode is {environment.upper()}). Switch the mode in Settings, or deploy a "
                "strategy without Market bars blocks. Nothing was deployed.",
                {"environment": environment},
            )
        too_long = [
            {
                "node_id": f.get("node_id"),
                "instrument_id": f["instrument_id"],
                "base_interval": feed.get("base_interval"),
                "history_bars": int(feed.get("history_bars") or 0)
                + supplementary.FEED_HISTORY_MARGIN,
                "limit": supplementary.MAX_FEED_HISTORY_BARS,
            }
            for f, feed in pairs
            if int(feed.get("history_bars") or 0) + supplementary.FEED_HISTORY_MARGIN
            > supplementary.MAX_FEED_HISTORY_BARS
        ]
        if too_long:
            raise DeployError(
                422,
                "feed_history_too_long",
                "the live node prepares at most "
                f"{supplementary.MAX_FEED_HISTORY_BARS:,} bars of history per other coin before a start, and "
                + "; ".join(
                    f"{c['instrument_id']} needs {c['history_bars']:,} {c['base_interval']} bars"
                    for c in too_long
                )
                + ": this strategy can be backtested but not deployed. Use shorter lookbacks or longer "
                "timeframes on that Market bars block. Nothing was deployed.",
                {"coins": too_long, "limit": supplementary.MAX_FEED_HISTORY_BARS},
            )
        problems = self._registry_problems(others)
        products = {c.split("-")[-1].split(".")[0] for c in instruments}
        for coin in others:
            product = coin.split("-")[-1].split(".")[0]
            if products != {product}:
                problems.append(
                    {
                        "code": "feed_product_mismatch",
                        "instrument_id": coin,
                        "message": f"{coin} must be the same product type ({', '.join(sorted(products))}) "
                        "as the traded coin",
                    }
                )
        if problems:
            raise DeployError(
                422,
                "feed_instrument_unavailable",
                "this strategy reads other coins that cannot be used: "
                + "; ".join(p["message"] for p in problems)
                + ". Nothing was deployed.",
                {"problems": problems},
            )

    @staticmethod
    def _raise_problems(problems: list[dict[str, str]], count: int) -> None:
        """
        Refuse the request when any coin has a problem. A single-coin request keeps its original code
        and message; a multi-coin one lists every offending coin (nothing is deployed).
        """
        if not problems:
            return
        first = problems[0]
        if count == 1:
            raise DeployError(422, first["code"], first["message"])
        raise DeployError(
            422,
            first["code"],
            "no coin was deployed: " + "; ".join(p["message"] for p in problems),
            {"problems": problems},
        )

    def _saved_recording(self, status: dict[str, Any] | None) -> dict[str, Any] | None:
        """
        Patch D73 round 2: what the Settings screen has SAVED for candle recording, as
        `runtime_settings.recording_effective` decides it (the `.env` defaults come from the node's own
        status, never from `.env`). None when nothing is wired (mainnet node), nothing is saved, or the
        settings cannot be read now (the running node's own state is still checked).
        """
        if self.recording_saved is None:
            return None
        try:
            section = self.recording_saved()
        except Exception:
            return None
        if not isinstance(section, dict) or not section:
            return None
        published = ((status or {}).get("record_bars") or {}).get("env_default")
        return runtime_settings.recording_effective(
            published if isinstance(published, dict) else None, {"recording": section}
        )

    def second_candle_deployments(self) -> list[dict[str, Any]]:
        """
        Patch D73 round 2: the active deployments of this node whose strategy runs on second candles
        (the interval is in the stored `info` of the strategy version).
        """
        out = []
        for deployment in self.active():
            version = self.db.get_version(deployment["strategy_id"], deployment["strategy_version"])
            try:
                info = json.loads((version or {}).get("info_json") or "{}")
            except ValueError:
                continue
            interval = info.get("interval")
            if isinstance(interval, str) and is_second_interval(interval):
                out.append(
                    {
                        "id": deployment["id"],
                        "strategy_name": deployment["strategy_name"],
                        "instrument_id": deployment["instrument_id"],
                    }
                )
        return out

    def _second_bars(
        self,
        info: dict[str, Any],
        instrument_id: str,
        status: dict[str, Any] | None,
        *,
        check_recording: bool,
        check_saved: bool = False,
    ) -> dict[str, Any]:
        """
        Patch 1.1b: second-candle strategies. The candles are built by the node from the live
        trades of the deployed instrument, so the instrument must be one that records them (the
        interval enabled in Settings -> Market data, recording switched on). There is no history
        to warm up from: the indicators warm up live, which takes (`warmup_bars` + 1) x the interval.
        `check_recording` is off for flatten / resume (an emergency flatten must never be refused).
        """
        interval = info["interval"]
        saved = self._saved_recording(status) if check_saved else None
        if saved is not None and (
            (saved["sources"]["enabled"] == "settings" and saved["enabled"] is False)
            or (saved["sources"]["second_bars"] == "settings" and saved["second_bars"] is False)
        ):
            raise DeployError(
                422,
                "second_candles_switched_off_in_settings",
                f"{interval} strategies need second candles, but candle recording is switched off in "
                "Settings (Market data, Recording). That applies when the node next starts, and this "
                "deployment can restart the node. Switch it back on there, or pick a minute interval.",
                {"instrument_id": instrument_id, "interval": interval},
            )
        if check_recording:
            enabled = (
                self.second_intervals(instrument_id) if self.second_intervals else SECOND_INTERVALS
            )
            if interval not in enabled:
                raise DeployError(
                    422,
                    "second_candles_not_recorded",
                    f"{interval} candles are not recorded for {instrument_id}: this strategy needs "
                    "them. Enable that interval for the instrument in Settings -> Market data, or "
                    "pick another interval.",
                    {"instrument_id": instrument_id, "interval": interval},
                )
            recording = (status or {}).get("record_bars")
            if isinstance(recording, dict):
                seconds = recording.get("second_candles") or {}
                if recording.get("enabled") is False:
                    why = "bar recording is switched off on the node"
                elif seconds.get("feature_enabled") is False:
                    why = "second candles are switched off on the node"
                else:
                    why = ""
                if why:
                    switched_on_there = (
                        saved is not None
                        and saved["sources"]["enabled"] == "settings"
                        and saved["enabled"] is True
                        and (saved["second_bars"] is not False)
                    )
                    raise DeployError(
                        422,
                        "second_candles_not_recorded",
                        f"{interval} strategies need second candles: {why}. It is switched on in "
                        "Settings and applies when the node next starts. Or pick a minute interval."
                        if switched_on_there
                        else f"{interval} strategies need second candles: {why}. Switch it on in "
                        "Settings (Market data, Recording); a change takes effect when the node "
                        "next starts. Or pick a minute interval.",
                        {"instrument_id": instrument_id, "interval": interval},
                    )
        bars = int(info.get("warmup_bars") or 1)
        seconds_needed = (bars + 1) * interval_seconds(interval)  # +1: the first candle is dropped
        return {
            "interval": interval,
            "history_warmup": False,
            "warmup_bars": bars,
            "live_warmup_seconds": seconds_needed,
            "note": (
                f"{interval} candles have no exchange history, so the indicators warm up live: "
                f"about {bars + 1} candles = {_fmt_duration(seconds_needed)} after the node starts. "
                "No orders are placed until then."
            ),
        }

    def _effective_leverage(
        self, req: DeployRequest, status: dict[str, Any] | None, reuse_stored: bool = False
    ) -> float:
        """
        The leverage that scales "% of equity" sizing: the paper account's (Settings) in Demo, the
        request's `sizing_leverage` on testnet/mainnet. Demo refuses a different explicit value so
        a client can never believe it sized with a leverage the paper account does not have.
        """
        if not self._paper(req.environment, status):
            return float(req.sizing_leverage)
        paper = self.paper_leverage() if self.paper_leverage else None
        paper_value = float(paper) if paper else 1.0
        if reuse_stored:  # flatten / resume: the node sizes with cfg.paper_leverage anyway
            return paper_value
        if req.sizing_leverage not in (1.0, paper_value):
            raise DeployError(
                422,
                "sizing_leverage_paper",
                f"Demo (paper) sizes with the paper account leverage from Settings "
                f"({paper_value:g}x); sizing_leverage cannot be set here.",
                {"paper_leverage": paper_value},
            )
        return paper_value

    def _paper(self, environment: str | None, status: dict[str, Any] | None) -> bool:
        """
        Whether `environment` is the platform's local paper trading (Demo): needs no API keys.
        """
        return (
            environment == "demo"
            and self._platform_mode() is not None
            and (status or {}).get("mode_source") != "env"
        )

    def _check_node(
        self,
        req: DeployRequest,
        status: dict[str, Any] | None,
        orders_enabled: bool,
        now: float | None,
    ) -> None:
        age = node_status_age(status, now)
        if status is None or age is None or age > NODE_STATUS_MAX_AGE_SECS:
            raise DeployError(
                503,
                "node_status_unavailable",
                "the node is not publishing its status (is the node container running and "
                "recreated with the supervisor?); refusing to deploy blind"
                if self.node == "demo"
                else "the mainnet node is not publishing its status (is it started?); refusing to "
                "deploy blind. Nothing was deployed.",
                None if self.node == "demo" else {"node": self.node},
            )
        node_engine = status.get("engine") or "single"  # a node from before Patch 3.0 reports none
        if node_engine != self.engine:
            raise DeployError(
                409,
                "engine_mismatch",
                f"the API runs the {self.engine!r} deployment engine but the node runs "
                f"{node_engine!r}: either the engine was just switched in Settings and the node is "
                "still restarting into it (wait until Settings -> Deployment engine shows it applied), "
                f"or DEPLOYMENT_ENGINE={self.engine} must be set on the node too and the node recreated "
                "(both services must use the same engine)",
                {"api_engine": self.engine, "node_engine": node_engine},
            )
        if (
            self.node == "mainnet"
            and orders_enabled
            and not req.flatten_only
            and "order_limits" not in (status.get("capabilities") or [])
        ):
            # Patch D63: the size limits are enforced by the node itself; a mainnet node that does not say
            # it can (older code, or not the multi engine) must not take an order-placing deployment
            raise DeployError(
                409,
                "node_lacks_size_check",
                "The mainnet node runs older code without its own size check. It must be restarted "
                "before a mainnet deployment. Nothing was deployed.",
                {"node": self.node},
            )
        keys = (status.get("key_pairs") or {}).get(req.environment, False)
        if orders_enabled and not keys and not self._paper(req.environment, status):
            if self._platform_mode() is not None and status.get("mode_source") != "env":
                where = f"add the {req.environment} API keys on the Settings page"
            else:
                where = f"set {KEY_VARS[req.environment]} in .env and recreate the node"
            raise DeployError(
                409,
                "no_api_keys",
                f"no API keys are configured for {req.environment}: {where}",
                {"environment": req.environment},
            )
        if req.environment == "mainnet" and keys and not self._real_money_open(status):
            # the code keeps its historic name (`mainnet_env_gate`); since Patch D70 the gate is the
            # Settings switch (or the old `.env` line) and the text says what to do
            raise DeployError(
                409,
                "mainnet_env_gate",
                "Real-money trading is off on the mainnet node. Turn it on in Settings (Real-money "
                "trading); the node then takes a few seconds to pick it up. Nothing was deployed.",
            )

    def _real_money_open(self, status: dict[str, Any]) -> bool:
        """
        Patch D70 round 2: may a mainnet deployment be taken now? The node must say its gate is open AND, on
        the mainnet node's service, either the stored switch (in this service's OWN folder, read now, so a
        switch turned off a moment ago counts at once even while the node's published status still says
        open) is on, or the node says the old `.env` line is what keeps the gate open (`env` or `both`; a
        node of older code reports no source and only knows the line). One node only: the node's word alone.
        """
        if not runtime_settings.status_gate_open(status):
            return False
        if self.node != "mainnet":
            return True
        if (status.get("mainnet_gate_source") or "env") in ("env", "both"):
            return True
        try:
            loaded = runtime_settings.read_settings(self.dir)
        except runtime_settings.SettingsFileError:
            return False
        return bool(loaded) and runtime_settings.mainnet_switch_on(loaded[0])

    @staticmethod
    def _check_node_features(info: dict[str, Any], status: dict[str, Any] | None) -> None:
        """
        Patch D44: a strategy that reads a Kronos forecast or a Volume Profile on a timeframe other than
        the one it subscribes to (`info["needs_node"]`) runs only on a node image that says it can
        (`capabilities` in its status). A node started before Patch D44 publishes none, so the strategy
        is refused here, before the manifest is written, with the one thing to do about it. Restarting
        the node is the user's decision (a restart of a paper session clears its sandbox state).
        """
        needs = [str(f) for f in info.get("needs_node") or []]
        have = {str(c) for c in (status or {}).get("capabilities") or []}
        missing = [f for f in needs if f not in have]
        if not missing:
            return
        if "extra_feeds" in missing:
            # Patch D45c: other coins' bars (Market bars blocks) need the node's history preparation
            coins = ", ".join(
                str(f["instrument_id"]).split("-")[0] for f in supplementary.feed_summary(info)
            )
            raise DeployError(
                409,
                "node_needs_restart",
                f"this strategy reads the bars of other coins ({coins or 'Market bars blocks'}), which the "
                "running node does not support yet: restart the node "
                "before deploying it. Nothing was deployed; the node and the strategies running on it are "
                "untouched.",
                {"needs": missing, "node_capabilities": sorted(have)},
            )
        raise DeployError(
            409,
            "node_needs_restart",
            "this strategy uses a Kronos forecast or a Volume Profile on an additional timeframe of "
            "the Bars block, which the running node does not support yet: restart the node (new "
            "image) before deploying it. Nothing was deployed; the node and "
            "the strategies running on it are untouched.",
            {"needs": missing, "node_capabilities": sorted(have)},
        )

    def _check_slot_free(self, manifest: dict[str, Any], replaces: str | None) -> None:
        """
        Multi engine: a coin is used by ONE deployment (dry runs included) and the node runs a bounded
        number of strategies. The single engine has one deployment at a time, so nothing can clash.
        """
        if self.engine != "multi":
            return
        coins = [i["instrument_id"] for i in manifest_lib.instances_of(manifest)]
        for coin in coins:  # a different coin with the same slot would be refused by the node
            for row in self.active():
                if row["id"] == replaces:
                    continue
                for other in row["instruments"]:
                    if other != coin and manifest_lib.slot_for(other) == manifest_lib.slot_for(
                        coin
                    ):
                        raise DeployError(
                            409,
                            "slot_collision",
                            f"{coin} maps to the same strategy slot as {other}, which deployment "
                            f"{row['id'][:8]} uses, so the two cannot run together. Stop that "
                            "deployment or deploy another coin.",
                            {"slot": manifest_lib.slot_for(coin), "instrument_ids": [coin, other]},
                        )
        conflicts: list[dict[str, Any]] = []
        for coin in coins:
            holder = self.holder_of(coin, ignore=replaces)
            if holder is not None:
                conflicts.append({"instrument_id": coin, "holder": holder})
        if conflicts:
            parts = []
            for conflict in conflicts:
                holder = conflict["holder"]
                kind = (
                    "a dry run"
                    if holder["dry_run"] or not holder["places_orders"]
                    else f"live on {holder['environment'].upper()}"
                )
                parts.append(
                    f"{conflict['instrument_id']} is already used by deployment {holder['id'][:8]} "
                    f"('{holder['strategy_name']}' v{holder['strategy_version']}, {kind})"
                )
            plural = len(coins) > 1
            raise DeployError(
                409,
                "instrument_in_use",
                "; ".join(parts)
                + (". Nothing was deployed (all or nothing). " if plural else ". ")
                + "A coin can be used by only one deployment, dry runs included: stop that "
                "deployment first" + (", or remove the coin from this request." if plural else "."),
                {
                    "instrument_id": conflicts[0]["instrument_id"],
                    "holder": conflicts[0]["holder"],
                    "conflicts": conflicts,
                },
            )
        others = [r for r in self.active() if r["id"] != replaces]
        instances = sum(r["instrument_count"] for r in others)
        if instances + len(coins) > manifest_lib.MAX_ACTIVE_DEPLOYMENTS:
            raise DeployError(
                409,
                "too_many_deployments",
                f"{instances} strategy instance(s) are active and this request adds {len(coins)}; the "
                f"node runs at most {manifest_lib.MAX_ACTIVE_DEPLOYMENTS} in total. Stop a "
                "deployment first.",
                {"active_instances": instances, "requested": len(coins)},
            )

    def deploy(
        self,
        req: DeployRequest,
        node_status: dict[str, Any] | None,
        *,
        reuse_stored: bool = False,
        state_id: str | None = None,
        replaces: str | None = None,
        order: bool = False,
    ) -> dict[str, Any]:
        """
        Publish a deployment manifest (or only validate, with `validate_only`).

        `replaces` (flatten / resume, multi engine) is the active deployment this one takes the place
        of: it is superseded and its manifest removed. Any other deployment on the same instrument
        refuses the request.

        `order` (Flatten): a full disk leaves either the old deployment or the new one, and the audit
        lines do not stop it.
        """
        self._finish_rows()
        try:
            plan = self.prepare(
                req, node_status, reuse_stored=reuse_stored, state_id=state_id, replaces=replaces
            )
            self._check_slot_free(plan["manifest"], replaces)
        except DeployError as exc:
            self._audit(
                "deploy_rejected",
                {
                    "strategy_id": req.strategy_id,
                    "environment": req.environment or self._platform_mode(),
                    "code": exc.code,
                    "message": exc.message,
                },
                order=order,
            )
            raise
        manifest = plan["manifest"]
        req = req.model_copy(update={"environment": manifest["environment"]})
        if req.validate_only:
            return {
                "validated": True,
                "written": False,
                "orders_enabled": plan["orders_enabled"],
                "second_bars": plan["second_bars"],
                "confirm_phrase_required": False,  # Patch D63: kept for older pages
                "manifest_preview": {
                    **{k: v for k, v in manifest.items() if k != "strategy"},
                    "strategy": {
                        k: v for k, v in manifest["strategy"].items() if k != "module_source"
                    },
                },
            }
        now = time.time()

        def insert(sha: str) -> None:
            self.db.execute(
                "INSERT INTO deployments (id, strategy_id, strategy_version, strategy_name, code_sha256, "
                "environment, instrument_id, risk_json, dry_run, places_orders, manifest_sha256, state, "
                "created_at, flatten_only, sizing_leverage, inputs_json, state_id, instruments_json, label, "
                "node) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    manifest["deployment_id"],
                    req.strategy_id,
                    plan["strategy_version"],
                    manifest["strategy"]["name"],
                    manifest["strategy"]["module_sha256"],
                    req.environment,
                    manifest["instrument_id"],
                    # Patch D80: the stored risk is what the user asked for (a resume builds a request from it); the
                    # market-order maximum is read from the registry again on every deploy and resume
                    json.dumps(
                        {k: v for k, v in manifest["risk"].items() if k != "max_market_qty"}
                    ),
                    1 if req.dry_run else 0,
                    1 if plan["places_orders"] else 0,
                    sha,
                    "active",
                    now,
                    1 if req.flatten_only else 0,
                    float(manifest["sizing_leverage"]),
                    json.dumps(manifest["inputs"]) if manifest.get("inputs") else None,
                    manifest["state_id"],
                    json.dumps(
                        [
                            {k: v for k, v in i.items() if k not in ("bar_type", "max_market_qty")}
                            for i in manifest["instruments"]
                        ]
                    )
                    if manifest.get("instruments")
                    else None,
                    manifest.get("label"),
                    self.node,
                ),
            )

        superseded = (
            "UPDATE deployments SET state='superseded', stopped_at=?, stop_reason='replaced by a new "
            "deployment' WHERE state='active' AND node=?"
        )
        if order:
            sha = self._publish_order(manifest, insert, replaces, superseded, now)
        else:
            sha = self._publish_deploy(manifest, insert, replaces, now)
        self._audit(
            "deploy",
            {
                "node": self.node,
                "deployment_id": manifest["deployment_id"],
                "strategy_id": req.strategy_id,
                "version": plan["strategy_version"],
                "environment": req.environment,
                "instrument_id": manifest["instrument_id"],
                "instruments": [i["instrument_id"] for i in manifest_lib.instances_of(manifest)],
                "position_caps": {
                    i["instrument_id"]: i["max_position_qty"]
                    for i in manifest_lib.instances_of(manifest)
                    if i.get("max_position_qty") is not None
                },
                "slot": manifest_lib.slot_for(manifest["instrument_id"]),
                "engine": self.engine,
                "code_sha256": manifest["strategy"]["module_sha256"],
                "graph_sha256": manifest["strategy"]["graph_sha256"],
                "risk": manifest["risk"],
                "dry_run": req.dry_run,
                "flatten_only": req.flatten_only,
                "sizing_leverage": manifest["sizing_leverage"],
                "inputs": manifest.get("inputs", {}),
                "label": manifest.get("label"),
                "places_orders": plan["places_orders"],
                "orders_enabled": plan["orders_enabled"],
                "manifest_sha256": sha,
            },
            order=True,
        )
        return {
            "validated": True,
            "written": True,
            "orders_enabled": plan["orders_enabled"],
            "second_bars": plan["second_bars"],
            "deployment": self.get(manifest["deployment_id"]),
            "note": (
                "the node adds the strategy without restarting (a few seconds, longer when it "
                "prepares warm-up data); poll GET /api/deployments"
                if self.engine == "multi"
                else "the node restarts to load the strategy (about 10-40 s); poll GET /api/deployments"
            ),
        }

    def _mark_stopped(self, reason: str | None, deployment_id: str | None) -> None:
        """The active row `deployment_id` (None: every active row of this node) is stopped."""
        sql = (
            "UPDATE deployments SET state='stopped', stopped_at=?, stop_reason=? "
            "WHERE state='active' AND node=?"
        )
        params: tuple[Any, ...] = (time.time(), reason or "stopped from the platform", self.node)
        if deployment_id is not None:
            sql, params = sql + " AND id=?", (*params, deployment_id)
        self.db.execute(sql, params)

    def _stage(self, manifest: dict[str, Any]) -> tuple[Path, Path, str]:
        """
        Writes a manifest next to its place under a name the node does not read: the space is taken before
        anything changes, and publishing it is a rename. Returns (staged, target, sha).
        """
        payload = json.dumps(manifest_lib.validate_manifest(manifest), indent=2, sort_keys=True)
        if self.engine == "multi":
            target = manifest_lib.deployment_path(self.dir, manifest["deployment_id"])
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            target = manifest_lib.manifest_path(self.dir)
        staged = target.with_name(f".{target.name}.order")
        try:
            staged.write_text(payload)
        except OSError:
            with contextlib.suppress(OSError):
                staged.unlink()
            raise
        return staged, target, manifest_lib.sha256_text(payload)

    def _put(self, manifest: dict[str, Any]) -> str:
        """Writes a manifest to its place (staged, then renamed); returns its sha."""
        staged, target, sha = self._stage(manifest)
        try:
            os.replace(staged, target)
        finally:
            with contextlib.suppress(OSError):
                staged.unlink()
        return sha

    def _publish_deploy(
        self,
        manifest: dict[str, Any],
        insert: Callable[[str], None],
        replaces: str | None,
        now: float,
    ) -> str:
        """
        Deploy and Resume: the manifest staged, the new row written, the manifest renamed into place, and
        only then the replaced one ended. So the node never runs what the page does not show, and a full
        disk never ends the strategy that was running. Until the last step two rows can be active.
        """
        multi = self.engine == "multi"
        goes_on = replaces is not None
        try:
            before = [r["id"] for r in self.active() if not multi or r["id"] == replaces]
            goes_on = bool(before)
            staged, target, sha = self._stage(manifest)
        except (sqlite3.Error, OSError) as exc:
            raise _not_started(exc, goes_on) from exc
        try:
            try:
                insert(sha)  # the replaced one keeps its row until its place is taken
            except (sqlite3.Error, OSError) as exc:
                raise _not_started(exc, goes_on) from exc
            try:
                os.replace(staged, target)
            except OSError as exc:
                self._record_stop(NOT_STARTED, [manifest["deployment_id"]])
                raise _not_started(exc, goes_on) from exc
        finally:
            with contextlib.suppress(OSError):
                staged.unlink()
        if multi and replaces:
            try:
                self._remove_file(replaces)
            except OSError as exc:  # the node keeps the newer; it is removed at the next check
                log.error("the replaced manifest could not be removed: %s", exc)
        self._supersede(before, now)
        return sha

    def _supersede(self, ids: list[str], now: float | None = None) -> None:
        """Rows replaced by a new deployment. One that cannot be written is left to `_finish_rows`."""
        for old in ids:
            try:
                self.db.execute(
                    "UPDATE deployments SET state='superseded', stopped_at=?, stop_reason='replaced by "
                    "a new deployment' WHERE id=? AND state='active' AND node=?",
                    (now or time.time(), old, self.node),
                )
            except (sqlite3.Error, OSError) as exc:
                log.error("%s could not be marked as replaced yet: %s", old, exc)

    def _finish_rows(self) -> None:
        """
        Rows that could not be written before. Then, of two active rows for one place, the one the node
        does not run is ended. Never ends a row whose manifest the node runs. Never raises.
        """
        for deployment_id, reason in list(self._unrecorded.items()):
            self._record_stop(reason, [deployment_id])
        try:
            multi = self.engine == "multi"
            rows = {r["id"]: r for r in self.active()}
            coins = [c for r in rows.values() for c in r["instruments"]]
            if len(rows) < 2 or (multi and len(coins) == len(set(coins))):
                return
            files: dict[str, str | None] = {}  # what the node reads -> what it replaces
            in_folder = manifest_lib.list_deployment_files(self.dir)
            # Keep this: at construction the engine of the settings is not known yet, so "single" may be
            # wrong. Judged by active.json alone, a multi strategy in active/ would be ended though it runs.
            if not multi and in_folder:
                return
            if multi:
                for path in in_folder:
                    entry = manifest_lib.read_deployment_file(path, path.stem)
                    if entry and entry.manifest and path.stem in rows:
                        files[path.stem] = entry.manifest.get("replaces")
            legacy = self._legacy_id()
            if legacy in rows:
                files.setdefault(legacy, None)
            runs = [i for i in files if i not in files.values()]
            for deployment_id, row in rows.items():
                if deployment_id in runs:
                    continue
                for other in runs:
                    if multi and not set(row["instruments"]) & set(rows[other]["instruments"]):
                        continue
                    if row["created_at"] > rows[other]["created_at"]:
                        self._record_stop(NOT_STARTED, [deployment_id])  # the older one goes on
                    else:
                        self._supersede([deployment_id])
                    break
        except (sqlite3.Error, OSError, ValueError) as exc:
            log.error("the replaced deployments could not be read: %s", exc)

    def _finish_publish(self) -> None:
        """
        At the start: a staged manifest whose row is active (the API ended before the rename) is put in
        place, or, when that fails, its row is stopped. Any other staged file is removed. Never raises.
        """
        single = manifest_lib.manifest_path(self.dir)
        multi = sorted(manifest_lib.active_dir(self.dir).glob(".*.json.order"))
        for staged in [single.with_name(f".{single.name}.order"), *multi]:
            try:
                sha = manifest_lib.sha256_text(staged.read_text())
                row = self.db.one(
                    "SELECT id FROM deployments WHERE manifest_sha256=? AND state='active' AND node=?",
                    (sha, self.node),
                )
                if row is not None:
                    try:
                        os.replace(staged, staged.with_name(staged.name[1 : -len(".order")]))
                    except OSError:
                        self._record_stop(NOT_STARTED, [row["id"]])
                        raise
                    log.warning("finished publishing the deployment %s", row["id"])
            except FileNotFoundError:
                continue
            except sqlite3.Error as exc:  # kept for the next start
                log.error("a staged manifest could not be compared with its row: %s", exc)
                continue
            except (OSError, ValueError) as exc:
                log.error("a staged manifest could not be put in place: %s", exc)
            with contextlib.suppress(OSError):
                staged.unlink()

    # ---- the manifests of one deployment ----------------------------------------------------
    def _legacy_id(self) -> str | None:
        """The deployment in `active.json` (the multi node runs it too until it is migrated)."""
        try:
            raw = json.loads(manifest_lib.manifest_path(self.dir).read_text())
        except (FileNotFoundError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get("action") != "deploy":
            return None
        return str(raw.get("deployment_id") or "") or None

    def _legacy_id_unless_unreadable(self, otherwise: str | None = None) -> str | None:
        """`_legacy_id`, or `otherwise` when `active.json` cannot be read (for a Stop)."""
        try:
            return self._legacy_id()
        except OSError as exc:
            log.error("active.json could not be read: %s", exc)
            return otherwise

    def _manifest_gone(self, deployment_id: str) -> bool:
        """
        True when the node cannot run this deployment again: no file in `active/`, and no `active.json`
        or one that was read and does not hold it. Only then may its kill request go.
        """
        legacy = manifest_lib.manifest_path(self.dir)
        try:
            if manifest_lib.deployment_path(self.dir, deployment_id).exists():
                return False
            if not legacy.exists():
                return True
            json.loads(legacy.read_text())  # damaged: `_legacy_id` would answer "none"
            return self._legacy_id() != deployment_id
        except (OSError, ValueError):
            return False

    def _set_old_file_aside(
        self, chain: list[str], node_status: dict[str, Any] | None
    ) -> str | None:
        """
        After a Stop, when `active.json` cannot be read; `chain` is the stopped deployment and what it
        replaced. The file is renamed (kept, the node does not read it) only when no strategy that goes
        on can be in it: each other one has its own file in `active/`. Returns what the answer has to
        say, None when the file can be read or is not there.
        """
        legacy = manifest_lib.manifest_path(self.dir)
        try:
            if self._legacy_id() in chain:  # the read fault has passed: remove it as a Stop does
                legacy.unlink(missing_ok=True)
            return None
        except OSError as exc:
            log.error("active.json could not be read: %s", exc)
        try:
            others = [r["id"] for r in self.active()]
            others += [u["id"] for u in self.unlisted(node_status)]
            if all(
                manifest_lib.deployment_path(self.dir, other).exists()
                for other in others
                if other not in chain
            ):
                os.replace(legacy, legacy.with_name(legacy.name + ".set_aside"))
                log.warning("put the unreadable active.json aside")
                return OLD_FILE_SET_ASIDE
        except (sqlite3.Error, OSError) as exc:
            log.error("the unreadable active.json could not be put aside: %s", exc)
        return OLD_FILE_UNREADABLE

    def _remove_file(self, deployment_id: str, *, stopping: bool = False) -> bool:
        """
        Multi engine: removes every manifest of this deployment that the node reads. First those it
        `replaces` (oldest first): without their successor the node would run them again. If one of them
        cannot be removed, this raises and the newer ones stay.
        """
        chain = self._replaces_chain(deployment_id)
        for older in reversed(chain[1:]):
            if self._remove_one(older, stopping=stopping):
                log.warning("removed the replaced manifest of %s", older)
        return self._remove_one(deployment_id, stopping=stopping)

    def _replaces_chain(self, deployment_id: str) -> list[str]:
        """The deployment, then what its manifest in `active/` replaces, and so on."""
        chain = [deployment_id]
        while True:
            entry = manifest_lib.read_deployment_file(
                manifest_lib.deployment_path(self.dir, chain[-1]), chain[-1]
            )
            older = ((entry and entry.manifest) or {}).get("replaces")
            if not older or older in chain:  # `in chain`: a circle must end
                break
            chain.append(older)
        return chain

    def _remove_one(self, deployment_id: str, *, stopping: bool = False) -> bool:
        """
        A read fault of `active.json` raises, so that an automatic removal keeps the newer manifests;
        a Stop goes on (`_set_old_file_aside` then judges that file).
        """
        removed = manifest_lib.remove_deployment(self.dir, deployment_id)
        legacy_id = self._legacy_id_unless_unreadable() if stopping else self._legacy_id()
        if legacy_id == deployment_id:
            manifest_lib.manifest_path(self.dir).unlink(missing_ok=True)
            removed = True
        return removed

    def _has_row(self, deployment_id: str) -> bool:
        row = self.db.one("SELECT id FROM deployments WHERE id=?", (deployment_id,))
        return row is not None

    def _remove_flatten_leftovers(self, coins: list[str]) -> None:
        """
        After a Stop (multi): a flatten-only manifest of these coins that has no row (the API ended while
        it was published) is removed too. A full strategy without a row is never removed here. Never raises.
        """
        for path in manifest_lib.list_deployment_files(self.dir):
            try:
                entry = manifest_lib.read_deployment_file(path, path.stem)
                if entry is None or entry.manifest is None or not entry.manifest["flatten_only"]:
                    continue
                its = {i["instrument_id"] for i in manifest_lib.instances_of(entry.manifest)}
                if not its <= set(coins) or self._has_row(path.stem):
                    continue
                manifest_lib.remove_deployment(self.dir, path.stem)
                log.warning("removed the flatten-only manifest without a row %s", path.stem)
                self._audit(
                    "ended_manifest_removed",
                    {"deployment": path.stem, "state": "no_row"},
                    order=True,
                )
            except (sqlite3.Error, OSError) as exc:
                log.error("the manifest %s could not be checked: %s", path.stem, exc)

    def unlisted(self, node_status: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Deployments the node reports as running that have no row at all (for example a restored database)."""
        age = node_status_age(node_status)
        if age is None or age > NODE_STATUS_MAX_AGE_SECS:
            return []
        if (node_status.get("engine") or "single") == "multi":
            records = node_status.get("deployments") or []
            running = ("loading", "loaded", "paused_restart", "kill_incomplete")
        else:
            records = [node_status.get("deployment")]
            running = ("loaded", "paused_restart")
        found: dict[str, list[str]] = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            deployment_id = str(record.get("id") or "").split(":")[0]
            if not manifest_lib.DEPLOYMENT_ID_RE.fullmatch(deployment_id):
                continue
            # a killed one is named while its request is there: it holds its coin until its Stop
            if record.get("state") not in running and not (
                record.get("state") == "killed"
                and manifest_lib.read_kill_request(self.dir, deployment_id)
            ):
                continue
            if self._has_row(deployment_id):
                continue
            coins = found.setdefault(deployment_id, [])
            if record.get("instrument_id"):
                coins.append(str(record["instrument_id"]))
        return [{"id": k, "instrument_ids": v, "node": self.node} for k, v in found.items()]

    def _publish_order(
        self,
        manifest: dict[str, Any],
        insert: Callable[[str], None],
        replaces: str | None,
        superseded: str,
        now: float,
    ) -> str:
        """
        Flatten: the new manifest staged, the rows changed and the manifest put in place inside one
        transaction, COMMIT last. So the rows never say "replaced" while the node still runs the old one in full.
        A failure after the rename is undone by file only (that needs no space). An API that ends between
        the two leaves the old rows and the flatten-only manifest, which enters nothing.
        """
        multi = self.engine == "multi"
        staged, target, sha = self._stage(manifest)
        kept = target.with_name(f".{target.name}.before")
        published = False
        back = False  # single engine: there is an old manifest to go back to
        try:
            if not multi:
                kept.unlink(missing_ok=True)
                if target.exists():
                    try:
                        os.link(target, kept)  # needs no space
                    except OSError:
                        kept.write_bytes(target.read_bytes())
                    back = True
            before = [r["id"] for r in self.active() if not multi or r["id"] == replaces]
            with self.db.transaction():
                for old in before:
                    self.db.execute(superseded + " AND id=?", (now, self.node, old))
                insert(sha)
                os.replace(staged, target)
                published = True
        except BaseException:
            if published:
                try:
                    if back:
                        os.replace(kept, target)
                    else:
                        target.unlink()
                except OSError as exc:
                    log.error("the flatten-only manifest could not be taken back: %s", exc)
            raise
        finally:
            for path in (staged, kept):
                with contextlib.suppress(OSError):
                    path.unlink()
        if multi and replaces:
            try:
                self._remove_file(replaces)
            except OSError as exc:  # the node keeps the newer; it is removed at the next check
                log.error("the replaced manifest could not be removed: %s", exc)
        return sha

    # ---- orders whose row or file could not be finished -------------------------------------
    def _record_stop(self, reason: str | None, ids: list[str]) -> bool:
        """
        Rows of deployments the node no longer runs. One that cannot be written is remembered and tried
        again at the next check; the page shows it as active until then. True when all are written.
        """
        done = True
        for deployment_id in ids:
            try:
                self._mark_stopped(reason, deployment_id)
                self._unrecorded.pop(deployment_id, None)
            except (sqlite3.Error, OSError) as exc:
                log.error("the stop of %s could not be recorded yet: %s", deployment_id, exc)
                self._unrecorded[deployment_id] = reason
                done = False
        return done

    def _remove_ended_files(self) -> None:
        """
        Removes each manifest of `active/` whose row on this node says "stopped" or "superseded": it
        completes an order already given, which the page shows as done. Never a file without a row or
        whose row cannot be read. Never raises.
        """
        multi = self.engine == "multi"
        ids = [path.stem for path in manifest_lib.list_deployment_files(self.dir)]
        if multi:
            try:
                legacy = self._legacy_id()
                if legacy and legacy not in ids:
                    ids.append(legacy)
            except OSError as exc:
                log.error("active.json could not be read: %s", exc)
        for deployment_id in ids:
            try:
                row = self.db.one(
                    "SELECT state FROM deployments WHERE id=? AND node=?",
                    (deployment_id, self.node),
                )
                if row is None or row["state"] not in ("stopped", "superseded"):
                    continue
                if not multi and self._legacy_id() in self._replaces_chain(deployment_id):
                    # the demo node starts twice: what `active.json` holds is the multi pass's to
                    # judge, so its successor stays until then
                    continue
                removed = self._remove_file(deployment_id)
                if not removed:
                    continue
                log.warning(
                    "removed the manifest of the %s deployment %s", row["state"], deployment_id
                )
                self._audit(
                    "ended_manifest_removed",
                    {"deployment": deployment_id, "state": row["state"]},
                    order=True,
                )
            except (sqlite3.Error, OSError) as exc:
                log.error("the ended deployment %s could not be cleaned up: %s", deployment_id, exc)

    def resume(
        self,
        deployment_id: str,
        confirm_phrase: str | None,
        node_status: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """
        Publish an ACTIVE deployment again with its stored parameters (new deployment id). Patch D63:
        a node restart no longer pauses a mainnet deployment, so nothing needs this any more after a
        restart; the route stays for a deployment an older node still reports as paused. No phrase.
        All deploy gates run again.
        """
        self._finish_rows()
        row = self.db.one(
            "SELECT * FROM deployments WHERE id=? AND state='active' AND node=?",
            (deployment_id, self.node),
        )
        if row is None:
            raise DeployError(409, "not_active", "only an active deployment can be resumed")
        req = DeployRequest(
            strategy_id=row["strategy_id"],
            version=row["strategy_version"],
            code_sha256=row["code_sha256"],
            environment=row["environment"],
            instrument_id=row["instrument_id"],
            instrument_ids=self._row_instruments(row)
            if len(self._row_instruments(row)) > 1
            else None,
            risk_by_instrument=self._row_caps(row) or None,
            risk=RiskLimits(**json.loads(row["risk_json"])),
            dry_run=bool(row["dry_run"]),
            flatten_only=bool(row.get("flatten_only")),
            sizing_leverage=float(row.get("sizing_leverage") or 1.0),
            inputs=json.loads(row["inputs_json"]) if row.get("inputs_json") else {},
            label=row.get("label"),
        )
        # the resumed deployment's strategy state (counters, latches) carries over (Patch D7)
        result = self.deploy(
            req,
            node_status,
            reuse_stored=True,
            state_id=row.get("state_id") or row["id"],
            replaces=row["id"] if self.engine == "multi" else None,
        )
        self._audit(
            "resume",
            {"resumed_deployment": deployment_id, "new_deployment": result["deployment"]["id"]},
            order=True,
        )
        return result

    # ---- Patch 3.3: the kill switch --------------------------------------------------------
    @staticmethod
    def _kill_records(
        node_status: dict[str, Any] | None, deployment_id: str
    ) -> list[dict[str, Any]]:
        """
        The node's status records of one deployment (one per instance).
        """
        out = []
        for record in (node_status or {}).get("deployments") or []:
            if not isinstance(record, dict):
                continue
            rid = str(record.get("id") or "")
            if (
                record.get("deployment_id") == deployment_id
                or rid == deployment_id
                or rid.startswith(deployment_id + ":")
            ):
                out.append(record)
        return out

    def kill(
        self,
        deployment_id: str,
        node_status: dict[str, Any] | None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """
        Ask the node to KILL one deployment: no new orders, open orders cancelled, positions closed with
        reduce-only market orders, strategy stopped and removed (the other deployments keep running).

        This is the emergency path and only ever reduces risk, so it needs NO confirmation phrase and
        no arming, on mainnet either. It is different from stop (removes the strategy and leaves
        positions and resting orders to the strategy's own `on_stop`) and from flatten (a flatten-only
        strategy closes the positions at its own pace and stays until stopped). Multi engine only.
        The request is a file in `kill/`; the node answers in its status (`deployments[].kill`), see
        `kill_progress`.
        """
        if self.engine != "multi":
            raise DeployError(
                409,
                "kill_needs_multi_engine",
                "the kill switch needs DEPLOYMENT_ENGINE=multi; with the single engine use stop or "
                "flatten (POST /api/deployments/stop)",
            )
        row = self.db.one(
            "SELECT * FROM deployments WHERE id=? AND state='active' AND node=?",
            (deployment_id, self.node),
        )
        if row is None:
            raise DeployError(404, "not_active", "no active deployment with this id")
        age = node_status_age(node_status)
        if age is None or age > NODE_STATUS_MAX_AGE_SECS:
            raise DeployError(
                503,
                "node_unavailable",
                "the node is not reporting, so it cannot kill the deployment: if it holds a "
                "position, close it on Bybit",
            )
        node_engine = (node_status or {}).get("engine") or "single"
        if node_engine != "multi":
            raise DeployError(
                409,
                "engine_mismatch",
                f"the API runs 'multi' but the node reports {node_engine!r}: the node cannot kill "
                "one deployment; close the position on Bybit",
            )
        if not self._kill_records(node_status, deployment_id):
            raise DeployError(
                409,
                "not_on_node",
                "the node does not report this deployment (it may still be loading): stop it instead",
            )
        wanted = new_id()
        try:
            with self._kill_lock:
                doc = manifest_lib.write_kill_request(
                    self.dir, deployment_id, wanted, _utc_now(), (reason or "")[:200]
                )
        except OSError as exc:
            raise _not_written(exc, FLATTEN_NOT_WRITTEN) from exc  # true for a Kill too
        if doc["kill_id"] == wanted:
            self._audit(
                "kill_requested",
                {
                    "deployment": deployment_id,
                    "kill_id": wanted,
                    "environment": row["environment"],
                    "reason": reason,
                },
                order=True,
            )
        return {
            "kill_id": doc["kill_id"],
            "requested_at": doc["requested_at"],
            "repeated": doc["kill_id"] != wanted,
            "environment": row["environment"],
        }

    def kill_progress(
        self, deployment_id: str, node_status: dict[str, Any] | None
    ) -> dict[str, Any]:
        """
        Where the kill of a deployment stands: `none` (never asked), `pending` (the node is working on
        it) or `done` (the report). When the node reports every instance done, the deployment is
        finalised here, once: its row becomes `stopped` ("killed"), its manifest and the request file
        are removed (the node then frees the coin) and the report goes to the audit log.
        """
        request = manifest_lib.read_kill_request(self.dir, deployment_id)
        row = self.db.one(
            "SELECT * FROM deployments WHERE id=? AND node=?", (deployment_id, self.node)
        )
        if row is None:
            raise DeployError(404, "not_found", "deployment not found")
        if request is None:
            return self._kill_from_audit(deployment_id)
        if row["state"] != "active":
            # ended. The request goes only after the manifest: a node that starts again with the manifest
            # alone would run the killed strategy
            if self._manifest_gone(deployment_id):
                self._drop_kill_request(deployment_id)
            return self._kill_from_audit(deployment_id)
        kill_id = request["kill_id"]
        records = self._kill_records(node_status, deployment_id)
        reports = [r.get("kill") or {} for r in records]
        mine = [k for k in reports if k.get("kill_id") == kill_id]
        done = (
            bool(records)
            and len(mine) == len(records)
            and all(k.get("state") == "done" for k in mine)
        )
        if (
            not done
            and records
            and len(mine) == len(records)
            and all(k.get("state") in ("done", "incomplete") for k in mine)
        ):
            # positions or orders are still open and the node keeps trying: NOT finished. The row stays
            # active (the coin stays taken, the manifest stays); Stop finalises it.
            return {"state": "incomplete", **self._kill_report(deployment_id, request, records)}
        if not done:
            return {
                "state": "pending",
                "kill_id": kill_id,
                "requested_at": request["requested_at"],
                "instances": [
                    {
                        "instrument_id": r.get("instrument_id"),
                        "state": r.get("state"),
                        "kill": r.get("kill"),
                    }
                    for r in records
                ],
            }
        report = self._kill_report(deployment_id, request, records)
        with self._kill_lock:
            fresh = self.db.one(
                "SELECT * FROM deployments WHERE id=? AND node=?", (deployment_id, self.node)
            )
            if fresh is not None and fresh["state"] == "active":
                try:
                    self.db.execute(
                        "UPDATE deployments SET state='stopped', stopped_at=?, stop_reason=? "
                        "WHERE id=? AND state='active' AND node=?",
                        (time.time(), "killed (emergency stop)", deployment_id, self.node),
                    )
                except (sqlite3.Error, OSError) as exc:
                    # the kill is done; request and manifest stay, so the row is finished later
                    log.error("the killed deployment could not be recorded yet: %s", exc)
                    return {"state": "done", **report}
                self._audit("kill", {"deployment": deployment_id, **report}, order=True)
            try:
                self._remove_file(deployment_id)
            except OSError as exc:  # the request stays too; removed at the next check
                log.error("the killed deployment's manifest could not be removed: %s", exc)
                return {"state": "done", **report}
            if self._manifest_gone(deployment_id):
                self._drop_kill_request(deployment_id)
        return {"state": "done", **report}

    def _drop_kill_request(self, deployment_id: str) -> None:
        """Removes the request of a finished kill; one that stays is removed at the next look."""
        try:
            manifest_lib.remove_kill_request(self.dir, deployment_id)
        except OSError as exc:
            log.error("the kill request of %s could not be removed: %s", deployment_id, exc)

    def _close_incomplete_kill(
        self, deployment_id: str, node_status: dict[str, Any] | None
    ) -> None:
        """
        A Stop of a deployment whose kill is incomplete finalises it: the report (with what stays open)
        goes to the audit log and the request file is removed.
        """
        request = manifest_lib.read_kill_request(self.dir, deployment_id)
        if request is None:
            return
        records = self._kill_records(node_status, deployment_id)
        if any((r.get("kill") or {}).get("state") == "incomplete" for r in records):
            report = self._kill_report(deployment_id, request, records)
            line = {"deployment": deployment_id, **report, "state": "incomplete"}
            self._audit("kill", line, order=True)
        if self._manifest_gone(deployment_id):
            manifest_lib.remove_kill_request(self.dir, deployment_id)

    @staticmethod
    def _kill_report(
        deployment_id: str, request: dict[str, Any], records: list[dict[str, Any]]
    ) -> dict[str, Any]:
        instances = []
        errors: list[str] = []
        totals = {
            "orders_cancelled": 0,
            "orders_remaining": 0,
            "positions_closed": 0,
            "positions_remaining": 0,
        }
        finished = 0.0
        for record in records:
            kill = record.get("kill") or {}
            for key in totals:
                totals[key] += int(kill.get(key) or 0)
            errors.extend(f"{record.get('instrument_id')}: {e}" for e in kill.get("errors") or [])
            finished = max(finished, float(kill.get("finished_at") or 0))
            instances.append(
                {
                    "instrument_id": record.get("instrument_id"),
                    "nautilus_strategy_id": record.get("nautilus_strategy_id"),
                    "ok": bool(kill.get("ok")),
                    "steps": kill.get("steps") or [],
                    "errors": kill.get("errors") or [],
                    **{key: int(kill.get(key) or 0) for key in totals},
                }
            )
        return {
            "deployment_id": deployment_id,
            "kill_id": request["kill_id"],
            "requested_at": request["requested_at"],
            "finished_at": finished or None,
            "ok": bool(instances) and all(i["ok"] for i in instances),
            **totals,
            "errors": errors,
            "instances": instances,
        }

    def _kill_from_audit(self, deployment_id: str) -> dict[str, Any]:
        """
        The report of a kill that was already finalised (the audit log keeps it).
        """
        for entry in self.db.list_audit(1000):
            detail = entry.get("detail") or {}
            if entry.get("action") == "kill" and detail.get("deployment") == deployment_id:
                return {"state": "done", **{k: v for k, v in detail.items() if k != "deployment"}}
        return {"state": "none"}

    def finalize_kills(self, node_status: dict[str, Any] | None) -> list[str]:
        """
        Finalise every kill the node has finished (the client that asked may be gone). Never raises.
        """
        done: list[str] = []
        self._finish_rows()
        self._remove_ended_files()
        for request in manifest_lib.list_kill_requests(self.dir):
            try:
                if self.kill_progress(request["deployment_id"], node_status)["state"] == "done":
                    done.append(request["deployment_id"])
            except DeployError:  # no row (an older database is back)
                if self._manifest_gone(request["deployment_id"]):
                    self._drop_kill_request(request["deployment_id"])
            except Exception:
                continue
        return done

    def _unlisted_manifest(
        self, deployment_id: str, node_status: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """
        The manifest of an id without any row that the node reads (None: the id has a row, or there is
        no manifest of it). An unreadable one gives an empty document.
        """
        if not manifest_lib.DEPLOYMENT_ID_RE.fullmatch(deployment_id):
            return None
        if self._has_row(deployment_id):
            return None
        path = manifest_lib.deployment_path(self.dir, deployment_id)
        if path.exists():
            entry = manifest_lib.read_deployment_file(path, deployment_id)
            return (entry.manifest if entry else None) or {}
        try:
            if self._legacy_id() != deployment_id:
                return None
            return json.loads(manifest_lib.manifest_path(self.dir).read_text())
        except OSError as exc:  # what the node reports as running can be stopped all the same
            log.error("active.json could not be read: %s", exc)
            return {} if any(u["id"] == deployment_id for u in self.unlisted(node_status)) else None

    def _stop_target(self, req: StopRequest, deployment_id: str | None) -> dict[str, Any] | None:
        """
        The deployment a stop / flatten acts on. The single engine has one active deployment. With
        the multi engine the id names it; without an id exactly one active deployment is acceptable
        (the old endpoint) and several are refused as ambiguous.
        """
        if self.engine != "multi":
            # with two active rows (a replacement not finished) the one active.json runs
            runs = self._legacy_id_unless_unreadable()
            row = self.db.one(
                "SELECT * FROM deployments WHERE id=? AND state='active' AND node=?",
                (runs, self.node),
            )
            return self._public(row) if row else self.current()
        if deployment_id is not None:
            row = self.db.one(
                "SELECT * FROM deployments WHERE id=? AND state='active' AND node=?",
                (deployment_id, self.node),
            )
            if row is None:
                raise DeployError(404, "not_active", "no active deployment with this id")
            return self._public(row)
        active = self.active()
        if len(active) > 1:
            raise DeployError(
                409,
                "deployment_id_required",
                f"{len(active)} deployments are active: name the one to stop "
                "(POST /api/deployments/<id>/stop), or stop all of them with all=true",
                {"active": [{"id": r["id"], "instrument_id": r["instrument_id"]} for r in active]},
            )
        return active[0] if active else None

    def stop_all(
        self,
        reason: str | None,
        node_status: dict[str, Any] | None = None,
        open_positions: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Stop every active deployment (a mode switch, "stop everything"); the results are those of
        `stop` per deployment. The single engine stops its one deployment.
        """
        rows = self.active() if self.engine == "multi" else []
        if not rows:
            return [self.stop(StopRequest(reason=reason), node_status, open_positions)]
        results: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for row in rows:
            try:
                results.append(
                    self.stop(StopRequest(reason=reason), node_status, open_positions, row["id"])
                )
            except DeployError as exc:
                if exc.code != "disk_write_failed":
                    raise
                failed.append(row)
        if failed:
            names = ", ".join(f"{r['label']} ({', '.join(r['instruments'])})" for r in failed)
            raise DeployError(
                503,
                "disk_write_failed",
                f"{NOT_WRITTEN} Not stopped: {names}.",
                {
                    "failed": [r["id"] for r in failed],
                    "stopped": [r["stop_id"] for r in results],
                },
            )
        return results

    def stop(
        self,
        req: StopRequest,
        node_status: dict[str, Any] | None = None,
        open_positions: dict[str, Any] | None = None,
        deployment_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            return self._stop(req, node_status, open_positions, deployment_id)
        except (sqlite3.Error, OSError) as exc:
            message = FLATTEN_NOT_WRITTEN if req.flatten else STOP_NOT_WRITTEN
            raise _not_written(exc, message) from exc

    def _stop(
        self,
        req: StopRequest,
        node_status: dict[str, Any] | None,
        open_positions: dict[str, Any] | None,
        deployment_id: str | None,
    ) -> dict[str, Any]:
        """
        Stop a deployment: publish a stop manifest (single engine: the node returns to
        data/account-only behaviour) or remove the deployment's manifest (multi engine: the node
        removes just that strategy), or with `flatten` redeploy it in flatten-only mode.

        Stops are NOT exchange-native orders: stop loss / take profit live inside the strategy, so
        after a stop open positions have no protection at all. The response says so.
        """
        reason = req.reason
        if req.all and req.flatten:
            raise DeployError(
                409,
                "invalid_stop",
                "all=true and flatten=true cannot be combined: flatten one deployment by id "
                "(POST /api/deployments/<id>/stop with flatten=true); all=true only stops",
            )
        if req.all:
            results = self.stop_all(reason, node_status, open_positions)
            out_all = {"stopped": True, "all": True, "results": results, "count": len(results)}
            warnings = [w for r in results for w in r.get("engine_warnings") or []]
            if OLD_FILE_SET_ASIDE in warnings:  # then nothing can be started from the old file
                warnings = [w for w in warnings if w != OLD_FILE_UNREADABLE]
            if warnings:
                out_all["engine_warnings"] = list(dict.fromkeys(warnings))
            if any(r.get("note") == STOPPED_NOT_RECORDED for r in results):
                out_all["note"] = STOPPED_NOT_RECORDED
            return out_all
        multi = self.engine == "multi"
        if req.flatten:
            self._finish_rows()  # not at a plain Stop: Stop all must find both rows
        doc = None if deployment_id is None else self._unlisted_manifest(deployment_id, node_status)
        unlisted = doc is not None
        if deployment_id is not None and not unlisted and not self._has_row(deployment_id):
            raise DeployError(404, "not_active", "no active deployment with this id")
        active = None if unlisted else self._stop_target(req, deployment_id)
        positions = open_positions or {}
        warning = None
        unprotected = (
            "Stop loss / take profit are checks inside the strategy, not exchange orders: "
            "after a stop any open position is UNPROTECTED. "
        )
        if active and active["places_orders"] and not active["dry_run"]:
            warning = unprotected + "Use flatten=true to close it first."
        elif unlisted and not doc.get("dry_run"):
            if (doc.get("strategy") or {}).get("places_orders", True):  # unknown: warn
                warning = unprotected + "Close it on Bybit."
        if req.flatten:
            if not active or not active["places_orders"] or active["dry_run"]:
                raise DeployError(
                    409,
                    "nothing_to_flatten",
                    "flatten needs an active order-placing deployment (not a dry run)",
                )
            result = self.deploy(
                DeployRequest(
                    strategy_id=active["strategy_id"],
                    version=active["strategy_version"],
                    code_sha256=active["code_sha256"],
                    environment=active["environment"],
                    instrument_id=active["instrument_id"],
                    instrument_ids=active["instruments"]
                    if len(active["instruments"]) > 1
                    else None,
                    risk_by_instrument=active.get("risk_by_instrument") or None,
                    risk=RiskLimits(**active["risk"]),
                    flatten_only=True,
                    sizing_leverage=float(active.get("sizing_leverage") or 1.0),
                    inputs=dict(active.get("inputs") or {}),
                    label=active.get("label"),
                ),
                node_status,
                reuse_stored=True,
                replaces=active["id"] if multi else None,
                order=True,
            )
            self._audit(
                "flatten",
                {
                    "flattened_deployment": active["id"],
                    "new_deployment": result["deployment"]["id"],
                    "open_positions": positions,
                },
                order=True,
            )
            return {
                "stopped": False,
                "flattening": True,
                "deployment": result["deployment"],
                "open_positions": positions,
                "note": (
                    "the node swaps the strategy for a flatten-only one (no node restart), closes "
                    "the positions and enters nothing; stop it once they are flat"
                    if multi
                    else "the node restarts into flatten-only mode, closes the positions and enters "
                    "nothing; call stop again once they are flat"
                ),
            }
        sha = None
        old_file = None  # what to say about an `active.json` that cannot be read
        removed_files: list[str] = []
        # (the single engine's own active.json is stopped by a stop manifest, further down)
        # single engine with an unreadable active.json: the stop manifest below replaces it
        if unlisted and (
            multi or self._legacy_id_unless_unreadable(deployment_id) != deployment_id
        ):
            stop_id = deployment_id
            chain = self._replaces_chain(stop_id)
            self._remove_file(stop_id, stopping=True)
            recorded = True
            if multi:
                old_file = self._set_old_file_aside(chain, node_status)
            if self._manifest_gone(stop_id):
                self._drop_kill_request(stop_id)
        elif multi:
            if active is None:
                return {
                    "stopped": True,
                    "stop_id": None,
                    "was_active": None,
                    "open_positions": positions,
                }
            stop_id = active["id"]
            # the file first: removing it needs no space, and the page never says "stopped" while the
            # node still has it
            chain = self._replaces_chain(stop_id)
            self._remove_file(stop_id, stopping=True)
            recorded = self._record_stop(reason, [stop_id])
            old_file = self._set_old_file_aside(chain, node_status)
            with contextlib.suppress(OSError):
                self._close_incomplete_kill(stop_id, node_status)
            self._remove_ended_files()
            self._remove_flatten_leftovers(active["instruments"])
        else:
            stop_id = new_id()
            manifest = {
                "version": manifest_lib.MANIFEST_VERSION,
                "action": "stop",
                "deployment_id": stop_id,
                "created_at": _utc_now(),
                "requested_by": "platform-api",
                "reason": reason or "stopped from the platform",
            }
            # the stop manifest first, then the rows
            before = [r["id"] for r in self.active()]
            try:
                sha = self._put(manifest)
            except OSError as exc:
                # a full disk: without active.json the node runs no strategy, and removing needs no space
                log.error("the stop manifest could not be written: %s", exc)
                manifest_lib.manifest_path(self.dir).unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    sha = self._put(manifest)
            recorded = self._record_stop(reason, before)
            # a node still running the multi engine (rollback with files left in active/, or only one
            # service recreated) ignores active.json: remove its per-deployment files too
            for path in manifest_lib.list_deployment_files(self.dir):
                try:
                    path.unlink()
                    removed_files.append(path.name)
                except OSError:
                    pass
        self._audit(
            "stop",
            {
                "stop_id": stop_id,
                "stopped_deployment": active["id"]
                if active
                else (deployment_id if unlisted else None),
                "reason": reason,
                "open_positions": positions,
                "manifest_sha256": sha,
            },
            order=True,
        )
        out: dict[str, Any] = {
            "stopped": True,
            "stop_id": stop_id,
            "was_active": active,
            "open_positions": positions,
        }
        if warning and (positions.get("count") or positions.get("count") is None):
            out["warning"] = warning
        if not recorded:
            out["note"] = STOPPED_NOT_RECORDED
        notes = [old_file] if old_file else []
        if removed_files:
            notes.append(
                "removed leftover multi-engine manifest file(s) so a multi-engine node also stops: "
                + ", ".join(removed_files)
            )
        node_engine = (node_status or {}).get("engine") if node_status else None
        if node_status and (node_engine or "single") != self.engine:
            notes.append(
                f"engine_mismatch: the API runs {self.engine!r} but the node reports "
                f"{node_engine or 'single'!r}; check that the strategy really stopped on the node"
            )
        if notes:
            out["engine_warnings"] = notes
        return out


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


utc_now = _utc_now


def _iso(epoch: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(float(epoch), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
