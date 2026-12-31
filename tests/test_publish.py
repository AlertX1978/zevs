"""The publish script's checks, on made-up image archives. Docker is never called."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.tree import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import publish_images as publish
import release
from sources import Missing as SourceMissing

IMAGE = "ghcr.io/alertx1978/zevs-api:1.0.0"
WORD = "quartzfalcon"  # stands for a private word
CLEAN = {
    "usr/share/licenses/zevs/LICENSE": b"licence",
    "usr/share/licenses/zevs/COPYRIGHT": b"copyright",
    "usr/share/licenses/zevs/THIRD-PARTY-NOTICES.md": b"notices",
    "srv/platform_api/main.py": b"import os\n",
}
ENGINE = "usr/local/share/licenses/nautilus_trader/"
ENGINE_TEXTS = (
    ENGINE + "LICENSE",
    ENGINE + "crates/dydx-proto-0.4.0/LICENSE",
    ENGINE + "crates/dydx-proto-0.4.0/LICENSE-2025-11-20",
    ENGINE + "crates/rust-standard-library/COPYRIGHT-library.html",
)
INTEL = "usr/share/licenses/intel-mkl/Intel-Simplified-Software-License.txt"
# what each image must carry besides the three texts of Zevs itself
LICENCES = {
    "api": ENGINE_TEXTS,
    "node": ENGINE_TEXTS,
    "backtester": ENGINE_TEXTS,
    "forecaster": (INTEL,),
    "dashboard": (),
    "web": (),
}
CLEAN.update(dict.fromkeys(ENGINE_TEXTS, b"licence"))
LABELS = {
    "org.opencontainers.image.source": "https://github.com/alertx1978/zevs",
    "org.opencontainers.image.version": "1.0.0",
    "org.opencontainers.image.licenses": "AGPL-3.0-only",
}


def tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class TestImageChecks(unittest.TestCase):
    def findings(self, *layers: dict[str, bytes], image: str = IMAGE) -> list[str]:
        names = [f"layer{n}.tar" for n in range(len(layers))]
        outer = {name: tar(layer) for name, layer in zip(names, layers, strict=True)}
        outer["manifest.json"] = json.dumps([{"Layers": names}]).encode("utf-8")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "image.tar")
            path.write_bytes(tar(outer))
            return publish.check_archive(image, path, publish.words_pattern([WORD]))

    def assert_found(self, what: str, *layers: dict[str, bytes]) -> None:
        found = self.findings(CLEAN, *layers)
        self.assertTrue([line for line in found if what in line], found)

    def test_a_finding_never_shows_what_was_found(self) -> None:
        token = "ghp_" + "a" * 36
        address = "someone@" + "mail-host.org"
        files = {
            f"srv/{WORD}.txt": b"x",
            "srv/b.txt": f"{token} {address} {WORD}".encode(),
            "root/c": token.encode(),
        }
        found = "\n".join(self.findings(CLEAN, files))
        for secret in (WORD, token, address, "b.txt"):
            self.assertNotIn(secret, found.lower())
        self.assertIn(publish.fingerprint("srv/b.txt"), found)
        inspect = {"Config": {"Labels": dict(LABELS), "Env": [f"T={token}"]}}
        said = "\n".join(publish.check_settings(IMAGE, inspect, address, "1.0.0", None))
        self.assertTrue(said)
        self.assertNotIn(token, said)
        self.assertNotIn(address, said)

    def test_tokens_outside_the_app_folders_are_found(self) -> None:
        token = ("ghp_" + "a" * 36).encode()
        for name in ("root/.netrc", "home/u/x", "tmp/x", "etc/x", "opt/x"):
            self.assert_found("key or token", {name: token})
        self.assertEqual(self.findings(CLEAN, {"usr/lib/x": token}), [])

    def test_a_clean_image(self) -> None:
        self.assertEqual(self.findings(CLEAN), [])

    def test_what_is_found(self) -> None:
        self.assert_found(".env file", {"app/.env": b"A=1"})
        self.assert_found(".env file", {"opt/x/.env.production": b"A=1"})
        self.assert_found("Premium function", {"srv/platform_api/autopilot.py": b""})
        self.assert_found(
            "imports a Premium", {"srv/platform_api/x.py": b"import " + b"mcp_tools\n"}
        )
        self.assert_found(
            "route of a Premium", {"usr/share/nginx/html/a.js": b'"/api/' + b'autopilot"'}
        )
        self.assert_found("key file", {"srv/id_ed25519": b"x"})
        self.assert_found("key or token", {"srv/a.txt": b"ghp_" + b"a" * 36})
        self.assert_found("private word", {"srv/a.txt": b"by QuartzFalcon"})
        # also in a third-party file, and across a block boundary
        self.assert_found(
            "private word", {"usr/lib/x.bin": b"\0" * (publish.CHUNK - 4) + WORD.encode()}
        )
        self.assert_found("e-mail", {"srv/a.txt": b"someone@" + b"mail-host.org"})

    def test_no_test_and_no_test_data_is_let_into_an_image(self) -> None:
        for name in (
            "srv/platform_api/tests/test_api.py",
            "srv/dashboard/test_streams.py",
            "srv/dashboard/fixtures/a.json",
            "srv/golden/ema_cross.graph.json",
            "srv/web_fixtures/a.json",
            "srv/platform_worker/fixtures.py",
            "app/x.test.ts",
        ):
            self.assert_found("test or test data", {name: b""})
        self.assertEqual(self.findings(CLEAN, {"usr/lib/python/x/tests/test_a.py": b""}), [])

    def test_in_third_party_files_a_private_word_counts_only_on_its_own(self) -> None:
        self.assertEqual(self.findings(CLEAN, {"usr/lib/x.py": f"my{WORD}sub = 1".encode()}), [])
        self.assert_found("private word", {"usr/lib/x.py": f"by {WORD}.".encode()})
        self.assert_found("private word", {"srv/x.py": f"my{WORD}sub = 1".encode()})
        credits = {"usr/lib/x-1.0.dist-info/licenses/AUTHORS.txt": f"{WORD} Smith".encode()}
        self.assertEqual(self.findings(CLEAN, credits), [])

    def test_a_file_that_a_later_layer_removes_is_still_found(self) -> None:
        self.assert_found(".env file", {"srv/.env": b"A=1"}, {"srv/.wh..env": b""})

    def test_a_missing_licence(self) -> None:
        for name, extra in LICENCES.items():
            image = f"ghcr.io/alertx1978/zevs-{name}:1.0.0"
            wanted = [n for n in CLEAN if n.startswith("usr/share/licenses/zevs/")] + list(extra)
            complete = {n: b"licence" for n in wanted}
            self.assertEqual(self.findings(complete, image=image), [], name)
            for left_out in wanted:
                rest = {n: d for n, d in complete.items() if n != left_out}
                found = self.findings(rest, image=image)
                self.assertEqual(found, [f"{image}: {left_out} is missing"], name)

    def test_labels_and_history(self) -> None:
        private = publish.words_pattern([WORD])
        inspect = {"Config": {"Labels": dict(LABELS), "Env": ["PATH=/usr/bin"]}}
        check = publish.check_settings
        self.assertEqual(check(IMAGE, inspect, "RUN pip install x", "1.0.0", private), [])
        self.assertTrue(check(IMAGE, {"Config": {}}, "", "1.0.0", private))
        self.assertTrue(check(IMAGE, inspect, "RUN echo " + WORD, "1.0.0", private))
        self.assertTrue(check(IMAGE, inspect, "COPY autopilot.py /srv", "1.0.0", private))
        self.assertTrue(check(IMAGE, inspect, "", "1.0.1", private))
        token = {"Config": {"Labels": dict(LABELS), "Env": ["T=ghp_" + "a" * 36]}}
        self.assertTrue(check(IMAGE, token, "", "1.0.0", private))

    def test_the_lock_is_one_the_release_accepts(self) -> None:
        services = {"platform-api": IMAGE, "recorder": IMAGE}
        text = publish.lock_text("1.0.0", services, {IMAGE: "sha256:" + "a" * 64})
        self.assertTrue(text.startswith(publish.MARKER + "\n"))
        release.check_lock(text, "1.0.0")
        for wrong in (text.replace("@sha256:", "@sha1:"), "services:\n"):
            self.assertRaises(SystemExit, release.check_lock, wrong, "1.0.0")
        self.assertRaises(SystemExit, release.check_lock, text, "1.0.1")


class TestPublicSources(unittest.TestCase):
    """sources_are_public() with the address replaced."""

    def look(self, body: bytes | None) -> bool:
        def urlopen(request, **_):
            if body is None:  # a draft release, or nothing at that address
                raise publish.urllib.error.HTTPError(str(request), 404, "Not Found", {}, None)
            return io.BytesIO(body)

        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder, "a.tar")
            archive.write_bytes(b"the sources")
            with mock.patch.object(publish.urllib.request, "urlopen", urlopen):
                return publish.sources_are_public("https://example.test/a.tar", archive)

    def test_only_the_same_bytes_count(self) -> None:
        self.assertTrue(self.look(b"the sources"))
        for body in (None, b"the source", b"the sourceS", b"the sources."):
            self.assertFalse(self.look(body), body)


class TestPublishing(unittest.TestCase):
    """main() with Docker, Git and the registry replaced, in a folder of its own."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        (self.folder / "VERSION").write_text("1.0.0\n", encoding="ascii")
        (self.folder / "IMAGES_VERSION").write_text("1.0.0\n", encoding="ascii")
        (self.folder / "words.txt").write_text(WORD + "\n", encoding="utf-8")
        self.lock = self.folder / publish.LOCK
        self.calls: list[tuple[str, ...]] = []
        self.environments: list[dict] = []

    def run_main(
        self,
        *arguments: str,
        findings=(),
        broken_push=0,
        moved=False,
        public=True,
        no_source=False,
        moved_in_push=False,
        committed="",
        sources_public=True,
    ):
        self.said: list[str] = []
        ids: list[str] = []

        def collect(files, target: Path) -> None:
            self.calls.append(("collect-sources",))
            if no_source:
                raise SourceMissing("No source for: busybox")
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(b"tar")

        stand_in = mock.Mock()
        stand_in.plan = lambda images: []
        stand_in.collect = collect
        stand_in.complete = lambda files, target: target.is_file()
        stand_in.archive_path = lambda version: self.folder / "dist" / f"sources-{version}.tar"

        def run(*args: str, **options) -> subprocess.CompletedProcess:
            self.calls.append(args)
            if "env" in options:
                self.environments.append(options["env"])
            if args[:2] == ("docker", "save"):
                Path(args[3]).write_bytes(b"")
            if args[:2] == ("docker", "push"):
                if len([c for c in self.calls if c[:2] == ("docker", "push")]) == broken_push:
                    raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 0, b"")

        def output(*args: str, **_options) -> str:
            if args[0] == "git":
                if not committed:
                    raise subprocess.CalledProcessError(128, args)
                return committed
            if "{{.Id}}" in args:
                ids.append(args[-1])
                # the second look at an image is the one before its push
                if moved and ids.count(args[-1]) > 1:
                    return "sha256:2"
                # the third look is the one after its push
                return "sha256:2" if moved_in_push and ids.count(args[-1]) > 2 else "sha256:1"
            if "{{json .RepoDigests}}" in args:
                return json.dumps([args[-1].rsplit(":", 1)[0] + "@sha256:" + "a" * 64])
            return json.dumps([{"Config": {"Labels": LABELS}}]) if "inspect" in args else ""

        services = {"platform-api": IMAGE, "node": IMAGE.replace("-api:", "-node:")}
        patches = {
            "ROOT": self.folder,
            "run": run,
            "output": output,
            "checkout": lambda folder: ROOT,
            "services_of": lambda command, version: services,
            "check_archive": lambda *a: list(findings),
            "readable_without_signing_in": lambda image, digest: public,
            "sources_are_public": lambda url, archive: (
                self.calls.append(("look", url)) or sources_public
            ),
            "sources": stand_in,
        }

        def say(*words, **_options) -> None:
            self.said.append(" ".join(str(word) for word in words))

        with mock.patch.multiple(publish, **patches), mock.patch("builtins.print", say):
            with mock.patch.object(sys, "argv", ["publish_images.py", *arguments]):
                publish.main()

    def test_no_push_while_the_release_keeps_the_images_of_an_earlier_one(self) -> None:
        (self.folder / "VERSION").write_text("1.0.1\n", encoding="ascii")
        for flag in ("--push", "--collect"):
            with self.assertRaisesRegex(SystemExit, "IMAGES_VERSION is 1.0.0 and VERSION is 1.0.1"):
                self.run_main(flag, "--private-words", str(self.folder / "words.txt"))
        self.assertEqual(self.calls, [])

    def pushes(self) -> int:
        return len([c for c in self.calls if "push" in c])

    def push(self, *, collected: bool = True, **how) -> None:
        if collected:  # what `--collect` leaves behind
            archive = self.folder / "dist" / "sources-1.0.0.tar"
            archive.parent.mkdir(exist_ok=True)
            archive.write_bytes(b"tar")
        self.run_main("--push", "--private-words", str(self.folder / "words.txt"), **how)

    def collect(self, **how) -> None:
        self.run_main("--collect", "--private-words", str(self.folder / "words.txt"), **how)

    def test_dry_run_is_the_default(self) -> None:
        self.run_main()
        self.assertFalse([c for c in self.calls if "push" in c or "login" in c], self.calls)
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.environments[0]["BUILDX_NO_DEFAULT_ATTESTATIONS"], "1")

    def test_the_build_names_one_service_for_each_image(self) -> None:
        # two services of one image built side by side race for its tag
        self.run_main()
        build = [c for c in self.calls if "build" in c and "node-base" not in c]
        self.assertEqual(len(build), 1, self.calls)
        named = build[0][build[0].index("build") + 1 :]
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        images: dict[str, str] = {}
        for block in re.split(r"(?m)^  (?=[a-z])", compose):
            image = re.search(r"(?m)^    image: .*ghcr\.io/alertx1978/(zevs-[a-z]+):", block)
            if image and re.search(r"(?m)^    build:", block):
                images[block.partition(":")[0]] = image.group(1)
        self.assertEqual(sorted(images[name] for name in named), sorted(set(images.values())))

    def test_push_needs_the_private_words(self) -> None:
        self.assertRaises(SystemExit, self.run_main, "--push")

    def test_a_push_writes_the_lock(self) -> None:
        self.push()
        self.assertEqual(self.pushes(), 2)
        release.check_lock(self.lock.read_text(encoding="utf-8"), "1.0.0")

    def test_a_push_without_the_collected_sources_is_refused(self) -> None:
        self.assertRaises(SystemExit, self.push, collected=False)
        self.assertEqual(self.pushes(), 0)
        self.assertFalse(self.lock.exists())

    def test_sources_that_cannot_be_read_by_everyone_mean_no_push(self) -> None:
        with self.assertRaisesRegex(SystemExit, "Nothing was pushed"):
            self.push(sources_public=False)
        self.assertEqual(self.pushes(), 0)
        self.assertFalse(self.lock.exists())

    def test_the_sources_are_looked_for_before_the_first_push(self) -> None:
        self.push()
        kinds = [c[0] if c[0] == "look" else c[:2] for c in self.calls]
        self.assertLess(kinds.index("look"), kinds.index(("docker", "push")))
        address = (
            "https://github.com/alertx1978/zevs/releases/download/sources-1.0.0/sources-1.0.0.tar"
        )
        self.assertIn(("look", address), self.calls)

    def test_collecting_pushes_nothing_and_asks_for_the_public_sources_first(self) -> None:
        self.collect()
        self.assertIn(("collect-sources",), self.calls)
        self.assertEqual(self.pushes(), 0)
        said = "\n".join(self.said)
        self.assertIn("1. ", said)
        self.assertLess(said.index("public pre-release"), said.index("--push"))
        self.assertIn("sources-1.0.0", said)
        self.assertNotIn("draft release v1.0.0 and attach", said)
        self.assertIn("sources-1.0.0.tar", said)
        self.assertIn("sources-1.0.0.tar.sha256", said)
        self.assertIn(
            "Source packages of third parties, not the program. The program is in the release v1.0.0.",
            said,
        )

    def test_a_complete_archive_is_not_downloaded_again(self) -> None:
        self.collect()
        self.collect()
        self.push(collected=False)
        self.assertEqual(self.calls.count(("collect-sources",)), 1)
        self.assertEqual(self.pushes(), 2)

    def test_a_missing_source_means_no_push(self) -> None:
        self.assertRaises(SystemExit, self.collect, no_source=True)
        self.assertEqual(self.pushes(), 0)
        self.assertFalse(self.lock.exists())

    def test_a_published_version_is_never_pushed_again(self) -> None:
        committed = publish.lock_text("1.0.0", {"node": IMAGE}, {IMAGE: "sha256:" + "a" * 64})
        with self.assertRaisesRegex(SystemExit, "new version number"):
            self.push(committed=committed)
        self.assertEqual(self.pushes(), 0)
        older = committed.replace(":1.0.0@", ":0.9.0@")
        self.push(committed=older)
        self.assertEqual(self.pushes(), 2)

    def test_an_image_that_changes_while_it_is_pushed_means_no_lock(self) -> None:
        self.assertRaises(SystemExit, self.push, moved_in_push=True)
        self.assertEqual(self.pushes(), 1)
        self.assertFalse(self.lock.exists())

    def test_a_dry_run_downloads_no_source(self) -> None:
        self.run_main()
        self.assertNotIn(("collect-sources",), self.calls)

    def test_findings_mean_no_push(self) -> None:
        self.assertRaises(SystemExit, self.push, findings=["x"])
        self.assertEqual(self.pushes(), 0)
        self.assertFalse(self.lock.exists())

    def test_a_push_that_fails_halfway_leaves_no_lock(self) -> None:
        self.assertRaises(subprocess.CalledProcessError, self.push, broken_push=2)
        self.assertFalse(self.lock.exists())

    def test_an_image_that_changed_after_the_check_is_not_pushed(self) -> None:
        self.assertRaises(SystemExit, self.push, moved=True)
        self.assertEqual(self.pushes(), 0)
        self.assertFalse(self.lock.exists())

    def test_private_packages_mean_no_lock(self) -> None:
        self.assertRaises(SystemExit, self.push, public=False)
        self.assertFalse(self.lock.exists())


if __name__ == "__main__":
    unittest.main()
