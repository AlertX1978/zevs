"""The agent (`premium-agent`): it holds the licence, fetches the package and orders a switch.

It has no port. The API leaves command files in `/premium-inbox`; the agent writes `/premium`:
`run/current`, `run/licence.json`, `run/status.json`, `run/tools-token` and `packages/`. Its own
volume `/agent` holds the computer's key and its memory.

Nothing from a package is run or imported here. A licence, payment, server or download problem never
changes what runs: the only switches are a click (restart, try again, remove), the switch after an
update of the free version, and the way back after a start that failed.

    python -m zevs_premium.agent
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from . import keys, state
from .launcher import architecture, read_current, read_note
from .package import (
    check_manifest,
    folder_of,
    install,
    verify_installed,
    version_tuple,
)
from .shop import Shop, ShopError, canonical_code, connect_link, download
from .signing import (
    Refused,
    b64_decode,
    b64u_encode,
    check_number,
    load_device_key,
    public_bytes,
)

log = logging.getLogger("premium-agent")

CONNECT_SECONDS = 1800
CHECK_AT_MOST_EVERY = 10
AFTER_FAILURE = (300, 300, 900)
NO_VERSION_AGAIN = 3600
AGAIN_MIN, AGAIN_MAX, AGAIN_DEFAULT = 10, 86400, 86400
CLOCK_WRONG_AFTER = 300
UPDATE_SWITCH_WITHIN = 1800  # the API's `up_seconds`: the only switch without a click
WEB_STAYS_FREE = 60
API_STAYS_FREE = 240  # checking every file of a large package takes its time
API_ASKED_EVERY = 10
PARTS_ASKED_EVERY = 60
NOT_CONNECTED_AGAIN = 60  # at most one extra question to `/lease` in this time
CONNECT_AGAIN = (5, 15, 45)  # after a lost answer to `/connect`
CONNECT_AGAIN_UNTIL = 600
CONNECT_LOST = ("network", "bad_answer", "server_error", "busy")
STATUS_EVERY = 10
COMMAND_TOO_OLD = 120
SPARE_BYTES = 200 * 1024 * 1024
MAX_REPORTS = 20
MB = 1024 * 1024

_SECRETS = re.compile(
    r"CONN-?[0-9A-Za-z-]{20,}|Zevs [A-Za-z0-9_-]{20,}|#[^\s\"']+|[A-Za-z0-9_+/=-]{40,}"
)


class Redact(logging.Filter):
    """No code, token, signature or part after `#` reaches a log."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = _SECRETS.sub("[removed]", record.getMessage()), None
        if record.exc_info:
            record.exc_text = _SECRETS.sub(
                "[removed]", logging.Formatter().formatException(record.exc_info)
            )
            record.exc_info = None
        return True


class Probe:
    """What the other services answer, asked by their service names inside the network."""

    def _get(self, url: str) -> httpx.Response | None:
        try:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                reply = client.get(url, headers={"Host": "localhost"})
        except httpx.HTTPError:
            return None
        return reply if reply.status_code == 200 else None

    def api(self) -> dict | None:
        """`{"package", "up_seconds"}` of the API's health answer."""
        reply = self._get("http://platform-api:8000/api/health")
        try:
            premium = reply.json()["premium"] if reply is not None else None
            return premium if isinstance(premium["package"], str) else None
        except (ValueError, KeyError, TypeError):
            return None

    def web(self) -> str | None:
        reply = self._get("http://platform-web:8080/premium-package.txt")
        return None if reply is None else reply.text.strip()[:100]

    def lab(self) -> bool:
        return self._get("http://premium-lab:8095/healthz") is not None

    def tools(self) -> bool:
        return self._get("http://premium-tools:8765/health") is not None


class _Stopped(Exception):
    pass


class Fetch:
    """One download of a package, in its own thread: the agent goes on answering."""

    def __init__(self, agent: Agent, offer: dict, manifest: dict) -> None:
        self.agent = agent
        self.offer = offer
        self.manifest = manifest
        self.done = 0
        self.stage = "downloading"
        self.network = ""  # the last trouble, while it goes on trying
        self.folder: str | None = None
        self.error: str | None = None
        self.finished = False
        self.thread: threading.Thread | None = None

    def _new_token(self) -> str:
        answer = self.agent.shop.package(self.offer["have"])
        if answer["state"] in ("no_licence", "not_connected"):
            raise _Stopped  # no failure: it is fetched when the licence is back
        if answer["state"] != "offer" or answer.get("manifest") != self.offer["manifest"]:
            raise ShopError("not_allowed")
        return answer["token"]

    def _wait(self, seconds: float, code: str) -> None:
        self.network = code
        if self.agent.pause(seconds):
            raise _Stopped

    def _progress(self, done: int) -> None:
        self.done, self.network = done, ""
        if self.agent.stop.is_set():
            raise _Stopped

    def run(self) -> None:
        agent, manifest = self.agent, self.manifest
        part = agent.agent_dir / "download" / f"{manifest['sha256']}.part"
        try:
            for other in part.parent.glob("*.part"):
                if other != part:
                    other.unlink(missing_ok=True)
            download(
                agent.shop,
                self.offer["token"],
                part,
                manifest["size"],
                manifest["sha256"],
                new_token=self._new_token,
                wait=self._wait,
                progress=self._progress,
            )
            self.stage = "checking"
            self.folder = install(
                part,
                b64_decode(self.offer["manifest"]),
                b64_decode(self.offer["signature"]),
                agent.premium / "packages",
                agent.release_keys,
                agent.free_version,
            )
            part.unlink(missing_ok=True)
        except _Stopped:
            self.error = "stopped"
        except Refused as why:
            self.error = why.reason if why.reason in ("signature", "checksum") else "format"
            part.unlink(missing_ok=True)
        except ShopError as why:
            self.error = why.code if why.code in ("checksum", "tls") else "network"
        except OSError as exc:
            log.error("the download could not be saved: %s", exc.strerror)
            self.error = "disk_full"
        finally:
            self.finished = True


def empty_memory(computer: str) -> dict:
    return {
        "record": state.empty_record(computer),
        "connected": False,
        "account": "",
        "connect": None,
        "connection_error": "",
        "next_at": None,
        "shop_state": "",
        "order": "none",
        "again_in": AGAIN_DEFAULT,
        "attempt": None,
        "asked_at": 0,
        "offer": None,
        "active": None,
        "ready": None,
        "previous": None,
        "premium_on": False,
        "removed": False,  # "Remove Premium" was the last word: only a click turns it on again
        "blocked": [],
        "failed": None,
        "rolled_back": None,
        "no_version": False,
        "switch": None,
        "number": 0,
        "parts_down": [],
        "reports": [],
    }


class Agent:
    def __init__(
        self,
        *,
        agent_dir: Path,
        premium: Path,
        inbox: Path,
        free_version: str,
        env: dict | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        probe: Probe | None = None,
        transport: httpx.BaseTransport | None = None,
        background: bool = True,
        pause: Callable[[float], bool] | None = None,
    ) -> None:
        env = dict(os.environ) if env is None else env
        self.agent_dir, self.premium, self.inbox = agent_dir, premium, inbox
        self.free_version = free_version
        self.clock, self.monotonic = clock, monotonic
        self.probe = probe or Probe()
        self.background = background
        self.stop = threading.Event()
        self.pause = pause or self.stop.wait  # True: give up
        self.release_keys = keys.release_keys(env)
        self.test_shop = keys.is_test_shop(env)
        self.url = keys.shop_url(env)
        key = load_device_key(agent_dir / "device.key")
        self.key, self.device = key, public_bytes(key)
        self.shop = Shop(self.url, key, free_version, architecture(), clock, transport)
        self.memory = self._load()
        self.fetch: Fetch | None = None
        self.failures = 0
        self.next_ask = 0.0
        self.checked_at = -float(CHECK_AT_MOST_EVERY)
        self.request = ""  # the id of the last command, for the API that waits for it
        self.ignored = ""  # the id of the last command that was for another state
        self._status_written = None
        self._status_at = 0.0
        self._main = threading.get_ident()
        self.pending_code: dict | None = None  # only in memory: a code is never on the disk
        self.free_since: float | None = None  # the API answers from the free code since then
        self.free_asked = -float(API_ASKED_EVERY)
        self.parts_asked = monotonic()
        self.lease_repeated = -float(NOT_CONNECTED_AGAIN)
        self._start()
        self.shop.before_request = self._before_request

    # ---- memory ---------------------------------------------------------------------------------

    def _load(self) -> dict:
        memory = empty_memory(b64u_encode(self.device))
        saved = state.read_json(self.agent_dir / "state.json", 1024 * 1024)
        if isinstance(saved, dict):
            memory |= {k: v for k, v in saved.items() if k in memory}
            memory["record"] = state.clean_record(memory["record"])
        memory["record"]["computer"] = b64u_encode(self.device)
        return memory

    def save(self) -> None:
        state.write_json(self.agent_dir / "state.json", self.memory, 0o600)

    def _save_licence(self) -> None:
        state.write_json(self.premium / "run" / "licence.json", self.memory["record"])

    def licence(self) -> state.Licence:
        return state.judge(self.memory["record"], self.device, self.release_keys, self.clock())

    # ---- the start ------------------------------------------------------------------------------

    def _start(self) -> None:
        run = self.premium / "run"
        run.mkdir(parents=True, exist_ok=True)
        os.chmod(run, 0o755)
        token = run / "tools-token"
        if not token.is_file():
            state.write_atomic(token, secrets.token_urlsafe(32), 0o600)
        for left in self.inbox.glob("taken-*"):
            try:
                left.unlink()  # taken and never finished: not done now
            except OSError:
                pass
        memory = self.memory
        failed = memory["failed"]
        if failed and failed.get("free_version") != self.free_version:
            memory["failed"] = None  # a failure of before the update blocks nothing
        self._save_licence()
        for name in ("active", "ready"):
            have = memory[name]
            if not have:
                continue
            try:
                verify_installed(self.premium / "packages" / have["folder"], self.release_keys)
            except Refused as why:
                # fetched again below; nothing that runs is touched and nothing switches
                log.warning("the package in %s is damaged (%s)", have["folder"], why.reason)
                have["damaged"] = True
        switch = memory["switch"]
        if switch:
            if read_current(self.premium) == (switch["folder"], switch["number"]):
                switch["free_since"] = switch["web_since"] = None
            else:
                memory["switch"] = None  # its own start never switches
        self.save()

    # ---- commands -------------------------------------------------------------------------------

    def _commands(self) -> None:
        try:
            files = sorted(self.inbox.glob("cmd-*.json"))
        except OSError:
            return
        for path in files:
            taken = path.with_name("taken-" + path.name.removeprefix("cmd-"))
            try:
                if not stat.S_ISREG(path.lstat().st_mode):
                    continue  # a folder or a pipe would stop every step
                # taken before it is read: the API can no longer withdraw it, or never gave it
                os.replace(path, taken)
                command = state.read_json(taken, 4096)
                taken.unlink()
            except OSError:
                continue
            if not isinstance(command, dict):
                continue
            at, name = command.get("at"), command.get("command")
            handler = getattr(self, f"do_{name}", None) if isinstance(name, str) else None
            # a click of long ago is not done at the next start of the agent
            if handler is None or not isinstance(at, (int, float)):
                continue
            if abs(self.clock() - at) > COMMAND_TOO_OLD:
                continue
            seen = command.get("seen")
            # the page was asked about another state than this one: the click is for that one
            if not isinstance(seen, str) or seen == self._package_status()["state"]:
                handler(command)
            else:
                self.ignored = str(command.get("id", ""))[:64]
            self.request = str(command.get("id", ""))[:64]
            self.save()

    def do_connect(self, command: dict) -> None:
        secret = secrets.token_bytes(16)
        host = command.get("host")
        self.memory["connect"] = {
            "state": b64u_encode(secret),
            "url": connect_link(
                self.url,
                self.key,
                host if isinstance(host, str) else "",
                secret,
                self.free_version,
            ),
            "expires_at": int(self.clock()) + CONNECT_SECONDS,
        }
        self.memory["connection_error"] = ""
        self.pending_code = None

    def do_cancel(self, command: dict) -> None:
        self.memory["connect"] = None
        self.pending_code = None
        self.memory["connection_error"] = ""

    def do_finish(self, command: dict) -> None:
        memory, pending = self.memory, self.memory["connect"]
        given, typed = command.get("state"), command.get("code")
        if given is not None and (
            not pending
            or not isinstance(given, str)
            or not secrets.compare_digest(given.encode(), pending["state"].encode())
            or self.clock() >= pending["expires_at"]
        ):
            memory["connection_error"] = "state_unknown"  # nothing is sent to the shop
            return
        code = canonical_code(typed) if isinstance(typed, str) else None
        if code is None:
            memory["connection_error"] = "code_invalid"
            return
        self._connect(code, bool(pending), 0, self.monotonic())

    def _connect(self, code: str, by_link: bool, tried: int, since: float) -> None:
        memory = self.memory
        try:
            answer = self.shop.connect(code)
        except ShopError as why:
            self.pending_code = None
            memory["connection_error"] = why.code
            memory["next_at"] = why.body.get("next_at")
            # the shop may have done it and only the answer got lost: the same code again, or
            # the next try of the person costs a move (3.4)
            if why.code in CONNECT_LOST and tried < len(CONNECT_AGAIN):
                self.pending_code = {
                    "code": code,
                    "by_link": by_link,
                    "tried": tried + 1,
                    "since": since,
                    "at": self.monotonic() + CONNECT_AGAIN[tried],
                }
            return
        self.pending_code = None
        if by_link:
            memory["connect"] = None  # a `state` is good once
        memory["connected"] = True
        memory["attempt"] = None
        self._answer(answer)
        self._want_package()

    def _connect_again(self) -> None:
        pending = self.pending_code
        if not pending or self.monotonic() < pending["at"]:
            return
        if self.monotonic() - pending["since"] > CONNECT_AGAIN_UNTIL:
            self.pending_code = None
            return
        self._connect(pending["code"], pending["by_link"], pending["tried"], pending["since"])
        self.save()

    def do_check(self, command: dict) -> None:
        if self.monotonic() - self.checked_at < CHECK_AT_MOST_EVERY:
            return
        self.checked_at = self.monotonic()
        self.next_ask = 0.0

    def do_disconnect(self, command: dict) -> None:
        self.pending_code = None
        try:
            answer = self.shop.disconnect()
        except ShopError as why:
            self.memory["connection_error"] = why.code
            return
        self.memory["connected"] = False
        self._answer(answer)

    def _startable(self) -> dict | None:
        """A good package that a restart would turn on."""
        memory = self.memory
        ready, active = (
            p if p and p["fits"] == self.free_version and not p.get("damaged") else None
            for p in (memory["ready"], memory["active"])
        )
        if ready:
            return ready
        if active and read_current(self.premium)[0] != active["folder"]:
            return active
        return None

    def do_restart(self, command: dict) -> None:
        package = self._startable()
        if package and not self.memory["switch"]:
            self._switch(package["folder"], "click")

    def do_try_again(self, command: dict) -> None:
        memory = self.memory
        if memory["switch"]:
            return
        if memory["failed"]:  # a download: fetch again, and never switch with this click
            memory["failed"] = None
            self.next_ask = 0.0
            return
        if not memory["rolled_back"]:
            return
        # the files are damaged: ask for a good copy and restart nothing before it is there.
        # `fetch_only`: the API told the person so and did not ask about running strategies
        if self._repairing() or command.get("fetch_only"):
            self.next_ask = 0.0
            return
        memory["rolled_back"] = None
        memory["blocked"] = []
        ready = memory["ready"]
        if ready and ready["fits"] == self.free_version and not ready.get("damaged"):
            self._switch(ready["folder"], "click")
        else:
            self.next_ask = 0.0

    def _repairing(self) -> bool:
        """The package that did not start is damaged and no good copy of it is here yet."""
        back = self.memory["rolled_back"]
        package = self._package_of(back["folder"]) if back else None
        return bool(package and package.get("damaged"))

    def do_remove(self, command: dict) -> None:
        memory = self.memory
        memory["ready"] = memory["active"] or memory["ready"]
        memory["active"] = memory["rolled_back"] = None
        memory["premium_on"] = False
        memory["removed"] = True
        memory["switch"] = None
        self._order("free")

    # ---- the shop -------------------------------------------------------------------------------

    def _answer(self, answer: dict) -> None:
        """A licence answer, from `/connect`, `/lease` or `/disconnect`."""
        memory = self.memory
        record, why = state.apply_answer(memory["record"], answer, self.device, self.release_keys)
        if why:
            log.warning("a signed part of the shop was refused: %s", why)
            memory["connection_error"] = "licence_refused"
        else:
            memory["connection_error"] = ""
        memory["record"] = record
        word = answer["state"]
        memory["shop_state"] = word
        if word in ("moved", "reconnect"):
            memory["connected"] = False
        elif word in ("active", "no_licence", "ended"):
            memory["connected"] = True
        order = answer.get("order")
        memory["order"] = order if order in ("awaiting_payment", "confirming", "review") else "none"
        if isinstance(answer.get("account"), str):
            memory["account"] = answer["account"][:254]
        again = answer.get("again_in")
        if type(again) is not int:
            again = AGAIN_DEFAULT
        memory["again_in"] = min(AGAIN_MAX, max(AGAIN_MIN, again))
        offer = answer.get("package")
        memory["offer"] = offer if word == "active" and isinstance(offer, dict) else None
        failed = memory["failed"]
        if failed and memory["offer"] and memory["offer"].get("sha256") != failed.get("sha256"):
            memory["failed"] = None  # another package: the failure was about the old one
        if not why:
            memory["attempt"] = None  # else the same attempt is asked again
        self.failures = 0
        self.next_ask = self.monotonic() + memory["again_in"]
        self.save()
        self._save_licence()

    def _ask(self) -> None:
        memory = self.memory
        if memory["attempt"] is None:
            memory["attempt"] = secrets.token_hex(16)
        memory["asked_at"] = int(self.clock())
        self.save()  # on the disk before the question goes out
        have = memory["active"] or memory["ready"]
        try:
            answer = self.shop.lease(
                memory["record"]["lease"], memory["attempt"], have["version"] if have else ""
            )
        except ShopError as why:
            self._failed_to_ask(why)
            return
        self._answer(answer)
        self._send_reports()
        self._want_package()

    def _failed_to_ask(self, why: ShopError) -> None:
        if why.retry_after:  # no failure: wait and go on as before
            self.next_ask = self.monotonic() + why.retry_after
            return
        log.info("zevs.app was not reached: %s", why.code)
        wait = AFTER_FAILURE[min(self.failures, len(AFTER_FAILURE) - 1)]
        self.failures += 1
        self.next_ask = self.monotonic() + wait

    def _knows_the_shop(self) -> bool:
        return self.memory["connected"] or self.memory["record"]["lease"] is not None

    def _ask_is_due(self) -> bool:
        if not self._knows_the_shop():
            return False
        if self.monotonic() >= self.next_ask:
            return True
        # after a sleep the timer is behind: the lease says it is time, at most once an hour
        lease = self.licence().lease
        now = self.clock()
        return bool(
            lease
            and now >= lease["renew_at"]
            and now - self.memory["asked_at"] >= 3600
            and not self.failures
        )

    def _report(self, sha256: str, result: str, reason: str | None) -> None:
        reports = self.memory["reports"]
        reports.append([sha256, result, reason])
        del reports[:-MAX_REPORTS]
        self.save()
        self._send_reports()

    def _send_reports(self) -> None:
        reports = self.memory["reports"]
        while reports:
            try:
                self.shop.report(*reports[0])
            except ShopError as why:
                if why.status != 400:  # tried again with the next lease request
                    break
            reports.pop(0)
        self.save()

    # ---- the package ----------------------------------------------------------------------------

    def _have(self) -> dict | None:
        """The newest good package on the disk that fits this free version."""
        memory = self.memory
        found = [
            p
            for p in (memory["ready"], memory["active"])
            if p and p["fits"] == self.free_version and not p.get("damaged")
        ]
        return max(found, key=lambda p: version_tuple(p["version"]), default=None)

    def _want_package(self) -> None:
        memory = self.memory
        if self.fetch or memory["failed"] or memory["switch"] or not self.licence().usable:
            return
        offer, have = memory["offer"], self._have()
        good = offer.get("sha256") == have["sha256"] if offer and have else not offer
        if have and have is memory["active"] and good and self._repairing():
            # the shop took the damaged version back: there is no good copy to wait for
            memory["ready"] = memory["rolled_back"] = None
        if offer is None:
            if have is None:
                self._request_package("")
            return
        if have is None or have["sha256"] != offer.get("sha256"):
            self._request_package(have["sha256"] if have else "")
        else:
            memory["no_version"] = False

    def _request_package(self, have: str) -> None:
        memory = self.memory
        try:
            answer = self.shop.package(have)
        except ShopError as why:
            if not why.retry_after:
                log.info("the package could not be asked for: %s", why.code)
            # not only with the next daily licence question
            wait = why.retry_after or NO_VERSION_AGAIN
            self.next_ask = min(self.next_ask, self.monotonic() + wait)
            return
        word = answer["state"]
        memory["no_version"] = word == "none_for_version"
        if word == "none_for_version":
            if self._repairing():
                memory["rolled_back"] = None  # there is no good copy to wait for
            again = answer.get("again_in")
            again = again if type(again) is int and again >= AGAIN_MIN else NO_VERSION_AGAIN
            self.next_ask = min(self.next_ask, self.monotonic() + again)
        elif word == "not_connected" and (
            self.monotonic() - self.lease_repeated >= NOT_CONNECTED_AGAIN
        ):
            self.lease_repeated = self.monotonic()
            self.next_ask = 0.0  # ask /lease at once and show what it says
        if word != "offer":
            return
        offer = answer | {"have": have}
        try:
            manifest = check_manifest(
                b64_decode(answer.get("manifest")),
                b64_decode(answer.get("signature")),
                self.release_keys,
                self.free_version,
            )
            if not isinstance(answer.get("token"), str):
                raise Refused("format")
        except Refused as why:
            reason = why.reason if why.reason == "signature" else "format"
            self._fetch_failed(reason, (memory["offer"] or {}).get("sha256"), {})
            return
        current = self._have()
        if current and version_tuple(manifest["version"]) < version_tuple(current["version"]):
            return  # an older package is never installed over a newer one
        packages = self.premium / "packages"
        packages.mkdir(parents=True, exist_ok=True)
        need = manifest["size"] + 2 * manifest["package"]["unpacked_size"] + SPARE_BYTES
        free = shutil.disk_usage(packages).free
        if free < need:
            numbers = {"n": -(-need // MB), "m": free // MB}
            self._fetch_failed("disk_full", manifest["sha256"], numbers)
            return
        self.fetch = Fetch(self, offer, manifest)
        if self.background:
            self.fetch.thread = threading.Thread(target=self.fetch.run, daemon=True)
            self.fetch.thread.start()
        else:
            self.fetch.run()

    def _fetch_failed(self, reason: str, sha256: str | None, numbers: dict) -> None:
        offered = (self.memory["offer"] or {}).get("sha256")
        self.memory["failed"] = {
            "error": reason,
            "numbers": numbers,
            "sha256": offered or sha256,
            "free_version": self.free_version,
        }
        self.save()
        if sha256:
            self._report(sha256, "failed", reason)

    def _fetched(self) -> None:
        fetch = self.fetch
        if not fetch or not fetch.finished:
            return
        self.fetch = None
        manifest = fetch.manifest
        if fetch.error == "stopped":
            return
        if fetch.error:
            self._fetch_failed(fetch.error, manifest["sha256"], {})
            return
        folder = folder_of(manifest)
        package = {
            "folder": folder,
            "version": manifest["version"],
            "fits": manifest["package"]["fits"],
            "sha256": manifest["sha256"],
        }
        active = self.memory["active"]
        if active and active["folder"] == folder:
            self.memory["active"] = package  # the repaired copy of what is on
        self.memory["ready"] = package
        if folder not in self.memory["blocked"]:
            self.memory["rolled_back"] = None  # about a package that a newer one replaces
        self.save()
        self._report(manifest["sha256"], "finished", None)

    # ---- the switch (5.5) -----------------------------------------------------------------------

    def _order(self, folder: str) -> int:
        """Write `run/current` with a number that is another one."""
        memory = self.memory
        number = max(memory["number"], read_current(self.premium)[1] or 0) + 1
        memory["number"] = number
        self.save()
        state.write_atomic(self.premium / "run" / "current", f"{folder} {number}\n")
        return number

    def _switch(self, folder: str, cause: str) -> None:
        memory = self.memory
        number = max(memory["number"], read_current(self.premium)[1] or 0) + 1
        memory["switch"] = {
            "folder": folder,
            "number": number,
            "cause": cause,
            "free_since": None,
            "web_since": None,
        }
        memory["failed"] = memory["rolled_back"] = None
        memory["removed"] = False
        memory["parts_down"] = []
        memory["number"] = number
        self.save()  # old and new are noted before `run/current` changes
        state.write_atomic(self.premium / "run" / "current", f"{folder} {number}\n")

    def _package_of(self, folder: str) -> dict | None:
        for name in ("ready", "active", "previous"):
            package = self.memory[name]
            if package and package["folder"] == folder:
                return package
        return None

    def _note(self) -> dict | None:
        """The launcher's note, when it is about what `run/current` shows."""
        note = read_note(self.inbox)
        current = read_current(self.premium)
        if note and (note.get("folder"), note.get("number")) == current:
            return note
        return None

    def _watch(self) -> None:
        memory = self.memory
        switch = memory["switch"]
        if not switch:
            return
        folder = switch["folder"]
        note = self._note()
        if note:
            self._rolled_back(folder, "start_api", note.get("lasting", True) is not False)
            return
        api = self.probe.api()
        now = self.monotonic()
        if api and api["package"] == folder:
            switch["free_since"] = None
            web = self.probe.web()
            if web == folder:
                self._activated(folder)
            elif switch["web_since"] is None:
                switch["web_since"] = now
            elif now - switch["web_since"] >= WEB_STAYS_FREE:
                self._rolled_back(folder, "start_web", True)
        elif api and api["package"] == "free":
            # the launcher refused it without a note (damaged, or made for another version)
            if switch["free_since"] is None:
                switch["free_since"] = now
            elif now - switch["free_since"] >= API_STAYS_FREE:
                self._rolled_back(folder, "start_api", True)
        else:
            switch["free_since"] = None

    def _activated(self, folder: str) -> None:
        memory = self.memory
        package = self._package_of(folder)
        memory["switch"] = None
        if not package:
            return
        if memory["active"] and memory["active"]["folder"] != folder:
            memory["previous"] = memory["active"]
        memory["active"] = package
        if memory["ready"] and memory["ready"]["folder"] == folder:
            memory["ready"] = None
        memory["premium_on"] = True
        memory["parts_down"] = []  # asked a minute from now: they start after the API
        self.parts_asked = self.monotonic()
        ready = memory["ready"]
        if ready and ready["folder"] != folder:
            # back on the old version: the new one stays for "Try again", not the one before last
            memory["previous"] = None
        keep = {folder, (memory["previous"] or ready or {}).get("folder")}
        for old in (self.premium / "packages").iterdir():
            # a name with a dot belongs to an unpack that is running
            if old.name not in keep and not old.name.startswith("."):
                shutil.rmtree(old, ignore_errors=True)
        if any((memory[name] or {}).get("damaged") for name in ("ready", "active")):
            # found while going back: nothing was fetched during the switch
            self.next_ask = 0.0
        self.save()
        self._report(package["sha256"], "installed", None)

    def _rolled_back(self, folder: str, reason: str, lasting: bool) -> None:
        """The new package (or the one that was on) does not work (5.5, steps 6 and 7)."""
        memory = self.memory
        switch, memory["switch"] = memory["switch"], None
        package = self._package_of(folder)
        went_to = "free"
        if lasting:
            memory["blocked"] = sorted({*memory["blocked"], folder})
            old = memory["active"]
            if (
                switch
                and switch["cause"] != "revert"
                and old
                and old["folder"] != folder
                and old["fits"] == self.free_version
                and not old.get("damaged")
            ):
                went_to = old["folder"]
        memory["rolled_back"] = {"folder": folder, "reason": reason, "to": went_to}
        if lasting:
            if went_to == "free":
                if memory["active"] and memory["active"]["folder"] == folder:
                    memory["ready"], memory["active"] = memory["active"], None
                self._order("free")
            else:
                self._switch(went_to, "revert")
                memory["rolled_back"] = {"folder": folder, "reason": reason, "to": went_to}
        self.save()
        if package:
            self._report(package["sha256"], "rolled_back", reason)
        if lasting and package and not package.get("damaged"):
            try:
                verify_installed(self.premium / "packages" / folder, self.release_keys)
            except Refused as damage:
                log.warning("the package in %s is damaged (%s)", folder, damage.reason)
                package["damaged"] = True
                self.next_ask = 0.0  # fetched again; "Try again" starts the good copy
                self.save()

    def _fell_back(self) -> None:
        """Later, without a switch: the launcher went back by itself (5.5, step 7)."""
        memory = self.memory
        if memory["switch"]:
            return
        folder, _ = read_current(self.premium)
        note = self._note()
        known = memory["rolled_back"]
        if folder != "free" and note:
            if not (known and known["folder"] == folder):
                self._rolled_back(folder, "start_api", note.get("lasting", True) is not False)
        elif known and known["folder"] == folder and folder != "free":
            # it was only too slow and is back after a new start of the container
            api = self.probe.api()
            if api and api["package"] == folder:
                memory["rolled_back"] = None
                self.save()

    def _stays_free(self) -> None:
        """The launcher refused the package or could not write its note: only the API shows it."""
        memory = self.memory
        active = memory["active"]
        now = self.monotonic()
        if (
            memory["switch"]
            or not active
            or active["fits"] != self.free_version
            or read_current(self.premium)[0] != active["folder"]
            or self._note()
        ):
            self.free_since = None
            return
        if now - self.free_asked < API_ASKED_EVERY:
            return
        self.free_asked = now
        api = self.probe.api()
        if not api or api["package"] != "free":
            self.free_since = None
        elif self.free_since is None:
            self.free_since = now
        elif now - self.free_since >= API_STAYS_FREE:
            self.free_since = None
            self._rolled_back(active["folder"], "start_api", True)

    def _ask_parts(self) -> None:
        """
        Lab and tools write no note: ask them again and again while Premium is on. Not for a package made for
        another free version: after an update its parts are not started, and "not ready yet" says so.
        """
        memory = self.memory
        active = memory["active"]
        if (
            memory["switch"]
            or not memory["premium_on"]
            or not active
            or active["fits"] != self.free_version
            or read_current(self.premium)[0] != active["folder"]
            or self.monotonic() - self.parts_asked < PARTS_ASKED_EVERY
        ):
            return
        self.parts_asked = self.monotonic()
        memory["parts_down"] = [
            name
            for name, ok in (("lab", self.probe.lab()), ("tools", self.probe.tools()))
            if not ok
        ]
        self.save()

    def _after_an_update(self) -> None:
        """The free version was updated and Premium was on before: the one switch without a click."""
        memory = self.memory
        active, ready = memory["active"], memory["ready"]
        if (
            not memory["premium_on"]
            or memory["switch"]
            or not active
            or active["fits"] == self.free_version
            or not ready
            or ready["fits"] != self.free_version
            or ready.get("damaged")
            or ready["folder"] in memory["blocked"]
        ):
            return
        api = self.probe.api()
        up = api.get("up_seconds") if api else None
        if type(up) is int and up < UPDATE_SWITCH_WITHIN:
            self._switch(ready["folder"], "update")

    # ---- status (5.6) ---------------------------------------------------------------------------

    def status(self) -> dict:
        memory = self.memory
        licence = self.licence()
        word = licence.state
        if memory["shop_state"] == "reconnect" and word in ("none", "active", "offline", "paused"):
            word = "reconnect"
        pending = memory["connect"]
        if pending and self.clock() >= pending["expires_at"]:
            pending = memory["connect"] = None
        connection = "waiting" if pending else "connected" if memory["connected"] else "none"
        off = 0
        if self.shop.server_time is not None:
            difference = int(self.shop.answered_at - self.shop.server_time)
            off = difference if abs(difference) > CLOCK_WRONG_AFTER else 0
        return {
            "agent": "ok",
            "test_shop": self.test_shop,
            "clock_off_seconds": off,
            "request": self.request,
            "ignored": self.ignored,
            "connection": {
                "state": connection,
                "url": pending["url"] if pending else "",
                "state_sha256": _digest(pending["state"]) if pending else "",
                "check": check_number(self.device),
                "expires_at": pending["expires_at"] if pending else None,
                "name": "",
                "account": memory["account"],
                "error": memory["connection_error"],
                "trying_again": self.pending_code is not None,
                "next_at": memory["next_at"],
            },
            "licence": {
                "state": word,
                "reason": licence.reason,
                "renewed_at": licence.renewed_at,
                "valid_until": licence.valid_until,
            },
            "order": memory["order"],
            "package": self._package_status(),
        }

    def _package_status(self) -> dict:
        memory = self.memory
        active, ready = memory["active"], memory["ready"]
        serving = bool(active) and read_current(self.premium)[0] == active["folder"]
        fits = bool(active) and active["fits"] == self.free_version
        found = {
            "state": "none",
            "version": "",
            "previous": "",
            "done": 0,
            "total": 0,
            "error": "",
            "numbers": {},
            # also not what was noted before an update of the free version
            "parts_down": memory["parts_down"] if serving and fits and not memory["switch"] else [],
            "to": "",
            "repairing": False,
            "removed": memory["removed"],
        }
        if memory["switch"] and memory["switch"]["cause"] != "revert":
            package = self._package_of(memory["switch"]["folder"]) or {}
            return found | {"state": "starting", "version": package.get("version", "")}
        if self.fetch:
            return found | {
                "state": self.fetch.stage,
                "version": self.fetch.manifest["version"],
                "done": self.fetch.done,
                "total": self.fetch.manifest["size"],
                "error": self.fetch.network,
            }
        if memory["failed"]:
            failed = memory["failed"]
            return found | {
                "state": "failed",
                "error": failed["error"],
                "numbers": failed["numbers"],
            }
        if memory["rolled_back"]:
            back = memory["rolled_back"]
            package = self._package_of(back["folder"]) or {}
            return found | {
                "state": "rolled_back",
                "version": package.get("version", ""),
                "error": back["reason"],
                "to": "previous" if back["to"] != "free" else "free",
                "repairing": self._repairing(),
            }
        if ready and ready["fits"] == self.free_version and not ready.get("damaged"):
            if not active or ready["folder"] != active["folder"]:
                previous = active["version"] if active else ""
                return found | {
                    "state": "ready",
                    "version": ready["version"],
                    "previous": previous,
                }
        if fits and active.get("damaged") and not memory["no_version"]:
            return found  # nothing to start; it is fetched again while the licence holds
        if fits and not active.get("damaged"):
            state_word = "active" if serving else "ready"
            previous = (memory["previous"] or {}).get("version", "")
            return found | {
                "state": state_word,
                "version": active["version"],
                "previous": previous,
            }
        if memory["no_version"] or (memory["premium_on"] and active):
            return found | {"state": "waiting_for_version", "version": self.free_version}
        return found

    def _before_request(self) -> None:
        # the download thread asks for tokens too: only the loop writes the status
        if threading.get_ident() == self._main:
            self._write_status(force=True)

    def _write_status(self, force: bool = False) -> None:
        status = self.status()
        now = self.monotonic()
        if not force and status == self._status_written and now - self._status_at < STATUS_EVERY:
            return
        state.write_json(
            self.premium / "run" / "status.json", status | {"updated_at": int(self.clock())}
        )
        self._status_written, self._status_at = status, now

    # ---- the loop -------------------------------------------------------------------------------

    def tick(self) -> None:
        self._main = threading.get_ident()
        self._commands()
        self._connect_again()
        self._fetched()
        self._watch()
        self._fell_back()
        self._stays_free()
        self._ask_parts()
        self._write_status()  # before the shop: a slow answer shows the state as it is
        if self._ask_is_due():
            self._ask()
        self._fetched()
        self._after_an_update()
        self._write_status()

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("a step of the agent failed")
                self.stop.wait(30)
            self.stop.wait(1)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(Redact())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    agent = Agent(
        agent_dir=Path("/agent"),
        premium=Path("/premium"),
        inbox=Path("/premium-inbox"),
        free_version=os.environ.get("ZEVS_VERSION", "unknown"),
    )
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: agent.stop.set())
    log.info("started for Zevs %s; shop %s", agent.free_version, agent.url)
    agent.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
