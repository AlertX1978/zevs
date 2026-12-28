"""The shared contract file and its test keys."""

from __future__ import annotations

import base64
import hashlib
import json
from functools import cache
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def folder() -> Path:
    """`tests/contract` of the repository (mounted at /repo in the test containers)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "tests" / "contract" / "licence-v1.json").is_file():
            return parent / "tests" / "contract"
    raise FileNotFoundError("tests/contract/licence-v1.json")


@cache
def data() -> dict:
    return json.loads((folder() / "licence-v1.json").read_text(encoding="utf-8"))


def public(name: str) -> bytes:
    return base64.b64decode(data()["keys"][name]["public_base64"])


def private(name: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(data()["keys"][name]["seed_hex"]))


def release_keys() -> tuple[bytes, bytes]:
    return public("release"), public("release_spare")


def digest() -> str:
    return hashlib.sha256((folder() / "licence-v1.json").read_bytes()).hexdigest()
