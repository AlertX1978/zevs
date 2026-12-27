"""
Tells the installer whether the key in a .env file opens the stored exchange keys, before it starts anything.

The API notes next to the data a short mark of the master key that opens them: an HMAC of a fixed text, from
which the key cannot be had. The installer runs this module in the new image with the data folder read-only and
the key in the environment:

    python -m platform_api.key_fingerprint /d

which prints `version=<version that wrote the data, or none>` and `keys=ok|other|none`.

When the person goes on with new keys, the installer also runs it with both volumes writable:

    python -m platform_api.key_fingerprint /d --put-aside /s

which renames the stored exchange keys (never deletes them) and removes the mark, so that new ones can be saved.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import data_version, secretstore

FILE = "keys-fingerprint"
TEXT = b"zevs: the stored exchange keys open with this key"


def of(key: str) -> str:
    return hmac.new(key.strip().strip("\"'").encode(), TEXT, hashlib.sha256).hexdigest()[:16]


def note(data_dir: Path, store: Any, key: str) -> None:
    """Call only with a store that `key` opens. Removes the mark when nothing is stored."""
    path = data_dir / FILE
    if not store.entries():
        path.unlink(missing_ok=True)
        return
    data_dir.mkdir(parents=True, exist_ok=True)
    new = path.with_name(f"{FILE}.new")
    new.write_text(f"{of(key)}\n", encoding="ascii")
    os.replace(new, path)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""  # any other failure ends the program: the installer must not take it for "nothing stored"


def put_aside(data_dir: Path, secrets_dir: Path) -> None:
    """The store first: a break between the two steps leaves the mark, and the installer asks again."""
    store = secrets_dir / secretstore.EXCHANGE_FILE
    if store.exists():
        os.replace(store, store.with_name(f"{store.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.old"))
    (data_dir / FILE).unlink(missing_ok=True)


def main(args: list[str]) -> None:
    data = Path(args[0])
    if args[1:2] == ["--put-aside"]:
        put_aside(data, Path(args[2]))
        return
    stored = _read(data / FILE)
    keys = [os.environ.get("PLATFORM_SECRETS_KEY") or ""]
    keys += (os.environ.get("PLATFORM_SECRETS_KEY_OLD") or "").split(",")
    opens = any(key.strip() and hmac.compare_digest(of(key), stored) for key in keys)
    print(f"version={data_version.read(data / data_version.FILE).strip() or 'none'}")
    print(f"keys={'none' if not stored else 'ok' if opens else 'other'}")


if __name__ == "__main__":
    main(sys.argv[1:])
