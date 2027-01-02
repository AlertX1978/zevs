"""
Settings: active mode, Demo (paper) account, Bybit API keys.

What lives where
----------------
* `settings.json` (volume `platform_deployments`, written here, read by the node): the active mode
  (`demo` = local paper trading, `testnet`, `mainnet`), the paper account configuration and epoch,
  and the key revision counters. NO secrets. The node's supervisor restarts the node when the part
  that matters to it changes (see `node/runtime_settings.py::effective_fingerprint`).
  Patch D25: it also holds the deployment engine (`deployment_engine`, "single" | "multi"), which wins
  over `DEPLOYMENT_ENGINE` of the environment (that one is only the default).
* `exchange-keys.v1` (volume `platform_secrets`, read-write here, read-only in the node): the Bybit
  API key pairs of testnet and mainnet, Fernet-encrypted with a key derived from
  `PLATFORM_SECRETS_KEY`. There is NO function in this module (or endpoint) that returns a key or a
  secret: the only outputs are ``set``, the last four characters of the API key and the save time.
  The key pair is decrypted in memory only for the explicit "Test connection" call.

Everything that changes state is audited with the environment and the last four characters only.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from . import bybit_check, key_fingerprint, manifest, nodes, runtime_settings, secretstore
from .compiler import kronos
from .config import Config
from .db import Database, new_id
from .deployments import DeployError, DeploymentService, StopRequest, _utc_now

MAINNET_PHRASE = manifest.MAINNET_PHRASE
ENGINE_CONFIRM_WORD = "SWITCH"  # typed to switch the deployment engine while the mode is mainnet
ENGINE_MEANINGS = {
    "single": (
        "One deployment at a time (one active.json). Any deploy, stop or change restarts the node. "
        "The strategy is always GraphStrategy-001."
    ),
    "multi": (
        "Several deployments at once, one manifest file each, added and removed in the running node "
        "without a restart. Each runs as GraphStrategy-<slot> (the slot is derived from its coin)."
    ),
}
# Patch D62a: what the old mode switch answers once the paper node and the mainnet node are separate
MODE_MOVED_MESSAGE = (
    "The paper node cannot change to {mode} any more: it runs Demo (paper) only. Real-money trading "
    "runs on its own node. Start the mainnet node and deploy with the environment {mode_lower} "
    "(Deploy target). Nothing was changed."
)
# The legacy `.env` line (Patch D70: still honoured by the node, no longer something the owner has to edit)
MAINNET_GATE_VARIABLE = "BYBIT_MAINNET_CONFIRM"
MAINNET_GATE_VALUE = "I_UNDERSTAND_REAL_FUNDS"
MAINNET_GATE_STEPS = (
    "Save the mainnet API keys in Settings (password and the typed phrase).",
    "Turn on Real-money trading in Settings. It is one click and nothing is typed.",
    "Deploy with the Mainnet target. The switch places no order by itself.",
)
MAINNET_OFF_REFUSED = (
    "Real-money trading cannot be turned off while an order-placing mainnet deployment is active "
    "({names}). Stop {them} first. Nothing was changed."
)
NODE_STATUS_MAX_AGE_SECS = 30
TEST_MIN_INTERVAL_SECS = 10.0
TEST_MAX_PER_HOUR = 12
FORBIDDEN_AUDIT_KEYS = frozenset(
    {"api_key", "api_secret", "secret", "password", "token", "authorization", "key"}
)

PAPER_SEMANTICS = (
    "Demo is local paper trading: live Bybit public market data, simulated fills (sandbox matching "
    "engine) against the live best bid/ask, Bybit's default fees (0.055 % taker, 0.02 % maker). "
    "No API keys are needed and no exchange order is ever sent.",
    "The paper account carries over across node restarts (deploy, stop, mode change): it restarts "
    "with its last equity. Positions open at a restart are closed at the last known mark price "
    "(their PnL is credited, no fee) and open orders are discarded.",
    "The starting balance and leverage apply when the paper account is created or reset; "
    "'Reset paper account' discards the account and starts a new one with the configured balance.",
)


def audit_safe(detail: dict[str, Any]) -> dict[str, Any]:
    """
    Guard for audit entries: refuses anything that looks like secret material by key name.
    """
    for key in detail:
        if key.lower() in FORBIDDEN_AUDIT_KEYS:
            raise ValueError(f"audit detail must not contain {key!r}")
    return detail


class SettingsService:
    """
    Reads and changes the runtime settings and the key stores. Not thread-safe by itself: the
    routes serialise mutations with `lock`.
    """

    def __init__(self, db: Database, cfg: Config, deployments: DeploymentService) -> None:
        self.db = db
        self.cfg = cfg
        self.deployments = deployments
        self.lock = threading.RLock()
        # Patch D62a: the second node (real money). The service and its folder are wired by `build`; None
        # = no second node is configured (the API then behaves as before the patch).
        self.mainnet: DeploymentService | None = None
        self.mainnet_dir: Any = None
        self.mainnet_environment = "mainnet"
        self.mirror_error: str | None = None
        self.exchange: secretstore.SecretStore | None = None
        self.store_error: str | None = None
        self._last_tests: dict[str, dict[str, Any]] = {}
        self._test_times: dict[str, list[float]] = {}
        self._key_changes: dict[str, int] = {}
        self._init_stores()

    # ---- start-up --------------------------------------------------------------------------
    def _init_stores(self) -> None:
        if not self.cfg.secrets_keys:
            self.store_error = "PLATFORM_SECRETS_KEY is not configured"
            return
        try:
            self.cfg.secrets_dir.mkdir(parents=True, exist_ok=True)
            self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
            self.exchange = secretstore.SecretStore(
                self.cfg.secrets_dir / secretstore.EXCHANGE_FILE,
                self.cfg.secrets_keys,
                secretstore.PURPOSE_EXCHANGE,
                writable=True,
            )
            self.exchange.rotate_if_needed()
            self.exchange.entries()  # fails now (not on first use) if the key does not fit the file
        except (secretstore.StoreError, OSError) as exc:
            self.store_error = str(exc)
            return
        self._note_key()

    def _note_key(self) -> None:
        """For the installer: a mark of the master key that opens the stored exchange keys."""
        try:
            key_fingerprint.note(self.cfg.data_dir, self.exchange, self.cfg.secrets_keys[0])
        except (secretstore.StoreError, OSError) as exc:
            logging.getLogger("platform").warning(
                "could not note the key fingerprint: %s", type(exc).__name__
            )

    # ---- first start / migration -------------------------------------------------------------
    def seed_decision(self, status: dict[str, Any] | None) -> str | None:
        """
        The mode to create `settings.json` with when it does not exist, or None when it cannot be
        decided safely yet (then nothing is created and the UI asks the user to choose).

        An upgrade must never silently move a node that runs a REAL environment to paper (the
        active deployment and its open positions would be orphaned): the evidence is the node's
        own legacy mode (`mode_source == "env"`) and the active deployment in the database.
        Mainnet is seeded only when the machine-level gate is visibly set.
        """
        available = self.node_available(status)
        source = (status or {}).get("mode_source") if available else None
        if available and source is None:
            return None  # the node has not reported its mode yet (just restarted): wait
        current = self.deployments.current()
        deployment_env = (
            current["environment"]
            if current and current["environment"] in runtime_settings.REAL_MODES
            else None
        )
        if available and source == "env":
            env = (status or {}).get("environment")
            candidate = env if env in runtime_settings.REAL_MODES else "demo"
        elif deployment_env:
            candidate = deployment_env
        elif available:
            candidate = "demo"
        else:
            return None
        if candidate == "mainnet" and not (available and runtime_settings.status_gate_open(status)):
            return None
        return candidate

    def try_initialize(self, status: dict[str, Any] | None) -> bool:
        """
        Create `settings.json` if it is missing and the starting mode can be decided safely.
        """
        with self.lock:
            try:
                if runtime_settings.read_settings(self.cfg.deploy_dir) is not None:
                    return False
            except runtime_settings.SettingsFileError:
                return False  # a broken file is left alone (see `repair`)
            mode = self.seed_decision(status)
            if mode is None:
                return False
            self.initialize(mode, reason="first start / migration")
            return True

    def initialize(self, mode: str, *, reason: str = "") -> dict[str, Any]:
        """
        Write a fresh settings document with `mode` (no checks: callers decide).
        """
        doc = runtime_settings.default_settings(new_id(), _utc_now())
        doc["mode"] = mode
        self._write(doc)
        self._audit("settings_init", {"mode": mode, "reason": reason})
        return doc

    # ---- low level ---------------------------------------------------------------------------
    def read_optional(self) -> dict[str, Any] | None:
        """
        The validated settings document, or None when `settings.json` does not exist yet (the
        node then runs its legacy .env mode and the user still has to choose).
        """
        try:
            loaded = runtime_settings.read_settings(self.cfg.deploy_dir)
        except runtime_settings.SettingsFileError as exc:
            raise DeployError(
                500, "settings_unreadable", f"settings.json is unusable: {exc}"
            ) from None
        return loaded[0] if loaded else None

    def read(self) -> dict[str, Any]:
        """
        The settings document; `409 mode_not_chosen` while none exists (migration pending).
        """
        doc = self.read_optional()
        if doc is None:
            raise DeployError(
                409,
                "mode_not_chosen",
                "the platform mode has not been chosen yet: choose Demo, Testnet or Mainnet in "
                "Settings first (the node keeps running its .env mode until then)",
            )
        return doc

    def current_mode(self) -> str | None:
        """
        The active mode, or None when the settings do not exist (legacy behaviour).
        """
        doc = self.read_optional()
        return doc["mode"] if doc else None

    def engine_state(self) -> tuple[str, str]:
        """
        The deployment engine in force and where it comes from ``(engine, source)``: the settings
        value wins, `DEPLOYMENT_ENGINE` of the environment is the default when the settings name
        none, and `DEPLOYMENT_ENGINE_FROM_ENV=true` makes the environment win (source "env_locked").
        An unreadable settings file counts as "no value". Read from the file on every call.
        """
        try:
            doc = self.read_optional()
        except DeployError:
            doc = None
        engine, source = runtime_settings.resolve_engine(
            doc, self.cfg.deployment_engine, locked=self.cfg.engine_from_env
        )
        return engine or self.cfg.deployment_engine, source

    def current_engine(self) -> str:
        """
        The deployment engine in force (what `DeploymentService.engine` returns).
        """
        return self.engine_state()[0]

    def paper_leverage(self) -> int | None:
        """
        The paper account leverage from the settings, None when there are no settings.
        """
        doc = self.read_optional()
        return int(doc["paper"]["leverage"]) if doc else None

    def second_intervals(self, instrument_id: str) -> tuple[str, ...]:
        """
        The stored second-candle intervals enabled for `instrument_id` (Settings -> Market data);
        all of them while the section is missing. Patch 1.1b uses it to check second-candle
        strategies before they are deployed.
        """
        doc = self.read_optional()
        return runtime_settings.second_intervals_for((doc or {}).get("market_data"), instrument_id)

    def paper_balance(self) -> float | None:
        """
        The configured paper starting balance, None when there are no settings.
        """
        doc = self.read_optional()
        return float(doc["paper"]["starting_balance"]) if doc else None

    def repair(self, *, actor_client: str = "") -> dict[str, Any]:
        """
        Replace an unreadable `settings.json` by the Demo defaults (the node runs paper meanwhile).
        """
        with self.lock:
            doc = runtime_settings.default_settings(new_id(), _utc_now())
            self._write(doc)
            self._audit("settings_repair", {"mode": "demo", "client": actor_client})
        return {"repaired": True, "mode": "demo"}

    def _write(self, doc: dict[str, Any]) -> str:
        doc = {**doc, "updated_at": _utc_now(), "updated_by": "platform-api"}
        digest = runtime_settings.write_settings(self.cfg.deploy_dir, doc)
        self.sync_mainnet(doc)
        return digest

    def sync_mainnet(self, doc: dict[str, Any] | None = None) -> bool:
        """
        Patch D62a: keep the mainnet node's own `settings.json` in step with the platform settings (see
        `nodes.mainnet_settings_document`). Never raises: a problem with the mainnet folder must not
        stop a change on the demo side; it is kept in `mirror_error` and shown in the node status.
        Returns True when the file was written.
        """
        if self.mainnet_dir is None:
            return False
        try:
            main = doc if doc is not None else self.read_optional()
            written = nodes.sync_mainnet_settings(self.mainnet_dir, main, self.mainnet_environment)
            self.mirror_error = None
            return written
        except Exception as exc:
            self.mirror_error = f"the mainnet node's settings could not be written: {exc}"
            return False

    def refuse_real_mode(self, mode: str) -> None:
        """
        Patch D62a: once the API knows a second node, the paper node can never be switched to a real
        environment (the old global mode would otherwise make a second path to the same account).
        """
        if self.deployments.demo_only and mode in runtime_settings.REAL_MODES:
            raise DeployError(
                409,
                "mode_moved_to_mainnet_node",
                MODE_MOVED_MESSAGE.format(mode=mode.upper(), mode_lower=mode),
                {"mode": mode, "node": "demo"},
            )

    # ---- real-money trading switch (Patch D70) ------------------------------------------------
    def mainnet_switch_state(self) -> tuple[bool, str | None]:
        """
        The "Real-money trading" switch as stored in the mainnet node's `settings.json`: ``(on, error)``.
        Off (with an error text when the file is unusable) when there is no second node or no file.
        """
        if self.mainnet_dir is None:
            return False, None
        return nodes.mainnet_switch(self.mainnet_dir)

    def mainnet_order_deployments(self) -> list[dict[str, Any]]:
        """
        The active order-placing deployments that trade the real environment (the ones that make turning the
        switch off unsafe): the same test as the key rules (`_guard_key_change`).
        """
        both = [
            *self.deployments.active(),
            *(self.mainnet.active() if self.mainnet is not None else []),
        ]
        return [
            d
            for d in both
            if d["environment"] == "mainnet" and d["places_orders"] and not d["dry_run"]
        ]

    def mainnet_gate_view(
        self, mainnet_status: dict[str, Any] | None, now: float | None = None
    ) -> dict[str, Any]:
        """
        The gate part of `GET /api/settings` (`mainnet_gate`): whether the mainnet node's real-money gate is
        open and which source opened it, and the stored switch with what is still to happen. While the mainnet
        node publishes nothing, `set` is True only when the stored switch is on (it opens the gate as soon as the
        node runs) and unknown (None) otherwise.
        """
        on, error = self.mainnet_switch_state()
        configured = self.mainnet_dir is not None
        node = mainnet_status if self.node_available(mainnet_status, now) else None
        if node is not None:
            is_open: bool | None = runtime_settings.status_gate_open(node)
            source = node.get("mainnet_gate_source") if is_open else None
            if is_open and source not in ("env", "switch", "both"):
                source = "env"  # a node of older code reports only the yes / no
        else:
            is_open = True if on else None
            source = "switch" if on else None
        pending = bool(
            node is not None
            and ((on and not is_open) or (not on and is_open and source == "switch"))
        )
        blockers = self.mainnet_order_deployments()
        return {
            "set": is_open,
            "source": source,
            "switch": {
                "available": configured,
                "on": on,
                "error": error,
                "node_running": node is not None,
                # the switch and the node disagree: the node has not picked the change up yet (it restarts
                # its trading process for it), or it runs code that does not know the switch
                "pending": pending,
                "blocked_off_by": [
                    {"id": d["id"], "strategy_name": d.get("strategy_name")} for d in blockers
                ],
            },
        }

    def set_mainnet_trading(
        self,
        enabled: bool,
        mainnet_status: dict[str, Any] | None = None,
        *,
        actor_client: str = "",
    ) -> dict[str, Any]:
        """
        Turn the "Real-money trading" switch on or off (the caller has checked the session and the CSRF
        header). One click: no password, no phrase. It places no order and deploys nothing; it only lets
        the mainnet node use the mainnet keys saved in Settings. The mainnet node picks the change up
        through its supervisor (settings fingerprint), see `runtime_settings.effective_fingerprint`.

        409 `mainnet_node_unavailable`: no second node is configured. 409
        `mainnet_trading_deployments_active`: turning OFF while an order-placing mainnet deployment is active
        (nothing is stopped, paused or flattened by this call). 500 `mainnet_settings_unwritable`.
        Repeating the current value is a no-op without an audit entry.
        """
        if self.mainnet_dir is None or self.mainnet is None:
            raise DeployError(
                409,
                "mainnet_node_unavailable",
                "The mainnet node is not configured on this API, so there is nothing to switch. "
                "Nothing was changed.",
            )
        with self.lock:
            previous, _error = self.mainnet_switch_state()
            if previous == enabled:
                return self._switch_answer(False, enabled, previous, mainnet_status)
            if not enabled:
                blockers = self.mainnet_order_deployments()
                if blockers:
                    names = ", ".join(str(d.get("strategy_name") or d["id"]) for d in blockers)
                    raise DeployError(
                        409,
                        "mainnet_trading_deployments_active",
                        MAINNET_OFF_REFUSED.format(
                            names=names, them="them" if len(blockers) > 1 else "it"
                        ),
                        {
                            "deployments": [
                                {"id": d["id"], "strategy_name": d.get("strategy_name")}
                                for d in blockers
                            ]
                        },
                    )
            try:
                main = self.read_optional()
            except DeployError:
                main = None
            detail = {"from": previous, "to": enabled, "client": actor_client}
            # Patch D70 round 2: the audit row comes FIRST. If it cannot be written the route answers 500 and
            # the file is not touched; if the file then cannot be written a "failed" row says so.
            self._audit("settings_mainnet_trading", detail)
            try:
                nodes.write_mainnet_switch(
                    self.mainnet_dir, main, self.mainnet_environment, enabled
                )
            except (OSError, runtime_settings.SettingsFileError, ValueError):
                try:
                    self._audit("settings_mainnet_trading_failed", detail)
                except Exception:  # the answer below matters more than a second row
                    pass
                raise DeployError(
                    500,
                    "mainnet_settings_unwritable",
                    "The mainnet node's settings could not be written. Nothing was changed.",
                ) from None
            self.mirror_error = None
            return self._switch_answer(True, enabled, previous, mainnet_status)

    def _switch_answer(
        self, changed: bool, enabled: bool, previous: bool, status: dict[str, Any] | None
    ) -> dict[str, Any]:
        """
        The answer of `set_mainnet_trading`: what changed and what the owner should expect.
        """
        env_open = (
            self.node_available(status)
            and runtime_settings.status_gate_open(status)
            and (status or {}).get("mainnet_gate_source") == "env"
        )
        return {
            "changed": changed,
            "enabled": enabled,
            "previous": previous,
            # the node restarts its trading process when the gate really changes; with the old `.env` line
            # already open nothing changes for it
            "node_restarts": bool(
                changed and not env_open and self.mainnet_environment == "mainnet"
            ),
        }

    def _audit(self, action: str, detail: dict[str, Any]) -> None:
        self.deployments.record(action, audit_safe(detail))

    def require_store(self) -> secretstore.SecretStore:
        if self.exchange is None or self.store_error:
            raise DeployError(
                503,
                "secrets_unavailable",
                "the encrypted key store is unavailable: "
                f"{self.store_error or 'PLATFORM_SECRETS_KEY is not configured'}",
            )
        return self.exchange

    # ---- queries -------------------------------------------------------------------------------
    @staticmethod
    def node_available(status: dict[str, Any] | None, now: float | None = None) -> bool:
        if not status or "ts" not in status:
            return False
        return (time.time() if now is None else now) - float(
            status["ts"]
        ) <= NODE_STATUS_MAX_AGE_SECS

    def key_status(self, status: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        """
        Per real environment: ``set``, ``last4``, ``saved_at``, ``source`` (store | env | None).
        """
        stored: dict[str, dict[str, Any]] = {}
        if self.exchange is not None and not self.store_error:
            try:
                stored = self.exchange.public_status()
            except secretstore.StoreError as exc:
                self.store_error = str(exc)
        sources = (status or {}).get("key_sources") or {}
        out: dict[str, dict[str, Any]] = {}
        for env in runtime_settings.REAL_MODES:
            if env in stored:
                out[env] = {**stored[env], "source": "store", "tested": self._last_tests.get(env)}
            elif sources.get(env) == "env":
                out[env] = {
                    "set": True,
                    "last4": None,
                    "saved_at": None,
                    "source": "env",
                    "tested": self._last_tests.get(env),
                }
            else:
                out[env] = {
                    "set": False,
                    "last4": None,
                    "saved_at": None,
                    "source": None,
                    "tested": None,
                }
        return out

    def view(
        self,
        status: dict[str, Any] | None,
        stored_paper: dict[str, Any] | None = None,
        now: float | None = None,
        positions: dict[str, Any] | None = None,
        mainnet_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        The `GET /api/settings` document. Contains no key material. `mainnet_status` (Patch D70) is the
        status of the mainnet node, which tells whether the real-money gate is open there.
        """
        stored_doc = self.read_optional()
        pending = stored_doc is None
        doc = stored_doc or runtime_settings.default_settings("not-initialised", "")
        available = self.node_available(status, now)
        st = status if available else None
        running = (st or {}).get("environment") if st else None
        source = (st or {}).get("mode_source") if st else None
        paper_doc = doc["paper"]
        live_account = (st or {}).get("account") if st else None
        account: dict[str, Any] | None = None
        if st and st.get("paper") and live_account and live_account.get("paper"):
            account = {**live_account, "source": "live"}
        elif stored_paper and stored_paper.get("epoch") == paper_doc["epoch"]:
            account = {**stored_paper, "source": "stored"}
        if account is not None:
            account["epoch_matches"] = account.get("epoch") == paper_doc["epoch"]
        # one node only (no second node configured): the one node's status is the only one there is
        gate = self.mainnet_gate_view(mainnet_status if self.mainnet_dir is not None else st, now)
        real_account = None
        if st and not st.get("paper") and live_account and not live_account.get("paper"):
            real_account = live_account
        return {
            "mode": {
                "selected": None if pending else doc["mode"],
                "migration_pending": pending,
                "running": running,
                "running_paper": bool((st or {}).get("paper")) if st else None,
                "applied": bool(st)
                and not pending
                and running == doc["mode"]
                and source == "platform",
                "source": source,
                "locked": source == "env" and (st or {}).get("legacy_reason") == "forced",
                "locked_reason": (
                    "the node ignores the platform settings: its mode comes from BYBIT_ENVIRONMENT "
                    "in .env (legacy configuration)"
                    if source == "env" and (st or {}).get("legacy_reason") == "forced"
                    else None
                ),
                "node_available": available,
                "notice": (st or {}).get("mode_notice") if st else None,
                "updated_at": doc["updated_at"],
                # Patch D62a: true once a second node exists: the paper node refuses testnet / mainnet
                "demo_only": self.deployments.demo_only,
            },
            "mainnet_gate": {
                **gate,
                # the legacy `.env` line (still honoured by the node; nothing to do by hand any more)
                "variable": MAINNET_GATE_VARIABLE,
                "required_value": MAINNET_GATE_VALUE,
                "steps": list(MAINNET_GATE_STEPS),
                "phrase_required": MAINNET_PHRASE,
            },
            "paper": {
                "starting_balance": paper_doc["starting_balance"],
                "leverage": paper_doc["leverage"],
                "currency": runtime_settings.PAPER_CURRENCY,
                "account_id": runtime_settings.PAPER_ACCOUNT_ID,
                "epoch": paper_doc["epoch"],
                "reset_at": paper_doc["reset_at"],
                "running_with": (st or {}).get("paper_info") if st else None,
                "account": account,
                "semantics": list(PAPER_SEMANTICS),
                "limits": {
                    "min_balance": runtime_settings.MIN_STARTING_BALANCE,
                    "max_balance": runtime_settings.MAX_STARTING_BALANCE,
                    "max_leverage": runtime_settings.MAX_LEVERAGE,
                },
            },
            "switch": self.switch_info(None if pending else doc["mode"], positions),
            "engine": self.engine_view(status, positions, now),
            "keys": self.key_status(st),
            "exchange_account": real_account,
            "secrets_store": {"ok": self.store_error is None, "error": self.store_error},
            "node": {
                "available": available,
                "age_seconds": None
                if not status
                else round(time.time() - float(status.get("ts", 0)), 1),
                "state": ((status or {}).get("node") or {}).get("state"),
            },
        }

    # ---- mode ------------------------------------------------------------------------------
    def _real_orders_deployment(self) -> dict[str, Any] | None:
        """
        An active deployment that places REAL orders (testnet / mainnet, not a dry run): the first of
        them with the multi engine (Patch 3.0; all active deployments share the active mode).
        """
        for current in self.deployments.active():
            if (
                current["environment"] in runtime_settings.REAL_MODES
                and current["places_orders"]
                and not current["dry_run"]
            ):
                return current
        return None

    def requirements(self, target: str | None, positions: dict[str, Any] | None) -> dict[str, Any]:
        """
        What a switch to `target` needs besides the session: the platform password (target mainnet,
        leaving mainnet, or stopping an order-placing testnet/mainnet deployment) and the
        acknowledgement that open positions stay open and unprotected.
        """
        doc = self.read_optional()
        mode = doc["mode"] if doc else None
        stops = any(target is None or d["environment"] != target for d in self.deployments.active())
        real_orders = self._real_orders_deployment()
        stops_real_orders = bool(real_orders) and (
            target is None or real_orders["environment"] != target
        )
        count = (positions or {}).get("count")
        reasons: list[str] = []
        if target == "mainnet":
            reasons.append("switching to mainnet")
        if mode == "mainnet" and target != "mainnet":
            reasons.append("leaving mainnet")
        if stops_real_orders:
            reasons.append("an order-placing testnet/mainnet deployment would be stopped")
        return {
            "password_required": bool(reasons),
            "reason": "; ".join(reasons) or None,
            "stops_deployment": stops,
            "ack_required": stops_real_orders and (count is None or count > 0),
        }

    def switch_info(self, mode: str | None, positions: dict[str, Any] | None) -> dict[str, Any]:
        """
        The `switch` part of the settings view: whether leaving the current mode needs the password.
        """
        need = self.requirements(None, positions)
        current = self.deployments.current()
        leaving_mainnet = mode == "mainnet"
        return {
            "password_required": leaving_mainnet or need["password_required"],
            "reason": "leaving mainnet"
            if leaving_mainnet and not need["reason"]
            else need["reason"],
            "active_deployment": None
            if current is None
            else {
                "id": current["id"],
                "strategy_name": current["strategy_name"],
                "environment": current["environment"],
                "places_orders": bool(current["places_orders"]),
                "dry_run": bool(current["dry_run"]),
            },
            "open_positions": positions or {"count": None, "ids": [], "source": "unavailable"},
        }

    def set_mode(
        self,
        mode: str,
        status: dict[str, Any] | None,
        positions: dict[str, Any],
        *,
        actor_client: str = "",
        acknowledge_open_positions: bool = False,
    ) -> dict[str, Any]:
        """
        Switch the active mode (password/phrase checks are done by the caller).

        An active deployment of ANOTHER environment is stopped first (a deployment never follows a
        mode change); a deployment that already targets `mode` is kept (Patch D63: it loads again by
        itself after the restart, no confirmation). If that would leave positions of an
        order-placing testnet/mainnet deployment open (or unknown), the caller must acknowledge
        it (`409 open_positions_ack_required`; flatten first via Stop & flatten). Then the settings
        are published and the node restarts into the new mode.
        """
        if mode not in runtime_settings.MODES:
            raise DeployError(
                422, "bad_mode", f"mode must be one of {', '.join(runtime_settings.MODES)}"
            )
        self.refuse_real_mode(mode)
        with self.lock:
            doc = self.read_optional()
            previous = doc["mode"] if doc else None
            if doc is None:
                doc = runtime_settings.default_settings(new_id(), _utc_now())
            if previous == mode:
                return {"changed": False, "mode": mode, "deployment_stopped": False}
            if (
                status
                and status.get("mode_source") == "env"
                and status.get("legacy_reason") == "forced"
                and self.node_available(status)
            ):
                raise DeployError(
                    409,
                    "mode_locked",
                    "the node takes its mode from BYBIT_ENVIRONMENT in .env (legacy "
                    "configuration), so the platform cannot change it",
                )
            warnings: list[str] = []
            if mode == "mainnet":
                if not self.node_available(status):
                    raise DeployError(
                        503,
                        "node_status_unavailable",
                        "the node is not publishing its status; refusing to switch to mainnet blind",
                    )
                assert status is not None
                if not runtime_settings.status_gate_open(status):
                    raise DeployError(
                        409,
                        "mainnet_env_gate",
                        "Real-money trading is off. Turn it on in Settings (Real-money trading) "
                        "first. Nothing was changed.",
                    )
                if not self.key_status(status)["mainnet"]["set"]:
                    warnings.append(
                        "no mainnet API keys are set: the node will run data-only on mainnet"
                    )
            elif mode == "testnet" and not self.key_status(status)["testnet"]["set"]:
                warnings.append(
                    "no testnet API keys are set: the node will run data-only on testnet"
                )
            stopped: dict[str, Any] | None = None
            stopped_all: list[dict[str, Any]] = []
            active_now = self.deployments.active()
            current = active_now[0] if active_now else None
            need = self.requirements(mode, positions)
            if need["ack_required"] and not acknowledge_open_positions:
                raise DeployError(
                    409,
                    "open_positions_ack_required",
                    "this stops an order-placing deployment while positions are (or may be) open "
                    "on the exchange; they would stay open and unprotected. Use Deploy -> Stop & "
                    "flatten first, or acknowledge it explicitly.",
                    {"open_positions": positions},
                )
            for dep in [d for d in active_now if d["environment"] != mode]:
                result = self.deployments.stop(
                    StopRequest(reason=f"mode changed from {previous} to {mode}"),
                    status,
                    positions,
                    dep["id"],
                )
                summary = {
                    "id": dep["id"],
                    "strategy_name": dep["strategy_name"],
                    "environment": dep["environment"],
                    "open_positions": result.get("open_positions"),
                    "warning": result.get("warning"),
                }
                warnings.extend(result.get("engine_warnings") or [])
                stopped_all.append(summary)
                stopped = stopped or summary
            doc["mode"] = mode
            self._write(doc)
            self._audit(
                "settings_mode",
                {
                    "from": previous,
                    "to": mode,
                    "deployment_stopped": stopped["id"] if stopped else None,
                    "acknowledged_open_positions": bool(need["ack_required"]),
                    "client": actor_client,
                },
            )
        return {
            "changed": True,
            "mode": mode,
            "previous": previous,
            "deployment_stopped": stopped,
            "deployments_stopped": stopped_all,
            "deployment_kept": None
            if current is None or stopped is not None
            else {"id": current["id"], "environment": current["environment"]},
            "warnings": warnings,
            "note": "the node restarts into the new mode (about 10-40 s); poll GET /api/settings",
        }

    # ---- deployment engine (Patch D25) --------------------------------------------------------
    def _engine_is_mainnet(self) -> bool:
        """
        Whether real money is in play: the active mode is mainnet or an active deployment targets it.
        """
        try:
            doc = self.read_optional()
        except DeployError:
            doc = None
        if doc and doc["mode"] == "mainnet":
            return True
        return any(d["environment"] == "mainnet" for d in self.deployments.active())

    def engine_requirements(self) -> dict[str, Any]:
        """
        What an engine switch needs besides the session: on mainnet the platform password and the typed
        word SWITCH. Never weaker than the mode switch.
        """
        mainnet = self._engine_is_mainnet()
        return {
            "password_required": mainnet,
            "confirm_word": ENGINE_CONFIRM_WORD if mainnet else None,
            "reason": "the mode is mainnet (or a mainnet deployment is active)"
            if mainnet
            else None,
        }

    @staticmethod
    def _engine_dep(d: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": d["id"],
            "label": d.get("label"),
            "strategy_name": d["strategy_name"],
            "environment": d["environment"],
            "places_orders": bool(d["places_orders"]),
            "dry_run": bool(d["dry_run"]),
            "instrument_count": d["instrument_count"],
        }

    def _uses_trained_model(self, deployment: dict[str, Any]) -> bool:
        row = self.deployments.db.get_version(
            deployment["strategy_id"], deployment["strategy_version"]
        )
        return row is not None and kronos.refused_model(json.loads(row["graph_json"])) is not None

    def engine_problems(
        self,
        target: str,
        status: dict[str, Any] | None,
        positions: dict[str, Any] | None,
        now: float | None = None,
    ) -> list[DeployError]:
        """
        Every reason the engine cannot be switched to `target` right now (empty = it can). The same
        list feeds the Settings card (blockers) and `set_engine` (which refuses with the first one).
        """
        problems: list[DeployError] = []
        engine, _ = self.engine_state()
        if self.cfg.engine_from_env:
            problems.append(
                DeployError(
                    409,
                    "engine_locked_by_env",
                    "DEPLOYMENT_ENGINE_FROM_ENV=true: the engine comes from .env, so it cannot "
                    "be switched here (remove that line and recreate node and platform-api)",
                )
            )
        if not self.node_available(status, now):
            problems.append(
                DeployError(
                    503,
                    "node_status_unavailable",
                    "the node is not publishing its status; refusing to switch the engine blind "
                    "(the account must be seen to be flat)",
                )
            )
            return problems
        assert status is not None
        node_engine = status.get("engine") or "single"
        node_state = (status.get("node") or {}).get("state")
        if node_engine != engine or node_state in (None, "starting", "stopping"):
            problems.append(
                DeployError(
                    409,
                    "engine_switch_in_progress",
                    f"the node is not running the {engine!r} engine yet (it reports {node_engine!r}, "
                    f"state {node_state or 'unknown'}): wait until the previous switch is applied",
                    {"api_engine": engine, "node_engine": node_engine},
                )
            )
        pos = positions or {}
        count = pos.get("count")
        orders = pos.get("orders_open")
        if count is None or orders is None or count > 0 or orders > 0:
            unknown = count is None or orders is None
            parts = []
            if count is None:
                parts.append("open positions: unknown")
            elif count > 0:
                parts.append(f"{count} open position(s)")
            if orders is None:
                parts.append("open orders: unknown")
            elif orders > 0:
                parts.append(f"{orders} open order(s)")
            hint = (
                "; the node does not report them, so flatness cannot be verified" if unknown else ""
            )
            problems.append(
                DeployError(
                    409,
                    "engine_switch_not_flat",
                    "the strategy id changes with the engine (GraphStrategy-001 <-> "
                    "GraphStrategy-<slot>), so a position or order opened under the old id would be "
                    f"orphaned. The account must be flat first: {', '.join(parts)}{hint}. Use "
                    "Deploy -> Stop & flatten, wait until nothing is open, then switch",
                    {
                        "open_positions": {"count": count, "ids": pos.get("ids", [])},
                        "open_orders": orders,
                        "unknown": unknown,
                    },
                )
            )
        active = self.deployments.active()
        if target == "single":
            trained = [d for d in active if self._uses_trained_model(d)]
            if trained:
                problems.append(
                    DeployError(
                        409,
                        "engine_switch_trained_model",
                        "This strategy uses a model you trained. It needs the deployment engine "
                        "Multi. Stop it first, then switch: "
                        + ", ".join(d["label"] or d["strategy_name"] for d in trained),
                        {"deployments": [self._engine_dep(d) for d in trained]},
                    )
                )
            if len(active) > 1:
                problems.append(
                    DeployError(
                        409,
                        "engine_switch_too_many_deployments",
                        f"the single engine runs one deployment, but {len(active)} are active; stop "
                        "all but one first: "
                        + ", ".join(d["label"] or d["strategy_name"] for d in active),
                        {"deployments": [self._engine_dep(d) for d in active]},
                    )
                )
            multi_coin = [d for d in active if d["instrument_count"] > 1]
            if multi_coin:
                problems.append(
                    DeployError(
                        409,
                        "engine_switch_multi_instrument",
                        "the single engine runs one coin per deployment, but this deployment runs "
                        f"{multi_coin[0]['instrument_count']} coins; stop it and deploy a one-coin "
                        "deployment first",
                        {"deployments": [self._engine_dep(d) for d in multi_coin]},
                    )
                )
        return problems

    def engine_view(
        self,
        status: dict[str, Any] | None,
        positions: dict[str, Any] | None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """
        The `engine` part of `GET /api/settings`: the engine in force, where it comes from, what the
        node runs, the blockers of a switch and what the switch needs.
        """
        engine, source = self.engine_state()
        target = "single" if engine == "multi" else "multi"
        available = self.node_available(status, now)
        st = status if available else None
        running = (st.get("engine") or "single") if st else None
        node_state = ((st or {}).get("node") or {}).get("state") if st else None
        if not st:
            phase = "node_unavailable"
        elif running != engine or node_state in (None, "starting", "stopping"):
            phase = "switching"
        elif node_state == "running":
            phase = "applied"
        else:
            phase = "node_error"
        pos = positions or {}
        problems = self.engine_problems(target, status, positions, now)
        need = self.engine_requirements()
        return {
            "selected": engine,
            "source": source,
            "env_default": self.cfg.deployment_engine,
            "locked": bool(self.cfg.engine_from_env),
            "running": running,
            "node_state": node_state,
            "phase": phase,
            "node_available": available,
            "target": target,
            "meanings": dict(ENGINE_MEANINGS),
            "blockers": {
                "open_positions": {"count": pos.get("count"), "ids": pos.get("ids", [])},
                "open_orders": pos.get("orders_open"),
                "active_deployments": [self._engine_dep(d) for d in self.deployments.active()],
            },
            "problems": [{"code": p.code, "message": p.message} for p in problems],
            "can_switch": not problems,
            "password_required": need["password_required"],
            "confirm_word": need["confirm_word"],
            "note": self.deployments.migration_note,
        }

    def set_engine(
        self,
        target: str,
        status: dict[str, Any] | None,
        positions: dict[str, Any] | None,
        *,
        actor_client: str = "",
    ) -> dict[str, Any]:
        """
        Switch the deployment engine (password / SWITCH checks are done by the caller).

        Gates (409 unless noted): `engine_locked_by_env`, `mode_not_chosen`, 503 node status
        unavailable, `engine_switch_in_progress` (the node has not applied the previous switch),
        `engine_switch_not_flat` (any position or order open, or unknown),
        `engine_switch_too_many_deployments` / `engine_switch_multi_instrument` (multi -> single).

        Order of work: (multi -> single) publish the one deployment's manifest as `active.json`
        FIRST, while the multi node is still running (it ignores that file because the same id is in
        `active/`, so nothing arms or stops); then write `deployment_engine` to the settings (the
        supervisor restarts the node into the new engine); then (single -> multi) migrate `active.json`
        into `active/` or (multi -> single) hide the `active/` files. Patch D63: a mainnet deployment loads
        again by itself after the restart (no pause, no confirmation).
        """
        if target not in runtime_settings.ENGINES:
            raise DeployError(
                422, "bad_engine", f"engine must be one of {', '.join(runtime_settings.ENGINES)}"
            )
        with self.lock:
            engine, source = self.engine_state()
            if self.cfg.engine_from_env:
                raise self.engine_problems(target, status, positions)[0]
            doc = self.read()  # 409 mode_not_chosen
            if engine == target:
                return {"changed": False, "engine": engine, "source": source}
            problems = self.engine_problems(target, status, positions)
            if problems:
                raise problems[0]
            active = self.deployments.active()
            notes: list[str] = []
            if target == "multi":
                if active:
                    notes.append(
                        f"deployment {active[0]['id']} moves into active/; its strategy id changes "
                        f"from GraphStrategy-001 to {active[0]['nautilus_strategy_id']}"
                    )
            elif active:
                try:
                    manifest.publish_legacy(self.cfg.deploy_dir, active[0]["id"])
                except manifest.ManifestError as exc:
                    raise DeployError(
                        409,
                        "engine_switch_manifest_unusable",
                        f"cannot move deployment {active[0]['id']} back to the single engine: {exc}",
                    ) from None
                notes.append(
                    f"deployment {active[0]['id']} is back in active.json; its strategy id changes "
                    f"from {active[0]['nautilus_strategy_id']} to GraphStrategy-001"
                )
            previous_setting = runtime_settings.engine_for(doc)
            doc["deployment_engine"] = target
            try:
                self._write(doc)
            except Exception:
                if (
                    target == "single" and active
                ):  # the settings did not change: undo the early file
                    try:
                        manifest.manifest_path(self.cfg.deploy_dir).unlink()
                    except OSError:
                        pass
                raise
            retired: list[str] = []
            cleared_kills: list[str] = []
            if target == "multi":
                migrated = manifest.migrate_legacy(self.cfg.deploy_dir)
                if migrated:
                    notes.append(migrated)
            else:
                retired = manifest.retire_deployment_files(self.cfg.deploy_dir)
                # kill requests of the multi engine mean nothing to the single engine: clear them
                for request in manifest.list_kill_requests(self.cfg.deploy_dir):
                    if manifest.remove_kill_request(self.cfg.deploy_dir, request["deployment_id"]):
                        cleared_kills.append(request["deployment_id"])
                self.deployments.migration_note = None
            mainnet_orders = [
                d["id"] for d in active if d["environment"] == "mainnet" and d["places_orders"]
            ]
            self._audit(
                "settings_engine",
                {
                    "from": engine,
                    "to": target,
                    "previous_setting": previous_setting,
                    "source_before": source,
                    "deployments": [d["id"] for d in active],
                    "mainnet_deployments": mainnet_orders,
                    "retired_files": retired,
                    "cleared_kill_requests": cleared_kills,
                    "open_positions": (positions or {}).get("count"),
                    "open_orders": (positions or {}).get("orders_open"),
                    "notes": notes,
                    "client": actor_client,
                },
            )
        return {
            "changed": True,
            "engine": target,
            "previous": engine,
            "deployments_moved": [d["id"] for d in active],
            # Patch D63: nothing comes back paused any more; the key stays for older pages
            "mainnet_paused": [],
            "notes": notes,
            "note": "the node restarts into the new engine (about 10-40 s); poll GET /api/settings",
        }

    # ---- paper --------------------------------------------------------------------------------
    def set_paper(self, starting_balance: float, leverage: int) -> dict[str, Any]:
        with self.lock:
            doc = self.read()
            before = dict(doc["paper"])
            doc["paper"]["starting_balance"] = float(starting_balance)
            doc["paper"]["leverage"] = int(leverage)
            self._write(doc)
            self._audit(
                "settings_paper",
                {
                    "starting_balance": float(starting_balance),
                    "leverage": int(leverage),
                    "previous_starting_balance": before["starting_balance"],
                    "previous_leverage": before["leverage"],
                },
            )
        return {"saved": True, "applies": "when the paper account is reset or recreated"}

    # ---- Kronos forecasts (Patch 5.3) -------------------------------------------------------------
    def forecast_view(self, health: dict[str, Any]) -> dict[str, Any]:
        """
        Settings -> Kronos forecasts: the "every N bars" in force for every strategy interval, the
        built-in defaults, which intervals differ, and the forecaster's status (`health`).
        """
        doc = self.read_optional()
        effective = {
            i: runtime_settings.forecast_every_for(doc, i)
            for i in runtime_settings.FORECAST_INTERVALS
        }
        defaults = dict(runtime_settings.FORECAST_DEFAULT_EVERY)
        return {
            "intervals": list(runtime_settings.FORECAST_INTERVALS),
            "every_n": effective,
            "defaults": defaults,
            "custom": [
                i for i in runtime_settings.FORECAST_INTERVALS if effective[i] != defaults[i]
            ],
            "min": runtime_settings.FORECAST_MIN_EVERY,
            "max": runtime_settings.FORECAST_MAX_EVERY,
            "forecaster": {
                "configured": bool(health.get("configured")),
                "reachable": bool(health.get("reachable")),
                "message": health.get("message") or "",
                "model": health.get("model"),
            },
        }

    def set_forecast(self, every_n: dict[str, int], *, actor_client: str = "") -> None:
        """
        Store the Settings default "every N bars" (only the values that differ from the built-in
        defaults are kept). Raises `DeployError` 422 for an unknown interval or a value out of range.
        """
        try:
            section = runtime_settings.validate_forecast({"every_n": every_n})
        except runtime_settings.SettingsFileError as exc:
            raise DeployError(422, "bad_forecast_settings", str(exc)) from None
        with self.lock:
            doc = self.read()
            before = dict((doc.get("forecast") or {}).get("every_n") or {})
            if section["every_n"]:
                doc["forecast"] = section
            else:
                doc.pop("forecast", None)
            self._write(doc)
            self._audit(
                "settings_forecast",
                {
                    "every_n": section["every_n"],
                    "previous_every_n": before,
                    "client": actor_client,
                },
            )

    def reset_paper(self) -> dict[str, Any]:
        """
        Start a new paper account (new epoch) with the configured starting balance.
        """
        with self.lock:
            doc = self.read()
            old_epoch = doc["paper"]["epoch"]
            doc["paper"]["epoch"] = new_id()
            doc["paper"]["reset_at"] = _utc_now()
            self._write(doc)
            self._audit(
                "settings_paper_reset",
                {
                    "old_epoch": old_epoch,
                    "new_epoch": doc["paper"]["epoch"],
                    "starting_balance": doc["paper"]["starting_balance"],
                    "node_restarts": doc["mode"] == "demo",
                },
            )
        return {
            "reset": True,
            "epoch": doc["paper"]["epoch"],
            "starting_balance": doc["paper"]["starting_balance"],
            "node_restarts": doc["mode"] == "demo",
        }

    # ---- keys ---------------------------------------------------------------------------------
    def _mainnet_node_uses(self, environment: str) -> bool:
        """
        Whether the second node (when configured) runs on `environment`, so a key change restarts it.
        """
        return self.mainnet is not None and self.mainnet_environment == environment

    def _guard_key_change(self, environment: str) -> None:
        both = [
            *self.deployments.active(),
            *(self.mainnet.active() if self.mainnet is not None else []),
        ]
        if any(
            d["environment"] == environment and d["places_orders"] and not d["dry_run"]
            for d in both
        ):
            raise DeployError(
                409,
                "deployment_active",
                f"an order-placing {environment} deployment is active: stop it before changing the "
                f"{environment} API keys (open positions would be left unmanaged)",
            )

    def put_keys(
        self, environment: str, api_key: str, api_secret: str, *, actor_client: str = ""
    ) -> dict[str, Any]:
        if environment not in runtime_settings.REAL_MODES:
            raise DeployError(404, "not_found", "unknown environment")
        store = self.require_store()
        with self.lock:
            self._guard_key_change(environment)
            replaced = environment in store.public_status()
            try:
                meta = store.put(environment, {"api_key": api_key, "api_secret": api_secret})
            except secretstore.StoreError as exc:
                raise DeployError(500, "secrets_write_failed", str(exc)) from None
            except OSError:
                # never echo the exception text: it must not be able to carry key material
                raise DeployError(
                    500, "secrets_write_failed", "could not write the key store"
                ) from None
            self._note_key()
            doc = self.read()
            doc["key_revisions"][environment] += 1
            self._write(doc)
            self._last_tests.pop(environment, None)
            self._key_changes[environment] = self._key_changes.get(environment, 0) + 1
            self._audit(
                "settings_keys_set",
                {
                    "environment": environment,
                    "last4": meta["last4"],
                    "replaced": replaced,
                    "client": actor_client,
                },
            )
        return {
            "environment": environment,
            "saved": True,
            "key": {**meta, "source": "store"},
            "node_restarts": doc["mode"] == environment or self._mainnet_node_uses(environment),
        }

    def delete_keys(self, environment: str, *, actor_client: str = "") -> dict[str, Any]:
        if environment not in runtime_settings.REAL_MODES:
            raise DeployError(404, "not_found", "unknown environment")
        store = self.require_store()
        with self.lock:
            self._guard_key_change(environment)
            existing = store.public_status().get(environment)
            if existing is None:
                raise DeployError(404, "no_keys", f"no stored {environment} API keys")
            store.delete(environment)
            self._note_key()
            doc = self.read()
            doc["key_revisions"][environment] += 1
            self._write(doc)
            self._last_tests.pop(environment, None)
            self._key_changes[environment] = self._key_changes.get(environment, 0) + 1
            self._audit(
                "settings_keys_delete",
                {"environment": environment, "last4": existing["last4"], "client": actor_client},
            )
        return {
            "environment": environment,
            "deleted": True,
            "node_restarts": doc["mode"] == environment or self._mainnet_node_uses(environment),
        }

    # ---- test connection --------------------------------------------------------------------
    def check_test_rate(self, environment: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        times = [t for t in self._test_times.get(environment, []) if now - t < 3600]
        if times and now - times[-1] < TEST_MIN_INTERVAL_SECS:
            wait = int(TEST_MIN_INTERVAL_SECS - (now - times[-1])) + 1
            raise DeployError(
                429,
                "rate_limited",
                "wait a few seconds between connection tests",
                {"retry_after": wait},
            )
        if len(times) >= TEST_MAX_PER_HOUR:
            wait = int(3600 - (now - times[0])) + 1
            raise DeployError(
                429,
                "rate_limited",
                f"at most {TEST_MAX_PER_HOUR} connection tests per hour per environment",
                {"retry_after": wait},
            )
        times.append(now)
        self._test_times[environment] = times

    async def test_keys(
        self,
        environment: str,
        *,
        transport: Any | None = None,
        actor_client: str = "",
    ) -> dict[str, Any]:
        """
        Signed read-only wallet-balance request with the STORED key pair of `environment`.
        """
        if environment not in runtime_settings.REAL_MODES:
            raise DeployError(404, "not_found", "unknown environment")
        store = self.require_store()
        changes = self._key_changes.get(environment)
        try:
            entry = store.get(environment)
        except secretstore.StoreError as exc:
            raise DeployError(503, "secrets_unavailable", str(exc)) from None
        if entry is None or not entry.get("api_key") or not entry.get("api_secret"):
            raise DeployError(
                404,
                "no_keys",
                f"no {environment} API keys are stored; test the .env fallback by deploying",
            )
        self.check_test_rate(environment)
        api_key, api_secret = entry["api_key"], entry["api_secret"]
        last4 = entry["last4"]
        del entry
        try:
            result = await bybit_check.check_keys(
                environment, api_key, api_secret, transport=transport
            )
        finally:
            del api_key, api_secret
        result = {"environment": environment, "checked_at": time.time(), **result}
        summary = {
            "ok": result["ok"],
            "checked_at": result["checked_at"],
            "error_code": None if result["ok"] else result["error"]["code"],
        }
        if self._key_changes.get(environment) == changes:  # else: an answer about the old keys
            self._last_tests[environment] = summary
        self._audit(
            "settings_keys_test",
            {
                "environment": environment,
                "last4": last4,
                "ok": result["ok"],
                "error_code": summary["error_code"],
                "client": actor_client,
            },
        )
        return result
