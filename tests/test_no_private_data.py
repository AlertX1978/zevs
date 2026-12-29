"""
Nothing that belongs to one person or one computer is in the repository. The patterns are general on
purpose: this file must not contain the very thing it keeps out.

Run from the repository root: `python -m unittest discover -s tests -t .`
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import unittest

from tests.tree import BINARY_TYPES, ROOT, files, texts

FORBIDDEN_FILES = re.compile(
    r"(^|/)(\.env|[^/]+\.(pem|key|ppk|p12|pfx|sqlite3?|db)|id_(rsa|ed25519)[^/]*)$"
)
# Lock files hold package checksums and addresses of public registries.
LOCK_FILES = ("package-lock.json",)

E_MAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(\.[\w-]+)*\.[A-Za-z]{2,}(?![\w-])")
E_MAIL_ALLOWED = re.compile(r"@(example\.(com|org|net)|zevs\.app|[\w.-]+\.(test|invalid))$")
WINDOWS_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:(\\{1,2}|/)(?![/\\])[\w$.-]{2,}")
# the folder the instructions name, with a placeholder for the person
PLACEHOLDER = "C:\\Users\\<your name>"


def placeholder(match: re.Match[str]) -> bool:
    return match.string.startswith(PLACEHOLDER, match.start())


HOME_PATH = re.compile(r"(/home/|/Users/|\\Users\\)[a-z][\w-]*")
TUNNEL = re.compile(r"[\w-]+\.(trycloudflare\.com|ngrok(-free)?\.(io|app)|ts\.net)\b")
IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(\.\d{1,3}){3})(?![\w.])")
# Loopback, "every address", the documentation ranges of RFC 5737, and private ranges used inside Docker.
IP_ALLOWED = [
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "0.0.0.0/32", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
]
IP_ALLOWED += [
    ipaddress.ip_network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
]
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bsk-(ant-|or-|proj-)?[A-Za-z0-9_-]{20,}|\bgh[pousr]_[A-Za-z0-9]{30,}"
    r"|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}\b|\b\d{8,10}:AA[\w-]{33}\b"
)
# Words that say a piece of data is somebody's own. Test data here is made up and is not described that way.
PERSONAL = re.compile(r"\bowner(['\u2019]s|-like)|\buser['\u2019]s real\b", re.IGNORECASE)


# Versions of the Premium package look like addresses. Only these files may hold them.
PACKAGE_VERSION = re.compile(r"1\.(1\.[01]|2\.0)\.[1-9]")
VERSION_FILES = (
    "tests/contract/licence-v1.json",
    "platform/web/src/lib/premium.test.ts",
    "platform/web/e2e/tests/premium-page.spec.ts",
)
VERSION_FOLDER = "platform/premium/tests/"


def package_version(rel: str, number: str) -> bool:
    there = rel in VERSION_FILES or rel.startswith(VERSION_FOLDER)
    return there and PACKAGE_VERSION.fullmatch(number) is not None


def found(pattern: re.Pattern[str], allowed=None, allowed_in=None) -> list[str]:
    out = []
    for rel, text in texts():
        if rel.endswith(LOCK_FILES) or rel == "tests/test_no_private_data.py":
            continue
        for match in pattern.finditer(text):
            if allowed_in is not None and allowed_in(rel, match.group(0)):
                continue
            if allowed is None or not allowed(match):
                out.append(
                    f"{rel}:{text.count(chr(10), 0, match.start()) + 1}: {match.group(0)[:80]}"
                )
    return out


def ip_is_fine(match: re.Match[str]) -> bool:
    try:
        ip = ipaddress.ip_address(match.group(1))
    except ValueError:
        return True  # a version number such as 1.2.300.4
    return any(ip in net for net in IP_ALLOWED)


class TestNoPrivateData(unittest.TestCase):
    def check(self, hits: list[str]) -> None:
        self.assertEqual(hits, [], "\n".join(hits))

    def test_no_secret_files(self) -> None:
        self.check([rel for rel, _ in files() if FORBIDDEN_FILES.search(rel)])

    def test_every_other_file_is_utf_8(self) -> None:
        readable = {rel for rel, _ in texts()}
        self.check(
            [rel for rel, _ in files() if rel not in readable and not rel.endswith(BINARY_TYPES)]
        )

    def test_no_e_mail_addresses(self) -> None:
        # "Function@library.dll" names a DLL import of the setup script, not an address
        self.check(
            found(
                E_MAIL, lambda m: m.group(0).endswith(".dll") or bool(E_MAIL_ALLOWED.search(m[0]))
            )
        )

    def test_no_windows_paths(self) -> None:
        self.check(found(WINDOWS_PATH, placeholder))

    def test_no_home_folders(self) -> None:
        self.check(found(HOME_PATH))

    def test_no_tunnel_names(self) -> None:
        self.check(found(TUNNEL))

    def test_no_public_ip_addresses(self) -> None:
        self.check(found(IPV4, ip_is_fine, package_version))

    def test_no_keys_or_tokens(self) -> None:
        self.check(found(SECRET))

    def test_no_data_is_called_somebodys_own(self) -> None:
        self.check(found(PERSONAL))

    def test_history_holds_none_of_it_either(self) -> None:
        """Every file of every commit. A private working copy sets `git config zevs.private-copy true`."""

        def git(*args: str, data: bytes | None = None) -> bytes:
            run = ["git", "-C", str(ROOT), *args]
            return subprocess.run(run, input=data, capture_output=True, check=True).stdout

        try:
            listing = git("rev-list", "--objects", "--all").decode()
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("not a git checkout")
        if (
            subprocess.run(
                ["git", "-C", str(ROOT), "config", "zevs.private-copy"], capture_output=True
            ).stdout.strip()
            == b"true"
        ):
            self.skipTest("private working copy: its history is never published")
        names = dict(line.split(" ", 1) for line in listing.splitlines() if " " in line)
        names = {
            oid: name
            for oid, name in names.items()
            if not name.endswith((*LOCK_FILES, "tests/test_no_private_data.py"))
        }
        out = git("cat-file", "--batch", data="".join(f"{oid}\n" for oid in names).encode())
        hits, at = [], 0
        for name in names.values():
            head, at = out[at : out.index(b"\n", at)].split(), out.index(b"\n", at) + 1
            size = int(head[2])
            body, at = out[at : at + size], at + size + 1
            if head[1] != b"blob":
                continue
            # pictures are random bytes to a pattern for paths: only keys are looked for in them
            if name.endswith(BINARY_TYPES):
                text, patterns = body.decode("utf-8", "replace"), (SECRET,)
            else:
                try:
                    text, patterns = body.decode("utf-8"), (PERSONAL, SECRET, WINDOWS_PATH)
                except UnicodeDecodeError:
                    hits.append(f"{name}: not UTF-8 and not a permitted binary file")
                    continue
            for pattern in patterns:
                hits += [
                    f"{name}: {match.group(0)[:80]}"
                    for match in pattern.finditer(text)
                    if not (pattern is WINDOWS_PATH and placeholder(match))
                ]
        self.check(sorted(set(hits)))


if __name__ == "__main__":
    unittest.main()
