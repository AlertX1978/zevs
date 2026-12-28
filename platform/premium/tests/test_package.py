"""Z-T2: the contract's packages, one bad package for each line of 5.3, and the signatures."""

from __future__ import annotations

import base64
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from zevs_premium import launcher, package
from zevs_premium.signing import Refused

from tests import contract, packages

KEYS = contract.release_keys()
FILES = {"api/platform_api/__init__.py": b"# invented\n", "web/files.sha256": b"x\n"}


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.packages = self.folder / "packages"

    def install(self, archive, raw, signature, version="1.1.0"):
        path = packages.write(self.folder, archive)
        return package.install(path, raw, signature, self.packages, KEYS, version)

    def assert_refused(self, reason, archive, raw, signature, version="1.1.0"):
        with self.assertRaises(Refused) as caught:
            self.install(archive, raw, signature, version)
        self.assertEqual(caught.exception.reason, reason)
        # nothing is left behind, and nothing outside the packages folder
        self.assertEqual(list(self.packages.glob("*")) if self.packages.exists() else [], [])
        self.assertLessEqual(
            {p.name for p in self.folder.iterdir()}, {"packages", "package.tar.gz"}
        )

    def bad_tar(self, entries, reason, files=FILES, **pax):
        first = packages.package_json(files, "1.1.0.1", "1.1.0")
        archive = packages.tar_of([packages.entry("PACKAGE.json", first), *entries], **pax)
        raw, signature = packages.manifest_for(archive, first, "1.1.0.1", "1.1.0")
        self.assert_refused(reason, archive, raw, signature)


class TheContract(Case):
    def test_accepted_and_refused(self):
        cases = contract.data()["packages"]
        for case in cases["accepted"] + cases["refused"]:
            with self.subTest(case["name"]):
                made = case["manifest"]
                args = (
                    base64.b64decode(case["file"]),
                    base64.b64decode(made["manifest"]),
                    base64.b64decode(made["signature"]),
                )
                if "refuse" in case:
                    with self.assertRaises(Refused):
                        self.install(*args)
                else:
                    self.install(*args)
                self.assertEqual(list(self.packages.glob(".*")), [])

    def test_the_refused_manifests(self):
        given = contract.data()["package"]
        archive = base64.b64decode(given["file"])
        good = given["manifest"]
        self.install(
            archive, base64.b64decode(good["manifest"]), base64.b64decode(good["signature"])
        )
        for case in given["refused_manifests"]:
            with self.subTest(case["name"]), self.assertRaises(Refused):
                self.install(
                    archive,
                    base64.b64decode(case["manifest"]),
                    base64.b64decode(case["signature"]),
                )


class Good(Case):
    def test_files_modes_and_the_way_to_check_them_again(self):
        long_name = "site/common/" + "a" * 90 + "/" + "b" * 90 + ".py"
        files = FILES | {long_name: b"long\n"}
        archive, raw, signature = packages.make(files)
        folder = self.packages / self.install(archive, raw, signature)
        self.assertEqual((folder / long_name).read_bytes(), b"long\n")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((folder / long_name).stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE((folder / "site").stat().st_mode), 0o755)
        package.verify_installed(folder, KEYS, "1.1.0")
        for damage in (long_name, "PACKAGE.json", "manifest.sig", "web/files.sha256"):
            with self.subTest(damage):
                self.install(archive, raw, signature)  # fetched again over the damaged copy
                (folder / damage).write_bytes(b"changed")
                with self.assertRaises(Refused):
                    package.verify_installed(folder, KEYS, "1.1.0")


class Refusals(Case):
    def test_signature_product_edition_fits_and_a_lease_as_manifest(self):
        archive, raw, signature = packages.make(FILES)
        stranger = contract.private("stranger").sign(raw)
        self.assert_refused("signature", archive, raw, stranger)
        self.assert_refused("signature", archive, raw.replace(b"TEST", b"BEST"), signature)
        for changes, reason in (
            ({"product": "other"}, "product"),
            ({"edition": "free"}, "edition"),
            ({"version": "1.2.0.1"}, "fits"),
            ({"size": package.MAX_DOWNLOAD + 1}, "size"),
        ):
            with self.subTest(changes):
                made = packages.make(FILES, **changes)
                self.assert_refused(reason, *made)
        self.assert_refused("fits", archive, raw, signature, version="1.2.0")
        lease = contract.data()["documents"]["lease"]
        self.assert_refused(
            "signature",
            archive,
            base64.b64decode(lease["doc"]),
            base64.urlsafe_b64decode(lease["sig"] + "=="),
        )

    def test_wrong_file(self):
        archive, raw, signature = packages.make(FILES)
        self.assert_refused("checksum", archive + b"x", raw, signature)

    def test_only_ordinary_files(self):
        for kind in (
            tarfile.SYMTYPE,
            tarfile.LNKTYPE,
            tarfile.CHRTYPE,
            tarfile.DIRTYPE,
            tarfile.FIFOTYPE,
        ):
            with self.subTest(kind):
                self.bad_tar([packages.entry("api/x", b"", kind)], "only_files")

    def test_paths(self):
        for name in ("../x", "a/../x", "./x", "a//x", "/x", "a\\x", "a b", "a" * 241, "a:b"):
            with self.subTest(name=name[:20]):
                self.bad_tar([packages.entry(name, b"1")], "path", {name: b"1"})

    def test_a_name_that_is_not_ascii(self):
        # the header cannot hold it, so the record differs from the header
        self.bad_tar([packages.entry("\u00fc", b"1")], "name_header", {"\u00fc": b"1"})

    def test_a_name_twice_or_only_different_in_case(self):
        both = [packages.entry("a", b"1"), packages.entry("a", b"1")]
        self.bad_tar(both, "twice", {"a": b"1"})
        cases = [packages.entry("A", b"1"), packages.entry("a", b"1")]
        self.bad_tar(cases, "case", {"A": b"1", "a": b"1"})

    def test_a_name_that_is_a_file_and_a_folder(self):
        entries = [packages.entry("a", b"1"), packages.entry("a/b", b"1")]
        self.bad_tar(entries, "path", {"a": b"1", "a/b": b"1"})

    def test_the_list(self):
        self.bad_tar([packages.entry("extra", b"1")], "not_listed", {"a": b"1"})
        self.bad_tar([], "missing", {"a": b"1"})
        self.bad_tar([packages.entry("a", b"22")], "size", {"a": b"1"})
        self.bad_tar([packages.entry("a", b"2")], "hash", {"a": b"1"})

    def test_another_record_in_an_extended_header(self):
        info, data = packages.entry("a", b"1")
        info.pax_headers = {"mtime": "5"}
        self.bad_tar([(info, data)], "name_header", {"a": b"1"})
        info, data = packages.entry("short", b"1")
        info.pax_headers = {"path": "a"}
        self.bad_tar([(info, data)], "name_header", {"a": b"1"})

    def test_package_json_first_and_the_announced_one(self):
        first = packages.package_json(FILES, "1.1.0.1", "1.1.0")
        rows = [packages.entry(n, d) for n, d in FILES.items()]
        archive = packages.tar_of([*rows, packages.entry("PACKAGE.json", first)])
        raw, signature = packages.manifest_for(archive, first, "1.1.0.1", "1.1.0")
        self.assert_refused("package_json_is_first", archive, raw, signature)
        other = packages.package_json(FILES, "1.1.0.1", "1.1.0", extra=1)
        archive = packages.tar_of([packages.entry("PACKAGE.json", other), *rows])
        raw, signature = packages.manifest_for(archive, first, "1.1.0.1", "1.1.0")
        self.assert_refused("package_json_hash", archive, raw, signature)

    def test_the_hard_limits(self):
        archive, raw, signature = packages.make(FILES)
        for name, value in (
            ("MAX_FILES", 1),
            ("MAX_UNPACKED", 5),
            ("MAX_FILE", 5),
            ("MAX_PACKAGE_JSON", 10),
            ("MAX_DOWNLOAD", 10),
        ):
            with self.subTest(name):
                before = getattr(package, name)
                setattr(package, name, value)
                try:
                    with self.assertRaises(Refused):
                        self.install(archive, raw, signature)
                finally:
                    setattr(package, name, before)

    def test_a_cut_file(self):
        first = packages.package_json(FILES, "1.1.0.1", "1.1.0")
        whole = packages.make(FILES)[0]
        cut = whole[: len(whole) // 2]
        raw, signature = packages.manifest_for(cut, first, "1.1.0.1", "1.1.0")
        self.assert_refused("truncated", cut, raw, signature)


class PageReader(unittest.TestCase):
    def test_the_page_reader_is_always_started_behind_the_address_guard(self):
        """Without `--guard-proxy` the reader of web pages would go to the network directly."""
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "packages" / "abc" / "tools" / "fetch").mkdir(parents=True)
            with mock.patch.object(launcher, "PREMIUM", Path(temp)):
                lines = [line for line, _ in launcher.commands("tools", "abc")]
        readers = [line for line in lines if "8766" in line]  # the port of the page reader
        self.assertEqual(len(readers), 1)
        line = readers[0]
        # an argument of the bridge, not of the program that the bridge starts
        self.assertIn("--guard-proxy", line[: line.index("--")])


if __name__ == "__main__":
    unittest.main()
