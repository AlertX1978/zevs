"""Makes Premium packages and their signed manifests for tests."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

from tests import contract

PYTHON = f"{sys.version_info[0]}.{sys.version_info[1]}"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tar_of(entries: list[tuple[tarfile.TarInfo, bytes]], **pax) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT, **pax) as tar:
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue(), mtime=0)


def entry(name: str, data: bytes, kind: bytes = tarfile.REGTYPE) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime, info.type = len(data), 0o644, 0, kind
    return info, data


def package_json(
    files: dict[str, bytes], version: str, fits: str, python: str = PYTHON, **changes
) -> bytes:
    rows = [{"path": p, "size": len(d), "sha256": sha(d)} for p, d in sorted(files.items())]
    value = {
        "format": 1,
        "product": "zevs-premium",
        "version": version,
        "fits": fits,
        "python": python,
        "unpacked_size": sum(len(d) for d in files.values()),
        "files": rows,
    }
    return json.dumps(value | changes, separators=(",", ":")).encode()


def manifest_for(
    archive: bytes, first: bytes, version: str, fits: str, signer: str = "release", **changes
) -> tuple[bytes, bytes]:
    listed = json.loads(first)
    value = {
        "format": 1,
        "product": "zevs-premium",
        "edition": "premium",
        "version": version,
        "channel": "stable",
        "arch": "any",
        "file": f"zevs-premium-{version}.tar.gz",
        "size": len(archive),
        "sha256": sha(archive),
        "notes": "TEST ONLY",
        "package": {
            "fits": fits,
            "package_json_sha256": sha(first),
            "unpacked_size": sum(row["size"] for row in listed["files"]),
            "files": len(listed["files"]),
        },
    }
    raw = json.dumps(value | changes, indent=2).encode()
    return raw, contract.private(signer).sign(raw)


def make(
    files: dict[str, bytes], version: str = "1.1.0.1", **manifest_changes
) -> tuple[bytes, bytes, bytes]:
    """(archive, manifest, signature) of a good package."""
    fits = version.rsplit(".", 1)[0]
    first = package_json(files, version, fits)
    entries = [entry("PACKAGE.json", first)]
    entries += [entry(name, data) for name, data in sorted(files.items())]
    archive = tar_of(entries)
    raw, signature = manifest_for(archive, first, version, fits, **manifest_changes)
    return archive, raw, signature


def write(folder: Path, archive: bytes) -> Path:
    path = folder / "package.tar.gz"
    path.write_bytes(archive)
    return path
