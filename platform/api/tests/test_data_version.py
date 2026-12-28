"""An older version refuses data that a newer one wrote."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from platform_api import data_version, main

from .helpers import logged_in_env, setUpModule  # noqa: F401 - the socket guard


class TestDataVersion(unittest.TestCase):
    def test_newer_data_is_refused_and_older_data_is_taken_over(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            data_version.mark(data, "1.2.0")
            data_version.mark(data, "1.10.0")  # by number, not by letter
            self.assertEqual((data / "version").read_text(encoding="ascii"), "1.10.0\n")
            with self.assertRaisesRegex(RuntimeError, "newer than this 1.9.0"):
                data_version.mark(data, "1.9.0")
            self.assertEqual((data / "version").read_text(encoding="ascii"), "1.10.0\n")
            data_version.mark(data, None)  # not a released image: nothing happens
            data_version.mark(data, "unknown")
            self.assertEqual((data / "version").read_text(encoding="ascii"), "1.10.0\n")

    def test_a_damaged_file_is_unknown_and_does_not_stop_the_start(self) -> None:
        for content in (
            b"\xef\xbb\xbf1.0.0\n",
            "1.0.0".encode("utf-16"),
            b"\xff\x00",
            b"1" * 9000 + b".0.0",
        ):
            with tempfile.TemporaryDirectory() as folder:
                data = Path(folder)
                (data / "version").write_bytes(content)
                data_version.mark(data, "1.2.0")
                self.assertEqual((data / "version").read_bytes(), b"1.2.0\n", content[:20])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "version").mkdir()
            with self.assertLogs("platform_api.data_version", "WARNING"):
                data_version.mark(Path(folder), "1.2.0")

    def test_a_version_file_that_may_not_be_read_stops_the_start(self) -> None:
        denied = mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "denied"))
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            (data / "version").write_bytes(b"9.0.0\n")
            with denied, self.assertRaisesRegex(RuntimeError, "cannot be read"):
                data_version.mark(data, "1.2.0")
            self.assertEqual((data / "version").read_text(encoding="ascii"), "9.0.0\n")

    def test_a_write_that_fails(self) -> None:
        full = mock.patch.object(
            Path, "write_text", side_effect=OSError(28, "No space left on device")
        )
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            (data / "version").write_bytes(b"1.2.0\n")
            with full as write:
                data_version.mark(data, "1.2.0")
            write.assert_not_called()  # the same version is not written again
            with full, self.assertRaises(OSError):
                data_version.mark(data, "1.3.0")
            self.assertEqual((data / "version").read_bytes(), b"1.2.0\n")
        with (
            tempfile.TemporaryDirectory() as folder,
            full,
            self.assertLogs("platform_api.data_version", "WARNING"),
        ):
            data_version.mark(Path(folder), "1.2.0")

    def test_the_refusal_tells_about_open_positions(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            data_version.mark(Path(folder), "2.0.0")
            with self.assertRaisesRegex(RuntimeError, "positions may be open: check them on Bybit"):
                data_version.mark(Path(folder), "1.0.0")


class TestTheStartOfTheApi(unittest.TestCase):
    def test_the_mark_is_written_before_the_database_is_opened(self) -> None:
        seen: list[str | None] = []
        real = main.Database

        def opened(path: Path):  # noqa: ANN202
            mark = path.parent / "version"
            seen.append(mark.read_text(encoding="ascii") if mark.exists() else None)
            return real(path)

        with (
            mock.patch.dict(os.environ, {"ZEVS_VERSION": "1.1.0"}),
            mock.patch.object(main, "Database", opened),
        ):
            env = logged_in_env()
        self.addCleanup(env.close)
        self.assertEqual(seen, ["1.1.0\n"])
