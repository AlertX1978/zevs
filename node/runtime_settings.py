"""
Platform runtime settings shared by platform-api (writer) and the node (reader).

`settings.json` lives next to the deployment manifest in the `platform_deployments` volume
(read-write for platform-api, read-only for the node). It holds NO secrets:

    {"version": 1, "mode": "demo" | "testnet" | "mainnet",
     "paper": {"starting_balance": 10000.0, "leverage": 1, "epoch": "<uuid>", "reset_at": "..."},
     "key_revisions": {"testnet": 0, "mainnet": 0},
     "market_data": {"second_intervals": {"BTCUSDT-LINEAR.BYBIT": ["5-SECOND", ...]},
                     "retention_days": 7},          # optional (Patch 1.1a)
     "record_instruments": ["BTCUSDT-LINEAR.BYBIT", ...],   # optional (Patch 1.2), TOP-LEVEL
     "deployment_engine": "single" | "multi",       # optional (Patch D25), TOP-LEVEL
     "forecast": {"every_n": {"1-MINUTE": 20, ...}},  # optional (Patch 5.3), TOP-LEVEL
     "mainnet_trading": true,                        # optional (Patch D70), TOP-LEVEL, the mainnet node's own file only
     "recording": {"enabled": true, "bar_spec": "1-MINUTE-LAST", "second_bars": true},  # optional (D73), TOP-LEVEL, demo node only
     "updated_at": "...", "updated_by": "platform-api"}

* `mode` is the node's active mode (`demo` = local paper trading with the sandbox execution
  client, `testnet`/`mainnet` = the real Bybit environments with the user's keys).
* `paper.epoch` identifies one paper account. A reset creates a new epoch; the node then starts
  that account from `paper.starting_balance`.
* `key_revisions` are bumped when the stored key pair of an environment changes, so the
  supervisor restarts the node when the keys it is using were replaced.
* `market_data` (optional; a document without it is valid and means the defaults) selects, per
  recorded instrument, which stored second candles (5/10/15/30 s) the node builds and the recorder
  keeps, and how many days of them the recorder retains. An instrument that is not listed gets ALL
  four intervals. 1-second readings are live only and not configurable (never stored).
* `record_instruments` (optional top-level key, Patch 1.2; at most `MAX_RECORD_INSTRUMENTS`) is the list of
  instruments the node streams and records. When it is absent the node uses `BYBIT_INSTRUMENTS` of the
  `.env` (the default); when present it replaces that list. The deployed instrument is always streamed
  as well, whatever the list says.
* `deployment_engine` (optional top-level key, Patch D25) is the deployment engine of the node and the
  API. PRECEDENCE: the value in this document wins; `DEPLOYMENT_ENGINE` of `.env`/compose is only the
  DEFAULT for a document that has no value (or no document at all). `DEPLOYMENT_ENGINE_FROM_ENV=true`
  locks it the other way round: the environment value wins and the settings value is ignored. See
  `resolve_engine`.

* `forecast` (optional top-level key, Patch 5.3) holds the Kronos forecast block's Settings default
  "every N bars" per strategy interval: only the values that differ from the built-in defaults
  (`FORECAST_DEFAULT_EVERY`). A Kronos block that leaves its own N empty uses it; the node reads it when a
  strategy is built (a running strategy keeps its value), the API when a backtest is submitted. It never
  restarts the node (not part of `effective_fingerprint`).

* `mainnet_trading` (optional top-level key, Patch D70) is the "Real-money trading" switch of Settings. It is
  written by the API into the MAINNET node's own `settings.json` only (the demo node's file never holds it).
  Only the real value `true` counts as on; absent, `false`, a string, a number: off. The gate of the mainnet
  keys is open when the `.env` line holds the acknowledgement phrase OR this switch is on; ONE function,
  `mainnet_gate`, decides, and the node, its status and the API all use it. The mainnet node's fingerprint
  includes the opened gate, so a change of the gate restarts the node (see `effective_fingerprint`).

* `recording` (optional top-level key, Patch D73) is the live candle recording of the DEMO node (`RECORD_BARS`,
  `RECORD_BAR_SPEC`, `RECORD_SECOND_BARS` of the environment), set on the Settings screen (Market data card). Each of
  its three keys is optional; a key that is not stored means the `.env` value (the default). ONE function,
  `recording_effective`, decides. The node reads it when it STARTS: a change applies when the node next
  starts and is NOT part of `effective_fingerprint`, so it never restarts anything. The mainnet node's file
  never holds it (the mirror does not carry it) and a node pinned to another environment ignores it. A
  malformed value is dropped (the `.env` value counts) and reported in `recording_problems`, a derived
  read-only field that is never written to disk.

Standard library only (no Nautilus import), so it can be unit tested anywhere.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SETTINGS_VERSION = 1
SETTINGS_FILE = "settings.json"
MODES = ("demo", "testnet", "mainnet")
REAL_MODES = ("testnet", "mainnet")
MIN_STARTING_BALANCE = 10.0
MAX_STARTING_BALANCE = 1_000_000_000.0
MAX_LEVERAGE = 100
DEFAULT_STARTING_BALANCE = 10_000.0
DEFAULT_LEVERAGE = 1
PAPER_CURRENCY = "USDT"
PAPER_ACCOUNT_ID = "BYBIT-PAPER-001"
EPOCH_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MAX_FILE_BYTES = 64 * 1024

# ---- deployment engine (Patch D25) --------------------------------------------------------------
ENGINES = (
    "single",
    "multi",
)  # same values as `manifest.ENGINES` (kept here: this module stands alone)
DEFAULT_ENGINE = "single"
ENGINE_SOURCE_SETTINGS = "settings"  # the settings document names the engine
ENGINE_SOURCE_ENV = (
    "env"  # no value in the settings: DEPLOYMENT_ENGINE of the environment (default)
)
ENGINE_SOURCE_ENV_LOCKED = "env_locked"  # DEPLOYMENT_ENGINE_FROM_ENV=true: the environment wins
_TRUE_FLAGS = frozenset({"1", "true", "yes", "on", "y", "t"})

# ---- the real-money gate (Patch D70) --------------------------------------------------------------
MAINNET_CONFIRMATION = "I_UNDERSTAND_REAL_FUNDS"  # the phrase of the legacy `.env` line
MAINNET_GATE_ENV = "BYBIT_MAINNET_CONFIRM"  # the legacy `.env` line (still honoured)
MAINNET_TRADING_KEY = "mainnet_trading"  # the switch in the settings document
GATE_SOURCE_ENV = "env"  # only the `.env` line opens the gate
GATE_SOURCE_SWITCH = "switch"  # only the Settings switch opens it
GATE_SOURCE_BOTH = "both"  # both do

# ---- Kronos forks kept in memory (Patch D73) -----------------------------------------------------------
# The number chosen on the Settings screen for the forecaster (top level, so an older node or API that
# validates the document drops it instead of refusing the whole file). The API reads it and tells the running
# forecaster; the node never uses it and it is not part of `effective_fingerprint`.
KRONOS_FORKS_KEY = "kronos_forks_in_memory"
MAX_KRONOS_FORKS = 8  # the old range of FORECASTER_FORKS_IN_MEMORY; the forecaster refuses more than its memory fits

# ---- live candle recording (Patch D73) ----------------------------------------------------------------
RECORDING_KEY = "recording"  # the section in the settings document
RECORDING_PROBLEMS_KEY = "recording_problems"  # derived at read time, never written
RECORDING_KEYS = ("enabled", "bar_spec", "second_bars")
# Bybit-streamable bar specifications (crates/adapters/bybit/src/common/parse.rs `bar_spec_to_bybit_interval`);
# `node/settings.py` uses the same table for `RECORD_BAR_SPEC`
RECORD_BAR_STEPS = {
    "MINUTE": (1, 3, 5, 15, 30),
    "HOUR": (1, 2, 4, 6, 12),
    "DAY": (1,),
}
DEFAULT_RECORD_BAR_SPEC = "1-MINUTE-LAST"
RECORDING_SOURCE_SETTINGS = "settings"
RECORDING_SOURCE_ENV = "env"

# ---- market data: second candles (Patch 1.1a) ---------------------------------------------------
SECOND_INTERVALS = ("5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND")  # stored candle intervals
LIVE_SECOND_INTERVAL = "1-SECOND"  # live readings: on the message bus only, never stored
DEFAULT_RETENTION_DAYS = 7
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 90
MAX_MARKET_INSTRUMENTS = 64
MAX_RECORD_INSTRUMENTS = 20  # Patch 1.2: instruments the node can be told to record (settings list)
# Only products Bybit streams trades for (no options); symbols are upper-case letters and digits.
MARKET_INSTRUMENT_RE = re.compile(r"^[A-Z0-9_]{1,40}-(SPOT|LINEAR|INVERSE)\.BYBIT$")
MARKET_DATA_KEYS = frozenset({"second_intervals", "retention_days"})

# ---- Kronos forecasts (Patch 5.3) ---------------------------------------------------------------
# Every interval a Bars block can use (the compiler registry's `STRATEGY_INTERVALS`; a test keeps the two equal)
FORECAST_INTERVALS = (
    "5-SECOND",
    "10-SECOND",
    "15-SECOND",
    "30-SECOND",
    "1-MINUTE",
    "3-MINUTE",
    "5-MINUTE",
    "15-MINUTE",
    "30-MINUTE",
    "1-HOUR",
    "2-HOUR",
    "4-HOUR",
    "6-HOUR",
    "12-HOUR",
    "1-DAY",
)
# "refresh the forecast every N bars" when a Kronos block leaves its own N empty. A forecast takes seconds on
# the CPU (about 3 s at lookback 400 / horizon 30, 0.4 s at 128 / 10), so the short intervals refresh
# rarely; from 15 minutes up every bar is cheap in live use.
FORECAST_DEFAULT_EVERY: dict[str, int] = {
    "5-SECOND": 30,
    "10-SECOND": 30,
    "15-SECOND": 30,
    "30-SECOND": 30,
    "1-MINUTE": 15,
    "3-MINUTE": 5,
    "5-MINUTE": 5,
    "15-MINUTE": 1,
    "30-MINUTE": 1,
    "1-HOUR": 1,
    "2-HOUR": 1,
    "4-HOUR": 1,
    "6-HOUR": 1,
    "12-HOUR": 1,
    "1-DAY": 1,
}
FORECAST_MIN_EVERY = 1
FORECAST_MAX_EVERY = 1000
FORECAST_KEYS = frozenset({"every_n"})


class SettingsFileError(ValueError):
    """
    The runtime settings document is malformed or unsafe.
    """


def default_settings(epoch: str, now_iso: str = "") -> dict[str, Any]:
    """
    The document created when none exists yet: paper mode, nothing configured.
    """
    return {
        "version": SETTINGS_VERSION,
        "mode": "demo",
        "paper": {
            "starting_balance": DEFAULT_STARTING_BALANCE,
            "leverage": DEFAULT_LEVERAGE,
            "epoch": epoch,
            "reset_at": now_iso,
        },
        "key_revisions": {"testnet": 0, "mainnet": 0},
        "updated_at": now_iso,
        "updated_by": "platform-api",
    }


def _number(value: Any, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsFileError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < low or number > high:
        raise SettingsFileError(f"{name} must be between {low:g} and {high:g}")
    return number


def validate_market_data(raw: Any) -> dict[str, Any]:
    """
    Validate and normalise the `market_data` section (strict: unknown keys, instruments or
    intervals are errors). Returns ``{"second_intervals": {instrument: [interval, ...]},
    "retention_days": n}`` with canonical interval order and sorted instruments.
    """
    if not isinstance(raw, Mapping):
        raise SettingsFileError("market_data must be an object")
    unknown = sorted(str(k) for k in set(raw) - MARKET_DATA_KEYS)
    if unknown:
        raise SettingsFileError(f"market_data has unknown keys: {', '.join(unknown)}")
    per_instrument = raw.get("second_intervals", {})
    if not isinstance(per_instrument, Mapping):
        raise SettingsFileError("market_data.second_intervals must be an object")
    if len(per_instrument) > MAX_MARKET_INSTRUMENTS:
        raise SettingsFileError(f"market_data lists more than {MAX_MARKET_INSTRUMENTS} instruments")
    clean: dict[str, list[str]] = {}
    for instrument, intervals in per_instrument.items():
        if not isinstance(instrument, str) or not MARKET_INSTRUMENT_RE.fullmatch(instrument):
            raise SettingsFileError(
                f"market_data instrument {str(instrument)[:60]!r} is not a SPOT/LINEAR/INVERSE "
                "Bybit instrument id such as BTCUSDT-LINEAR.BYBIT"
            )
        if isinstance(intervals, (str, bytes)) or not isinstance(intervals, (list, tuple)):
            raise SettingsFileError(f"market_data intervals of {instrument} must be a list")
        bad = [i for i in intervals if not isinstance(i, str) or i not in SECOND_INTERVALS]
        if bad:
            raise SettingsFileError(
                f"market_data interval {str(bad[0])[:30]!r} of {instrument} is not one of "
                f"{', '.join(SECOND_INTERVALS)}"
            )
        clean[instrument] = [i for i in SECOND_INTERVALS if i in intervals]
    retention = raw.get("retention_days", DEFAULT_RETENTION_DAYS)
    if isinstance(retention, bool) or not isinstance(retention, int):
        raise SettingsFileError("market_data.retention_days must be an integer")
    if not MIN_RETENTION_DAYS <= retention <= MAX_RETENTION_DAYS:
        raise SettingsFileError(
            f"market_data.retention_days must be between {MIN_RETENTION_DAYS} and "
            f"{MAX_RETENTION_DAYS}"
        )
    out: dict[str, Any] = {
        "second_intervals": dict(sorted(clean.items())),
        "retention_days": retention,
    }
    return out


def validate_forecast(raw: Any) -> dict[str, Any]:
    """
    Validate and normalise the `forecast` section (strict: unknown keys / intervals are errors). Returns
    ``{"every_n": {interval: n}}`` holding only the values that differ from `FORECAST_DEFAULT_EVERY`,
    in the canonical interval order.
    """
    if not isinstance(raw, Mapping):
        raise SettingsFileError("forecast must be an object")
    unknown = sorted(str(k) for k in set(raw) - FORECAST_KEYS)
    if unknown:
        raise SettingsFileError(f"forecast has unknown keys: {', '.join(unknown)}")
    every = raw.get("every_n", {})
    if not isinstance(every, Mapping):
        raise SettingsFileError("forecast.every_n must be an object")
    clean: dict[str, int] = {}
    for interval, n in every.items():
        if not isinstance(interval, str) or interval not in FORECAST_INTERVALS:
            raise SettingsFileError(
                f"forecast.every_n interval {str(interval)[:30]!r} is not one of "
                f"{', '.join(FORECAST_INTERVALS)}"
            )
        if isinstance(n, bool) or not isinstance(n, int):
            raise SettingsFileError(f"forecast.every_n[{interval}] must be a whole number of bars")
        if not FORECAST_MIN_EVERY <= n <= FORECAST_MAX_EVERY:
            raise SettingsFileError(
                f"forecast.every_n[{interval}] must be between {FORECAST_MIN_EVERY} and "
                f"{FORECAST_MAX_EVERY}"
            )
        if n != FORECAST_DEFAULT_EVERY[interval]:
            clean[interval] = n
    return {"every_n": {i: clean[i] for i in FORECAST_INTERVALS if i in clean}}


def forecast_every_for(doc: Mapping[str, Any] | None, interval: str) -> int | None:
    """
    The Settings default "every N bars" of a Kronos block for `interval` (the stored value, else the
    built-in default); None for an interval a Bars block cannot use.
    """
    stored = ((doc or {}).get("forecast") or {}).get("every_n") or {}
    value = stored.get(interval)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return FORECAST_DEFAULT_EVERY.get(interval)


def validate_record_instruments(raw: Any) -> list[str]:
    """
    Validate the settings list of recorded instruments: 1 to `MAX_RECORD_INSTRUMENTS` distinct
    SPOT/LINEAR/INVERSE Bybit instrument ids. Returns it sorted.
    """
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise SettingsFileError("record_instruments must be a list")
    if not raw:
        raise SettingsFileError("record_instruments must not be empty")
    if len(raw) > MAX_RECORD_INSTRUMENTS:
        raise SettingsFileError(
            f"record_instruments lists more than {MAX_RECORD_INSTRUMENTS} instruments"
        )
    seen: set[str] = set()
    for instrument in raw:
        if not isinstance(instrument, str) or not MARKET_INSTRUMENT_RE.fullmatch(instrument):
            raise SettingsFileError(
                f"record_instruments entry {str(instrument)[:60]!r} is not a "
                "SPOT/LINEAR/INVERSE Bybit instrument id such as BTCUSDT-LINEAR.BYBIT"
            )
        if instrument in seen:
            raise SettingsFileError(f"record_instruments lists {instrument} twice")
        seen.add(instrument)
    return sorted(seen)


def record_instruments_for(doc: Mapping[str, Any] | None) -> tuple[str, ...] | None:
    """
    The recorded instruments chosen in the settings document (top-level key, so a node or API from
    before Patch 1.2 ignores it and keeps using `BYBIT_INSTRUMENTS`), or None when never set.
    """
    listed = (doc or {}).get("record_instruments")
    return tuple(listed) if listed else None


def normalise_record_bar_spec(value: Any) -> str:
    """
    A stored candle size, as strict as `RECORD_BAR_SPEC` of the environment (`settings.parse_record_bar_spec`):
    `<step>-<MINUTE|HOUR|DAY>-LAST` with a step Bybit streams. Returns the canonical text; raises
    `SettingsFileError`. An empty value is an error here (in the environment it means the default).
    """
    if not isinstance(value, str) or not value.strip():
        raise SettingsFileError("recording.bar_spec must be a candle size such as 1-MINUTE-LAST")
    parts = value.strip().upper().split("-")
    if len(parts) != 3 or parts[2] != "LAST" or not parts[0].isdigit():
        raise SettingsFileError(
            f"recording.bar_spec {value[:30]!r} is invalid; expected <step>-<MINUTE|HOUR|DAY>-LAST, "
            f"e.g. {DEFAULT_RECORD_BAR_SPEC}"
        )
    step, unit = int(parts[0]), parts[1]
    if unit not in RECORD_BAR_STEPS or step not in RECORD_BAR_STEPS[unit]:
        allowed = "; ".join(f"{u}: {', '.join(map(str, s_))}" for u, s_ in RECORD_BAR_STEPS.items())
        raise SettingsFileError(
            f"recording.bar_spec {value[:30]!r} is not streamable by Bybit ({allowed})"
        )
    return f"{step}-{unit}-LAST"


def validate_recording(raw: Any, *, strict: bool = True) -> tuple[dict[str, Any], list[str]]:
    """
    Validate the `recording` section: ``(clean, problems)``. `clean` holds only the valid keys
    (`enabled` and `second_bars` as real booleans, `bar_spec` canonical). `strict` raises
    `SettingsFileError` on the first problem (what the API does on a save); otherwise the bad keys are
    dropped and listed in `problems` (what a reader does: a malformed value never takes the document
    down, and the `.env` value counts for that key).
    """
    problems: list[str] = []
    clean: dict[str, Any] = {}
    if not isinstance(raw, Mapping):
        problems.append("recording must be an object")
        raw = {}
    for key in sorted(str(k) for k in set(raw) - set(RECORDING_KEYS)):
        problems.append(f"recording has an unknown key {key[:30]!r}")
    for key in ("enabled", "second_bars"):
        if key in raw:
            if isinstance(raw[key], bool):
                clean[key] = raw[key]
            else:
                problems.append(f"recording.{key} must be true or false")
    if "bar_spec" in raw:
        try:
            clean["bar_spec"] = normalise_record_bar_spec(raw["bar_spec"])
        except SettingsFileError as exc:
            problems.append(str(exc))
    if strict and problems:
        raise SettingsFileError(problems[0])
    return {k: clean[k] for k in RECORDING_KEYS if k in clean}, problems


def recording_effective(
    env_default: Mapping[str, Any] | None, doc: Mapping[str, Any] | None
) -> dict[str, Any]:
    """
    THE decision of the live candle recording: ``{"enabled", "bar_spec", "second_bars", "sources",
    "problems"}``. A key stored in `doc["recording"]` wins; a key that is not stored (or is malformed) takes
    the value of `env_default` (`RECORD_BARS`, `RECORD_BAR_SPEC`, `RECORD_SECOND_BARS` of the environment, parsed by
    the caller); `sources` says which (`settings` or `env`). Never raises. `env_default` None (the API
    that has not heard from the node) leaves the values of unstored keys None. The node
    (`settings.load_settings`), its status and the API use this one function.
    """
    stored: dict[str, Any] = {}
    problems: list[str] = []
    if isinstance(doc, Mapping) and doc.get(RECORDING_KEY) is not None:
        stored, problems = validate_recording(doc[RECORDING_KEY], strict=False)
    if isinstance(doc, Mapping):
        carried = doc.get(RECORDING_PROBLEMS_KEY)
        for text in carried if isinstance(carried, (list, tuple)) else ():
            if isinstance(text, str) and text not in problems:
                problems.append(text)
    defaults = env_default or {}
    values: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for key in RECORDING_KEYS:
        if key in stored:
            values[key] = stored[key]
            sources[key] = RECORDING_SOURCE_SETTINGS
        else:
            values[key] = defaults.get(key)
            sources[key] = RECORDING_SOURCE_ENV
    return {**values, "sources": sources, "problems": problems}


def engine_for(doc: Mapping[str, Any] | None) -> str | None:
    """
    The deployment engine chosen in the settings document, or None when never set (top-level key, so
    a node or API from before Patch D25 ignores it).
    """
    value = (doc or {}).get("deployment_engine")
    return value if value in ENGINES else None


def mainnet_switch_on(doc: Mapping[str, Any] | None) -> bool:
    """
    Whether the "Real-money trading" switch is on in the settings document. Strict: only the JSON value
    `true` counts; a missing document, a missing key, `false`, a string, a number or anything else is off.
    """
    if not isinstance(doc, Mapping):
        return False
    return doc.get(MAINNET_TRADING_KEY) is True


def mainnet_gate(
    env: Mapping[str, str] | None, doc: Mapping[str, Any] | None
) -> tuple[bool, str | None]:
    """
    THE decision whether the mainnet keys may be used: ``(open, source)``. Open when the `.env` line
    `BYBIT_MAINNET_CONFIRM` holds the exact acknowledgement phrase (kept for installs that have it) OR the
    Settings switch is on in `doc`. `source` is "env", "switch" or "both" while open, None while closed.
    Never raises: a missing environment, a missing document or a malformed value means "not open from
    that source". The node (`settings.load_settings`), its status (`node_status`), the supervisor and the
    API all call this one function; nothing reads the switch or the line anywhere else.
    """
    line = ((env or {}).get(MAINNET_GATE_ENV) or "").strip() == MAINNET_CONFIRMATION
    switch = mainnet_switch_on(doc)
    if line and switch:
        return True, GATE_SOURCE_BOTH
    if line:
        return True, GATE_SOURCE_ENV
    if switch:
        return True, GATE_SOURCE_SWITCH
    return False, None


def status_gate_open(status: Mapping[str, Any] | None) -> bool:
    """
    Whether a PUBLISHED node status says the real-money gate is open (`mainnet_confirm_set`, the combined
    gate the node computed with `mainnet_gate`). The API reads the gate only through this function: it can
    neither read the `.env` file nor trust anything but what the node process reports. No status: closed.
    """
    return isinstance(status, Mapping) and status.get("mainnet_confirm_set") is True


def env_flag(env: Mapping[str, str], name: str) -> bool:
    """
    A boolean environment variable (`true`/`1`/`yes`/`on`); unset or anything else is False.
    """
    return (env.get(name) or "").strip().lower() in _TRUE_FLAGS


def resolve_engine(
    doc: Mapping[str, Any] | None, env_default: str | None, *, locked: bool = False
) -> tuple[str | None, str]:
    """
    The effective deployment engine and where it comes from: ``(engine, source)``.

    * `locked` (`DEPLOYMENT_ENGINE_FROM_ENV=true`): the environment value, source "env_locked";
    * else the settings value when the document has one: source "settings";
    * else the environment default (`DEPLOYMENT_ENGINE`, "single" when unset): source "env".

    `env_default` is None when the environment value is invalid; the engine is then None unless the
    settings supply one (the node rejects an invalid environment value only when it is actually used).
    """
    if locked:
        return env_default, ENGINE_SOURCE_ENV_LOCKED
    chosen = engine_for(doc)
    if chosen is not None:
        return chosen, ENGINE_SOURCE_SETTINGS
    return env_default, ENGINE_SOURCE_ENV


def second_intervals_for(
    market_data: Mapping[str, Any] | None, instrument_id: str
) -> tuple[str, ...]:
    """
    The stored second-candle intervals enabled for `instrument_id`, in canonical order. No
    section, or an instrument that is not listed in it, means ALL of `SECOND_INTERVALS`.
    """
    if not market_data:
        return SECOND_INTERVALS
    listed = (market_data.get("second_intervals") or {}).get(instrument_id)
    if listed is None:
        return SECOND_INTERVALS
    return tuple(i for i in SECOND_INTERVALS if i in listed)


def retention_days_for(market_data: Mapping[str, Any] | None) -> int:
    """
    Days of second candles the recorder keeps (default `DEFAULT_RETENTION_DAYS`).
    """
    if not market_data:
        return DEFAULT_RETENTION_DAYS
    return int(market_data.get("retention_days", DEFAULT_RETENTION_DAYS))


def validate_settings(doc: Mapping[str, Any]) -> dict[str, Any]:
    """
    Validate and normalise a settings document; raises `SettingsFileError`.
    """
    if not isinstance(doc, Mapping):
        raise SettingsFileError("settings must be a JSON object")
    if doc.get("version") != SETTINGS_VERSION:
        raise SettingsFileError(f"unsupported settings version {doc.get('version')!r}")
    mode = doc.get("mode")
    if mode not in MODES:
        raise SettingsFileError(f"mode must be one of {', '.join(MODES)}")
    paper = doc.get("paper")
    if not isinstance(paper, Mapping):
        raise SettingsFileError("paper section missing")
    epoch = paper.get("epoch")
    if not isinstance(epoch, str) or not EPOCH_RE.fullmatch(epoch):
        raise SettingsFileError("paper.epoch is invalid")
    leverage = paper.get("leverage", DEFAULT_LEVERAGE)
    if isinstance(leverage, bool) or not isinstance(leverage, int):
        raise SettingsFileError("paper.leverage must be an integer")
    if not 1 <= leverage <= MAX_LEVERAGE:
        raise SettingsFileError(f"paper.leverage must be between 1 and {MAX_LEVERAGE}")
    revisions = doc.get("key_revisions") or {}
    if not isinstance(revisions, Mapping):
        raise SettingsFileError("key_revisions must be an object")
    clean_revisions: dict[str, int] = {}
    for env in REAL_MODES:
        value = revisions.get(env, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SettingsFileError(f"key_revisions.{env} must be a non-negative integer")
        clean_revisions[env] = value
    out: dict[str, Any] = {
        "version": SETTINGS_VERSION,
        "mode": mode,
        "paper": {
            "starting_balance": _number(
                paper.get("starting_balance", DEFAULT_STARTING_BALANCE),
                "paper.starting_balance",
                MIN_STARTING_BALANCE,
                MAX_STARTING_BALANCE,
            ),
            "leverage": leverage,
            "epoch": epoch,
            "reset_at": str(paper.get("reset_at", ""))[:40],
        },
        "key_revisions": clean_revisions,
        "updated_at": str(doc.get("updated_at", ""))[:40],
        "updated_by": str(doc.get("updated_by", ""))[:40],
    }
    # optional section: documents written before it existed stay exactly as they were
    if doc.get("market_data") is not None:
        out["market_data"] = validate_market_data(doc["market_data"])
    # Patch 1.2: top-level and optional; the pre-1.2 validators drop unknown top-level keys
    if doc.get("record_instruments") is not None:
        out["record_instruments"] = validate_record_instruments(doc["record_instruments"])
    # Patch D25: top-level and optional as well
    if doc.get("deployment_engine") is not None:
        engine = doc["deployment_engine"]
        if not isinstance(engine, str) or engine not in ENGINES:
            raise SettingsFileError(f"deployment_engine must be one of {', '.join(ENGINES)}")
        out["deployment_engine"] = engine
    # Patch 5.3: top-level and optional too (older validators drop it)
    if doc.get("forecast") is not None:
        out["forecast"] = validate_forecast(doc["forecast"])
    # Patch D70: the real-money switch. Lenient on purpose: only the real value `true` is kept, any other
    # value is dropped (= off) instead of making the whole document unusable, so a malformed value can
    # never open the gate and never takes the node's settings down with it.
    if mainnet_switch_on(doc):
        out[MAINNET_TRADING_KEY] = True
    # Patch D73: the number of Kronos forks chosen for the forecaster's memory. Lenient like the switch: a value that is not a
    # whole number from 1 to MAX_KRONOS_FORKS is dropped (= not stored, the forecaster's own default counts).
    forks = doc.get(KRONOS_FORKS_KEY)
    if isinstance(forks, int) and not isinstance(forks, bool) and 1 <= forks <= MAX_KRONOS_FORKS:
        out[KRONOS_FORKS_KEY] = forks
    # Patch D73: the recording section. Lenient on read like the switch: bad keys are dropped and named in the
    # derived `recording_problems` (never written back), so a malformed value never makes the document unusable.
    if doc.get(RECORDING_KEY) is not None:
        clean_recording, recording_problems = validate_recording(doc[RECORDING_KEY], strict=False)
        if clean_recording:
            out[RECORDING_KEY] = clean_recording
        if recording_problems:
            out[RECORDING_PROBLEMS_KEY] = recording_problems
    return out


# every top-level key this version writes or removes itself; `write_settings` keeps any other one
KNOWN_KEYS = frozenset(
    {
        "version",
        "mode",
        "paper",
        "key_revisions",
        "updated_at",
        "updated_by",
        "market_data",
        "record_instruments",
        "deployment_engine",
        "forecast",
        MAINNET_TRADING_KEY,
        KRONOS_FORKS_KEY,
        RECORDING_KEY,
        RECORDING_PROBLEMS_KEY,
    }
)


def _unknown_keys(target: Path) -> dict[str, Any]:
    """
    The top-level keys of the stored file that this version does not know (another version wrote them). Empty when
    there is no readable file: writing settings never fails because of the old one.
    """
    try:
        stored = json.loads(target.read_text(encoding="utf-8"))
        return {k: v for k, v in stored.items() if k not in KNOWN_KEYS}
    except (OSError, ValueError, AttributeError, RecursionError):
        return {}


def settings_path(directory: str | os.PathLike[str]) -> Path:
    return Path(directory) / SETTINGS_FILE


def write_settings(directory: str | os.PathLike[str], doc: Mapping[str, Any]) -> str:
    """
    Validate and atomically publish `doc`; returns the SHA-256 of the written file.
    """
    clean = validate_settings(doc)
    clean.pop(RECORDING_PROBLEMS_KEY, None)  # derived at read time, never stored
    target = settings_path(directory)
    clean = {**_unknown_keys(target), **clean}
    payload = json.dumps(clean, indent=2, sort_keys=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if hasattr(os, "O_DIRECTORY"):
        try:
            dir_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    return hashlib.sha256(payload.encode()).hexdigest()


def read_settings(
    directory: str | os.PathLike[str],
) -> tuple[dict[str, Any], str] | None:
    """
    Read and validate the settings. ``(document, file_sha256)``, or None if the file is absent.

    Raises
    ------
    SettingsFileError
        If the file exists but is unreadable, too large or invalid.

    """
    path = settings_path(directory)
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise SettingsFileError("settings file is too large")
        text = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SettingsFileError(f"cannot read settings: {exc.strerror or 'error'}") from None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SettingsFileError(f"settings are not valid JSON: {exc}") from None
    return validate_settings(raw), hashlib.sha256(text.encode()).hexdigest()


def effective_fingerprint(
    doc: Mapping[str, Any] | None,
    *,
    engine_locked: bool = False,
    environment: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """
    Change detector for the supervisor: only what changes the NODE's behaviour restarts it.

    * `mode` always;
    * the paper epoch (a reset) while in demo mode; a leverage/starting-balance edit alone does not
      restart the node (it applies when the paper account is (re)started or reset);
    * the key revision of the active real environment;
    * the second-candle intervals that differ from the default (all four), so a document without
      `market_data`, or with the defaults spelled out, keeps the fingerprint it always had. The
      retention period only concerns the recorder and never restarts the node;
    * the chosen recorded instruments (Patch 1.2), when the list is set;
    * NOT the `recording` section (Patch D73): live candle recording is read when the node starts, so a
      change of it never restarts the node (pinned by tests);
    * the deployment engine (Patch D25), when the document names one and the environment does not lock
      it: a switch restarts the node into the other engine.

    Patch D62a: `environment` is the environment a node service is pinned to (`NODE_ENVIRONMENT`). It
    replaces the document's `mode` here, so the global `mode` of the file can never restart a pinned node
    and a pinned node follows the keys of ITS environment only. Left None, nothing changes.

    Patch D70: for a node PINNED to the mainnet environment (`environment`; an unpinned legacy node never) the
    fingerprint also holds the OPENED gate (`mainnet_gate` of `env`
    and the document: the `.env` line or the switch). Turning the switch on or off therefore restarts the
    mainnet node exactly when the gate really changes; with the `.env` line already open, toggling the switch
    changes nothing and restarts nothing. Closed gate: no part, so every older fingerprint stays the same,
    and a demo or testnet node is never touched by it.
    """
    if doc is None:
        return None
    mode = environment or doc["mode"]
    parts: dict[str, Any] = {"mode": mode}
    if mode == "demo":
        parts["epoch"] = doc["paper"]["epoch"]
    else:
        parts["key_revision"] = doc["key_revisions"][mode]
    if environment == "mainnet" and mainnet_gate(env, doc)[0]:
        parts["mainnet_gate"] = True
    custom = {
        instrument: list(intervals)
        for instrument, intervals in (
            (doc.get("market_data") or {}).get("second_intervals") or {}
        ).items()
        if tuple(intervals) != SECOND_INTERVALS
    }
    if custom:
        parts["second_intervals"] = dict(sorted(custom.items()))
    chosen = record_instruments_for(doc)
    if chosen is not None:  # absent for every document written before Patch 1.2: same fingerprint
        parts["record_instruments"] = sorted(chosen)
    engine = None if engine_locked else engine_for(doc)
    if engine is not None:  # absent for every document written before Patch D25: same fingerprint
        parts["deployment_engine"] = engine
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def read_fingerprint(
    directory: str | os.PathLike[str],
    *,
    engine_locked: bool = False,
    environment: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """
    `effective_fingerprint` of the settings file on disk; an unreadable file counts as a distinct
    fingerprint so a broken file is noticed (the node then falls back safely).
    """
    try:
        loaded = read_settings(directory)
    except SettingsFileError:
        return "invalid"
    return effective_fingerprint(
        loaded[0] if loaded else None,
        engine_locked=engine_locked,
        environment=environment,
        env=env,
    )
