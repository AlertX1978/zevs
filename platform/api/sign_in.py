"""
The person's own password and two-step sign-in (NEW-LOGIN.md and its design review).

One file, `sign-in.v1` in the data volume (only the API mounts it), holds a salted scrypt hash, the TOTP
secret encrypted with the master key, hashes of the recovery codes and `generation`, 16 random bytes that
every session signature covers: a new value signs everybody out.

* The starting password (`PLATFORM_PASSWORD`) counts only as long as no own password was ever saved.
* A missing file means that no password was ever chosen. A file that is damaged, unreadable, too large, a
  link or a folder closes sign-in: it never brings the starting password back.
* `python -m platform_api.sign_in first-link` prints a value that sets the first password, once, for ten
  minutes; `python -m platform_api.sign_in reset <folder>` puts the file aside and writes a new one with no
  password, the starting password off and two-step off. Reset needs no running API.

Standard library, `cryptography` and the shared secret store. Nothing here logs a password, code or key.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import secrets
import stat
import struct
import sys
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from .secretstore import atomic_write_private, derive_key

try:  # POSIX only; the host-side tests also run on Windows
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

FILE = "sign-in.v1"
LOCK_FILE = ".sign-in.lock"
# while this exists, a missing file is the middle of a reset, not "never chosen"
RESET_MARK = "sign-in.v1.reset"
FIRST_LINK_NAME = "zevs-first-link"
FIRST_LINK_SECONDS = 600
PURPOSE = "sign-in"
MAX_BYTES = 64 * 1024
PASSWORD_MIN, PASSWORD_MAX = 10, 256
# one check takes about 150 ms and 32 MB
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_MAXMEM = 256 * 1024 * 1024
ALLOWED_N, ALLOWED_P = (2**14, 2**15, 2**16, 2**17), (1, 2, 3, 4)
TOTP_SECONDS, TOTP_DIGITS = 30, 6
RECOVERY_CODES = 10
DISK_FULL = "Zevs could not write to its disk. Free some space, then try again."

log = logging.getLogger("platform")


class Damaged(Exception):
    """The file cannot be trusted: sign-in is closed until Reset."""


class NotWritten(Damaged):
    """There is no file and none could be written: closed until the disk takes it."""


class LinkUsed(Exception):
    """The one-time value is used, too old, replaced, unknown, or there is an own password already."""


@dataclasses.dataclass(frozen=True)
class Record:
    generation: str
    password: dict[str, Any] | None = None
    start_off: bool = False
    totp: dict[str, Any] | None = None
    recovery: tuple[str, ...] = ()


def new_generation() -> str:
    return base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode()


# ---- passwords ----------------------------------------------------------------------------------
def _bytes(text: str) -> bytes:
    return unicodedata.normalize("NFC", text).encode("utf-8", "surrogatepass")


def password_length_ok(text: str) -> bool:
    return PASSWORD_MIN <= len(unicodedata.normalize("NFC", text)) <= PASSWORD_MAX


def _scrypt(text: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(_bytes(text), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32)


def hash_password(text: str) -> dict[str, Any]:
    salt = os.urandom(16)
    digest = _scrypt(text, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "salt": salt.hex(), "hash": digest.hex()}


def check_password(record: Record, supplied: str, starting: str) -> bool:
    """The own password, or the starting password while no own one was ever saved."""
    if record.password is not None:
        kept = record.password
        found = _scrypt(supplied, bytes.fromhex(kept["salt"]), kept["n"], kept["r"], kept["p"])
        return hmac.compare_digest(found, bytes.fromhex(kept["hash"]))
    if record.start_off or not starting:
        return False
    return hmac.compare_digest(
        hashlib.sha256(supplied.encode("utf-8", "surrogatepass")).digest(),
        hashlib.sha256(starting.encode("utf-8")).digest(),
    )


# ---- two-step sign-in ---------------------------------------------------------------------------
def totp(secret: bytes, step: int, digits: int = TOTP_DIGITS) -> str:
    """RFC 6238 with SHA-1."""
    mac = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    at = mac[-1] & 0x0F
    number = struct.unpack(">I", mac[at : at + 4])[0] & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def matching_step(secret: bytes, code: str, now: float, last: int) -> int | None:
    """The step of this code: now, one before or one after, and later than the last one used."""
    current = int(now // TOTP_SECONDS)
    found = None
    for step in (current - 1, current, current + 1):
        same = hmac.compare_digest(totp(secret, step).encode(), code.encode("utf-8", "replace"))
        if same and step > last and found is None:
            found = step
    return found


def secret_text(secret: bytes) -> str:
    return base64.b32encode(secret).decode().rstrip("=")


def otpauth_uri(secret: bytes) -> str:
    return f"otpauth://totp/Zevs?secret={secret_text(secret)}&issuer=Zevs"


def recovery_codes() -> list[str]:
    codes = []
    for _ in range(RECOVERY_CODES):
        text = base64.b32encode(os.urandom(10)).decode().lower()
        codes.append("-".join(text[i : i + 4] for i in range(0, 16, 4)))
    return codes


def recovery_hash(code: str) -> str:
    plain = "".join(code.lower().split()).replace("-", "")
    return hashlib.sha256(plain.encode("utf-8", "replace")).hexdigest()


# ---- the file -----------------------------------------------------------------------------------
def _is_hex(value: object, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(c in "0123456789abcdef" for c in value)
    )


def _parse(raw: bytes) -> Record:
    try:
        doc = json.loads(raw)
        if not isinstance(doc, dict) or type(doc.get("v")) is not int or doc["v"] != 1:
            raise Damaged("format")
        generation, password, start_off = doc["generation"], doc["password"], doc["start_off"]
        factor, recovery = doc["totp"], doc["recovery"]
        good = isinstance(generation, str) and 16 <= len(generation) <= 64 and generation.isascii()
        good = good and type(start_off) is bool and isinstance(recovery, list)
        good = good and all(_is_hex(item, 64) for item in recovery)
        if password is not None:
            good = good and isinstance(password, dict)
            good = good and all(type(password.get(k)) is int for k in ("n", "r", "p"))
            good = good and password["n"] in ALLOWED_N and password["r"] == SCRYPT_R
            good = good and password["p"] in ALLOWED_P
            good = good and _is_hex(password.get("salt"), 32) and _is_hex(password.get("hash"), 64)
        if factor is not None:
            good = good and isinstance(factor, dict) and isinstance(factor.get("secret"), str)
            good = good and type(factor.get("last_step")) is int
        if not good:
            raise Damaged("fields")
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise Damaged("format") from exc
    return Record(generation, password, start_off, factor, tuple(recovery))


def _dump(record: Record) -> bytes:
    doc = {"v": 1, **dataclasses.asdict(record)}
    return json.dumps(doc, separators=(",", ":"), sort_keys=True).encode()


def _read(path: Path) -> bytes:
    """The bytes of a regular file of at most `MAX_BYTES`; `Damaged` for anything else."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Damaged("not a file")
            data = os.read(fd, MAX_BYTES + 1)
        finally:
            os.close(fd)
    except OSError as exc:
        raise Damaged("unreadable") from exc
    if len(data) > MAX_BYTES:
        raise Damaged("too large")
    return data


@contextlib.contextmanager
def _locked(folder: Path) -> Iterator[None]:
    """One writer at a time, also between the API and Reset in its own container."""
    if fcntl is None:
        yield
        return
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(folder / LOCK_FILE, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def default_link_file() -> Path:
    # the API container's /tmp: a restart ends the value
    return Path(tempfile.gettempdir()) / FIRST_LINK_NAME


class SignIn:
    """What is known about the sign-in file. It is looked at again when its change time differs."""

    def __init__(
        self,
        data_dir: Path,
        master_keys: Sequence[str] = (),
        link_file: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.folder = Path(data_dir)
        self.path = self.folder / FILE
        self.link_file = link_file or default_link_file()
        self.clock = clock
        self._keys = tuple(master_keys)
        self._lock = threading.RLock()
        self._record: Record | None = None
        self._stamp: tuple[int, ...] | None = None
        self.damaged = False
        self.unwritten = False
        # the last step used, also when it could not be saved: (encrypted secret, step)
        self._used: tuple[str, int] = ("", -1)

    # -- reading
    def record(self) -> Record | None:
        """
        The content in force: the last good one. `damaged` says that the file cannot be trusted now.
        None when there never was a good one.
        """
        with self._lock:
            try:
                info = os.lstat(self.path)
            except FileNotFoundError:
                self._missing()
                return self._record
            except OSError:
                # it may pass: the file is read again at the next request
                self.damaged, self._stamp = True, None
                return self._record
            self.unwritten = False
            stamp = (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino, info.st_mode)
            if stamp != self._stamp:
                self._stamp = stamp
                try:
                    if not stat.S_ISREG(info.st_mode):
                        raise Damaged("not a file")
                    self._record = _parse(_read(self.path))
                    self.damaged = False
                except Damaged as exc:
                    self.damaged = True
                    # only bad content is remembered; a failed read is tried again
                    if isinstance(exc.__cause__, OSError):
                        self._stamp = None
                    log.error("the sign-in file cannot be used (%s): use Reset Zevs password", exc)
            return self._record

    def _missing(self) -> None:
        """No password was ever chosen (or a reset stopped half way): a new file, a new generation."""
        self._stamp = None
        self.unwritten = False
        try:
            with _locked(self.folder):
                if not os.path.lexists(self.path):
                    interrupted = os.path.lexists(self.folder / RESET_MARK)
                    # a file deleted while the API runs does not bring the starting password back
                    off = self._record is not None and self._record.start_off
                    record = Record(new_generation(), start_off=interrupted or off)
                    atomic_write_private(self.path, _dump(record))
                    self._record, self.damaged = record, False
        except OSError as exc:
            self.damaged = self.unwritten = True
            log.error("the sign-in file could not be written: %s", exc)

    def healthy(self) -> Record:
        record = self.record()
        if record is None or self.damaged:
            raise (NotWritten if self.unwritten else Damaged)("closed")
        return record

    def generation(self) -> str | None:
        record = self.record()
        return None if record is None else record.generation

    # -- writing
    def change(self, edit: Callable[[Record], Record]) -> Record:
        """Read, change and save under one lock. Raises `Damaged`, or `OSError` when it cannot be saved."""
        with self._lock:
            self.healthy()
            with _locked(self.folder):
                record = edit(_parse(_read(self.path)))
                atomic_write_private(self.path, _dump(record))
                self._record, self._stamp = record, None
            return record

    def set_password(self, text: str) -> Record:
        kept = hash_password(text)
        return self.change(
            lambda r: dataclasses.replace(
                r, password=kept, start_off=True, generation=new_generation()
            )
        )

    def sign_out_everywhere(self) -> Record:
        return self.change(lambda r: dataclasses.replace(r, generation=new_generation()))

    # -- the second step
    def _cipher(self) -> MultiFernet | None:
        if not self._keys:
            return None
        return MultiFernet([Fernet(derive_key(key, PURPOSE)) for key in self._keys])

    def secret_of(self, record: Record) -> bytes | None:
        """None when the master key is not the one the secret was written with."""
        cipher = self._cipher()
        if record.totp is None or cipher is None:
            return None
        try:
            return base64.b64decode(cipher.decrypt(record.totp["secret"].encode()), validate=True)
        except (InvalidToken, ValueError, binascii.Error):
            return None

    def can_encrypt(self) -> bool:
        return bool(self._keys)

    def enable_two_step(self, secret: bytes, step: int) -> list[str]:
        cipher = self._cipher()
        assert cipher is not None
        token = cipher.encrypt(base64.b64encode(secret)).decode()
        codes = recovery_codes()
        self.change(
            lambda r: dataclasses.replace(
                r,
                totp={"secret": token, "last_step": step},
                recovery=tuple(recovery_hash(c) for c in codes),
                generation=new_generation(),
            )
        )
        self._used = (token, step)
        return codes

    def disable_two_step(self) -> None:
        self.change(lambda r: dataclasses.replace(r, totp=None, recovery=()))

    def use_code(self, code: str) -> str | None:
        """
        "app" or "recovery" for a right code, which then counts as used; None for a wrong one. The use is
        saved before the caller lets anybody in.
        """
        with self._lock:
            record = self.healthy()
            if record.totp is None:
                return None
            # phone apps show "123 456"
            plain = "".join(code.split())
            if plain.isascii() and plain.isdigit() and len(plain) == TOTP_DIGITS:
                secret = self.secret_of(record)
                if secret is None:
                    return None
                token = record.totp["secret"]
                last = record.totp["last_step"]
                if self._used[0] == token:
                    last = max(last, self._used[1])
                step = matching_step(secret, plain, self.clock(), last)
                if step is None:
                    return None
                self._used = (token, step)
                try:
                    self.change(
                        lambda r: dataclasses.replace(r, totp={**(r.totp or {}), "last_step": step})
                    )
                except OSError as exc:  # kept in memory: a full disk does not lock the owner out
                    log.warning("the use of a code could not be saved: %s", exc)
                return "app"
            wanted = recovery_hash(plain)
            if wanted not in record.recovery:
                return None
            try:
                self.change(
                    lambda r: dataclasses.replace(
                        r, recovery=tuple(h for h in r.recovery if h != wanted)
                    )
                )
            except OSError as exc:  # a recovery code that cannot be marked as used does not open
                log.warning("the use of a recovery code could not be saved: %s", exc)
                raise  # the answer says that nothing was saved: the code stays good and no try is counted
            return "recovery"

    # -- the first link
    def make_first_link(self) -> str:
        """A new one-time value; an older one stops counting. Refused when there is an own password."""
        if self.healthy().password is not None:
            raise LinkUsed("there is an own password")
        value = secrets.token_urlsafe(32)
        kept = {
            "sha256": hashlib.sha256(value.encode()).hexdigest(),
            "until": self.clock() + FIRST_LINK_SECONDS,
        }
        atomic_write_private(self.link_file, json.dumps(kept).encode())
        return value

    def use_first_link(self, value: str, password: str) -> Record:
        """Saves the first password, if the value is the current one. Once."""
        with self._lock:
            if self.healthy().password is not None:
                raise LinkUsed("there is an own password")
            try:
                kept = json.loads(_read(self.link_file))
                wanted, until = str(kept["sha256"]), float(kept["until"])
            except (Damaged, ValueError, KeyError, TypeError) as exc:
                raise LinkUsed("no value") from exc
            found = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
            if not hmac.compare_digest(found, wanted) or self.clock() > until:
                raise LinkUsed("wrong or old")
            hashed = hash_password(password)

            def first(record: Record) -> Record:
                if record.password is not None:
                    raise LinkUsed("there is an own password")
                return dataclasses.replace(
                    record, password=hashed, start_off=True, generation=new_generation()
                )

            record = self.change(first)
            with contextlib.suppress(OSError):
                self.link_file.unlink()
            return record


# ---- Reset --------------------------------------------------------------------------------------
def reset(folder: Path, now: float | None = None) -> None:
    """
    Puts the old file aside and writes one with no password, the starting password off and two-step off.
    A stop at any moment leaves the old file or the new one, never "no password was ever chosen".
    """
    folder = Path(folder)
    path = folder / FILE
    stamp = int(time.time() if now is None else now)
    aside = folder / f"{FILE}.{stamp}.{secrets.token_hex(3)}.old"
    mark = folder / RESET_MARK
    fresh = _dump(Record(new_generation(), start_off=True))
    with _locked(folder):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            info = None
        if info is not None and stat.S_ISDIR(info.st_mode):
            # a folder cannot be replaced in one step: the mark covers the moment in between
            atomic_write_private(mark, b"reset\n")
            os.rename(path, aside)
        elif info is not None and stat.S_ISREG(info.st_mode):
            try:
                atomic_write_private(aside, _read(path))
            except (Damaged, OSError):
                print("The old file could not be copied.", file=sys.stderr)
        atomic_write_private(path, fresh)
        with contextlib.suppress(FileNotFoundError):
            mark.unlink()


def main(argv: Sequence[str]) -> int:
    try:
        return _command(argv)
    except (NotWritten, OSError):
        print(DISK_FULL, file=sys.stderr)
        return 1


def _command(argv: Sequence[str]) -> int:
    if list(argv) == ["first-link"]:
        store = SignIn(Path(os.environ.get("DATA_DIR") or "/data"))
        try:
            print(store.make_first_link())
        except LinkUsed:
            print("A password was chosen already.", file=sys.stderr)
            return 3
        except NotWritten:
            raise
        except Damaged:
            print("The sign-in file cannot be used: run Reset Zevs password.", file=sys.stderr)
            return 4
        return 0
    if len(argv) == 2 and argv[0] == "reset":
        reset(Path(argv[1]))
        print("The password and two-step sign-in are removed.")
        return 0
    print("usage: python -m platform_api.sign_in first-link | reset <folder>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
