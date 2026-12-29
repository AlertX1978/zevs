"""
The virus scan of the release tools, with a stand-in for the scanner: what counts as clean, and that a
reported, removed or unscanned file never does.
"""

from __future__ import annotations

import hashlib
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests.tree import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import scan


def report(path: str, ok: int = 3, verdict: str = "", end: str = "completed", **counts: int) -> str:
    """The end of a report as avp.com writes it."""
    values = {
        "Processed objects": ok,
        "Total OK": ok,
        "Total detected": 0,
        "Suspicions": 0,
        "Total skipped": 0,
        "Password protected": 0,
        "Corrupted": 0,
        "Errors": 0,
    }
    values.update({name.replace("_", " "): number for name, number in counts.items()})
    when = "2026-01-01 00:00:00"
    lines = ["AV bases release date: 2026-01-01 00:00:00 (full)"]
    lines += [f"{when}\t{path}//inside\tok", f"{when}\t{path}\t{verdict or 'ok'}"]
    lines += [f"{when}\tScan_Objects$12            {end}             "]
    lines += [";  --- Statistics ---", *(f"; {name}:\t{n}" for name, n in values.items())]
    return "".join(f"{line}\r\n" for line in lines)


class TestScan(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "Zevs-Setup-1.0.0.exe"
        self.file.write_bytes(b"content")
        self.path = str(self.file.resolve())
        self.commands: list[list[str]] = []

    def check(self, text: str, code: int = 0, then=lambda: None) -> tuple[bool, str]:
        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            self.commands.append(command)
            then()
            return subprocess.CompletedProcess(command, code, text.encode("utf-8"), b"")

        said = io.StringIO()
        with (
            mock.patch.object(scan, "find", return_value=Path("avp.com")),
            mock.patch.object(scan.subprocess, "run", run),
            redirect_stdout(said),
        ):
            return scan.check([self.file]), said.getvalue()

    def test_clean_is_report_only_and_without_memory(self) -> None:
        clean, said = self.check(report(self.path))
        self.assertTrue(clean)
        self.assertIn("AV bases release date: 2026-01-01", said)
        self.assertIn(hashlib.sha256(b"content").hexdigest(), said)
        self.assertEqual(self.commands[0][3:], ["/i0", "/iChecker=off", "/iSwift=off"])

    def test_reported(self) -> None:
        for word in ("suspicion\tHEUR:Example", "detected\tExample"):
            with self.assertRaisesRegex(SystemExit, "REPORTED(.|\n)*Example"):
                self.check(report(self.path, verdict=word))
        with self.assertRaisesRegex(SystemExit, "no clear verdict"):
            self.check(report(self.path, Suspicions=1))

    def test_nothing_scanned_is_not_clean(self) -> None:
        texts = ["", report(self.path, ok=0), report(self.path, Errors=1)]
        texts.append(report(self.path, Total_skipped=1))
        for text in texts:
            with self.assertRaisesRegex(SystemExit, "was built(.|\n)*no clear verdict"):
                self.check(text)
        with self.assertRaisesRegex(SystemExit, "ended with 2"):
            self.check(report(self.path), code=2)

    def test_a_scan_that_was_broken_off_is_not_clean(self) -> None:
        # the numbers match, but the task did not end, or the file's own line never came
        stopped = report(self.path, end="stopped")
        unfinished = report(self.path).replace(f"\t{self.path}\tok", "")
        for text in (stopped, unfinished):
            with self.assertRaisesRegex(SystemExit, "no clear verdict"):
                self.check(text)

    def test_a_report_about_another_file_is_not_clean(self) -> None:
        with self.assertRaisesRegex(SystemExit, "no clear verdict"):
            self.check(report(self.path + ".other"))

    def test_removed_during_the_scan(self) -> None:
        with self.assertRaisesRegex(SystemExit, "removed or locked"):
            self.check(report(self.path), then=self.file.unlink)

    def test_missing_before_the_scan(self) -> None:
        self.file.unlink()
        with self.assertRaisesRegex(SystemExit, "removed or locked"):
            self.check(report(self.path))
        self.assertEqual(self.commands, [])

    def test_no_scanner_is_said(self) -> None:
        said = io.StringIO()
        with mock.patch.object(scan, "find", return_value=None), redirect_stdout(said):
            self.assertFalse(scan.check([self.file]))
        self.assertIn("NOT SCANNED", said.getvalue())


if __name__ == "__main__":
    unittest.main()
