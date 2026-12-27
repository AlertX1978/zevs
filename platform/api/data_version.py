"""
The version of Zevs that wrote the data folder. The database is only ever extended, so an older version must
not open what a newer one wrote. The installer reads the same file before it starts anything.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

LOG = logging.getLogger(__name__)
FILE = "version"
VERSION = re.compile(r"^(\d{1,6})\.(\d{1,6})\.(\d{1,6})$")


def _parts(text: str) -> tuple[int, ...] | None:
    match = VERSION.match(text.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def read(path: Path) -> str:
    """The text of the version file; "" when it is missing, damaged or cannot be read (all mean: unknown)."""
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return ""
    return text if _parts(text) else ""


def mark(data_dir: Path, version: str | None) -> None:
    """Notes `version` in the data folder; raises when a newer version was there before."""
    own = _parts(version or "")
    if own is None:  # not a released image (tests, development)
        return
    path = data_dir / FILE
    try:
        path.read_bytes()
    except PermissionError as exc:  # unknown is not good enough here: it may be newer data
        raise RuntimeError(
            "The note of the data's version cannot be read, so this may be data of a newer Zevs. Strategies may "
            "still be running and positions may be open: check them on Bybit."
        ) from exc
    except OSError:
        pass  # missing or damaged: unknown
    stored = read(path)
    found = _parts(stored)
    if found is not None and found > own:
        raise RuntimeError(
            f"The data was written by Zevs {stored.strip()}, which is newer than this {version}. "
            "Install that version or a newer one. Strategies may still be running and positions may be open: "
            "check them on Bybit."
        )
    if stored == f"{version}\n":
        return
    new = data_dir / f"{FILE}.new"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        new.write_text(f"{version}\n", encoding="ascii", newline="\n")
        os.replace(new, path)
    except OSError as exc:
        # an older version noted here would let an even older one in later: only then stop
        if found is not None and found < own:
            raise
        LOG.warning("could not note the version in the data folder (%s)", type(exc).__name__)
