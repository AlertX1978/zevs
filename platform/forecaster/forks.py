"""Patch K2: forks of the Kronos predictor, served read-only.

A fork is a trained copy of the model, made outside this version. It lives in a volume of its own as
`/lab/forks/<id>/` with `model.safetensors`, `config.json` and `fork.json`. This module only READS it
(the forecaster mounts the volume read-only) and never writes anything.

A request names a fork by a reference `"<fork id>:<first 16 hex of the weights sha256>"`. The hash prefix
pins the weights: a fork whose weights are another file than the one the caller meant is refused, and so is
every fork that cannot be proved to be what its `fork.json` says. Nothing here ever falls back to the base
model: a refusal is an error with its own machine-readable `code`.

Checks, in this order (each has its own code, see `STATUS`):
  the reference is well formed (the id is checked by pattern before any path is built: no traversal);
  the fork folder and `fork.json` exist and can be read;
  the state is `ready` (or `cancelled` with finished weights);
  `model.safetensors` hashes to `fork.json`'s `weights.sha256` (re-hashed whenever the file changed);
  that hash starts with the requested prefix;
  the tokenizer and base model pins and the Kronos commit are the ones this forecaster serves;
  `config.json` is the architecture of the base model.

A loaded fork is an `Engine` with its own tokenizer and predictor (the tokenizer files are the frozen base
ones). The fast engine computes the numeric fingerprint of the loaded fork the same way as the base
fingerprint (`fastengine.fingerprint`). A small number of forks is kept in memory per process, least
recently used first; the base model is not part of this cache and is never evicted.

Before a fork is loaded, the memory left in the container is checked: without room only the fork is refused
(`fork_no_memory`); the forecasts of the base model go on.
"""

from __future__ import annotations

import collections
import ctypes
import dataclasses
import gc
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Any

from .download_models import KRONOS_COMMIT, PINNED
from .engine import Engine
from .settings import Settings

log = logging.getLogger("forecaster.forks")
# one load at a time in a process: two loads that each pass the memory check can get the forecaster
# killed. (The main process and the batch workers can still load at the same moment.)
_LOAD_LOCK = threading.Lock()

REF_RE = re.compile(r"(fk-[0-9a-f]{8}):([0-9a-f]{16})")  # always used with fullmatch
WEIGHTS_FILE = "model.safetensors"
CONFIG_FILE = "config.json"
META_FILE = "fork.json"
MAX_META_BYTES = 20_000_000
# a fork of this model is about 100 MB; a much larger file is not one and is never read into memory
# a correct fork is always about 99 MB (its config.json must equal the base model's)
MAX_WEIGHTS_BYTES = 150_000_000
MAX_CONFIG_BYTES = 1_000_000
READY_STATES = ("ready", "cancelled")

# the HTTP status of every refusal (the machine-readable code is the key)
STATUS = {
    "model_malformed": 422,
    "forks_unavailable": 503,
    "fork_missing": 404,
    "fork_unreadable": 409,
    "fork_not_ready": 409,
    "fork_weights_corrupt": 409,
    "fork_weights_differ": 409,
    "fork_other_base": 409,
    "fork_other_architecture": 409,
    "fork_fingerprint_mismatch": 409,
    "fork_load_failed": 500,
    "fork_too_large": 409,
    "fork_no_memory": 503,
}


class ForkRefused(Exception):
    """The forecaster will not serve this model. `code` is machine-readable, `message` is plain English."""

    def __init__(self, code: str, message: str, ref: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.ref = ref

    @property
    def status(self) -> int:
        return STATUS.get(self.code, 409)

    def detail(self) -> dict:
        doc = {"code": self.code, "message": self.message}
        if self.ref is not None:
            doc["model"] = self.ref
        return doc


def is_base(model: str | None) -> bool:
    """No model, or the word `base`, means the base model (the only model before Patch K2)."""
    return model is None or model == "base"


def parse_ref(model: str) -> tuple[str, str]:
    """(fork id, hash prefix) of a reference; raises `model_malformed`. Nothing else builds a path."""
    m = REF_RE.fullmatch(model) if isinstance(model, str) else None
    if m is None:
        raise ForkRefused(
            "model_malformed",
            "The model must be 'base' or a Kronos fork like fk-1a2b3c4d:0123456789abcdef "
            "(the fork id, a colon, and the first 16 characters of its weights hash).",
            str(model)[:80],
        )
    return m.group(1), m.group(2)


def merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    """Merge half-open [from, to) ranges (touching ranges become one)."""
    out: list[list[int]] = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def used_ranges_of(meta: dict, ref: str) -> list[list[int]]:
    """Every candle range the fork (and its ancestors, as its record says) trained on or used to
    choose its weights, over every coin and candle size, merged into time ranges (UNIX seconds)."""
    flat: list[list[int]] = []
    for key in ("trained_ranges", "checked_ranges"):
        per_coin = meta.get(key) or {}
        if not isinstance(per_coin, dict):
            raise ForkRefused("fork_unreadable", f"{META_FILE}: {key} is not readable.", ref)
        for per_interval in per_coin.values():
            if not isinstance(per_interval, dict):
                raise ForkRefused("fork_unreadable", f"{META_FILE}: {key} is not readable.", ref)
            for rs in per_interval.values():
                for r in rs if isinstance(rs, list) else [None]:
                    ok = (
                        isinstance(r, list)
                        and len(r) == 2
                        and all(isinstance(v, int) and not isinstance(v, bool) for v in r)
                        and r[0] < r[1]
                    )
                    if not ok:
                        raise ForkRefused(
                            "fork_unreadable",
                            f"{META_FILE}: {key} has a range that cannot be read.",
                            ref,
                        )
                    flat.append([r[0], r[1]])
    return merge_ranges(flat)


def release_memory() -> None:
    """
    Patch D73: give the memory of dropped forks back to the system. Freeing a model does not shrink the process
    by itself: the allocator keeps the freed pages (measured: a dropped fork left every process of the
    forecaster at the same size), so the collection is followed by `malloc_trim`, which returns them. Quietly
    does nothing where the C library has no `malloc_trim`.
    """
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        trim = None
    gc.collect()
    if trim is not None:
        trim(0)


def _number_in(path: str, key: str | None = None) -> int | None:
    """The number in a file of the kernel (the whole file, or the line that begins with `key`), or None."""
    try:
        with open(path, encoding="ascii") as f:
            for line in f:
                words = line.split()
                if key is None or (words and words[0] == key):
                    return int(words[-1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def memory_left_mb() -> float | None:
    """
    How much memory the container can still take: its limit less what it uses (file cache the kernel gives back
    does not count), and never more than the computer has free. None when neither can be read.
    """
    left: list[float] = []
    for limit_file, used_file, stat_file, inactive in (
        ("memory.max", "memory.current", "memory.stat", "inactive_file"),
        (
            "memory/memory.limit_in_bytes",
            "memory/memory.usage_in_bytes",
            "memory/memory.stat",
            "total_inactive_file",
        ),
    ):
        root = "/sys/fs/cgroup/"
        limit, used = _number_in(root + limit_file), _number_in(root + used_file)
        if limit is not None and used is not None and limit < 1 << 50:
            left.append((limit - used + (_number_in(root + stat_file, inactive) or 0)) / 1048576.0)
            break
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    left.append(int(line.split()[1]) / 1024.0)
                    break
    except (OSError, ValueError, IndexError):
        pass
    return min(left) if left else None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_plain(path: Path, kind) -> bool:
    """True when `path` is what `kind` says and not a link or a special file (a missing one is told elsewhere)."""
    try:
        return kind(os.lstat(path).st_mode)
    except FileNotFoundError:
        return True


def _answerable(value: Any) -> Any:
    """A value of the fork's record that can be sent back as JSON, or None."""
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None
    return value


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


@dataclasses.dataclass
class ForkRecord:
    """What the files of a fork say, after every check but the model load."""

    ref: str
    fork_id: str
    name: str
    sha256: str
    bytes: int
    state: str
    finished: Any
    folder: Path
    stamp: tuple
    used_ranges: list[list[int]]


def base_config(settings: Settings) -> dict:
    p = Path(settings.model_dir) / PINNED["model"]["dir"] / CONFIG_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ForkRefused(
            "fork_load_failed",
            f"The base model's {CONFIG_FILE} cannot be read ({type(exc).__name__}).",
        ) from exc


def read_fork(
    settings: Settings,
    ref: str,
    *,
    known_stamp: tuple | None = None,
    known_sha: str | None = None,
    base_cfg: dict | None = None,
) -> ForkRecord:
    """Every check that needs only the files. The weights are re-hashed unless `known_stamp` (the size and
    modification time of the weights and config files at the time `known_sha` was proved) is unchanged."""
    fork_id, prefix = parse_ref(ref)
    forks_root = Path(settings.lab_dir) / "forks"
    if not forks_root.is_dir():
        raise ForkRefused(
            "forks_unavailable",
            "This forecaster cannot see the Kronos forks folder, so it cannot serve a fork.",
            ref,
        )
    folder = forks_root / fork_id  # the id passed REF_RE: no separator, no dot, no traversal
    meta_path = folder / META_FILE
    plain = _is_plain(folder, stat.S_ISDIR) and all(
        _is_plain(folder / name, stat.S_ISREG) for name in (META_FILE, CONFIG_FILE, WEIGHTS_FILE)
    )
    if not plain:
        raise ForkRefused(
            "fork_unreadable",
            f"The Kronos fork {fork_id} holds a link or something that is not a plain file.",
            ref,
        )
    if not folder.is_dir() or not meta_path.is_file():
        raise ForkRefused("fork_missing", f"The Kronos fork {fork_id} does not exist.", ref)
    try:
        if meta_path.stat().st_size > MAX_META_BYTES:
            raise ValueError("too large")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise ValueError("not an object")
    except (OSError, ValueError, RecursionError) as exc:
        raise ForkRefused(
            "fork_unreadable", f"The record of the Kronos fork {fork_id} cannot be read.", ref
        ) from exc
    if meta.get("id") != fork_id:
        raise ForkRefused(
            "fork_unreadable", f"The record of the Kronos fork {fork_id} names another fork.", ref
        )
    state = meta.get("state")
    weights = meta.get("weights")
    finished = isinstance(weights, dict) and isinstance(weights.get("sha256"), str)
    if not (state == "ready" or (state == "cancelled" and finished)) or not finished:
        raise ForkRefused(
            "fork_not_ready",
            f"The Kronos fork {fork_id} is not finished (its state is {state!r}).",
            ref,
        )
    want = weights["sha256"].lower()
    if weights.get("file", WEIGHTS_FILE) != WEIGHTS_FILE or not re.fullmatch(r"[0-9a-f]{64}", want):
        raise ForkRefused(
            "fork_unreadable",
            f"The weights record of the Kronos fork {fork_id} cannot be read.",
            ref,
        )
    if not want.startswith(prefix):
        raise ForkRefused(
            "fork_weights_differ",
            f"The Kronos fork {fork_id} no longer has the weights this strategy was made with.",
            ref,
        )
    wpath, cpath = folder / WEIGHTS_FILE, folder / CONFIG_FILE
    stamp = (_stamp(wpath), _stamp(cpath))
    if stamp[0] is None or stamp[1] is None:
        raise ForkRefused(
            "fork_missing", f"The files of the Kronos fork {fork_id} are not all there.", ref
        )
    if stamp[0][0] > MAX_WEIGHTS_BYTES or stamp[1][0] > MAX_CONFIG_BYTES:
        raise ForkRefused(
            "fork_too_large",
            f"The files of the Kronos fork {fork_id} are far too large to be a fork of this model.",
            ref,
        )
    if not (known_stamp == stamp and known_sha == want):
        try:
            found = sha256_file(wpath)
        except OSError as exc:
            raise ForkRefused(
                "fork_unreadable",
                f"The weights file of the Kronos fork {fork_id} cannot be read.",
                ref,
            ) from exc
        if found != want:
            raise ForkRefused(
                "fork_weights_corrupt",
                f"The weights file of the Kronos fork {fork_id} does not match its record.",
                ref,
            )
    # the pins: the same tokenizer, the same base model, the same Kronos code as this forecaster serves
    tok, base = meta.get("tokenizer"), meta.get("base_model")
    pins_ok = (
        isinstance(tok, dict)
        and isinstance(base, dict)
        and tok.get("repo") == PINNED["tokenizer"]["repo"]
        and tok.get("revision") == PINNED["tokenizer"]["revision"]
        and base.get("repo") == PINNED["model"]["repo"]
        and base.get("revision") == PINNED["model"]["revision"]
        and meta.get("kronos_commit") == KRONOS_COMMIT
    )
    if not pins_ok:
        raise ForkRefused(
            "fork_other_base",
            f"The Kronos fork {fork_id} was made on another tokenizer, base model or Kronos code "
            "than this forecaster serves.",
            ref,
        )
    try:
        cfg = json.loads(cpath.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ForkRefused(
            "fork_unreadable",
            f"The {CONFIG_FILE} of the Kronos fork {fork_id} cannot be read.",
            ref,
        ) from exc
    if cfg != (base_cfg if base_cfg is not None else base_config(settings)):
        raise ForkRefused(
            "fork_other_architecture",
            f"The Kronos fork {fork_id} does not have the architecture of the base model.",
            ref,
        )
    return ForkRecord(
        ref=ref,
        fork_id=fork_id,
        name=str(meta.get("name") or fork_id).encode("utf-8", "replace").decode("utf-8"),
        sha256=want,
        bytes=stamp[0][0],
        state=str(state),
        finished=_answerable(meta.get("finished")),
        folder=folder,
        stamp=stamp,
        used_ranges=used_ranges_of(meta, ref),
    )


class ForkEngine(Engine):
    """An `Engine` whose predictor is a fork. The tokenizer is its own copy of the frozen base tokenizer."""

    record: ForkRecord

    @property
    def model_label(self) -> str:
        m = self.manifest["model"]
        return f"{m['repo']}+{self.record.fork_id}@{self.record.sha256[:12]}"

    def identity(self) -> dict:
        return {"id": self.record.fork_id, "weights_sha256": self.record.sha256}


def build_engine(settings: Settings, rec: ForkRecord) -> ForkEngine:
    """Load the fork's predictor (and a private copy of the tokenizer) and, on the fast engine, compute its
    fingerprint. Runs in the calling thread; it takes seconds, so callers keep it off the event loop."""
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from model.kronos import Kronos, KronosTokenizer  # vendored

    root = Path(settings.model_dir)
    try:
        tok = KronosTokenizer.from_pretrained(str(root / PINNED["tokenizer"]["dir"]))
        mdl = Kronos.from_pretrained(str(rec.folder), strict=True)
    except Exception as exc:
        raise ForkRefused(
            "fork_load_failed",
            f"The Kronos fork {rec.fork_id} could not be loaded ({type(exc).__name__}).",
            rec.ref,
        ) from exc
    tok.eval()
    mdl.eval()
    for p in list(tok.parameters()) + list(mdl.parameters()):
        p.requires_grad_(False)
    try:
        manifest = json.loads((root / "manifest.json").read_text())
    except (OSError, ValueError):
        manifest = {
            "model": {"repo": PINNED["model"]["repo"], "revision": PINNED["model"]["revision"]}
        }
    eng = ForkEngine(settings, tok, mdl, manifest)
    eng.record = rec
    if settings.engine == "fast":
        from .fastengine import FastDecoder, fingerprint

        eng.fast = FastDecoder(tok, mdl, settings.max_context)
        eng.fingerprint = fingerprint(eng.fast)
    return eng


class ForkRegistry:
    """The forks one process has loaded (LRU, bounded) and the checks before every use.

    `build` is the function that turns a checked record into an engine (tests inject a fake)."""

    def __init__(self, settings: Settings, build=None, limit: int | None = None) -> None:
        self.settings = settings
        self._build = build or (lambda rec: build_engine(settings, rec))
        self.limit = max(1, limit if limit is not None else settings.forks_in_memory)
        self._engines: collections.OrderedDict[str, ForkEngine] = collections.OrderedDict()
        self._lock = threading.Lock()
        self._ref_locks: dict[str, threading.Lock] = {}
        self._mismatch: dict[tuple[str, str], tuple[str | None, ForkRefused]] = {}
        self._base_cfg: dict | None = None
        self.loads = 0
        self.last_load_s = 0.0

    def loaded(self) -> list[str]:
        with self._lock:
            return list(self._engines)

    def set_limit(self, count: int) -> list[str]:
        """
        Patch D73: change how many forks are kept in memory, now. A smaller number evicts the least recently
        used forks at once (they are freed when the last forecast that uses one has finished); a larger number
        keeps every loaded fork. Returns the references that were evicted, oldest first. A fork that is being
        loaded at this moment is trimmed when it arrives (see `get`).
        """
        count = max(1, int(count))
        with self._lock:
            self.limit = count
            dropped = [
                self._engines.popitem(last=False) for _ in range(max(0, len(self._engines) - count))
            ]
        evicted = [ref for ref, _ in dropped]
        if evicted:
            # an engine is a ring of objects (decoder, tokenizer, predictor): without a collection its memory
            # stays until the next one, and an idle process may not run one for hours
            dropped.clear()
            release_memory()
            log.info("fork cache resized to %d: dropped %s", count, ", ".join(evicted))
        return evicted

    def _ref_lock(self, ref: str) -> threading.Lock:
        with self._lock:
            return self._ref_locks.setdefault(ref, threading.Lock())

    def _cfg(self) -> dict:
        if self._base_cfg is None:
            self._base_cfg = base_config(self.settings)
        return self._base_cfg

    def _require_memory(self, rec: ForkRecord) -> None:
        """Refuses the fork (and nothing else) when the container has no room to load it."""
        left = memory_left_mb()
        if left is not None and left < self.settings.fork_free_mb:
            release_memory()  # what dropped forks and finished forecasts held goes back first
            left = memory_left_mb()
        if left is not None and left < self.settings.fork_free_mb:
            raise ForkRefused(
                "fork_no_memory",
                f"There is not enough memory to load the model {rec.name}. The strategy gets no forecast "
                "from it. Close other work or give Docker more memory.",
                rec.ref,
            )

    def get(self, ref: str, expected_fingerprint: str | None = None) -> ForkEngine:
        """The engine of this fork, loaded now if it is not in memory. Raises `ForkRefused` (never returns
        another model). `expected_fingerprint` (a batch worker is given the main process's) must equal the
        fingerprint this process computed for the fork, or this process refuses the fork.
        Whatever goes wrong with one fork is a refusal of that fork, never a fault of the service."""
        try:
            return self._get(ref, expected_fingerprint)
        except ForkRefused:
            raise
        except Exception as exc:
            self.drop(ref)
            log.exception("the Kronos fork %s could not be loaded", ref)
            raise ForkRefused(
                "fork_load_failed",
                f"The Kronos fork {ref.partition(':')[0]} could not be loaded ({type(exc).__name__}).",
                ref,
            ) from exc

    def _get(self, ref: str, expected_fingerprint: str | None) -> ForkEngine:
        with self._ref_lock(ref):
            with self._lock:
                held = self._engines.get(ref)
            try:
                rec = read_fork(
                    self.settings,
                    ref,
                    known_stamp=held.record.stamp if held else None,
                    known_sha=held.record.sha256 if held else None,
                    base_cfg=self._cfg(),
                )
            except ForkRefused:
                self.drop(ref)  # a fork that is gone or changed must not stay in memory
                raise
            if held is not None and held.record.sha256 == rec.sha256:
                held.record = rec  # the stamp and the ranges are current
                with self._lock:
                    # Patch D73: a resize (or another fork's load) may have dropped it since `held` was read: it
                    # is in use again, so it goes back in as the most recently used
                    self._engines[ref] = held
                    self._engines.move_to_end(ref)
                    while len(self._engines) > self.limit:
                        self._engines.popitem(last=False)
                self._check_fingerprint(held, expected_fingerprint)
                return held
            if held is not None:
                self.drop(ref)
            with (
                _LOAD_LOCK
            ):  # a fork that is already loaded has returned above and does not wait here
                return self._load(ref, rec, expected_fingerprint)

    def _load(self, ref: str, rec: ForkRecord, expected_fingerprint: str | None) -> ForkEngine:
        bad = self._mismatch.get((ref, rec.sha256))
        if bad is not None and bad[0] == expected_fingerprint:
            raise bad[1]
        with self._lock:  # make room BEFORE loading: a process never holds one fork too many
            while len(self._engines) >= self.limit:
                self._engines.popitem(last=False)  # least recently used goes first
        self._require_memory(rec)
        t0 = time.perf_counter()
        eng = self._build(rec)
        self.last_load_s = time.perf_counter() - t0
        if (_stamp(rec.folder / WEIGHTS_FILE), _stamp(rec.folder / CONFIG_FILE)) != rec.stamp:
            # the files changed between the hash and the load: what was loaded is not what was proved
            raise ForkRefused(
                "fork_weights_corrupt",
                f"The files of the Kronos fork {rec.fork_id} changed while it was loaded.",
                rec.ref,
            )
        self.loads += 1
        log.info(
            "loaded fork %s (%s) in %.1f s%s",
            rec.fork_id,
            rec.sha256[:12],
            self.last_load_s,
            f", fingerprint {str(eng.fingerprint)[:12]}" if eng.fingerprint else "",
        )
        try:
            self._check_fingerprint(eng, expected_fingerprint)
        except ForkRefused as exc:
            # remember it: this process computes other numbers for this fork, and will do so again
            self._mismatch[(ref, rec.sha256)] = (expected_fingerprint, exc)
            raise
        with self._lock:
            self._engines[ref] = eng
            self._engines.move_to_end(ref)
            while (
                len(self._engines) > self.limit
            ):  # the limit may have shrunk while this one loaded
                self._engines.popitem(last=False)
        return eng

    @staticmethod
    def _check_fingerprint(eng: ForkEngine, expected: str | None) -> None:
        if expected is not None and eng.fingerprint is not None and eng.fingerprint != expected:
            raise ForkRefused(
                "fork_fingerprint_mismatch",
                f"A batch worker computes other numbers for the Kronos fork {eng.record.fork_id} than "
                "the main process does, so it refuses this fork.",
                eng.record.ref,
            )

    def drop(self, ref: str) -> None:
        with self._lock:
            self._engines.pop(ref, None)

    def resolve(self, ref: str) -> dict:
        """The identity of a fork, for a caller that wants to know what it would get (loads it if needed)."""
        eng = self.get(ref)
        rec = eng.record
        return {
            "model": ref,
            "fork": {
                "id": rec.fork_id,
                "name": rec.name,
                "weights_sha256": rec.sha256,
                "weights_bytes": rec.bytes,
                "state": rec.state,
                "finished": rec.finished,
            },
            "engine": "fast" if eng.fast is not None else "exact",
            "fingerprint": eng.fingerprint,
            "used_ranges": rec.used_ranges,
        }
