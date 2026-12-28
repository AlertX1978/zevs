"""
`platform/web/nginx/start.sh` in the real free web image, with a stand-in API on an internal network.

    ZPE2E=1 python -B -m unittest -v tests.containers.test_web
"""

from __future__ import annotations

import hashlib
import os
import time
import unittest
from pathlib import Path

from tests.containers.harness import (
    HARDENED,
    VERSION,
    Stack,
    docker,
    make_package,
    needs_docker,
)

WEB_IMAGE = os.environ.get("ZPE2E_WEB_IMAGE", "zpe2e-web:base")
REPO = Path(__file__).resolve().parents[4]
START = REPO / "platform" / "web" / "nginx" / "start.sh"
CONF = REPO / "platform" / "web" / "nginx" / "default.conf"
CSP = 'add_header X-Zevs-Test "{}" always;\n'

# Answers `/api/health` as the file /premium/behaviour/api.json says, and only for Host: localhost
# (the real API refuses every other name)
STANDIN_API = """
import json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        how = json.load(open("/premium/behaviour/api.json"))
        if how.get("hang"):
            time.sleep(600)
        ok = self.headers.get("Host") == "localhost"
        body = {"status": "ok", "components": {"node": {"ok": True}},
                "premium": {"package": how["package"], "up_seconds": 5}}
        data = json.dumps(body).encode()
        self.send_response(200 if ok else 403)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

ThreadingHTTPServer(("0.0.0.0", 8000), Health).serve_forever()
"""


def web_files(mark: str) -> dict[str, str]:
    """The web part of a package; `mark` shows which one is served."""
    conf = CONF.read_text(encoding="utf-8")
    conf = conf.replace("root /usr/share/nginx/html;", "root @WEB@/html;")
    conf = conf.replace("include /etc/nginx/csp.conf;", "include @WEB@/csp.conf;")
    files = {
        "default.conf": conf,
        "csp.conf": CSP.format(mark),
        "html/index.html": f"<p>pages of {mark}</p>\n",
    }
    sums = "".join(
        f"{hashlib.sha256(text.encode()).hexdigest()}  {name}\n" for name, text in files.items()
    )
    return {f"web/{name}": text for name, text in (files | {"files.sha256": sums}).items()}


@needs_docker
class Web(unittest.TestCase):
    def setUp(self) -> None:
        self.stack = Stack()
        self.addCleanup(self.stack.close)
        self.net = self.stack.network()
        self.api_says("free")
        self.api = self.stack._run(
            f"{self.stack.tag}-api",
            *HARDENED,
            "--network",
            self.net,
            "--network-alias",
            "platform-api",
            "-v",
            f"{self.stack.premium}:/premium:ro",
            "--entrypoint",
            "python",
            self.stack.image,
            "-c",
            STANDIN_API,
        )

    def api_says(self, package: str, **more: object) -> None:
        self.stack.behave("api", package=package, **more)

    def package(self, folder: str, **facts: str) -> None:
        root = self.stack.temp / f"web-{folder}"
        root.mkdir()
        make_package(root, extra=web_files(folder), **facts)
        self.stack.install(folder, root)

    def web(self) -> str:
        name = self.stack._run(
            f"{self.stack.tag}-web",
            *HARDENED,
            "--network",
            self.net,
            "--restart",
            "unless-stopped",
            "-e",
            f"ZEVS_VERSION={VERSION}",
            "-v",
            f"{self.stack.premium}:/premium:ro",
            "-v",
            f"{START}:/test/start.sh:ro",
            WEB_IMAGE,
            "sh",
            "/test/start.sh",
        )
        self.stack.wait_log(name, "web: pages:", 30)
        self.name = name
        return name

    def get(self, path: str) -> str:
        return docker(
            "exec", self.name, "wget", "-qO-", f"http://127.0.0.1:8080{path}", check=False
        )

    def headers(self) -> str:
        return docker(
            "exec",
            self.name,
            "sh",
            "-c",
            "wget -S -qO /dev/null http://127.0.0.1:8080/ 2>&1",
            check=False,
        )

    def served(self) -> str:
        return self.get("/premium-package.txt").strip()

    def wait_served(self, folder: str, seconds: float = 15) -> float:
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            if self.served() == folder:
                return time.monotonic() - start
            time.sleep(0.3)
        raise AssertionError(
            f"not {folder} within {seconds} s\n{self.stack.logs(self.name)[-3000:]}"
        )

    def assert_pages(self, folder: str) -> None:
        page = self.get("/")
        if folder == "free":
            self.assertNotIn("pages of", page)
            self.assertIn("Zevs Strategy Lab and Trader", page)
            self.assertNotIn("X-Zevs-Test", self.headers())
        else:
            self.assertIn(f"pages of {folder}", page)
            self.assertIn(f"X-Zevs-Test: {folder}", self.headers())
        self.assertEqual(self.served(), folder)
        self.assertEqual(self.stack.inspect(self.name, "{{.RestartCount}}"), "0")

    # ---------------------------------------------------------------------------------------------

    def test_the_pages_follow_the_api_there_and_back(self) -> None:
        self.package("alpha")
        self.web()
        self.assert_pages("free")
        self.api_says("alpha")
        self.wait_served("alpha")
        self.assert_pages("alpha")
        self.api_says("free")
        self.wait_served("free")
        self.assert_pages("free")
        start = time.monotonic()
        docker("stop", self.name)
        self.assertLess(time.monotonic() - start, 8)

    def test_damaged_pages_are_never_served(self) -> None:
        self.package("good")
        self.package("bad")
        self.stack.sh("echo changed >> /premium/packages/bad/web/html/index.html")
        self.web()
        self.api_says("bad")
        self.stack.wait_log(self.name, "bad is refused", 15)
        self.assert_pages("free")
        time.sleep(6)
        self.assertEqual(self.stack.logs(self.name).count("bad is refused"), 1, "asked once")
        self.api_says("good")
        self.wait_served("good")
        self.api_says("bad")  # from a good package to a damaged one: the free pages
        self.wait_served("free")
        self.assert_pages("free")

    def test_pages_of_another_free_version_or_broken_conf_are_refused(self) -> None:
        self.package("old", version="1.0.9")
        root = self.stack.temp / "web-broken"
        root.mkdir()
        files = web_files("broken")
        files["web/default.conf"] = "server { this is not nginx }\n"
        files["web/files.sha256"] = "".join(
            f"{hashlib.sha256(files[f'web/{name}'].encode()).hexdigest()}  {name}\n"
            for name in ("default.conf", "csp.conf", "html/index.html")
        )
        make_package(root, extra=files)
        self.stack.install("broken", root)
        self.web()
        for folder in ("old", "broken", "nothing-here"):
            self.api_says(folder)
            self.stack.wait_log(self.name, f"{folder} is refused", 15)
            self.assert_pages("free")

    def test_no_answer_changes_nothing(self) -> None:
        self.package("alpha")
        self.web()
        self.api_says("alpha")
        self.wait_served("alpha")
        self.api_says("alpha", hang=True)
        time.sleep(10)
        self.assert_pages("alpha")
        docker("stop", "-t", "1", self.api)
        time.sleep(8)
        self.assert_pages("alpha")

    def test_the_folder_of_run_current_is_served_while_the_api_starts(self) -> None:
        self.package("alpha")
        self.stack.current("alpha", 1)
        docker("stop", "-t", "1", self.api)
        self.web()
        self.assert_pages("alpha")


if __name__ == "__main__":
    unittest.main()
