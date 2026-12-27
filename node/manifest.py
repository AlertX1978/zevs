"""
Deployment manifest shared by the platform API (writer) and the node (reader).

Standard library only, no Nautilus import, so it can be unit tested anywhere. The API writes
`active.json` into the `platform_deployments` volume (read-only for the node); the node's
supervisor watches it and `run_node.py` loads it on start. The module source travels INSIDE the
manifest together with its SHA-256, so the node never executes anything that does not hash to
the recorded value.

A manifest has `action` "deploy" or "stop". "stop" keeps the audit trail and tells the node to
run without any platform strategy (the node's previous data-only behaviour).

Patch 3.0 (deployment engine): with `DEPLOYMENT_ENGINE=multi` there is one manifest FILE PER
DEPLOYMENT, `active/<deployment_id>.json` (a deploy manifest; a stop is the file's removal). The
single-deployment engine keeps using `active.json`. Every deploy manifest carries a `slot`: a short,
deterministic code derived from its instrument (`slot_for`), which names the strategy
(`GraphStrategy-<slot>`) and its order id tag, so the id is stable per instrument and unique per
account (a coin can be used by one deployment only).

Patch 3.1 (multi-instrument deployments): a deploy manifest may carry `instruments`, a list of
`{instrument_id, bar_type}` (1..MAX_ACTIVE_DEPLOYMENTS entries; the first equals the top-level
`instrument_id` / `bar_type`, which old readers keep using). The node runs ONE strategy instance per
instrument, each as `GraphStrategy-<slot of its instrument>`; `expand_entries` turns a manifest
into one per-instance entry (a "unit": key `<deployment id>:<slot>`) so that the engine's per-slot
logic is unchanged. A manifest without `instruments` is a single-instrument deployment, exactly as in 3.0.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1
ACTIVE_FILE = "active.json"
# Patch 3.0: the multi-deployment engine keeps one manifest file per deployment in this folder
ACTIVE_DIR = "active"
LEGACY_MIGRATED_SUFFIX = ".migrated"
SWITCHED_SUFFIX = (
    ".switched"  # Patch D25: `active/<id>.json` hidden after a switch back to the single engine
)
ENGINES = ("single", "multi")
DEFAULT_ENGINE = "single"
# The most deployments one node runs at once (each is a strategy sharing the node's event loop)
MAX_ACTIVE_DEPLOYMENTS = 20
SLOT_LENGTH = 5
MAX_MANIFEST_FILE_BYTES = 1_000_000
DEPLOYMENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
ENVIRONMENTS = ("demo", "testnet", "mainnet")
MAINNET_PHRASE = "TRADE REAL MONEY ON MAINNET"
INSTRUMENT_RE = re.compile(r"^[A-Z0-9]{2,20}-(SPOT|LINEAR|INVERSE)\.BYBIT$")
MAX_MODULE_BYTES = 256 * 1024
RATE_RE = re.compile(r"^\d{1,6}/\d{2}:\d{2}:\d{2}$")
# Chunked exits submit up to 5 reduce-only orders per bar (compiler MAX_CLOSE_ORDERS_PER_BAR); a
# slower submit-rate limit than this would make the risk engine deny part of an exit.
MIN_SUBMIT_RATE_PER_SECOND = 10.0
# Patch D4: leverage that scales "% of equity" sizing (the exchange's own leverage is never changed)
MAX_SIZING_LEVERAGE = 100.0
# Patch 2.1: input parameters of a graph strategy (name -> number). The ranges are enforced by the
# strategy module itself (and by the API before publishing); here only the shape is validated.
MAX_INPUTS = 32
INPUT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")
MAX_INPUT_ABS = 1e12
# Patch 3.2: the user's name for a deployment ("<strategy> v<version> | <coins> | <inputs>", editable).
# It only labels the deployment in the UI; nothing in the node depends on it.
MAX_LABEL = 120


def clean_label(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ManifestError("label must be text")
    text = " ".join(value.split())
    if any(ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cf" for ch in text):
        raise ManifestError("label must not contain control or invisible formatting characters")
    if len(text) > MAX_LABEL:
        raise ManifestError(f"label is too long (max {MAX_LABEL} characters)")
    return text or None


def _inputs(value: Any) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, Mapping) or len(value) > MAX_INPUTS:
        raise ManifestError(f"inputs must be an object with at most {MAX_INPUTS} entries")
    out: dict[str, float] = {}
    for name, raw in value.items():
        if not isinstance(name, str) or not INPUT_NAME_RE.fullmatch(name):
            raise ManifestError("inputs: names are letters, digits and _ (max 32)")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ManifestError(f"inputs.{name} must be a number")
        try:
            number = float(raw)
        except OverflowError:
            raise ManifestError(f"inputs.{name} is out of range") from None
        if not math.isfinite(number) or abs(number) > MAX_INPUT_ABS:
            raise ManifestError(f"inputs.{name} must be a finite number up to {MAX_INPUT_ABS:g}")
        out[name] = number
    return out


def _instruments(
    value: Any, instrument_id: str, bar_type: str, *, places_orders: bool = False
) -> list[dict[str, Any]]:
    """
    Patch 3.1: validate the optional `instruments` list of a multi-instrument deployment. Returns
    the normalised list, or [] when the manifest has none (a single-instrument deployment). An entry
    may carry its own `max_position_qty` (a quantity in that coin's units: one number cannot suit
    BTC and DOGE); an order-placing deployment must give one for every coin.
    """
    if value is None:
        return []
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ACTIVE_DEPLOYMENTS:
        raise ManifestError(f"instruments must be a list of 1 to {MAX_ACTIVE_DEPLOYMENTS} entries")
    out: list[dict[str, Any]] = []
    slots: set[str] = set()
    for entry in value:
        if not isinstance(entry, Mapping):
            raise ManifestError("instruments: each entry must be an object")
        iid, btype = entry.get("instrument_id"), entry.get("bar_type")
        if not isinstance(iid, str) or not INSTRUMENT_RE.fullmatch(iid):
            raise ManifestError("instruments: an instrument_id is invalid")
        if not isinstance(btype, str) or not btype.startswith(iid + "-"):
            raise ManifestError(f"instruments: bar_type must belong to {iid}")
        slot = slot_for(iid)
        if slot in slots:
            raise ManifestError(f"instruments: {iid} is listed twice (or its slot collides)")
        slots.add(slot)
        item: dict[str, Any] = {"instrument_id": iid, "bar_type": btype}
        cap = _positive(entry.get("max_position_qty"), f"instruments[{iid}].max_position_qty")
        if cap is not None:
            if cap > 1e9:
                raise ManifestError(f"instruments: max_position_qty of {iid} is out of range")
            item["max_position_qty"] = cap
        elif places_orders:
            raise ManifestError(
                f"instruments: {iid} needs its own max_position_qty (an order-placing deployment "
                "caps the position of every coin in that coin's units)"
            )
        # Patch D80: Bybit's largest market order of this coin (optional; absent = not known)
        market_max = _positive(entry.get("max_market_qty"), f"instruments[{iid}].max_market_qty")
        if market_max is not None:
            if market_max > 1e18:
                raise ManifestError(f"instruments: max_market_qty of {iid} is out of range")
            item["max_market_qty"] = market_max
        out.append(item)
    first = {k: out[0][k] for k in ("instrument_id", "bar_type")}
    if first != {"instrument_id": instrument_id, "bar_type": bar_type}:
        raise ManifestError("instruments: the first entry must equal instrument_id / bar_type")
    return out


def engine_mode(env: Mapping[str, str]) -> str:
    """
    The deployment engine of a process (`DEPLOYMENT_ENGINE`): "single" (default, the pre-3.0
    behaviour: one `active.json`, the node restarts on every change) or "multi" (one manifest per
    deployment, strategies added and removed at runtime). Unknown values are rejected.
    """
    value = (env.get("DEPLOYMENT_ENGINE") or DEFAULT_ENGINE).strip().lower()
    if value not in ENGINES:
        raise ManifestError(f"DEPLOYMENT_ENGINE must be one of {', '.join(ENGINES)}, got {value!r}")
    return value


def slot_for(instrument_id: str) -> str:
    """
    The deployment slot of an instrument: 5 characters of Crockford base32 (upper case) from the
    SHA-256 of the instrument id. Deterministic, stateless and verifiable on both sides. It is the
    strategy's order id tag, so it stays short: Bybit limits a client order id to 36 characters and
    Nautilus builds it as `O-YYYYMMDD-HHMMSS-<trader tag>-<tag>-<count>` (a 5-character tag leaves
    room for an 8-digit order count with a 3-character trader tag).
    """
    digest = hashlib.sha256(instrument_id.encode()).digest()
    return base64.b32encode(digest).decode().translate(_CROCKFORD)[:SLOT_LENGTH]


# RFC 4648 base32 -> Crockford alphabet (no I, L, O, U): readable, no look-alike characters
_CROCKFORD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", "0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def strategy_id_for_slot(slot: str) -> str:
    """
    The Nautilus strategy id of a slot (the compiled strategy builds the same string itself).
    """
    return f"GraphStrategy-{slot}"


def submit_rate_per_second(rate: str) -> float:
    """
    Orders per second of a Nautilus rate string `N/HH:MM:SS`.
    """
    count, _, interval = rate.partition("/")
    hours, minutes, seconds = (int(x) for x in interval.split(":"))
    window = hours * 3600 + minutes * 60 + seconds
    if window <= 0:
        raise ValueError("rate interval must be positive")
    return int(count) / window


class ManifestError(ValueError):
    """
    Raised when a manifest is malformed, tampered with or unsafe.
    """


def sha256_text(text: str) -> str:
    """
    SHA-256 hex digest of UTF-8 text.
    """
    return hashlib.sha256(text.encode()).hexdigest()


def _positive(value: Any, name: str, *, allow_none: bool = True) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise ManifestError(f"{name} is required")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ManifestError(f"{name} must be a number")
    if not math.isfinite(float(value)) or float(value) <= 0:
        raise ManifestError(f"{name} must be a positive finite number")
    return float(value)


def validate_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """
    Validate a manifest document and return a normalised copy.

    Raises
    ------
    ManifestError
        On any structural problem or when the module source does not match its recorded hash.

    """
    if not isinstance(manifest, Mapping):
        raise ManifestError("manifest must be a JSON object")
    if manifest.get("version") != MANIFEST_VERSION:
        raise ManifestError(f"unsupported manifest version {manifest.get('version')!r}")
    action = manifest.get("action")
    if action not in ("deploy", "stop"):
        raise ManifestError("action must be 'deploy' or 'stop'")
    deployment_id = manifest.get("deployment_id")
    if not isinstance(deployment_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", deployment_id):
        raise ManifestError("deployment_id must be 8-64 characters of letters, digits and '-'")
    state_id = manifest.get("state_id", deployment_id)
    if not isinstance(state_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", state_id):
        raise ManifestError("state_id must be 8-64 characters of letters, digits and '-'")
    out: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "action": action,
        "deployment_id": deployment_id,
        # Patch D7: keys the persisted strategy state (a resume keeps the old one)
        "state_id": state_id,
        "created_at": str(manifest.get("created_at", "")),
        "requested_by": str(manifest.get("requested_by", "")),
    }
    if action == "stop":
        out["reason"] = str(manifest.get("reason", ""))[:200]
        return out

    environment = manifest.get("environment")
    if environment not in ENVIRONMENTS:
        raise ManifestError(f"environment must be one of {', '.join(ENVIRONMENTS)}")
    instrument_id = manifest.get("instrument_id")
    if not isinstance(instrument_id, str) or not INSTRUMENT_RE.fullmatch(instrument_id):
        raise ManifestError("instrument_id is invalid")
    bar_type = manifest.get("bar_type")
    if not isinstance(bar_type, str) or not bar_type.startswith(instrument_id + "-"):
        raise ManifestError("bar_type must belong to instrument_id")
    slot = slot_for(instrument_id)
    if manifest.get("slot", slot) != slot:
        raise ManifestError("slot does not match the instrument (it is derived from it)")

    strategy = manifest.get("strategy")
    if not isinstance(strategy, Mapping):
        raise ManifestError("strategy section missing")
    source = strategy.get("module_source")
    if not isinstance(source, str) or not source:
        raise ManifestError("strategy.module_source missing")
    if len(source.encode()) > MAX_MODULE_BYTES:
        raise ManifestError("strategy module is too large")
    declared = strategy.get("module_sha256")
    if not isinstance(declared, str) or sha256_text(source) != declared:
        raise ManifestError("strategy module SHA-256 does not match the manifest (tampered?)")
    if strategy.get("origin") != "compiled":
        raise ManifestError("only deterministic compiled strategies can be deployed")

    risk = manifest.get("risk")
    if not isinstance(risk, Mapping):
        raise ManifestError("risk section missing")
    max_notional = _positive(risk.get("max_order_notional"), "risk.max_order_notional")
    max_position = _positive(risk.get("max_position_qty"), "risk.max_position_qty")
    # Patch D80: Bybit's largest market order (optional; absent = not known, the strategy then uses the
    # instrument's own maximum only, exactly as before)
    max_market = _positive(risk.get("max_market_qty"), "risk.max_market_qty")
    if max_market is not None and max_market > 1e18:
        raise ManifestError("risk.max_market_qty is out of range")
    places_orders = bool(strategy.get("places_orders"))
    if places_orders and (max_notional is None or max_position is None):
        raise ManifestError(
            "risk.max_order_notional and risk.max_position_qty are required for strategies "
            "that place orders",
        )
    sizing_leverage = manifest.get("sizing_leverage", 1.0)
    if isinstance(sizing_leverage, bool) or not isinstance(sizing_leverage, (int, float)):
        raise ManifestError("sizing_leverage must be a number")
    if not math.isfinite(float(sizing_leverage)) or not (
        1.0 <= float(sizing_leverage) <= MAX_SIZING_LEVERAGE
    ):
        raise ManifestError(f"sizing_leverage must be between 1 and {MAX_SIZING_LEVERAGE:g}")
    inputs = _inputs(manifest.get("inputs"))
    label = clean_label(manifest.get("label"))
    instruments = _instruments(
        manifest.get("instruments"), instrument_id, bar_type, places_orders=places_orders
    )
    rate = risk.get("max_order_submit_rate", "10/00:00:01")
    if not isinstance(rate, str) or not RATE_RE.fullmatch(rate):
        raise ManifestError("risk.max_order_submit_rate must look like '10/00:00:01'")
    if submit_rate_per_second(rate) < MIN_SUBMIT_RATE_PER_SECOND:
        raise ManifestError(
            f"risk.max_order_submit_rate must allow at least {MIN_SUBMIT_RATE_PER_SECOND:g} orders "
            "per second (chunked exits need up to 5 orders in one bar)",
        )

    out.update(
        {
            "environment": environment,
            "instrument_id": instrument_id,
            "bar_type": bar_type,
            # Patch 3.0: names the strategy (GraphStrategy-<slot>) when the multi engine runs it
            "slot": slot,
            "dry_run": bool(manifest.get("dry_run", False)),
            # flatten-only: the strategy closes open positions and enters nothing (Stop with flatten)
            "flatten_only": bool(manifest.get("flatten_only", False)),
            "mainnet_confirmed": bool(manifest.get("mainnet_confirmed", False)),
            "sizing_leverage": float(sizing_leverage),
            "strategy": {
                "strategy_id": str(strategy.get("strategy_id", "")),
                "name": str(strategy.get("name", ""))[:120],
                "version": strategy.get("version"),
                "graph_sha256": str(strategy.get("graph_sha256", "")),
                "module_sha256": declared,
                "module_source": source,
                "origin": "compiled",
                "places_orders": places_orders,
            },
            "risk": {
                "max_order_notional": max_notional,
                "max_position_qty": max_position,
                "max_order_submit_rate": rate,
                **({"max_market_qty": max_market} if max_market is not None else {}),
            },
        },
    )
    if inputs:
        out["inputs"] = inputs
    if label:
        out["label"] = label
    if instruments:
        out["instruments"] = instruments
    replaces = manifest.get("replaces")
    if replaces is not None:
        # Patch 3.0 (multi engine): flatten / resume name the deployment they take the slot over from;
        # a newer manifest on an occupied slot without it is refused by the node
        if not isinstance(replaces, str) or not DEPLOYMENT_ID_RE.fullmatch(replaces):
            raise ManifestError("replaces must be a deployment id")
        out["replaces"] = replaces
    # Patch D63: a mainnet manifest no longer needs a typed confirmation (`mainnet_confirmed` is read
    # and kept for old readers, and nothing in the node looks at it any more)
    return out


def manifest_path(directory: str | os.PathLike[str]) -> Path:
    """
    Path of the active manifest inside `directory`.
    """
    return Path(directory) / ACTIVE_FILE


def write_manifest(directory: str | os.PathLike[str], manifest: Mapping[str, Any]) -> str:
    """
    Validate and atomically publish `manifest`; returns the SHA-256 of the written file.
    """
    clean = validate_manifest(manifest)
    payload = json.dumps(clean, indent=2, sort_keys=True)
    target = manifest_path(directory)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(payload)
    os.replace(tmp, target)
    return sha256_text(payload)


def read_manifest(directory: str | os.PathLike[str]) -> tuple[dict[str, Any], str] | None:
    """
    Read and validate the active manifest. Returns `(manifest, file_sha256)` or None if absent.

    Raises
    ------
    ManifestError
        If the file exists but is unreadable or invalid.

    """
    path = manifest_path(directory)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ManifestError(f"cannot read manifest: {exc}") from None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"manifest is not valid JSON: {exc}") from None
    return validate_manifest(raw), sha256_text(text)


def manifest_fingerprint(directory: str | os.PathLike[str]) -> str | None:
    """
    Cheap change detector for the supervisor: SHA-256 of the raw file, None if absent.
    """
    try:
        return sha256_text(manifest_path(directory).read_text())
    except OSError:
        return None


# ---- Patch 3.0: one manifest file per deployment ------------------------------------------------
@dataclass(frozen=True)
class DeploymentFile:
    """
    One file of the `active/` folder as the node sees it: a validated manifest, or the reason it
    cannot be used. `sha` is the SHA-256 of the raw file (its identity for arming); `legacy` marks
    the old single `active.json` read as a deployment.
    """

    deployment_id: str
    path: Path
    sha: str
    manifest: dict[str, Any] | None
    error: str | None = None
    legacy: bool = False
    # Patch 3.1: set on a per-instance entry (see `expand_entries`): the id of the deployment file it
    # belongs to. `deployment_id` is then the instance key `<deployment id>:<slot>`.
    parent_id: str | None = None


def active_dir(directory: str | os.PathLike[str]) -> Path:
    """
    The folder holding the per-deployment manifests.
    """
    return Path(directory) / ACTIVE_DIR


def deployment_path(directory: str | os.PathLike[str], deployment_id: str) -> Path:
    """
    Path of one deployment's manifest file (the id is validated: no path traversal).
    """
    if not isinstance(deployment_id, str) or not DEPLOYMENT_ID_RE.fullmatch(deployment_id):
        raise ManifestError("deployment_id must be 8-64 characters of letters, digits and '-'")
    return active_dir(directory) / f"{deployment_id}.json"


def write_deployment(directory: str | os.PathLike[str], manifest: Mapping[str, Any]) -> str:
    """
    Validate a DEPLOY manifest and atomically publish it as `active/<deployment_id>.json`;
    returns the SHA-256 of the written file.
    """
    clean = validate_manifest(manifest)
    if clean["action"] != "deploy":
        raise ManifestError("only deploy manifests are published per deployment")
    payload = json.dumps(clean, indent=2, sort_keys=True)
    target = deployment_path(directory, clean["deployment_id"])
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name("." + target.name + ".tmp")  # hidden: the reader only lists *.json
    tmp.write_text(payload)
    os.replace(tmp, target)
    return sha256_text(payload)


def remove_deployment(directory: str | os.PathLike[str], deployment_id: str) -> bool:
    """
    Remove a deployment's manifest (its stop). True if a file was removed.
    """
    try:
        deployment_path(directory, deployment_id).unlink()
    except FileNotFoundError:
        return False
    return True


# ---- Patch 3.3: per-deployment kill requests -------------------------------------------------
KILL_DIR = "kill"
KILL_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
KILL_REQUEST_VERSION = 1
MAX_KILL_FILE_BYTES = 4096


def kill_dir(directory: str | os.PathLike[str]) -> Path:
    """
    The folder of kill requests: the platform API writes `<deployment id>.json` here, the node only
    reads it (the deployments volume is read-only for the node; its answer travels in the node status).
    """
    return Path(directory) / KILL_DIR


def kill_path(directory: str | os.PathLike[str], deployment_id: str) -> Path:
    """
    Path of one deployment's kill request (the id is validated: no path traversal).
    """
    if not isinstance(deployment_id, str) or not DEPLOYMENT_ID_RE.fullmatch(deployment_id):
        raise ManifestError("deployment_id must be 8-64 characters of letters, digits and '-'")
    return kill_dir(directory) / f"{deployment_id}.json"


def write_kill_request(
    directory: str | os.PathLike[str],
    deployment_id: str,
    kill_id: str,
    requested_at: str,
    reason: str = "",
) -> dict[str, Any]:
    """
    Atomically publish a kill request for a deployment; returns the document. An existing request is
    kept as it is (a second click does not start a second kill): the stored document is returned.
    """
    if not isinstance(kill_id, str) or not KILL_ID_RE.fullmatch(kill_id):
        raise ManifestError("kill_id must be 8-64 characters of letters, digits and '-'")
    existing = read_kill_request(directory, deployment_id)
    if existing is not None:
        return existing
    doc = {
        "version": KILL_REQUEST_VERSION,
        "deployment_id": deployment_id,
        "kill_id": kill_id,
        "requested_at": str(requested_at),
        "reason": str(reason or "")[:200],
    }
    target = kill_path(directory, deployment_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name("." + target.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True))
    os.replace(tmp, target)
    return doc


def _read_kill_file(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > MAX_KILL_FILE_BYTES:
            return None
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    deployment_id, kill_id = doc.get("deployment_id"), doc.get("kill_id")
    if (
        not isinstance(deployment_id, str)
        or not DEPLOYMENT_ID_RE.fullmatch(deployment_id)
        or deployment_id != path.stem
        or not isinstance(kill_id, str)
        or not KILL_ID_RE.fullmatch(kill_id)
    ):
        return None
    return doc


def read_kill_request(
    directory: str | os.PathLike[str], deployment_id: str
) -> dict[str, Any] | None:
    """
    One deployment's kill request, None when absent or unusable.
    """
    return _read_kill_file(kill_path(directory, deployment_id))


def list_kill_requests(directory: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """
    Every usable kill request (hidden temporary files and foreign names are ignored), by file name.
    """
    try:
        names = sorted(os.listdir(kill_dir(directory)))
    except OSError:
        return []
    out = []
    for name in names:
        if name.endswith(".json") and DEPLOYMENT_ID_RE.fullmatch(name.removesuffix(".json")):
            doc = _read_kill_file(kill_dir(directory) / name)
            if doc is not None:
                out.append(doc)
    return out


def remove_kill_request(directory: str | os.PathLike[str], deployment_id: str) -> bool:
    """
    Remove a kill request (the platform API does this once the kill is finished). True if removed.
    """
    try:
        kill_path(directory, deployment_id).unlink()
    except FileNotFoundError:
        return False
    return True


def _failed(path: Path, deployment_id: str, sha: str, error: str, legacy: bool) -> DeploymentFile:
    return DeploymentFile(deployment_id, path, sha, None, error, legacy)


def read_deployment_file(
    path: Path, deployment_id: str, *, legacy: bool = False
) -> DeploymentFile | None:
    """
    Read and validate one manifest file. None if it vanished; a broken file gives an entry with
    `error` (never an exception).
    """
    try:
        if path.stat().st_size > MAX_MANIFEST_FILE_BYTES:
            return _failed(path, deployment_id, "", "manifest file is too large", legacy)
        text = path.read_text()
    except FileNotFoundError:
        return None  # removed between the listing and the read
    except OSError as exc:
        return _failed(path, deployment_id, "", f"cannot read manifest: {exc}", legacy)
    sha = sha256_text(text)
    try:
        manifest = validate_manifest(json.loads(text))
    except json.JSONDecodeError as exc:
        return _failed(path, deployment_id, sha, f"manifest is not valid JSON: {exc}", legacy)
    except ManifestError as exc:
        return _failed(path, deployment_id, sha, f"invalid manifest: {exc}", legacy)
    if manifest["action"] != "deploy":
        return _failed(path, deployment_id, sha, "not a deploy manifest", legacy)
    if not legacy and manifest["deployment_id"] != deployment_id:
        return _failed(path, deployment_id, sha, "deployment_id differs from the file name", legacy)
    return DeploymentFile(manifest["deployment_id"], path, sha, manifest, None, legacy)


def list_deployment_files(directory: str | os.PathLike[str]) -> list[Path]:
    """
    The manifest files of `active/` (hidden temporary files and foreign names are ignored), sorted.
    """
    try:
        names = sorted(os.listdir(active_dir(directory)))
    except OSError:
        return []
    return [
        active_dir(directory) / n
        for n in names
        if n.endswith(".json") and DEPLOYMENT_ID_RE.fullmatch(n.removesuffix(".json"))
    ]


def instance_key(deployment_id: str, slot: str) -> str:
    """
    The engine's key of one instance of a multi-instrument deployment.
    """
    return f"{deployment_id}:{slot}"


def instances_of(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """
    The instruments a deploy manifest runs, as `{instrument_id, bar_type, slot}`: its `instruments`
    list, or the single top-level instrument of an old / single-instrument manifest.
    """
    listed = manifest.get("instruments")
    if not listed:
        listed = [{"instrument_id": manifest["instrument_id"], "bar_type": manifest["bar_type"]}]
    return [{**e, "slot": slot_for(e["instrument_id"])} for e in listed]


def expand_entries(entries: list[DeploymentFile]) -> list[DeploymentFile]:
    """
    Patch 3.1: replace each multi-instrument entry by one entry per instrument. An instance entry has
    the key `<deployment id>:<slot>` as `deployment_id`, the deployment's id as `parent_id`, and a
    manifest that is the deployment's with that instrument's `instrument_id` / `bar_type` / `slot`
    (no `instruments`) and `state_id` `<state id>-<slot>` (so the D7 state of two instances never
    collides). Everything else is shared, the file `sha` included (arming is per file). Entries of
    single-instrument manifests, unusable entries and legacy ones pass through unchanged, so the engine
    keeps one rule set: one slot, one entry. A `replaces` naming a deployment is re-pointed at that
    deployment's entry for the same slot.
    """
    out: list[DeploymentFile] = []
    by_slot: dict[tuple[str, str], str] = {}
    for entry in entries:
        manifest = entry.manifest
        if manifest is None or not manifest.get("instruments"):
            out.append(entry)
            if manifest is not None:
                by_slot[(entry.deployment_id, manifest["slot"])] = entry.deployment_id
            continue
        for inst in instances_of(manifest):
            unit = {k: v for k, v in manifest.items() if k != "instruments"}
            if inst.get("max_position_qty") is not None:
                unit["risk"] = {**manifest["risk"], "max_position_qty": inst["max_position_qty"]}
            # Patch D80: this coin's own market-order maximum replaces the deployment's (one number cannot suit two coins)
            unit["risk"] = {k: v for k, v in unit["risk"].items() if k != "max_market_qty"}
            if inst.get("max_market_qty") is not None:
                unit["risk"]["max_market_qty"] = inst["max_market_qty"]
            unit.update(
                instrument_id=inst["instrument_id"],
                bar_type=inst["bar_type"],
                slot=inst["slot"],
                state_id=f"{manifest['state_id']}-{inst['slot']}",
                instance_of=entry.deployment_id,
            )
            key = instance_key(entry.deployment_id, inst["slot"])
            by_slot[(entry.deployment_id, inst["slot"])] = key
            out.append(
                DeploymentFile(
                    key, entry.path, entry.sha, unit, None, entry.legacy, entry.deployment_id
                )
            )
    for i, entry in enumerate(out):
        manifest = entry.manifest
        target = (manifest or {}).get("replaces")
        if manifest is None or target is None:
            continue
        key = by_slot.get((target, manifest["slot"]))
        if key is not None and key != target:
            out[i] = DeploymentFile(
                entry.deployment_id,
                entry.path,
                entry.sha,
                {**manifest, "replaces": key},
                entry.error,
                entry.legacy,
                entry.parent_id,
            )
    return out


def read_deployments(directory: str | os.PathLike[str]) -> list[DeploymentFile]:
    """
    Read every deployment manifest. Never raises: a broken file is reported as an entry with an
    `error` and cannot affect the others. A legacy `active.json` deploy manifest whose id is not in
    the folder is included (flagged `legacy`) so a node started before the API migrated it still
    sees the deployment.
    """
    out: list[DeploymentFile] = []
    for path in list_deployment_files(directory):
        entry = read_deployment_file(path, path.stem)
        if entry is not None:
            out.append(entry)
    legacy_path = manifest_path(directory)
    if legacy_path.exists():
        entry = None
        try:
            raw = json.loads(legacy_path.read_text())
            if isinstance(raw, Mapping) and raw.get("action") == "deploy":
                legacy_id = str(raw.get("deployment_id", ""))
                if legacy_id and legacy_id not in {e.deployment_id for e in out}:
                    entry = read_deployment_file(legacy_path, legacy_id, legacy=True)
        except (OSError, ValueError):
            pass
        if entry is not None:
            out.append(entry)
    return expand_entries(out)


def migrate_legacy(directory: str | os.PathLike[str]) -> str | None:
    """
    Move the old single `active.json` into the per-deployment folder (the API calls this once when
    it starts with the multi engine). A deploy manifest becomes `active/<id>.json` byte-identical (so
    its fingerprint, and with it the node's arming, is unchanged); a stop manifest is simply retired.
    The old file is renamed `active.json.migrated` (kept, not deleted). Returns a one-line note, or
    None when there was nothing to migrate. Never raises.
    """
    legacy_path = manifest_path(directory)
    if not legacy_path.exists():
        return None
    try:
        text = legacy_path.read_text()
        raw = json.loads(text)
        note = "retired the old stop manifest"
        if isinstance(raw, Mapping) and raw.get("action") == "deploy":
            clean = validate_manifest(raw)
            target = deployment_path(directory, clean["deployment_id"])
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                tmp = target.with_name("." + target.name + ".tmp")
                tmp.write_text(text)
                os.replace(tmp, target)
            note = f"migrated the single deployment {clean['deployment_id']} into active/"
            if clean["strategy"]["places_orders"] and not clean["dry_run"]:
                note += (
                    f". Its strategy id changes from the positional GraphStrategy-00x to "
                    f"{strategy_id_for_slot(clean['slot'])}: an open position under the old id is NOT "
                    "managed by the new strategy, so the account must be flat on that coin (the node "
                    "refuses the deployment while a position owned by another strategy id is open)"
                )
        os.replace(legacy_path, legacy_path.with_name(ACTIVE_FILE + LEGACY_MIGRATED_SUFFIX))
        return note
    except (OSError, ValueError) as exc:
        return f"could not migrate the old active.json: {exc}"


def publish_legacy(directory: str | os.PathLike[str], deployment_id: str) -> str:
    """
    The reverse of `migrate_legacy` (Patch D25, multi -> single): publish the manifest file
    `active/<id>.json` of ONE deployment as the single engine's `active.json`, byte-identical (so its
    identity is unchanged). Refuses an unusable file, a stop manifest and an existing `active.json`
    (nothing is overwritten). Returns the SHA-256 of the file.

    Raises
    ------
    ManifestError
        If the deployment file is missing or invalid, or `active.json` already exists.

    """
    source = deployment_path(directory, deployment_id)
    entry = read_deployment_file(source, deployment_id)
    if entry is None or entry.manifest is None:
        reason = entry.error if entry is not None else "manifest file is missing"
        raise ManifestError(f"deployment {deployment_id}: {reason or 'manifest unusable'}")
    target = manifest_path(directory)
    if target.exists():
        raise ManifestError("active.json already exists: the single engine's file is not free")
    try:
        text = source.read_text()
        tmp = target.with_name("." + target.name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, target)
    except OSError as exc:
        raise ManifestError(f"cannot publish active.json: {exc.strerror or 'error'}") from None
    return sha256_text(text)


def retire_deployment_files(directory: str | os.PathLike[str]) -> list[str]:
    """
    Hide the per-deployment manifests of `active/` from the multi engine by renaming each
    `<id>.json` to `<id>.json.switched` (kept, not deleted); the single engine ignores the folder.
    Returns the retired file names. Never raises: a file that cannot be renamed is left alone.
    """
    retired: list[str] = []
    for path in list_deployment_files(directory):
        try:
            os.replace(path, path.with_name(path.name + SWITCHED_SUFFIX))
            retired.append(path.name)
        except OSError:
            continue
    return retired


def deployments_fingerprint(directory: str | os.PathLike[str]) -> str | None:
    """
    Cheap change detector for the multi engine: SHA-256 over (name, size, mtime) of the manifest
    folder and of a legacy `active.json`; None when there is nothing at all.
    """
    parts: list[str] = []
    for path in [*list_deployment_files(directory), manifest_path(directory)]:
        try:
            st = path.stat()
        except OSError:
            continue
        parts.append(f"{path.name}:{st.st_size}:{st.st_mtime_ns}")
    return sha256_text("|".join(parts)) if parts else None
