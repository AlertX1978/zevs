"""
Symlink/FIFO/size-safe access to files in directories that less trusted containers can write.

The `platform_jobs` volume is shared with the backtester sandbox. Even though the sandbox child
now runs as a different user that cannot write there, the API treats everything it finds in that
volume as untrusted: files are opened with `O_NOFOLLOW` (and `O_NONBLOCK` so a FIFO cannot hang
us), must be regular files, and are size capped before they are parsed. Markers the API creates
use `O_EXCL | O_NOFOLLOW`, so a planted symlink can never make the API truncate another file.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

MAX_JSON_BYTES = 32 * 1024 * 1024


class UnsafeFile(OSError):
    """
    The path is a symlink, not a regular file, or too large.
    """


def read_bytes_nofollow(path: Path | str, max_bytes: int = MAX_JSON_BYTES) -> bytes:
    """
    Read a regular file without following symlinks, refusing anything larger than `max_bytes`.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == 40:  # ELOOP: a symlink
            raise UnsafeFile(f"{path} is a symlink") from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafeFile(f"{path} is not a regular file")
        if info.st_size > max_bytes:
            raise UnsafeFile(f"{path} is larger than {max_bytes} bytes")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise UnsafeFile(f"{path} is larger than {max_bytes} bytes")
    return data


def read_json_nofollow(path: Path | str, max_bytes: int = MAX_JSON_BYTES) -> Any:
    """
    `json.loads` of a file read with `read_bytes_nofollow`.
    """
    return json.loads(read_bytes_nofollow(path, max_bytes))


def create_marker_nofollow(path: Path | str) -> None:
    """
    Create an empty marker file exclusively and without following a planted symlink.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return  # already requested (or a planted entry: either way nothing is written)
    os.close(fd)
