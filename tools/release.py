"""
Builds the release file dist/zevs-<version>.zip and dist/SHA256SUMS from the files of one Git commit.

Usage, from the repository root: python tools/release.py [--test] [commit]   (default: HEAD)

The same commit always gives the same bytes: the files come from Git (never from the working folder), in name
order, with the commit's own time, fixed permissions and no compression (compressed bytes differ between
zlib versions).

images.lock.yml (written by tools/publish_images.py after a push, then committed) fixes the images of the release
by digest. A commit without it is refused; --test makes a test release of it, which uses the version tags.
From 1.1.0 on IMAGES_VERSION has to equal VERSION: the notice and "Update now" compare the version of the images,
so a release that kept older images would be offered for ever. With images.lock.yml, the release is refused
unless dist/zevs-sources-<version>.tar is there (tools/publish_images.py --collect). The file IMAGES_VERSION names
the version of the images: a release that changes only the installer keeps the images, and their published sources,
of an earlier version, and needs no new source archive. It writes SHA256SUMS with the
ZIP only (tools/build_setup_inno.py then adds the setup file for Windows): the source archive is attached to the
pre-release sources-<version>, with a sums file of its own.
"""

from __future__ import annotations

import hashlib
import io
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CRLF = (".cmd", ".ps1")
RUNNABLE = (".sh",)
LOCK = "images.lock.yml"
# from this version on a release has images of its own
OWN_IMAGES_FROM = (1, 1, 0)


def check_lock(text: str, version: str) -> None:
    """Every image of the lock is one of this version, named with its digest."""
    images = re.findall(r"^\s+image: (\S+)$", text, re.MULTILINE)
    wanted = re.compile(
        rf"ghcr\.io/alertx1978/zevs-[a-z]+:{re.escape(version)}@sha256:[0-9a-f]{{64}}"
    )
    wrong = [image for image in images if not wanted.fullmatch(image)]
    if wrong or not images:
        raise SystemExit(
            f"{LOCK} does not match version {version}: publish the images again. {wrong}"
        )


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout


def blobs(commit: str, names: list[str]) -> list[bytes]:
    """The content of each file, read in one Git process."""
    ask = "".join(f"{commit}:{name}\n" for name in names).encode("utf-8")
    out = io.BytesIO(
        subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "--batch"],
            input=ask,
            check=True,
            capture_output=True,
        ).stdout
    )
    found = []
    for _ in names:
        size = int(out.readline().split()[2])
        found.append(out.read(size))
        out.read(1)  # the newline after each file
    return found


def build(commit: str = "HEAD") -> tuple[str, bytes]:
    """(file name, content) of the release of `commit`."""
    # the commit itself, also when an annotated tag names it
    commit = git("rev-parse", "--verify", f"{commit}^{{commit}}").decode("ascii").strip()
    version = git("show", f"{commit}:VERSION").decode("ascii").strip()
    stamp = time.gmtime(int(git("show", "-s", "--format=%ct", commit)))[:6]
    names = git("ls-tree", "-r", "-z", "--name-only", commit).decode("utf-8").split("\0")
    images = git("show", f"{commit}:IMAGES_VERSION").decode("ascii").strip()
    if LOCK in names:
        check_lock(git("show", f"{commit}:{LOCK}").decode("utf-8"), images)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        wanted = sorted(n for n in names if n)
        for name, data in zip(wanted, blobs(commit, wanted), strict=True):
            if name.endswith(CRLF):
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            info = zipfile.ZipInfo(name, date_time=stamp)
            info.create_system = 3  # Unix, so that the permissions below are honoured
            info.external_attr = (0o100755 if name.endswith(RUNNABLE) else 0o100644) << 16
            archive.writestr(info, data)
    return f"zevs-{version}.zip", buffer.getvalue()


def main() -> None:
    test = "--test" in sys.argv[1:]
    name, content = build(*[a for a in sys.argv[1:] if a != "--test"][:1])
    if git("status", "--porcelain").strip():
        print("Note: there are uncommitted changes; they are not in the release.")
    out = ROOT / "dist"
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        published = LOCK in archive.namelist()
        images = archive.read("IMAGES_VERSION").decode("ascii").strip()
    version = name.removeprefix("zevs-").removesuffix(".zip")
    if images != version and tuple(map(int, version.split("."))) >= OWN_IMAGES_FROM:
        raise SystemExit(
            f"IMAGES_VERSION is {images} and VERSION is {version}: from 1.1.0 on they have to be the same."
        )
    if not published and not test:
        raise SystemExit(
            f"the commit has no {LOCK}: publish the images and commit it, or make a test release with --test."
        )
    sources = out / f"zevs-sources-{version}.tar"
    if published and images != version:
        print(f"Images of {images}: their sources are those of the pre-release sources-{images}.")
    elif published and not sources.is_file():
        raise SystemExit(
            f"{sources} is missing: a release with fixed images offers their source packages. "
            "Run tools/publish_images.py --collect."
        )
    out.mkdir(exist_ok=True)
    (out / name).write_bytes(content)
    lines = f"{hashlib.sha256(content).hexdigest()}  {name}\n"
    (out / "SHA256SUMS").write_bytes(lines.encode("ascii"))
    print(f"{out / name}  {len(content)} bytes\n{lines}", end="")
    if not published:
        print("TEST RELEASE: no images.lock.yml, the installer uses the version tags.")


if __name__ == "__main__":
    main()
