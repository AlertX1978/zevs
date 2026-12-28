"""
The notice about a new version (UPDATE-NOTICE.md, step 1). The contract with the shop is
`tests/contract/update-v1.json`.

Zevs asks one fixed address once a day. It sends nothing but the request: no version and no number of
the computer. The answer counts only when the manifest is signed with a release key of the program.
Nothing of the answer becomes an address: the addresses are built here from the checked version.
Every failure is silent, and nothing else of Zevs waits for this.

`python -m platform_api.update_check newest` is what **Update now** on Windows asks, in a container of
this image without volume, key or setting: one line about the newest setup file, or nothing and a code
other than 0.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from zevs_premium import keys
from zevs_premium.signing import Refused, b64_decode, open_manifest_bytes

PATH = "/download/latest.json"
RELEASES_URL = "https://github.com/alertx1978/zevs/releases/tag/v"
MAX_ANSWER = 64 * 1024
TIMEOUT_SECONDS = 10.0
MAX_SUMMARY = 200
SETUP_SIZE = (1024 * 1024, 100 * 1024 * 1024)
# after the start, then once a day; the random part keeps the computers apart
FIRST_AFTER_SECONDS = (120, 600)
EVERY_SECONDS = 86400
SPREAD_SECONDS = 3600
LOOK_SECONDS = 60
STATE_FILE = "update.json"
WARN_EVERY_SECONDS = 86400

_VERSION = re.compile(r"[0-9]{1,5}(\.[0-9]{1,5}){1,3}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
log = logging.getLogger("platform")


@dataclass(frozen=True)
class Release:
    version: str
    important: bool
    summary: str
    setup: bool  # there is a Windows setup file of this version


def _stored_release(value: object) -> dict[str, Any] | None:
    """The release of the state file, or None when one of its fields is not what it must be."""
    if not isinstance(value, dict):
        return None
    version, summary = value.get("version"), value.get("summary")
    important, setup = value.get("important"), value.get("setup")
    good = (
        isinstance(version, str)
        and _VERSION.fullmatch(version) is not None
        and isinstance(summary, str)
        and type(important) is bool
        and type(setup) is bool
    )
    return asdict(Release(version, important, summary, setup)) if good else None


def numbers(version: str) -> tuple[int, ...]:
    parts = [int(part) for part in version.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def newer(version: str, than: str) -> bool:
    return numbers(version) > numbers(than)


def _signed_manifest(pair: object, release_keys: tuple[bytes, ...], kind: str) -> dict:
    if not isinstance(pair, dict):
        raise Refused("format")
    fields = open_manifest_bytes(
        b64_decode(pair.get("manifest")), b64_decode(pair.get("signature")), release_keys
    )
    version = fields.get("version")
    good = (
        type(fields.get("format")) is int
        and fields["format"] == 1
        and fields.get("product") == keys.PRODUCT
        # a manifest without an edition is a Premium one
        and fields.get("edition") == "free"
        and fields.get("channel") == "stable"
        and fields.get("kind", "zip") == kind
        and isinstance(version, str)
        and _VERSION.fullmatch(version) is not None
    )
    if not good:
        raise Refused("format")
    return fields


# A typing error in the two new fields must not hide a release: installed copies cannot be repaired. So Zevs takes
# what is wrong as left out; the shop and the signing tool refuse to publish it (see the contract).
def _summary(value: object) -> str:
    if not isinstance(value, str) or len(value) > MAX_SUMMARY or not value.isprintable():
        return ""
    return value


def read_answer(body: bytes, release_keys: tuple[bytes, ...]) -> Release:
    """The answer of the shop. Raises `Refused` for everything that does not count."""
    if len(body) > MAX_ANSWER:
        raise Refused("size")
    try:
        answer = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise Refused("format") from exc
    if not isinstance(answer, dict) or answer.get("format") != 1:
        raise Refused("format")
    fields = _signed_manifest(answer.get("zip"), release_keys, "zip")
    setup = answer.get("setup")
    if setup is not None:
        if _signed_manifest(setup, release_keys, "setup")["version"] != fields["version"]:
            raise Refused("version")
    return Release(
        version=fields["version"],
        important=fields.get("important") is True,
        summary=_summary(fields.get("summary", "")),
        setup=setup is not None,
    )


async def fetch(url: str, transport: httpx.AsyncBaseTransport | None = None) -> bytes | None:
    """The body of the answer, or None when nothing is published. Raises for everything else."""
    async with asyncio.timeout(TIMEOUT_SECONDS):  # for the whole answer, however slowly it comes
        async with httpx.AsyncClient(
            transport=transport, follow_redirects=False, timeout=TIMEOUT_SECONDS
        ) as client:
            headers = {
                "User-Agent": "Zevs",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            }
            async with client.stream("GET", url, headers=headers) as answer:
                if answer.status_code == 404:
                    return None
                if answer.status_code != 200:
                    raise Refused("status")
                if answer.headers.get("content-encoding", "identity") != "identity":
                    raise Refused("encoding")
                body = bytearray()
                async for chunk in answer.aiter_bytes():  # identity: the bytes as sent
                    body += chunk
                    if len(body) > MAX_ANSWER:
                        raise Refused("size")
                return bytes(body)


def newest_line(body: bytes, release_keys: tuple[bytes, ...]) -> str:
    """The line update.ps1 reads. Raises `Refused` unless there is a setup file that counts."""
    release = read_answer(body, release_keys)
    if not release.setup:
        raise Refused("setup")
    fields = _signed_manifest(json.loads(body)["setup"], release_keys, "setup")
    size, digest = fields.get("size"), fields.get("sha256")
    good = (
        fields.get("file") == f"Zevs-Setup-{release.version}.exe"
        and fields.get("platform") == "windows"
        and type(size) is int
        and SETUP_SIZE[0] <= size <= SETUP_SIZE[1]
        and isinstance(digest, str)
        and _SHA256.fullmatch(digest) is not None
    )
    if not good:
        raise Refused("setup")
    return f"zevs-update 1 version={release.version} size={size} sha256={digest}"


async def newest(transport: httpx.AsyncBaseTransport | None = None) -> int:
    try:
        body = await fetch(keys.shop_url() + PATH, transport)
        if body is None:
            return 1
        line = newest_line(body, keys.release_keys())
    except Exception:  # nothing to say: the caller points to Download
        return 1
    print(line)
    return 0


class Checker:
    """What is known about the newest version, kept in the data volume."""

    def __init__(
        self,
        data_dir: Path,
        own_version: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        rand: Callable[[int, int], int] = random.randint,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.file = data_dir / STATE_FILE
        self.own_version = own_version
        self.transport = transport
        self.clock = clock
        self.rand = rand
        self.monotonic = monotonic
        self.warned_at: float | None = None
        self.lock = asyncio.Lock()
        # not the computer's clock: it may be wrong at the start and set right later
        self.first_at = monotonic() + rand(*FIRST_AFTER_SECONDS)
        self.spread = rand(0, SPREAD_SECONDS - 1)
        self.state = self._read()

    def _read(self) -> dict[str, Any]:
        state: dict[str, Any] = {"enabled": True, "tried_at": None, "checked_at": None}
        state["release"] = None
        try:
            saved = json.loads(self.file.read_bytes())
        except FileNotFoundError:
            return state
        except (OSError, ValueError, RecursionError):
            saved = None
        # the switch first and alone: when it cannot be read it counts as off, the side on which Zevs talks less
        enabled = saved.get("enabled") if isinstance(saved, dict) else None
        state["enabled"] = enabled is True
        if not isinstance(saved, dict):
            return state
        for name in ("tried_at", "checked_at"):
            value = saved.get(name)
            if type(value) in (int, float) and abs(value) < 1e12:
                state[name] = float(value)
        state["release"] = _stored_release(saved.get("release"))
        return state

    def _write(self) -> bool:
        new = self.file.with_name(self.file.name + ".new")
        try:
            with new.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(self.state))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(new, self.file)
        except OSError as exc:
            log.warning("the state of the version check could not be written: %s", exc)
            return False
        return True

    def set_enabled(self, enabled: bool) -> bool:
        """False when it could not be stored: then nothing changed, so the page does not promise what a restart loses."""
        before = self.state["enabled"]
        self.state["enabled"] = enabled
        if self._write():
            return True
        self.state["enabled"] = before
        return False

    def _warn(self, exc: Exception) -> None:
        """Why there was no answer, once a day at most and never what was answered."""
        now = self.monotonic()
        if self.warned_at is not None and now - self.warned_at < WARN_EVERY_SECONDS:
            return
        self.warned_at = now
        reason = exc.reason if isinstance(exc, Refused) else type(exc).__name__
        log.warning("no news about a new version: %s", reason)

    def due(self) -> bool:
        if not self.state["enabled"]:
            return False
        now, tried = self.clock(), self.state["tried_at"]
        if self.monotonic() < self.first_at:
            return False
        # a time in the future: the clock was set back since
        return tried is None or tried > now or now - tried >= EVERY_SECONDS + self.spread

    async def check(self) -> bool:
        """Asks now. False when there was no answer that counts; what was known stays then."""
        async with self.lock:
            self.state["tried_at"] = self.clock()
            self.spread = self.rand(0, SPREAD_SECONDS - 1)
            try:
                url = keys.shop_url() + PATH
                body = await fetch(url, self.transport)
                release = None if body is None else read_answer(body, keys.release_keys())
            except Exception as exc:  # every failure is silent
                self._warn(exc)
                self._write()
                return False
            self.state["checked_at"] = self.clock()
            self.state["release"] = None if release is None else asdict(release)
            self._write()
            return True

    async def run(self) -> None:
        while True:
            await asyncio.sleep(LOOK_SECONDS)
            if self.due():
                await self.check()

    def view(self) -> dict[str, Any]:
        release = self.state["release"]
        notice = None
        if release and newer(release["version"], self.own_version):
            version = release["version"]
            files = f"{keys.SHOP_URL}/download/{version}/"
            notice = {
                "version": version,
                "important": release["important"],
                "summary": release["summary"],
                "changes_url": RELEASES_URL + version,
                "zip_url": f"{files}zevs-{version}.zip",
                "setup_url": f"{files}Zevs-Setup-{version}.exe" if release["setup"] else None,
            }
        return {
            "enabled": self.state["enabled"],
            "checked_at": self.state["checked_at"],
            "version": self.own_version,
            "notice": notice,
        }


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


def register_update_routes(
    app: FastAPI, *, auth: Callable[..., Any], mutation: Callable[..., Any]
) -> None:
    def checker(request: Request) -> Checker:
        return request.app.state.updates

    @app.get("/api/update")
    async def update_status(request: Request, _: Any = Depends(auth)) -> dict[str, Any]:
        return checker(request).view()

    @app.post("/api/update/settings")
    async def update_settings(
        body: Switch, request: Request, _: Any = Depends(mutation)
    ) -> dict[str, Any]:
        if not checker(request).set_enabled(body.enabled):
            message = "The setting could not be saved: check the free space of the computer. Nothing was changed."
            raise HTTPException(503, detail={"error": "not_saved", "message": message})
        return checker(request).view()

    @app.post("/api/update/check")
    async def update_check_now(
        body: Empty, request: Request, _: Any = Depends(mutation)
    ) -> dict[str, Any]:
        reached = await checker(request).check()
        return checker(request).view() | {"reached": reached}


if __name__ == "__main__":
    sys.exit(asyncio.run(newest()) if sys.argv[1:] == ["newest"] else 2)
