"""The launcher: the main program of `platform-api`, `premium-lab` and `premium-tools`.

It stays alive and runs one child: the free code, or the Premium overlay that `run/current` names.
It needs only the standard library and no agent. When the Premium code does not start, or keeps
ending, it goes back to the free code by itself (spec 5.4).

    python -m zevs_premium.launcher api|lab|tools

Two files in the command folder are the API launcher's: `fallback.json`, the note that it went back,
and `was-good`, the package that has started well before. `lab` and `tools` have no free code: they
wait.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

PREMIUM = Path("/premium")
INBOX = Path("/premium-inbox")

# One patient wait for the first right answer, and a longer one after a start of the computer or
# the container for a package that has started well before.
PATIENCE_SECONDS = 150.0
BOOT_PATIENCE_SECONDS = 240.0
STARTS_WITHOUT_ANSWER = 2
# After a right answer: this many ends within this time.
ENDS = 3
ENDS_WINDOW_SECONDS = 1800.0
STOP_SECONDS = {"api": 40, "lab": 25, "tools": 10}  # each below its service's stop_grace_period
STOP_SECONDS_WITHOUT_ANSWER = 5.0
ASK_EVERY_SECONDS = 0.5
ANSWER_SECONDS = 5.0
FREE_AGAIN_SECONDS = 2.0

NOTE = "fallback.json"
MARK = "was-good"
FREE = "free"

PARTS = {
    "api": ("api/", "site/common/", "site/{arch}/"),
    "lab": ("lab/",),
    "tools": ("tools/",),
}
HEALTH = {"api": (8000, "/api/health"), "lab": (8095, "/healthz"), "tools": (8765, "/health")}

_FOLDER = re.compile(r"[A-Za-z0-9_-]{1,64}")
_STARTED = time.monotonic()


def say(text: str) -> None:
    print(f"launcher: {text}", flush=True)


def health_field(package_file: str) -> dict:
    """
    For `/api/health`: the folder that the running code really lies in (never what the launcher
    wanted) and for how long this process has run.
    """
    try:
        folder = Path(package_file).resolve().relative_to((PREMIUM / "packages").resolve()).parts[0]
    except (ValueError, IndexError):
        folder = FREE
    return {"package": folder, "up_seconds": int(time.monotonic() - _STARTED)}


def architecture() -> str:
    return "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"


# ---- what the files say ----------------------------------------------------------------------------


def read_small(path: Path, limit: int = 4096) -> bytes | None:
    try:
        if not path.is_file():
            return None
        with open(path, "rb") as source:
            data = source.read(limit + 1)
    except OSError:
        return None
    return None if len(data) > limit else data


def read_current(premium: Path | None = None) -> tuple[str, int | None]:
    """`run/current`: "<folder or free> <number>". Missing or unreadable means free."""
    data = read_small((premium or PREMIUM) / "run" / "current", 200)
    try:
        folder, number = (data or b"").decode("ascii").split()
        if not _FOLDER.fullmatch(folder):
            raise ValueError(folder)
        return folder, int(number)
    except (UnicodeDecodeError, ValueError):
        return FREE, None


def read_note(inbox: Path | None = None) -> dict | None:
    data = read_small((inbox or INBOX) / NOTE)
    try:
        note = json.loads(data or b"")
    except (ValueError, RecursionError):
        return None
    return note if isinstance(note, dict) else None


def read_mark() -> str:
    return (read_small(INBOX / MARK, 200) or b"").decode("ascii", "replace").strip()


def write_file(path: Path, text: str) -> bool:
    """`name.new`, fsync, rename. A full or read-only folder is reported, not raised."""
    new = path.with_name(path.name + ".new")
    try:
        with open(new, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(new, path)
        return True
    except OSError as exc:
        say(f"{path.name} could not be written: {exc.strerror}")
        remove(new)
        return False


def remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _matches(path: Path, size: int, digest: str) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    found = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1024 * 1024):
            found.update(block)
    return found.hexdigest() == digest


def package_problem(folder: str, service: str, version: str) -> str | None:
    """Why this package must not be started, or None. Checks the hashes of the parts in use."""
    root = PREMIUM / "packages" / folder
    try:
        data = read_small(root / "PACKAGE.json", 8 * 1024 * 1024)
        if data is None:
            return "PACKAGE.json is missing"
        package = json.loads(data)
        if package["format"] != 1 or package["product"] != "zevs-premium":
            return "PACKAGE.json is of another kind"
        if package["fits"] != version:
            return f"made for version {package['fits']}, this is {version}"
        if package["python"] != f"{sys.version_info[0]}.{sys.version_info[1]}":
            return f"made for Python {package['python']}"
        prefixes = tuple(part.format(arch=architecture()) for part in PARTS[service])
        own = 0
        for entry in package["files"]:
            name = entry["path"]
            if not name.startswith(prefixes):
                continue
            if ".." in name.split("/") or name.startswith("/"):
                return "a path leaves the package"
            if not _matches(root / name, entry["size"], entry["sha256"]):
                return f"damaged: {name}"
            own += name.startswith(prefixes[0])
        return None if own else f"no files under {prefixes[0]}"
    except Exception as exc:  # whatever is wrong with a package, the answer is: do not start it
        return f"cannot be checked ({type(exc).__name__})"


# ---- the child -------------------------------------------------------------------------------------


def commands(service: str, folder: str) -> list[tuple[list[str], dict[str, str]]]:
    """The programs of one start: one, and for the web helpers one for each of them."""
    uvicorn = [sys.executable, "-m", "uvicorn"]
    end = ["--host", "0.0.0.0", "--no-access-log"]
    env = dict(os.environ)
    if folder == FREE:
        api = [*uvicorn, "--factory", "platform_api.main:build", *end]
        return [([*api, "--port", "8000", "--proxy-headers"], env)]

    root = PREMIUM / "packages" / folder
    libraries = [f"{root}/site/{architecture()}", f"{root}/site/common"]
    # without this the working folder comes first, and the free code would run in silence
    env["PYTHONSAFEPATH"] = "1"
    env["PYTHONPYCACHEPREFIX"] = "/tmp/pycache"
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    token = (read_small(PREMIUM / "run" / "tools-token") or b"").decode("ascii", "replace").strip()

    if service == "api":
        env["PYTHONPATH"] = os.pathsep.join([f"{root}/api", *libraries, "/srv"])
        env["KRONOS_LAB_URL"] = "http://premium-lab:8095"
        env["MCP_SEARCH_URL"] = "http://premium-tools:8765/mcp"
        env["MCP_FETCH_URL"] = "http://premium-tools:8766/mcp"
        env["MCP_BRIDGE_TOKEN"] = token
        # uvicorn puts the working folder first again by itself: --app-dir
        api = [*uvicorn, "--app-dir", f"{root}/api", "--factory", "platform_api.main:build", *end]
        return [([*api, "--port", "8000", "--proxy-headers"], env)]

    if service == "lab":
        env["PYTHONPATH"] = os.pathsep.join([f"{root}/lab", "/srv", "/srv/forecaster/vendor"])
        lab = [*uvicorn, "--app-dir", f"{root}/lab", "--factory", "kronoslab.app:build_default"]
        return [([*lab, *end, "--port", "8095", "--timeout-graceful-shutdown", "8"], env)]

    env["MCP_BRIDGE_TOKEN"] = token
    env["HOME"] = "/tmp"
    bridge = [sys.executable, f"{root}/tools/bridge/mcp_bridge.py"]
    found = []
    for name, port, extra, server in (
        ("search", "8765", [], "duckduckgo_mcp_server.server"),
        ("fetch", "8766", ["--guard-proxy"], "mcp_server_fetch"),
    ):
        if name == "fetch" and not (root / "tools" / "fetch").is_dir():
            continue  # the first package may come without it
        # with PYTHONSAFEPATH a script does not find its neighbour: tools/bridge in PYTHONPATH
        path = [
            f"{root}/tools/bridge",
            f"{root}/tools/{name}/{architecture()}",
            f"{root}/tools/{name}/common",
        ]
        line = [*bridge, "--port", port, *extra, "--", sys.executable, "-m", server]
        found.append((line, env | {"PYTHONPATH": os.pathsep.join(path)}))
    return found


class Launcher:
    def __init__(self, service: str, version: str) -> None:
        self.service = service
        self.version = version
        self.stopping = False
        self.order: tuple[str, int | None] | None = None
        self.target: str | None = None  # what shall run: a folder, FREE, or None for "wait"
        self.running: str | None = None  # what the children are
        self.children: list[subprocess.Popen] = []
        self.failed: tuple[str, int | None] | None = None  # also when the note cannot be written
        self.good = False
        self.ends: list[float] = []
        self.starts = 0
        self.deadline: float | None = None
        self.patience = PATIENCE_SECONDS
        self.free_at = 0.0

    # ---- choosing

    def choose(self, order: tuple[str, int | None]) -> str | None:
        folder, number = order
        nothing = FREE if self.service == "api" else None
        if folder == FREE:
            return nothing
        if order == self.failed:
            return nothing
        if self.service == "api":
            note = read_note()
            if (
                note
                and (note.get("folder"), note.get("number")) == (folder, number)
                # a package that was only too slow is tried again at the next start
                and note.get("lasting", True) is not False
            ):
                say(f"{folder} {number} did not start before (note)")
                return nothing
        problem = package_problem(folder, self.service, self.version)
        if problem:
            say(f"{folder} is not started: {problem}")
            # damage is told at once; made for another version is normal after an update
            if self.service == "api" and not problem.startswith("made for"):
                self.note(folder, number, lasting=True)
            return nothing
        return folder

    def follow(self, order: tuple[str, int | None]) -> None:
        """Another folder or number in `run/current`."""
        at_start = self.order is None
        self.order = order
        self.ends = []
        if self.children and order[0] == self.running:
            self.target = self.running
            return
        target = self.choose(order)
        if self.children and target == self.running:
            self.target = target
            return
        self.stop(STOP_SECONDS[self.service])
        self.target = target
        self.deadline = None
        self.free_at = 0.0
        # the longer wait is the API's only: it alone knows which package was good before
        longer = at_start and self.service == "api" and target != FREE and read_mark() == target
        self.patience = BOOT_PATIENCE_SECONDS if longer else PATIENCE_SECONDS

    # ---- running

    def start(self) -> None:
        if self.target == FREE and time.monotonic() < self.free_at:
            return
        if self.deadline is None:  # a new wait for a right answer
            self.starts = 0
            self.deadline = time.monotonic() + self.patience
            self.patience = PATIENCE_SECONDS
        self.starts += 1
        self.good = False
        self.running = self.target
        say(f"start {self.running}")
        try:
            for line, env in commands(self.service, self.target):
                # its own process group: what it starts itself is ended with it
                self.children.append(subprocess.Popen(line, env=env, start_new_session=True))
        except OSError as exc:
            say(f"{self.running} could not be started: {exc.strerror}")
            self.ended()

    def stop(self, seconds: float) -> None:
        if not self.children:
            return
        for child in self.children:
            if child.poll() is None:
                child.terminate()
        until = time.monotonic() + seconds
        for child in self.children:
            try:
                child.wait(max(0.0, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                say(f"{self.running} did not stop in {seconds:.0f} s: killed")
                child.kill()
                child.wait()
        for child in self.children:
            try:
                os.killpg(child.pid, signal.SIGKILL)  # a training job must not stay behind
            except ProcessLookupError:
                pass
        self.children = []

    def answers(self) -> bool:
        port, path = HEALTH[self.service]
        link = http.client.HTTPConnection("127.0.0.1", port, timeout=ANSWER_SECONDS)
        try:
            link.request("GET", path, headers={"Host": "localhost"})
            reply = link.getresponse()
            body = reply.read(65536)
            if reply.status != 200:
                return False
            if self.service != "api":
                return True
            return json.loads(body)["premium"]["package"] == self.running
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            return False
        finally:
            link.close()

    def answered(self) -> None:
        self.good = True
        say(f"{self.running} answers")
        if self.service == "api":
            if read_mark() != self.running:
                write_file(INBOX / MARK, self.running + "\n")
            remove(INBOX / NOTE)

    def ended(self) -> None:
        """A child is gone and nobody asked for it."""
        codes = [child.poll() for child in self.children]
        self.stop(STOP_SECONDS_WITHOUT_ANSWER)
        if self.stopping or read_current() != self.order:
            return  # a stop of the container or an ordered switch is not counted
        say(f"{self.running} ended ({codes})")
        if self.running == FREE:
            self.free_at = time.monotonic() + FREE_AGAIN_SECONDS
        elif self.good:
            now = time.monotonic()
            self.ends = [at for at in self.ends if now - at < ENDS_WINDOW_SECONDS] + [now]
            self.deadline = None
            if len(self.ends) >= ENDS:
                self.go_back("ended")
        elif self.starts >= STARTS_WITHOUT_ANSWER or time.monotonic() >= self.deadline:
            self.go_back("ended")

    def go_back(self, reason: str) -> None:
        """To the free code (the API), or to waiting (lab and tools)."""
        folder, number = self.order
        say(f"{folder} did not work ({reason}): going back")
        self.failed = self.order
        self.stop(STOP_SECONDS[self.service] if self.good else STOP_SECONDS_WITHOUT_ANSWER)
        self.deadline = None
        self.free_at = 0.0
        self.target = None
        if self.service != "api":
            return
        self.target = FREE
        self.note(folder, number, lasting=not (reason == "timeout" and read_mark() == folder))

    def note(self, folder: str, number: int | None, *, lasting: bool) -> None:
        note = {"folder": folder, "number": number, "reason": "start_api", "lasting": lasting}
        write_file(INBOX / NOTE, json.dumps(note))

    def tick(self) -> None:
        order = read_current()
        if order != self.order:
            self.follow(order)
        if self.stopping or self.target is None:
            return
        if not self.children:
            self.start()
        elif any(child.poll() is not None for child in self.children):
            self.ended()
        elif self.running != FREE and not self.good:
            if self.answers():
                self.answered()
            elif time.monotonic() >= self.deadline:
                self.go_back("timeout")

    def run(self) -> None:
        if self.service == "api":
            note = read_note()
            if note and note.get("lasting") is False:
                remove(INBOX / NOTE)
        while not self.stopping:
            try:
                self.tick()
            except Exception:  # the launcher must not end: the container would start it for ever
                traceback.print_exc()
                time.sleep(5)
            time.sleep(ASK_EVERY_SECONDS)
        self.stop(STOP_SECONDS[self.service])


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in PARTS:
        print("usage: launcher api|lab|tools", file=sys.stderr)
        return 2
    launcher = Launcher(argv[0], os.environ.get("ZEVS_VERSION", "unknown"))

    def stop(*_: object) -> None:
        launcher.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    say(f"{argv[0]} of Zevs {launcher.version}")
    launcher.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
