"""
Settings -> Market data (Patch 1.1a): which second candles are recorded, per instrument.

What it manages
---------------
* `settings.json` section `market_data` (see `node/runtime_settings.py`): per recorded instrument the
  stored second-candle intervals (5/10/15/30 s) and the retention in days. A missing section means
  the defaults (all four intervals, 7 days).
* The node builds the candles (internal time-bar aggregation of the instrument's trades) and the
  recorder stores them. **1-second readings are live only: they flow on the message bus and are
  never stored.** Changing the intervals restarts the node (the supervisor notices the settings
  change); changing only the retention does not.

Instruments offered: the node's recorded instruments plus the active deployment's instrument.
The recorded instruments are `record_instruments` (top level) of `settings.json` (Patch 1.2, at most
20, each one must be a trading instrument of the synchronized registry) and, while that list was
never set, `BYBIT_INSTRUMENTS` of the `.env` (the default). Saving the default list again clears
the override. A change of the list restarts the node like a change of the intervals; the deployed
instrument stays streamed even when it is removed from the list.

Live candle recording (Patch D73): `RECORD_BARS`, `RECORD_BAR_SPEC` and `RECORD_SECOND_BARS` are set in the
`recording` section of `settings.json` (Market data card). The stored value wins; a key that is not stored
means the `.env` value, which the API learns from the node's published status (`record_bars.env_default`):
the API never reads `.env`. The node reads the section when it STARTS. A change of it never restarts the
node (not part of the settings fingerprint): the card shows the stored value as waiting until the running
node reports it. Audited as `settings_recording`.

Nothing here is secret. Mutations are audited as `settings_market_data`.
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import runtime_settings
from .deployments import DeployError
from .settings_service import SettingsService

INTERVALS = runtime_settings.SECOND_INTERVALS
LIVE_INTERVAL = runtime_settings.LIVE_SECOND_INTERVAL
SOURCE = "LAST-INTERNAL"
INTERVAL_SECONDS = {"1-SECOND": 1, **{i: int(i.split("-")[0]) for i in INTERVALS}}
NOTES = (
    "1-second readings are live only and never stored: they flow on the message bus for the "
    "dashboard and strategies and are dropped by the recorder.",
    "Candles are built by NautilusTrader from every trade in the window (true OHLCV). A window "
    "without trades produces a flat candle (open = high = low = close = previous close, volume 0). "
    "The partial candle after a node restart is skipped.",
    "Saving a change of the intervals restarts the node (about 10-40 s); a deployment resumes "
    "automatically (a mainnet order-placing one too, with no confirmation). "
    "Changing only the retention does not restart anything.",
    "Retention deletes second candles older than the chosen number of days once a day; it never "
    "touches 1-minute or longer candles.",
)
RECORDING_NOTE = (
    "Recording is read when the node starts. A change saved here is kept and takes effect the next "
    "time the node starts; it never restarts the node by itself."
)
RECENT_FACTOR = 4  # a candle series is "recording" while its last bar is younger than 4 intervals
RECENT_FLOOR_SECS = 120  # the recorder flushes every 30 s, so never judge faster than this


def bar_type(instrument_id: str, interval: str) -> str:
    return f"{instrument_id}-{interval}-{SOURCE}"


def iso(ns: int | None) -> str | None:
    if ns is None:
        return None
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ns / 1e9, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str | None) -> float | None:
    if not text:
        return None
    from datetime import UTC, datetime

    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def offered_instruments(
    configured: tuple[str, ...],
    status: dict[str, Any] | None,
    deployment: dict[str, Any] | list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    """
    The instruments that can be configured, in a stable order: the node's recorded instruments
    (`source: "recorded"`), then the active deployment's instrument (`source: "deployment"`) when it
    is not one of them. Only SPOT/LINEAR/INVERSE instruments the node can subscribe to qualify.
    """
    seen: dict[str, str] = {}
    running = (((status or {}).get("record_bars") or {}).get("second_candles") or {}).get(
        "intervals"
    ) or {}
    # Patch 3.0: the multi engine has several active deployments, each with its own instrument
    deployments = deployment if isinstance(deployment, list) else [deployment or {}]
    deployed_ids = [d.get("instrument_id") for d in deployments if d.get("instrument_id")]
    for instrument in [*configured, *running]:
        if runtime_settings.MARKET_INSTRUMENT_RE.fullmatch(str(instrument)):
            # a running instrument that left the configured list only because a deployment still
            # needs it is the deployment's (Patch 1.2: removing it from the list cannot stop it)
            is_extra = instrument not in configured and instrument in deployed_ids
            seen.setdefault(str(instrument), "deployment" if is_extra else "recorded")
    for deployed in deployed_ids:
        if runtime_settings.MARKET_INSTRUMENT_RE.fullmatch(str(deployed)):
            seen.setdefault(str(deployed), "deployment")
    return [{"instrument_id": k, "source": v} for k, v in seen.items()]


def _normalise_ids(raw: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for item in raw:
        seen.setdefault(str(item).strip().upper(), None)
    return list(seen)


def current_intervals(doc: dict[str, Any] | None, instrument_id: str) -> tuple[str, ...]:
    return runtime_settings.second_intervals_for((doc or {}).get("market_data"), instrument_id)


def bar_spec_choices() -> list[str]:
    """
    Every candle size the node can record (`<step>-<unit>-LAST`), shortest first.
    """
    return [
        f"{step}-{unit}-LAST"
        for unit in ("MINUTE", "HOUR", "DAY")
        for step in runtime_settings.RECORD_BAR_STEPS[unit]
    ]


def recording_view(
    stored: dict[str, Any] | None, status: dict[str, Any] | None, available: bool
) -> dict[str, Any]:
    """
    The live recording part of the market-data document: what is stored on the Settings screen, the `.env`
    defaults the node published, what the node will use at its next start (`effective`, by the one decision
    function `runtime_settings.recording_effective`), what it uses now (`running`) and whether they differ.
    """
    node_rec = ((status or {}).get("record_bars") or {}) if available else {}
    published = node_rec.get("env_default")
    env_default = (
        {k: published.get(k) for k in runtime_settings.RECORDING_KEYS}
        if isinstance(published, dict)
        else None
    )
    decision = runtime_settings.recording_effective(env_default, stored)
    section = (stored or {}).get(runtime_settings.RECORDING_KEY) or {}
    saved = {key: section.get(key) for key in runtime_settings.RECORDING_KEYS}
    running: dict[str, Any] | None = None
    if available and "enabled" in node_rec:
        seconds = node_rec.get("second_candles") or {}
        running = {
            "enabled": bool(node_rec.get("enabled")),
            "bar_spec": node_rec.get("bar_spec"),
            "second_bars": seconds.get("feature_enabled"),
        }
    effective = {key: decision[key] for key in runtime_settings.RECORDING_KEYS}
    waiting = {
        key: effective[key]
        for key in runtime_settings.RECORDING_KEYS
        if running is not None
        and effective[key] is not None
        and running[key] is not None
        and effective[key] != running[key]
    }
    return {
        "stored": saved,
        "env_default": env_default,
        "effective": effective,
        "sources": decision["sources"],
        "running": running,
        "pending": bool(waiting),
        "waiting": waiting,
        "problems": decision["problems"],
        "bar_specs": bar_spec_choices(),
        "applies": "next_start",
        "note": RECORDING_NOTE,
    }


def retention_of(doc: dict[str, Any] | None) -> int:
    return runtime_settings.retention_days_for((doc or {}).get("market_data"))


async def stream_info(st: Any, bar_type_str: str) -> dict[str, Any]:
    """
    Length and newest bar of a message bus stream (None values when Redis or the stream is gone).
    """
    out: dict[str, Any] = {"entries": None, "last_bar": None}
    if st.redis is None:
        return out
    key = f"{st.config.streams_prefix}:stream:data.bars.{bar_type_str}"
    try:
        out["entries"] = await st.redis.xlen(key)
        newest = await st.redis.xrevrange(key, count=1)
        if newest:
            fields = newest[0][1]
            payload = json.loads(fields.get("payload", "{}"))
            out["last_bar"] = iso(int(payload["ts_event"]))
    except Exception:  # a missing stream or a fake client: no live data to show
        pass
    return out


def series_state(enabled: bool, last_bar: str | None, step: int, now: float) -> str:
    """
    `off` (not enabled), `recording` (a recent bar), or `waiting` (enabled but nothing recent yet).
    """
    if not enabled:
        return "off"
    seen = parse_iso(last_bar)
    if seen is not None and now - seen <= max(RECENT_FLOOR_SECS, RECENT_FACTOR * step):
        return "recording"
    return "waiting"


class MarketDataService:
    """
    Reads and changes the `market_data` section of `settings.json` (wraps `SettingsService`).
    """

    def __init__(self, settings: SettingsService) -> None:
        self.s = settings

    # ---- read ------------------------------------------------------------------------------
    def record_list(self, doc: dict[str, Any] | None) -> tuple[list[str], str]:
        """
        The instruments the node is told to record and where the list comes from:
        `settings` (Settings -> Market data, Patch 1.2) or `env` (BYBIT_INSTRUMENTS, the default).
        """
        chosen = runtime_settings.record_instruments_for(doc)
        if chosen:
            return list(chosen), "settings"
        return list(self.s.cfg.record_instruments), "env"

    def offered(self, status: dict[str, Any] | None) -> list[dict[str, str]]:
        configured, _source = self.record_list(self.s.read_optional())
        return offered_instruments(tuple(configured), status, self.s.deployments.active())

    async def view(
        self, st: Any, status: dict[str, Any] | None, now: float | None = None
    ) -> dict[str, Any]:
        """
        The `GET /api/settings/market-data` document.
        """
        now = time.time() if now is None else now
        stored = self.s.read_optional()
        md = (stored or {}).get("market_data")
        available = self.s.node_available(status)
        node_rec = ((status or {}).get("record_bars") or {}) if available else {}
        running = node_rec.get("second_candles") or {}
        running_intervals = running.get("intervals") or {}
        recorder = await self._recorder(st)
        written = recorder.get("bar_types") or {}
        rows = []
        for item in self.offered(status):
            instrument = item["instrument_id"]
            enabled = current_intervals(stored, instrument)
            live_type = bar_type(instrument, LIVE_INTERVAL)
            live = await stream_info(st, live_type)
            live_state = (
                "live"
                if parse_iso(live["last_bar"]) and now - parse_iso(live["last_bar"]) <= 30
                else ("waiting" if running_intervals.get(instrument) is not None else "off")
            )
            series = []
            for interval in INTERVALS:
                bt = bar_type(instrument, interval)
                rec = written.get(bt) or {}
                last_bar = rec.get("last_bar")
                stream = await stream_info(st, bt)
                if parse_iso(stream["last_bar"]) and (
                    not last_bar or parse_iso(stream["last_bar"]) > (parse_iso(last_bar) or 0)
                ):
                    last_bar = stream["last_bar"]
                is_on = interval in enabled
                series.append(
                    {
                        "interval": interval,
                        "bar_type": bt,
                        "enabled": is_on,
                        "running": interval in (running_intervals.get(instrument) or []),
                        "state": series_state(is_on, last_bar, INTERVAL_SECONDS[interval], now),
                        "bars_written": int(rec.get("written", 0)),
                        "buffered": int(rec.get("buffered", 0)),
                        "last_bar": last_bar,
                    }
                )
            rows.append(
                {
                    "instrument_id": instrument,
                    "source": item["source"],
                    "intervals": list(enabled),
                    "explicit": instrument in ((md or {}).get("second_intervals") or {}),
                    "live": {
                        "bar_type": live_type,
                        "state": live_state,
                        "last_bar": live["last_bar"],
                        "stream_entries": live["entries"],
                        "stored": False,
                    },
                    "series": series,
                }
            )
        applied = bool(available and running) and all(
            list(running_intervals.get(r["instrument_id"], [])) == r["intervals"] for r in rows
        )
        current = self.s.deployments.current()
        record, record_source = self.record_list(stored)
        return {
            "pending": stored is None,
            "record": {
                "instruments": record,
                "source": record_source,
                "env_default": list(self.s.cfg.record_instruments),
                "max": runtime_settings.MAX_RECORD_INSTRUMENTS,
            },
            "intervals": list(INTERVALS),
            "live_interval": LIVE_INTERVAL,
            "retention": {
                "days": retention_of(stored),
                "default": runtime_settings.DEFAULT_RETENTION_DAYS,
                "min": runtime_settings.MIN_RETENTION_DAYS,
                "max": runtime_settings.MAX_RETENTION_DAYS,
                "last_run": ((recorder.get("second_candles") or {}).get("retention") or {}).get(
                    "last_run"
                ),
                "deleted_rows_total": (
                    ((recorder.get("second_candles") or {}).get("retention") or {}).get(
                        "deleted_rows_total"
                    )
                ),
            },
            "instruments": rows,
            "recording": recording_view(stored, status, available),
            "node": {
                "available": available,
                "recording": bool(node_rec.get("enabled")),
                "second_candles_enabled": bool(running.get("enabled")),
                "applied": applied,
            },
            "recorder": {
                "alive": bool(recorder.get("alive")),
                "dropped_by_reason": recorder.get("dropped_by_reason") or {},
                "last_error": recorder.get("last_error"),
            },
            "restart": {
                "active_deployment": self._deployment_summary(current),
                "password_required": self.s._real_orders_deployment() is not None,
                "note": NOTES[2],
            },
            "notes": list(NOTES),
        }

    @staticmethod
    def _deployment_summary(current: dict[str, Any] | None) -> dict[str, Any] | None:
        if current is None:
            return None
        return {
            "id": current["id"],
            "strategy_name": current["strategy_name"],
            "environment": current["environment"],
            "instrument_id": current["instrument_id"],
            "places_orders": bool(current["places_orders"]),
            "dry_run": bool(current["dry_run"]),
        }

    async def _recorder(self, st: Any) -> dict[str, Any]:
        if st.redis is None:
            return {"alive": False}
        try:
            raw = await st.redis.get(st.config.recorder_status_key)
            if raw:
                return {"alive": True, **json.loads(raw)}
        except Exception:
            pass
        return {"alive": False}

    # ---- change ----------------------------------------------------------------------------
    def set_recording(
        self,
        changes: dict[str, Any],
        *,
        reset: bool = False,
        actor_client: str = "",
    ) -> dict[str, Any]:
        """
        Store live candle recording values (Patch D73). `changes` maps a key (`enabled`, `bar_spec`,
        `second_bars`) to its new value, or to None to go back to the `.env` value for that key; keys that
        are not in it stay as they are; `reset` removes the whole section. Strict (422 `bad_recording`). It
        never restarts the node: the keys are not part of the settings fingerprint, the node reads them
        when it next starts. No password and no acknowledgement are needed for that reason.
        """
        unknown = sorted(set(changes) - set(runtime_settings.RECORDING_KEYS))
        if unknown:
            raise DeployError(422, "bad_recording", f"unknown recording setting {unknown[0]!r}")
        with self.s.lock:
            doc = self.s.read()
            before = dict(doc.get(runtime_settings.RECORDING_KEY) or {})
            section = {} if reset else dict(before)
            for key, value in changes.items():
                if value is None:
                    section.pop(key, None)
                else:
                    section[key] = value
            try:
                clean, _ = runtime_settings.validate_recording(section, strict=True)
            except runtime_settings.SettingsFileError as exc:
                raise DeployError(422, "bad_recording", str(exc)) from None
            if clean == before:
                return {"saved": True, "changed": False, "node_restarts": False}
            turned_off = [
                key
                for key in ("enabled", "second_bars")
                if clean.get(key) is False and before.get(key) is not False
            ]
            if turned_off:
                # Patch D73 round 2: a second-candle strategy that is deployed would lose its candles at the
                # node's next start (any restart): refuse, plainly. Turning recording on or changing the
                # candle size stays allowed. Only the DEMO node's deployments count: the mainnet node never
                # reads this section.
                using = self.s.deployments.second_candle_deployments()
                if using:
                    first = using[0]
                    raise DeployError(
                        409,
                        "recording_in_use",
                        f"A deployed strategy uses second candles ({first['strategy_name']}, "
                        f"{first['id'][:8]}). Switching recording off would stop its candles at the "
                        "node's next start. Stop it first. Nothing was changed.",
                        {"deployments": using},
                    )
            doc.pop(runtime_settings.RECORDING_KEY, None)
            if clean:
                doc[runtime_settings.RECORDING_KEY] = clean
            self.s._write(doc)
            self.s._audit(
                "settings_recording",
                {
                    "recording": clean,
                    "previous_recording": before,
                    "node_restarts": False,
                    "client": actor_client,
                },
            )
        return {
            "saved": True,
            "changed": True,
            "node_restarts": False,
            "recording": clean,
            "note": RECORDING_NOTE,
        }

    def plan(
        self,
        second_intervals: dict[str, list[str]],
        retention_days: int,
        offered: list[dict[str, str]],
        record_instruments: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Validate a requested configuration against the stored one. Returns the new section, whether
        anything changed, and whether the node has to restart. Raises `DeployError` 422/409.
        `record_instruments` None keeps the stored list; a list replaces it (equal to the `.env`
        default: clears the override).
        """
        doc = self.s.read()
        before_list, _ = self.record_list(doc)
        override, after_list = self._resolve_record(doc, record_instruments, before_list)
        allowed = {o["instrument_id"] for o in offered} | set(after_list)
        unknown = sorted(set(second_intervals) - allowed)
        if unknown:
            raise DeployError(
                422,
                "instrument_not_offered",
                f"{unknown[0]} is not a recorded instrument of the node (offered: "
                f"{', '.join(sorted(allowed)) or 'none'}); adding other instruments is not supported",
            )
        raw: dict[str, Any] = {
            "second_intervals": second_intervals,
            "retention_days": retention_days,
        }
        try:
            section = runtime_settings.validate_market_data(raw)
        except runtime_settings.SettingsFileError as exc:
            raise DeployError(422, "bad_market_data", str(exc)) from None
        # an offered instrument that is not in the request gets the defaults (all four intervals)
        before_fp = runtime_settings.effective_fingerprint(doc)
        candidate = {k: v for k, v in doc.items() if k != "record_instruments"}
        candidate["market_data"] = section
        if override is not None:
            candidate["record_instruments"] = override
        after_fp = runtime_settings.effective_fingerprint(candidate)
        old_view = (
            {i: list(current_intervals(doc, i)) for i in allowed},
            retention_of(doc),
            sorted(before_list),
        )
        new_view = (
            {i: list(current_intervals(candidate, i)) for i in allowed},
            retention_of(candidate),
            sorted(after_list),
        )
        deployed = [d["instrument_id"] for d in self.s.deployments.active()]
        return {
            "doc": doc,
            "section": section,
            "record_override": override,
            "record_before": before_list,
            "record_after": after_list,
            "kept_for_deployment": [
                i for i in deployed if i in before_list and i not in after_list
            ],
            "changed": old_view != new_view,
            "restart_required": before_fp != after_fp,
            "before": old_view,
        }

    def _resolve_record(
        self, doc: dict[str, Any], requested: list[str] | None, current: list[str]
    ) -> tuple[list[str] | None, list[str]]:
        """
        `(override, effective)`: the list to store in settings.json (None = no override, the `.env`
        default applies) and the list the node will record. Raises `DeployError` 422.
        """
        stored = runtime_settings.record_instruments_for(doc)
        if requested is None:
            return (list(stored) if stored else None), current
        wanted = _normalise_ids(requested)
        if not wanted:
            raise DeployError(
                422, "bad_record_instruments", "choose at least one instrument to record"
            )
        if len(wanted) != len(requested):
            raise DeployError(
                422, "bad_record_instruments", "the recorded instruments list has duplicates"
            )
        default = list(self.s.cfg.record_instruments)
        if set(wanted) == set(default):
            return None, default  # the .env default again: no override
        if len(wanted) > runtime_settings.MAX_RECORD_INSTRUMENTS:
            raise DeployError(
                422,
                "too_many_instruments",
                f"at most {runtime_settings.MAX_RECORD_INSTRUMENTS} instruments can be recorded "
                f"({len(wanted)} chosen)",
            )
        try:
            checked = runtime_settings.validate_record_instruments(wanted)
        except runtime_settings.SettingsFileError as exc:
            raise DeployError(422, "bad_record_instruments", str(exc)) from None
        for instrument in checked:
            if instrument in current:
                continue  # already recorded: kept as it is, even if Bybit delisted it since
            row = self.s.db.instrument_get(instrument)
            if row is None:
                raise DeployError(
                    422,
                    "instrument_not_in_registry",
                    f"{instrument} is not in the instrument registry; pick it from the list "
                    "(use Sync now if it is new on Bybit)",
                )
            if row["delisted"] or str(row["status"]).lower() != "trading":
                raise DeployError(
                    422,
                    "instrument_not_trading",
                    f"{instrument} is not trading on Bybit (status {row['status']})",
                )
            contract = row.get("contract_type")
            if row["product"] != "SPOT" and contract and not contract.endswith("Perpetual"):
                raise DeployError(
                    422,
                    "instrument_not_perpetual",
                    f"{instrument} is a dated future ({contract}) that expires; only perpetual "
                    "contracts and spot pairs can be recorded (it can still be downloaded)",
                )
        return checked, checked

    def requirements(
        self, restart_required: bool, positions: dict[str, Any] | None
    ) -> dict[str, Any]:
        """
        What the save needs besides the session: acknowledging the restart when a deployment is
        active, and the platform password when it is an order-placing testnet/mainnet one.
        """
        current = self.s.deployments.current()
        return {
            "restart_required": restart_required,
            "active_deployment": self._deployment_summary(current),
            "ack_required": restart_required and current is not None,
            "password_required": restart_required and self.s._real_orders_deployment() is not None,
            "open_positions": positions,
        }

    def save(
        self,
        second_intervals: dict[str, list[str]],
        retention_days: int,
        offered: list[dict[str, str]],
        record_instruments: list[str] | None = None,
        *,
        acknowledge_restart: bool,
        password_verified: bool,
        positions: dict[str, Any] | None,
        actor_client: str = "",
    ) -> dict[str, Any]:
        """
        Store the configuration (call under the settings lock). The caller has checked the password
        when `requirements()["password_required"]`; `password_verified` repeats that fact so a
        change of the active deployment between the two steps cannot slip through.
        """
        with self.s.lock:
            plan = self.plan(second_intervals, retention_days, offered, record_instruments)
            need = self.requirements(plan["restart_required"], positions)
            if need["password_required"] and not password_verified:
                raise DeployError(
                    403,
                    "invalid_password",
                    "re-enter the platform password: an order-placing deployment is active and the "
                    "node restarts",
                )
            if need["ack_required"] and not acknowledge_restart:
                real = self.s._real_orders_deployment() is not None
                raise DeployError(
                    409,
                    "restart_ack_required",
                    "this restarts the node while a deployment is active; it resumes automatically"
                    + (
                        ", but its stop loss / take profit checks do not run during the restart "
                        "and open positions stay unprotected"
                        if real
                        else ""
                    )
                    + ". Acknowledge it explicitly to continue.",
                    {
                        "active_deployment": need["active_deployment"],
                        "open_positions": positions,
                        "password_required": need["password_required"],
                    },
                )
            if not plan["changed"]:
                return {"saved": True, "changed": False, "restart_required": False}
            doc = plan["doc"]
            doc["market_data"] = plan["section"]
            # top-level key (Patch 1.2): removed again when the .env list is restored
            doc.pop("record_instruments", None)
            if plan["record_override"] is not None:
                doc["record_instruments"] = plan["record_override"]
            self.s._write(doc)
            self.s._audit(
                "settings_market_data",
                {
                    "second_intervals": {
                        i: list(v) for i, v in plan["section"]["second_intervals"].items()
                    },
                    "retention_days": plan["section"]["retention_days"],
                    "previous_retention_days": plan["before"][1],
                    "record_instruments": plan["record_after"],
                    "previous_record_instruments": plan["record_before"],
                    "restart_required": plan["restart_required"],
                    "deployment": need["active_deployment"]["id"]
                    if need["active_deployment"]
                    else None,
                    "acknowledged_restart": bool(acknowledge_restart and need["ack_required"]),
                    "client": actor_client,
                },
            )
        return {
            "saved": True,
            "changed": True,
            "restart_required": plan["restart_required"],
            "node_restarts": plan["restart_required"],
            "retention_days": plan["section"]["retention_days"],
            "record_instruments": plan["record_after"],
            "kept_for_deployment": plan["kept_for_deployment"],
            "note": (
                "the node restarts to apply the new intervals (about 10-40 s); poll "
                "GET /api/settings/market-data"
                if plan["restart_required"]
                else "saved; no node restart is needed (the recorder picks the change up within "
                "about 30 s)"
            ),
        }
