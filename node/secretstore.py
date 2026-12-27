"""
Encrypted-at-rest key store shared by platform-api (the only writer) and the node (reader).

Used for the Bybit API key pairs of the `testnet` and `mainnet` environments (purpose
`exchange`, volume `platform_secrets`: read-write in platform-api, read-only in the node).

Design
------
* One file per store. Its content is a single Fernet token (AES-128-CBC + HMAC-SHA256, from the
  `cryptography` package) of a small JSON document ``{"v": 1, "rev": n, "entries": {name: {...}}}``.
* The Fernet key of each store is derived with HKDF-SHA256 from the master key
  (`PLATFORM_SECRETS_KEY`, 32 random bytes, urlsafe base64) and a *purpose* string, so a ciphertext
  cannot be swapped between stores. ``PLATFORM_SECRETS_KEY_OLD`` (comma list) is accepted for
  decryption only (key rotation: the writer re-encrypts with the primary key on start).
* Writes are atomic (temp file created with ``O_EXCL|O_NOFOLLOW`` and mode 0600, ``fsync``,
  ``os.replace``, directory ``fsync``) and serialised by an in-process lock plus ``flock``.
* Reads use ``O_NOFOLLOW|O_NONBLOCK``, require a regular file and cap the size.
* Nothing in this module logs, and no exception message ever contains a key or secret.

The public status (`public_status`) exposes only ``last4`` (the last four characters of the API
key, which are never shorter than a third of it) and the save time.

Standard library plus `cryptography`.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

try:  # POSIX only; the host-side unit tests also run on Windows
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

STORE_VERSION = 1
MAX_STORE_BYTES = 1024 * 1024
HKDF_SALT = b"nautilus-platform/secretstore/v1"
PURPOSE_EXCHANGE = "exchange-keys"
EXCHANGE_FILE = "exchange-keys.v1"

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
FIELD_RE = re.compile(r"^[a-z_]{1,24}$")
MAX_VALUE_CHARS = 16384  # generous upper bound for one stored value

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


class StoreError(RuntimeError):
    """
    The store is unusable (corrupt, wrong key, unsafe file). The message never contains secrets.
    """


class MasterKeyError(StoreError):
    """
    `PLATFORM_SECRETS_KEY` is missing or malformed.
    """


# ---- keys ---------------------------------------------------------------------------------------
def generate_master_key() -> str:
    """
    A fresh master key: 32 random bytes, urlsafe base64 (same shape as a Fernet key).
    """
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def _decode_master(text: str) -> bytes:
    candidate = (text or "").strip()
    try:
        raw = base64.urlsafe_b64decode(candidate + "=" * (-len(candidate) % 4))
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) != 32:
        raise MasterKeyError(
            "PLATFORM_SECRETS_KEY must be 32 random bytes in urlsafe base64 (44 characters); "
            'generate one with: python -c "import base64,os; '
            'print(base64.urlsafe_b64encode(os.urandom(32)).decode())"'
        )
    return raw


def derive_key(master: str, purpose: str) -> bytes:
    """
    Fernet key (urlsafe base64) for one store purpose, derived from the master key with HKDF.
    """
    raw = _decode_master(master)
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=HKDF_SALT,
        info=purpose.encode(),
    ).derive(raw)
    return base64.urlsafe_b64encode(derived)


def parse_master_keys(primary: str | None, old: str | None = None) -> list[str]:
    """
    Validate the primary master key and the optional comma list of retired ones.
    """
    keys = [(primary or "").strip()]
    keys.extend(part.strip() for part in (old or "").split(",") if part.strip())
    for key in keys:
        _decode_master(key)
    return keys


def last4(value: str) -> str:
    """
    The only fragment of a key that is ever shown.
    """
    return value[-4:]


def scrub(text: str, *values: str | None) -> str:
    """
    Replace every occurrence of the given secret values (length >= 4) in `text`.
    """
    for value in values:
        if value and len(value) >= 4:
            text = text.replace(value, "[redacted]")
    return text


# ---- file access --------------------------------------------------------------------------------
def _read_regular_file(path: Path, max_bytes: int) -> bytes | None:
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreError(f"cannot open the key store ({exc.strerror or 'error'})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StoreError("the key store path is not a regular file")
        if info.st_size > max_bytes:
            raise StoreError("the key store file is too large")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise StoreError("the key store file is too large")
    return data


def _fsync_dir(directory: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):  # pragma: no cover - Windows
        return
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_private(path: Path, data: bytes) -> None:
    """
    Atomically replace `path` with `data`, readable and writable by the owner only (0600).
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


# ---- the store ----------------------------------------------------------------------------------
class SecretStore:
    """
    An encrypted ``name -> {field: value}`` mapping in one file.

    `writable=False` (the node) never creates, locks or modifies anything.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        master_keys: Sequence[str],
        purpose: str,
        *,
        writable: bool = False,
    ) -> None:
        if not master_keys:
            raise MasterKeyError("PLATFORM_SECRETS_KEY is not set")
        self.path = Path(path)
        self.purpose = purpose
        self.writable = writable
        fernets = [Fernet(derive_key(key, purpose)) for key in master_keys]
        self._primary = fernets[0]
        self._multi = MultiFernet(fernets)
        self._lock = threading.RLock()

    # -- low level
    def _decrypt(self, token: bytes) -> tuple[dict[str, Any], bool]:
        """
        Returns ``(document, needs_rotation)``.
        """
        try:
            plain = self._primary.decrypt(token.strip())
            rotate = False
        except InvalidToken:
            try:
                plain = self._multi.decrypt(token.strip())
            except InvalidToken:
                raise StoreError(
                    "the key store cannot be decrypted (is PLATFORM_SECRETS_KEY the key it was "
                    "written with?)"
                ) from None
            rotate = True
        try:
            doc = json.loads(plain)
        except ValueError:
            raise StoreError("the key store is corrupt") from None
        if (
            not isinstance(doc, dict)
            or doc.get("v") != STORE_VERSION
            or not isinstance(doc.get("entries"), dict)
        ):
            raise StoreError("the key store has an unsupported format")
        return doc, rotate

    def _load(self) -> tuple[dict[str, Any], bool]:
        raw = _read_regular_file(self.path, MAX_STORE_BYTES)
        if raw is None:
            return {"v": STORE_VERSION, "rev": 0, "entries": {}}, False
        return self._decrypt(raw)

    def _save(self, doc: dict[str, Any]) -> None:
        if not self.writable:
            raise StoreError("this key store is read-only")
        doc["rev"] = int(doc.get("rev", 0)) + 1
        payload = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode()
        atomic_write_private(self.path, self._primary.encrypt(payload))

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        with self._lock:
            if fcntl is None or not self.writable:
                yield
                return
            lock_path = self.path.with_name(f".{self.path.name}.lock")
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    # -- reading
    def entries(self) -> dict[str, dict[str, Any]]:
        """
        All decrypted entries. Callers must keep the result in memory only.
        """
        with self._lock:
            doc, _ = self._load()
        return {name: dict(entry) for name, entry in doc["entries"].items()}

    def get(self, name: str) -> dict[str, Any] | None:
        return self.entries().get(name)

    def revision(self) -> int:
        with self._lock:
            doc, _ = self._load()
        return int(doc.get("rev", 0))

    def public_status(self) -> dict[str, dict[str, Any]]:
        """
        ``name -> {"set": True, "last4": ..., "saved_at": ...}`` (no secret material).
        """
        return {
            name: {
                "set": True,
                "last4": str(entry.get("last4", "")),
                "saved_at": entry.get("saved_at"),
            }
            for name, entry in self.entries().items()
        }

    # -- writing
    def put(
        self, name: str, fields: Mapping[str, str], *, now: float | None = None
    ) -> dict[str, Any]:
        """
        Create or replace one entry. ``fields["api_key"]`` is required (its last four characters are
        stored as the display hint). Returns the public status of the entry.
        """
        if not NAME_RE.fullmatch(name):
            raise StoreError("invalid entry name")
        clean: dict[str, Any] = {}
        for key, value in fields.items():
            if not FIELD_RE.fullmatch(key) or not isinstance(value, str):
                raise StoreError("invalid entry field")
            if not value or len(value) > MAX_VALUE_CHARS or any(c.isspace() for c in value):
                raise StoreError(f"invalid value for {key}")
            clean[key] = value
        if "api_key" not in clean:
            raise StoreError("api_key is required")
        clean["last4"] = last4(clean["api_key"])
        clean["saved_at"] = time.time() if now is None else now
        with self._exclusive():
            doc, _ = self._load()
            doc["entries"][name] = clean
            self._save(doc)
        return {"set": True, "last4": clean["last4"], "saved_at": clean["saved_at"]}

    def delete(self, name: str) -> bool:
        with self._exclusive():
            doc, _ = self._load()
            if name not in doc["entries"]:
                return False
            del doc["entries"][name]
            self._save(doc)
        return True

    def rotate_if_needed(self) -> bool:
        """
        Re-encrypt with the primary key if the file was written with a retired one.
        """
        if not self.writable:
            return False
        with self._exclusive():
            raw = _read_regular_file(self.path, MAX_STORE_BYTES)
            if raw is None:
                return False
            doc, rotate = self._decrypt(raw)
            if not rotate:
                return False
            self._save(doc)
            return True


def exchange_pairs_present(
    store: SecretStore,
    environments: Sequence[str] = ("testnet", "mainnet"),
) -> dict[str, bool]:
    """
    ``environment -> bool``: whether the store holds a COMPLETE pair. The decrypted entries are
    dropped immediately, so a caller that needs only ONE environment's keys can keep just those
    (see `load_exchange_credentials(store, (mode,))`) and still report presence of the others.
    """
    entries = store.entries()
    present = {
        name: bool(entries.get(name, {}).get("api_key") and entries.get(name, {}).get("api_secret"))
        for name in environments
    }
    del entries
    return present


def load_exchange_credentials(
    store: SecretStore,
    environments: Sequence[str] = ("testnet", "mainnet"),
) -> dict[str, tuple[str, str]]:
    """
    ``environment -> (api_key, api_secret)`` for the complete pairs of the REQUESTED environments.
    """
    out: dict[str, tuple[str, str]] = {}
    entries = store.entries()
    for name in environments:
        entry = entries.get(name)
        if entry and entry.get("api_key") and entry.get("api_secret"):
            out[name] = (entry["api_key"], entry["api_secret"])
    return out
