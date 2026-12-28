"""Check a Premium package and unpack it (spec 4.2 and 5.3). Nothing of it is run or imported.

The chain: release key, manifest, SHA-256 of the file, SHA-256 of PACKAGE.json, SHA-256 of each file.
The tar is read here, block by block: only ordinary files are taken, and nothing that a tar may
carry besides them.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import uuid
import zlib
from pathlib import Path
from typing import BinaryIO

from .keys import PRODUCT
from .signing import Refused, open_manifest_bytes

MAX_DOWNLOAD = 60 * 1024 * 1024
MAX_UNPACKED = 400 * 1024 * 1024
MAX_FILES = 30_000
MAX_FILE = 64 * 1024 * 1024
MAX_PACKAGE_JSON = 8 * 1024 * 1024
MAX_PATH_RECORD = 4096
BLOCK = 512

_PATH = re.compile(r"[A-Za-z0-9._+\-@~/]{1,240}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"(\d{1,5})\.(\d{1,5})\.(\d{1,5})\.(\d{1,5})")
BESIDE = ("manifest.json", "manifest.sig")


def version_tuple(version: object) -> tuple[int, ...]:
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise Refused("format")
    return tuple(map(int, match.groups()))


def folder_of(manifest: dict) -> str:
    return manifest["sha256"][:16]


def check_manifest(
    raw: bytes, signature: bytes, release_keys: tuple[bytes, ...], free_version: str
) -> dict:
    """The manifest of a Premium release that fits this free version."""
    fields = open_manifest_bytes(raw, signature, release_keys)
    if fields.get("format") != 1 or fields.get("product") != PRODUCT:
        raise Refused("product")
    if fields.get("edition") != "premium":
        raise Refused("edition")
    size, inside = fields.get("size"), fields.get("package")
    if type(size) is not int or not 0 < size <= MAX_DOWNLOAD:
        raise Refused("size")
    if not isinstance(inside, dict):
        raise Refused("format")
    version = version_tuple(fields.get("version"))
    fits = inside.get("fits")
    if fits != ".".join(map(str, version[:3])) or fits != free_version:
        raise Refused("fits")
    if not all(
        isinstance(value, str) and _SHA256.fullmatch(value)
        for value in (fields.get("sha256"), inside.get("package_json_sha256"))
    ):
        raise Refused("format")
    unpacked, files = inside.get("unpacked_size"), inside.get("files")
    if type(unpacked) is not int or not 0 <= unpacked <= MAX_UNPACKED:
        raise Refused("size")
    if type(files) is not int or not 0 < files <= MAX_FILES:
        raise Refused("size")
    return fields


def file_sha256(path: Path) -> str:
    found = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1024 * 1024):
            found.update(block)
    return found.hexdigest()


# ---- reading the tar -------------------------------------------------------------------------------


def _exactly(source: BinaryIO, count: int) -> bytes:
    data = source.read(count)
    if len(data) != count:
        raise Refused("truncated")
    return data


def _octal(field: bytes) -> int:
    text = field.split(b"\0")[0].strip()
    if not text:
        return 0
    if not re.fullmatch(rb"[0-7]+", text):
        raise Refused("header")
    return int(text, 8)


def _records(data: bytes) -> dict[bytes, bytes]:
    """The records of an extended header: "<length> <key>=<value>\n"."""
    found: dict[bytes, bytes] = {}
    while data:
        head = data.split(b" ", 1)[0]
        if not head.isdigit() or not len(head) + 3 <= int(head) <= len(data):
            raise Refused("name_header")
        record, data = data[: int(head)], data[int(head) :]
        key, equals, value = record[len(head) + 1 : -1].partition(b"=")
        if not equals or not record.endswith(b"\n") or key in found:
            raise Refused("name_header")
        found[key] = value
    return found


def _entries(source: BinaryIO):
    """(name, size) of every ordinary file; the caller reads the content before going on."""
    long_name: bytes | None = None
    while True:
        head = source.read(BLOCK)
        if head == b"" or head == bytes(BLOCK):
            if long_name is not None:
                raise Refused("name_header")
            return
        if len(head) != BLOCK:
            raise Refused("truncated")
        stored = _octal(head[148:156])
        if stored != sum(head[:148]) + 8 * 32 + sum(head[156:]):
            raise Refused("header")
        size, kind = _octal(head[124:136]), head[156:157]
        padding = -size % BLOCK
        short = head[:100].split(b"\0")[0]
        if head[257:263] == b"ustar\0" and (prefix := head[345:500].split(b"\0")[0]):
            short = prefix + b"/" + short
        if kind == b"x":
            if long_name is not None or size > MAX_PATH_RECORD:
                raise Refused("name_header")
            records = _records(_exactly(source, size))
            _exactly(source, padding)
            if set(records) != {b"path"}:
                raise Refused("name_header")
            long_name = records[b"path"]
            continue
        if long_name is not None and long_name[:100] != short[:100]:
            raise Refused("name_header")
        if kind not in (b"0", b"\0"):
            raise Refused("only_files")
        name, long_name = long_name or short, None
        try:
            text = name.decode("ascii")
        except UnicodeDecodeError as exc:
            raise Refused("path") from exc
        yield text, size
        _exactly(source, padding)


def _take(source: BinaryIO, size: int, out: BinaryIO | None) -> str:
    """Read the content of one entry; its SHA-256."""
    found = hashlib.sha256()
    while size:
        block = _exactly(source, min(size, 1024 * 1024))
        found.update(block)
        if out is not None:
            out.write(block)
        size -= len(block)
    return found.hexdigest()


def _listing(package_json: bytes, manifest: dict) -> dict[str, dict]:
    inside = manifest["package"]
    try:
        package = json.loads(package_json)
        facts = (package["format"], package["product"], package["version"], package["fits"])
        python = package["python"]
        files = {row["path"]: (row["size"], row["sha256"]) for row in package["files"]}
        total = sum(size for size, _ in files.values())
        usable = all(type(size) is int and 0 <= size <= MAX_FILE for size, _ in files.values())
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise Refused("package_json") from exc
    if facts != (1, PRODUCT, manifest["version"], inside["fits"]) or not usable:
        raise Refused("package_json")
    if python != f"{sys.version_info[0]}.{sys.version_info[1]}":
        raise Refused("python")
    if len(files) != len(package["files"]):
        raise Refused("twice")
    if len(files) != inside["files"] or total != inside["unpacked_size"]:
        raise Refused("size")
    return files


def _write_target(root: Path, name: str) -> BinaryIO:
    target = root / name
    try:
        folder = root
        for part in name.split("/")[:-1]:
            folder = folder / part
            if not folder.is_dir():
                folder.mkdir()
                os.chmod(folder, 0o755)
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except (FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
        raise Refused("path") from exc  # a name that is a file and a folder
    if hasattr(os, "fchmod"):
        os.fchmod(handle, 0o644)
    return os.fdopen(handle, "wb")


def _unpack(source: BinaryIO, manifest: dict, root: Path) -> None:
    entries = _entries(source)
    name, size = next(entries, (None, 0))
    if name != "PACKAGE.json" or size > MAX_PACKAGE_JSON:
        raise Refused("package_json_is_first")
    package_json = _exactly(source, size)
    if hashlib.sha256(package_json).hexdigest() != manifest["package"]["package_json_sha256"]:
        raise Refused("package_json_hash")
    listed = _listing(package_json, manifest)
    with _write_target(root, "PACKAGE.json") as out:
        out.write(package_json)
    seen: set[str] = set()
    lower: set[str] = set()
    for name, size in entries:
        parts = name.split("/")
        if not _PATH.fullmatch(name) or any(part in ("", ".", "..") for part in parts):
            raise Refused("path")
        if name in seen:
            raise Refused("twice")
        if name.lower() in lower:
            raise Refused("case")
        if name in BESIDE or name == "PACKAGE.json":
            raise Refused("path")
        seen.add(name)
        lower.add(name.lower())
        if name not in listed:
            raise Refused("not_listed")
        # the size is checked before anything is read: never more than was announced
        if size != listed[name][0]:
            raise Refused("size")
        with _write_target(root, name) as out:
            if _take(source, size, out) != listed[name][1]:
                raise Refused("hash")
    if set(listed) - seen:
        raise Refused("missing")


def install(
    archive: Path,
    manifest_raw: bytes,
    signature: bytes,
    packages: Path,
    release_keys: tuple[bytes, ...],
    free_version: str,
) -> str:
    """Check everything, unpack to `packages/.new-<id>` and rename. Returns the folder's name."""
    manifest = check_manifest(manifest_raw, signature, release_keys, free_version)
    if archive.stat().st_size != manifest["size"] or file_sha256(archive) != manifest["sha256"]:
        raise Refused("checksum")
    folder = folder_of(manifest)
    packages.mkdir(parents=True, exist_ok=True)
    os.chmod(packages, 0o755)
    for left in packages.glob(".*"):  # of an unpacking that a power cut stopped
        shutil.rmtree(left, ignore_errors=True)
    new = packages / f".new-{uuid.uuid4().hex}"
    new.mkdir()
    try:
        os.chmod(new, 0o755)
        try:
            with gzip.open(archive, "rb") as source:
                _unpack(source, manifest, new)
        except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
            raise Refused("truncated") from exc
        for name, data in zip(BESIDE, (manifest_raw, base64.b64encode(signature) + b"\n")):
            (new / name).write_bytes(data)
            os.chmod(new / name, 0o644)
        if hasattr(os, "sync"):
            os.sync()  # on the disk before the folder gets its name
        target = packages / folder
        if target.exists():  # a damaged copy of the same package
            os.replace(target, packages / f".old-{uuid.uuid4().hex}")
        os.replace(new, target)
    finally:
        for left in packages.glob(".*"):
            shutil.rmtree(left, ignore_errors=True)
    return folder


def verify_installed(
    folder: Path, release_keys: tuple[bytes, ...], free_version: str | None = None
) -> dict:
    """
    Signature and every hash of an unpacked package. Returns its manifest. `free_version` None
    takes the version the package was made for.
    """
    try:
        raw = (folder / "manifest.json").read_bytes()
        signature = base64.b64decode((folder / "manifest.sig").read_bytes().strip(), validate=True)
        if free_version is None:
            free_version = json.loads(raw)["package"]["fits"]
        manifest = check_manifest(raw, signature, release_keys, free_version)
        package_json = (folder / "PACKAGE.json").read_bytes()
        if hashlib.sha256(package_json).hexdigest() != manifest["package"]["package_json_sha256"]:
            raise Refused("package_json_hash")
        for name, (size, digest) in _listing(package_json, manifest).items():
            path = folder / name
            if not path.is_file() or path.stat().st_size != size or file_sha256(path) != digest:
                raise Refused("hash")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Refused("missing") from exc
    return manifest
