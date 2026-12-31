"""
ParquetDataCatalog helpers shared by the downloader (platform-api) and the recorder.

* Cross-process write lock (`flock` on `<catalog>/.write.lock`): the downloader and the recorder
  both append to the same catalog.
* `merge_bars()` is idempotent and merge-safe: bars that are already present are skipped; new bars
  that fall into a gap are appended; new bars inside an existing interval (holes) are healed by
  rewriting that span (the catalog refuses overlapping files, so the span is deleted and rewritten
  from a merged, de-duplicated list, with a recovery copy in `<catalog>/.recovery` meanwhile).
* Patch D71: crash safety. Every rewrite of a series (merge, consolidation, retention) keeps the
  old files as hard links in `.recovery` until the new files are complete and fsynced; start-up and
  before-write self-repair finish or undo an interrupted rewrite and move empty or truncated files
  to `.broken`.
* Listing: instruments, bar types, covered ranges and row counts.
"""

from __future__ import annotations

import calendar
import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Loaded with this module, so in the main thread when the API starts, and not at the first use in a worker thread: the
# engine's memory allocator breaks when the thread that loads it first ends (a segmentation fault). This starts no
# engine and no node.
import nautilus_trader.persistence  # noqa: F401

from .compiler.registry import INTERVAL_SECONDS

NS_PER_SEC = 1_000_000_000
LOG = logging.getLogger("catalog_ops")

# a file of more than twice this many candles is split into parts of this size before it is filled: a rewrite
# loads whole files, which for years of candles takes gigabytes and holds the lock for long
SPLIT_PART = 100_000
FREE_SPACE_EXTRA = 50 * 1024**2  # and twice the size of the files a rewrite touches
NEEDS_SPACE_TO_REPAIR = (
    "Your candles are safe, but Zevs needs free space to put them back. "
    "Free some space, then restart Zevs."
)
DISK_FULL = "the disk is full: free some space and start again; what was downloaded is kept"
# identifier -> (signature of the series' parquet files, row count). The signature is the files'
# paths, sizes and mtimes (NOT the covered intervals: healing a hole inside unchanged coverage
# rewrites files without changing the intervals and must invalidate the count).
_COUNT_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], int]] = {}


def _files_signature(catalog: Any, base: Path, identifier: str) -> tuple[tuple[str, int, int], ...]:
    from nautilus_trader.model import NautilusDataType

    out = []
    for name in sorted(
        str(f) for f in catalog.list_parquet_files(NautilusDataType.Bar, identifier)
    ):
        try:
            st = os.stat(
                name if os.path.isabs(name) else base / name
            )  # listed relative to the catalog
            out.append((name, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append((name, -1, -1))
    return tuple(out)


def open_catalog(path: Path | str) -> Any:
    """
    Open (creating the directory if needed) a writable ParquetDataCatalog.
    """
    from nautilus_trader.persistence import ParquetDataCatalog

    Path(path).mkdir(parents=True, exist_ok=True)
    return ParquetDataCatalog(str(path))


@contextmanager
def write_lock(catalog_path: Path | str, timeout: float = 120.0) -> Iterator[None]:
    """
    Exclusive cross-process lock for catalog writers.
    """
    with _locked(catalog_path, fcntl.LOCK_EX, timeout):
        yield


@contextmanager
def _locked(catalog_path: Path | str, how: int, timeout: float) -> Iterator[None]:
    """
    `.write.lock` for who writes: exclusive, or shared (readers go on, other writers wait).
    """
    lock_path = Path(catalog_path) / ".write.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, how | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("timed out waiting for the catalog write lock") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def read_lock(catalog_path: Path | str, timeout: float = 30.0) -> Iterator[None]:
    """
    Shared lock: readers wait while a writer is in the middle of a delete + rewrite merge.

    Works on a read-only mount too (only an fd is needed); without a lock file there is nothing to
    wait for.
    """
    lock_path = Path(catalog_path) / ".write.lock"
    try:
        handle = lock_path.open("rb")
    except OSError:
        yield
        return
    with handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    break  # never block readers forever; a stale writer must not stop backtests
                time.sleep(0.1)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_UN)


# ---- Patch D71: crash-safe candle store --------------------------------------------------------
#
# The engine's catalog writes a new file under a temporary name (`<name>.parquet#1`), renames it to its
# final name and never fsyncs anything. It rewrites a series (consolidation, delete + rewrite) by
# writing the new file and then removing the old ones. After a hard reboot a series can be left with only an empty or half-written file. Everything
# below keeps the old data recoverable until the new data is complete and on disk. Every function here expects the caller to hold
# `write_lock`.
RECOVERY_DIRNAME = ".recovery"
BROKEN_DIRNAME = ".broken"
JOURNAL_NAME = ".repair-log.jsonl"
MANIFEST_NAME = "rewrite.json"
NOTICE_DAYS = 7  # how long a repair event stays in the status shown to the owner

# Test hook: called with the name of the step just completed. A test makes it raise (or kill the
# process) to simulate the machine dying right after that step. None in production.
_FAULT: Callable[[str], None] | None = None
# folder -> {file -> (size, mtime_ns)} of the files that passed the structure check, so a flush only
# looks at new files. `check_dir` drops the entries of files that are gone, so it cannot grow.
_GOOD: dict[str, dict[str, tuple[int, int]]] = {}
# recovery folder -> time of its last failed apply (a flush of one series does not retry it for a while)
_APPLY_FAILED: dict[str, float] = {}
APPLY_RETRY_SECS = 600
# (series, first ns, last ns) -> (state of the series' files, history is back)
_BACK_CACHE: dict[tuple[str, int, int], tuple[tuple[Any, ...], bool]] = {}
HISTORY_BACK_SHARE = 0.995
_SPAN_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d)-(\d\d)-(\d\d)-(\d{9})Z$")


class RewriteError(RuntimeError):
    """
    A rewrite of a series did not end with all the data on disk; the old data was put back.
    """


class RecoveryPending(RuntimeError):
    """
    A recovery copy of this series could not be applied; nothing may be deleted from the series until
    it is (a later repair would bring the deleted bars back).
    """


class DiskFull(OSError):
    """
    Not enough free space for a rewrite; the message is for the owner.
    """

    def __init__(self, message: str) -> None:
        super().__init__(errno.ENOSPC, message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def is_disk_full(exc: BaseException) -> bool:
    return (
        getattr(exc, "errno", None) == errno.ENOSPC
        or "No space left" in str(exc)
        or "disk is full" in str(exc)  # SQLite
    )


def require_free_space(catalog_path: Path | str) -> None:
    """
    Before anything new is written: `FREE_SPACE_EXTRA` stays free, so that Flatten and Kill can always write.
    When the free space cannot be found out the write goes on.
    """
    try:
        free = shutil.disk_usage(catalog_path).free
    except OSError:
        return
    if free < FREE_SPACE_EXTRA:
        raise DiskFull(DISK_FULL)


def require_space(catalog_path: Path | str, files: list[Path], margin: int | None = None) -> None:
    """
    Before a rewrite touches anything: there must be room for about twice the files it replaces (the
    recovery copy links the old ones; the new ones and a repair need their own room). When the free
    space cannot be found out the rewrite goes on. `margin`: what is asked for on top (`FREE_SPACE_EXTRA`
    when not said).
    """
    if not files:
        return
    needed = 2 * sum(f.stat().st_size for f in files)
    needed += FREE_SPACE_EXTRA if margin is None else margin
    try:
        free = shutil.disk_usage(catalog_path).free
    except OSError:
        return
    if free < needed:
        raise DiskFull(
            f"the disk is full: {needed / 1024**3 + 0.005:.2f} GB are needed and "
            f"{free / 1024**3:.2f} GB are free. Free some space and start again; what was downloaded is kept"
        )


def _files_touching(folder: Path, first: int, last: int) -> list[Path]:
    """
    The files of a series whose time span touches `first` to `last` (a name that cannot be read counts).
    """
    out = []
    for f in _parquet_files(folder):
        span = _name_span(f.name)
        if span is None or (span[1] >= first and span[0] <= last):
            out.append(f)
    return out


def _at(step: str) -> None:
    if _FAULT is not None:
        _FAULT(step)


def _sync_file(path: Path | str) -> None:
    """
    Force one file's data and inode to disk. `fsync` works on a read-only descriptor on Linux.
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_dir(path: Path | str) -> None:
    """
    Force a folder's entries (new, renamed or removed names) to disk.
    """
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_tree(top: Path) -> None:
    """
    fsync every file and every folder below `top` (folders last, so their entries are final).
    """
    for dirpath, _dirs, files in os.walk(top, topdown=False):
        for name in files:
            _sync_file(os.path.join(dirpath, name))
        _sync_dir(dirpath)


def _remove_tree(path: Path) -> None:
    """
    Remove a folder file by file. A death half way leaves a smaller folder that is removed again
    (only folders that are already retired are removed this way).
    """
    for dirpath, _dirs, files in os.walk(path, topdown=False):
        for name in files:
            os.unlink(os.path.join(dirpath, name))
            _at("remove_step")
        os.rmdir(dirpath)


def series_dir(catalog_path: Path | str, bar_type: str) -> Path:
    return Path(catalog_path) / "data" / "bars" / bar_type


def _parquet_files(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            return sorted(Path(e.path) for e in entries if e.name.endswith(".parquet"))
    except (FileNotFoundError, NotADirectoryError):
        return []


def probe_parquet(path: Path | str) -> str | None:
    """
    None when the file has the structure of a complete parquet file (start marker, footer, end
    marker), else a plain reason. A write that was cut short has no footer.
    """
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size == 0:
                return "the file is empty (0 bytes)"
            if size < 12:
                return "the file is too short to be a parquet file"
            head = fh.read(4)
            fh.seek(-8, os.SEEK_END)
            tail = fh.read(8)
    except OSError as exc:
        return f"the file cannot be read ({exc.strerror or exc})"
    if head != b"PAR1":
        return "the file is not a parquet file"
    if tail[4:] != b"PAR1":
        return "the file has no footer (the write was cut short)"
    footer = int.from_bytes(tail[:4], "little")
    if footer == 0 or footer > size - 12:
        return "the footer of the file is damaged"
    return None


class _Thrift:
    """
    Just enough of the Thrift compact protocol to read `num_rows` from a parquet footer.
    """

    def __init__(self, buf: bytes) -> None:
        self.b = buf
        self.i = 0

    def varint(self) -> int:
        shift = result = 0
        while True:
            byte = self.b[self.i]
            self.i += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    def zigzag(self) -> int:
        n = self.varint()
        return (n >> 1) ^ -(n & 1)

    def skip(self, kind: int) -> None:
        if kind in (1, 2):  # booleans inside a struct carry their value in the field header
            return
        if kind == 3:
            self.i += 1
        elif kind in (4, 5, 6):
            self.varint()
        elif kind == 7:
            self.i += 8
        elif kind == 8:
            length = (
                self.varint()
            )  # (read first: `self.i += self.varint()` would lose the length bytes)
            self.i += length
        elif kind in (9, 10):
            head = self.b[self.i]
            self.i += 1
            size, elem = head >> 4, head & 0x0F
            if size == 15:
                size = self.varint()
            for _ in range(size):
                self.skip_elem(elem)
        elif kind == 11:
            size = self.varint()
            if size:
                kv = self.b[self.i]
                self.i += 1
                for _ in range(size):
                    self.skip_elem(kv >> 4)
                    self.skip_elem(kv & 0x0F)
        elif kind == 12:
            self.fields(None)
        else:
            raise ValueError(f"unknown thrift type {kind}")

    def skip_elem(self, kind: int) -> None:
        if kind in (1, 2):  # a boolean inside a list or map takes one byte
            self.i += 1
        else:
            self.skip(kind)

    def fields(self, want: int | None) -> int | None:
        last = 0
        while True:
            byte = self.b[self.i]
            self.i += 1
            if byte == 0:
                return None
            kind, delta = byte & 0x0F, byte >> 4
            last = last + delta if delta else self.zigzag()
            if want is not None and last == want and kind == 6:
                return self.zigzag()
            self.skip(kind)


def parquet_rows(path: Path | str) -> int | None:
    """
    Row count from the parquet footer (cheap: reads only the footer), None when it cannot be read.
    """
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            fh.seek(-8, os.SEEK_END)
            tail = fh.read(8)
            length = int.from_bytes(tail[:4], "little")
            if tail[4:] != b"PAR1" or length == 0 or length > size - 12:
                return None
            fh.seek(-8 - length, os.SEEK_END)
            footer = fh.read(length)
        return _Thrift(footer).fields(3)
    except (OSError, IndexError, ValueError):
        return None


def _name_span(name: str) -> tuple[int, int] | None:
    """
    First and last timestamp (ns) from a catalog file name `<first>_<last>.parquet`, or None.
    """
    stem = name[: -len(".parquet")] if name.endswith(".parquet") else name
    first, _, last = stem.partition("_")
    out = []
    for part in (first, last):
        match = _SPAN_RE.match(part)
        if match is None:
            return None
        y, mo, d, h, mi, s, ns = (int(g) for g in match.groups())
        stamp = calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0))
        out.append(stamp * NS_PER_SEC + ns)
    return out[0], out[1]


def _disjoint(files: list[Path]) -> bool:
    """
    True when the files' name spans do not overlap (the catalog's own rule for one series).
    """
    spans = []
    for f in files:
        span = _name_span(f.name)
        if span is None:
            return False
        spans.append(span)
    spans.sort()
    return all(b[0] > a[1] for a, b in zip(spans, spans[1:], strict=False))


# ---- journal: the record of repairs the owner is shown ----------------------------------------
def _journal_trim(path: Path) -> None:
    """
    Drop the lines older than `NOTICE_DAYS` (an entry younger than that is never lost): write the
    kept lines to a temp file, fsync it, rename it over the log, fsync the folder.
    """
    cutoff = time.time() - NOTICE_DAYS * 86_400
    lines = path.read_text(encoding="utf-8").splitlines()
    kept = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and float(event.get("ts") or 0) >= cutoff:
            kept.append(line)
    if len(kept) == len(lines):
        return
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write("".join(line + "\n" for line in kept))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _sync_dir(path.parent)


def _journal_add(catalog_path: Path | str, **event: Any) -> None:
    path = Path(catalog_path) / JOURNAL_NAME
    try:
        new = not path.exists()
        if not new:
            _journal_trim(path)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), **event}) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if new:
            _sync_dir(path.parent)
    except OSError:
        LOG.exception("could not write the repair log")


def read_journal(catalog_path: Path | str, days: float = NOTICE_DAYS) -> list[dict[str, Any]]:
    path = Path(catalog_path) / JOURNAL_NAME
    cutoff = time.time() - days * 86_400
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-500:]
    except OSError:
        return out
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and float(event.get("ts") or 0) >= cutoff:
            out.append(event)
    return out


def _iso_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _files_state(folder: Path, first: int = 0, last: int = 2**62) -> tuple[Any, ...]:
    """
    Name, size and time of the files of a series folder whose time span touches `first` to `last`
    (a new file at the end of the series does not change the state of an old span).
    """
    out = []
    for f in _parquet_files(folder):
        span = _name_span(f.name)
        if span is not None and (span[1] < first or span[0] > last):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        out.append((f.name, st.st_size, st.st_mtime_ns))
    return tuple(out)


def _bars_between(root: Path, series: str, first: int, last: int, step: int) -> int:
    """
    How many bars of the series lie between two times (both included), counted in slices so that a
    long span is never held in memory at once.
    """
    from nautilus_trader.model import NautilusDataType

    catalog = open_catalog(root)
    got, start, chunk = 0, first, step * 20_000
    with read_lock(root, timeout=1.0):
        while start <= last:
            end = min(start + chunk - 1, last)
            found = catalog.query(NautilusDataType.Bar, identifiers=[series], start=start, end=end)
            got += len(found)
            start = end + 1
    return got


def _history_back(catalog_path: Path, series: str | None, span: Any) -> bool:
    """
    True when the live series holds the candles of a quarantined file's time span again (a download
    healed it). Decided from the real bars, not from file names: the count of bars between the two
    times must reach the expected count less 0.5 percent. A file whose span is not known is never
    "back". The answer is kept per (series, files) so the query does not run at every status.
    """
    if not series or not isinstance(span, list) or len(span) != 2:
        return False
    key = (series, int(span[0]), int(span[1]))
    state = _files_state(series_dir(catalog_path, series), key[1], key[2])
    cached = _BACK_CACHE.get(key)
    if cached is not None and cached[0] == state:
        return cached[1]
    if not state:
        return False
    try:
        step = interval_seconds(parse_bar_type(series)["interval"]) * NS_PER_SEC
        expected = (key[2] - key[1]) // step + 1
        got = _bars_between(Path(catalog_path), series, key[1], key[2], step)
    except Exception:  # a series that cannot be read now is not "back"
        return False
    result = got >= expected * HISTORY_BACK_SHARE
    if len(_BACK_CACHE) > 1000:
        _BACK_CACHE.clear()
    _BACK_CACHE[key] = (state, result)
    return result


def _open_recoveries(root: Path) -> dict[str, str | None]:
    """
    `rewrite-*` recovery folders that exist now -> the series their manifest names (None: unreadable).
    """
    out: dict[str, str | None] = {}
    base = root / RECOVERY_DIRNAME
    try:
        names = sorted(p.name for p in base.iterdir() if p.name.startswith("rewrite-"))
    except OSError:
        return out
    for name in names:
        try:
            manifest = json.loads((base / name / MANIFEST_NAME).read_text(encoding="utf-8"))
            out[name] = manifest["bar_type"]
        except (OSError, ValueError, KeyError):
            out[name] = None
    return out


def repair_notice(catalog_path: Path | str) -> dict[str, list[dict[str, Any]]]:
    """
    What the owner is told (recorder status, Data page): files quarantined, recoveries applied and
    recoveries that could not be applied, in the last `NOTICE_DAYS` days. A quarantined file whose
    span the series holds again is marked `history_back`.
    """
    root = Path(catalog_path)
    quarantined: list[dict[str, Any]] = []
    recovered: list[dict[str, Any]] = []
    failed: dict[str, dict[str, Any]] = {}
    open_folders = _open_recoveries(root)
    for e in read_journal(root):
        if e.get("kind") == "quarantined":
            raw = e.get("span")
            span = raw if isinstance(raw, list) and len(raw) == 2 else None
            quarantined.append(
                {
                    "time": _iso_ts(float(e["ts"])),
                    "series": e.get("series"),
                    "folder": e.get("folder"),
                    "file": e.get("file"),
                    "reason": e.get("reason"),
                    "bytes": e.get("bytes"),
                    "kept_in": e.get("kept_in"),
                    "span_start": _iso(int(span[0])) if span else None,
                    "span_end": _iso(int(span[1])) if span else None,
                    "history_back": _history_back(root, e.get("series"), span),
                }
            )
        elif e.get("kind") == "recovery":
            recovered.append(
                {
                    "time": _iso_ts(float(e["ts"])),
                    "series": e.get("series"),
                    "operation": e.get("op"),
                    "bars_restored": e.get("bars_restored"),
                }
            )
        elif e.get("kind") == "recovery_failed" and e.get("folder") in open_folders:
            failed[str(e["folder"])] = {
                "time": _iso_ts(float(e["ts"])),
                "series": e.get("series"),
                "reason": e.get("reason"),
            }
    return {
        "quarantined": quarantined,
        "recovered": recovered,
        "recovery_failed": list(failed.values()),
    }


# ---- quarantine ----------------------------------------------------------------------------------
def quarantine_file(
    catalog_path: Path | str,
    path: Path,
    reason: str,
    series: str | None = None,
    kind: str = "quarantined",
) -> Path:
    """
    Move a damaged file out of its series folder into `<catalog>/.broken/<UTC time>/<same relative
    path>` (never deleted: the bytes are kept), log it loudly and record it for the owner.
    """
    root = Path(catalog_path)
    rel = path.relative_to(root)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
    dest = root / BROKEN_DIRNAME / stamp / rel
    n = 0
    while dest.exists():
        n += 1
        dest = root / BROKEN_DIRNAME / stamp / rel.parent / f"{rel.name}.{n}"
    size = path.stat().st_size
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(path, dest)
    _sync_dir(path.parent)
    cursor = dest.parent
    while cursor != root:  # new folders: make their names durable up to the catalog folder
        _sync_dir(cursor)
        cursor = cursor.parent
    _sync_dir(root)
    _GOOD.get(str(path.parent), {}).pop(str(path), None)
    try:
        path.parent.rmdir()  # an emptied series folder is not left behind
        _sync_dir(path.parent.parent)
    except OSError:
        pass
    LOG.error(
        "QUARANTINED a damaged candle file: %s (%s). It was moved to %s and is kept; the series "
        "works again without it. Download the history of %s again.",
        rel,
        reason,
        dest.relative_to(root),
        series or "this series",
    )
    _journal_add(
        root,
        kind=kind,
        series=series,
        folder=path.parent.name,
        file=path.name,
        reason=reason,
        bytes=size,
        kept_in=str(dest.relative_to(root)),
        span=list(_name_span(path.name) or ()) or None,
    )
    return dest


def _engine_reads(catalog_path: Path, path: Path, bar_type: str) -> str | None:
    """
    Slow check used when a flush has failed: let the engine read the one file on its own (a hard
    link of it in a scratch catalog). None when it reads, else the engine's message.

    Only a data error of the engine counts as damage. When the check itself cannot be set up (the
    scratch folder, the link and the copy), when memory runs out, or when the system refuses (an
    OSError that carries an errno: disk full, too many open files), the file is kept: a good file is
    never moved because the check could not run.
    """
    from nautilus_trader.model import NautilusDataType

    scratch = catalog_path / RECOVERY_DIRNAME / f".probe-{uuid.uuid4().hex[:8]}"
    target = scratch / "data" / "bars" / bar_type
    try:
        try:
            target.mkdir(parents=True)
            try:
                os.link(path, target / path.name)
            except OSError:
                shutil.copyfile(path, target / path.name)
        except Exception as exc:
            LOG.warning("could not set up the read check of %s (%s); the file is kept", path, exc)
            return None
        try:
            open_catalog(scratch).query(NautilusDataType.Bar, identifiers=[bar_type])
        except MemoryError:
            return None
        except OSError as exc:
            if exc.errno is not None:  # a system condition, not a statement about the file
                LOG.warning("read check of %s stopped by the system (%s); file kept", path, exc)
                return None
            return f"the engine cannot read the file ({str(exc)[:120]})"
        except Exception as exc:
            return f"the engine cannot read the file ({str(exc)[:120]})"
        return None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        with contextlib.suppress(OSError):
            (catalog_path / RECOVERY_DIRNAME).rmdir()


def _temp_files(folder: Path) -> list[Path]:
    """
    `<name>.parquet#N` files: the engine writes its new file under such a name and renames it at
    once. Under the write lock any that is seen is the leftover of an interrupted write.
    """
    try:
        with os.scandir(folder) as entries:
            return sorted(Path(e.path) for e in entries if ".parquet#" in e.name)
    except (FileNotFoundError, NotADirectoryError):
        return []


def check_dir(
    catalog_path: Path | str,
    folder: Path,
    series: str | None,
    *,
    force: bool = False,
) -> int:
    """
    Quarantine every parquet file of `folder` that is empty or has no usable structure, and every
    leftover temporary file of an interrupted engine write. Files that passed before and are
    unchanged are skipped (`force` looks at all of them again and also lets the engine read each
    file). The cache forgets files that are gone. Returns how many files were quarantined.
    """
    root = Path(catalog_path)
    moved = 0
    for leftover in _temp_files(folder):
        quarantine_file(
            root,
            leftover,
            "a leftover of an engine write that was interrupted (no data of the series is lost)",
            series,
            kind="quarantined_temp",
        )
        moved += 1
    files = _parquet_files(folder)
    cache = _GOOD.setdefault(str(folder), {})
    for f in files:
        try:
            st = f.stat()
        except OSError:
            continue
        key = (st.st_size, st.st_mtime_ns)
        if not force and cache.get(str(f)) == key:
            continue
        problem = probe_parquet(f)
        if problem is None and force and series is not None:
            problem = _engine_reads(root, f, series)
        if problem is None:
            cache[str(f)] = key
            continue
        quarantine_file(root, f, problem, series)
        moved += 1
    seen = {str(f) for f in files}
    for gone in [k for k in cache if k not in seen]:
        del cache[gone]
    if not cache:
        _GOOD.pop(str(folder), None)
    return moved


def check_series(catalog_path: Path | str, bar_type: str, *, force: bool = False) -> int:
    return check_dir(catalog_path, series_dir(catalog_path, bar_type), bar_type, force=force)


def check_all(catalog_path: Path | str, *, force: bool = False) -> int:
    """
    `check_dir` for every folder under `<catalog>/data` that holds parquet files.
    """
    root = Path(catalog_path)
    moved = 0
    bars = root / "data" / "bars"
    visited = set()
    for dirpath, _dirs, files in os.walk(root / "data"):
        if any(".parquet" in name for name in files):
            folder = Path(dirpath)
            visited.add(str(folder))
            moved += check_dir(
                root, folder, folder.name if folder.parent == bars else None, force=force
            )
    prefix = str(root / "data") + os.sep
    for folder_key in [k for k in _GOOD if k.startswith(prefix) and k not in visited]:
        del _GOOD[folder_key]  # a folder that is gone
    return moved


# ---- protected rewrite -------------------------------------------------------------------------
def _query_series(root: Path, bar_type: str) -> list[Any]:
    from nautilus_trader.model import NautilusDataType

    if not _parquet_files(series_dir(root, bar_type)):
        return []
    return open_catalog(root).query(NautilusDataType.Bar, identifiers=[bar_type])


def _begin_rewrite(
    catalog_path: Path,
    bar_type: str,
    op: str,
    old_files: list[Path],
    new_bars: list[Any] | None,
    extra: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """
    Make the recovery copy of a series before it is touched, and commit it durably.

    Order: (1) force the old files' own data to disk, (2) hard-link them into a scratch folder
    (a copy only where links are impossible), plus the new bars when there are some, (3) write the
    manifest, (4) fsync every file and folder of the scratch folder, (5) rename it to its final
    name and fsync the parent. Only after (5) may the engine touch the series. A death before (5)
    leaves the series untouched and a scratch folder that is simply removed.
    """
    rec = catalog_path / RECOVERY_DIRNAME
    new_root = not rec.exists()
    rec.mkdir(exist_ok=True)
    token = f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
    building = rec / f".building-{token}"
    final = rec / f"rewrite-{token}"
    target = building / "old" / "data" / "bars" / bar_type
    target.mkdir(parents=True)
    entries = []
    for f in old_files:
        st = f.stat()
        _sync_file(f)
        try:
            os.link(f, target / f.name)
        except OSError:  # no hard links on this filesystem: a real copy, synced below
            shutil.copyfile(f, target / f.name)
        entries.append(
            {
                "name": f.name,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "dev": st.st_dev,
                "ino": st.st_ino,
            }
        )
    _at("recovery_linked")
    if new_bars:
        open_catalog(building / "new").write_bars(new_bars)
    _at("recovery_rows_written")
    manifest = {
        "version": 1,
        "op": op,
        "bar_type": bar_type,
        "created": time.time(),
        "old_files": entries,
        "new_bars": len(new_bars or ()),
        **(extra or {}),
    }
    (building / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    _sync_tree(building)
    _at("recovery_synced")
    os.rename(building, final)
    _sync_dir(rec)
    if new_root:
        _sync_dir(catalog_path)
    _at("recovery_committed")
    return final, manifest


def _finish_rewrite(final: Path) -> None:
    """
    Retire the recovery folder: an atomic rename first (from then on it is only garbage), then the
    removal file by file.
    """
    rec = final.parent
    retired = rec / f".removing-{final.name.removeprefix('rewrite-')}"
    os.rename(final, retired)
    _sync_dir(rec)
    _at("recovery_retired")
    _remove_tree(retired)
    _sync_dir(rec)
    _at("recovery_removed")
    with contextlib.suppress(OSError):
        rec.rmdir()


def _verify_rewrite(
    catalog: Any,
    root: Path,
    bar_type: str,
    final: Path,
    manifest: dict[str, Any],
    old_total: int | None,
    expected_delta: int | None,
    keep: Callable[[int], bool] | None,
) -> None:
    """
    The new files must be complete and must hold every bar they should; then they are forced to
    disk. Raises `RewriteError` otherwise (the caller puts the old data back).
    """
    from nautilus_trader.model import NautilusDataType

    sdir = series_dir(root, bar_type)
    files = _parquet_files(sdir)
    old_ids = {(e["dev"], e["ino"]) for e in manifest["old_files"]}
    fresh = [f for f in files if (f.stat().st_dev, f.stat().st_ino) not in old_ids]
    for f in fresh:
        problem = probe_parquet(f)
        if problem:
            raise RewriteError(f"the new file {f.name} is not complete: {problem}")
    for e in manifest["old_files"]:  # the recovery links must still hold the old bytes
        st = (final / "old" / "data" / "bars" / bar_type / e["name"]).stat()
        if st.st_size != e["size"] or st.st_mtime_ns != e["mtime_ns"]:
            raise RewriteError(f"the old file {e['name']} was changed in place")
    if not _disjoint(files):
        raise RewriteError("the files of the rewritten series overlap")
    rows = [parquet_rows(f) for f in files]
    exact = (
        old_total is not None
        and expected_delta is not None
        and None not in rows
        and sum(r or 0 for r in rows) == old_total + expected_delta
    )
    if not exact:
        # slow path: every bar that must survive has to be readable in the new files
        required: set[int] = set()
        for sub in ("old", "new"):
            if _parquet_files(series_dir(final / sub, bar_type)):
                required.update(int(b.ts_event) for b in _query_series(final / sub, bar_type))
        if keep is not None:
            required = {ts for ts in required if keep(ts)}
        found = catalog.query(NautilusDataType.Bar, identifiers=[bar_type])
        have = {int(b.ts_event) for b in found}
        if len(have) != len(found):
            raise RewriteError("the rewritten series holds the same bar twice")
        missing = required - have
        if missing:
            raise RewriteError(f"{len(missing)} bar(s) are missing from the rewritten series")
    for f in fresh:
        _sync_file(f)
    _sync_dir(sdir)  # (the series folder itself existed before the rewrite)
    _at("rewrite_synced")


def run_protected(
    catalog_path: Path | str,
    catalog: Any,
    bar_type: str,
    op: str,
    action: Callable[[], None],
    *,
    expected_delta: int | None = None,
    new_bars: list[Any] | None = None,
    keep: Callable[[int], bool] | None = None,
    touched: list[Path] | None = None,
    extra: dict[str, Any] | None = None,
    margin: int | None = None,
) -> None:
    """
    Run `action` (an engine call that replaces files of one series) so that a death at any
    instant loses nothing. The caller holds `write_lock`.

    expected_delta: how many rows the series gains (negative: loses) through `action`.
    new_bars: bars `action` adds (they go into the recovery copy too).
    keep: for an action that deletes on purpose, which old bars must remain.
    touched: the files `action` replaces (all of the series when not said): there must be room for them.
    extra: more entries of the manifest.
    margin: see `require_space`.
    """
    root = Path(catalog_path)
    old_files = _parquet_files(series_dir(root, bar_type))
    if not old_files:  # nothing exists that could be lost
        action()
        _sync_new_files(root, bar_type, set())
        return
    require_space(root, old_files if touched is None else touched, margin)
    counts = [parquet_rows(f) for f in old_files]
    old_total = None if None in counts else sum(c or 0 for c in counts)
    final, manifest = _begin_rewrite(root, bar_type, op, old_files, new_bars, extra)
    try:
        action()
        _at("engine_done")
        _verify_rewrite(catalog, root, bar_type, final, manifest, old_total, expected_delta, keep)
    except Exception as exc:
        LOG.error("rewrite of %s failed (%s); putting the old data back", bar_type, exc)
        try:
            _apply_rewrite(root, catalog, final)
        except Exception as again:
            LOG.exception("could not put %s back; the recovery copy %s is kept", bar_type, final)
            _note_apply_failure(root, final, again)
            if is_disk_full(exc) or is_disk_full(again):
                raise DiskFull(NEEDS_SPACE_TO_REPAIR) from exc
        raise
    _finish_rewrite(final)


def _sync_new_files(root: Path, bar_type: str, before: set[str]) -> None:
    """
    After a plain write: check and force to disk every file that was not there before.
    """
    sdir = series_dir(root, bar_type)
    for f in _parquet_files(sdir):
        if f.name in before:
            continue
        problem = probe_parquet(f)
        if problem:
            quarantine_file(root, f, problem, bar_type)
            raise RewriteError(f"the engine wrote an unusable file ({problem})")
        _sync_file(f)
    if sdir.is_dir():
        _sync_dir(sdir)
        if not before:  # the series folder is new: its own name has to be durable too
            _sync_dir(sdir.parent)


def write_new_bars(catalog_path: Path | str, catalog: Any, bar_type: str, bars: list[Any]) -> None:
    """
    Append bars that do not overlap any existing file (a new file) and force the new file to disk.
    """
    root = Path(catalog_path)
    before = {f.name for f in _parquet_files(series_dir(root, bar_type))}
    catalog.write_bars(bars)
    _at("appended")
    _sync_new_files(root, bar_type, before)


def _joinable_runs(files: list[Path], max_rows: int) -> list[list[tuple[int, int]]]:
    """
    Neighbouring files that together hold at most `max_rows` bars, as the runs of their time spans (only
    runs of two or more: there is nothing to join in a single file).
    """
    sizes = [(_name_span(f.name), parquet_rows(f)) for f in files]
    runs: list[list[tuple[int, int]]] = [[]]
    held = 0
    for span, rows in sorted(sizes, key=lambda s: s[0] or (0, 0)):
        rows = rows or max_rows  # a file that cannot be counted stays as it is
        if span is None or held + rows > max_rows:
            runs.append([])
            held = 0
        if span is not None:
            runs[-1].append(span)
            held += rows
    return [run for run in runs if len(run) > 1]


def joinable_files(catalog_path: Path | str, bar_type: str, max_rows: int) -> int:
    """
    How many files of the series a consolidation would join.
    """
    files = _parquet_files(series_dir(catalog_path, bar_type))
    return sum(len(run) for run in _joinable_runs(files, max_rows))


def consolidate_small(catalog_path: Path | str, catalog: Any, bar_type: str, max_rows: int) -> None:
    """
    Consolidate without ever reading more than about `max_rows` bars at once: a series of up to that
    many as a whole, a longer one run by run of neighbouring small files.
    """
    files = _parquet_files(series_dir(catalog_path, bar_type))
    if sum(parquet_rows(f) or max_rows for f in files) <= max_rows:
        consolidate_series(catalog_path, catalog, bar_type)
        return
    for run in _joinable_runs(files, max_rows):
        consolidate_series(catalog_path, catalog, bar_type, run[0][0], run[-1][1])


def consolidate_series(
    catalog_path: Path | str,
    catalog: Any,
    bar_type: str,
    start: int | None = None,
    end: int | None = None,
) -> None:
    """
    `catalog.consolidate_data` for one bar type, with a recovery copy and sync (see `run_protected`).
    """
    from nautilus_trader.model import NautilusDataType

    run_protected(
        catalog_path,
        catalog,
        bar_type,
        "consolidate",
        lambda: (
            catalog.consolidate_data(NautilusDataType.Bar, bar_type)
            if start is None
            else catalog.consolidate_data(NautilusDataType.Bar, bar_type, start, end)
        ),
        expected_delta=0,
        touched=_files_touching(
            series_dir(catalog_path, bar_type),
            0 if start is None else start,
            2**63 - 1 if end is None else end,
        ),
    )


def trim_series(
    catalog_path: Path | str,
    catalog: Any,
    bar_type: str,
    start: int,
    end: int,
    removed_rows: int,
) -> None:
    """
    Delete the bars of one series between `start` and `end` (both included, ns) on purpose. The
    engine splits a file that straddles the range; the recovery copy holds the bars that stay.
    """
    from nautilus_trader.model import NautilusDataType

    run_protected(
        catalog_path,
        catalog,
        bar_type,
        "retention",
        lambda: catalog.delete_data_range(NautilusDataType.Bar, bar_type, start, end),
        expected_delta=-removed_rows,
        keep=lambda ts: ts < start or ts > end,
        touched=[
            f
            for f in _files_touching(series_dir(catalog_path, bar_type), start, end)
            if (span := _name_span(f.name)) is None or span[0] < start or span[1] > end
        ],
        margin=0,  # this is how space is got back: it must work when little is left
    )


def _apply_rewrite(root: Path, catalog: Any, folder: Path) -> int:
    """
    Finish or undo an interrupted rewrite from its recovery folder, whatever state the series was
    left in. The series ends with the union of the recovery copy (old files and the bars that were
    being added) and everything readable that is in the series now. Returns the bars that had to be
    put back. The folder is kept until the series is complete and on disk, so a death during the
    repair is repaired by the next repair. Raises when the copy itself is damaged.

    The union is first written into a scratch catalog inside the folder (the series is untouched
    meanwhile); then the live files are moved into the folder and the scratch file is renamed into
    the series, so the series is empty for the length of a few renames only. A death at any
    point leaves every bar in the live files, in `held/` or in the recovery copy.
    """
    manifest = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    bar_type = manifest["bar_type"]
    sdir = series_dir(root, bar_type)
    for f in _parquet_files(series_dir(folder / "old", bar_type)):
        problem = probe_parquet(f)
        if problem:
            raise RewriteError(f"the recovery copy {f} is itself damaged ({problem})")
    if manifest.get("op") == "split" and _undo_split(root, folder, manifest):
        _finish_rewrite(folder)
        _journal_add(root, kind="recovery", series=bar_type, op="split", bars_restored=0)
        LOG.warning("put the old file of %s back after an interrupted split", bar_type)
        return 0
    shutil.rmtree(folder / "union", ignore_errors=True)  # derived data of an earlier try
    check_series(root, bar_type, force=True)
    union: dict[int, Any] = {}
    for sub in ("old", "new", "held"):
        for bar in _query_series(folder / sub, bar_type):
            union.setdefault(int(bar.ts_event), bar)
    live = _query_series(root, bar_type)
    live_ts = {int(b.ts_event) for b in live}
    for bar in live:
        union.setdefault(int(bar.ts_event), bar)
    restored = 0
    live_files = _parquet_files(sdir)
    if live_ts != set(union) or not _disjoint(live_files):
        scratch = folder / "union"
        rows = [union[k] for k in sorted(union)]
        if rows:
            open_catalog(scratch).write_bars(rows)
            _sync_tree(scratch)
        staged = _parquet_files(series_dir(scratch, bar_type))
        for f in staged:
            problem = probe_parquet(f)
            if problem:
                raise RewriteError(f"the repaired file {f.name} is not complete: {problem}")
        _at("repair_written")
        held = folder / "held" / "data" / "bars" / bar_type
        held.mkdir(parents=True, exist_ok=True)
        for f in live_files:
            target = held / f.name
            n = 0
            while target.exists():
                n += 1
                target = held / f"{f.name}.{n}"
            os.rename(f, target)
        _sync_dir(held)
        if sdir.is_dir():
            _sync_dir(sdir)
        _at("repair_held")
        sdir.mkdir(parents=True, exist_ok=True)
        for f in staged:
            os.rename(f, sdir / f.name)
        _at("repair_swapped")
        for f in _parquet_files(sdir):
            _sync_file(f)
        _sync_dir(sdir)
        _sync_dir(sdir.parent)
        _at("repair_synced")
        restored = len(union) - len(live_ts)
    _finish_rewrite(folder)
    _journal_add(
        root,
        kind="recovery",
        series=bar_type,
        op=manifest.get("op"),
        bars_restored=restored,
    )
    LOG.warning(
        "recovered %s after an interrupted %s: %d bar(s) put back",
        bar_type,
        manifest["op"],
        restored,
    )
    return restored


def _undo_split(root: Path, folder: Path, manifest: dict[str, Any]) -> bool:
    """
    Take the parts of an interrupted split out of the series and link the old file back: no candle is
    read, so this takes no memory and no room. False when other files have appeared in the old file's
    time meanwhile (then the general repair joins everything).
    """
    bar_type = manifest["bar_type"]
    sdir = series_dir(root, bar_type)
    old = {e["name"]: e for e in manifest["old_files"]}
    parts = set(manifest.get("parts") or ())
    spans = [_name_span(name) for name in old if not (sdir / name).exists()]
    for f in _parquet_files(sdir):
        if f.name in old or f.name in parts:
            continue
        span = _name_span(f.name)
        if span is None or any(s and span[1] >= s[0] and span[0] <= s[1] for s in spans):
            return False
    for f in _parquet_files(sdir):
        if f.name in parts and f.name not in old:
            f.unlink()
    sdir.mkdir(parents=True, exist_ok=True)
    for name in old:
        if not (sdir / name).exists():
            copy = folder / "old" / "data" / "bars" / bar_type / name
            try:
                os.link(copy, sdir / name)
            except OSError:
                shutil.copyfile(copy, sdir / name)
                _sync_file(sdir / name)
    _sync_dir(sdir)
    return True


def recovery_pending(catalog_path: Path | str, bar_type: str) -> bool:
    """
    True when a `rewrite-*` recovery copy of this series is still there (it could not be applied).
    """
    return bar_type in _open_recoveries(Path(catalog_path)).values()


def _note_apply_failure(root: Path, folder: Path, exc: BaseException) -> None:
    """
    Log a recovery folder that could not be applied; the first time in this process also write it to
    the repair log (the owner is told), and remember the time so a flush does not retry it at once.
    """
    first = str(folder) not in _APPLY_FAILED
    _APPLY_FAILED[str(folder)] = time.time()
    if first:
        series = _open_recoveries(root).get(folder.name)
        _journal_add(
            root,
            kind="recovery_failed",
            series=series,
            folder=folder.name,
            reason=f"{type(exc).__name__}: {exc}"[:200],
        )


def restore_recoveries(
    catalog_path: Path | str,
    catalog: Any,
    bar_type: str | None = None,
    *,
    force: bool = False,
) -> int:
    """
    Self-repair of the catalog. The caller must hold `write_lock`.

    1. Parquet files that are empty or have no footer are moved to `.broken` (the series `bar_type`,
       or every series when it is None). `force` also lets the engine read every file of the series.
    2. Recovery folders left by an interrupted rewrite are applied: `rewrite-*` (see
       `run_protected`; with `bar_type` only the folders of that series), `merge-*` (written by
       earlier versions), `.building-*`, `.removing-*` and `.probe-*` (scratch folders that only
       hold links and are removed). A folder that cannot be applied is kept and reported
       (`recovery_failed` in the log; `recovery_pending` tells it).

    Returns the number of bars put back.
    """
    from nautilus_trader.model import NautilusDataType

    root = Path(catalog_path)
    if bar_type is None:
        check_all(root, force=force)
    else:
        check_series(root, bar_type, force=force)
    base = root / RECOVERY_DIRNAME
    if not base.is_dir():
        return 0
    restored = 0
    for sub in sorted(base.iterdir()):
        name = sub.name
        if name.startswith((".building-", ".removing-", ".probe-")):
            shutil.rmtree(sub, ignore_errors=True)  # links and scratch data only
        elif name.startswith(".ready-"):
            # parts prepared under the shared lock; the repair of one series leaves them (`write_symbol`
            # is about to use them)
            if bar_type is None:
                shutil.rmtree(sub, ignore_errors=True)
        elif name.startswith("rewrite-"):
            if bar_type is not None:
                # a flush of one series looks at its own recovery copy only, and does not retry a
                # copy that failed a short while ago (every try reads the whole series)
                if _open_recoveries(root).get(name) != bar_type:
                    continue
                if time.time() - _APPLY_FAILED.get(str(sub), 0.0) < APPLY_RETRY_SECS:
                    continue
            try:
                restored += _apply_rewrite(root, catalog, sub)
                _APPLY_FAILED.pop(str(sub), None)
            except Exception as exc:
                LOG.exception("could not apply %s (kept for the next try)", sub)
                _note_apply_failure(root, sub, exc)
        elif name.startswith("merge-"):
            try:
                for f in sorted(sub.rglob("*.parquet")):
                    problem = probe_parquet(f)
                    if problem:
                        parts = f.relative_to(sub).parts
                        series = parts[2] if parts[:2] == ("data", "bars") else None
                        quarantine_file(root, f, problem, series)
                recovery = open_catalog(sub)
                for identifier in recovery.list_instruments(NautilusDataType.Bar):
                    bars = recovery.query(NautilusDataType.Bar, identifiers=[identifier])
                    restored += merge_bars(root, catalog, identifier, bars)
                shutil.rmtree(sub, ignore_errors=True)
                LOG.warning("restored an interrupted merge from %s", sub.name)
            except Exception:
                LOG.exception("could not restore %s (kept for manual recovery)", sub)
    with contextlib.suppress(OSError):
        base.rmdir()
    return restored


def self_repair(catalog_path: Path | str, lock_timeout: float = 30.0) -> int:
    """
    Start-up repair of the whole catalog under the write lock (recorder start, API start).
    """
    root = Path(catalog_path)
    if not root.is_dir():
        return 0
    with write_lock(root, timeout=lock_timeout):
        return restore_recoveries(root, open_catalog(root))


def repair_series(catalog_path: Path | str, bar_type: str, lock_timeout: float = 30.0) -> int:
    """
    Repair one series after a flush of it failed: recoveries, quarantine, and a look at every file
    by the engine itself.
    """
    root = Path(catalog_path)
    with write_lock(root, timeout=lock_timeout):
        return restore_recoveries(root, open_catalog(root), bar_type, force=True)


def ensure_instrument(
    catalog: Any, instrument: Any, catalog_path: Path | str | None = None
) -> bool:
    """
    Write `instrument` unless the catalog already holds an identical definition.

    Returns True when a new definition was written. With `catalog_path` the new file is checked and
    forced to disk.
    """
    ignore = ("ts_event", "ts_init")
    wanted = {k: v for k, v in instrument.to_dict().items() if k not in ignore}
    for old in catalog.instruments(instrument_ids=[str(instrument.id)]):
        if {k: v for k, v in old.to_dict().items() if k not in ignore} == wanted:
            return False
    if catalog_path is None:
        catalog.write_instruments([instrument])
        return True
    root = Path(catalog_path)
    pattern = f"data/*/{instrument.id}/*.parquet"
    before = set(root.glob(pattern))
    catalog.write_instruments([instrument])
    for f in sorted(set(root.glob(pattern)) - before):
        problem = probe_parquet(f)
        if problem:
            quarantine_file(root, f, problem)
            raise RewriteError(f"the engine wrote an unusable instrument file ({problem})")
        _sync_file(f)
        _sync_dir(f.parent)
        _sync_dir(f.parent.parent)
    return True


def _checksum(digest: Any, bars: list[Any], after: int) -> int:
    """
    Add every column of the bars to the digest; they must go on in time after `after`. Returns the last time.
    """
    for b in bars:
        ts = int(b.ts_init)
        if ts <= after:
            raise RewriteError("the candles are not in order")
        after = ts
        # (a bar's own text holds its series, the five values as stored and ts_event)
        digest.update(f"{b}{ts};".encode())
    return after


def _file_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _discard_parts(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    with contextlib.suppress(OSError):
        folder.parent.rmdir()


def _write_parts(
    catalog_path: Path | str, catalog: Any, bar_type: str, path: Path, prefix: str
) -> tuple[Path, tuple[int, int, int], list[Path]] | None:
    """
    Write the parts of one big file into `.recovery/<prefix><id>`, check them against it and force them
    to disk; the file itself is only read. Returns (folder, what the file was, parts); None when its name
    or footer cannot be read. A failure leaves no folder.
    """
    from nautilus_trader.model import NautilusDataType

    root = Path(catalog_path)
    span = _name_span(path.name)
    rows = parquet_rows(path)
    key = _file_key(path)
    if span is None or rows is None or key is None:
        return None
    require_space(root, [path])
    step = interval_seconds(parse_bar_type(bar_type)["interval"]) * NS_PER_SEC
    building = root / RECOVERY_DIRNAME / f"{prefix}{uuid.uuid4().hex[:8]}"
    building.mkdir(parents=True)
    try:
        # (`.recovery` may be new: the rewrite that follows counts on it being on disk)
        _sync_dir(root)
        old_sum, new_sum = hashlib.sha256(), hashlib.sha256()
        out = open_catalog(building)
        count, last = 0, -1
        for begin in range(span[0], span[1] + 1, SPLIT_PART * step):
            bars = catalog.query(
                NautilusDataType.Bar,
                identifiers=[bar_type],
                start=begin,
                end=min(begin + SPLIT_PART * step - 1, span[1]),
            )
            if not bars:
                continue
            last = _checksum(old_sum, bars, last)
            count += len(bars)
            out.write_bars(bars)
            del bars
            _at("split_part_written")
        parts = _parquet_files(series_dir(building, bar_type))
        parts.sort(key=lambda f: _name_span(f.name) or (0, 0))
        spans = [_name_span(f.name) for f in parts]
        first_last = (count, last)
        count, last = 0, -1
        for part in parts:
            problem = probe_parquet(part)
            if problem:
                raise RewriteError(f"the part {part.name} is not complete: {problem}")
            a, b = _name_span(part.name) or (0, 0)
            bars = out.query(NautilusDataType.Bar, identifiers=[bar_type], start=a, end=b)
            last = _checksum(new_sum, bars, last)
            count += len(bars)
            del bars
        if (
            first_last != (rows, span[1])
            or (count, last) != first_last
            or not parts
            or not _disjoint(parts)
            or (spans[0] or (0, 0))[0] != span[0]
            or old_sum.digest() != new_sum.digest()
        ):
            raise RewriteError(f"the parts of {path.name} do not hold the same candles")
        _at("split_checked")
        _sync_tree(building)
        _at("split_synced")
    except BaseException:
        _discard_parts(building)
        raise
    return building, key, parts


def _swap_parts(
    catalog_path: Path | str, catalog: Any, bar_type: str, path: Path, parts: list[Path]
) -> None:
    root = Path(catalog_path)
    sdir = series_dir(root, bar_type)

    def swap() -> None:
        path.unlink()
        _at("split_old_removed")
        for part in parts:
            os.rename(part, sdir / part.name)
            _at("split_part_moved")

    run_protected(
        root,
        catalog,
        bar_type,
        "split",
        swap,
        expected_delta=0,
        touched=[],
        extra={"parts": [f.name for f in parts]},
    )


def split_file(
    catalog_path: Path | str,
    catalog: Any,
    bar_type: str,
    path: Path,
    ready: tuple[Path, tuple[int, int, int], list[Path]] | None = None,
) -> None:
    """
    Replace one big file by parts of `SPLIT_PART` candle steps, with the same candles. The old file is not
    touched until every part is written, checked against it and forced to disk. `ready`: parts that
    `prepare_splits` wrote; they are used when the file is still the one they were made from and all of
    them are there, and thrown away otherwise. The caller holds `write_lock`.
    """
    if ready is not None:
        folder, key, parts = ready
        if _file_key(path) != key or not all(p.is_file() for p in parts):
            _discard_parts(folder)
            ready = None
    if ready is None:
        ready = _write_parts(catalog_path, catalog, bar_type, path, ".building-split-")
        if ready is None:
            return
    folder, _, parts = ready
    try:
        _swap_parts(catalog_path, catalog, bar_type, path, parts)
    finally:
        _discard_parts(folder)


def _big_to_fill(
    catalog_path: Path | str, catalog: Any, bar_type: str, bars: list[Any]
) -> list[Path] | None:
    """
    The files to split before `bars` (in time order) are merged; None when a big file is touched but every
    one of them is stored already (nothing to do at all).
    """
    from nautilus_trader.model import NautilusDataType

    first, last = int(bars[0].ts_init), int(bars[-1].ts_init)
    sdir = series_dir(catalog_path, bar_type)
    big = [f for f in _files_touching(sdir, first, last) if (parquet_rows(f) or 0) > 2 * SPLIT_PART]
    if big:
        # split only when a candle is really going to be filled in
        stored = catalog.query(NautilusDataType.Bar, identifiers=[bar_type], start=first, end=last)
        have = {int(b.ts_event) for b in stored}
        del stored
        if all(int(b.ts_event) in have for b in bars):
            return None
    return big


def prepare_splits(
    catalog_path: Path | str,
    bar_type: str,
    bars: list[Any],
    ready: dict[str, tuple[Path, tuple[int, int, int], list[Path]]],
) -> None:
    """
    Before `write_lock` is taken for a merge of `bars`: write the parts of the big files under a SHARED
    lock, so readers go on during the long work. Fills `ready` (file name -> parts) for `merge_bars`.
    Skipped while a recovery of the series is pending. Anything but a full disk only leaves `ready` short:
    the merge then repairs and splits under the exclusive lock.
    """
    if not bars:
        return
    bars = sorted(bars, key=lambda b: int(b.ts_event))
    with _locked(catalog_path, fcntl.LOCK_SH, 120.0):
        if recovery_pending(catalog_path, bar_type):
            return
        try:
            catalog = open_catalog(catalog_path)
            for f in _big_to_fill(catalog_path, catalog, bar_type, bars) or []:
                if probe_parquet(f):
                    continue
                parts = _write_parts(catalog_path, catalog, bar_type, f, ".ready-split-")
                if parts is not None:
                    ready[f.name] = parts
        except Exception as exc:
            if is_disk_full(exc):
                raise
            LOG.warning("could not prepare the split of %s (%s)", bar_type, exc, exc_info=True)
    _at("split_prepared")


def discard_splits(ready: dict[str, tuple[Path, tuple[int, int, int], list[Path]]]) -> None:
    """
    Remove the prepared parts that were not used.
    """
    while ready:
        _discard_parts(ready.popitem()[1][0])


def merge_bars(
    catalog_path: Path | str,
    catalog: Any,
    bar_type: str,
    bars: list[Any],
    ready: dict[str, tuple[Path, tuple[int, int, int], list[Path]]] | None = None,
) -> int:
    """
    Merge `bars` (all of `bar_type`) into the catalog; returns how many NEW bars were added.

    The caller must hold `write_lock`. Bars that fall into a gap become a new file (forced to disk);
    bars that fall inside an existing interval rewrite that span through `run_protected`. `ready`: see
    `prepare_splits`.
    """
    from nautilus_trader.model import NautilusDataType

    if not bars:
        return 0
    bars = sorted({int(b.ts_event): b for b in bars}.values(), key=lambda b: int(b.ts_event))
    first, last = int(bars[0].ts_init), int(bars[-1].ts_init)
    intervals = catalog.get_intervals(NautilusDataType.Bar, bar_type)
    touching = [iv for iv in intervals if iv[1] >= first and iv[0] <= last]
    if not touching:
        write_new_bars(catalog_path, catalog, bar_type, bars)
        return len(bars)

    sdir = series_dir(catalog_path, bar_type)
    big = _big_to_fill(catalog_path, catalog, bar_type, bars)
    if big is None:
        return 0
    if big:
        for f in big:
            split_file(
                catalog_path, catalog, bar_type, f, ready.pop(f.name, None) if ready else None
            )
        intervals = catalog.get_intervals(NautilusDataType.Bar, bar_type)
        touching = [iv for iv in intervals if iv[1] >= first and iv[0] <= last]
        if not touching:  # the new candles lie between two parts
            write_new_bars(catalog_path, catalog, bar_type, bars)
            return len(bars)

    span_start = min(first, *(iv[0] for iv in touching))
    span_end = max(last, *(iv[1] for iv in touching))
    existing = catalog.query(
        NautilusDataType.Bar,
        identifiers=[bar_type],
        start=span_start,
        end=span_end,
    )
    merged = {int(b.ts_event): b for b in existing}
    fresh = []
    for bar in bars:
        if int(bar.ts_event) not in merged:
            merged[int(bar.ts_event)] = bar
            fresh.append(bar)
    added = len(fresh)
    if added == 0:
        return 0
    rows = [merged[k] for k in sorted(merged)]

    def rewrite() -> None:
        catalog.delete_data_range(NautilusDataType.Bar, bar_type, span_start, span_end)
        _at("span_deleted")
        catalog.write_bars(rows)
        _at("span_written")

    run_protected(
        catalog_path,
        catalog,
        bar_type,
        "merge",
        rewrite,
        expected_delta=added,
        new_bars=fresh,
        touched=_files_touching(sdir, span_start, span_end),
    )
    return added


# Patch D64: the series in the catalog that are not candles of the traded price (`price_type` LAST)
SERIES_LABELS = {"MARK": "Mark price (used by Realistic backtests, not a strategy series)"}


def parse_bar_type(bar_type: str) -> dict[str, str]:
    """
    Split `BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL` into its parts.
    """
    head, _, rest = bar_type.partition(".BYBIT-")
    parts = rest.split("-")
    return {
        "instrument_id": f"{head}.BYBIT",
        "interval": "-".join(parts[:2]) if len(parts) >= 2 else rest,
        "price_type": parts[2] if len(parts) > 2 else "",
        "aggregation_source": parts[3] if len(parts) > 3 else "",
    }


def interval_seconds(interval: str) -> int:
    """
    Length of a bar interval such as `1-MINUTE` or `5-SECOND` in seconds (60 when unknown). The
    compiler registry only knows the strategy intervals; second candles are recognised here.
    """
    known = INTERVAL_SECONDS.get(interval)
    if known:
        return known
    match = re.fullmatch(r"(\d+)-SECOND", interval)
    return int(match[1]) if match and int(match[1]) > 0 else 60


def _parse_utc(text: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def second_window_problem(
    series: dict[str, Any], interval: str, start: str, end: str
) -> str | None:
    """
    Patch 1.1b: why a backtest window cannot be served from a recorded second-candle series (one
    entry of `list_catalog()["bar_types"]`), or None. Second candles exist only for the window the
    recorder kept (retention, at most a few days), so the request must lie inside it, give or take
    one candle.
    """
    cov_start, cov_end = _parse_utc(series.get("start") or ""), _parse_utc(series.get("end") or "")
    req_start, req_end = _parse_utc(start), _parse_utc(end)
    if cov_start is None or cov_end is None or req_start is None or req_end is None:
        return None  # the worker validates the timestamps themselves
    slack = timedelta(seconds=interval_seconds(interval))
    coverage = f"{series['start']} to {series['end']} UTC"
    if req_start < cov_start - slack:
        return (
            f"start is before the recorded {interval} coverage ({coverage}); "
            "second candles are kept for the retention window only"
        )
    if req_end > cov_end + slack:
        return f"end is after the recorded {interval} coverage ({coverage})"
    return None


def _coalesce(
    intervals: tuple[tuple[int, int], ...],
    tolerance_ns: int,
) -> tuple[tuple[int, int], ...]:
    """
    Merge intervals separated by at most one bar (separate files of one contiguous range).
    """
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start - merged[-1][1] <= tolerance_ns:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _iso(ns: int | None) -> str | None:
    if ns is None:
        return None
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ns / NS_PER_SEC, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_catalog(catalog_path: Path | str, *, count_rows: bool = True) -> dict[str, Any]:
    """
    Describe the catalog: instruments, and per bar type its covered range(s) and row count.
    """
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_path)
    if not path.exists():
        return {"instruments": [], "bar_types": []}
    with read_lock(path):
        return _describe(ParquetDataCatalog(str(path)), count_rows=count_rows, base=path)


def _describe(catalog: Any, *, count_rows: bool, base: Path | None = None) -> dict[str, Any]:
    from nautilus_trader.model import NautilusDataType

    instruments = sorted(
        {str(i.id): i for i in catalog.instruments()}.values(),
        key=lambda i: str(i.id),
    )
    bar_types = []
    for identifier in sorted(catalog.list_instruments(NautilusDataType.Bar)):
        intervals = tuple(catalog.get_intervals(NautilusDataType.Bar, identifier))
        rows: int | None = None
        if count_rows:
            signature = _files_signature(catalog, base or Path(), identifier)
            cached = _COUNT_CACHE.get(identifier)
            if cached and cached[0] == signature:
                rows = cached[1]
            else:
                rows = len(catalog.query(NautilusDataType.Bar, identifiers=[identifier]))
                _COUNT_CACHE[identifier] = (signature, rows)
        meta = parse_bar_type(identifier)
        step_ns = interval_seconds(meta["interval"]) * NS_PER_SEC
        intervals = _coalesce(intervals, step_ns)
        bar_types.append(
            {
                "bar_type": identifier,
                **meta,
                # Patch D64: a series that is not a strategy's candles says what it is (the mark price candles
                # of the Realistic backtest; a strategy never reads them as its own series)
                **(
                    {"label": SERIES_LABELS[meta["price_type"]]}
                    if meta["price_type"] in SERIES_LABELS
                    else {}
                ),
                "start": _iso(intervals[0][0]) if intervals else None,
                "end": _iso(intervals[-1][1]) if intervals else None,
                "segments": [{"start": _iso(a), "end": _iso(b)} for a, b in intervals],
                "rows": rows,
            },
        )
    return {
        "instruments": [
            {
                "instrument_id": str(i.id),
                "type": i.type_name,
                "price_precision": i.price_precision,
                "size_precision": i.size_precision,
                "base_currency": str(i.base_currency) if hasattr(i, "base_currency") else None,
                "quote_currency": str(i.quote_currency),
            }
            for i in instruments
        ],
        "bar_types": bar_types,
    }


class SeriesNotFound(LookupError):
    """
    The bar type is not (or no longer) in the catalog.
    """


def delete_series(
    catalog_path: Path | str,
    bar_type: str,
    lock_timeout: float = 10.0,
    precheck: Callable[[], None] | None = None,
) -> dict[str, int]:
    """
    Patch D9: delete ONE bar series (every row of `bar_type`) under the catalog write lock.

    The instrument definition and every other series are kept. Raises `TimeoutError` when the lock
    cannot be had within `lock_timeout` seconds (nothing is deleted) and `SeriesNotFound` when the
    series is not in the catalog. `precheck` runs once the lock is held, before anything is deleted
    (it may raise to refuse). Pending merge recoveries are applied first so that they cannot bring
    deleted bars back later. Returns ``{"rows": <deleted rows>}``.
    """
    from nautilus_trader.model import NautilusDataType

    path = Path(catalog_path)
    if not path.is_dir():
        raise SeriesNotFound(bar_type)
    with write_lock(path, timeout=lock_timeout):
        catalog = open_catalog(path)
        if precheck is not None:
            precheck()
        restore_recoveries(path, catalog, bar_type)
        if recovery_pending(path, bar_type):
            raise RecoveryPending(bar_type)
        if bar_type not in set(catalog.list_instruments(NautilusDataType.Bar)):
            raise SeriesNotFound(bar_type)
        intervals = catalog.get_intervals(NautilusDataType.Bar, bar_type)
        if not intervals:
            raise SeriesNotFound(bar_type)
        rows = len(catalog.query(NautilusDataType.Bar, identifiers=[bar_type]))
        catalog.delete_data_range(
            NautilusDataType.Bar,
            bar_type,
            min(iv[0] for iv in intervals),
            max(iv[1] for iv in intervals),
        )
        sdir = series_dir(path, bar_type)
        if sdir.is_dir():  # the removed names are made durable (an emptied folder stays)
            _sync_dir(sdir)
            _sync_dir(sdir.parent)
        _COUNT_CACHE.pop(bar_type, None)
    return {"rows": rows}
