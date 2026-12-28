"""Ed25519: the signed documents, the release manifest, the computer's own key and its requests.

The contract `licence-v1.json` shows every form byte by byte. A signature is always checked over the
raw bytes first; only then are they read.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .keys import PRODUCT

PREFIXES = {
    "lease": b"zevs-lease-v1\n",
    "notice": b"zevs-notice-v1\n",
    "lease-key": b"zevs-lease-key-v1\n",
}
REQUEST_PREFIX = "zevs-licence-request-v1"
MAX_DOCUMENT = 16 * 1024

_HEX32 = re.compile(r"[0-9a-f]{32}")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]*")


class Refused(Exception):
    """A document, manifest or package that is not accepted. `reason` is a short word."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_decode(text: object) -> bytes:
    """base64url without padding, only the one canonical spelling."""
    if not isinstance(text, str) or not _BASE64URL.fullmatch(text) or len(text) % 4 == 1:
        raise Refused("encoding")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if b64u_encode(data) != text:
        raise Refused("encoding")
    return data


def b64_decode(text: object) -> bytes:
    if not isinstance(text, str):
        raise Refused("encoding")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise Refused("encoding") from exc


def verify(public: bytes, signature: bytes, message: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(signature, message)
    except (InvalidSignature, ValueError):
        return False
    return True


def _whole(value: object) -> bool:
    return type(value) is int and value >= 0


def _hex32(value: object) -> bool:
    return isinstance(value, str) and _HEX32.fullmatch(value) is not None


def _text(value: object) -> bool:
    return isinstance(value, str)


_FIELDS = {
    "lease": {
        "lease": _hex32,
        "licence": _hex32,
        "key": _text,
        "issued_at": _whole,
        "renew_at": _whole,
        "valid_until": _whole,
        "rights": lambda value: isinstance(value, dict),
    },
    "notice": {
        "key": _text,
        "state": lambda value: value in ("ended", "moved"),
        "reason": _text,
        "at": _whole,
    },
    "lease-key": {
        "serial": _whole,
        "key": _text,
        "not_before": _whole,
        "not_after": _whole,
    },
}


def _document_parts(item: object) -> tuple[bytes, bytes]:
    if not isinstance(item, dict):
        raise Refused("encoding")
    text = item.get("doc")
    if not isinstance(text, str) or len(text) > MAX_DOCUMENT:
        raise Refused("encoding")
    return b64_decode(text), b64u_decode(item.get("sig"))


def _fields(raw: bytes, kind: str) -> dict:
    try:
        fields = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Refused("format") from exc
    if not isinstance(fields, dict):
        raise Refused("format")
    if fields.get("kind") != kind:
        raise Refused("kind")
    if fields.get("product") != PRODUCT:
        raise Refused("product")
    if type(fields.get("format")) is not int or fields["format"] != 1:
        raise Refused("format")
    rules = _FIELDS[kind]
    # fields that are not known here are ignored: an installed copy cannot be repaired from
    # outside, and a change of meaning gets `format` 2
    if not {"format", "kind", "product", *rules} <= set(fields):
        raise Refused("fields")
    if not all(rule(fields[name]) for name, rule in rules.items()):
        raise Refused("fields")
    return fields


def open_document(item: object, kind: str, public: bytes) -> dict:
    """A `{"doc", "sig"}` pair of the given kind, signed with `public`."""
    raw, signature = _document_parts(item)
    if not verify(public, signature, PREFIXES[kind] + raw):
        raise Refused("signature")
    return _fields(raw, kind)


def open_cert(item: object, release_keys: tuple[bytes, ...]) -> dict:
    """The cert of a lease key, signed with a release key."""
    raw, signature = _document_parts(item)
    message = PREFIXES["lease-key"] + raw
    if not any(verify(key, signature, message) for key in release_keys):
        raise Refused("cert_signature")
    return _fields(raw, "lease-key")


def open_manifest(manifest: object, signature: object, release_keys: tuple[bytes, ...]) -> dict:
    """The release manifest: standard base64, signed over its raw bytes without a prefix."""
    if not isinstance(manifest, str) or len(manifest) > MAX_DOCUMENT:
        raise Refused("encoding")
    return open_manifest_bytes(b64_decode(manifest), b64_decode(signature), release_keys)


def open_manifest_bytes(raw: bytes, signature: bytes, release_keys: tuple[bytes, ...]) -> dict:
    if not any(verify(key, signature, raw) for key in release_keys):
        raise Refused("signature")
    try:
        fields = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Refused("format") from exc
    if not isinstance(fields, dict):
        raise Refused("format")
    return fields


# ---- the computer's own key -----------------------------------------------------------------------


def load_device_key(path: Path) -> Ed25519PrivateKey:
    """
    The key of this computer: 32 bytes, mode 0600, made at the first call and never changed. A file
    that cannot be read is an error, never a reason to make a new key over it.
    """
    try:
        seed = path.read_bytes()
    except FileNotFoundError:
        seed = os.urandom(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_name(path.name + ".new")
        new.unlink(missing_ok=True)
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(seed)
            out.flush()
            os.fsync(out.fileno())
        os.replace(new, path)
    if len(seed) != 32:
        raise Refused("device_key")
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_bytes(private: Ed25519PrivateKey) -> bytes:
    return private.public_key().public_bytes_raw()


def check_number(public: bytes) -> str:
    """Six digits of the computer's key, shown as `482 177`."""
    number = int.from_bytes(hashlib.sha256(public).digest(), "big") % 1_000_000
    return f"{number:06d}"[:3] + " " + f"{number:06d}"[3:]


def request_text(method: str, path: str, timestamp: int, body: bytes) -> str:
    digest = hashlib.sha256(body).hexdigest()
    return "\n".join((REQUEST_PREFIX, method, path, str(timestamp), digest))


def signed_headers(
    private: Ed25519PrivateKey, method: str, path: str, timestamp: int, body: bytes = b""
) -> dict[str, str]:
    """The three headers of a request to the shop. `path` is the whole path without the query."""
    signature = private.sign(request_text(method, path, timestamp, body).encode())
    return {
        "Zevs-Key": b64u_encode(public_bytes(private)),
        "Zevs-Time": str(timestamp),
        "Zevs-Signature": b64u_encode(signature),
    }
