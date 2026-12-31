"""Docker for the launcher tests: volumes, a helper that writes into them, stand-in packages."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREMIUM_SRC = HERE.parents[1] / "zevs_premium"
STANDIN = HERE / "standin"
API_IMAGE = os.environ.get("ZPE2E_API_IMAGE", "zpe2e-free-api:base")
VERSION = (HERE.parents[3] / "VERSION").read_text(encoding="ascii").strip()
HARDENED = [
    "--pull",
    "never",
    "--read-only",
    "--tmpfs",
    "/tmp",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges:true",
    "--init",
]

needs_docker = unittest.skipUnless(os.environ.get("ZPE2E") == "1", "needs Docker (ZPE2E=1)")


def docker(*args: str, check: bool = True, timeout: float = 120) -> str:
    env = os.environ | {"MSYS_NO_PATHCONV": "1"}
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, env=env
    )
    if check and done.returncode:
        raise AssertionError(f"docker {' '.join(args[:3])}: {done.stderr.strip()}")
    return done.stdout + (done.stderr if args[0] == "logs" else "")


def make_package(
    root: Path, *, version: str = VERSION, python: str = "3.13", extra: dict | None = None
) -> None:
    """Write PACKAGE.json over the files of `root`."""
    for name, text in (extra or {}).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != "PACKAGE.json" and "__pycache__" not in path.parts:
            data = path.read_bytes()
            files.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
    package = {
        "format": 1,
        "product": "zevs-premium",
        "version": f"{version}.1",
        "fits": version,
        "python": python,
        "files": files,
    }
    (root / "PACKAGE.json").write_bytes(json.dumps(package).encode())


class Stack:
    """The volumes of one test and everything started on them."""

    def __init__(self, image: str = API_IMAGE, *, small_inbox: bool = False) -> None:
        self.image = image
        self.tag = f"zpe2e-{uuid.uuid4().hex[:8]}"
        self.premium, self.inbox = f"{self.tag}-premium", f"{self.tag}-inbox"
        self.helper = f"{self.tag}-helper"
        self.containers: list[str] = []
        self.networks: list[str] = []
        self.temp = Path(tempfile.mkdtemp(prefix="zpe2e-"))
        docker("volume", "create", self.premium)
        options = []
        if small_inbox:
            options = ["--opt", "type=tmpfs", "--opt", "device=tmpfs", "--opt", "o=size=64k"]
        docker("volume", "create", *options, self.inbox)
        self._run(
            self.helper,
            "--network",
            "none",
            "--user",
            "0",
            "--pull",
            "never",
            "-v",
            f"{self.premium}:/premium",
            "-v",
            f"{self.inbox}:/premium-inbox",
            "--entrypoint",
            "sleep",
            self.image,
            "3600",
        )
        self.sh(
            "mkdir -p /premium/run /premium/packages /premium/behaviour &&"
            " chmod 0755 /premium /premium/run /premium/packages /premium/behaviour &&"
            " chown 10001:10001 /premium-inbox && chmod 0750 /premium-inbox"
        )

    def close(self) -> None:
        for name in self.containers:
            docker("rm", "-f", "-v", name, check=False)
        for name in (self.premium, self.inbox):
            docker("volume", "rm", "-f", name, check=False)
        for name in self.networks:
            docker("network", "rm", name, check=False)
        shutil.rmtree(self.temp, ignore_errors=True)

    def _run(self, name: str, *args: str) -> str:
        self.containers.append(name)
        docker("run", "-d", "--name", name, *args)
        return name

    def network(self) -> str:
        name = f"{self.tag}-net"
        if name not in self.networks:
            docker("network", "create", "--internal", name)
            self.networks.append(name)
        return name

    def sh(self, script: str) -> str:
        return docker("exec", self.helper, "sh", "-c", script)

    def put(self, path: str, text: str) -> None:
        local = self.temp / "put"
        local.write_bytes(text.encode())
        docker("cp", str(local), f"{self.helper}:{path}.new")
        self.sh(f"chmod 0644 '{path}.new' && mv '{path}.new' '{path}'")

    def current(self, folder: str, number: int) -> None:
        self.put("/premium/run/current", f"{folder} {number}\n")

    def behave(self, folder: str, **values: object) -> None:
        """How the stand-in of a folder behaves at its next start."""
        self.put(f"/premium/behaviour/{folder}.json", json.dumps(values))

    def note(self) -> dict | None:
        text = self.sh("cat /premium-inbox/fallback.json 2>/dev/null || true")
        return json.loads(text) if text.strip() else None

    def mark(self) -> str:
        return self.sh("cat /premium-inbox/was-good 2>/dev/null || true").strip()

    def install(self, folder: str, source: Path) -> None:
        docker("cp", str(source), f"{self.helper}:/premium/packages/{folder}")
        self.sh(f"chmod -R a+rX /premium/packages/{folder}")

    def package(self, folder: str, *, extra: dict | None = None, **facts: str) -> None:
        """A package whose API is the stand-in, with one library of its own."""
        root = self.temp / f"package-{folder}"
        shutil.rmtree(root, ignore_errors=True)
        shutil.copytree(STANDIN / "api", root / "api", ignore=shutil.ignore_patterns("__py*"))
        make_package(
            root,
            extra={"site/common/zt_lib.py": 'WHERE = "package"\n'} | (extra or {}),
            **facts,
        )
        self.install(folder, root)

    # ---- the launcher -------------------------------------------------------------------------

    def launcher(
        self,
        service: str = "api",
        *,
        options: tuple[str, ...] = (),
        network: str = "none",
        code: Path = PREMIUM_SRC,
        standin: bool = True,
        **timing: float,
    ) -> str:
        """Start a launcher container. `timing` replaces constants of the launcher."""
        name = f"{self.tag}-{service}-{len(self.containers)}"
        mounts = [
            f"{self.premium}:/premium:ro",
            f"{code}:/srv/zevs_premium:ro",
            f"{HERE / 'run_launcher.py'}:/test/run_launcher.py:ro",
        ]
        if service == "api":
            mounts.append(f"{self.inbox}:/premium-inbox")
        if standin:
            mounts += [
                f"{STANDIN / 'api' / 'platform_api'}:/srv/platform_api:ro",
                f"{STANDIN / 'zt_lib.py'}:/srv/zt_lib.py:ro",
            ]
        volumes = [part for mount in mounts for part in ("-v", mount)]
        return self._run(
            name,
            *HARDENED,
            "--network",
            network,
            "--restart",
            "unless-stopped",
            "--stop-timeout",
            "60",
            "-e",
            f"ZEVS_VERSION={VERSION}",
            "-e",
            f"LAUNCHER_TEST={json.dumps(timing)}",
            *volumes,
            *options,
            self.image,
            "python",
            "/test/run_launcher.py",
            service,
        )

    def health(self, name: str, port: int = 8000, path: str = "/api/health") -> dict | None:
        code = (
            "import urllib.request as u;"
            f"r=u.Request('http://127.0.0.1:{port}{path}',headers={{'Host':'localhost'}});"
            "print(u.urlopen(r,timeout=8).read().decode())"
        )
        out = docker("exec", name, "python", "-c", code, check=False)
        try:
            return json.loads(out)
        except ValueError:
            return None

    def runs(self, name: str) -> str | None:
        body = self.health(name)
        return body["premium"]["package"] if body and "premium" in body else None

    def wait_runs(self, name: str, folder: str, seconds: float = 60) -> float:
        """Wait until the API answers from `folder`; how long it took."""
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            if self.runs(name) == folder:
                return time.monotonic() - start
            time.sleep(0.3)
        raise AssertionError(f"not {folder} within {seconds} s\n{self.logs(name)[-3000:]}")

    def wait_log(self, name: str, text: str, seconds: float = 60, count: int = 1) -> None:
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            if self.logs(name).count(text) >= count:
                return
            time.sleep(0.3)
        raise AssertionError(f"no {text!r} within {seconds} s\n{self.logs(name)[-3000:]}")

    def logs(self, name: str) -> str:
        return docker("logs", name, check=False)

    def seconds_between(self, name: str, first: str, second: str) -> float:
        """Time between the first log lines that hold these texts, by Docker's own clock."""
        lines = docker("logs", "-t", name, check=False).splitlines()

        def at(text: str) -> datetime:
            line = next(line for line in lines if text in line)
            return datetime.fromisoformat(line.split()[0][:26].rstrip("Z"))

        return (at(second) - at(first)).total_seconds()

    def inspect(self, name: str, what: str) -> str:
        return docker("inspect", "--format", what, name).strip()


class DockerTest(unittest.TestCase):
    small_inbox = False

    def setUp(self) -> None:
        self.stack = Stack(small_inbox=self.small_inbox)
        self.addCleanup(self.stack.close)
        self.started: list[str] = []

    def launcher(self, *args, **kwargs) -> str:
        name = self.stack.launcher(*args, **kwargs)
        self.started.append(name)
        return name

    def tearDown(self) -> None:
        # Docker never had to start a container again: the launcher stays alive
        for name in self.started:
            self.assertEqual(self.stack.inspect(name, "{{.RestartCount}}"), "0", name)
            self.assertNotIn(
                'Traceback (most recent call last):\n  File "/srv/zevs_premium',
                self.stack.logs(name),
            )


def main() -> None:
    unittest.main(argv=sys.argv)
