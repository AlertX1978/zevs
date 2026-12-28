"""
The setup file gets the newest version first (Ed25519.cs, Newest.cs, NewestForm.cs). The classes are run through
the test front end against a stand-in for zevs.app on 127.0.0.1; the "newer setup file" is a small stand-in that
says how it was started. Nothing is installed, no registry entry is written and nothing leaves this computer.

Needs Windows, its C# compiler and the package "cryptography"; skipped elsewhere.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.test_setup import (
    CONTRACT,
    SOURCES,
    TEST_KEYS,
    WINDOWS,
    Built,
    build_setup,
    release,
    sha,
)

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
except ImportError:
    Ed25519PrivateKey = None

NEEDED = WINDOWS and Ed25519PrivateKey is not None
KEYS = ";".join(TEST_KEYS)

# RFC 8032, 7.1: public key, message, signature
RFC = (
    (
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46b"
        "d25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c"
        "387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc659"
        "4a7c15e9716ed28dc027beceea1ec40a",
    ),
    (
        "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
        hashlib.sha512(b"abc").hexdigest(),
        "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b58909351fc9ac90b3ecfdfbc7c66431e030"
        "3dca179c138ac17ad9bef1177331a704",
    ),
)
ORDER = 2**252 + 27742317777372353535851937790883648493
PRIME = 2**255 - 19


def private(name: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(CONTRACT["keys"][name]["seed_hex"]))


def pair(fields: dict, key: str = "release") -> dict:
    raw = json.dumps(fields).encode()
    return {
        "manifest": base64.b64encode(raw).decode(),
        "signature": base64.b64encode(private(key).sign(raw)).decode(),
    }


def manifest(version: str, kind: str, **more) -> dict:
    fields = {
        "format": 1,
        "product": "zevs-premium",
        "edition": "free",
        "version": version,
        "channel": "stable",
        "kind": kind,
    }
    return {**fields, **more}


def answer(version: str, data: bytes | None = None, key: str = "release", **setup) -> bytes:
    """latest.json; `setup` changes fields of the setup manifest."""
    body = {"format": 1, "zip": pair(manifest(version, "zip"), key)}
    if data is not None:
        fields = manifest(
            version,
            "setup",
            file=f"Zevs-Setup-{version}.exe",
            platform="windows",
            size=len(data),
            sha256=sha(data),
        )
        body["setup"] = pair({**fields, **setup}, key)
    return json.dumps(body).encode()


class Shop:
    """zevs.app on 127.0.0.1. Each path has a list of answers; the last one stays."""

    def __init__(self) -> None:
        self.answers: dict[str, list] = {}
        self.seen: list[tuple[str, dict]] = []
        shop = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                shop.seen.append((self.path, dict(self.headers)))
                queue = shop.answers.get(self.path) or [{"status": 404}]
                reply = queue.pop(0) if len(queue) > 1 else queue[0]
                try:
                    shop.reply(self, reply)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def reply(handler: BaseHTTPRequestHandler, reply: dict) -> None:
        time.sleep(reply.get("wait", 0))
        body = reply.get("body", b"")
        handler.send_response(reply.get("status", 200))
        for name, value in reply.get("headers", {}).items():
            handler.send_header(name, value)
        announced = reply.get("announced", len(body))
        if announced >= 0:
            handler.send_header("Content-Length", str(announced))
        handler.end_headers()
        step = reply.get("step", 65536)
        for at in range(0, len(body), step):
            handler.wfile.write(body[at : at + step])
            handler.wfile.flush()
            time.sleep(reply.get("pause", 0))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# the newer setup file: says how it was started and whether the place of "Zevs Setup" is free
STAND_IN = r"""
using System;
using System.IO;
using System.Threading;
class Setup
{
    static int Main(string[] args)
    {
        bool first;
        using (Mutex one = new Mutex(true, Environment.GetEnvironmentVariable("ZEVS_TEST_MUTEX"), out first))
            File.WriteAllText(Environment.GetEnvironmentVariable("ZEVS_TEST_SAID"), String.Join("\n", args)
                + "\nalone=" + first + "\nagreed=" + Environment.GetEnvironmentVariable("ZEVS_UPDATE_AGREED")
                + "\ncwd=" + Environment.CurrentDirectory);
        return 7;
    }
}
"""


@unittest.skipUnless(NEEDED, "needs Windows, its C# compiler and cryptography")
class TestEd25519(Built):
    def both(self, cases: list[tuple[bytes, bytes, bytes]]) -> list[bool]:
        """(key, signature, message) judged by the setup file."""
        temp = self.folder()
        lines = (" ".join(part.hex() or "-" for part in case) for case in cases)
        (temp / "cases.txt").write_text("\n".join(lines) + "\n")
        return [line == "1" for line in self.ask("verify", file=str(temp / "cases.txt"))]

    @staticmethod
    def library(key: bytes, signature: bytes, message: bytes) -> bool:
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(signature, message)
        except (InvalidSignature, ValueError):
            return False
        return True

    def test_the_values_of_the_rfc(self) -> None:
        cases = [(bytes.fromhex(k), bytes.fromhex(s), bytes.fromhex(m)) for k, m, s in RFC]
        for case in cases:
            self.assertTrue(self.library(*case), "a value of the RFC is typed wrong here")
        self.assertEqual(self.both(cases), [True] * len(cases))

    def test_the_same_word_as_cryptography_on_many_right_and_changed_signatures(self) -> None:
        random.seed(8032)
        cases = []
        for number in range(1500):
            key = Ed25519PrivateKey.from_private_bytes(random.randbytes(32))
            message = random.randbytes(random.randrange(0, 200))
            parts = [key.public_key().public_bytes_raw(), key.sign(message), message]
            change = number % 3
            if change == 1:  # one bit of the signature, the key or the message
                which = random.randrange(3)
                if not parts[which]:
                    which = 1
                changed = bytearray(parts[which])
                changed[random.randrange(len(changed))] ^= 1 << random.randrange(8)
                parts[which] = bytes(changed)
            elif change == 2 and number % 2:  # made up altogether
                parts[1] = random.randbytes(64)
            cases.append(tuple(parts))
        expected = [self.library(*case) for case in cases]
        self.assertGreater(expected.count(True), 500)
        self.assertGreater(expected.count(False), 500)
        found = self.both(cases)
        self.assertEqual(len(found), len(expected))
        self.assertEqual([n for n, (a, b) in enumerate(zip(found, expected)) if a != b], [])

    def test_a_key_spelled_a_second_way_is_not_used(self) -> None:
        # y below 19 can also be written as y + p; y = 3 is a point of large order
        keys = [y.to_bytes(32, "little").hex() for y in (3, PRIME + 3)]
        self.assertEqual(self.ask("usable", keys=" ".join(keys)), ["True", "False"])

    def test_what_is_refused_on_purpose(self) -> None:
        key = private("release")
        public = key.public_key().public_bytes_raw()
        right = key.sign(b"message")
        s = int.from_bytes(right[32:], "little")
        neutral = (1).to_bytes(32, "little")
        order_two = (PRIME - 1).to_bytes(32, "little")
        # a key of small order with R = neutral and S = 0 would sign every message
        anything = neutral + bytes(32)
        self.assertEqual(
            self.both(
                [
                    (public, right, b"message"),
                    # S not below the group order
                    (public, right[:32] + (s + ORDER).to_bytes(32, "little"), b"message"),
                    (public, right[:63], b"message"),
                    (public, right + b"\0", b"message"),
                    (public[:31], right, b"message"),
                    (public + b"\0", right, b"message"),
                    (neutral, anything, b"anything"),
                    (order_two, anything, b"ab"),
                    (bytes(32), anything, b"anything"),
                    # y not below the prime: the neutral point spelled a second way
                    ((PRIME + 1).to_bytes(32, "little"), anything, b"anything"),
                ]
            ),
            [True] + [False] * 9,
        )


@unittest.skipUnless(NEEDED, "needs Windows, its C# compiler and cryptography")
class TestTheAnswer(Built):
    FILE = bytes(2 * 1024 * 1024)

    def read(self, body: bytes, own: str = "1.1.0") -> list[str]:
        return self.ask("answer", body=base64.b64encode(body).decode(), keys=KEYS, own=own)

    def test_all_cases_of_the_contract(self) -> None:
        for case in CONTRACT["accept"]:
            with self.subTest(case["name"]):
                out = self.read(case["body"].encode(), CONTRACT["own_version"])
                release = case["release"]
                self.assertEqual(out[0], f"release {release['version']} {release['setup']}", out)
                self.assertEqual(out[1], f"newer {case['notice']}")
                # the made-up setup files of the contract are too small to be fetched
                self.assertEqual(out[2], "refused setup")
        for case in CONTRACT["refuse"]:
            with self.subTest(case["name"]):
                self.assertEqual(self.read(case["body"].encode()), [f"refused {case['refuse']}"])

    def test_what_can_be_fetched(self) -> None:
        out = self.read(answer("1.2.0", self.FILE))
        self.assertEqual(out[2], f"offer 1.2.0 {len(self.FILE)} {sha(self.FILE)}")
        spare = self.read(answer("1.2.0", self.FILE, key="release_spare"))
        self.assertEqual(spare[2], out[2])

    def test_a_setup_file_that_is_not_what_it_must_be(self) -> None:
        for changes in (
            dict(file="Zevs-Setup-1.3.0.exe"),
            dict(file="..\\evil.exe"),
            dict(platform="linux"),
            dict(size=1024 * 1024 - 1),
            dict(size=100 * 1024 * 1024 + 1),
            dict(size="2097152"),
            dict(size=2097152.5),
            dict(sha256="A" * 64),
            dict(sha256="ab"),
        ):
            with self.subTest(**changes):
                self.assertEqual(
                    self.read(answer("1.2.0", self.FILE, **changes))[-1], "refused setup"
                )

    def test_a_wrong_key_edition_product_or_shape(self) -> None:
        self.assertEqual(self.read(answer("1.2.0", key="foreign")), ["refused signature"])
        for changes, reason in ((dict(edition="premium"), "format"), (dict(format=1.0), "format")):
            body = {"format": 1, "zip": pair({**manifest("1.2.0", "zip"), **changes})}
            self.assertEqual(self.read(json.dumps(body).encode()), [f"refused {reason}"])
        good = pair(manifest("1.2.0", "zip"))
        for bad, reason in (
            ({**good, "manifest": " " + good["manifest"]}, "encoding"),
            ({**good, "signature": 7}, "encoding"),
            ([good], "format"),
        ):
            body = json.dumps({"format": 1, "zip": bad}).encode()
            self.assertEqual(self.read(body), [f"refused {reason}"])
        for body in (b"\xff", b"[" * 5000, b"null", b"{}"):
            self.assertEqual(self.read(body), ["refused format"], body[:10])


class Stand(Built):
    """The whole window against the stand-in shop."""

    built: bytes | None = None

    def setUp(self) -> None:
        self.shop = Shop()
        self.addCleanup(self.shop.close)
        self.temp = self.folder()
        self.fetch = self.temp / "fetch"
        self.fetch.mkdir()
        self.said = self.temp / "said.txt"
        self.mutex = "Local\\ZevsSetupTest-" + uuid.uuid4().hex

    @classmethod
    def newer_setup(cls) -> bytes:
        if "stand-in" not in Built.cache:
            folder = Path(Built.out.name, "stand-in")
            folder.mkdir()
            (folder / "s.cs").write_text(STAND_IN, encoding="utf-8")
            subprocess.run(
                [str(build_setup.CSC), "/nologo", "/out:s.exe", "s.cs"], cwd=folder, check=True
            )
            # larger than the smallest setup file that counts
            data = (folder / "s.exe").read_bytes()
            (folder / "big.exe").write_bytes(data + bytes(3 * 1024 * 1024 // 2 - len(data)))
            Built.cache["stand-in"] = folder / "big.exe"
        return Built.cache["stand-in"].read_bytes()

    def publish(self, version: str = "1.2.0", listed: bytes | None = None, **file) -> None:
        data = self.newer_setup()
        listed = data if listed is None else listed
        self.shop.answers["/download/latest.json"] = [{"body": answer(version, listed)}]
        path = f"/download/{version}/Zevs-Setup-{version}.exe"
        self.shop.answers[path] = [{"body": data, **file}]

    def run_window(self, commandline: list[str] | None = None, **more: str) -> list[str]:
        values = dict(
            shop=self.shop.address,
            own="1.1.0",
            keys=KEYS,
            fetch=str(self.fetch),
            commandline="\n".join(commandline or []),
            mutex=self.mutex,
        )
        os.environ["ZEVS_TEST_SAID"] = str(self.said)
        os.environ["ZEVS_TEST_MUTEX"] = self.mutex
        try:
            return self.ask("newest", self.temp, **{**values, **more})
        finally:
            del os.environ["ZEVS_TEST_SAID"], os.environ["ZEVS_TEST_MUTEX"]

    def failed(self, words: str, **more: str) -> list[str]:
        out = self.run_window(clicks="close", **more)
        text = "\n".join(out)
        self.assertIn(
            "status Setup could not get the newest version from zevs.app.  " + words, text
        )
        self.assertIn("choice Cancelled", out)
        self.assertFalse(self.said.exists(), "nothing was started")
        self.assertEqual(out[-1], "folders 0", text)
        self.assertEqual(list(self.fetch.iterdir()), [])
        return out


@unittest.skipUnless(NEEDED, "needs Windows, its C# compiler and cryptography")
class TestTheWindow(Stand):
    def test_the_newest_already(self) -> None:
        for version in ("1.1.0", "1.0.9", "1.1"):
            with self.subTest(version):
                self.publish(version)
                out = self.run_window()
                self.assertIn("status Looking for the newest version of Zevs...", out)
                self.assertIn("choice ThisFile", out)
                self.assertFalse(self.said.exists())
        self.assertEqual({path for path, _ in self.shop.seen}, {"/download/latest.json"})

    def test_it_sends_nothing_but_the_request(self) -> None:
        self.publish()
        self.run_window()
        for path, headers in self.shop.seen:
            names = {name.lower() for name in headers}
            self.assertEqual(
                names - {"host", "user-agent", "accept", "accept-encoding", "connection"}, set()
            )
            self.assertEqual(headers["User-Agent"], "Zevs")
            self.assertNotIn("?", path)

    def test_a_newer_one_is_fetched_started_and_cleaned_up(self) -> None:
        self.publish("1.10.0")
        os.environ["ZEVS_UPDATE_AGREED"] = "none"
        self.addCleanup(os.environ.pop, "ZEVS_UPDATE_AGREED", None)
        folder = f"{self.temp}\\Some where\\Zevs ü\\"
        out = self.run_window(["/update", f"/folder={folder}"], own="1.9.0", tamper="yes")
        for word in ("write", "delete", "rename", "folder"):
            self.assertIn(f"{word} refused", out)
        self.assertIn("choice HandedOver", out)
        self.assertIn("exit 7", out)
        self.assertIn("place True", out)
        self.assertIn("second False", out)
        self.assertEqual(out[-1], "folders 0")
        said = self.said.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            said[:5],
            [
                "/update",
                f"/folder={folder}",
                "/fetched",
                "alone=True",
                "agreed=none",
            ],
        )
        self.assertEqual(Path(said[5][4:]).parent, self.fetch)

    def test_without_arguments_only_the_mark_is_given(self) -> None:
        self.publish()
        self.run_window()
        self.assertEqual(
            self.said.read_text(encoding="utf-8").splitlines()[0:2], ["/fetched", "alone=True"]
        )

    def test_leftovers_of_an_earlier_run_are_removed(self) -> None:
        old = self.fetch / ("zevs-newest-" + "0" * 32)
        old.mkdir()
        (old / "Zevs-Setup-1.0.5.exe").write_bytes(b"old")
        other = self.fetch / "zevs-newest-mine"
        other.mkdir()
        self.publish("1.1.0")
        self.run_window()
        self.assertFalse(old.exists())
        self.assertTrue(other.exists())

    def test_no_answer(self) -> None:
        self.failed("zevs.app did not answer.", shop="http://127.0.0.1:9")

    def test_an_answer_that_comes_too_late(self) -> None:
        self.publish()
        self.shop.answers["/download/latest.json"][0]["wait"] = 4
        self.failed("zevs.app did not answer.", seconds="1")

    def test_an_answer_that_trickles(self) -> None:
        self.publish()
        self.shop.answers["/download/latest.json"][0].update(step=20, pause=0.5)
        started = time.monotonic()
        self.failed("zevs.app did not answer.", seconds="2")
        self.assertLess(time.monotonic() - started, 15)

    def test_a_redirect_is_not_followed(self) -> None:
        self.publish()
        self.shop.answers["/elsewhere"] = self.shop.answers["/download/latest.json"]
        self.shop.answers["/download/latest.json"] = [
            {"status": 302, "headers": {"Location": "/elsewhere"}}
        ]
        self.failed("zevs.app did not give the expected answer.")
        self.assertNotIn("/elsewhere", [path for path, _ in self.shop.seen])

    def test_nothing_published_and_other_answers(self) -> None:
        self.shop.answers["/download/latest.json"] = [{"status": 404}]
        self.failed("zevs.app names no published version.")
        self.shop.answers["/download/latest.json"] = [{"status": 500}]
        self.failed("zevs.app did not give the expected answer.")

    def test_an_answer_that_is_not_genuine(self) -> None:
        for body in (answer("1.2.0", self.newer_setup(), key="foreign"), b"x" * 70000, b"<html>"):
            self.shop.answers["/download/latest.json"] = [{"body": body}]
            self.failed("The answer of zevs.app is not genuine or cannot be read.")

    def test_a_newer_version_without_a_setup_file(self) -> None:
        self.shop.answers["/download/latest.json"] = [{"body": answer("1.2.0")}]
        self.failed("zevs.app has no Windows setup file of version 1.2.0 yet.")

    def test_a_file_that_is_not_the_signed_one(self) -> None:
        data = self.newer_setup()
        signed = "The downloaded file is not the one that was signed."
        for name, file in (
            ("longer, announced", dict(body=data + b"x")),
            ("longer, not announced", dict(body=data + b"x", announced=-1)),
            ("shorter, announced", dict(body=data[:-1])),
            ("shorter, not announced", dict(body=data[:-1], announced=-1)),
            ("another content", dict(body=data[:-1] + b"x")),
        ):
            with self.subTest(name):
                self.publish(**file)
                self.failed(signed)

    def test_a_download_that_breaks_off_or_is_not_given(self) -> None:
        data = self.newer_setup()
        self.publish(body=data[:100000], announced=len(data))
        out = self.run_window(clicks="close")
        self.assertTrue(
            any("broke off" in line or "not the one that was signed" in line for line in out), out
        )
        self.assertFalse(self.said.exists())
        self.assertEqual(out[-1], "folders 0")
        for file in (dict(status=404), dict(status=302, headers={"Location": "/x"})):
            self.publish(**file)
            self.failed("zevs.app did not give the file.")
        self.assertNotIn("/x", [path for path, _ in self.shop.seen])

    def test_a_disk_that_is_full(self) -> None:
        self.publish()
        self.failed(
            "The file could not be saved on this computer: There is not enough space", disk="full"
        )

    def test_cancel_while_downloading(self) -> None:
        self.publish(step=16384, pause=0.2)
        out = self.run_window(clicks="cancel")
        self.assertIn("status Zevs 1.2.0 is the newest version. Setup is downloading it.", out)
        self.assertIn("folders 1", out)
        self.assertIn("choice Cancelled", out)
        self.assertEqual(out[-1], "folders 0")
        self.assertFalse(self.said.exists())

    def test_an_unfinished_installation_gets_the_newest_too(self) -> None:
        # version 1.1.0 was unpacked and did not finish; its setup file is started again, 1.2.0 is out
        folder = self.temp / "Zevs"
        began = self.setup_file("began", release("1.1.0"), "1.1.0")
        self.assertEqual(self.unpack(began, folder)[0], 0)
        self.assertFalse((folder / "zevs-install.state").exists())
        self.assertEqual(self.ask("looks", commandline=f"/folder={folder}"), ["True"])
        self.publish("1.2.0")
        out = self.run_window([f"/folder={folder}"])
        self.assertIn("choice HandedOver", out)
        self.assertEqual(
            self.said.read_text(encoding="utf-8").splitlines()[:2],
            [f"/folder={folder}", "/fetched"],
        )
        # and what the fetched setup file then does in that folder is an update
        newer = self.setup_file("newer", release("1.2.0"), "1.2.0")
        code, log = self.unpack(newer, folder, "/fetched")
        self.assertEqual(code, 0, log)
        self.assertIn("(Update)", log)
        self.assertEqual((folder / "VERSION").read_text().strip(), "1.2.0")

    def test_a_scanner_that_holds_the_file_for_a_moment(self) -> None:
        self.publish()
        out = self.run_window(hold="600")
        self.assertIn("choice HandedOver", out)
        self.assertIn("exit 7", out)

    def test_a_file_that_another_program_keeps(self) -> None:
        self.publish()
        out = self.run_window(clicks="close", hold="20000")
        text = "\n".join(out)
        self.assertIn("Another program holds the downloaded file", text)
        self.assertNotIn("broke off", text)
        self.assertIn("choice Cancelled", out)
        self.assertFalse(self.said.exists())

    def test_nothing_is_started_beside_another_file(self) -> None:
        self.publish()
        out = self.run_window(clicks="close", beside="yes")
        self.assertIn("could not be started", "\n".join(out))
        self.assertIn("choice Cancelled", out)
        self.assertFalse(self.said.exists(), "nothing was started")
        self.assertEqual(list(self.fetch.iterdir()), [])

    def test_the_bar_begins_again(self) -> None:
        data = self.newer_setup()
        self.publish(body=data[:-1], announced=-1)
        out = self.run_window(clicks="retry,close")
        bars = [line for line in out if line.startswith("bar ")]
        self.assertNotEqual(bars[0], "bar 0", "the first try got somewhere")
        self.assertEqual(bars[1], "bar 0")

    def test_try_again(self) -> None:
        self.publish()
        good = self.shop.answers["/download/latest.json"][0]
        self.shop.answers["/download/latest.json"] = [{"status": 500}, good]
        out = self.run_window(clicks="retry")
        self.assertIn("click &Try again", out)
        self.assertIn("choice HandedOver", out)
        self.assertIn("exit 7", out)

    def test_install_this_file_instead(self) -> None:
        self.shop.answers["/download/latest.json"] = [{"status": 500}]
        out = self.run_window(clicks="own")
        self.assertIn("click &Install version 1.1.0 from this file", out)
        self.assertIn("choice ThisFile", out)
        self.assertEqual(out[-1], "folders 0")

    def test_nothing_but_the_temporary_folder_is_touched(self) -> None:
        self.publish(step=16384, pause=0.05)
        before = {p.name for p in self.temp.iterdir()}
        self.run_window()
        after = {p.name for p in self.temp.iterdir()} - before
        self.assertEqual(after - {"values.txt", "zevs-setup.log", "said.txt"}, set())
        self.assertEqual(list(self.fetch.iterdir()), [])

    def test_the_texts_at_every_screen_size(self) -> None:
        longest = (
            "The file could not be saved on this computer: The process cannot access the file "
            "because it is being used by another process."
        )
        out = self.ask(
            "newest-fits", messages="|".join([longest, "Looking for the newest version of Zevs..."])
        )
        self.assertEqual([line for line in out if line.startswith(("cut", "outside"))], [])
        before = next(line for line in out if line.startswith("before "))
        moved = next(line for line in out if line.startswith("moved "))
        for old, new in zip(before.split()[1:], moved.split()[1:]):
            self.assertAlmostEqual(int(new) / int(old), 1.5, delta=0.02)
        for dpi in (96, 120, 144, 192):
            for state in ("looking", "downloading", "failed"):
                self.assertIn(f"measured {dpi} {state}", out)


@unittest.skipUnless(WINDOWS, "needs Windows and its C# compiler")
class TestWhenItLooks(Built):
    def looks(self, commandline: list[str]) -> bool:
        return self.ask("looks", commandline="\n".join(commandline)) == ["True"]

    def test_only_a_fetched_file_does_not_look(self) -> None:
        self.assertTrue(self.looks([]))
        self.assertTrue(self.looks(["/folder=x"]))
        self.assertTrue(self.looks(["/update", "/folder=x"]))
        self.assertFalse(self.looks(["/fetched"]))
        self.assertFalse(self.looks(["/update", "/folder=x", "/fetched"]))

    def test_after_a_restart_no_setup_file_runs(self) -> None:
        # what goes on after a restart is the installer in the folder, which holds the version that was begun
        source = (SOURCES / "Flow.cs").read_text(encoding="utf-8")
        command = source[source.index("public static string RestartCommand") :][:300]
        self.assertIn("Install Zevs.cmd", command)
        self.assertNotIn('.exe\\""', command.replace("cmd.exe", ""))

    def test_it_looks_before_anything_else_is_asked(self) -> None:
        source = (SOURCES / "Program.cs").read_text(encoding="utf-8")
        look = source.index("if (Looks(options))")
        for later in ("flow.Installer", "flow.Payload.Verify()", "new SetupForm"):
            self.assertLess(look, source.index(later), later)


@unittest.skipUnless(WINDOWS, "needs Windows and its C# compiler")
class TestTheAddress(unittest.TestCase):
    def test_the_program_asks_zevs_app_and_nothing_else(self) -> None:
        source = (SOURCES / "Newest.cs").read_text(encoding="utf-8")
        self.assertIn('public string Shop = "https://zevs.app";', source)
        self.assertNotIn("Environment.GetEnvironmentVariable", source)
        self.assertIn("SecurityProtocolType.Tls12", source)
        self.assertNotIn("ServerCertificateValidationCallback", source)


def setUpModule() -> None:
    Built.out = tempfile.TemporaryDirectory()
    Built.cache = {}


def tearDownModule() -> None:
    Built.out.cleanup()
