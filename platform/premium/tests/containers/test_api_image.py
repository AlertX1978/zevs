"""
The launcher with the real free API: the API image (ZPE2E_API_IMAGE, built from
docker/platform-api.Dockerfile) with this worktree's code laid over it, and a package made from that
image's own API code. The launcher's true times.

    ZPE2E=1 python -B -m unittest -v tests.containers.test_api_image
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from tests.containers.harness import (
    API_IMAGE,
    HARDENED,
    HERE,
    PREMIUM_SRC,
    VERSION,
    Stack,
    docker,
    make_package,
    needs_docker,
)

WIRED = "zpe2e-s4-api:wired"
REDIS = os.environ.get("ZPE2E_REDIS_IMAGE", "redis:8.10.2-alpine3.23")
API_SRC = HERE.parents[2] / "api"
DOCKERFILE = f"""FROM {API_IMAGE}
USER 0
COPY zevs_premium /srv/zevs_premium
COPY api /srv/platform_api
USER 10001:10001
CMD ["python", "-m", "zevs_premium.launcher", "api"]
"""
TIMED = (
    "import time, urllib.request as u;"
    "r=u.Request('http://127.0.0.1:8000/api/health',headers={'Host':'localhost'});"
    "s=time.monotonic();u.urlopen(r,timeout=30).read();print(time.monotonic()-s)"
)
# takes connections and never says a word
SILENT = (
    "import socket, time\n"
    "s = socket.create_server(('0.0.0.0', 6379), backlog=256)\n"
    "kept = []\n"
    "while True:\n"
    "    kept.append(s.accept())\n"
)


def setUpModule() -> None:  # noqa: N802
    if os.environ.get("ZPE2E") != "1":
        return
    context = Path(tempfile.mkdtemp(prefix="zpe2e-build-"))
    try:
        shutil.copytree(
            PREMIUM_SRC, context / "zevs_premium", ignore=shutil.ignore_patterns("__py*")
        )
        shutil.copytree(API_SRC, context / "api", ignore=shutil.ignore_patterns("__py*", "tests"))
        (context / "Dockerfile").write_text(DOCKERFILE)
        docker("build", "-q", "--network", "none", "-t", WIRED, str(context), timeout=600)
    finally:
        shutil.rmtree(context, ignore_errors=True)


@needs_docker
class RealApi(unittest.TestCase):
    def setUp(self) -> None:
        self.stack = Stack(WIRED)
        self.addCleanup(self.stack.close)
        self.net = self.stack.network()

    def real_package(self, folder: str) -> None:
        root = self.stack.temp / f"real-{folder}"
        (root / "api").mkdir(parents=True)
        docker("cp", f"{self.stack.helper}:/srv/platform_api", str(root / "api"))
        for cache in root.rglob("__pycache__"):
            shutil.rmtree(cache)
        make_package(root)
        self.stack.install(folder, root)
        self.stack.current(folder, 1)

    def redis(self, how: str) -> None:
        if how == "answers":
            command = [REDIS, "redis-server", "--requirepass", "test-redis-password"]
        elif how == "hangs":
            command = ["--entrypoint", "python", self.stack.image, "-c", SILENT]
        else:
            return
        self.stack._run(
            f"{self.stack.tag}-redis",
            "--pull",
            "never",
            "--network",
            self.net,
            "--network-alias",
            "redis",
            *command,
        )

    def api(self, *options: str) -> str:
        tmpfs = []
        for folder in ("data", "jobs", "catalog", "deployments", "secrets"):
            tmpfs += ["--tmpfs", f"/{folder}:uid=10001,gid=10001,mode=0700"]
        env = {
            "ZEVS_VERSION": VERSION,
            "PLATFORM_PASSWORD": "invented for this test",
            "PLATFORM_SECRET_KEY": "s" * 48,
            "PLATFORM_SECRETS_KEY": "dGVzdC1tYXN0ZXIta2V5LXRlc3QtbWFzdGVyLWtleSE=",
            "REDIS_HOST": "redis",
            "REDIS_PASSWORD": "test-redis-password",
            "INSTRUMENT_SYNC": "false",
        }
        return self.stack._run(
            f"{self.stack.tag}-api",
            *HARDENED,
            "--network",
            self.net,
            "--restart",
            "unless-stopped",
            "--stop-timeout",
            "60",
            *tmpfs,
            "-v",
            f"{self.stack.premium}:/premium:ro",
            "-v",
            f"{self.stack.inbox}:/premium-inbox",
            *[part for name, value in env.items() for part in ("-e", f"{name}={value}")],
            *options,
            self.stack.image,
        )

    def starts(self, redis: str, *options: str) -> None:
        self.real_package("real")
        self.redis(redis)
        start = time.monotonic()
        name = self.api(*options)
        self.stack.wait_log(name, "real answers", 200)
        print(
            f"\nreal API, Redis {redis} {' '.join(options)}: "
            f"good after {time.monotonic() - start:.1f} s"
        )
        self.assertEqual(self.stack.runs(name), "real")
        body = self.stack.health(name)
        took = float(docker("exec", name, "python", "-c", TIMED))
        print(f"the health answer: {took:.2f} s")
        # the launcher waits 5 s for it; Redis may cost at most 1 s of that
        self.assertLess(took, 2.5)
        self.assertEqual(body["premium"]["package"], "real")
        self.assertIsNone(self.stack.note())
        self.assertEqual(self.stack.mark(), "real")
        self.assertEqual(self.stack.logs(name).count("start real"), 1)
        self.assertEqual(self.stack.inspect(name, "{{.RestartCount}}"), "0")

    def test_the_real_api_starts_from_the_package(self) -> None:
        self.starts("answers")

    def test_with_a_quarter_of_a_processor(self) -> None:
        self.starts("answers", "--cpus", "0.25")

    def test_with_redis_stopped(self) -> None:
        self.starts("is stopped")

    def test_with_redis_hanging(self) -> None:
        self.starts("hangs")


if __name__ == "__main__":
    unittest.main()
