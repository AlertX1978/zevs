"""
Builds the ready-made images of the version in IMAGES_VERSION, checks what is inside them, and publishes them.

Usage, from the repository root:
    python tools/publish_images.py --private-words FILE             dry run: build, check, say what would be pushed
    python tools/publish_images.py --private-words FILE --collect   the same, then collect the source packages
    python tools/publish_images.py --private-words FILE --push      the same, then push and write images.lock.yml

The images are built from the files of the last commit, never from the working folder. Every layer of every image
(also files that a later layer removes), its history, its labels and its settings are searched for Premium
functions, .env files, keys and private words. Any finding stops the run before anything is pushed. A finding names
the image, the layer, the kind and a short hash of the path (SHA-256, first 12 characters), never what was found.

FILE holds the private words of the owner (names, addresses, paths), one per line; it is not part of the
repository. This script never signs in to a registry: `docker login ghcr.io` is done by the person, before --push.

images.lock.yml is written only when every pushed image can be read without signing in (a new GitHub package is
private until its owner makes it public).

--collect puts the source packages of the GPL and LGPL parts (tools/sources.py) into
dist/zevs-sources-<version>.tar. They are public before the images are: publish a pre-release with the tag
sources-<version> and attach that file, then --push, which refuses to run without the complete archive and
before anybody can download it, without signing in, with the same size and SHA-256. (A draft release cannot be
read by others, and v<version> must point to the later commit with images.lock.yml.) A version whose
images.lock.yml is committed is published and is never pushed again. Each step ends with the list of what comes
next.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import IO

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.test_no_premium import (  # noqa: E402
    PREMIUM_PATHS,
    PREMIUM_PY_IMPORT,
    PREMIUM_ROUTES,
    PREMIUM_WORDS,
)
from tests.test_no_private_data import (  # noqa: E402
    E_MAIL,
    E_MAIL_ALLOWED,
    HOME_PATH,
    SECRET,
    WINDOWS_PATH,
)
from tools import sources  # noqa: E402

PREFIX = "ghcr.io/alertx1978/zevs-"
# one service for each image: two that build the same one side by side race for its tag
BUILD_SERVICES = (
    "volume-init",
    "dashboard-mainnet",
    "node",
    "backtester",
    "forecaster",
    "platform-web",
)
RELEASES = "https://github.com/alertx1978/zevs/releases"
PROJECT = "zevs-free"
LOCK = "images.lock.yml"
MARKER = "# zevs-release-images"
LABELS = (
    "org.opencontainers.image.source",
    "org.opencontainers.image.version",
    "org.opencontainers.image.licenses",
)
# Where our own files are in an image. Other folders hold the base system and third-party packages.
APP_DIRS = (
    "srv/",
    "app/",
    "usr/share/nginx/html/",
    "etc/nginx/conf.d/",
    "etc/nginx/csp.conf",
    "usr/local/bin/zevs-start.sh",
)
# The web page's bundle holds third-party code (with its authors' addresses) next to ours.
BUNDLE = "usr/share/nginx/html/_next/"
NOTICES = tuple(
    f"usr/share/licenses/zevs/{n}" for n in ("LICENSE", "COPYRIGHT", "THIRD-PARTY-NOTICES.md")
)
# The licence texts of third parties that an image must carry, by the name of the image.
ENGINE_DIR = "usr/local/share/licenses/nautilus_trader/"
ENGINE_TEXTS = tuple(
    ENGINE_DIR + name
    for name in (
        "LICENSE",
        "crates/dydx-proto-0.4.0/LICENSE",
        "crates/dydx-proto-0.4.0/LICENSE-2025-11-20",
        "crates/rust-standard-library/COPYRIGHT-library.html",
    )
)
IMAGE_TEXTS = {
    "api": ENGINE_TEXTS,
    "node": ENGINE_TEXTS,
    "backtester": ENGINE_TEXTS,
    "forecaster": ("usr/share/licenses/intel-mkl/Intel-Simplified-Software-License.txt",),
}
ENV_FILE = re.compile(r"(^|/)\.env(\.(?!example$)[^/]*)?$")
KEY_FILE = re.compile(r"(^|/)(id_(rsa|ed25519)[^/]*|[^/]+\.(pem|key|ppk|p12|pfx))$")
# tests, test data and test tools: none of them belongs in an image
TEST_PATHS = re.compile(
    r"(^|/)(tests?|fixtures|golden|web_fixtures|e2e)/"
    r"|(^|/)(test_[^/]*\.py|[^/]*\.(test|spec)\.[cm]?[tj]sx?)$"
    r"|(^|/)(fixtures|parity_check|memory_probe)\.py$"
)
# folders of the base system where somebody's token could be left behind
TOKEN_DIRS = ("root/", "home/", "tmp/", "etc/", "opt/")
CHUNK = 1 << 20
# Lists of authors that third-party packages carry: full of other people's names.
CREDITS = re.compile(r"\.dist-info/(licenses/)?(AUTHORS|LICENSE)[^/]*$")


class Words:
    """The private words, found without regard to case. Much faster than a pattern on gigabytes."""

    def __init__(self, words: list[str]) -> None:
        self.words = [word.encode("utf-8").lower() for word in words]

    def search(self, data: bytes, *, whole: bool = False) -> bool:
        """`whole`: not as part of a longer word (third-party files: a name such as "Ann" is in many words)."""
        lower = data.lower()
        for word in self.words:
            start = lower.find(word)
            while start >= 0:
                end = start + len(word)
                if not whole or not (
                    lower[max(start - 1, 0) : start].isalpha() or lower[end : end + 1].isalpha()
                ):
                    return True
                start = lower.find(word, start + 1)
        return False


def words_pattern(words: Iterable[str]) -> Words | None:
    found = [word for word in words if word]
    return Words(found) if found else None


def read_words(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def fingerprint(text: str) -> str:
    """Stands for a path in a finding: the path itself may hold what must not be shown."""
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def check_text(where: str, text: str, *, generic: bool) -> Iterator[str]:
    """Keys and (generic) personal data in a text of our own. Says the kind, never what was found."""
    patterns = [("key or token", SECRET)]
    if generic:
        patterns += [("Windows path", WINDOWS_PATH), ("home folder", HOME_PATH)]
        if any(not E_MAIL_ALLOWED.search(m.group(0)) for m in E_MAIL.finditer(text)):
            yield f"{where}: e-mail address"
    for what, pattern in patterns:
        if pattern.search(text):
            yield f"{where}: {what}"


def check_member(where: str, name: str, content: IO[bytes], private: Words | None):
    """Findings in one file of one layer."""
    ours = name.startswith(APP_DIRS)
    if ENV_FILE.search(name):
        yield f"{where}: an .env file"
    if ours and KEY_FILE.search(name):
        yield f"{where}: a key file"
    if ours and PREMIUM_PATHS.search(name):
        yield f"{where}: a file of a Premium function"
    if ours and TEST_PATHS.search(name):
        yield f"{where}: a test or test data file"
    if private is not None and private.search(name.encode("utf-8", "surrogateescape")):
        yield f"{where}: a private word in the file name"
    if ours:
        data = content.read()
        if private is not None and private.search(data):
            yield f"{where}: a private word"
        text = data.decode("utf-8", "replace")
        yield from check_text(where, text, generic=not name.startswith(BUNDLE))
        if name.endswith(".py") and PREMIUM_PY_IMPORT.search(text):
            yield f"{where}: imports a Premium function"
        if PREMIUM_ROUTES.search(text):
            yield f"{where}: a route of a Premium function"
        return
    tokens = name.startswith(TOKEN_DIRS)
    words = private if not CREDITS.search(name) else None
    if words is None and not tokens:
        return
    tail = b""
    while block := content.read(CHUNK):
        data = tail + block
        if words is not None and words.search(data, whole=True):
            yield f"{where}: a private word"
            return
        if tokens and SECRET.search(data.decode("utf-8", "replace")):
            yield f"{where}: key or token"
            return
        tail = block[-200:]


def check_archive(image: str, archive: Path, private: Words | None) -> list[str]:
    """Findings in the file `docker save` wrote for one image."""
    found: list[str] = []
    seen: set[str] = set()
    with tarfile.open(archive) as outer:
        manifest = json.load(outer.extractfile("manifest.json"))
        for number, layer in enumerate(manifest[0]["Layers"], 1):
            with tarfile.open(fileobj=outer.extractfile(layer), mode="r|*") as files:
                for member in files:
                    name = member.name.removeprefix("./")
                    seen.add(name)
                    if not member.isfile():
                        continue
                    where = f"{image} layer {number} file {fingerprint(name)}"
                    found.extend(check_member(where, name, files.extractfile(member), private))
    wanted = NOTICES + IMAGE_TEXTS.get(image.removeprefix(PREFIX).split(":")[0], ())
    found.extend(f"{image}: {name} is missing" for name in wanted if name not in seen)
    return found


def check_settings(
    image: str, inspect: dict, history: str, version: str, private: Words | None
) -> list[str]:
    """Findings in the labels, the environment, the start command and the history of one image."""
    config = inspect.get("Config") or {}
    labels = config.get("Labels") or {}
    found = [f"{image}: label {name} is missing" for name in LABELS if not labels.get(name)]
    if labels.get(LABELS[1]) != version:
        found.append(f"{image}: the version label is not {version}")
    text = json.dumps(config) + "\n" + history
    if private is not None and private.search(text.encode("utf-8")):
        found.append(f"{image}: a private word in the history, labels or settings")
    # the maintainer label of a base image carries its own project's address
    ours = {**config, "Labels": {k: v for k, v in labels.items() if k != "maintainer"}}
    found.extend(check_text(f"{image} history and settings", json.dumps(ours), generic=True))
    found.extend(check_text(f"{image} history", history, generic=False))
    if PREMIUM_WORDS.search(text):
        found.append(f"{image}: a Premium name in the history, labels or settings")
    return found


# ------------------------------------------------------------------ Docker (the tests do not reach below here)
def run(*args: str, **options) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, **options)


def output(*args: str, **options) -> str:
    return run(*args, capture_output=True, **options).stdout.decode("utf-8", "replace")


def checkout(folder: Path) -> Path:
    """The files of the last commit, in `folder`."""
    archive = folder / "source.tar"
    run("git", "-C", str(ROOT), "archive", "-o", str(archive), "HEAD")
    source = folder / "source"
    with tarfile.open(archive) as files:
        files.extractall(source, filter="data")
    return source


def compose(source: Path, env_file: Path) -> list[str]:
    return [
        "docker",
        "compose",
        "-p",
        PROJECT,
        "--project-directory",
        str(source),
        "-f",
        str(source / "docker-compose.yml"),
        "--env-file",
        str(env_file),
    ]


def build_env(folder: Path, source: Path) -> Path:
    """An .env with placeholders, outside the build context: compose wants the variables, the images not."""
    example = (source / ".env.example").read_text(encoding="utf-8")
    names = ("PLATFORM_PASSWORD", "PLATFORM_SECRET_KEY", "PLATFORM_SECRETS_KEY")
    names += ("REDIS_PASSWORD", "FORECASTER_TOKEN")
    for name in names:
        example = re.sub(rf"(?m)^{name}=.*$", f"{name}={'x' * 44}", example)
    path = folder / "build.env"
    path.write_text(example, encoding="utf-8", newline="\n")
    return path


def services_of(command: list[str], version: str) -> dict[str, str]:
    """service -> image, for every service that runs one of our images."""
    doc = json.loads(output(*command, "--profile", "forecast", "config", "--format", "json"))
    found = {
        name: service["image"]
        for name, service in doc["services"].items()
        if service.get("image", "").startswith(PREFIX)
    }
    wrong = sorted({image for image in found.values() if not image.endswith(f":{version}")})
    if wrong:
        raise SystemExit(f"docker-compose.yml does not name version {version}: {wrong}")
    return found


def lock_text(version: str, services: dict[str, str], digests: dict[str, str]) -> str:
    lines = [
        MARKER,
        f"# The images of release {version}. Written by tools/publish_images.py; do not edit.",
        "services:",
    ]
    for name in sorted(services):
        image = services[name]
        lines += [f"  {name}:", f"    image: {image}@{digests[image]}"]
    return "\n".join(lines) + "\n"


def image_id(image: str) -> str:
    return output("docker", "image", "inspect", "--format", "{{.Id}}", image).strip()


def readable_without_signing_in(image: str, digest: str) -> bool:
    """Whether the registry hands this image to somebody who is not signed in."""
    repository = image.rsplit(":", 1)[0].removeprefix("ghcr.io/")
    try:
        ask = f"https://ghcr.io/token?scope=repository:{repository}:pull"
        with urllib.request.urlopen(ask, timeout=30) as reply:
            token = json.load(reply)["token"]
        accept = (
            "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, "
        )
        accept += "application/vnd.docker.distribution.manifest.list.v2+json, "
        accept += "application/vnd.docker.distribution.manifest.v2+json"
        request = urllib.request.Request(
            f"https://ghcr.io/v2/{repository}/manifests/{digest}",
            headers={"Authorization": f"Bearer {token}", "Accept": accept},
            method="HEAD",
        )
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.status == 200
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return False


def sources_are_public(url: str, archive: Path) -> bool:
    """Whether somebody who is not signed in gets exactly this file at this address."""
    wanted = hashlib.sha256()
    with archive.open("rb") as file:
        while block := file.read(CHUNK):
            wanted.update(block)
    got, size = hashlib.sha256(), 0
    try:
        request = urllib.request.Request(url, headers=sources.AGENT)
        with urllib.request.urlopen(request, timeout=120) as reply:
            while block := reply.read(CHUNK):
                got.update(block)
                size += len(block)
    except (urllib.error.URLError, OSError):
        return False
    return size == archive.stat().st_size and got.digest() == wanted.digest()


def pushed_digest(image: str) -> str:
    repository = image.rsplit(":", 1)[0]
    names = json.loads(
        output("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image)
    )
    for name in names:
        if name.startswith(repository + "@"):
            return name.split("@", 1)[1]
    raise SystemExit(f"Docker gives no digest for {image}: was it pushed?")


def committed_lock() -> str:
    """images.lock.yml of the last commit, or nothing."""
    try:
        return output("git", "-C", str(ROOT), "show", f"HEAD:{LOCK}")
    except subprocess.CalledProcessError:
        return ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--push", action="store_true", help="push the images and write images.lock.yml"
    )
    parser.add_argument(
        "--collect", action="store_true", help="collect the source packages; nothing is pushed"
    )
    parser.add_argument("--private-words", type=Path, help="file with private words, one a line")
    parser.add_argument("--no-build", action="store_true", help="check the images that are there")
    args = parser.parse_args()
    for flag in ("push", "collect"):
        if getattr(args, flag) and (not args.private_words or args.no_build):
            raise SystemExit(f"--{flag} needs --private-words and does not allow --no-build.")
    if args.push and args.collect:
        raise SystemExit("--collect first, then --push: the sources are offered before the images.")
    words = read_words(args.private_words) if args.private_words else []
    private = words_pattern(words)
    release = (ROOT / "VERSION").read_text(encoding="ascii").strip()
    version = (ROOT / "IMAGES_VERSION").read_text(encoding="ascii").strip()
    if (args.push or args.collect) and version != release:
        raise SystemExit(
            f"IMAGES_VERSION is {version} and VERSION is {release}: this release uses the published images of "
            f"{version}. To publish new images, write {release} into IMAGES_VERSION and docker-compose.yml."
        )
    if private is None:
        print("WARNING: no private words given; only the general checks run.")
    if (args.push or args.collect) and f":{version}@" in committed_lock():
        raise SystemExit(
            f"The images of version {version} are published already ({LOCK} is committed). Pushing again would "
            "move their tags: give this release a new version number in VERSION and IMAGES_VERSION."
        )

    with tempfile.TemporaryDirectory(prefix="zevs-publish-") as temporary:
        folder = Path(temporary)
        source = checkout(folder)
        command = compose(source, build_env(folder, source))
        services = services_of(command, version)
        images = sorted(set(services.values()))
        if not args.no_build:
            # no provenance record: `docker push` would send it, and nothing here looks into it
            platform = {
                **os.environ,
                "DOCKER_DEFAULT_PLATFORM": "linux/amd64",
                "BUILDX_NO_DEFAULT_ATTESTATIONS": "1",
            }
            run(*command, "--profile", "build", "build", "node-base", env=platform)
            run(*command, "build", *BUILD_SERVICES, env=platform)

        findings: list[str] = []
        sizes: dict[str, int] = {}
        checked: dict[str, str] = {}
        for image in images:
            print(f"Checking {image} ...", flush=True)
            checked[image] = image_id(image)
            inspect = json.loads(output("docker", "image", "inspect", image))[0]
            history = output("docker", "history", "--no-trunc", "--format", "{{.CreatedBy}}", image)
            findings += check_settings(image, inspect, history, version, private)
            archive = folder / "image.tar"
            run("docker", "save", "-o", str(archive), image)
            findings += check_archive(image, archive, private)
            sizes[image] = archive.stat().st_size
            archive.unlink()

    if findings:
        print("\n".join(findings[:200]))
        raise SystemExit(f"{len(findings)} findings. Nothing was pushed.")
    print("All checks passed.")
    for image in images:
        verb = "Pushing" if args.push else "Would push"
        print(f"{verb} {image}  ({sizes[image] / 1e6:.0f} MB as a saved archive)")
    if not (args.push or args.collect):
        print("Would collect the source packages (python tools/sources.py --list names them).")
        print("Dry run: nothing was pushed and images.lock.yml was not written.")
        return
    archive = sources.archive_path(version)
    files = sources.plan(images)
    again = f"python tools/publish_images.py --private-words {args.private_words}"
    if args.collect:
        if not sources.complete(files, archive):
            sources.collect(files, archive)
        sources.write_sums(archive)
        print(f"Sources: {archive}  {archive.stat().st_size / 1e6:.0f} MB. Nothing was pushed.")
        print(
            "Next, in this order:\n"
            f"1. On GitHub, publish a public pre-release with the tag sources-{version}, attach {archive.name} and "
            f"{archive.name}.sha256, and write as its text:\n"
            f"   Source packages of third parties, not the program. The program is in the release v{version}.\n"
            f"2. {again} --push\n"
            "3. If it says the packages are private, make them public and run step 2 again.\n"
            "4. Commit images.lock.yml, then: python tools/release.py, then python tools/build_setup_inno.py --iscc <ISCC.exe> (Windows)\n"
            f"5. Make the release v{version} on that commit and attach zevs-{version}.zip, "
            f"Zevs-Setup-{version}.exe and SHA256SUMS."
        )
        return
    if not sources.complete(files, archive):
        raise SystemExit(
            f"{archive} is missing or does not match these images. Run {again} --collect, publish the file in the "
            f"pre-release sources-{version}, then push. Nothing was pushed."
        )
    address = f"{RELEASES}/download/sources-{version}/{archive.name}"
    print(f"Reading {address} without signing in ...", flush=True)
    if not sources_are_public(address, archive):
        raise SystemExit(
            f"{address} does not give the file {archive.name} to everybody (same size and SHA-256). Publish the "
            f"pre-release sources-{version} with that file first. Nothing was pushed."
        )
    digests = {}
    for image in images:
        # what is pushed must be what was checked, also if a tag was moved in between
        if image_id(image) != checked[image]:
            raise SystemExit(f"{image} changed after it was checked. Run the script again.")
        run("docker", "push", image)
        if image_id(image) != checked[image]:
            raise SystemExit(f"{image} changed while it was pushed. Run the script again.")
        digests[image] = pushed_digest(image)
    private_ones = [i for i in images if not readable_without_signing_in(i, digests[i])]
    if private_ones:
        raise SystemExit(
            "Pushed, but these cannot be downloaded without signing in:\n  "
            + "\n  ".join(private_ones)
            + "\nMake the packages public (GitHub: the package, Package settings, Change visibility), then run "
            "again. images.lock.yml was not written."
        )
    (ROOT / LOCK).write_bytes(lock_text(version, services, digests).encode("utf-8"))
    print(
        f"Wrote {LOCK}. Next, in this order:\n"
        "1. Commit images.lock.yml, then: python tools/release.py, then python tools/build_setup_inno.py --iscc <ISCC.exe> (Windows)\n"
        f"2. Make the release v{version} on that commit and attach zevs-{version}.zip, Zevs-Setup-{version}.exe "
        f"and SHA256SUMS. The pre-release sources-{version} stays."
    )


if __name__ == "__main__":
    main()
