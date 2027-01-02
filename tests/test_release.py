"""The release file: the same bytes for the same commit, committed files only, the installers at the top."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tests.tree import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import release


def committed() -> bool:
    if not (shutil.which("git") and (ROOT / ".git").exists()):
        return False
    done = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True)
    return done.returncode == 0


@unittest.skipUnless(committed(), "needs Git and a commit")
class TestRelease(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.name, cls.content = release.build()

    def test_the_same_commit_gives_the_same_bytes(self) -> None:
        self.assertEqual(release.build(), (self.name, self.content))

    def test_the_contents(self) -> None:
        with zipfile.ZipFile(io.BytesIO(self.content)) as archive:
            names = archive.namelist()
            for top in ("Install Zevs.cmd", "install.ps1", "install.sh", "README.md", "LICENSE"):
                self.assertIn(top, names)
            self.assertNotIn(".env", names)
            self.assertIn(b"\r\n", archive.read("Install Zevs.cmd"))
            self.assertNotIn(b"\r\n", archive.read("install.sh"))
            self.assertEqual(archive.getinfo("install.sh").external_attr >> 16, 0o100755)

    def test_the_video_is_on_youtube_and_the_pictures_are_in_the_download(self) -> None:
        with zipfile.ZipFile(io.BytesIO(self.content)) as archive:
            names = archive.namelist()
            readme = archive.read("README.md").decode("utf-8")
        self.assertFalse([n for n in names if n.endswith(".mp4")])
        pictures = re.findall(r'src="(docs/img/[^"]+)"', readme)
        self.assertGreater(len(pictures), 10)
        self.assertEqual([p for p in pictures if p not in names], [])
        # the page shows two videos and links two lessons; every YouTube link is one of these
        # four or our channel
        self.assertEqual(
            set(re.findall(r"https://(?:www\.)?youtu[^\"\s)]+", readme)),
            {
                "https://youtu.be/buqxJjeG3Ko",
                "https://youtu.be/N-UM-kSzGoI",
                "https://youtu.be/ZboXPKov52M",
                "https://youtu.be/uo_24mQBm4w",
                "https://www.youtube.com/@zevsapp",
            },
        )
        self.assertNotIn(".mp4", readme)
        self.assertIn("Watch the Kronos film on YouTube (1 minute)", readme)
        self.assertIn("Tutorial: build your first strategy (4 minutes 42 seconds)", readme)


class TestReleaseWithFixedImages(unittest.TestCase):
    """main() on a made-up release that has images.lock.yml, in a folder of its own."""

    images = "1.0.0"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dist = Path(tmp.name, "dist")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(release.LOCK, "services: {}\n")
            archive.writestr("IMAGES_VERSION", self.images + "\n")
        built = mock.patch.object(
            release, "build", lambda *a: ("zevs-1.0.0.zip", buffer.getvalue())
        )
        for patch in (
            built,
            mock.patch.object(release, "ROOT", Path(tmp.name)),
            mock.patch.object(release, "git", lambda *a: b""),
            mock.patch.object(sys, "argv", ["release.py"]),
            mock.patch("builtins.print"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_no_release_without_the_source_archive(self) -> None:
        with self.assertRaisesRegex(SystemExit, "zevs-sources-1.0.0.tar"):
            release.main()
        self.assertFalse((self.dist / "zevs-1.0.0.zip").exists())
        self.assertFalse((self.dist / "SHA256SUMS").exists())

    def test_the_checksums_name_only_what_the_release_holds(self) -> None:
        # the source archive is attached to the pre-release sources-<version>, with a sums file of its own
        self.dist.mkdir()
        (self.dist / "zevs-sources-1.0.0.tar").write_bytes(b"sources")
        release.main()
        sums = (self.dist / "SHA256SUMS").read_text(encoding="ascii")
        self.assertRegex(sums, r"^[0-9a-f]{64}  zevs-1\.0\.0\.zip\n$")


class TestWhatIsRefused(unittest.TestCase):
    """main() again: a commit without fixed images, and from 1.1.0 on images of another version."""

    def release(self, version: str, images: str, locked: bool, *arguments: str) -> list[str]:
        """The files main() wrote into dist/."""
        with tempfile.TemporaryDirectory() as folder:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                if locked:
                    archive.writestr(release.LOCK, "services: {}\n")
                archive.writestr("IMAGES_VERSION", images + "\n")
            built = (f"zevs-{version}.zip", buffer.getvalue())
            asked: list[tuple] = []
            with (
                mock.patch.object(release, "build", lambda *a: asked.append(a) or built),
                mock.patch.object(release, "ROOT", Path(folder)),
                mock.patch.object(release, "git", lambda *a: b""),
                mock.patch.object(sys, "argv", ["release.py", *arguments]),
                mock.patch("builtins.print"),
            ):
                dist = Path(folder, "dist")
                dist.mkdir()
                (dist / f"zevs-sources-{version}.tar").write_bytes(b"sources")
                try:
                    release.main()
                finally:
                    self.assertEqual(asked, [tuple(a for a in arguments if a != "--test")])
                    self.written = sorted(p.name for p in dist.iterdir() if p.suffix != ".tar")
            return self.written

    def test_a_commit_without_fixed_images_needs_the_word_test(self) -> None:
        for arguments in ((), ("HEAD",)):
            with self.assertRaisesRegex(SystemExit, "no images.lock.yml"):
                self.release("1.1.0", "1.1.0", False, *arguments)
            self.assertEqual(self.written, [])
        for arguments in (("--test",), ("--test", "HEAD"), ("HEAD", "--test")):
            written = self.release("1.1.0", "1.1.0", False, *arguments)
            self.assertEqual(written, ["SHA256SUMS", "zevs-1.1.0.zip"])
        self.assertEqual(self.release("1.1.0", "1.1.0", True), ["SHA256SUMS", "zevs-1.1.0.zip"])

    def test_from_1_1_0_on_the_images_are_of_the_release(self) -> None:
        for version, images in (("1.1.0", "1.0.0"), ("1.1.1", "1.1.0"), ("2.0.0", "1.1.0")):
            for arguments in ((), ("--test",)):
                with self.assertRaisesRegex(SystemExit, "have to be the same"):
                    self.release(version, images, True, *arguments)
                self.assertEqual(self.written, [])
        # before that a release could keep the images of an earlier one (1.0.1)
        self.assertEqual(self.release("1.0.1", "1.0.0", True), ["SHA256SUMS", "zevs-1.0.1.zip"])


class TestVersions(unittest.TestCase):
    def test_the_programs_say_the_version_of_the_file(self) -> None:
        # the notice and "Update now" compare them
        version = (ROOT / "VERSION").read_text(encoding="ascii").strip()
        self.assertEqual((ROOT / "IMAGES_VERSION").read_text(encoding="ascii").strip(), version)
        main = (ROOT / "platform" / "api" / "main.py").read_text(encoding="utf-8")
        self.assertIn(f'\nVERSION = "{version}"\n', main)


class TestReleaseWithImagesOfAnEarlierVersion(TestReleaseWithFixedImages):
    """A release that changes the installer only: its images and their sources are published already."""

    images = "0.9.0"

    def test_no_release_without_the_source_archive(self) -> None:
        release.main()
        self.assertTrue((self.dist / "zevs-1.0.0.zip").exists())

    def test_the_checksums_name_only_what_the_release_holds(self) -> None:
        release.main()
        sums = (self.dist / "SHA256SUMS").read_text(encoding="ascii")
        self.assertRegex(sums, r"^[0-9a-f]{64}  zevs-1\.0\.0\.zip\n$")


if __name__ == "__main__":
    unittest.main()
