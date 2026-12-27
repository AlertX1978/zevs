#!/usr/bin/env python3
"""
Node supervisor: runs `run_node.py` as a child and restarts it when the platform deployment
manifest or the platform runtime settings (active mode, paper reset, key revision of the active
environment) change.

Why: the platform has no Docker socket and cannot restart containers, so a deployment (or stop) is
a manifest file in the read-only `platform_deployments` volume, and a mode switch is a
`settings.json` next to it. This process watches both; on change it stops the child gracefully
(SIGTERM, up to `STOP_TIMEOUT` seconds, then SIGKILL) and starts a new one, which loads the new
state. Only a change of the MANIFEST can arm a mainnet deployment (see below), never a settings
change.

Behaviour kept from the previous `command: python run_node.py`:
* if the child exits on its own the supervisor exits with the same code, so Docker's
  `restart: unless-stopped` policy (and its back-off) still applies;
* SIGTERM/SIGINT (docker stop) are forwarded to the child and the supervisor exits with its code.

It also publishes the read-only node status to Redis every 5 s (see node_status.py).

Patch 3.0: with `DEPLOYMENT_ENGINE=multi` a deployment manifest change no longer restarts the node;
the node's Controller adds and removes the strategies itself. The supervisor then restarts the node
only for a change of the platform settings, or when the node asks for it (`restart_needed` in its
status: a deployment needs something the running node lacks, e.g. a product type). The fingerprints
of the manifests the node has armed travel across such a restart (`PLATFORM_ARMED_MANIFESTS`).
Patch D63: nothing reads them any more. A mainnet deployment found after a crash or a container restart
is loaded again by itself (no typed confirmation, no "paused" state); the bookkeeping stays so that an
older node image started by this supervisor keeps getting what it expects.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import manifest as manifest_lib
import node_identity
import node_status
import paper_state
import redis_min
import runtime_settings

STOP_TIMEOUT_SECS = float(os.environ.get("NODE_STOP_TIMEOUT", "40"))
# The child's environment is built from this ALLOWLIST (never a copy of the supervisor's): the node
# process, which later runs the deployed strategy, gets no platform secrets in /proc/self/environ.
CHILD_ENV_EXACT = frozenset(
    {
        "PATH", "HOME", "LANG", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "BYBIT_ENVIRONMENT", "BYBIT_MAINNET_CONFIRM", "BYBIT_PRODUCT_TYPES", "BYBIT_INSTRUMENTS",
        "BYBIT_ACCOUNT_ID", "CACHE_BACKEND", "TRADER_ID", "MSGBUS_STREAMS", "PLATFORM_MODE_FROM_ENV",
        "PLATFORM_DEPLOY_DIR", "PLATFORM_SECRETS_DIR", "REDIS_HOST", "REDIS_PORT",
        "DEPLOYMENT_ENGINE", "KRONOS_FORECASTER_URL", "KRONOS_REQUEST_TIMEOUT_S",
        "PEER_TRADER_ID",
    }
)  # fmt: skip
CHILD_ENV_PREFIXES = ("NODE_", "LOG_", "STRATEGY_", "RECORD_", "PYTHON", "LC_")
# Secrets the child needs but must not find in its environment: they travel through an inherited
# pipe (`NODE_SECRETS_FD`), read once by `run_node.read_secret_env`.
CHILD_SECRET_NAMES = (
    "BYBIT_API_KEY",
    "BYBIT_API_SECRET",
    "BYBIT_TESTNET_API_KEY",
    "BYBIT_TESTNET_API_SECRET",
    "BYBIT_DEMO_API_KEY",
    "BYBIT_DEMO_API_SECRET",
    "REDIS_PASSWORD",
    "KRONOS_FORECASTER_TOKEN",  # Patch 5.3: the forecaster's shared token, never in the child's environment
)
# The key-store master key arrives as a compose secret FILE (not an environment variable, which
# every process of the container could read from /proc/<pid>/environ).
MASTER_KEY_FILES = {
    "PLATFORM_SECRETS_KEY": ("PLATFORM_SECRETS_KEY_FILE", "/run/secrets/platform_secrets_key"),
    "PLATFORM_SECRETS_KEY_OLD": (
        "PLATFORM_SECRETS_KEY_OLD_FILE",
        "/run/secrets/platform_secrets_key_old",
    ),
}
POLL_SECS = 1.0
PUBLISH_SECS = 5.0


def log(message: str) -> None:
    print(f"[supervisor] {message}", flush=True)


class Supervisor:
    """
    Owns the child process and the manifest watch loop.
    """

    def __init__(
        self,
        command: list[str],
        deploy_dir: str,
        env: dict[str, str] | None = None,
        *,
        publish: bool = True,
    ) -> None:
        self.command = command
        self.deploy_dir = deploy_dir
        self.env = dict(os.environ if env is None else env)
        self.publish = publish
        # Patch D62a: the environment this node service is pinned to (NODE_ENVIRONMENT), None = legacy
        self.pinned: str | None = node_identity.pinned_environment(self.env)
        self.child: subprocess.Popen[bytes] | None = None
        self.child_fp: str | None = None
        self.child_settings_fp: str | None = None
        self.child_started_at: float | None = None
        self.restarts = 0
        # fingerprint of a manifest observed being published WHILE this supervisor ran (Patch D63: kept
        # for older node images, the node does not use it any more)
        self.armed_fp: str | None = None
        # multi engine: fingerprints of the manifests the node has armed (see the module docstring)
        self.armed_set: set[str] = set()
        # Patch D25: the engine comes from the platform settings (written by the Settings page) and falls
        # back to DEPLOYMENT_ENGINE of the environment; DEPLOYMENT_ENGINE_FROM_ENV=true makes the
        # environment win. It is resolved at every child start (`resolve_engine`), so a settings change
        # (which restarts the node) switches the engine without recreating the container.
        self.engine_locked = False
        self._engine_for_child: str | None = None
        self.engine_source = runtime_settings.ENGINE_SOURCE_ENV
        self.engine = "single"
        self.resolve_engine()
        self._started_engine: str | None = None  # engine of the previous child (None: no child yet)
        self.status_file = self.env.get("NODE_CHILD_STATUS_FILE", node_status.CHILD_STATUS_FILE)
        self.account_file = self.env.get(
            "NODE_ACCOUNT_STATUS_FILE", node_status.ACCOUNT_STATUS_FILE
        )
        self._persisted_account_ts = 0.0
        self.last_restart_reason: str | None = None
        # Patch D70 round 2: True from the moment a restart for a settings change is decided until the new
        # child is started. While it is True the published status never says the real-money gate is open (the
        # old child's report still would, and nothing else is published until the new child is up).
        self.restarting_for_settings = False
        self.terminating = False
        self._last_publish = 0.0

    # ---- child control ---------------------------------------------------------------------
    def resolve_engine(self) -> str:
        """
        Decide the deployment engine of the next child from the settings document (falling back to
        `DEPLOYMENT_ENGINE` of the environment); the child gets it through `child_env`. An unreadable
        settings file counts as "no value": the node then uses the environment default, like for its
        mode. Called at every child start, so a settings change (which restarts the node) switches the
        engine without recreating the container.
        """
        try:
            env_engine: str | None = manifest_lib.engine_mode(self.env)
        except manifest_lib.ManifestError:
            env_engine = None  # the node itself rejects the value and exits
        self.engine_locked = runtime_settings.env_flag(self.env, "DEPLOYMENT_ENGINE_FROM_ENV")
        try:
            loaded = runtime_settings.read_settings(self.deploy_dir)
        except runtime_settings.SettingsFileError:
            loaded = None
        engine, source = runtime_settings.resolve_engine(
            loaded[0] if loaded else None, env_engine, locked=self.engine_locked
        )
        self.engine_source = source
        # an invalid environment value with nothing in the settings: the child rejects it itself
        self.engine = engine or "single"
        self._engine_for_child = engine
        return self.engine

    def settings_fingerprint(self) -> str | None:
        """
        What the node's own settings file asks of the node (see `runtime_settings.effective_fingerprint`).
        Patch D62a: a pinned node uses its pinned environment instead of the file's `mode`.
        """
        return runtime_settings.read_fingerprint(
            self.deploy_dir,
            engine_locked=self.engine_locked,
            environment=self.pinned,
            env=self.env,  # Patch D70: the opened real-money gate is part of a mainnet node's fingerprint
        )

    def settings_document(self) -> dict[str, Any] | None:
        """
        The node's own settings document for the status (the real-money gate), None when the file is
        absent or unusable (the gate is then decided by the environment line alone, never an exception).
        Only a node PINNED to mainnet looks at it (Patch D70 round 2): the switch means nothing to a paper node,
        a testnet node or an unpinned legacy node.
        """
        if self.pinned != "mainnet":
            return None
        try:
            loaded = runtime_settings.read_settings(self.deploy_dir)
        except runtime_settings.SettingsFileError:
            return None
        return loaded[0] if loaded else None

    def _redis(self) -> tuple[str, int, str | None]:
        return (
            self.env.get("REDIS_HOST") or "redis",
            int(self.env.get("REDIS_PORT") or 6379),
            (self.env.get("REDIS_PASSWORD") or "").strip() or None,
        )

    def persist_paper_state(self) -> None:
        """
        Store the reporter's latest paper account document in Redis (no expiry) so the next start
        of the same paper epoch continues from it. Only a document of the CURRENT epoch is stored.
        """
        if not self.publish or self.pinned in node_identity.REAL_ENVIRONMENTS:
            return  # a real-money node has no paper account to store
        report = node_status.read_account_status(self.account_file)
        if not report or float(report.get("updated_at") or 0) <= self._persisted_account_ts:
            return
        try:
            loaded = runtime_settings.read_settings(self.deploy_dir)
        except runtime_settings.SettingsFileError:
            return
        if loaded is None or not paper_state.loadable(report, loaded[0]["paper"]["epoch"]):
            return
        host, port, password = self._redis()
        trader_id = self.env.get("TRADER_ID") or "TRADER-001"
        try:
            paper_state.write_state(host, port, password, trader_id, report)
            self._persisted_account_ts = float(report["updated_at"])
        except (redis_min.RedisError, ValueError) as exc:
            log(f"paper state persist failed: {exc}")

    def child_env(self) -> dict[str, str]:
        """
        The child's environment: allowlisted, non-secret variables only.
        """
        out = {
            k: v
            for k, v in self.env.items()
            if k in CHILD_ENV_EXACT or k.startswith(CHILD_ENV_PREFIXES)
        }
        if self._engine_for_child is not None:
            out["DEPLOYMENT_ENGINE"] = self._engine_for_child
        out["PLATFORM_ARMED_MANIFEST_SHA256"] = self.armed_fp or ""
        out["PLATFORM_ARMED_MANIFESTS"] = ",".join(sorted(self.armed_set))
        return out

    def child_secrets(self) -> dict[str, str]:
        """
        The secrets handed to the child through the pipe (master key from its secret file, falling
        back to the environment for runs without compose secrets).
        """
        allowed = node_identity.allowed_secret_names(self.pinned, CHILD_SECRET_NAMES)
        secrets_out = {n: self.env[n] for n in allowed if self.env.get(n)}
        for name, (file_var, default_path) in MASTER_KEY_FILES.items():
            if self.pinned == "demo":
                break  # Patch D62a: the demo node never reads the key store: no master key
            path = self.env.get(file_var) or default_path
            value = ""
            try:
                value = Path(path).read_text().strip()
            except OSError:
                value = (self.env.get(name) or "").strip()
            if value:
                secrets_out[name] = value
        return secrets_out

    def start_child(self) -> None:
        self.persist_paper_state()  # the previous child's final account state, before it is cleared
        self.resolve_engine()
        if self._started_engine is not None and self.engine != self._started_engine:
            # Patch D25: a manifest armed under one engine must never stay armed under the other
            # (Patch D63: the arming no longer gates anything; the cleared list only keeps old images exact)
            log(
                f"engine changed {self._started_engine} -> {self.engine}: armed manifests are cleared"
            )
            self.armed_fp = None
            self.armed_set = set()
        self._started_engine = self.engine
        self.child_fp = (
            manifest_lib.deployments_fingerprint(self.deploy_dir)
            if self.engine == "multi"
            else manifest_lib.manifest_fingerprint(self.deploy_dir)
        )
        self.child_settings_fp = self.settings_fingerprint()
        for stale in (self.status_file, self.account_file):
            try:
                os.unlink(stale)
            except OSError:
                pass
        env = self.child_env()
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, json.dumps(self.child_secrets()).encode())
        finally:
            os.close(write_fd)
        env["NODE_SECRETS_FD"] = str(read_fd)
        try:
            self.child = subprocess.Popen(self.command, env=env, pass_fds=(read_fd,))
        finally:
            os.close(read_fd)
        self.child_started_at = time.time()
        log(f"started node pid={self.child.pid} manifest={'present' if self.child_fp else 'none'}")

    def stop_child(self) -> int | None:
        """
        SIGTERM, wait up to STOP_TIMEOUT_SECS, then SIGKILL. Returns the exit code.
        """
        child = self.child
        if child is None:
            return None
        if child.poll() is None:
            log(f"stopping node pid={child.pid} (SIGTERM, up to {STOP_TIMEOUT_SECS:.0f}s)")
            child.send_signal(signal.SIGTERM)
            try:
                child.wait(timeout=STOP_TIMEOUT_SECS)
            except subprocess.TimeoutExpired:
                log("node did not stop in time; SIGKILL")
                child.kill()
                child.wait()
        return child.returncode

    # ---- status ----------------------------------------------------------------------------
    def status_document(self) -> dict[str, Any]:
        out = self._status_document()
        if self.restarting_for_settings:
            out["mainnet_confirm_set"] = False
            if "mainnet_gate_source" in out:
                out["mainnet_gate_source"] = None
        return out

    def _status_document(self) -> dict[str, Any]:
        return node_status.build_status(
            {**self.env, "DEPLOYMENT_ENGINE": self.engine},
            node_status.read_child_status(self.status_file),
            {
                "state": "stopping" if self.terminating else "running",
                "child_pid": self.child.pid if self.child else None,
                "child_started_at": self.child_started_at,
                "restarts": self.restarts,
                "last_restart_reason": self.last_restart_reason,
                "manifest_fingerprint": self.child_fp,
                "engine_source": self.engine_source,
            },
            account=node_status.read_account_status(self.account_file),
            settings_doc=self.settings_document(),
        )

    def publish_status(self, force: bool = False) -> None:
        if not self.publish:
            return
        now = time.time()
        if not force and now - self._last_publish < PUBLISH_SECS:
            return
        self._last_publish = now
        trader_id = self.env.get("TRADER_ID") or "TRADER-001"
        self.persist_paper_state()
        try:
            host, port, password = self._redis()
            redis_min.set_with_ttl(
                host,
                port,
                password,
                node_status.status_key(trader_id),
                json.dumps(self.status_document()),
                node_status.STATUS_TTL_SECS,
            )
        except (redis_min.RedisError, ValueError) as exc:
            log(f"status publish failed: {exc}")

    # ---- main loop -------------------------------------------------------------------------
    def request_stop(self, signum: int, _frame: Any) -> None:
        log(f"received signal {signum}; shutting down")
        self.terminating = True

    def tick(self) -> int | None:
        """
        One iteration of the watch loop. Returns an exit code when the supervisor must exit.
        """
        if self.terminating:
            code = self.stop_child()
            return code if code is not None else 0
        assert self.child is not None
        code = self.child.poll()
        if code is not None:
            log(f"node exited with code {code}; supervisor exits (Docker restart policy applies)")
            return code
        if self.engine == "multi":
            return self.tick_multi()
        fingerprint = manifest_lib.manifest_fingerprint(self.deploy_dir)
        settings_fp = self.settings_fingerprint()
        manifest_changed = fingerprint != self.child_fp
        if manifest_changed or settings_fp != self.child_settings_fp:
            reason = (
                "deployment manifest changed" if manifest_changed else "platform settings changed"
            )
            log(f"{reason}; restarting the node")
            self.last_restart_reason = reason
            self.restarts += 1
            if manifest_changed:
                # published while running: this manifest change is "armed". A settings change
                # (mode switch, paper reset, key replacement) never arms a manifest.
                self.armed_fp = fingerprint
            self.restarting_for_settings = not manifest_changed
            try:
                self.publish_status(force=True)
                self.stop_child()
                if self.terminating:
                    return 0
                self.start_child()
            finally:
                self.restarting_for_settings = False
            return None
        self.publish_status()
        return None

    def tick_multi(self) -> int | None:
        """
        The multi engine's watch: manifests are the node's business; restart it for a platform
        settings change or when it reports `restart_needed`. Returns an exit code when the supervisor
        must exit.
        """
        child = node_status.read_child_status(self.status_file) or {}
        settings_fp = self.settings_fingerprint()
        request = child.get("restart_needed")
        if request:
            reason = f"a deployment needs a node restart: {request.get('reason', 'unknown reason')}"
        elif settings_fp != self.child_settings_fp:
            reason = "platform settings changed"
        else:
            self.publish_status()
            return None
        log(f"{reason}; restarting the node")
        self.last_restart_reason = reason
        self.restarts += 1
        # what the node armed (resumed, or published while it ran) stays armed in the next process
        self.armed_set = {str(x) for x in child.get("armed_manifests") or []}
        self.restarting_for_settings = not request
        try:
            self.publish_status(force=True)
            self.stop_child()
            if self.terminating:
                return 0
            self.start_child()
        finally:
            self.restarting_for_settings = False
        return None

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        self.start_child()
        while True:
            code = self.tick()
            if code is not None:
                return code
            time.sleep(POLL_SECS)


def make_undumpable() -> None:
    """
    PR_SET_DUMPABLE=0: other processes of the same uid (e.g. the node child) cannot read
    /proc/<supervisor>/environ or memory. The child execs normally and is unaffected.
    """
    try:
        import ctypes

        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE
    except Exception:  # not Linux / no libc: best effort
        pass


def main() -> int:
    make_undumpable()
    command = [sys.executable, "-u", os.environ.get("NODE_SCRIPT", "/app/run_node.py")]
    deploy_dir = os.environ.get("PLATFORM_DEPLOY_DIR", "/deployments")
    try:
        supervisor = Supervisor(command, deploy_dir)
    except (
        node_identity.IdentityError
    ) as exc:  # Patch D62a: never guess which exchange a node is on
        log(f"invalid configuration: {exc}")
        return 2
    return supervisor.run()


if __name__ == "__main__":
    sys.exit(main())
