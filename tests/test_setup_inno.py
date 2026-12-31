"""
The setup file for Windows (Inno Setup). Three kinds of tests:

- the build tool, with made-up releases;
- the script zevs.iss, read as text: the wizard and the uninstaller cannot run in a test, a setup file is never run;
- the three scripts setup puts into the folder, run in temporary folders with stand-ins. Docker is never called.

The tests that compile need ISCC.exe (the variable ZEVS_ISCC, or ../inno/ISCC.exe beside the repository).

SPDX-License-Identifier: AGPL-3.0-only
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests.tree import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import build_setup_inno as build
import scan

SCRIPT = (build.SOURCES / "zevs.iss").read_text(encoding="utf-8")
ISCC = Path(os.environ.get("ZEVS_ISCC") or ROOT.parent / "inno" / "ISCC.exe")
WINDOWS = sys.platform == "win32"
POWERSHELL = (
    os.environ.get("SystemRoot", "") + "\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
)
# spaces, non-English letters and characters that cmd reads
ODD = "My Zevs ünïcode Ωж & (two) 100% a %d !b ^c"


def section(start: str, end: str = "\nend;") -> str:
    """A part of the script, from `start` to the next `end`."""
    at = SCRIPT.index(start)
    return SCRIPT[at : SCRIPT.index(end, at)]


def release(extra: dict[str, str] | None = None, version: str = "1.1.0") -> bytes:
    files = {
        "VERSION": version + "\n",
        "install.ps1": f"# {build.RESTART_ADVICE} again\n",
        "images.lock.yml": "services: {}\n",
        "dashboard/app.py": "",
        "platform/api/tests/x.py": "",
        # as in the real release: a second file of the name VERSION, listed before the one at the top
        "sub/VERSION": "a licence note\n",
        **(extra or {}),
    }
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, text in files.items():
            archive.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), text)
    return data.getvalue()


def unpacked_version(files_iss: str) -> str:
    """
    The source file that the script's ExtractTemporaryFile gets. Inno compares the file name alone, without the
    folder, and takes the first entry of [Files] that has it.
    """
    wanted = re.search(r"VersionName = '([^']+)';", SCRIPT)
    name = (
        wanted.group(1)
        if wanted
        else re.search(r"ExtractTemporaryFile\('([^']+)'\)", SCRIPT).group(1)
    )
    for line in files_iss.splitlines():
        entry = re.match(
            r'Source: "([^"]+)"(?:; DestDir: "[^"]*")?(?:; DestName: "([^"]+)")?', line
        )
        if entry and (entry[2] or entry[1].rpartition("\\")[2]).lower() == name.lower():
            return entry[1]
    return ""


def public_keys(folder: Path) -> tuple[Path, Path]:
    """Two files that look like public keys; for tests that do not compile."""
    paths = (folder / "main.issigpub", folder / "spare.issigpub")
    for number, path in enumerate(paths):
        path.write_text(f"format issig-public-key\nkey-id {number}\n")
    return paths


def throwaway_keys(folder: Path) -> tuple[Path, Path]:
    """Two real key pairs, made with the ISSigTool beside the compiler and thrown away with the folder."""
    tool = str(ISCC.with_name("ISSigTool.exe"))
    paths = []
    for name in ("main", "spare"):
        private, public = folder / f"{name}.isprivatekey", folder / f"{name}.issigpub"
        for command in (["generate-private-key"], ["export-public-key", str(public)]):
            subprocess.run(
                [tool, f"--key-file={private}", *command],
                check=True,
                capture_output=True,
                timeout=60,
            )
        paths.append(public)
    return paths[0], paths[1]


def setup_sources(keys: tuple[Path, ...]) -> dict[str, bytes]:
    """platform/setup-inno as a release ZIP holds it, with these keys."""
    paths = dict(zip(build.KEY_NAMES, keys, strict=True))
    for name in ("zevs.iss", "before.txt", "zevs.ico", "wizard.png"):
        paths[name] = build.SOURCES / name
    paths |= {path.name: path for path in build.OWN.values()}
    return {f"platform/setup-inno/{name}": path.read_bytes() for name, path in paths.items()}


class Folder(unittest.TestCase):
    def folder(self) -> Path:
        made = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(made.cleanup)
        return Path(made.name).resolve()


class Files(Folder):
    def test_reads_a_release(self):
        version, files = build.read_release(release())
        self.assertEqual(version, "1.1.0")
        self.assertIn("dashboard\\app.py", files)

    def test_refuses_names_that_leave_the_folder_or_hold_keys(self):
        for name in ("../x", "a/../../x", "/x", ".env", "a/.ENV/..", "c:x", "a{b", "a.", "a "):
            with self.subTest(name), self.assertRaises(SystemExit):
                build.check_name(name)
        with self.assertRaises(SystemExit):
            build.read_release(release({".env": "KEY=1"}))
        self.assertEqual(build.check_name(".env.example"), ".env.example")

    def test_a_zip_that_is_not_a_release(self):
        with self.assertRaisesRegex(SystemExit, "restart"):
            build.read_release(release({"install.ps1": "Please reboot"}))
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("VERSION", "1.1.0\n")
            archive.writestr("install.ps1", build.RESTART_ADVICE)
        with self.assertRaisesRegex(SystemExit, "no images.lock.yml"):
            build.read_release(data.getvalue())
        build.read_release(data.getvalue(), test=True)

    def test_version_is_not_copied_by_inno(self):
        text = build.files_section(["VERSION", "a.txt", "dashboard\\app.py"])
        lines = [line for line in text.splitlines() if "{#Staging}\\VERSION" in line]
        self.assertEqual(
            lines,
            ['Source: "{#Staging}\\VERSION"; DestName: "zevs-setup.version"; Flags: dontcopy'],
        )
        self.assertIn(
            'DestDir: "{app}\\dashboard"; Flags: ignoreversion overwritereadonly; Check: UseOwn',
            text,
        )
        # a downloaded release takes their place, without its VERSION and never with a .env
        downloaded = [line for line in text.splitlines() if "{tmp}\\newest" in line]
        self.assertEqual(len(downloaded), 1)
        for part in ('Excludes: "\\VERSION,\\.env"', "external", "Check: UseNewest"):
            self.assertIn(part, downloaded[0])
        own = build.files_section(["zevs-setup-run.cmd"])
        self.assertNotIn("UseOwn", own)

    def test_the_version_that_is_unpacked_is_the_one_at_the_top(self):
        _, files = build.read_release(release())
        text = build.files_section(list(files))
        self.assertEqual(unpacked_version(text), "{#Staging}\\VERSION")
        self.assertIn("ExtractTemporaryFile(VersionName);", SCRIPT)
        self.assertEqual(SCRIPT.count("ExtractTemporaryFile("), 1)

    def test_a_file_of_the_name_setup_needs_is_refused(self):
        for name in ("zevs-setup.version", "sub\\Zevs-Setup.Version"):
            with self.assertRaisesRegex(SystemExit, "needs for itself"):
                build.files_section(["VERSION", name])

    def test_the_files_of_setup_are_copied_first_the_start_script_before_all(self):
        names = [
            ".env.example",
            "dashboard\\app.py",
            "start.ps1",
            "install.ps1",
            "VERSION",
            *build.OWN,
        ]
        lines = build.files_section(names).split("\n[Dirs]")[0].splitlines()[1:]
        copied = [line.split('"')[1].rpartition("\\")[2] for line in lines]
        self.assertEqual(copied[0], "zevs-setup-start.cmd")
        self.assertEqual(set(copied[: len(build.OWN)]), set(build.OWN))
        self.assertEqual(copied[-2:], ["VERSION", "*"])
        # "Start Zevs.cmd" of an earlier version runs these: they are new before anything else of the release
        self.assertEqual(copied[len(build.OWN) : len(build.OWN) + 2], ["install.ps1", "start.ps1"])

    def test_every_folder_of_the_release_goes_when_empty(self):
        text = build.files_section(["a\\b\\c.txt", "d\\e.txt", "f.txt"])
        dirs = text[text.index("[Dirs]") :].splitlines()[1:]
        self.assertEqual(
            dirs,
            [
                f'Name: "{{app}}\\{name}"; Flags: uninsalwaysuninstall'
                for name in ("a", "a\\b", "d")
            ],
        )

    def test_every_file_is_listed_with_its_sum(self):
        names = [f"f{number}" for number in range(450)] + ["it's"]
        text = build.file_list({name: "a" * 64 for name in names})
        self.assertEqual(text.count("List.Add('" + "a" * 64), len(names))
        self.assertIn("it''s", text)
        self.assertIn("AddReleaseFiles2(List);", text)
        text = build.file_list({"zevs-setup-run.cmd": "b" * 64, "x": "a" * 64})
        own = text[text.index("procedure AddOwnFiles0") :]
        self.assertIn("zevs-setup-run.cmd", own)
        self.assertNotIn("'" + "a" * 64, own)

    def test_stage_holds_the_release_and_our_files(self):
        _, files = build.read_release(release())
        work = self.folder()
        staging, parts = build.stage(work, files, public_keys(self.folder()))
        self.assertEqual(set(build.digests(staging)), set(files) | set(build.OWN))
        for name in ("zevs-setup-run.cmd", "zevs-setup-start.cmd", "zevs-setup-remove.ps1"):
            data = (staging / name).read_bytes()
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), name)
        for name in ("zevs-small.png", "wizard.png"):
            self.assertTrue((parts / name).read_bytes().startswith(b"\x89PNG"), name)
        times = {int(p.stat().st_mtime) for p in work.rglob("*") if p.is_file()}
        self.assertEqual(times, {build.FIXED_TIME})

    def test_reads_the_list_of_the_compiler(self):
        log = "   Compressing: \\\\?\\C:\\t\\files\\a.txt\n   Compressing: C:\\t\\files\\b\\c  (1.0)\n"
        self.assertEqual(build.compiled_names(log, Path("C:\\t\\files")), ["a.txt", "b\\c"])

    def test_reads_the_processor_of_a_program(self):
        for value in (0x14C, build.X64):
            data = b"MZ".ljust(0x3C, b"\0") + (0x40).to_bytes(4, "little")
            data += b"PE\0\0" + value.to_bytes(2, "little")
            self.assertEqual(build.machine(data), value)
        with self.assertRaises(SystemExit):
            build.machine(b"PK" + bytes(100))


@mock.patch.object(scan, "find", return_value=None)
class Release(Folder):
    """What build() does with dist, with the compiler replaced."""

    def setUp(self) -> None:
        self.dist = self.folder()
        self.keys = public_keys(self.folder())
        self.zip_of(setup_sources(self.keys))
        self.iscc = self.dist / "ISCC.exe"
        self.iscc.write_bytes(b"")
        patched = mock.patch.object(build, "KEY_FILES", self.keys)
        patched.start()
        self.addCleanup(patched.stop)

    def zip_of(self, extra: dict[str, bytes], version: str = "1.1.0") -> None:
        self.data = release(extra, version)
        (self.dist / "zevs-1.1.0.zip").write_bytes(self.data)
        self.line = f"{hashlib.sha256(self.data).hexdigest()}  zevs-1.1.0.zip\n"
        (self.dist / "SHA256SUMS").write_text(self.line)

    def build(self, test: bool = False, compiled=None) -> Path:
        def stand_in(iscc, version, files, name, test, keys, out):
            out.write_bytes(b"a program")

        with (
            mock.patch.object(build, "compile_setup", compiled or stand_in),
            redirect_stdout(io.StringIO()),
        ):
            return build.build(self.dist, "1.1.0", self.iscc, test=test)

    def sums(self) -> str:
        return (self.dist / "SHA256SUMS").read_text()

    def test_a_release_gets_its_line(self, _find) -> None:
        for _ in range(2):
            out = self.build()
        own = hashlib.sha256(out.read_bytes()).hexdigest()
        self.assertEqual(self.sums(), self.line + f"{own}  Zevs-Setup-1.1.0.exe\n")

    def test_a_test_file_gets_no_line(self, _find) -> None:
        with mock.patch.object(scan, "check") as check:
            self.assertEqual(self.build(test=True).name, "Zevs-Setup-1.1.0-TEST.exe")
        names = [path.name for path in check.call_args.args[0]]
        self.assertEqual(names, ["zevs-1.1.0.zip", "Zevs-Setup-1.1.0-TEST.exe"])
        self.assertEqual(self.sums(), self.line)

    def test_the_zip_must_be_the_one_of_the_sums_and_of_this_version(self, _find) -> None:
        (self.dist / "SHA256SUMS").write_text(f"{'0' * 64}  zevs-1.1.0.zip\n")
        with self.assertRaisesRegex(SystemExit, "does not match"):
            self.build()
        (self.dist / "SHA256SUMS").unlink()
        with self.assertRaisesRegex(SystemExit, "SHA256SUMS is missing"):
            self.build()
        self.zip_of(setup_sources(self.keys), version="1.0.0")
        with self.assertRaisesRegex(SystemExit, "version 1.0.0, not 1.1.0"):
            self.build()

    def test_a_build_that_stops_leaves_nothing_that_looks_finished(self, _find) -> None:
        self.build()
        stopped = mock.Mock(side_effect=SystemExit("stopped"))
        with self.assertRaisesRegex(SystemExit, "stopped"):
            self.build(compiled=stopped)
        self.assertFalse((self.dist / "Zevs-Setup-1.1.0.exe").exists())
        self.assertEqual(self.sums(), self.line)

    def test_a_reported_file_gets_no_line(self, _find) -> None:
        with mock.patch.object(scan, "check", side_effect=SystemExit("REPORTED")):
            with self.assertRaisesRegex(SystemExit, "REPORTED"):
                self.build()
        self.assertEqual(self.sums(), self.line)

    def test_a_program_removed_by_the_scanner_stops_the_build(self, _find) -> None:
        def compiler(command, **_):
            staging = Path(command[2].split("=", 1)[1])
            log = "".join(f"   Compressing: {staging / name}\n" for name in build.digests(staging))
            return mock.Mock(returncode=0, stdout=log, stderr="")

        _, files = build.read_release(self.data)
        with mock.patch.object(build.subprocess, "run", compiler):
            with self.assertRaisesRegex(SystemExit, "removed or locked"):
                build.compile_setup(
                    self.iscc, "1.1.0", files, "setup", False, build.KEY_FILES, self.dist / "x.exe"
                )

    def test_a_release_takes_only_the_keys_of_the_repository(self, _find) -> None:
        keys = public_keys(self.folder())
        with self.assertRaisesRegex(SystemExit, "only the setup keys of the repository"):
            build.build(self.dist, "1.1.0", self.iscc, keys=keys)
        with mock.patch.object(build, "KEY_FILES", (self.dist / "a", self.dist / "b")):
            for test in (False, True):
                with self.assertRaisesRegex(SystemExit, "public setup key is missing"):
                    build.build(self.dist, "1.1.0", self.iscc, test=test)
        self.assertEqual(self.sums(), self.line)

    def test_a_release_takes_the_setup_files_of_the_zip_only(self, _find) -> None:
        # the ZIP of setUp holds what the folder holds: that passes, also with other line ends in a script
        script = "platform/setup-inno/zevs-setup-run.cmd"
        sources = setup_sources(self.keys)
        for data in (sources[script], sources[script].replace(b"\r\n", b"\n")):
            self.zip_of({**sources, script: data})
            self.assertTrue(self.build().is_file())
        (self.dist / "Zevs-Setup-1.1.0.exe").unlink()
        self.zip_of(sources)
        other = public_keys(self.folder())[0]
        other.write_text("format issig-public-key\nkey-id 7\n")
        with mock.patch.object(build, "KEY_FILES", (other, self.keys[1])):
            with self.assertRaisesRegex(SystemExit, "setup_public.issigpub is not the file"):
                self.build()
            # a test build may hold other keys
            self.build(test=True)
        for name in sources:
            with self.subTest(name):
                self.zip_of({**sources, name: sources[name] + b"changed"})
                with self.assertRaisesRegex(SystemExit, re.escape(f"{name} is not the file")):
                    self.build()
                self.assertFalse((self.dist / "Zevs-Setup-1.1.0.exe").exists())
                self.assertEqual(self.sums(), self.line)
        self.zip_of({})
        with self.assertRaisesRegex(SystemExit, "is not the file of the ZIP"):
            self.build()

    def test_what_is_no_public_key_is_refused(self, _find) -> None:
        main, spare = public_keys(self.folder())
        private = self.dist / "private"
        private.write_text("format issig-private-key\n")
        for keys, words in (
            ((main,), "two setup keys"),
            ((main, main), "the same key"),
            ((main, private), "not a public key"),
        ):
            with self.assertRaisesRegex(SystemExit, words):
                build.check_keys(keys)
        build.check_keys((main, spare))

    def test_without_a_scanner_a_release_says_not_to_publish(self, _find) -> None:
        words = "NOT SCANNED: do not sign or publish these files."
        for test in (False, True):
            said = io.StringIO()
            with (
                mock.patch.object(scan, "check", return_value=False),
                mock.patch.object(build, "compile_setup", lambda *a: a[-1].write_bytes(b"x")),
                redirect_stdout(said),
            ):
                build.build(self.dist, "1.1.0", self.iscc, test=test)
            self.assertEqual(words in said.getvalue(), not test, said.getvalue())

    def test_zip_and_setup_are_scanned(self, _find) -> None:
        with mock.patch.object(scan, "check") as check:
            self.build()
        names = [path.name for path in check.call_args.args[0]]
        self.assertEqual(names, ["zevs-1.1.0.zip", "Zevs-Setup-1.1.0.exe"])


@unittest.skipUnless(WINDOWS and ISCC.is_file(), "needs Windows and ISCC.exe of Inno Setup")
class Compiled(Folder):
    """The real compiler and throwaway keys. The file is only read, never run."""

    @classmethod
    def setUpClass(cls) -> None:
        made = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(made.cleanup)
        cls.keys = throwaway_keys(Path(made.name))

    def compiled(self, test: bool = False) -> bytes:
        _, files = build.read_release(release())
        out = self.folder() / "setup.exe"
        build.compile_setup(ISCC, "1.1.0", files, "setup", test, self.keys, out)
        return out.read_bytes()

    def test_the_script_compiles_to_a_64_bit_file_without_traces_of_this_computer(self) -> None:
        data = self.compiled()
        self.assertEqual(build.machine(data), build.X64)
        for word in (str(ROOT), str(Path.home()), Path.home().name, tempfile.gettempdir(), ".pdb"):
            for encoded in (word.encode("utf-8"), word.encode("utf-16-le")):
                self.assertNotIn(encoded.lower(), data.lower(), "a trace of this computer")

    def test_the_release_1_1_0_compiles(self) -> None:
        # the made-up ZIP once hid two files of the name VERSION
        real = ROOT.parents[1] / "release-tools" / "signed" / "zevs-free-1.1.0" / "zevs-1.1.0.zip"
        if not real.is_file():
            self.skipTest("the signed zevs-1.1.0.zip is not on this computer")
        version, files = build.read_release(real.read_bytes())
        self.assertGreater(sum(name.rpartition("\\")[2] == "VERSION" for name in files), 1)
        names = [*files, *build.OWN]
        self.assertEqual(unpacked_version(build.files_section(names)), "{#Staging}\\VERSION")
        out = self.folder() / "setup.exe"
        build.compile_setup(ISCC, version, files, "setup", False, self.keys, out)
        self.assertGreater(out.stat().st_size, 1_000_000)

    def test_the_same_input_gives_the_same_bytes(self) -> None:
        self.assertEqual(self.compiled(), self.compiled())


class Script(unittest.TestCase):
    def test_setup_is_a_64_bit_program_of_this_user_only(self):
        for line in ("SetupArchitecture=x64", "RedirectionGuard=no", "PrivilegesRequired=lowest"):
            self.assertIn(f"\n{line}\n", SCRIPT)
        self.assertNotIn("HKLM", SCRIPT)

    def test_nothing_switches_the_script_policy_off_or_hides(self):
        for path in (*build.SOURCES.iterdir(), ROOT / "tools" / "build_setup_inno.py"):
            if path.suffix in (".ico", ".png") or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8").lower()
            for word in (
                "bypass",
                "unrestricted",
                "-encodedcommand",
                "-windowstyle hidden",
                "sw_hide",
            ):
                self.assertNotIn(word, text, path.name)

    def test_no_link_type_is_made(self):
        self.assertNotIn("URL Protocol", SCRIPT)
        self.assertNotIn("[Registry]", SCRIPT)

    def test_the_registry_is_written_for_two_things_only(self):
        writes = re.findall(r"RegWrite\w+\(.*", SCRIPT)
        self.assertEqual(len(writes), 3)
        self.assertIn(
            "if Newest then RegWriteStringValue(HKCU, OwnEntry, 'DisplayVersion', Target);", SCRIPT
        )
        ask = section("procedure AskToGoOn")
        self.assertLess(ask.index("<> IDYES then exit;"), ask.index("RegWriteStringValue"))
        self.assertIn("Length(Command) > 260", ask)
        # the folder, to offer it again, only while the file with the keys is there
        self.assertIn(
            "if FileExists(Folder + '\\.env') then RegWriteStringValue(HKCU, RememberKey", SCRIPT
        )
        self.assertIn("RegDeleteKeyIncludingSubkeys(HKCU, RememberKey)", SCRIPT)

    def test_nothing_of_the_person_is_named_for_deletion(self):
        for word in ("[UninstallDelete]", "[InstallDelete]", "DelTree", "filesandordirs"):
            self.assertNotIn(word, SCRIPT)
        deleted = set(re.findall(r"DeleteFile\(([^;]*)\);", SCRIPT))
        self.assertEqual(
            deleted,
            {
                "Desktop",
                "Folder + '\\zevs-setup-uninstall.ps1'",
                "Folder + '\\' + Marker",
                "CopyFolder + '\\' + Marker",
                "Folder + '\\' + RemovedNote",
                "Folder + '\\VERSION'",
            },
        )

    def test_places_that_are_refused(self):
        check = section("function CheckFolder(", "\nfunction DefaultFolder")
        for words in (
            "Choose a folder for Zevs.",
            "cannot be put on a network path",
            "Write the whole path",
            "directly on a drive",
            "Windows or Program Files",
            "cannot be put on a network drive",
            "too long",
            "not empty and is not a Zevs folder",
            "cannot be read",
            "newer than",
        ):
            self.assertIn(words, check)
        self.assertIn("LongestPath = 150;", SCRIPT)
        for folder in ("{win}", "{commonpf32}", "{commonpf64}"):
            self.assertIn(f"ExpandConstant('{folder}')", check)

    def test_what_a_person_may_carry_into_a_new_folder(self):
        carried = section("function Carried(")
        for name in (".env", "docker-compose.override.yml", "zevs-install.log", "desktop.ini"):
            self.assertIn(f"{name}|", carried)

    def test_an_unfinished_run_can_be_run_again(self):
        check = section("function CheckFolder(", "\nfunction DefaultFolder")
        self.assertIn("if not Zevs and (Begun = '') then", check)
        self.assertIn("ComparePackedVersion(Other, Found) > 0", check)

    def test_the_default_folder(self):
        default = section("function DefaultFolder(")
        order = ["RegisteredFolder(OldEntry)", "RememberKey", "{localappdata}\\Zevs"]
        at = [default.index(word) for word in order]
        self.assertEqual(at, sorted(at))
        self.assertIn("RemovedNote", default)
        self.assertIn("InCloud(Result)", default)
        self.assertIn("\nAppendDefaultDirName=no\n", SCRIPT)

    def test_one_zevs_in_installed_apps(self):
        elsewhere = section("function Elsewhere(")
        self.assertIn("RegisteredFolder(OwnEntry)", elsewhere)
        self.assertIn("RegisteredFolder(OldEntry)", elsewhere)
        app_id = re.search(r"\nAppId=\{(\{[0-9A-F-]+\})\n", SCRIPT).group(1)
        self.assertIn(f"Uninstall\\{app_id}_is1';", SCRIPT)
        self.assertIn("Result := Elsewhere(Folder)", SCRIPT)

    def test_the_questions_about_a_folder(self):
        agreed = section("function Agreed(")
        self.assertEqual(agreed.count("MB_DEFBUTTON2, IDNO) <> IDYES"), 2)
        others = "Other people who use this computer can change files in this folder."
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        for words in (others, "Your own user folder is safer."):
            self.assertIn(words, agreed)
            self.assertIn(words, script)
        before = section("function PrepareToInstall(")
        self.assertIn("WizardSilent", before)
        self.assertIn("not Agreed(Folder)", before)
        self.assertIn("Listing(Files)", before)
        # a file in use is tried again for some seconds; one that is equal already does not matter
        self.assertIn(
            "while FileExists(Path) and not SameAs(Path, Copy(Files[I], 1, 64)) and not Free(Path) do",
            before,
        )
        self.assertIn("if Waited >= Tries then", before)
        self.assertIn("Sleep(500);", before)
        self.assertIn("fmShareExclusive", section("function Free("))

    def test_no_file_is_left_out_without_saying_so(self):
        self.assertIn("\nAllowCancelDuringInstall=no\n", SCRIPT)
        after = section("if CurStep = ssPostInstall then", "\nprocedure ")
        self.assertLess(
            after.index("AllCopied(Folder)"), after.index("DeleteFile(Folder + '\\' + Marker)")
        )
        self.assertLess(after.index("exit;"), after.index("RunInstaller(Folder)"))
        copied = section("function AllCopied(")
        self.assertIn("if not SameAs(Path, Copy(Files[I], 1, 64)) then", copied)
        self.assertIn("GetSHA256OfFile(Path)", section("function SameAs("))
        self.assertLess(copied.index("exit;"), copied.index("ExtractTemporaryFile(VersionName)"))
        # VERSION is compared too, after it was written, inside or downloaded
        written = copied[copied.index("CopyFile(Path, Folder + '\\VERSION'") :]
        self.assertIn("not SameAs(Folder + '\\VERSION', Expected)", written)
        self.assertIn("Expected := Copy(Files[I], 1, 64);", copied)

    def test_an_error_of_the_script_cannot_end_as_a_success(self):
        steps = section("procedure CurStepChanged(")
        copying = steps[: steps.index("if CurStep = ssPostInstall")]
        self.assertIn("Outcome := 'failed';", copying)
        after = steps[steps.index("if CurStep = ssPostInstall") :]
        self.assertNotIn("Outcome := '';", after)
        self.assertIn("if Outcome = 'failed' then Result := 1;", SCRIPT)
        self.assertIn(
            "FileAbortRetryIgnoreSkipNotRecommended=&Skip this file (Zevs is then not installed)",
            SCRIPT,
        )

    def test_a_marker_that_stays_is_no_success(self):
        after = section("if CurStep = ssPostInstall then", "\nprocedure ")
        tried = after[after.index("repeat") : after.index("until Waited >= Tries;")]
        for words in ("DeleteFile(Folder + '\\' + Marker);", "then break;", "Sleep(500);"):
            self.assertIn(words, tried)
        stays = after[after.index("if FileExists(Folder + '\\' + Marker) then") :]
        stays = stays[: stays.index("end;")]
        self.assertIn("exit;", stays)
        self.assertNotIn("Outcome :=", stays)
        # before anything that would count as done, silent or not
        for later in ("RunInstaller(Folder)", "Outcome := 'done'"):
            self.assertLess(
                after.index("if FileExists(Folder + '\\' + Marker) then"), after.index(later)
            )

    def test_the_log_says_which_file_was_not_right(self):
        after = section("if CurStep = ssPostInstall then", "\nprocedure ")
        wrong = after[after.index("if Wrong <> '' then") :]
        wrong = wrong[: wrong.index("exit;")]
        self.assertIn("What := 'Not every file of Zevs could be replaced: ' + Wrong + '.';", wrong)
        self.assertIn("Log(What);", wrong)

    def test_a_broken_off_new_installation_leaves_no_marker(self):
        end = section("procedure DeinitializeSetup;")
        self.assertIn("if not Copying or Copied or WasZevs or WasBegun then exit;", end)
        self.assertNotIn("DelTree", end)
        self.assertNotIn("WizardDirValue", end)
        self.assertIn("CopyFolder := Folder;", section("procedure CurStepChanged("))

    def test_update_zevs_hands_over(self):
        # what update.ps1 of 1.1.0 and of this version start the file with
        update = (ROOT / "update.ps1").read_text(encoding="utf-8")
        self.assertIn('"/update /folder=`"$($script:Root)`" /fetched"', update)
        start = section("function InitializeSetup:")
        self.assertIn("HasSwitch('/update')", start)
        self.assertIn("{param:folder|}", start)
        self.assertIn("not HoldsZevs(GivenFolder)", start)
        self.assertIn("WizardForm.DirEdit.Text := GivenFolder", SCRIPT)
        # what was agreed to reaches install.ps1 as it came: setup neither sets nor clears it
        self.assertNotIn("SetEnvironmentVariable", SCRIPT)
        self.assertEqual(SCRIPT.count("ZEVS_UPDATE_AGREED"), 1, "named in the head comment only")
        run = (build.SOURCES / "zevs-setup-run.cmd").read_text(encoding="utf-8")
        self.assertNotIn("ZEVS_UPDATE_AGREED", run)

    def test_an_update_skips_the_pages_and_keeps_the_icons(self):
        skip = section("function ShouldSkipPage(")
        for page in ("wpInfoBefore", "wpSelectDir", "wpSelectTasks"):
            self.assertIn(page, skip)
        self.assertNotIn("wpReady", skip)
        self.assertIn("Tasks: desktopicon; Check: DesktopWanted", SCRIPT)

    def test_entries_of_the_setup_before_go_only_if_they_are_this_folders(self):
        over = section("procedure TakeOver(")
        self.assertIn("CompareText(RemoveBackslash(Value), Folder) = 0", over)
        left = section("procedure RemoveLeftovers(")
        self.assertIn("'\"' + Folder + '\\update.ps1\"'", left)
        self.assertIn("'\"' + Folder + '\\Install Zevs.cmd\"'", left)

    def test_a_restart_is_known_by_the_words_of_the_installer(self):
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertEqual(script.count('"' + build.RESTART_ADVICE), 4)
        self.assertIn(f"RestartAdvice = '{build.RESTART_ADVICE}';", SCRIPT)
        run = section("procedure RunInstaller(")
        self.assertIn("for I := Before to", run)
        self.assertIn("'  Zevs is running: http'", run)

    def test_the_texts_of_the_last_page(self):
        page = section("procedure CurPageChanged(")
        for words in (
            "Zevs is installed and runs in your browser.",
            "Zevs is installed. Please check it",
            "Restart the computer (Restart, not Shut down)",
            "The installation did not finish",
        ):
            self.assertIn(words, page)

    def test_the_uninstaller_asks_before_it_removes(self):
        step = section("procedure CurUninstallStepChanged(")
        self.assertIn("usAppMutexCheck", step)
        self.assertIn("(Code <> RemovedCode)", step)
        self.assertIn("  RemovedCode = 10;\n", SCRIPT)
        self.assertEqual(step.count("Abort;"), 3)
        self.assertIn("A black window opens and asks whether your data is kept.", SCRIPT)

    def test_nothing_says_that_strategies_stopped(self):
        # the comments at the top are not shown to anyone
        shown = SCRIPT[SCRIPT.index("[Setup]") :]
        before = (build.SOURCES / "before.txt").read_text(encoding="utf-8")
        for text in (shown, before):
            self.assertNotIn("strategies", text.lower())


CONTRACT = json.loads((ROOT / "tests" / "contract" / "setup-v1.json").read_bytes())


class Newest(unittest.TestCase):
    """The download of a newer version, as far as it can be seen without running setup."""

    def test_the_addresses_and_nothing_else(self):
        self.assertIn(f"Shop = '{CONTRACT['shop']}';", SCRIPT)
        api = (ROOT / "platform" / "api" / "update_check.py").read_text(encoding="utf-8")
        self.assertIn(f'PATH = "/download/{CONTRACT["latest"]}"', api)
        self.assertEqual(set(re.findall(r"https?://[^\s'\"]+", SCRIPT[SCRIPT.index("[Setup]") :])),
                         {"https://zevs.app", CONTRACT["shop"]})  # fmt: skip
        self.assertEqual(len(re.findall(r"(?<!function )Download\(Shop", SCRIPT)), 2)

    def test_only_a_signed_release_of_a_higher_version(self):
        get = section("function GetNewest:")
        self.assertIn("Newer(Version, '{#Version}')", get)
        self.assertIn("Download(Shop + Version + '/' + Name, Name, True)", get)
        self.assertLess(get.index("Unpack(Name, Version)"), get.index("Newest := True;"))
        download = section("function Download(")
        self.assertIn(
            "if Signed then DownloadPage.AddWithISSigVerify(Url, '', Name, nil)", download
        )
        unpack = section("function Unpack(")
        # the signature and the name of the file, on the file that stays open while it is unpacked
        self.assertLess(unpack.index("ISSigVerify(nil, "), unpack.index("ExtractArchive("))
        self.assertIn("Name, True, True);", unpack)
        for check in ("HoldsZevs(Folder)", "= Version", "not FileExists(Folder + '\\.env')"):
            self.assertIn(check, unpack)
        self.assertEqual(SCRIPT.count("KeyFile:"), 2)

    def test_a_failure_is_said_and_chosen_never_silent(self):
        get = section("function GetNewest:")
        self.assertIn("Choices := ['Install the version inside this file', 'Cancel'];", get)
        self.assertIn("Choices, 0, IDCANCEL) = IDOK", get)
        self.assertIn("Looked := Result;", get)

    def test_a_fetched_file_does_not_ask_again(self):
        get = section("function GetNewest:")
        self.assertLess(get.index("if Fetched then"), get.index("latest.json"))
        self.assertIn("Fetched := HasSwitch('/fetched');", SCRIPT)

    def test_a_release_that_needs_a_newer_setup(self):
        self.assertIn(f"NeedsName = '{CONTRACT['needs_newer_setup']}';", SCRIPT)
        get = section("function GetNewest:")
        self.assertLess(get.index("Newer(Needs, '{#Version}')"), get.index("Newest := True;"))
        self.assertIn("needs a newer setup file, so nothing was installed", get)

    def test_the_release_keeps_what_setup_relies_on(self):
        for name in CONTRACT["files"]:
            self.assertTrue((ROOT / name).is_file(), name)
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        for words in CONTRACT["install_ps1"]:
            self.assertIn(words, script)
        for name, words in CONTRACT["switches"].items():
            self.assertIn(words, (ROOT / name).read_text(encoding="utf-8"), name)
        functions = script + (ROOT / "uninstall.ps1").read_text(encoding="utf-8")
        for name in CONTRACT["functions"]:
            self.assertRegex(functions, rf"(?m)^function {name}\b")


class Quiet(unittest.TestCase):
    """The silent mode that winget uses, as far as it can be seen without running setup."""

    def test_no_black_window_and_done_only_after_every_file_is_right(self):
        after = section("if CurStep = ssPostInstall then", "\nprocedure ")
        self.assertLess(
            after.index("AllCopied(Folder)"), after.index("if WizardSilent then Outcome := 'done'")
        )
        self.assertLess(after.index("if WizardSilent then"), after.index("RunInstaller(Folder);"))
        self.assertEqual(SCRIPT.count("RunInstaller(Folder);"), 1)

    def test_installed_needs_the_line_that_this_run_wrote_last(self):
        run = section("procedure RunInstaller(")
        self.assertIn(
            "Token := GetDateTimeString('yyyymmddhhnnss', #0, #0) + IntToStr(Random(1000000));", run
        )
        self.assertIn("'/d /c .\\zevs-setup-run.cmd ' + Token,", run)
        self.assertIn(
            "if (Code = 0) and (FirstLine(Folder + '\\zevs-install.result') = Token + ' 0') then\n"
            "  begin\n    Outcome := 'done';",
            run,
        )
        self.assertEqual(run.count("Outcome := 'done';"), 1)
        # lines of an earlier run never count, also when the log could not be read before
        self.assertIn(
            "if (Before = 0) and FileExists(Folder + '\\zevs-install.log') then Before := 2147483647;",
            run,
        )
        # the file does not make a folder that was carried over look like a strange one
        self.assertIn("zevs-install.result|", section("function Carried("))

    def test_over_a_zevs_docker_is_asked_before_anything_is_written(self):
        before = section("function PrepareToInstall(")
        self.assertIn(
            "if WizardSilent and (HoldsZevs(Folder) or FileExists(Folder + '\\' + Marker)) then",
            before,
        )
        self.assertIn("Found := InDocker(False);", before)
        self.assertIn("Found = 'there'", before)
        self.assertIn("Found = 'unknown'", before)
        self.assertLess(before.index("InDocker(False)"), before.index("Listing(Files)"))

    def test_docker_is_called_itself_and_every_doubt_counts(self):
        ask = section("function InDocker(")
        self.assertIn("ExecAndCaptureOutput(Docker, Command,", ask)
        self.assertNotIn("powershell", ask.lower())
        self.assertIn("if Stopped then Command := 'ps -a' + OfZevs;", ask)
        self.assertLess(ask.index("Result := 'unknown';"), ask.index("ExecAndCaptureOutput"))
        self.assertIn("if (Code <> 0) or Output.Error then exit;", ask)
        label = re.search(r"OfZevs = ' -q --filter (label=[^']+)';", SCRIPT).group(1)
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn(f'$OwnLabel = "{label}"', script)
        find = section("function DockerExe:")
        self.assertIn("GetEnv('PATH')", find)
        for folder in ("Docker\\Docker", "Programs\\DockerDesktop"):
            self.assertIn(folder, find)
            self.assertIn(folder, script)
        self.assertIn("(Copy(Folder, 2, 2) = ':\\')", find)

    def test_the_silent_uninstall(self):
        # the whole of both functions: they decide whether a window opens
        self.assertIn(
            "  Result := not HasSwitch('/verysilent') and not HasSwitch('/suppressmsgboxes');",
            section("function Attended:"),
        )
        self.assertIn(
            "  for I := 1 to ParamCount do\n    if CompareText(ParamStr(I), Name) = 0 then Result := True;",
            section("function HasSwitch("),
        )
        # without a person: refused at once, as before
        first = section("function InitializeUninstall:")
        self.assertLess(
            first.index("if not UninstallSilent or Attended then exit;"),
            first.index("InDocker(True)"),
        )
        self.assertIn("Result := False;", first)
        # with a person (/SILENT): the window of "Installed apps", only while Docker has Zevs or does not say
        step = section("procedure CurUninstallStepChanged(")
        order = [
            step.index("if CurUninstallStep = usAppMutexCheck then"),
            step.index("if UninstallSilent then"),
            step.index("Found := InDocker(True);"),
            step.index("if Found = '' then exit;"),
            step.index("if not Attended then Abort;"),
            step.index(".\\zevs-setup-remove.ps1"),
            step.index("usPostUninstall"),
        ]
        self.assertEqual(order, sorted(order))
        # the window is visible and waited for
        self.assertIn(
            "SW_SHOWNORMAL,\n        ewWaitUntilTerminated, Code) or (Code <> RemovedCode)", step
        )

    def test_a_silent_setup_with_a_person_opens_what_the_icon_opens(self):
        opened = section("procedure OpenAfterSilent(")
        self.assertLess(
            opened.index("if HasSwitch('/verysilent') then exit;"), opened.index("Exec(")
        )
        self.assertLess(opened.index("if IsAdmin then"), opened.index("Exec("))
        self.assertLess(opened.index("exit;\n  end;"), opened.index("Exec("))
        self.assertIn(
            ".\\zevs-setup-start.cmd after-setup', Folder, SW_SHOWNORMAL, ewNoWait,", opened
        )
        self.assertIn(
            "if (CurStep = ssDone) and (Outcome = 'done') and WizardSilent then OpenAfterSilent(Folder);",
            section("procedure CurStepChanged("),
        )
        self.assertEqual(SCRIPT.count("OpenAfterSilent("), 2)
        # no window is hidden
        self.assertNotIn("SW_HIDE", SCRIPT)

    def test_an_uninstall_leaves_no_empty_folder(self):
        # the whole rule: an empty folder goes; only with something in it the note is written, and the folder
        # is remembered only with .env
        step = section("procedure CurUninstallStepChanged(")
        self.assertIn(
            "    if DirExists(Folder) and (FileExists(Folder + '\\.env') or not RemoveDir(Folder)) then\n    begin\n"
            "      SaveStringToFile(Folder + '\\' + RemovedNote,",
            step,
        )
        self.assertIn("if FileExists(Folder + '\\.env') then RegWriteStringValue", step)
        self.assertLess(
            step.index("DeleteFile(Folder + '\\VERSION');"), step.index("RemoveDir(Folder)")
        )

    def test_setup_itself_removes_nothing_of_docker(self):
        for words in ("--volumes", "--rmi", "compose down", "volume rm"):
            self.assertNotIn(words, SCRIPT)

    def test_fetched_without_update_changes_only_the_question_to_zevs_app(self):
        uses = [line.strip() for line in SCRIPT.splitlines() if re.search(r"\bFetched\b", line)]
        self.assertEqual(
            [line for line in uses if not line.startswith("//")],
            [
                "Newest, Looked, Fetched, Quitting: Boolean;",
                "if Fetched then",
                "Fetched := HasSwitch('/fetched');",
            ],
        )


# every program replaced: Docker is never called
STUBS = """
function Find-Docker { if ("%(docker)s" -eq "yes") { "docker" } }
function Read-Docker([string[]]$Arguments) { return , @() }
function Test-DockerRunning { $true }
function Invoke-Docker([string[]]$Arguments) {
    Add-Content -LiteralPath (Join-Path $PSScriptRoot "calls.txt") -Value ($Arguments -join " ")
    return %(code)s
}
function Read-Answer([string]$Question) {
    if ($Question -like "To delete them*") { "" } else { "%(answer)s" }
}
"""


@unittest.skipUnless(WINDOWS, "needs Windows")
class Scripts(Folder):
    """The three scripts setup puts into the folder, in temporary folders."""

    def setUp(self) -> None:
        self.base = self.folder()
        self.target = self.base / ODD
        self.target.mkdir()

    def put(self, name: str) -> None:
        data = (build.SOURCES / name).read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        (self.target / name).write_bytes(data)

    def cmd(self, name: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            f'cmd /d /c ""{self.target}\\{name}""',
            input="\n\n\n",
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )

    def stand_in(self, name: str, code: int = 0) -> None:
        (self.target / name).write_text(
            f'Add-Content -LiteralPath (Join-Path $PSScriptRoot "ran.txt") -Value "{name}"\nexit {code}\n'
        )

    def ran(self) -> list[str]:
        file = self.target / "ran.txt"
        found = file.read_text().split() if file.exists() else []
        file.unlink(missing_ok=True)
        return found

    def test_the_black_window_runs_install_ps1_and_gives_its_code(self) -> None:
        self.put("zevs-setup-run.cmd")
        for code in (0, 7):
            self.stand_in("install.ps1", code)
            self.assertEqual(self.cmd("zevs-setup-run.cmd").returncode, code)
            self.assertEqual(self.ran(), ["install.ps1"])

    def test_the_zevs_icon_starts_or_goes_on_installing(self) -> None:
        self.put("zevs-setup-start.cmd")
        (self.target / "VERSION").write_bytes(b"1.0.0\n")
        self.stand_in("install.ps1")
        self.stand_in("start.ps1")
        for state, expected in (
            (None, "install.ps1"),
            ("docker-installed-restart-needed", "install.ps1"),
            ("installed 1.0.0", "start.ps1"),
            ("installed 1.0.0\r\nbuilt", "start.ps1"),
            ("installed 0.9.0", "install.ps1"),
        ):
            with self.subTest(state=state):
                (self.target / "zevs-install.state").unlink(missing_ok=True)
                if state:
                    (self.target / "zevs-install.state").write_bytes(f"{state}\r\n".encode())
                self.cmd("zevs-setup-start.cmd")
                self.assertEqual(self.ran(), [expected])
        # a setup that did not finish: nothing of a mix of files is run
        (self.target / "zevs-setup.unfinished").write_text("1.1.0\n")
        done = self.cmd("zevs-setup-start.cmd")
        self.assertIn("Run the setup file again.", done.stdout)
        self.assertEqual(self.ran(), [])

    def records(self, name: str) -> None:
        (self.target / name).write_text(
            'Set-Content -LiteralPath (Join-Path $PSScriptRoot "seen.txt") '
            '-Value "word=$env:ZEVS_RUN"\n'
        )

    def seen(self) -> str:
        return (self.target / "seen.txt").read_text().strip()

    def test_only_the_window_of_the_setup_gets_the_word_of_its_run(self) -> None:
        self.put("zevs-setup-run.cmd")
        self.put("zevs-setup-start.cmd")
        (self.target / "VERSION").write_bytes(b"1.0.0\n")
        self.records("install.ps1")
        with mock.patch.dict(os.environ, {"ZEVS_RUN": "old"}):
            subprocess.run(
                f'cmd /d /c ""{self.target}\\zevs-setup-run.cmd" 123456"',
                input="\n",
                capture_output=True,
                text=True,
                errors="replace",
                timeout=120,
            )
            self.assertEqual(self.seen(), "word=123456")
            # after a restart Windows runs it without a word
            self.cmd("zevs-setup-run.cmd")
            self.assertEqual(self.seen(), "word=")
            self.cmd("zevs-setup-start.cmd")
            self.assertEqual(self.seen(), "word=")

    def removal(self, answer: str = "yes", code: str = "0", docker: str = "yes") -> int:
        """zevs-setup-remove.ps1 with the real uninstall.ps1, as the uninstaller starts it."""
        stubs = STUBS % {"answer": answer, "code": code, "docker": docker}
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        (self.target / "install.ps1").write_text(script + stubs, encoding="utf-8-sig")
        (self.target / "uninstall.ps1").write_bytes((ROOT / "uninstall.ps1").read_bytes())
        (self.target / "calls.txt").unlink(missing_ok=True)
        (self.target / "unins000.exe").write_bytes(b"")
        self.put("zevs-setup-remove.ps1")
        return self.powershell("zevs-setup-remove.ps1").returncode

    def powershell(self, name: str) -> subprocess.CompletedProcess:
        system = os.environ["SystemRoot"] + "\\System32"
        return subprocess.run(
            [
                POWERSHELL,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self.target / name),
            ],
            capture_output=True,
            text=True,
            errors="replace",
            input="\n",
            env={**os.environ, "PATH": system},
            timeout=120,
        )

    def test_the_uninstaller_goes_on_only_when_docker_removed_zevs(self) -> None:
        self.assertEqual(self.removal(), 10)
        self.assertIn(" down", (self.target / "calls.txt").read_text())
        self.assertEqual(self.removal(answer="no"), 3)
        self.assertFalse((self.target / "calls.txt").exists())
        self.assertEqual(self.removal(code="1"), 3)

    def test_without_docker_the_files_can_still_go(self) -> None:
        self.assertEqual(self.removal(docker="no", answer="no"), 3)
        self.assertEqual(self.removal(docker="no", answer="yes"), 10)
        self.assertFalse((self.target / "calls.txt").exists(), "Docker is not called")

    def test_only_the_run_after_setup_asks_first(self) -> None:
        self.put("zevs-setup-start.cmd")
        (self.target / "VERSION").write_bytes(b"1.0.0\n")
        for name in ("install.ps1", "start.ps1"):
            self.stand_in(name)
        for code, state, expected in (
            (10, None, ["zevs-setup-first.ps1", "install.ps1"]),
            (10, "installed 1.0.0", ["zevs-setup-first.ps1", "start.ps1"]),
            (1, None, ["zevs-setup-first.ps1"]),
            (1, "installed 1.0.0", ["zevs-setup-first.ps1"]),
        ):
            with self.subTest(code=code, state=state):
                self.stand_in("zevs-setup-first.ps1", code)
                (self.target / "zevs-install.state").unlink(missing_ok=True)
                if state:
                    (self.target / "zevs-install.state").write_bytes(f"{state}\r\n".encode())
                done = subprocess.run(
                    f'cmd /d /c ""{self.target}\\zevs-setup-start.cmd" after-setup"',
                    input="\n\n\n", capture_output=True, text=True, errors="replace", timeout=120,
                )  # fmt: skip
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(self.ran(), expected)
        # only 10 goes on: not Ctrl+C (0), not a crash (below 0), and not a script that is not there
        for code in (0, -1073741510, -1073740791, -1, 2, None):
            with self.subTest(code=code):
                path = self.target / "zevs-setup-first.ps1"
                path.unlink(missing_ok=True)
                if code is not None:
                    path.write_text(f"[Environment]::Exit({code})\n")
                subprocess.run(
                    f'cmd /d /c ""{self.target}\\zevs-setup-start.cmd" after-setup"',
                    input="n\nn\nn\n\n", capture_output=True, text=True, errors="replace", timeout=120,
                )  # fmt: skip
                self.assertEqual(self.ran(), [])
        # the icon gives no argument and is never asked
        self.cmd("zevs-setup-start.cmd")
        self.assertEqual(self.ran(), ["start.ps1"])
        # an unfinished setup comes before everything
        (self.target / "zevs-setup.unfinished").write_text("1.1.0\n")
        self.stand_in("zevs-setup-first.ps1")
        subprocess.run(
            f'cmd /d /c ""{self.target}\\zevs-setup-start.cmd" after-setup"',
            input="\n", capture_output=True, text=True, errors="replace", timeout=120,
        )  # fmt: skip
        self.assertEqual(self.ran(), [])

    def first(
        self, answer: str = "", docker: str = "yes", volumes: str = "@()", running: bool = True
    ) -> tuple[int, str]:
        """zevs-setup-first.ps1 with the real functions of install.ps1; Docker and the person are stand-ins."""
        stubs = f"""
function Find-Docker {{ if ("{docker}" -eq "yes") {{ "docker" }} }}
function Read-Docker([string[]]$Arguments) {{
    Add-Content -LiteralPath (Join-Path $PSScriptRoot "calls.txt") -Value ($Arguments -join " ")
    {"return $null" if volumes == "$null" else "return , " + volumes}
}}
function Test-DockerRunning {{ ${str(running).lower()} }}
function Start-DockerDesktop {{ throw "never started" }}
function Read-Answer([string]$Question) {{ Write-Host "ASKED $Question"; "{answer}" }}
"""
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        (self.target / "install.ps1").write_text(script + stubs, encoding="utf-8-sig")
        self.put("zevs-setup-first.ps1")
        done = self.powershell("zevs-setup-first.ps1")
        return done.returncode, " ".join((done.stdout + done.stderr).split())

    def test_one_question_only_with_data_of_an_earlier_zevs(self) -> None:
        # a first installation: nothing is asked; with Docker on install.ps1 looks for a Zevs of another folder
        self.assertEqual(self.first(), (10, ""))
        self.assertEqual(self.first(docker="no"), (10, ""))
        self.assertFalse((self.target / "calls.txt").exists())
        # Docker off: a Zevs of another folder would start with it, and nobody can see whether there is one
        code, out = self.first(running=False)
        self.assertEqual(code, 1, out)
        self.assertIn("Docker does not answer, so this window cannot see", out)
        self.assertNotIn("still has data", out)
        self.assertEqual(self.first("yes", running=False)[0], 10)
        # kept data: an earlier installation was finished here
        (self.target / ".env").write_text("X=1\n")
        (self.target / "zevs-install.state").write_text("installed 1.1.1\n")
        code, out = self.first()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("ASKED Start Zevs now? (yes/no)"), 1, out)
        self.assertIn("with real money too.", out)
        self.assertIn("This window did not start Zevs.", out)
        self.assertEqual(self.first("no")[0], 1)
        self.assertEqual(self.first("yes")[0], 10)
        # .env carried into a new folder: Docker says whether there is data
        (self.target / "zevs-install.state").unlink()
        for volumes, code in (('@("zevs_free_platform_data")', 1), ("@()", 10), ("$null", 1)):
            with self.subTest(volumes=volumes):
                got, out = self.first(volumes=volumes)
                self.assertEqual(got, code)
                self.assertEqual("cannot see whether" in out, volumes == "$null")
        # without Docker nothing can be seen: asked
        self.assertEqual(self.first(docker="no")[0], 1)

    def test_uninstall_zevs_cmd_sends_to_installed_apps(self) -> None:
        self.removal(answer="no")
        stubs = STUBS % {"answer": "yes", "code": "0", "docker": "yes"}
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        (self.target / "install.ps1").write_text(script + stubs, encoding="utf-8-sig")
        done = self.powershell("uninstall.ps1")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("uninstall Zevs in 'Installed apps'", done.stdout)
        # without a setup file there is nowhere to send anyone
        (self.target / "unins000.exe").unlink()
        self.assertNotIn("Installed apps", self.powershell("uninstall.ps1").stdout)
        # the uninstaller itself is not told to go to itself
        self.assertEqual(self.removal(), 10)


class Proof(Folder):
    """ "Installed" needs a line that install.ps1 writes last, with the word of this run."""

    def setUp(self) -> None:
        self.target = self.folder() / ODD
        self.target.mkdir()

    def install_ps1(self, action: str) -> None:
        """The real install.ps1 with another Invoke-Install before its last block."""
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        last = "if (-not $LoadOnly) {"
        self.assertEqual(script.count(last), 1)
        stand_in = "function Invoke-Install {\n" + action + "\n}\n"
        (self.target / "install.ps1").write_text(
            script.replace(last, stand_in + last), encoding="utf-8-sig"
        )

    def run_it(self, word: str) -> int:
        """In a console of its own, so that a Ctrl+C of the script reaches nothing else."""
        (self.target / "zevs-install.result").unlink(missing_ok=True)
        env = {name: value for name, value in os.environ.items() if name != "ZEVS_RUN"}
        if word:
            env["ZEVS_RUN"] = word
        command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
        done = subprocess.run(
            [*command, str(self.target / "install.ps1")],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            env=env,
            timeout=120,
        )
        return done.returncode

    def result(self) -> str | None:
        file = self.target / "zevs-install.result"
        return file.read_text(encoding="ascii").strip() if file.exists() else None

    def test_a_run_that_reaches_its_end_writes_its_word_and_code(self) -> None:
        for code in (0, 1):
            self.install_ps1(f"return {code}")
            self.assertEqual(self.run_it("20300101000000123"), code)
            self.assertEqual(self.result(), f"20300101000000123 {code}")

    def test_without_a_word_nothing_is_written(self) -> None:
        self.install_ps1("return 0")
        self.assertEqual(self.run_it(""), 0)
        self.assertIsNone(self.result())

    def test_a_file_that_is_held_for_a_moment_is_written_all_the_same(self) -> None:
        self.install_ps1(
            '$file = Join-Path $Root "zevs-install.result"\n'
            '[System.IO.File]::WriteAllText($file, "old 0")\n'
            "$held = [powershell]::Create().AddScript({ param($f)\n"
            '  $h = New-Object System.IO.FileStream($f, "Open", "Read", "Read")\n'
            "  Start-Sleep -Milliseconds 1500; $h.Dispose() }).AddArgument($file)\n"
            "[void]$held.BeginInvoke()\n"
            "for ($n = 0; $n -lt 100; $n++) {\n"
            '  try { [System.IO.File]::Open($file, "Open", "Write", "ReadWrite").Dispose() } catch { break }\n'
            "  Start-Sleep -Milliseconds 20 }\n"
            "if ($n -eq 100) { return 9 }\n"
            "return 0"
        )
        self.assertEqual(self.run_it("20300101000000123"), 0)
        self.assertEqual(self.result(), "20300101000000123 0")

    def test_a_real_ctrl_c_ends_with_0_and_leaves_no_result(self) -> None:
        self.install_ps1(
            "Add-Type -Namespace Z -Name K -MemberDefinition '"
            '[DllImport("kernel32.dll")] public static extern bool GenerateConsoleCtrlEvent(uint e, uint g);'
            ' [DllImport("kernel32.dll")] public static extern bool SetConsoleCtrlHandler(System.IntPtr h, bool add);'
            "'\n"
            "[void][Z.K]::SetConsoleCtrlHandler([IntPtr]::Zero, $false)\n"
            "[void][Z.K]::GenerateConsoleCtrlEvent(0, 0)\n"
            "Start-Sleep -Seconds 60\n"
            "return 0"
        )
        # the fault this is about: the exit code says success
        self.assertEqual(self.run_it("20300101000000123"), 0)
        self.assertIsNone(self.result())


class After(Folder):
    """After the restart for WSL or Docker the window names what the person has."""

    def advice(self, icon: bool) -> str:
        target = self.folder()
        (target / "install.ps1").write_bytes((ROOT / "install.ps1").read_bytes())
        if icon:
            (target / "zevs-setup-start.cmd").write_text("")
        (target / "ask.ps1").write_text(
            '. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
            "try { Stop-ForWslRestart } catch { Write-Host $script:StopReason.Fix }\n",
            encoding="utf-8-sig",
        )
        command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
        done = subprocess.run(
            [*command, str(target / "ask.ps1")],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )
        return done.stdout.strip()

    def test_the_icon_after_any_setup_file_else_install_zevs(self) -> None:
        icon = "Restart the computer, then double-click the Zevs icon in the Start menu again."
        files = "Restart the computer, then double-click 'Install Zevs' again."
        for has_icon, expected in ((True, icon), (False, files)):
            with self.subTest(icon=has_icon):
                self.assertEqual(self.advice(has_icon), f"{expected} It goes on from here.")
        # the last page of the setup file says the same
        page = section("procedure CurPageChanged(")
        self.assertEqual(page.count("open Zevs in the Start menu.'"), 2)

    def test_every_advice_to_restart_keeps_the_words_an_older_setup_looks_for(self) -> None:
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        advice = re.findall(r'"Restart the computer, then double-click ([^"]*)"', script)
        self.assertEqual(len(advice), 4)
        for rest in advice:
            self.assertTrue(rest.startswith("$(Get-AgainName) again."), rest)


class Keys(unittest.TestCase):
    """The images trust keys.py: for the update notice, Update now and Premium."""

    def test_no_key_of_the_contract_is_in_keys_py(self) -> None:
        found: dict[str, object] = {}
        source = ROOT / "platform" / "premium" / "zevs_premium" / "keys.py"
        exec(compile(source.read_text(encoding="utf-8"), "keys.py", "exec"), found)
        contract = json.loads((ROOT / "tests" / "contract" / "update-v1.json").read_bytes())
        public = {base64.b64decode(k["public_base64"]) for k in contract["keys"].values()}
        for name in ("RELEASE_PUBLIC_KEY", "RELEASE_PUBLIC_KEY_SPARE"):
            # empty until the keys are made; by their bytes, base64 spells a key in several ways
            self.assertFalse(found[name] and base64.b64decode(str(found[name])) in public, name)


if __name__ == "__main__":
    unittest.main()
