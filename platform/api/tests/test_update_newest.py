"""
`python -m platform_api.update_check newest`, which **Update now** on Windows asks. The shop is a
stand-in: a mock, and for the whole way a server on 127.0.0.1. No test reaches the network.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from zevs_premium import keys

from platform_api import update_check

from .helpers import setUpModule  # noqa: F401 - the socket guard
from .test_update_check import CONTRACT, RELEASE_KEYS, Shop

SEED = bytes.fromhex(CONTRACT["keys"]["release"]["seed_hex"])
PRIVATE = Ed25519PrivateKey.from_private_bytes(SEED)
DIGEST = "0123456789abcdef" * 4
SIZE = 20_340_224
LINE = f"zevs-update 1 version=1.2.0 size={SIZE} sha256={DIGEST}"


def signed(fields: dict) -> dict:
    raw = json.dumps(fields).encode()
    return {
        "manifest": base64.b64encode(raw).decode(),
        "signature": base64.b64encode(PRIVATE.sign(raw)).decode(),
    }


def manifest(kind: str, **changes: object) -> dict:
    fields = {
        "format": 1,
        "product": "zevs-premium",
        "edition": "free",
        "version": "1.2.0",
        "channel": "stable",
        "kind": kind,
        "platform": "windows" if kind == "setup" else "any",
        "file": "Zevs-Setup-1.2.0.exe" if kind == "setup" else "zevs-1.2.0.zip",
        "size": SIZE,
        "sha256": DIGEST,
    } | changes
    return {name: value for name, value in fields.items() if value is not None}


def answer(**setup_changes: object) -> bytes:
    body = {"format": 1, "zip": signed(manifest("zip"))}
    body["setup"] = signed(manifest("setup", **setup_changes))
    return json.dumps(body).encode()


class Asked(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patched = mock.patch.object(keys, "release_keys", lambda env=None: RELEASE_KEYS)
        patched.start()
        self.addCleanup(patched.stop)

    async def ask(self, shop: Shop) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await update_check.newest(shop)
        return code, out.getvalue()

    async def nothing(self, shop: Shop) -> None:
        code, out = await self.ask(shop)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")

    async def test_one_line(self) -> None:
        shop = Shop(answer())
        self.assertEqual(await self.ask(shop), (0, LINE + "\n"))
        self.assertEqual(str(shop.asked[0].url), "https://zevs.app/download/latest.json")

    async def test_every_case_of_the_contract(self) -> None:
        # the contract's setup files are smaller than any real one, so the line never comes
        for case in CONTRACT["accept"] + CONTRACT["refuse"]:
            with self.subTest(case["name"]):
                await self.nothing(Shop(case["body"].encode()))

    async def test_the_cases_of_the_contract_with_a_setup_file_of_a_real_size(self) -> None:
        with mock.patch.object(update_check, "SETUP_SIZE", (1, 100 * 1024 * 1024)):
            for case in CONTRACT["accept"]:
                with self.subTest(case["name"]):
                    code, out = await self.ask(Shop(case["body"].encode()))
                    release = case["release"]
                    if release["setup"]:
                        self.assertEqual(code, 0)
                        self.assertIn(f"version={release['version']} ", out)
                    else:
                        self.assertEqual((code != 0, out), (True, ""))
            for case in CONTRACT["refuse"]:
                with self.subTest(case["name"]):
                    await self.nothing(Shop(case["body"].encode()))

    async def test_a_setup_manifest_that_does_not_count(self) -> None:
        cases = {
            "another file name": {"file": "Zevs-Setup-1.3.0.exe"},
            "a path as file": {"file": "../Zevs-Setup-1.2.0.exe"},
            "no file": {"file": None},
            "another platform": {"platform": "linux"},
            "no platform": {"platform": None},
            "no size": {"size": None},
            "nothing": {"size": 0},
            "too small": {"size": 1024 * 1024 - 1},
            "too large": {"size": 100 * 1024 * 1024 + 1},
            "a size as text": {"size": str(SIZE)},
            "a size with a point": {"size": float(SIZE)},
            "no sum": {"sha256": None},
            "a short sum": {"sha256": DIGEST[:-1]},
            "capital letters": {"sha256": DIGEST.upper()},
            "a sum with more": {"sha256": DIGEST + "\n"},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                await self.nothing(Shop(answer(**changes)))
        for size in (1024 * 1024, 100 * 1024 * 1024):
            self.assertEqual((await self.ask(Shop(answer(size=size))))[0], 0)

    async def test_no_setup_file_404_and_other_answers(self) -> None:
        only_zip = json.dumps({"format": 1, "zip": signed(manifest("zip"))}).encode()
        await self.nothing(Shop(only_zip))
        for status in (404, 302, 500):
            await self.nothing(Shop(answer(), status))


class Handler(BaseHTTPRequestHandler):
    body = b""

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args: object) -> None:
        pass


class TheCommand(unittest.TestCase):
    """As update.ps1 starts it, in a process of its own, against a shop on this computer."""

    def run_command(self, *arguments: str, body: bytes = b"") -> subprocess.CompletedProcess:
        Handler.body = body or answer()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = os.environ | {
            keys.TEST_SHOP_URL: f"http://127.0.0.1:{server.server_port}",
            keys.TEST_RELEASE_KEY: CONTRACT["keys"]["release"]["public_base64"],
            "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
            "NO_PROXY": "127.0.0.1",
        }
        return subprocess.run(
            [sys.executable, "-m", "platform_api.update_check", *arguments],
            capture_output=True,
            text=True,
            env=env,
            cwd=Path(update_check.__file__).parents[1],
            timeout=60,
        )

    def test_one_line_and_nothing_else(self) -> None:
        done = self.run_command("newest")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, LINE + "\n", ""))

    def test_an_answer_that_does_not_count(self) -> None:
        done = self.run_command("newest", body=b"<html>")
        self.assertEqual((done.returncode != 0, done.stdout), (True, ""))

    def test_no_other_command(self) -> None:
        for arguments in ((), ("newest", "x"), ("oldest",)):
            done = self.run_command(*arguments)
            self.assertEqual((done.returncode, done.stdout), (2, ""), arguments)
