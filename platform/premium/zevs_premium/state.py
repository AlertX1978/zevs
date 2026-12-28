"""The licence as a small record: what is accepted, which time counts and what follows from it.

The record is what `run/licence.json` holds:

    {"format": 1, "computer": "<public key>", "highest_serial": 1, "highest_time": 0,
     "lease": {"doc", "sig", "cert": {"doc", "sig"}} | null, "notice": the same | null}

The agent writes it; the Premium API only reads it (`read_licence`). A missing, broken or foreign
file means "locked", never an error.

Only a signed notice or the end of the lease ends a licence. An answer that is not understood
changes nothing.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .signing import Refused, b64u_decode, open_cert, open_document

LICENCE_FILE = Path("/premium/run/licence.json")
MAX_LEASE_SECONDS = 14 * 86400
OFFLINE_AFTER_SECONDS = 48 * 3600
WARN_BEFORE_SECONDS = 3 * 86400
MAX_RECORD_BYTES = 64 * 1024


def verify_saved(
    kind: str,
    entry: object,
    device: bytes,
    release_keys: tuple[bytes, ...],
    *,
    highest_serial: int = 0,
) -> tuple[dict, int]:
    """
    A lease or notice together with its cert: (fields, serial of the cert). `highest_serial` is
    given for a document that has just come from the shop; a saved one is not measured by it.
    """
    if not isinstance(entry, dict):
        raise Refused("encoding")
    cert = open_cert(entry.get("cert"), release_keys)
    if cert["serial"] < highest_serial:
        raise Refused("cert_serial")
    fields = open_document(entry, kind, b64u_decode(cert["key"]))
    if kind == "lease":
        if not 0 < fields["valid_until"] - fields["issued_at"] <= MAX_LEASE_SECONDS:
            raise Refused("too_long")
        if not cert["not_before"] <= fields["issued_at"] <= cert["not_after"]:
            raise Refused("cert_dates")
    elif fields["at"] > cert["not_after"]:
        # a notice may be of an event before a new cert: only the end of the cert counts
        raise Refused("cert_dates")
    if b64u_decode(fields["key"]) != device:
        raise Refused("computer")
    return fields, cert["serial"]


def licence_state(lease: dict | None, notice: dict | None, now: int) -> str:
    """`none`, `active`, `offline`, `paused`, `ended` or `moved` from verified documents."""
    if notice is not None and (lease is None or notice["at"] >= lease["issued_at"]):
        return notice["state"]
    if lease is None:
        return "none"
    if now >= lease["valid_until"]:
        return "paused"
    return "offline" if now - lease["issued_at"] >= OFFLINE_AFTER_SECONDS else "active"


def now_of(clock: int, highest_time: int) -> int:
    """Setting the computer's clock back wins nothing."""
    return max(int(clock), highest_time)


def raised_time(highest: int, kind: str, fields: dict) -> int:
    """The highest time after a document that was read from the disk: never lower."""
    return max(highest, fields["issued_at" if kind == "lease" else "at"])


def received_time(highest: int, kind: str, fields: dict) -> int:
    """
    The highest time after a document that has just come as the answer to an own request: a lease
    sets it, also downwards; a notice only raises it.
    """
    return fields["issued_at"] if kind == "lease" else max(highest, fields["at"])


def empty_record(computer: str = "") -> dict:
    return {
        "format": 1,
        "computer": computer,
        "highest_serial": 0,
        "highest_time": 0,
        "lease": None,
        "notice": None,
    }


def _number(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


def clean_record(value: object) -> dict:
    """A record read from a file, with every field of the right shape."""
    record = empty_record()
    if not isinstance(value, dict):
        return record
    if isinstance(value.get("computer"), str):
        record["computer"] = value["computer"]
    record["highest_serial"] = _number(value.get("highest_serial"))
    record["highest_time"] = _number(value.get("highest_time"))
    for kind in ("lease", "notice"):
        if isinstance(value.get(kind), dict):
            record[kind] = value[kind]
    return record


def apply_answer(
    record: dict, answer: dict, device: bytes, release_keys: tuple[bytes, ...]
) -> tuple[dict, str | None]:
    """
    The record after a licence answer of the shop: (new record, None) or (the old record, why the
    signed part was refused). An answer without a signed part changes no document.
    """
    kind = {"active": "lease", "ended": "notice", "moved": "notice"}.get(answer.get("state"))
    if kind is None:
        return record, None
    signed, cert = answer.get(kind), answer.get("cert")
    if not isinstance(signed, dict) or not isinstance(cert, dict):
        return record, "missing"
    entry = {"doc": signed.get("doc"), "sig": signed.get("sig"), "cert": cert}
    try:
        fields, serial = verify_saved(
            kind, entry, device, release_keys, highest_serial=record["highest_serial"]
        )
    except Refused as why:
        return record, why.reason
    new = dict(record)
    new[kind] = entry
    if kind == "lease":
        new["notice"] = None
    new["highest_serial"] = max(record["highest_serial"], serial)
    new["highest_time"] = received_time(record["highest_time"], kind, fields)
    return new, None


@dataclass(frozen=True)
class Licence:
    """What a record means now."""

    state: str
    now: int
    lease: dict | None = None
    notice: dict | None = None

    @property
    def usable(self) -> bool:
        """The Premium functions are open."""
        return self.state in ("active", "offline")

    @property
    def valid_until(self) -> int | None:
        return self.lease["valid_until"] if self.lease else None

    @property
    def renewed_at(self) -> int | None:
        return self.lease["issued_at"] if self.lease else None

    @property
    def reason(self) -> str:
        return self.notice["reason"] if self.notice and self.state in ("ended", "moved") else ""


def judge(record: dict, device: bytes, release_keys: tuple[bytes, ...], clock: float) -> Licence:
    """Verify the saved documents of a record and say what counts now."""
    highest, found = record["highest_time"], {}
    for kind in ("lease", "notice"):
        if record[kind] is None:
            continue
        try:
            found[kind], _ = verify_saved(kind, record[kind], device, release_keys)
        except Refused:
            continue
        highest = raised_time(highest, kind, found[kind])
    now = now_of(int(clock), highest)
    lease, notice = found.get("lease"), found.get("notice")
    return Licence(licence_state(lease, notice, now), now, lease, notice)


def read_json(path: Path, limit: int = MAX_RECORD_BYTES) -> object:
    """The JSON of a small ordinary file, or None."""
    try:
        with open(path, "rb") as source:
            data = source.read(limit + 1)
        return None if len(data) > limit else json.loads(data)
    except (OSError, ValueError, RecursionError):
        return None


def read_licence(path: Path, release_keys: tuple[bytes, ...], clock: float) -> Licence:
    """For the lock in the Premium API. Anything wrong means locked."""
    record = clean_record(read_json(path))
    try:
        device = b64u_decode(record["computer"])
    except Refused:
        return Licence("none", int(clock))
    return judge(record, device, release_keys, clock)


def write_atomic(path: Path, data: bytes | str, mode: int = 0o644) -> None:
    """`name.new`, fsync, rename: a reader sees the old file or the new one."""
    if isinstance(data, str):
        data = data.encode()
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    handle = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(new, path)
    except OSError:
        new.unlink(missing_ok=True)
        raise


def write_json(path: Path, value: object, mode: int = 0o644) -> None:
    write_atomic(path, json.dumps(value, separators=(",", ":")), mode)
