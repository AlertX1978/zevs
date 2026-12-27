"""The source packages of the GPL and LGPL parts (tools/sources.py), with the servers and Docker replaced."""

from __future__ import annotations

import hashlib
import json
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from tests.tree import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import sources

APK = """C:Q1abc
P:busybox-binsh
V:1.37.0-r1
L:GPL-2.0-only
o:busybox
c:0123456789012345678901234567890123456789

P:nginx
V:1.30.6-r1
L:BSD-2-Clause
o:nginx
c:aaaa
"""
DPKG = (
    "#dpkg\nbash\t5.2-1\nglibc\t2:2.41-1\n#python\ncertifi\t2026.1\tMPL-2.0\nchardet\t5.0\tLGPL\n"
)


class TestWhatIsWanted(unittest.TestCase):
    def test_alpine_takes_the_gpl_packages_by_origin(self) -> None:
        debian, alpine, python = sources.read_listing("#apk 3.24.1\n" + APK)
        commit = "0123456789012345678901234567890123456789"
        self.assertEqual(alpine, {("busybox", "1.37.0-r1", commit, "3.24")})
        self.assertFalse(debian or python)

    def test_debian_and_python(self) -> None:
        debian, alpine, python = sources.read_listing(DPKG)
        self.assertEqual(debian, {("bash", "5.2-1"), ("glibc", "2:2.41-1")})
        self.assertEqual(python, {("chardet", "5.0")})
        self.assertFalse(alpine)

    def test_mpl_is_not_taken_for_gpl(self) -> None:
        self.assertIsNone(sources.COPYLEFT.search("MPL-2.0"))
        for licence in (
            "GPL-2.0-only",
            "LGPL-2.1-or-later",
            "GNU General Public License",
            "AGPL-3.0",
        ):
            self.assertIsNotNone(sources.COPYLEFT.search(licence), licence)

    def test_an_image_without_a_list_stops(self) -> None:
        self.assertRaises(SystemExit, sources.read_listing, "sh: not found\n")


# what the listing prints for the real images: the libraries are stripped, so the compiler field is empty
PACKAGES = "/usr/local/lib/python3.13/site-packages"
REAL = {
    "numpy.libs/libgfortran-040039e1-0352e75f.so.5.0.0": "c6090048eccc763522c12ef016f81da6b627cb3a044f55cf0479a839c41c0980",
    "numpy.libs/libquadmath-96973f99-934c22de.so.0.0.0": "6ed5137f412781ad7863439fb543613f620b43c32b63292a0029246162f5bbc6",
    "torch/lib/libgomp.so.1": "78511033caddec6ccae8f4d62b94d56135f377c4cee33120e6d7df2ef499f69f",
    "numpy.libs/libgfortran-83c28eba-468e71e5.so.5.0.0": "a6a368328d02a5d8a149746f13f6268f8cc9192df5c18777b25c3c9b5ef52160",
    "numpy.libs/libquadmath-2284e583-a9307bba.so.0.0.0": "6bc3069003caec1f075be3c51ae8355332f081fa9465910c4b5724e7fe7d8ad4",
}
LIBS = (
    "#libs\n"
    + "".join(f"{PACKAGES}/{path}\t\t{digest}\n" for path, digest in REAL.items())
    + f"{PACKAGES}/numpy.libs/libscipy_openblas64_-32a4b2.so\t14.2.1\t{'e' * 64}\n"
)


class TestWhatIsBuiltIn(unittest.TestCase):
    def test_built_using_is_taken_too(self) -> None:
        listing = (
            "#dpkg\nrust-sequoia-sqv\t1.3.0-3\trust-nettle (= 7.3.0-1), rust-sequoia-openpgp (= 2.0.0-2), \n"
            "bash\t5.2-1\t, \n#python\n" + LIBS
        )
        debian, _, python = sources.read_listing(listing)
        self.assertEqual(
            debian,
            {
                ("rust-sequoia-sqv", "1.3.0-3"),
                ("rust-nettle", "7.3.0-1"),
                ("rust-sequoia-openpgp", "2.0.0-2"),
                ("bash", "5.2-1"),
            },
        )
        self.assertFalse(python)
        for field in ("${Built-Using}", "${Static-Built-Using}"):
            self.assertIn(field, sources.LIST_PACKAGES)

    def test_the_gcc_libraries_in_wheels(self) -> None:
        releases, unknown = sources.bundled_libraries("#dpkg\n#python\n" + LIBS)
        self.assertEqual((releases, unknown), ({"4.8.5", "8.3.0", "8.5.0"}, []))
        self.assertIn("sha256sum", sources.LIST_PACKAGES)

    def test_a_bundled_library_that_is_not_known_stops(self) -> None:
        listing = (
            "#dpkg\n#python\n#libs\n/x/a.libs/libnew.so.1\t14.2.1\t"
            + "a" * 64
            + "\n/x/b.libs/libgomp.so.1\t14.2.1\t"
            + "b" * 64
            + "\n"
        )
        with (
            mock.patch.object(sources, "fetch", lambda url, **_: (b"", 0)),
            mock.patch.object(sources, "docker_run", lambda *a: listing),
            mock.patch.object(sources, "crate_files", lambda *a: []),
            mock.patch("builtins.print"),
            self.assertRaises(sources.Missing) as stopped,
        ):
            sources.plan(["image"])
        self.assertIn("libnew.so.1", str(stopped.exception))
        self.assertIn("is not in the table", str(stopped.exception))
        self.assertIn("b" * 64, str(stopped.exception))

    def test_an_older_release_has_no_xz_archive(self) -> None:
        def fetch(url: str, *, head: bool = False):
            if url.endswith("sha512.sum"):
                return (
                    "c" * 128 + "  gcc-4.8.5.tar.gz\n" + "d" * 128 + "  gcc-4.8.5.tar.bz2\n"
                ).encode(), None
            return b"", 5

        with mock.patch.object(sources, "fetch", fetch):
            found = sources.gcc_files("4.8.5")[0]
        self.assertEqual((found.name, found.digest), ("gcc/gcc-4.8.5.tar.bz2", "d" * 128))

    def test_gcc_and_the_crate_are_checked_against_published_sums(self) -> None:
        lock = (
            'name = "dydx-proto"\nversion = "0.4.0"\nsource = "x"\nchecksum = "' + "a" * 64 + '"\n'
        )

        def fetch(url: str, *, head: bool = False):
            if url.endswith("sha512.sum"):
                return ("b" * 128 + "  gcc-14.2.0.tar.xz\n").encode(), None
            if url.endswith("Cargo.lock"):
                return lock.encode(), None
            return b"", 5

        with mock.patch.object(sources, "fetch", fetch):
            gcc = sources.gcc_files("14.2.0")[0]
            crate = sources.crate_files("dydx-proto", "0.4.0")[0]
            self.assertRaises(ValueError, sources.crate_files, "other", "1.0.0")
        self.assertEqual((gcc.algorithm, gcc.digest), ("sha512", "b" * 128))
        self.assertEqual((crate.algorithm, crate.digest), ("sha256", "a" * 64))


class TestTheImages(unittest.TestCase):
    def test_every_image_of_the_release_is_looked_into(self) -> None:
        names = {image.split("/")[-1] for image in sources.images_of("1.0.0")}
        self.assertEqual(
            names,
            {
                f"zevs-{n}:1.0.0"
                for n in ("api", "backtester", "dashboard", "forecaster", "node", "web")
            },
        )


class TestCollecting(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "zevs-sources-1.0.0.tar"

    def collect(self, served: dict[str, bytes], files: list[sources.File]) -> None:
        def fetch(url: str, *, head: bool = False):
            if url not in served:
                raise urllib.error.URLError("not there")
            return served[url], len(served[url])

        with mock.patch.object(sources, "fetch", fetch), mock.patch("builtins.print"):
            sources.collect(files, self.target)

    def file(self, name: str, content: bytes) -> sources.File:
        digest = hashlib.sha256(content).hexdigest()
        return sources.File(name, f"https://x/{name}", "sha256", digest, len(content))

    def test_every_file_and_a_list_of_them(self) -> None:
        self.collect(
            {"https://x/a": b"one", "https://x/b": b"two"},
            [self.file("a", b"one"), self.file("b", b"two")],
        )
        with tarfile.open(self.target) as archive:
            self.assertEqual(archive.getnames(), ["a", "b", "MANIFEST.txt"])
            self.assertIn(b"https://x/b", archive.extractfile("MANIFEST.txt").read())
        sums = self.target.with_name("zevs-sources-1.0.0.tar.sha256")
        digest = hashlib.sha256(self.target.read_bytes()).hexdigest()
        self.assertEqual(sums.read_bytes(), f"{digest}  zevs-sources-1.0.0.tar\n".encode("ascii"))

    def test_an_archive_is_complete_only_when_its_list_matches_the_plan(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder, "sources.tar")
            files = [sources.File("a.tar.gz", "https://example.invalid/a")]
            self.assertFalse(sources.complete(files, target))
            with mock.patch.object(sources, "fetch", lambda url, **k: (b"data", 4)):
                with mock.patch("builtins.print"):
                    sources.collect(files, target)
            self.assertTrue(sources.complete(files, target))
            more = [*files, sources.File("b.tar.gz", "https://example.invalid/b")]
            self.assertFalse(sources.complete(more, target))
            other = [sources.File("a.tar.gz", "https://example.invalid/new")]
            self.assertFalse(sources.complete(other, target))
            target.write_bytes(target.read_bytes()[:600])
            self.assertFalse(sources.complete(files, target))

    def test_a_source_that_cannot_be_had_stops_and_is_named(self) -> None:
        with self.assertRaises(sources.Missing) as stopped:
            self.collect(
                {"https://x/a": b"one"}, [self.file("a", b"one"), self.file("gone-1.0", b"two")]
            )
        self.assertIn("gone-1.0", str(stopped.exception))
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_a_wrong_checksum_stops(self) -> None:
        with self.assertRaises(sources.Missing):
            self.collect({"https://x/a": b"changed"}, [self.file("a", b"one")])
        self.assertFalse(self.target.exists())

    def test_the_plan_names_every_source_that_is_missing(self) -> None:
        def fetch(url: str, *, head: bool = False):
            raise urllib.error.URLError("not there")

        with (
            mock.patch.object(sources, "fetch", fetch),
            mock.patch.object(sources, "docker_run", lambda *a: DPKG),
            mock.patch("builtins.print"),
            self.assertRaises(sources.Missing) as stopped,
        ):
            sources.plan(["image"])
        for name in ("Debian bash 5.2-1", "Debian glibc", "Python chardet 5.0"):
            self.assertIn(name, str(stopped.exception))

    def test_a_debian_source_package(self) -> None:
        answer = {
            "result": [{"hash": "h1"}, {"hash": "h2"}],
            "fileinfo": {
                "h1": [{"name": "bash_5.2-1.dsc", "size": 3}],
                "h2": [{"name": "bash_5.2.orig.tar.xz", "size": 9}],
            },
        }
        with mock.patch.object(
            sources, "fetch", lambda url, **_: (json.dumps(answer).encode(), None)
        ):
            files = sources.debian_files("bash", "5.2-1")
        self.assertEqual([f.size for f in files], [3, 9])
        self.assertTrue(all(f.algorithm == "sha1" for f in files))

    def test_the_files_of_the_recipe_folder_are_named_by_their_git_hash(self) -> None:
        listing = [
            {
                "type": "file",
                "name": "APKBUILD",
                "download_url": "https://x/APKBUILD",
                "sha": "s1",
                "size": 6,
            },
            {
                "type": "file",
                "name": "fix.patch",
                "download_url": "https://x/fix",
                "sha": "s2",
                "size": 5,
            },
        ]

        def fetch(url: str, *, head: bool = False):
            if "contents" in url:
                return json.dumps(listing).encode(), None
            return b"recipe", 7

        with (
            mock.patch.object(sources, "fetch", fetch),
            mock.patch.object(
                sources,
                "recipe_sources",
                lambda *a: ([("x.tar.gz", "https://y/x.tar.gz")], {"x.tar.gz": "d" * 128}),
            ),
        ):
            files = sources.alpine_files("image", "x", "1-r0", "abc", "3.24")
        self.assertEqual([f.algorithm for f in files], ["git", "git", "sha512"])
        # what `git hash-object` says for this content
        self.assertEqual(sources.blob_sha1(b"hello\n"), "ce013625030ba8dba906f756967f9e9ca394464a")
        self.collect(
            {"https://x/a": b"one"},
            [sources.File("a", "https://x/a", "git", sources.blob_sha1(b"one"), 3)],
        )
        with self.assertRaises(sources.Missing):
            self.collect(
                {"https://x/a": b"two"},
                [sources.File("a", "https://x/a", "git", sources.blob_sha1(b"one"), 3)],
            )


if __name__ == "__main__":
    unittest.main()
