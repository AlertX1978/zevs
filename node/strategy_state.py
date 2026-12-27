"""
Persistence of the state of the platform strategy's state blocks across node restarts (Patch D7).

Why the TRUSTED node does this, and why Redis
---------------------------------------------
The generated strategy module is import-guarded and does no I/O. It only exposes
`export_state() -> dict | None` (an immutable snapshot of its Counter / Latch / Bars since / Once per
day state, primitive values) and `import_state(dict) -> bool` (strictly validated, changes nothing
on a bad document). This module, running in the trusted node process, moves that dictionary to and
from storage:

* NautilusTrader's own `Strategy.on_save()/on_load()` needs a cache database with `load_state` /
  `save_state`; the node enables that only for the Redis cache backend (never in Demo paper trading,
  which deliberately runs with an in-memory cache, see `paper_state.py`).
* The node has no writable data volume (`/app` and the deployment and secret volumes are read-only,
  `/tmp` is a tmpfs); Redis, on the other hand, is already a hard dependency of the node, is
  persistent (the `redis-data` volume) and already holds the paper account carried across restarts.
  So the blob is one small JSON string under `trader-<ID>:platform:strategy_state:<deployment id>`,
  written with `SET key value EX ttl` (atomic: a reader sees the old or the new value, never a mix;
  the TTL removes the state of deployments that are gone). No Docker or compose change is needed.

Rules
-----
* Key / identity: (trader id, deployment id) selects the key; the stored document also repeats the
  strategy code hash, graph hash, instrument and bar type and ALL must equal the running deployment's,
  otherwise the document is ignored. A recompile, another graph or another deployment starts fresh.
* The state is saved by a daemon thread every `SAVE_INTERVAL_SECS` when it changed, and once more at
  shutdown. A hard kill therefore loses at most a few seconds, which the warm-up replay of the
  strategy makes up for (it counts the bars newer than the stored bar time, never an older one twice).
* Restoring never raises and never blocks start-up for long (3 s Redis timeout): any problem logs a
  WARNING and the strategy starts fresh. The document is limited to `MAX_STATE_BYTES`.
* Backtests never import this module.

Standard library only.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

import redis_min

LOG = logging.getLogger("strategy_state")

FORMAT_VERSION = 1
MAX_STATE_BYTES = (
    16_384  # the largest document written or read (a graph with 100 blocks needs ~6 KB)
)
TTL_SECS = 7 * 86_400  # a deployment's state expires a week after its last save
SAVE_INTERVAL_SECS = 10.0
FUTURE_SLACK_NS = 120 * 1_000_000_000  # a stored bar time may not be later than now (clock skew)
WARN_EVERY = 30  # repeat a failing save's WARNING every Nth failure


def state_key(trader_id: str, deployment_id: str) -> str:
    """
    Redis key of one deployment's strategy state.
    """
    return f"trader-{trader_id}:platform:strategy_state:{deployment_id}"


def identity(deployment: Mapping[str, Any]) -> dict[str, str]:
    """
    What a stored document must match to be used: the deployment, its code and graph, the
    instrument and the bar type (all from the verified manifest).
    """
    strategy = deployment["strategy"]
    return {
        # the state id: the deployment id, or the resumed deployment's id after a resume
        "deployment_id": str(deployment.get("state_id") or deployment["deployment_id"]),
        "module_sha256": str(strategy["module_sha256"]),
        "graph_sha256": str(strategy["graph_sha256"]),
        "instrument_id": str(deployment["instrument_id"]),
        "bar_type": str(deployment["bar_type"]),
    }


def encode(ident: Mapping[str, str], state: Mapping[str, Any]) -> str | None:
    """
    The document to store, or None when it is not JSON-serialisable or larger than the bound.
    """
    try:
        text = json.dumps(
            {"fmt": FORMAT_VERSION, "id": dict(ident), "state": dict(state)},
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return None
    return text if len(text.encode()) <= MAX_STATE_BYTES else None


def decode(
    text: str | None, ident: Mapping[str, str], now_ns: int
) -> tuple[dict[str, Any] | None, str]:
    """
    The state dictionary of a stored document and "" when it belongs to this deployment and is
    usable, else `(None, reason)`. A missing document is `(None, "")`.
    """
    if text is None:
        return None, ""
    if len(text.encode(errors="replace")) > MAX_STATE_BYTES:
        return None, f"larger than {MAX_STATE_BYTES} bytes"
    try:
        doc = json.loads(text)
    except ValueError:
        return None, "not valid JSON"
    if not isinstance(doc, dict) or type(doc.get("fmt")) is not int or doc["fmt"] != FORMAT_VERSION:
        return None, "unknown format"
    if doc.get("id") != dict(ident):
        return None, "belongs to a different deployment, code, graph or instrument"
    state = doc.get("state")
    if not isinstance(state, dict):
        return None, "no state"
    ts = state.get("ts")
    if type(ts) is not int or ts <= 0 or ts > now_ns + FUTURE_SLACK_NS:
        return None, "invalid or future bar time"
    return state, ""


class StatePersistence:
    """
    Saves / restores the state of one strategy object.

    `read(key) -> str | None` and `write(key, text)` default to the node's Redis (`redis_min`);
    tests inject their own. Both may raise `redis_min.RedisError` / `OSError`.
    """

    def __init__(
        self,
        deployment: Mapping[str, Any],
        trader_id: str,
        *,
        host: str = "redis",
        port: int = 6379,
        password: str | None = None,
        read: Callable[[str], str | None] | None = None,
        write: Callable[[str, str], None] | None = None,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.ident = identity(deployment)
        self.key = state_key(trader_id, self.ident["deployment_id"])
        self._read = read or (
            lambda key: redis_min.get_text(host, port, password, key, max_bytes=MAX_STATE_BYTES)
        )
        self._write = write or (
            lambda key, text: redis_min.set_with_ttl(host, port, password, key, text, TTL_SECS)
        )
        self._now_ns = now_ns
        self._strategy: Any = None
        self._last_text: str | None = None
        self._failures = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @staticmethod
    def supports(strategy: object) -> bool:
        """
        Whether the strategy exposes the state API (graphs with a Counter, Latch, Bars since or
        Once per day block of compiler v14 and later).
        """
        return callable(getattr(strategy, "export_state", None)) and callable(
            getattr(strategy, "import_state", None)
        )

    def restore(self, strategy: Any) -> str:
        """
        Read the stored state and hand it to `strategy.import_state`. Never raises. Returns what
        happened: "restored", "none", or "ignored: <reason>".
        """
        self._strategy = strategy
        try:
            text = self._read(self.key)
        except Exception as exc:
            LOG.warning(
                "Strategy state not restored (storage unavailable, starting fresh): %s", exc
            )
            return "ignored: storage unavailable"
        state, reason = decode(text, self.ident, self._now_ns())
        if state is None:
            if reason:
                LOG.warning("Stored strategy state ignored (%s); starting fresh", reason)
                return f"ignored: {reason}"
            LOG.info("No stored strategy state for this deployment; starting fresh")
            return "none"
        try:
            accepted = bool(strategy.import_state(state))
        except Exception as exc:
            LOG.warning("Stored strategy state rejected by the strategy (%s); starting fresh", exc)
            return "ignored: rejected"
        if not accepted:
            LOG.warning("Stored strategy state rejected by the strategy; starting fresh")
            return "ignored: rejected"
        self._last_text = text
        LOG.info(
            "Strategy state restored: %d block(s), last bar %s UTC; bars newer than that are "
            "replayed by the warm-up",
            len(state.get("blocks", {})),
            time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(state["ts"] / 1e9)),
        )
        return "restored"

    def save(self, lock_timeout: float | None = None) -> bool:
        """
        Store the strategy's current snapshot if it changed. Never raises. True when written.
        """
        strategy = self._strategy
        if strategy is None:
            return False
        if not self._lock.acquire(timeout=-1 if lock_timeout is None else lock_timeout):
            self._failed("another save is still running")
            return False
        try:
            try:
                state = strategy.export_state()
            except Exception as exc:
                self._failed("export failed: %s", exc)
                return False
            if state is None:
                return False
            text = encode(self.ident, state)
            if text is None:
                self._failed("state is not serialisable or exceeds %d bytes", MAX_STATE_BYTES)
                return False
            if text == self._last_text:
                return False
            try:
                self._write(self.key, text)
            except Exception as exc:
                self._failed("write failed: %s", exc)
                return False
            self._last_text = text
            self._failures = 0
            return True
        finally:
            self._lock.release()

    def detach(self) -> None:
        """
        Forget the strategy: nothing more is saved (a deployment whose start was refused must not
        overwrite the state stored for it with a never-started strategy's). Never raises.
        """
        self._strategy = None

    def _failed(self, message: str, *args: object) -> None:
        self._failures += 1
        if self._failures == 1 or self._failures % WARN_EVERY == 0:
            LOG.warning(
                "Strategy state not saved (" + message + "); failure %d", *args, self._failures
            )

    def start(self, interval: float = SAVE_INTERVAL_SECS) -> None:
        """
        Start the saver thread (daemon: it never keeps the process alive).
        """
        if self._thread is not None:
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(interval):
                self.save()

        self._thread = threading.Thread(target=loop, name="strategy-state-saver", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """
        Stop the saver and write the final snapshot. Never raises.
        """
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)
        self.save(lock_timeout=10.0)


def attach(
    deployment: Mapping[str, Any],
    strategy: object,
    *,
    trader_id: str,
    host: str,
    port: int,
    password: str | None,
) -> StatePersistence | None:
    """
    Restore the strategy's state and return the saver, or None when the strategy keeps no
    persistent state (older compiler versions, graphs without the blocks). Never raises.
    """
    try:
        if not StatePersistence.supports(strategy):
            return None
        persistence = StatePersistence(
            deployment, trader_id, host=host, port=port, password=password
        )
        persistence.restore(strategy)
        return persistence
    except Exception:
        LOG.exception("Strategy state persistence disabled")
        return None
