"""
The source packages of the GPL and LGPL parts of the ready-made images, in one file that goes on the same GitHub
release as the images: dist/zevs-sources-<version>.tar.

Usage, from the repository root (the images of this version must be built):
    python tools/sources.py --list    say what would be collected and how big it is; nothing is saved
    python tools/sources.py           collect

What goes in, read out of the images themselves:
  Debian    the source package, at the exact version, of every package whose copyright file names the GPL or LGPL,
            and of everything such a package says is built into it (Built-Using, Static-Built-Using)
            (snapshot.debian.org, which keeps every version)
  Alpine    for every package under the GPL or LGPL: its build recipe and patches (the official mirror on github.com, at the
            commit the package was built from) and the upstream files the recipe names (distfiles.alpinelinux.org)
  Python    the source distribution of every package whose metadata names the GPL or LGPL (pypi.org)
  Bundled   the GCC source release for the GCC libraries that Python wheels carry along (gcc.gnu.org). A bundled
            library this script does not know stops the run
  Engine    NautilusTrader at the commit docker/nautilus/Dockerfile pins (github.com), and the dydx-proto crate
            compiled into it (static.crates.io, checksum from the engine's Cargo.lock)

Every file is checked against the checksum its publisher gives (the engine is named by its commit). A source that
cannot be had stops the run and is named: there is then no archive.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = "https://snapshot.debian.org"
# the official mirror of Alpine's build recipes (their own GitLab turns scripts away)
APORTS = "https://api.github.com/repos/alpinelinux/aports"
DISTFILES = "https://distfiles.alpinelinux.org/distfiles"
GCC = "https://gcc.gnu.org/pub/gcc/releases"
CRATES = "https://static.crates.io/crates"
# libraries inside wheels: these are parts of GCC (GPL or LGPL), these are under permissive licences
GCC_LIBRARIES = re.compile(r"^lib(gfortran|quadmath|gomp|gcc_s|stdc\+\+)\b")
PERMISSIVE_LIBRARIES = re.compile(r"^lib(scipy_)?openblas")
# The libraries in the wheels are stripped and do not say which GCC built them, so each is named here by the
# SHA-256 of the file: (GCC release whose source goes into the archive, where the file comes from). A new wheel
# brings a new hash and the run stops until it is added. The releases follow the build recipes of the wheels;
# no file here was compared byte for byte with the distributor's package.
KNOWN_LIBRARIES = {
    # numpy 2.3.5 (forecaster): scipy-openblas64 0.3.30.0.7, built in manylinux2014 (CentOS 7).
    # libgfortran.so.5 there is CentOS's gcc-libraries 8.3.1 (inferred): nearest upstream release 8.3.0.
    "c6090048eccc763522c12ef016f81da6b627cb3a044f55cf0479a839c41c0980": (
        "8.3.0",
        "libgfortran, forecaster",
    ),
    # CentOS 7's system libquadmath is built from GCC 4.8.5 (inferred that this file is that one)
    "6ed5137f412781ad7863439fb543613f620b43c32b63292a0029246162f5bbc6": (
        "4.8.5",
        "libquadmath, forecaster",
    ),
    # PyTorch 2.12.1 CPU: .ci/manywheel/build_cpu.sh copies /usr/lib64/libgomp.so.1 of AlmaLinux 8 (GCC 8.5.0)
    "78511033caddec6ccae8f4d62b94d56135f377c4cee33120e6d7df2ef499f69f": ("8.5.0", "libgomp, torch"),
    # numpy 2.5.4 (backtester): built in manylinux_2_28 (AlmaLinux 8, system GCC 8.5.0)
    "a6a368328d02a5d8a149746f13f6268f8cc9192df5c18777b25c3c9b5ef52160": (
        "8.5.0",
        "libgfortran, backtester",
    ),
    "6bc3069003caec1f075be3c51ae8355332f081fa9465910c4b5724e7fe7d8ad4": (
        "8.5.0",
        "libquadmath, backtester",
    ),
}
AGENT = {"User-Agent": "zevs-release-sources"}
COPYLEFT = re.compile(r"(?i)(?<![A-Z])[AL]?GPL|GNU (Lesser |Library |Affero )?General Public")

# prints what the image holds; runs inside it, without network
LIST_PACKAGES = r"""
if [ -f /lib/apk/db/installed ]; then
  echo "#apk $(cat /etc/alpine-release)"
  cat /lib/apk/db/installed
  exit 0
fi
echo "#dpkg"
dpkg-query -W -f '${source:Package}|${source:Version}|${binary:Package}|${Built-Using}|${Static-Built-Using}\n' | while IFS='|' read -r source version binary built static; do
  file="/usr/share/doc/${binary%%:*}/copyright"
  if [ -f "$file" ] && ! grep -Eqi '(^|[^A-Za-z])[AL]?GPL|GNU (Lesser |Library |Affero )?General Public' "$file"; then
    continue
  fi
  printf '%s\t%s\t%s, %s\n' "$source" "$version" "$built" "$static"
done
bundled() {
echo "#libs"
find / -xdev -type f \( -name '*.so' -o -name '*.so.*' \) \( -path '*-packages/*.libs/*' -o -path '*-packages/*' \( -name 'libgfortran*' -o -name 'libquadmath*' -o -name 'libgomp*' -o -name 'libgcc*' -o -name 'libstdc++*' \) \) | while read -r library; do
  printf '%s\t%s\t%s\n' "$library" "$(grep -ao 'GCC: ([^)]*) [0-9][0-9.]*' "$library" | sed 's/.* //' | sort -u -t . -k1,1n -k2,2n -k3,3n | tail -n 1)" "$(sha256sum "$library" | cut -c1-64)"
done
}
echo "#python"
command -v python3 >/dev/null 2>&1 && python3 -I -c '
import importlib.metadata as m
for d in m.distributions():
    h = d.metadata
    text = " ".join([h.get("License-Expression") or "", (h.get("License") or "")[:200]] + [c for c in h.get_all("Classifier") or [] if c.startswith("License")])
    print(h["Name"], d.version, text.replace("\n", " "), sep="\t")
'
bundled
exit 0
"""


class Missing(SystemExit):
    """A source that cannot be had."""


@dataclass(frozen=True)
class File:
    name: str  # the name inside the archive
    url: str
    algorithm: str = ""  # "" when the address itself names the content (a commit)
    digest: str = ""
    size: int | None = None


def fetch(url: str, *, head: bool = False) -> tuple[bytes, int | None]:
    request = urllib.request.Request(url, headers=AGENT, method="HEAD" if head else "GET")
    with urllib.request.urlopen(request, timeout=600) as reply:
        length = reply.headers.get("Content-Length")
        return b"" if head else reply.read(), int(length) if length else None


def docker_run(image: str, script: str, stdin: str = "") -> str:
    command = ["docker", "run", "--rm", "-i", "--pull", "never", "--network", "none"]
    command += ["--entrypoint", "sh", image, "-c", script]
    done = subprocess.run(command, input=stdin.encode("utf-8"), check=True, capture_output=True)
    return done.stdout.decode("utf-8", "replace")


# ------------------------------------------------------------------ what the images hold
def alpine_wanted(release: str, database: str) -> set[tuple[str, str, str, str]]:
    """(origin, version, commit, release) of the packages under the GPL or LGPL, from apk's database."""
    found = set()
    for block in database.split("\n\n"):
        fields = dict(line.split(":", 1) for line in block.splitlines() if ":" in line[:3])
        if "P" in fields and COPYLEFT.search(fields.get("L", "")):
            name = fields.get("o", fields["P"])
            found.add((name, fields["V"], fields.get("c", ""), release))
    return found


def read_listing(text: str) -> tuple[set, set, set]:
    """(Debian, Alpine, Python) packages whose source is wanted, from the output of LIST_PACKAGES."""
    debian: set[tuple[str, str]] = set()
    python: set[tuple[str, str]] = set()
    first, _, rest = text.partition("\n")
    if first.startswith("#apk "):
        release = ".".join(first.split()[1].split(".")[:2])
        return debian, alpine_wanted(release, rest), python
    if first != "#dpkg":
        raise SystemExit(f"an image gave no package list: {first[:80]!r}")
    system, _, packages = rest.partition("#python\n")
    for line in system.split("#libs\n")[0].splitlines():
        source, version, built = (line.split("\t") + [""])[:3]
        debian.add((source, version))
        debian.update(re.findall(r"([a-z0-9][a-z0-9+.-]*) \(= ([^)\s]+)\)", built))
    for line in packages.split("#libs\n")[0].splitlines():
        name, version, licence = (line.split("\t") + ["", ""])[:3]
        # the engine is taken from its own repository at the pinned commit
        if name != "nautilus-trader" and COPYLEFT.search(licence):
            python.add((name, version))
    return debian, set(), python


def bundled_libraries(text: str) -> tuple[set[str], list[str]]:
    """(GCC releases to fetch, libraries that cannot be placed) for the libraries inside wheels."""
    releases: set[str] = set()
    unknown = []
    for line in text.partition("#libs\n")[2].split("#python\n")[0].splitlines():
        path, compiler, digest = (line.split("\t") + ["", ""])[:3]
        name = path.rsplit("/", 1)[-1]
        if PERMISSIVE_LIBRARIES.match(name):
            continue
        if not GCC_LIBRARIES.match(name):
            unknown.append(f"{path}: a bundled library this script does not know")
        elif digest not in KNOWN_LIBRARIES:
            unknown.append(
                f"{path}: its SHA-256 {digest} is not in the table KNOWN_LIBRARIES "
                f"(compiler named in the file: {compiler or 'none'})"
            )
        else:
            releases.add(KNOWN_LIBRARIES[digest][0])
    return releases, unknown


# ------------------------------------------------------------------ where the sources are
def debian_files(source: str, version: str) -> list[File]:
    quoted = f"{urllib.parse.quote(source)}/{urllib.parse.quote(version)}"
    body, _ = fetch(f"{SNAPSHOT}/mr/package/{quoted}/srcfiles?fileinfo=1")
    answer = json.loads(body)
    files = {}
    for entry in answer["result"]:
        digest = entry["hash"]
        info = answer["fileinfo"][digest][0]
        files[info["name"]] = File(
            f"debian/{source}_{version.replace(':', '%3a')}/{info['name']}",
            f"{SNAPSHOT}/file/{digest}",
            "sha1",
            digest,
            info["size"],
        )
    if not any(name.endswith(".dsc") for name in files):
        raise ValueError("no source package description")
    return sorted(files.values(), key=lambda f: f.name)


def recipe_sources(image: str, recipe: str) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """(remote sources as (file name, address), sha512 by file name) of an APKBUILD, read by the image's shell."""
    script = 'cd /tmp && cat > recipe && . ./recipe && printf "%s\\n" $source && echo "#sums" && echo "$sha512sums"'
    out = docker_run(image, script, recipe)
    listed, _, sums = out.partition("#sums\n")
    remote = []
    for entry in listed.split():
        name, separator, url = entry.partition("::")
        if not separator:
            name, url = entry.rsplit("/", 1)[-1], entry
        if "://" in url:
            remote.append((name, url))
    checks = {}
    for line in sums.split("\n"):
        if len(parts := line.split()) == 2:
            checks[parts[1]] = parts[0]
    return remote, checks


def blob_sha1(data: bytes) -> str:
    """The name Git gives to this content."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def alpine_files(image: str, origin: str, version: str, commit: str, release: str) -> list[File]:
    """The recipe's folder at that commit (from the official mirror of aports) and the files it downloads."""
    if not commit:
        raise ValueError("the package names no commit")
    for repository in ("main", "community"):
        try:
            body, _ = fetch(f"{APORTS}/contents/{repository}/{origin}?ref={commit}")
            break
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
    else:
        raise ValueError("no build recipe at that commit")
    folder = f"alpine/{origin}-{version}"
    files = [
        File(f"{folder}/aports/{e['name']}", e["download_url"], "git", e["sha"], e["size"])
        for e in json.loads(body)
        if e["type"] == "file"
    ]
    recipes = [f for f in files if f.name.endswith("/APKBUILD")]
    if not recipes:
        raise ValueError("no build recipe at that commit")
    recipe, _ = fetch(recipes[0].url)
    remote, checks = recipe_sources(image, recipe.decode("utf-8"))
    for name, _ in remote:
        url = f"{DISTFILES}/v{release}/{urllib.parse.quote(name)}"
        _, size = fetch(url, head=True)
        if name not in checks:
            raise ValueError(f"the recipe gives no checksum for {name}")
        files.append(File(f"{folder}/{name}", url, "sha512", checks[name], size))
    return files


def python_files(name: str, version: str) -> list[File]:
    body, _ = fetch(f"https://pypi.org/pypi/{name}/{version}/json")
    for entry in json.loads(body)["urls"]:
        if entry["packagetype"] == "sdist":
            digest = entry["digests"]["sha256"]
            return [
                File(
                    f"python/{entry['filename']}",
                    entry["url"],
                    "sha256",
                    digest,
                    entry["size"],
                )
            ]
    raise ValueError("no source distribution")


def engine_file() -> File:
    dockerfile = (ROOT / "docker" / "nautilus" / "Dockerfile").read_text(encoding="utf-8")
    commit = re.search(r"(?m)^ARG NAUTILUS_COMMIT=([0-9a-f]{40})$", dockerfile).group(1)
    return File(
        f"engine/nautilus_trader-{commit}.tar.gz",
        f"https://github.com/nautechsystems/nautilus_trader/archive/{commit}.tar.gz",
    )


def gcc_files(release: str) -> list[File]:
    """The GCC source release, checked against the checksum file the GCC project publishes beside it."""
    sums, _ = fetch(f"{GCC}/gcc-{release}/sha512.sum")
    for ending in ("xz", "bz2"):  # releases before GCC 7 have no .tar.xz
        name = f"gcc-{release}.tar.{ending}"
        found = re.search(rf"(?m)^([0-9a-f]{{128}})\s+\*?{re.escape(name)}$", sums.decode("utf-8"))
        if found:
            break
    else:
        raise ValueError(f"no checksum published for gcc-{release}")
    _, size = fetch(f"{GCC}/gcc-{release}/{name}", head=True)
    return [File(f"gcc/{name}", f"{GCC}/gcc-{release}/{name}", "sha512", found.group(1), size)]


def crate_files(name: str, version: str) -> list[File]:
    """A crate compiled into the engine, checked against the engine's own Cargo.lock."""
    commit = re.search(r"-([0-9a-f]{40})\.tar\.gz$", engine_file().name).group(1)
    lock, _ = fetch(
        f"https://raw.githubusercontent.com/nautechsystems/nautilus_trader/{commit}/Cargo.lock"
    )
    found = re.search(
        rf'name = "{re.escape(name)}"\nversion = "{re.escape(version)}"\n(?:(?!\n).*\n)*?checksum = "([0-9a-f]{{64}})"',
        lock.decode("utf-8"),
    )
    if not found:
        raise ValueError("not in the engine's Cargo.lock")
    url = f"{CRATES}/{name}/{name}-{version}.crate"
    _, size = fetch(url, head=True)
    return [File(f"engine/{name}-{version}.crate", url, "sha256", found.group(1), size)]


def plan(images: list[str]) -> list[File]:
    """Every file of the archive. Stops at the end, naming every source that cannot be had."""
    debian: set = set()
    alpine: dict = {}
    python: set = set()
    releases: set = set()
    unknown: list = []
    for image in images:
        listing = docker_run(image, LIST_PACKAGES)
        system, apk, packages = read_listing(listing)
        libraries, strange = bundled_libraries(listing)
        releases |= libraries
        unknown += [f"{image}: {what}" for what in strange]
        debian |= system
        python |= packages
        alpine.update(dict.fromkeys(apk, image))
    files = [engine_file()]
    missing = list(unknown)

    def add(what: str, find, *args) -> None:
        print(f"Looking up {what} ...", flush=True)
        try:
            files.extend(find(*args))
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
            missing.append(f"{what}: {error}")

    for source, version in sorted(debian):
        add(f"Debian {source} {version}", debian_files, source, version)
    for package, image in sorted(alpine.items()):
        add(f"Alpine {package[0]} {package[1]}", alpine_files, image, *package)
    for name, version in sorted(python):
        add(f"Python {name} {version}", python_files, name, version)
    for release in sorted(releases):
        add(f"GCC {release}", gcc_files, release)
    add("crate dydx-proto 0.4.0", crate_files, "dydx-proto", "0.4.0")
    if missing:
        raise Missing("No source for:\n  " + "\n  ".join(missing))
    return files


def collect(files: list[File], target: Path) -> None:
    """Downloads every file, checks it and writes the archive; nothing is left behind when one fails."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    manifest = []
    try:
        with tarfile.open(partial, "w") as archive:
            for number, file in enumerate(files, 1):
                print(f"[{number}/{len(files)}] {file.name}", flush=True)
                try:
                    data, _ = fetch(file.url)
                    if file.algorithm:
                        found = (
                            blob_sha1(data)
                            if file.algorithm == "git"
                            else hashlib.new(file.algorithm, data).hexdigest()
                        )
                        if found != file.digest:
                            raise ValueError("the checksum is wrong")
                except (OSError, ValueError, KeyError) as error:
                    raise Missing(f"No source for:\n  {file.name} ({file.url}): {error}") from None
                member = tarfile.TarInfo(file.name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
                manifest.append(f"{hashlib.sha256(data).hexdigest()}  {file.name}  {file.url}")
            text = ("\n".join(manifest) + "\n").encode("utf-8")
            member = tarfile.TarInfo("MANIFEST.txt")
            member.size = len(text)
            archive.addfile(member, io.BytesIO(text))
        partial.replace(target)
        write_sums(target)
    finally:
        partial.unlink(missing_ok=True)


def write_sums(archive: Path) -> Path:
    """<archive>.sha256, attached to the pre-release beside the archive."""
    with archive.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    path = archive.with_name(archive.name + ".sha256")
    path.write_bytes(f"{digest}  {archive.name}\n".encode("ascii"))
    return path


def complete(files: list[File], target: Path) -> bool:
    """Whether `target` is a whole archive of exactly these files: its MANIFEST.txt matches the plan."""
    try:
        with tarfile.open(target) as archive:
            names = set(archive.getnames())
            text = archive.extractfile("MANIFEST.txt").read().decode("utf-8")
    except (OSError, tarfile.TarError, KeyError, ValueError):
        return False
    listed = [tuple(line.split("  ")[1:]) for line in text.splitlines()]
    wanted = [(file.name, file.url) for file in files]
    return sorted(listed) == sorted(wanted) and all(file.name in names for file in files)


def archive_path(version: str) -> Path:
    return ROOT / "dist" / f"zevs-sources-{version}.tar"


def describe(files: list[File], with_sizes: bool = True) -> str:
    total = sum(f.size or 0 for f in files)
    unknown = [f.name for f in files if f.size is None]
    text = f"{len(files)} files, {total / 1e6:.0f} MB"
    if unknown and with_sizes:
        text += f" without {len(unknown)} whose size the server does not say beforehand"
    return text


def images_of(version: str) -> list[str]:
    """The images docker-compose.yml names."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    names = sorted(set(re.findall(r"ghcr\.io/alertx1978/(zevs-[a-z]+):", compose)))
    return [f"ghcr.io/alertx1978/{name}:{version}" for name in names]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--list", action="store_true", help="say what would be collected")
    parser.add_argument(
        "--images", nargs="+", help="other image names than those of IMAGES_VERSION"
    )
    args = parser.parse_args()
    version = (ROOT / "IMAGES_VERSION").read_text(encoding="ascii").strip()
    files = plan(args.images or images_of(version))
    if args.list:
        for file in files:
            print(f"{(file.size or 0) / 1e6:8.1f} MB  {file.name}")
        print(describe(files))
        return
    collect(files, archive_path(version))
    print(f"Wrote {archive_path(version)}  {archive_path(version).stat().st_size / 1e6:.0f} MB")


if __name__ == "__main__":
    sys.exit(main())
