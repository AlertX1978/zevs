"""
update.ps1, "Update now" on Windows. Docker, the windows and the shop are stand-ins: a server on 127.0.0.1 gives
the setup file, a small program compiled here stands for it. Nothing is installed or changed, Docker is never
called and nothing reaches the network. Each run has its own temporary folder and its own name for "one at a time".

Needs Windows PowerShell and the C# compiler that is part of Windows; skipped elsewhere.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.tree import ROOT

CSC = (
    Path(os.environ.get("WINDIR", "")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
)
WINDOWS = sys.platform == "win32" and CSC.is_file()
API_IMAGE = "ghcr.io/alertx1978/zevs-api:1.1.0@sha256:" + "a" * 64
ASK = (
    "run --rm --pull never --read-only --cap-drop ALL --security-opt no-new-privileges --entrypoint python "
    f"{API_IMAGE} -m platform_api.update_check newest"
)

# the setup file: says what it was started with, and may replace the files of the running script
STAND_IN = r"""
using System;
using System.IO;
class Setup
{
    static void Main(string[] args)
    {
        string said = Environment.GetEnvironmentVariable("ZEVS_TEST_SAID");
        File.WriteAllText(said, String.Join("\n", args) + "\nagreed=" + Environment.GetEnvironmentVariable("ZEVS_UPDATE_AGREED")
            + "\ncwd=" + Environment.CurrentDirectory);
        if (Environment.GetEnvironmentVariable("ZEVS_TEST_REPLACE") == "yes")
        {
            string folder = args[1].Substring("/folder=".Length);
            foreach (string name in new string[] { "update.ps1", "install.ps1" })
                File.WriteAllText(Path.Combine(folder, name), "this is not a script {{{\r\n");
            File.WriteAllText(Path.Combine(folder, "VERSION"), "9.9.9\r\n");
        }
    }
}
"""

# update.ps1 as it is, with everything that would touch this computer replaced
STUBS = r"""
. (Join-Path $PSScriptRoot "update.ps1")
$case = Get-Content -LiteralPath (Join-Path $PSScriptRoot "case.txt") -Encoding UTF8 -Raw | ConvertFrom-Json
function Call([string]$text) { Add-Content -LiteralPath $case.calls -Value $text -Encoding UTF8 }
function Find-Docker { if ($case.docker -eq "installed") { "docker" } }
function Test-DockerRunning { $case.running -eq "yes" }
function Start-DockerDesktop { Call "STARTED DOCKER" }
function Invoke-Elevated { Call "ELEVATED" }
function Invoke-Docker([string[]]$Arguments) { Call "CHANGED $Arguments" }
function Read-Docker([string[]]$Arguments) {
    $t = $Arguments -join " "
    Call "docker $t"
    if ($t -eq "compose --profile forecast config --images") { return , @("redis:8-alpine", $case.image, "node") }
    if ($t -like "run --rm *") { if ($null -eq $case.newest) { return $null } return , @($case.newest) }
    if ($t -like "ps --filter*") {
        $name = if ($t -like "*service=node-mainnet*") { "mainnet" } else { "paper" }
        if ($case.nodes -eq "unreadable") { return $null }
        if ($case.nodes -eq "none") { return , @() }
        return , @("$name|hash|$($case.root)")
    }
    if ($t -like "exec *") {
        $lines = $case.$($Arguments[1])
        if ($null -eq $lines) { return $null }
        return , @($lines)
    }
    Call "unexpected question: $t"
    return $null
}
function Show-Message([string]$Text) { Call "message $Text" }
function Show-Question([string]$Text) { Call "question $($Text.Replace("`n", '\n'))"; $case.click -eq "now" }
$UpdateShop = $case.shop
$UpdateMutex = $case.mutex
if ($case.disk_full) { function Write-Part($Stream, [byte[]]$Buffer, [int]$Count) { throw (New-Object System.IO.IOException("There is not enough space on the disk.")) } }
if ($case.hold) {
    $script:RealStart = ${function:Start-Setup}
    # between the check and the start somebody else tries to get at the file
    function Start-Setup([string]$File, [string]$Folder) {
        foreach ($try in @(
            @{ n = "write"; a = { [System.IO.File]::WriteAllBytes($File, [byte[]](1, 2, 3)) } },
            @{ n = "append"; a = { [System.IO.File]::Open($File, "Open", "ReadWrite", "ReadWrite").Dispose() } },
            @{ n = "rename"; a = { [System.IO.File]::Move($File, "$File.other") } },
            @{ n = "delete"; a = { [System.IO.File]::Delete($File) } },
            @{ n = "rename folder"; a = { [System.IO.Directory]::Move($Folder, "$Folder.other") } })) {
            try { & $try.a; Call "COULD $($try.n)" } catch { Call "could not $($try.n)" }
        }
        & $script:RealStart $File $Folder
    }
}
exit (Invoke-Update)
"""


class Shop(BaseHTTPRequestHandler):
    """/download/<version>/Zevs-Setup-<version>.exe, well or badly."""

    mode = "ok"
    data = b""
    asked: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        type(self).asked.append(self.path)
        mode = self.mode
        if mode in ("404", "500"):
            self.send_error(int(mode))
            return
        if mode == "redirect" and not self.path.endswith("/other"):
            self.send_response(302)
            self.send_header("Location", self.path + "/other")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = self.data
        body = data
        if mode == "longer":
            body = data + b"x" * 100
        elif mode in ("shorter", "broken off"):
            body = data[:-100]
        elif mode == "wrong sum":
            body = data[:-1] + bytes([data[-1] ^ 1])
        self.send_response(200)
        if mode == "broken off":
            self.send_header("Content-Length", str(len(data)))
        elif mode not in ("longer", "shorter"):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def log_message(self, *args: object) -> None:
        pass


def report(*strategies: str) -> list[str]:
    loaded = sum(line.startswith("loaded") for line in strategies)
    return [*strategies, f"report wanted={len(strategies)} loaded={loaded}"]


@unittest.skipUnless(WINDOWS, "needs Windows PowerShell and its C# compiler")
class Rig(unittest.TestCase):
    built: tempfile.TemporaryDirectory
    setup: bytes

    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "s.cs").write_text(STAND_IN, encoding="utf-8")
            command = [str(CSC), "/nologo", "/out:s.exe", "s.cs"]
            subprocess.run(command, cwd=folder, check=True, capture_output=True, timeout=120)
            cls.setup = (Path(folder) / "s.exe").read_bytes()

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        # spaces and non-English letters
        self.root = self.base / "My Zevs ünïcode Ωж folder"
        self.temp = self.base / "temp"
        self.root.mkdir()
        self.temp.mkdir()
        for name in ("install.ps1", "update.ps1"):
            (self.root / name).write_bytes((ROOT / name).read_bytes())
        self.version("1.1.0")
        (self.root / "case.ps1").write_text(STUBS, encoding="utf-8-sig")
        Shop.mode, Shop.data, Shop.asked = "ok", self.setup, []
        server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.shop = f"http://127.0.0.1:{server.server_port}"
        self.mutex = "Local\\ZevsUpdateTest" + uuid.uuid4().hex

    def version(self, version: str) -> None:
        (self.root / "VERSION").write_text(version + "\n", encoding="ascii")
        (self.root / "IMAGES_VERSION").write_text(version + "\n", encoding="ascii")
        (self.root / "zevs-install.state").write_text(f"installed {version}\n", encoding="ascii")

    def line(self, version: str = "1.2.0", size: int = 0, sha256: str = "") -> str:
        digest = sha256 or hashlib.sha256(self.setup).hexdigest()
        return f"zevs-update 1 version={version} size={size or len(self.setup)} sha256={digest}"

    def files(self) -> dict[str, bytes]:
        skip = {"zevs-update.log", "case.txt"}
        return {p.name: p.read_bytes() for p in self.root.iterdir() if p.name not in skip}

    def run_update(self, **changes: object) -> tuple[int, list[str], str]:
        case = {
            "docker": "installed",
            "running": "yes",
            "image": API_IMAGE,
            "newest": [self.line()],
            "nodes": "none",
            "paper": report(),
            "mainnet": report(),
            "click": "now",
            "shop": self.shop,
            "mutex": self.mutex,
            "disk_full": False,
            "hold": False,
            "replace": "no",
            "root": str(self.root),
            "calls": str(self.base / "calls.txt"),
        } | changes
        (self.base / "calls.txt").unlink(missing_ok=True)
        (self.base / "said.txt").unlink(missing_ok=True)
        (self.root / "case.txt").write_text(json.dumps(case), encoding="utf-8")
        env = os.environ | {
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "ZEVS_TEST_SAID": str(self.base / "said.txt"),
            "ZEVS_TEST_REPLACE": str(case["replace"]),
        }
        env.pop("ZEVS_UPDATE_AGREED", None)
        done = subprocess.run(
            [
                os.environ["SystemRoot"] + "\\System32\\WindowsPowerShell\\v1.0\\powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self.root / "case.ps1"),
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=120,
        )
        path = self.base / "calls.txt"
        calls = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
        out = (done.stdout + done.stderr).decode("utf-8", "replace")
        for call in calls:
            self.assertNotRegex(call, "^(unexpected|STARTED|ELEVATED|CHANGED)", out)
        return done.returncode, calls, out

    def said(self) -> list[str] | None:
        path = self.base / "said.txt"
        return path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else None

    def log(self) -> str:
        return (self.root / "zevs-update.log").read_text(encoding="utf-8-sig")

    def of(self, calls: list[str], kind: str) -> list[str]:
        return [c[len(kind) + 1 :] for c in calls if c.startswith(kind + " ")]

    def nothing_happened(self, calls: list[str]) -> None:
        self.assertIsNone(self.said(), "setup was started")
        self.assertEqual(Shop.asked, [], "something was downloaded")
        self.assertEqual(list(self.temp.iterdir()), [])
        self.assertEqual(self.of(calls, "question"), [])


class TestAsking(Rig):
    def test_later_downloads_and_writes_nothing_but_the_log(self) -> None:
        before = self.files()
        code, calls, out = self.run_update(click="later", nodes="up")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.of(calls, "question")), 1)
        self.assertEqual(Shop.asked, [])
        self.assertIsNone(self.said())
        self.assertEqual(list(self.temp.iterdir()), [])
        self.assertEqual(self.files(), before)
        self.assertIn("Later was chosen", self.log())

    def test_the_image_is_asked_with_the_network_and_nothing_else(self) -> None:
        _code, calls, out = self.run_update(click="later")
        asked = [c for c in self.of(calls, "docker") if c.startswith("run ")]
        self.assertEqual(asked, [ASK], out)

    def test_anything_but_the_one_line_changes_nothing(self) -> None:
        good = self.line()
        cases = {
            "no such command, an old or damaged image": None,
            "empty": [],
            "two lines": [good, good],
            "a line before": ["hello", good],
            "more text": [good + " x"],
            "another protocol": [good.replace("zevs-update 1 ", "zevs-update 2 ")],
            "a sum in capital letters": [self.line(sha256="A" * 64)],
            "an address": [self.line("1.2.0/../x")],
            "one number": [self.line("2")],
            "five numbers": [self.line("1.2.0" + ".0.1")],
            "a suffix": [self.line("1.2.0-rc1")],
            "six digits": [self.line("1.200000.0")],
            "too large": [self.line(size=100 * 1024 * 1024 + 1)],
        }
        for name, newest in cases.items():
            with self.subTest(name):
                code, calls, out = self.run_update(newest=newest)
                self.assertEqual(code, 1, out)
                self.nothing_happened(calls)
                self.assertIn("Use Download on the page", " ".join(self.of(calls, "message")))

    def test_only_a_higher_version_is_offered(self) -> None:
        for current, published, offered in (
            ("1.1.0", "1.1.0", False),
            ("1.1.0", "1.1", False),
            ("1.1.0", "1.1.0" + ".0", False),
            ("1.1.0", "1.0.9", False),
            ("1.10.0", "1.9.0", False),
            ("1.9.0", "1.10.0", True),
            ("1.1.0", "1.2", True),
            ("1.1.0", "1.1.0" + ".1", True),
        ):
            with self.subTest(current=current, published=published):
                self.version(current)
                code, calls, out = self.run_update(newest=[self.line(published)], click="later")
                self.assertEqual(code, 0, out)
                self.assertEqual(len(self.of(calls, "question")), int(offered), calls)
                expected = [] if offered else [f"You have the newest version ({current})."]
                self.assertEqual(self.of(calls, "message"), expected)

    def test_docker_off_or_not_installed_stops_before_anything(self) -> None:
        for changes in (dict(running="no"), dict(docker="no")):
            code, calls, out = self.run_update(**changes)
            self.assertEqual((code, self.of(calls, "message")), (1, ["Start Zevs first."]), out)
            self.assertEqual(self.of(calls, "docker"), [])
            self.nothing_happened(calls)
        (self.root / "zevs-install.state").write_text("installed 1.0.0\n", encoding="ascii")
        code, calls, out = self.run_update()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.of(calls, "docker"), [])
        self.assertIn("not completely installed", " ".join(self.of(calls, "message")))

    def question(self, **changes: object) -> str:
        code, calls, out = self.run_update(click="later", **changes)
        self.assertEqual(code, 0, out)
        (text,) = self.of(calls, "question")
        return text

    def test_the_words_of_the_question(self) -> None:
        stays = "Open positions stay open on Bybit without Zevs watching them."
        last = "Your strategies, keys and settings stay. You may not be able to go back to 1.1.0."
        both = self.question(
            nodes="up",
            paper=report("loaded p1 Alpha"),
            mainnet=report("missing m1 Beta & Co"),
        )
        self.assertEqual(
            both,
            "Zevs 1.1.0 is installed. Version 1.2.0 is available.\\n\\n"
            "2 strategies are running, 1 with real money: Beta & Co. They stop during the update, "
            f"for some minutes. {stays}\\n\\n{last}",
        )
        one = self.question(nodes="up", paper=report("loaded p1 Alpha"))
        self.assertIn("1 strategy is running. It stops during the update", one)
        self.assertNotIn("real money", one)
        self.assertIn("No strategy is running.", self.question(nodes="up"))
        self.assertIn("No strategy is running.", self.question(nodes="none"))
        many = self.question(
            nodes="up", mainnet=report(*(f"loaded m{i:02} S{i}" for i in range(12)))
        )
        self.assertIn(
            "12 with real money: S0, S1, S2, S3, S4, S5, S6, S7, S8, S9 and 2 more.", many
        )
        unknown = "Zevs could not find out which strategies are running, also with real money."
        for changes in (
            dict(nodes="unreadable"),
            dict(nodes="up", mainnet=None),
            dict(nodes="up", paper=["missing p1 Alpha", "report wanted=2 loaded=0"]),
        ):
            with self.subTest(**changes):
                self.assertIn(unknown, self.question(**changes))


class TestDownloading(Rig):
    def test_the_file_is_fetched_from_the_address_built_here_and_started(self) -> None:
        code, calls, out = self.run_update(
            nodes="up",
            paper=report("loaded p2 Alpha", "missing p1 Gamma"),
            mainnet=report("loaded m1 Beta"),
        )
        self.assertEqual(code, 0, out + self.log())
        self.assertEqual(Shop.asked, ["/download/1.2.0/Zevs-Setup-1.2.0.exe"])
        said = self.said()
        expected = [
            "/update",
            f"/folder={self.root}",
            "/fetched",
            "agreed=node-mainnet:m1,node:p1,node:p2",
        ]
        self.assertEqual(said[:4], expected)
        folder = Path(said[4].removeprefix("cwd="))
        self.assertEqual(folder.parent, self.temp)
        self.assertRegex(folder.name, r"^zevs-update-[0-9a-f]{32}$")
        self.assertEqual(list(self.temp.iterdir()), [], "the folder is removed")

    def test_what_is_agreed_when_nothing_runs_or_nothing_can_be_read(self) -> None:
        for nodes, agreed in (("none", "none"), ("unreadable", "unknown")):
            self.run_update(nodes=nodes)
            self.assertEqual(self.said()[3], f"agreed={agreed}")

    def bad(self, words: str, **changes: object) -> None:
        before = self.files()
        code, calls, out = self.run_update(**changes)
        self.assertEqual(code, 1, out)
        self.assertIsNone(self.said(), "setup was started")
        self.assertEqual(list(self.temp.iterdir()), [], "the file is gone")
        self.assertEqual(self.files(), before)
        self.assertIn("The setup file was not used: ", self.log())
        self.assertRegex(self.log(), words)
        self.assertIn("nothing was changed", " ".join(self.of(calls, "message")))
        (self.root / "zevs-update.log").unlink()

    def test_a_redirect_is_not_followed(self) -> None:
        Shop.mode = "redirect"
        self.bad("the server answered 302")
        self.assertEqual(len(Shop.asked), 1)

    def test_a_download_that_is_not_the_file(self) -> None:
        for mode, words in (
            ("404", "404"),
            ("500", "500"),
            ("longer", "longer than"),
            ("shorter", r"only \d+ of \d+ bytes"),
            ("broken off", r"only \d+ of \d+ bytes|closed|terminated"),
            ("wrong sum", "the SHA-256 of the file is"),
        ):
            with self.subTest(mode):
                Shop.mode = mode
                self.bad(words)

    def test_a_server_that_announces_another_size(self) -> None:
        self.bad("announces", newest=[self.line(size=len(self.setup) + 1)])

    def test_a_full_disk(self) -> None:
        self.bad("not enough space", disk_full=True)

    def test_the_checked_file_cannot_be_changed_before_it_starts(self) -> None:
        code, calls, out = self.run_update(hold=True)
        self.assertEqual(code, 0, out)
        tried = [c for c in calls if c.lower().startswith("could")]
        whats = ("write", "append", "rename", "delete", "rename folder")
        self.assertEqual(tried, [f"could not {what}" for what in whats])
        self.assertEqual(self.said()[0], "/update")

    def test_setup_may_replace_the_running_script(self) -> None:
        code, _calls, out = self.run_update(replace="yes")
        self.assertEqual(code, 0, out + self.log())
        self.assertIn("not a script", (self.root / "update.ps1").read_text("utf-8"))
        self.assertIn("Setup ended with 0.", self.log())
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_folders_of_an_earlier_run_are_removed_and_others_kept(self) -> None:
        left = self.temp / ("zevs-update-" + "0" * 32)
        left.mkdir()
        (left / "Zevs-Setup-1.0.0.exe").write_bytes(b"x")
        others = ["zevs-update-notes", "zevs-update-" + "0" * 31, "something"]
        for name in others:
            (self.temp / name).mkdir()
        self.run_update(click="later")
        self.assertEqual(sorted(p.name for p in self.temp.iterdir()), sorted(others))


class TestOneAtATime(Rig):
    def test_a_second_start_ends_quietly(self) -> None:
        kernel = ctypes.windll.kernel32
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        held = kernel.CreateMutexW(None, True, self.mutex)
        self.addCleanup(kernel.CloseHandle, held)
        try:
            code, calls, out = self.run_update()
            self.assertEqual((code, calls), (0, []), out)
            self.assertFalse((self.root / "zevs-update.log").exists())
        finally:
            kernel.ReleaseMutex(held)
        self.assertEqual(self.run_update(click="later")[0], 0)


class TestTheScript(Rig):
    def powershell(self, body: str) -> str:
        script = self.root / "one.ps1"
        script.write_text(
            '$ErrorActionPreference = "Stop"\n. (Join-Path $PSScriptRoot "update.ps1")\n' + body,
            encoding="utf-8-sig",
        )
        done = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace"))
        return done.stdout.decode("utf-8", "replace")

    def test_later_is_the_default_of_the_window(self) -> None:
        out = self.powershell(
            '$w = New-UpdateWindow "text"\n'
            '"$($w.Text)|$($w.AcceptButton.Text)|$($w.CancelButton.Text)|$($w.ActiveControl.Text)|$($w.TopMost)"\n'
            '"$($w.AcceptButton.DialogResult)"\n'
        )
        self.assertEqual(out.splitlines(), ["Update Zevs|Later|Later|Later|True", "Cancel"])

    def test_a_closed_window_is_not_a_yes(self) -> None:
        out = self.powershell(
            "$made = ${function:New-UpdateWindow}\n"
            "function New-UpdateWindow([string]$Text) {\n"
            "    $w = & $made $Text\n"
            '    $w.StartPosition = "Manual"; $w.Location = New-Object System.Drawing.Point(-4000, -4000)\n'
            "    $w.ShowInTaskbar = $false\n"
            "    $w.add_Shown({ $this.Close() })\n"
            "    return $w\n"
            "}\n"
            'Show-Question "text"\n'
        )
        self.assertEqual(out.strip(), "False")

    def test_no_parameters_no_administrator_and_the_real_address(self) -> None:
        text = (ROOT / "update.ps1").read_text(encoding="utf-8")
        for word in ("$args", "param()", "runas", "Invoke-Elevated", "RunAs"):
            self.assertNotIn(word, text)
        self.assertNotRegex(text, r"(?m)^param")
        out = self.powershell('Get-SetupUrl "1.2.0"; $UpdateMutex\n')
        self.assertEqual(
            out.split(),
            ["https://zevs.app/download/1.2.0/Zevs-Setup-1.2.0.exe", "Local\\ZevsUpdate"],
        )
