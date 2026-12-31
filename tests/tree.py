"""The files of this repository, for the tests in this folder. Standard library only."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {
    ".git",
    "dist",
    ".next",
    ".out",
    ".ruff_cache",
    "__pycache__",
    "node_modules",
    "test-results",
}
# Untracked files a working folder can have: the secrets made at first start and what the installer writes.
# In a Git worktree ".git" is a file that names a folder of this computer.
SKIP_FILES = {
    ".env",
    "zevs-install.log",
    "zevs-install.state",
    "zevs-install.wsl",
    "zevs-install.folder",
    "zevs-install.result",
    "zevs-update.log",
    ".git",
}
# The only files that are not text. Every other file has to be UTF-8, so that the tests can read it.
BINARY_TYPES = (".png", ".jpg", ".ico")


def files() -> Iterator[tuple[str, Path]]:
    for folder, dirs, names in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(names):
            if name not in SKIP_FILES:
                path = Path(folder, name)
                yield path.relative_to(ROOT).as_posix(), path


def texts() -> Iterator[tuple[str, str]]:
    """Every text file as (relative path, text); files that are not UTF-8 are binary."""
    for rel, path in files():
        try:
            yield rel, path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
