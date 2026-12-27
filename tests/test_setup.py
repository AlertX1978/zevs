"""
The setup file for Windows. It is compiled from the sources with small made-up releases and run with /unpackonly
into temporary folders. What "Install" does is run through a test front end with a fake installer, a registry key
under HKCU\\Software\\ZevsSetupTest (removed again) and made-up Start menu and desktop folders. Nothing is
installed, and Docker is never called.

Needs Windows and the C# compiler that is part of it; skipped elsewhere.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from pathlib import Path

from tests.tree import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import build_setup

# the tests can be pointed at a changed copy of the sources, to see that they notice
SOURCES = Path(os.environ.get("ZEVS_SETUP_SOURCES", build_setup.SOURCES))
HARNESS = ROOT / "tests" / "setup_windows" / "Harness.cs"
WINDOWS = sys.platform == "win32" and build_setup.CSC.is_file()
TEST_KEY = "Software\\ZevsSetupTest"
# spaces and non-English letters
ODD = "My Zevs ünïcode Ωж folder"


def release(version: str, **more: str) -> bytes:
    files = {
        "VERSION": version + "\n",
        "install.ps1": f"# {build_setup.RESTART_ADVICE}\n# installer {version}\n",
        "docker-compose.yml": "services: {}\n",
        "Start Zevs.cmd": "@echo off\n",
        "Install Zevs.cmd": "@echo off\n",
        "COPYRIGHT": "Copyright\n",
        "LICENSE": "Licence text\n",
        "docs/INSTALL.md": f"version {version}\n",
        ".env.example": "PLATFORM_PASSWORD=\n",
        **more,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in sorted(files.items()):
            # a fixed time: the same files give the same bytes
            archive.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), text)
    return buffer.getvalue()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }


class Built(unittest.TestCase):
    """Compiled once per run: a setup file for each made-up release and the test front end."""

    cache: dict[str, Path] = {}
    out: tempfile.TemporaryDirectory

    @classmethod
    def setup_file(cls, key: str, data: bytes, version: str = "1.0.0", digest: str = "") -> Path:
        if key not in Built.cache:
            path = Path(Built.out.name, key, f"Zevs-Setup-{version}.exe")
            build_setup.compile_setup(data, digest or sha(data), version, path, sources=SOURCES)
            Built.cache[key] = path
        return Built.cache[key]

    @classmethod
    def harness(cls) -> Path:
        if "harness" not in Built.cache:
            path = Path(Built.out.name, "harness", "Harness.exe")
            data = release("1.0.0")
            build_setup.compile_setup(
                data,
                sha(data),
                "1.0.0",
                path,
                extra=(HARNESS,),
                target="exe",
                main_class="ZevsSetup.Harness",
                sources=SOURCES,
            )
            Built.cache["harness"] = path
        return Built.cache["harness"]

    def folder(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name).resolve()

    def environment(self, temp: Path, **more: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ONEDRIVE")}
        return {**env, "TEMP": str(temp), "TMP": str(temp), **more}

    def unpack(self, exe: Path, target: str | Path, *more: str, **env: str):
        """(exit code, log) of a quiet unpack-only run."""
        temp = self.folder()
        done = subprocess.run(
            [str(exe), f"/folder={target}", "/unpackonly", "/quiet", *more],
            env=self.environment(temp, **env),
            timeout=60,
        )
        log = temp / "zevs-setup.log"
        return done.returncode, log.read_text(encoding="utf-8-sig") if log.exists() else ""

    def ask(self, command: str, temp: Path | None = None, **values: str) -> list[str]:
        temp = temp or self.folder()
        lines = [
            f"{k}={v.replace(chr(92), chr(92) + 'b').replace(chr(10), chr(92) + 'n')}"
            for k, v in values.items()
        ]
        (temp / "values.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        done = subprocess.run(
            [str(self.harness()), str(temp / "values.txt"), command],
            capture_output=True,
            env=self.environment(temp),
            timeout=90,
        )
        out = done.stdout.decode("utf-8", "replace")
        self.assertEqual(done.returncode, 0, out + done.stderr.decode("utf-8", "replace"))
        return out.splitlines()


@unittest.skipUnless(WINDOWS, "needs Windows and its C# compiler")
class TestUnpacking(Built):
    def setUp(self) -> None:
        self.base = self.folder()
        self.target = self.base / ODD
        self.one = self.setup_file("1.0.0", release("1.0.0"))

    def leftovers(self) -> list[str]:
        return [p.name for p in self.base.iterdir() if p != self.target]

    def refused(self, exe: Path, words: str, target: Path | str | None = None, **env: str) -> None:
        before = tree(self.base)
        code, log = self.unpack(exe, target or self.target, **env)
        self.assertEqual(code, 1, log)
        self.assertIn(words, log)
        self.assertEqual(tree(self.base), before, "a refusal changes nothing")

    def test_a_new_folder(self) -> None:
        code, log = self.unpack(self.one, self.target)
        self.assertEqual(code, 0, log)
        with zipfile.ZipFile(io.BytesIO(release("1.0.0"))) as archive:
            self.assertEqual(tree(self.target), {n: archive.read(n) for n in archive.namelist()})
        self.assertEqual(self.leftovers(), [])
        self.assertIn("(Fresh)", log)

    def test_a_folder_given_with_a_backslash_at_its_end(self) -> None:
        code, log = self.unpack(self.one, str(self.target) + "\\")
        self.assertEqual(code, 0, log)
        self.assertTrue((self.target / "VERSION").is_file())

    def test_an_empty_folder_and_one_with_a_copied_env_file(self) -> None:
        self.target.mkdir()
        (self.target / ".env").write_text("PLATFORM_PASSWORD=made-up\n")
        code, log = self.unpack(self.one, self.target)
        self.assertEqual(code, 0, log)
        self.assertEqual((self.target / ".env").read_text(), "PLATFORM_PASSWORD=made-up\n")
        self.assertEqual(self.leftovers(), [])

    def own_files(self) -> dict[str, bytes]:
        mine = {
            ".env": b"PLATFORM_PASSWORD=made-up\n",
            "exports/strategy.json": b"{}",
            "compose.override.yml": b"# mine\n",
            "zevs-install.state": b"installed 1.0.0\n",
            "docker-compose.images.yml": b"services: {}\n",
        }
        for name, data in mine.items():
            (self.target / name).parent.mkdir(exist_ok=True)
            (self.target / name).write_bytes(data)
        return mine

    def test_repair_puts_the_program_back_and_leaves_the_rest(self) -> None:
        self.assertEqual(self.unpack(self.one, self.target)[0], 0)
        whole = tree(self.target)
        mine = self.own_files()
        (self.target / "install.ps1").write_text("broken")
        (self.target / "docs" / "INSTALL.md").unlink()
        code, log = self.unpack(self.one, self.target)
        self.assertEqual(code, 0, log)
        self.assertIn("(Repair)", log)
        self.assertEqual(tree(self.target), {**whole, **mine})
        self.assertEqual(self.leftovers(), [])

    def test_an_update_and_never_back(self) -> None:
        self.assertEqual(self.unpack(self.one, self.target)[0], 0)
        mine = self.own_files()
        two = self.setup_file("1.1.0", release("1.1.0", **{"new/file.txt": "new"}), "1.1.0")
        code, log = self.unpack(two, self.target)
        self.assertEqual(code, 0, log)
        self.assertIn("(Update)", log)
        now = tree(self.target)
        self.assertEqual(now["VERSION"], b"1.1.0\n")
        self.assertEqual(now["new/file.txt"], b"new")
        for name, data in mine.items():
            self.assertEqual(now[name], data, name)
        self.assertEqual(self.leftovers(), [])
        self.refused(self.one, "newer than 1.0.0")

    def test_a_broken_off_run_can_be_run_again(self) -> None:
        # files and the mark of an unfinished run, but no VERSION yet
        self.target.mkdir()
        (self.target / "install.ps1").write_text("half")
        (self.target / "zevs-setup.unfinished").write_text("1.0.0\n")
        code, log = self.unpack(self.one, self.target)
        self.assertEqual(code, 0, log)
        self.assertFalse((self.target / "zevs-setup.unfinished").exists())
        # a newer setup that broke off may have left newer files: an older one stays away
        (self.target / "zevs-setup.unfinished").write_text("1.1.0\n")
        self.refused(self.one, "newer than 1.0.0")

    def test_another_folder_with_files_is_refused(self) -> None:
        self.target.mkdir()
        (self.target / "letter.txt").write_text("mine")
        self.refused(self.one, "not empty and is not a Zevs folder")
        (self.target / "letter.txt").unlink()
        (self.target / ".env").write_text("A=1")
        (self.target / "photos").mkdir()
        self.refused(self.one, "not empty and is not a Zevs folder")

    def test_places_that_are_refused(self) -> None:
        drive = os.environ["SystemDrive"] + "\\"
        for target, words in (
            (drive, "directly on a drive"),
            (os.environ["WINDIR"] + "\\Zevs", "Windows or Program Files"),
            (os.environ["ProgramFiles"] + "\\Zevs", "Windows or Program Files"),
            (os.environ["ProgramFiles(x86)"] + "\\Zevs", "Windows or Program Files"),
            ("\\\\server\\share\\Zevs", "network path"),
            ("\\\\?\\" + drive + "Zevs", "network path"),
            ("Zevs", "whole path"),
            (str(self.base / ("long" * 40)), "too long"),
        ):
            with self.subTest(target=target):
                code, log = self.unpack(self.one, target)
                self.assertEqual(code, 1, log)
                self.assertIn(words, log)
        self.assertEqual(
            self.ask("check", folder=str(self.target), drive="Network")[0][:7], "refused"
        )
        self.assertEqual(self.ask("check", folder=str(self.target))[0], f"ok {self.target}")

    def test_a_cloud_folder_is_noted_and_is_never_the_default(self) -> None:
        code, log = self.unpack(self.one, self.target, OneDrive=str(self.base))
        self.assertEqual(code, 0, log)
        self.assertIn("copied to the cloud", log)
        profile, local = str(self.base / "me"), str(self.base / "local")
        self.assertEqual(
            self.ask("default", profile=profile, cloud="", localdata=local), [profile + "\\Zevs"]
        )
        self.assertEqual(
            self.ask("default", profile=profile, cloud=profile, localdata=local), [local + "\\Zevs"]
        )

    def test_a_damaged_setup_file(self) -> None:
        data = release("1.0.0")
        wrong = self.setup_file("wrong-sum", data, digest="0" * 64)
        self.refused(wrong, "damaged or was changed")
        garbage = self.setup_file("garbage", b"this is no ZIP file")
        self.refused(garbage, "cannot be read")

    def test_names_that_leave_the_folder_or_are_keys(self) -> None:
        for number, name in enumerate(
            ("../outside.txt", "a/../../outside.txt", "/rooted.txt", "c:x", ".env", "a/b./c")
        ):
            with self.subTest(name=name):
                exe = self.setup_file(f"bad{number}", release("1.0.0", **{name: "x"}))
                code, log = self.unpack(exe, self.target)
                self.assertEqual(code, 1, log)
                self.assertRegex(log, "not allowed|holds a .env file")
                self.assertEqual(list(self.base.iterdir()), [])

    def test_a_file_in_use_stops_before_anything_is_changed(self) -> None:
        self.assertEqual(self.unpack(self.one, self.target)[0], 0)
        two = self.setup_file("1.1.0", release("1.1.0", **{"new/file.txt": "new"}), "1.1.0")
        with open(self.target / "docs" / "INSTALL.md", "rb"):
            self.refused(two, "docs\\INSTALL.md is in use")
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.unpack(two, self.target)[0], 0)

    MANY = {f"many/{n:04}.txt": "x" * 2000 for n in range(2500)}

    def held_while_unpacking(self, exe: Path, pattern: str) -> None:
        """Another program holds a freshly unpacked file for 3 seconds, as a virus scanner does."""
        held = []

        def hold() -> None:
            end = time.monotonic() + 30
            while time.monotonic() < end:
                for path in self.base.glob(pattern):
                    try:
                        with open(path, "rb"):
                            held.append(time.monotonic())
                            time.sleep(3)
                        return
                    except OSError:
                        pass
                time.sleep(0.005)

        other = threading.Thread(target=hold)
        other.start()
        code, log = self.unpack(exe, self.target)
        ended = time.monotonic()
        other.join()
        self.assertEqual(code, 0, log)
        self.assertTrue(held, "the file was never held")
        self.assertGreater(ended - held[0], 2.5, "the move did not have to wait")
        self.assertEqual(self.leftovers(), [])

    def test_a_short_lived_handle_on_a_new_folder(self) -> None:
        exe = self.setup_file("many", release("1.0.0", **self.MANY))
        self.held_while_unpacking(exe, "*.new-*/many/0000.txt")

    def test_a_short_lived_handle_during_an_update(self) -> None:
        self.assertEqual(self.unpack(self.one, self.target)[0], 0)
        two = self.setup_file("many-1.1.0", release("1.1.0", **self.MANY), "1.1.0")
        self.held_while_unpacking(two, "*.new-*/many/0000.txt")

    def test_a_move_waits_for_a_handle(self) -> None:
        (self.base / "a").write_text("x")
        handle = open(self.base / "a", "rb")
        timer = threading.Timer(2, handle.close)
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(
            self.ask("move", **{"from": str(self.base / "a"), "to": str(self.base / "b")}),
            ["moved"],
        )
        self.assertTrue((self.base / "b").is_file())

    def test_folders_of_a_killed_run_are_cleared_away(self) -> None:
        stale = self.base / f"{ODD}.new-0a1b2c"
        kept = [
            self.base / f"{ODD}.old-0a1b2c",
            self.base / f"{ODD}.new-mine",
            self.base / "other.new-0a1b2c",
        ]
        for folder in (stale, *kept):
            folder.mkdir()
            (folder / "file.txt").write_text("x")
        code, log = self.unpack(self.one, self.target)
        self.assertEqual(code, 0, log)
        self.assertFalse(stale.exists())
        for folder in kept:
            self.assertTrue((folder / "file.txt").is_file(), folder.name)
        self.assertIn(f"{ODD}.old-0a1b2c", log)

    def test_the_command_line(self) -> None:
        # /quiet goes with /unpackonly only; a wrong command line is exit code 2 (a small window says how)
        code, log = self.unpack(self.one, self.target)
        self.assertEqual(code, 0, log)
        options = self.ask(
            "options",
            cases="/unpackonly /quiet|/quiet|/unpackonly /quiet /nonsense|/unpackonly|/folder=x",
        )
        self.assertEqual(options, ["True", "False", "False", "True", "True"])


@unittest.skipUnless(WINDOWS, "needs Windows and its C# compiler")
class TestInstalling(Built):
    """What "Install" does, with a fake installer and places of the test."""

    def setUp(self) -> None:
        import winreg

        self.base = self.folder()
        self.target = self.base / ODD
        self.key = f"{TEST_KEY}\\{uuid.uuid4().hex}"
        self.places = {
            "key": self.key,
            "startmenu": str(self.base / "Start menu ü"),
            "desktop": str(self.base / "Desktop ü"),
            "cloud": "",
        }
        self.registry = winreg
        self.addCleanup(self.drop, self.key)

    def drop(self, path: str) -> None:
        winreg = self.registry
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                names = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
        except FileNotFoundError:
            return
        for name in names:
            self.drop(f"{path}\\{name}")
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, TEST_KEY)
        except OSError:
            pass  # another test still has a key there

    def values(self, name: str) -> dict[str, object]:
        winreg = self.registry
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{self.key}\\{name}") as key:
                found = (winreg.EnumValue(key, i) for i in range(winreg.QueryInfoKey(key)[1]))
                return {n: v for n, v, _ in found}
        except FileNotFoundError:
            return {}

    def flow(self, **values: str) -> list[str]:
        return self.ask("flow", **{**self.places, "folder": str(self.target), **values})

    def links(self) -> list[Path]:
        return [p for n in ("startmenu", "desktop") for p in Path(self.places[n]).glob("*.lnk")]

    def test_success_makes_the_entries(self) -> None:
        out = self.flow()
        self.assertIn("result Done", out)
        self.assertEqual(len(self.links()), 2)
        entry = self.values("Uninstall")
        self.assertEqual(entry["DisplayName"], "Zevs Strategy Lab and Trader")
        self.assertEqual(entry["DisplayVersion"], "1.0.0")
        self.assertEqual(entry["Publisher"], "Zevs (zevs.app)")
        self.assertEqual(entry["InstallLocation"], str(self.target))
        self.assertIn(str(self.target / "zevs-setup-uninstall.ps1"), entry["UninstallString"])
        self.assertTrue((self.target / "zevs-setup-uninstall.ps1").is_file())
        self.assertTrue(Path(str(entry["DisplayIcon"])).is_file())
        for link in self.links():
            target, folder = self.ask("link", link=str(link))
            self.assertEqual(target, str(self.target / "zevs-setup-start.cmd"))
            self.assertEqual(folder, str(self.target))
        self.assertEqual(self.values("RunOnce"), {})

    def test_a_folder_outside_the_own_user_folder_is_asked_about_once(self) -> None:
        warned = "Other people who use this computer can change files in this folder."
        self.assertNotIn("asked outside", self.flow())
        flow = (SOURCES / "Flow.cs").read_text(encoding="utf-8")
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        for words in (warned, "Your own user folder is safer."):
            self.assertIn(words, flow)
            self.assertIn(words, script)
        self.target = self.base / "outside"
        elsewhere = {"profile": str(self.base / "home")}
        out = self.flow(**elsewhere, outside="no")
        self.assertIn("asked outside", out)
        self.assertIn("result Failed", out)
        self.assertFalse(self.target.exists(), "nothing is unpacked after a no")
        out = self.flow(**elsewhere, outside="yes")
        self.assertIn("result Done", out)
        note = (self.target / "zevs-install.folder").read_text(encoding="utf-8-sig")
        self.assertEqual(note.strip(), str(self.target))
        out = self.flow(**elsewhere, outside="no")
        self.assertIn("result Done", out)
        self.assertNotIn("asked outside", out)

    def test_without_the_desktop_icon(self) -> None:
        self.flow(icon="no")
        self.assertEqual([p.parent.name for p in self.links()], ["Start menu ü"])
        self.assertEqual(self.values("Uninstall")["ZevsDesktop"], "")
        # made once, it stays listed, so that uninstalling takes it away
        self.flow(icon="yes")
        self.flow(icon="no")
        self.assertTrue(str(self.values("Uninstall")["ZevsDesktop"]).endswith("Zevs.lnk"))

    def test_a_failure_makes_no_entry(self) -> None:
        log = "x  Stopped: Docker did not start within 5 minutes.\nx  What to do: Open Docker Desktop, finish (restart), then double-click again.\n"
        out = self.flow(code="1", log=log)
        self.assertIn("result Failed", out)
        self.assertIn(
            "words Docker did not start within 5 minutes. Open Docker Desktop, finish (restart), then press Try again.",
            out,
        )
        self.assertEqual(self.links(), [])
        self.assertEqual(self.values("Uninstall"), {})
        self.assertNotIn("asked", out)
        for code in ("2", "-1073741510"):
            self.assertIn("result Failed", self.flow(code=code))

    RESTART = (
        "x  Stopped: Windows has to restart for Docker Desktop.\n"
        "x  What to do: Restart the computer, then double-click 'Install Zevs' again. It goes on from here.\n"
    )

    def test_a_restart_goes_on_only_after_a_yes(self) -> None:
        out = self.flow(code="1", log=self.RESTART, answer="no")
        self.assertIn("result Restart", out)
        self.assertIn("asked", out)
        self.assertIn(
            "words Restart the computer (Restart, not Shut down), then open Zevs in the Start menu.",
            out,
        )
        self.assertEqual(self.values("RunOnce"), {})
        self.assertEqual(len(self.links()), 2)
        out = self.flow(code="1", log=self.RESTART, answer="yes")
        self.assertIn(
            "words Restart the computer (Restart, not Shut down). Setup then goes on by itself. "
            "If no black window opens, open Zevs in the Start menu.",
            out,
        )
        entries = self.values("RunOnce")
        self.assertEqual(list(entries), ["ZevsSetup"])
        self.assertIn(f'/c ""{self.target}\\Install Zevs.cmd""', str(entries["ZevsSetup"]))
        # done in the meantime: nothing runs after the next restart
        self.flow()
        self.assertEqual(self.values("RunOnce"), {})

    def test_the_words_of_a_success(self) -> None:
        password = (
            " Your password is in the file .env in the Zevs folder, after PLATFORM_PASSWORD=."
        )
        out = self.flow()
        self.assertIn(
            "words Zevs is installed and runs in your browser. Next time open Zevs in the Start menu."
            + password,
            out,
        )

    def test_an_icon_that_cannot_be_made(self) -> None:
        # a file where the folder should be: nothing can be written there
        blocked = self.base / "blocked"
        blocked.write_text("x")
        self.places["desktop"] = str(blocked)
        out = self.flow()
        self.assertIn("result Done", out)
        entry = self.values("Uninstall")
        self.assertEqual(entry["DisplayName"], "Zevs Strategy Lab and Trader")
        self.assertIn("zevs-setup-uninstall.ps1", str(entry["UninstallString"]))
        self.assertEqual(entry["ZevsDesktop"], "")
        self.assertTrue(str(entry["ZevsStartMenu"]).endswith("Zevs.lnk"))
        self.assertIn("open Zevs in the Start menu", out[-1])
        # and without the Start menu entry the text does not name it
        self.drop(self.key)
        self.places["desktop"] = str(self.base / "Desktop ü")
        self.places["startmenu"] = str(blocked)
        out = self.flow()
        entry = self.values("Uninstall")
        self.assertEqual(entry["ZevsStartMenu"], "")
        self.assertTrue(str(entry["ZevsDesktop"]).endswith("Zevs.lnk"))
        self.assertIn("double-click Start Zevs.cmd in the Zevs folder", out[-1])
        self.assertNotIn("Start menu", out[-1])
        out = self.flow(code="1", log=self.RESTART)
        self.assertIn(
            "words Restart the computer (Restart, not Shut down), then double-click "
            "Install Zevs.cmd in the Zevs folder.",
            out,
        )

    def test_an_update_is_offered_where_zevs_is(self) -> None:
        self.assertEqual(self.ask("proposed", **self.places), ["-"])
        self.flow()
        self.assertEqual(self.ask("proposed", **self.places), [str(self.target)])
        (self.target / "VERSION").unlink()
        self.assertEqual(self.ask("proposed", **self.places), ["-"])

    def test_the_log_that_is_named(self) -> None:
        log = "x  Stopped: no.\nx  What to do: Double-click again when you want to install it.\n"
        out = self.flow(code="1", log=log)
        self.assertIn(f"log {self.target / 'zevs-install.log'}", out)
        self.assertIn("words no. Press Try again when you want to install it.", out)
        out = self.flow(folder=os.environ["SystemDrive"] + "\\")
        self.assertTrue(
            [line for line in out if line.startswith("log ") and line.endswith("zevs-setup.log")],
            out,
        )

    def test_an_old_restart_line_of_the_log_does_not_count(self) -> None:
        self.target.mkdir()
        (self.target / "zevs-install.log").write_text(self.RESTART, encoding="utf-8-sig")
        # this run ended without a word of its own: the old lines are not its words
        self.assertIn("result Failed", self.flow(code="2"))

    def test_installed_with_a_warning(self) -> None:
        # also when the black window was closed with X, or ended with an unexpected error
        for code in ("1", "2", "-1073741510"):
            with self.subTest(code=code):
                out = self.flow(code=code, state="installed 1.0.0\n")
                self.assertIn("result DoneWithWarning", out)
                self.assertIn("PLATFORM_PASSWORD=", out[-1])
        self.assertEqual(len(self.links()), 2)
        # a state file from before this run says nothing about this run
        os.utime(self.target / "zevs-install.state", (0, 0))
        self.assertIn("result Failed", self.flow(code="1"))

    def console(self, script: str, **values: str) -> list[str]:
        target = self.base / "console"
        target.mkdir(exist_ok=True)
        for name in ("ready.txt", "zevs-install.state"):
            (target / name).unlink(missing_ok=True)
        (target / "install.ps1").write_text(script)
        return self.ask("console", folder=str(target), **values)

    STATE = 'Set-Content -LiteralPath (Join-Path $PSScriptRoot "zevs-install.state") -Value "installed 1.0.0"\n'
    WAIT = 'Set-Content -LiteralPath (Join-Path $PSScriptRoot "ready.txt") -Value "x"\nStart-Sleep -Seconds 60\n'

    def test_the_result_arrives_while_the_black_window_still_waits(self) -> None:
        for script, result in (
            (self.STATE + "exit 0\n", "Done"),
            ("exit 1\n", "Failed"),
            ("exit 3\n", "Failed"),
        ):
            with self.subTest(result=result):
                out = self.console(script)
                self.assertIn("alive True", out)
                self.assertIn(f"result {result}", out)
                self.assertIn("left False", out)
        # a code of an earlier run is not taken for this one
        (self.base / "console" / "zevs-setup.code").write_text("0\n")
        self.assertIn("code 5", self.console("Start-Sleep -Seconds 2\nexit 5\n"))

    def test_the_black_window_closed_before_the_end(self) -> None:
        out = self.console(self.WAIT, kill="yes")
        self.assertIn("alive False", out)
        self.assertIn("result Failed", out)
        out = self.console(self.STATE + self.WAIT, kill="yes")
        self.assertIn("result DoneWithWarning", out)

    def test_a_path_too_long_for_runonce(self) -> None:
        long = str(self.base / ("x" * 250))
        self.assertEqual(self.ask("restart", **self.places, folder=long), ["False"])
        self.assertEqual(self.values("RunOnce"), {})

    def test_the_folder_chosen_with_the_button(self) -> None:
        self.base.joinpath("apps").mkdir()
        (self.base / "apps" / "other.txt").write_text("x")
        self.assertEqual(
            self.ask("suggest", folder=str(self.base / "apps")), [str(self.base / "apps" / "Zevs")]
        )
        self.assertEqual(
            self.ask("suggest", folder=str(self.base / "new")), [str(self.base / "new")]
        )

    def test_the_install_button(self) -> None:
        values = {**self.places, "folder": str(self.target)}
        out = self.ask("click", **values)
        self.assertIn("button &Close", out)
        self.assertIn("status Zevs is installed", out[-2])
        self.assertIn("exit 0", out)
        self.assertEqual(len(self.links()), 2)
        out = self.ask("click", **values, code="2")
        self.assertIn("button &Try again", out)
        self.assertIn("exit 1", out)
        # a folder that is refused: said in the window, nothing runs
        out = self.ask("click", **{**values, "folder": os.environ["SystemDrive"] + "\\"})
        self.assertIn("button &Install", out)
        self.assertNotIn("installer ran", out)
        self.assertIn("directly on a drive", out[-2])
        # closed without installing
        self.assertIn("exit 1", out)

    def test_the_command_for_after_the_restart_starts_the_file(self) -> None:
        for name in (ODD, "a [1] & (b) 'c' !e ^f"):
            target = self.base / name
            target.mkdir()
            (target / "Install Zevs.cmd").write_text('@echo off\necho ran>"%~dp0ran.txt"\n')
            with self.subTest(name=name):
                self.assertEqual(self.ask("restart", **self.places, folder=str(target)), ["True"])
                command = str(self.values("RunOnce")["ZevsSetup"])
                subprocess.run(command, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertTrue((target / "ran.txt").is_file())

    def test_the_zevs_icon_starts_or_goes_on_installing(self) -> None:
        script = (SOURCES / "zevs-setup-start.cmd").read_bytes()
        states = (
            (None, "install"),
            ("docker-installed-restart-needed\r\n", "install"),
            ("installed 1.0.0\r\n", "start"),
            ("installed 1.0.0\r\nbuilt\r\n", "start"),
            ("installed 0.9.0\r\n", "install"),
        )
        for name in (ODD, "Zevs & (two) 100% a %d !b ^c"):
            target = self.base / name
            target.mkdir()
            (target / "zevs-setup-start.cmd").write_bytes(script)
            (target / "VERSION").write_bytes(b"1.0.0\n")
            for kind, file in (("install", "Install Zevs.cmd"), ("start", "Start Zevs.cmd")):
                (target / file).write_bytes(
                    f'@echo off\r\necho {kind}>>"%~dp0ran.txt"\r\n'.encode("ascii")
                )
            for state, expected in states:
                with self.subTest(name=name, state=state):
                    (target / "ran.txt").unlink(missing_ok=True)
                    (target / "zevs-install.state").unlink(missing_ok=True)
                    if state:
                        (target / "zevs-install.state").write_bytes(state.encode("ascii"))
                    command = f'cmd /d /c ""{target}\\zevs-setup-start.cmd""'
                    subprocess.run(
                        command, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW, check=True
                    )
                    self.assertEqual((target / "ran.txt").read_text().split(), [expected])

    def test_the_console_window_runs_install_ps1_of_the_folder(self) -> None:
        for name in (ODD, "a [1] & (b) 'c' %d !e"):
            target = self.base / name
            target.mkdir()
            (target / "install.ps1").write_text(
                'Set-Content -LiteralPath (Join-Path $PSScriptRoot "ran.txt") -Value $PSScriptRoot -Encoding UTF8\nexit 7\n'
            )
            with self.subTest(name=name):
                self.assertIn("code 7", self.ask("console", folder=str(target)))
                self.assertEqual((target / "ran.txt").read_text("utf-8-sig").strip(), str(target))

    def test_the_installer_still_asks_for_a_restart_in_these_words(self) -> None:
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertEqual(script.count('"' + build_setup.RESTART_ADVICE), 4)
        flow = (SOURCES / "Flow.cs").read_text(encoding="utf-8")
        self.assertIn(f'RestartAdvice = "{build_setup.RESTART_ADVICE}"', flow)


# install.ps1 with every program replaced: Docker is never called
STUBS = r"""
function Find-Docker { if ("%(docker)s" -eq "yes") { "docker" } }
function Read-Docker([string[]]$Arguments) { return , @() }
function Invoke-Docker([string[]]$Arguments) {
    Add-Content -LiteralPath (Join-Path $PSScriptRoot "calls.txt") -Value ($Arguments -join " ")
    return %(code)s
}
function Read-Answer([string]$Question) {
    if ($Question -like "To delete them*") { "" } else { "%(answer)s" }
}
"""


@unittest.skipUnless(WINDOWS, "needs Windows PowerShell")
class TestUninstalling(Built):
    """The real uninstall.ps1 with what setup wrote next to it. The registry key is a test key."""

    setUp = TestInstalling.setUp
    drop = TestInstalling.drop
    values = TestInstalling.values
    links = TestInstalling.links

    def installed(self, answer: str = "yes", code: str = "0", docker: str = "yes") -> None:
        self.ask("flow", **self.places, folder=str(self.target))
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        (self.target / "install.ps1").write_text(
            script + STUBS % {"answer": answer, "code": code, "docker": docker},
            encoding="utf-8-sig",
        )
        (self.target / "uninstall.ps1").write_bytes((ROOT / "uninstall.ps1").read_bytes())

    def run_script(self, name: str, *arguments: str) -> int:
        system = os.environ["SystemRoot"] + "\\System32"
        env = {**os.environ, "PATH": system}
        done = subprocess.run(
            [
                system + "\\WindowsPowerShell\\v1.0\\powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
            ]
            + ["-File", str(self.target / name), *arguments],
            capture_output=True,
            input=b"\n",
            env=env,
            timeout=90,
        )
        return done.returncode

    def from_installed_apps(self) -> int:
        return self.run_script("zevs-setup-uninstall.ps1", *self.keys())

    def keys(self) -> list[str]:
        return ["-Key", f"HKCU:\\{self.key}\\Uninstall", "-RunOnce", f"HKCU:\\{self.key}\\RunOnce"]

    def assert_gone(self, gone: bool) -> None:
        self.assertEqual(self.links() == [], gone)
        self.assertEqual(self.values("Uninstall") == {}, gone)
        # what the icons run stays as long as they do
        self.assertEqual((self.target / "zevs-setup-start.cmd").exists(), not gone)

    def test_without_docker_the_entries_can_still_go(self) -> None:
        self.installed(docker="no", answer="no")
        self.assertEqual(self.from_installed_apps(), 0)
        self.assert_gone(False)
        self.installed(docker="no", answer="yes")
        self.assertEqual(self.from_installed_apps(), 0)
        self.assert_gone(True)
        self.assertFalse((self.target / "calls.txt").exists(), "Docker is not called")

    def test_from_installed_apps(self) -> None:
        self.installed()
        self.assertEqual(self.from_installed_apps(), 0)
        self.assertIn(" down", (self.target / "calls.txt").read_text())
        self.assert_gone(True)

    def test_a_no_keeps_everything(self) -> None:
        self.installed(answer="no")
        self.assertEqual(self.from_installed_apps(), 0)
        self.assertFalse((self.target / "calls.txt").exists())
        self.assert_gone(False)

    def test_a_docker_error_keeps_everything(self) -> None:
        self.installed(code="1")
        self.assertEqual(self.from_installed_apps(), 1)
        self.assert_gone(False)

    def test_the_entries_of_another_folder_stay(self) -> None:
        self.installed()
        other = self.base / "other"
        other.mkdir()
        (other / "zevs-setup-uninstall.ps1").write_bytes(
            (self.target / "zevs-setup-uninstall.ps1").read_bytes()
        )
        mine, self.target = self.target, other
        (other / "zevs-setup-start.cmd").write_text("")
        self.assertEqual(
            self.run_script("zevs-setup-uninstall.ps1", "-RemoveOnly", *self.keys()), 0
        )
        self.assert_gone(False)
        self.assertTrue((mine / "zevs-setup-start.cmd").exists())

    def run_once(self, command: str | None = None) -> dict[str, object]:
        if command is not None:
            winreg = self.registry
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.key + "\\RunOnce") as key:
                winreg.SetValueEx(key, "ZevsSetup", 0, winreg.REG_SZ, command)
        return self.values("RunOnce")

    def test_what_would_run_after_a_restart_goes_too_if_it_is_this_folders(self) -> None:
        self.installed()
        other = f'"cmd.exe" /c ""{self.base}\\elsewhere\\Install Zevs.cmd""'
        self.run_once(other)
        self.assertEqual(self.from_installed_apps(), 0)
        self.assertEqual(self.run_once(), {"ZevsSetup": other})
        self.installed()
        self.run_once(f'"cmd.exe" /c ""{str(self.target).upper()}\\Install Zevs.cmd""')
        self.assertEqual(self.from_installed_apps(), 0)
        self.assertEqual(self.run_once(), {})

    def test_a_locked_icon_keeps_the_entry_to_try_again(self) -> None:
        for docker in ("yes", "no"):
            self.installed(docker=docker)
            link = self.links()[0]
            # opened by Python: Windows refuses to delete it
            with link.open("rb"):
                self.assertEqual(self.from_installed_apps(), 0)
                self.assertTrue(link.exists())
                self.assertNotEqual(self.values("Uninstall"), {}, docker)
                self.assertTrue((self.target / "zevs-setup-start.cmd").exists(), docker)
            self.assertEqual(self.from_installed_apps(), 0)
            self.assert_gone(True)

    def test_uninstall_zevs_cmd_calls_the_helper(self) -> None:
        # uninstall.ps1 of a release after 1.0.0; the helper here is a stand-in that only notes the call
        self.installed()
        (self.target / "zevs-setup-uninstall.ps1").write_text(
            'param([switch]$RemoveOnly)\nSet-Content -LiteralPath (Join-Path $PSScriptRoot "removed.txt") -Value "$RemoveOnly"\n'
        )
        self.assertEqual(self.run_script("uninstall.ps1"), 0)
        self.assertEqual((self.target / "removed.txt").read_text().strip(), "True")


@unittest.skipUnless(WINDOWS, "needs Windows and its C# compiler")
class TestTheWindow(Built):
    def test_it_fits_and_can_be_read_at_every_scaling(self) -> None:
        keep = os.environ.get("ZEVS_SETUP_PICTURES")
        temp = self.folder()
        stopped = {
            "outcome": "Failed",
            "what": "This computer has 4 GB of memory; Zevs needs a computer with at least 8 GB.",
            "fix": "Use a computer with more memory.",
            "logpath": r"C:\Users\<your name>\Zevs\zevs-install.log",
        }
        for dpi in (96, 120, 144, 192):
            for state, extra in (("start", {}), ("stopped", stopped)):
                png = Path(keep or temp, f"setup-{dpi * 100 // 96}-{state}.png")
                lines = self.ask(
                    "picture",
                    folder=r"C:\Users\<your name>\Zevs",
                    dpi=str(dpi),
                    png=str(png),
                    **extra,
                )
                rows = [line.split("|", 4) for line in lines]
                self.assertEqual(len(rows), 13)
                for kind, tab, outside, cut, name in rows:
                    with self.subTest(dpi=dpi, state=state, control=name or kind):
                        self.assertEqual(outside, "False")
                        self.assertEqual(cut, "False")
                        if tab != "10" or state != "start":
                            self.assertTrue(name)
                self.assertEqual(sorted(int(r[1]) for r in rows), list(range(13)))
                self.assertGreater(png.stat().st_size, 5000)

    def test_every_message_of_the_installer_fits(self) -> None:
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        page = "https://docs.docker.com/desktop/setup/install/windows-install/"

        def filled(text: str) -> str:
            text = text.replace("$($script:DockerPage)", page)
            # a number, a folder or a name stands where a variable does
            return re.sub(
                r"\$\((?:[^()]|\([^()]*\))*\)|\$[\w:]+",
                lambda _: r"C:\Users\<your name>\Zevs",
                text,
            )

        quoted = r'"((?:[^"`\n]|`.)*)"'
        pairs = re.findall(
            rf"(?:Stop-Install|Confirm-NewKeys|Confirm-Build) {quoted} {quoted}", script
        )
        named = dict(re.findall(rf"\$(unsaid|again|not|later) = {quoted}", script))
        pairs += [(named["unsaid"], named["again"]), (named["not"], named["later"])]
        self.assertGreater(len(pairs), 28)
        messages = "\n".join(f"{filled(what)}|{filled(fix)}" for what, fix in pairs)
        logpath = r"C:\Users\<your name>\Zevs\zevs-install.log"
        out = self.ask("fits", messages=messages, logpath=logpath)
        self.assertEqual(out, [f"measured {dpi}" for dpi in (96, 120, 144, 192)])


@unittest.skipUnless(WINDOWS, "needs Windows and its C# compiler")
class TestTheBuild(Built):
    def test_the_same_input_gives_the_same_bytes(self) -> None:
        data = release("1.0.0")
        first = self.setup_file("1.0.0", data)
        again = build_setup.compile_setup(
            data, sha(data), "1.0.0", self.folder() / "again.exe", sources=SOURCES
        )
        self.assertEqual(first.read_bytes(), again.read_bytes())

    def test_a_zip_that_holds_the_first_letters_of_the_metadata(self) -> None:
        # the release holds tools/build_setup.py, which names them
        data = release("1.0.0", **{"tools/build_setup.py": "BSJB" + "\xff" * 64})
        first = self.setup_file("letters", data)
        again = build_setup.compile_setup(
            data, sha(data), "1.0.0", self.folder() / "again.exe", sources=SOURCES
        )
        self.assertEqual(first.read_bytes(), again.read_bytes())
        self.assertIn(data, first.read_bytes())

    def test_nothing_of_this_computer_is_in_the_file(self) -> None:
        content = self.setup_file("1.0.0", release("1.0.0")).read_bytes()
        words = [str(ROOT), str(Path.home()), Path.home().name, tempfile.gettempdir(), ".pdb"]
        for word in words:
            for encoded in (word.encode("utf-8"), word.encode("utf-16-le")):
                self.assertNotIn(encoded.lower(), content.lower())
        self.assertIn("Zevs Strategy Lab and Trader".encode("utf-16-le"), content)
        self.assertIn(b"asInvoker", content)

    def test_dist(self) -> None:
        dist = self.folder()
        data = release("1.0.0")
        (dist / "zevs-1.0.0.zip").write_bytes(data)
        with self.assertRaisesRegex(SystemExit, "SHA256SUMS is missing"):
            build_setup.build(dist, "1.0.0")
        (dist / "SHA256SUMS").write_text(f"{'0' * 64}  zevs-1.0.0.zip\n")
        with self.assertRaisesRegex(SystemExit, "does not match"):
            build_setup.build(dist, "1.0.0")
        line = f"{sha(data)}  zevs-1.0.0.zip\n"
        (dist / "SHA256SUMS").write_text(line)
        for _ in range(2):
            out = build_setup.build(dist, "1.0.0")
        expected = line + f"{sha(out.read_bytes())}  Zevs-Setup-1.0.0.exe\n"
        self.assertEqual((dist / "SHA256SUMS").read_bytes(), expected.encode("ascii"))

    def test_a_zip_that_is_not_this_release(self) -> None:
        with self.assertRaisesRegex(SystemExit, "version 1.1.0, not 1.0.0"):
            build_setup.check_payload(release("1.1.0"), "1.0.0")
        with self.assertRaisesRegex(SystemExit, "restart"):
            build_setup.check_payload(release("1.0.0", **{"install.ps1": "Please reboot"}), "1.0.0")


def setUpModule() -> None:
    Built.out = tempfile.TemporaryDirectory()
    Built.cache = {}


def tearDownModule() -> None:
    Built.out.cleanup()


if __name__ == "__main__":
    unittest.main()
