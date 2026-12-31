"""
Builds dist/Zevs-Setup-<version>.exe, the setup file for Windows, with Inno Setup from the release file
dist/zevs-<version>.zip, and adds its line to dist/SHA256SUMS. Run it on Windows after tools/release.py:

    python tools/build_setup_inno.py --iscc <ISCC.exe> [--test] [version]   (default: the version of VERSION)

The setup file downloads a newer release only with a right .issig signature. A release build takes the two public
keys from platform/setup-inno/setup_public.issigpub and setup_public_spare.issigpub and refuses to build without
them. A test build may be given other (throwaway) keys instead: --setup-key <file> --setup-key <file>.
Every file a release build takes from platform/setup-inno (keys, script, texts, pictures, wrapper scripts) must be
the same file as in the ZIP, else the build stops and names it.

The compiler is also taken from the variable ZEVS_ISCC. A test build (--test) makes
Zevs-Setup-<version>-TEST.exe, which says so in its file details and its window and gets no line in SHA256SUMS. A
ZIP without images.lock.yml is a test release (tools/release.py --test) and is refused without --test here too.

Nothing is downloaded and nothing is run except the compiler. Every file that goes in is checked again after
compiling: the compiler's own list must name exactly these files. The finished file must be a 64-bit program. The
ZIP and the setup file are then scanned, report only (tools/scan.py). When something is reported, or the scanner
removed or locked a file, the build stops and SHA256SUMS gets no line for the setup file.

The staged files get a fixed time, so that the same sources, ZIP and compiler should give the same bytes.

SPDX-License-Identifier: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path

import scan

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "platform" / "setup-inno"
ICON = SOURCES / "zevs.ico"
# the public keys of the .issig signatures, main and spare: in the repository once the owner has made them
KEY_NAMES = ("setup_public.issigpub", "setup_public_spare.issigpub")
KEY_FILES = tuple(SOURCES / name for name in KEY_NAMES)
# our own files next to those of the release: name in the folder -> source
OWN = {
    name: SOURCES / name
    for name in (
        "zevs-setup-run.cmd",
        "zevs-setup-start.cmd",
        "zevs-setup-first.ps1",
        "zevs-setup-remove.ps1",
    )
}
OWN["zevs-setup.ico"] = ICON
# The name VERSION is unpacked under. Inno finds a file to unpack by its name alone, without the folder, and the
# release has a second file named VERSION further down.
VERSION_NAME = "zevs-setup.version"
# install.ps1 begins each of its "restart Windows" texts so; the setup recognises them by it
RESTART_ADVICE = "Restart the computer, then double-click"
# characters an Inno Setup script or the compiler would read as something else
UNSAFE = set('<>:"|?*\\{};')
X64 = 0x8664
# the time of every staged file (2026-01-01 00:00 UTC)
FIXED_TIME = 1767225600


def check_name(name: str) -> str:
    """A name of the ZIP as a path below the folder. Nothing may leave the folder."""
    for part in name.split("/"):
        if part in ("", ".", "..") or part.endswith((".", " ")) or UNSAFE & set(part):
            raise SystemExit(f"the ZIP holds a name that is not allowed: {name}")
    if name.lower() == ".env":
        raise SystemExit("the ZIP holds a .env file, which it must never do")
    return name.replace("/", "\\")


def read_release(data: bytes, test: bool = False) -> tuple[str, dict[str, bytes]]:
    """(version, name with backslashes -> content) of a release ZIP."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {
            check_name(info.filename): archive.read(info)
            for info in archive.infolist()
            if not info.is_dir()
        }
    version = files.get("VERSION", b"").decode("ascii").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit("the ZIP holds no usable VERSION")
    if RESTART_ADVICE not in files.get("install.ps1", b"").decode("utf-8"):
        raise SystemExit("install.ps1 no longer asks for a restart in the words the setup knows")
    if "images.lock.yml" not in files and not test:
        raise SystemExit(
            "the ZIP has no images.lock.yml: it is a test release; to build its setup file use --test"
        )
    return version, files


def ordered(names: list[str]) -> list[str]:
    """
    The files of the setup first, the start script before all: when copying is broken off, the icon must already
    know the marker. Then install.ps1 and start.ps1, which refuse on the marker too and which "Start Zevs.cmd" of
    an earlier version runs. VERSION last: until everything is in place the folder is not said to be of this version.
    """
    return sorted(
        names,
        key=lambda name: (
            name == "VERSION",
            name != "zevs-setup-start.cmd",
            name not in OWN,
            name not in ("install.ps1", "start.ps1"),
            name.lower(),
        ),
    )


def files_section(names: list[str]) -> str:
    """
    [Files] and [Dirs]. VERSION is not copied by Inno: the script writes it when every other file is in place.
    [Dirs] lists the folders of the release, outer ones first, so that an uninstall removes them when they are
    empty, also those that were there before an update.
    """
    if any(name.rpartition("\\")[2].lower() == VERSION_NAME for name in names):
        raise SystemExit(
            f"the ZIP holds a file named {VERSION_NAME}, which the setup needs for itself"
        )
    lines = ["[Files]"]
    for name in ordered(names):
        source = f'Source: "{{#Staging}}\\{name}"'
        if name == "VERSION":
            lines.append(f'{source}; DestName: "{VERSION_NAME}"; Flags: dontcopy')
            continue
        folder = name.rpartition("\\")[0]
        target = "{app}" + (f"\\{folder}" if folder else "")
        line = f'{source}; DestDir: "{target}"; Flags: ignoreversion overwritereadonly'
        # the files of the release give way to a downloaded newer one; the scripts of setup always go in
        lines.append(line if name in OWN else f"{line}; Check: UseOwn")
    lines.append(
        'Source: "{tmp}\\newest\\*"; DestDir: "{app}"; Excludes: "\\VERSION,\\.env"; '
        "Flags: external recursesubdirs createallsubdirs ignoreversion overwritereadonly "
        "skipifsourcedoesntexist; Check: UseNewest"
    )
    folders = set()
    for name in names:
        parts = name.split("\\")[:-1]
        folders.update("\\".join(parts[: at + 1]) for at in range(len(parts)))
    lines.append("\n[Dirs]")
    lines += [
        f'Name: "{{app}}\\{folder}"; Flags: uninsalwaysuninstall' for folder in sorted(folders)
    ]
    return "\n".join(lines) + "\n"


def file_list(sums: dict[str, str]) -> str:
    """Pascal: AddReleaseFiles(List) and AddOwnFiles(List), the files of the release and those of setup."""
    release = {name: value for name, value in sums.items() if name not in OWN}
    own = {name: value for name, value in sums.items() if name in OWN}
    return procedure("AddReleaseFiles", release) + procedure("AddOwnFiles", own)


def procedure(called: str, sums: dict[str, str], chunk: int = 200) -> str:
    """A procedure that adds for every file its SHA-256 and its name. In parts: one holds only so much."""
    names = ordered(list(sums))
    parts = [names[at : at + chunk] for at in range(0, len(names), chunk)]
    text = []
    for number, part in enumerate(parts):
        text.append(f"procedure {called}{number}(List: TStringList);\nbegin")
        text += ["  List.Add('" + sums[name] + name.replace("'", "''") + "');" for name in part]
        text.append("end;\n")
    text.append(f"procedure {called}(List: TStringList);\nbegin")
    text += [f"  {called}{number}(List);" for number in range(len(parts))]
    text.append("end;")
    return "\n".join(text) + "\n"


def small_image(icon: bytes, size: int = 64) -> bytes:
    """The PNG of this size out of the icon file, for the corner of the wizard."""
    for number in range(struct.unpack_from("<H", icon, 4)[0]):
        width, _, _, _, _, _, length, at = struct.unpack_from("<BBBBHHII", icon, 6 + 16 * number)
        if width == size and icon[at : at + 4] == b"\x89PNG":
            return icon[at : at + length]
    raise SystemExit(f"the icon holds no {size} pixel picture")


def machine(data: bytes) -> int:
    """The processor a Windows program is built for, from its PE header: 0x8664 is 64-bit x86."""
    if data[:2] == b"MZ":
        at = struct.unpack_from("<I", data, 0x3C)[0]
        if data[at : at + 4] == b"PE\0\0":
            return struct.unpack_from("<H", data, at + 4)[0]
    raise SystemExit("the compiled file is not a Windows program")


def check_keys(keys: tuple[Path, ...]) -> None:
    """Two different public keys as ISSigTool writes them. A private key is never built in."""
    if len(keys) != 2:
        raise SystemExit("two setup keys are needed: main and spare")
    found = []
    for path in keys:
        if not path.is_file():
            raise SystemExit(f"the public setup key is missing: {path}")
        lines = path.read_text(encoding="ascii").split()
        if lines[:2] != ["format", "issig-public-key"]:
            raise SystemExit(f"{path.name} is not a public key of ISSigTool")
        found.append(lines)
    if found[0] == found[1]:
        raise SystemExit("main and spare are the same key")


def check_sources(files: dict[str, bytes], keys: tuple[Path, ...]) -> None:
    """
    A release takes these files from the folder on this computer, not from the ZIP: each must be the file of the
    ZIP. A wrong key there would give a setup file that refuses every later release.
    """
    sources = dict(zip(KEY_NAMES, keys, strict=True))
    sources |= {name: SOURCES / name for name in ("zevs.iss", "before.txt", "wizard.png")}
    sources |= {source.name: source for source in OWN.values()}
    for name, source in sources.items():
        here = source.read_bytes()
        there = files.get(f"platform\\setup-inno\\{name}")
        if there is not None and name.endswith((".cmd", ".ps1")):
            here, there = crlf(here), crlf(there)
        if here != there:
            raise SystemExit(
                f"platform/setup-inno/{name} is not the file of the ZIP: "
                "build from a clean folder of the release commit"
            )


def crlf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def digests(folder: Path) -> dict[str, str]:
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in folder.rglob("*")
        if path.is_file()
    }


def compiled_names(log: str, staging: Path) -> list[str]:
    """The files the compiler says it put in, as names below the staging folder."""
    prefix = str(staging).lower() + "\\"
    found = []
    for line in log.splitlines():
        match = re.match(r"\s*Compressing: (.+?)(?:\s{2,}\(.*\))?\s*$", line)
        path = match.group(1).removeprefix("\\\\?\\") if match else ""
        if path.lower().startswith(prefix):
            found.append(path[len(prefix) :])
    return found


def stage(work: Path, files: dict[str, bytes], keys: tuple[Path, ...]) -> tuple[Path, Path]:
    """The folder with everything that goes in, and the folder with the generated parts."""
    staging, parts = work / "files", work / "parts"
    parts.mkdir(parents=True)
    content = dict(files)
    for name, source in OWN.items():
        if name in content:
            raise SystemExit(f"the ZIP already holds a file named {name}")
        content[name] = source.read_bytes()
        if name.endswith((".cmd", ".ps1")) and name in OWN:
            content[name] = crlf(content[name])
    for name, data in content.items():
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (parts / "files.iss").write_text(files_section(list(content)), encoding="utf-8-sig")
    (parts / "filelist.iss").write_text(file_list(digests(staging)), encoding="utf-8-sig")
    for name in ("before.txt", "zevs.iss", "zevs.ico", "wizard.png"):
        shutil.copy(SOURCES / name, parts / name)
    (parts / "zevs-small.png").write_bytes(small_image(ICON.read_bytes()))
    for name, key in zip(KEY_NAMES, keys, strict=True):
        shutil.copy(key, parts / name)
    for path in work.rglob("*"):
        if path.is_file():
            os.utime(path, (FIXED_TIME, FIXED_TIME))
    return staging, parts


def compile_setup(
    iscc: Path,
    version: str,
    files: dict[str, bytes],
    name: str,
    test: bool,
    keys: tuple[Path, ...],
    out: Path,
) -> None:
    """Compiles one setup file into `out` and checks what went into it."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        work = Path(folder).resolve()
        staging, parts = stage(work, files, keys)
        before = digests(staging)
        command = [
            str(iscc),
            f"/DVersion={version}",
            f"/DStaging={staging}",
            f"/DParts={parts}",
            f"/O{work / 'out'}",
            f"/F{name}",
            *(["/DTest"] if test else []),
            str(parts / "zevs.iss"),
        ]
        done = subprocess.run(command, capture_output=True, text=True, errors="replace")
        if done.returncode != 0:
            raise SystemExit(f"ISCC failed:\n{done.stdout[-3000:]}{done.stderr[-3000:]}")
        for line in done.stdout.splitlines():
            if re.search(r"\b(Warning|Hint):", line):
                print(line)
        put_in = compiled_names(done.stdout, staging)
        missing = sorted(set(before) - set(put_in))
        extra = sorted(set(put_in) - set(before))
        if missing or extra or digests(staging) != before:
            raise SystemExit(
                f"the compiler's list differs: missing {missing[:5]}, extra {extra[:5]}"
            )
        release = {path: hashlib.sha256(content).hexdigest() for path, content in files.items()}
        if any(before[path] != digest for path, digest in release.items()):
            raise SystemExit("a file that was compiled in is not the file of the ZIP")
        try:
            data = (work / "out" / f"{name}.exe").read_bytes()
            if machine(data) != X64:
                raise SystemExit(
                    f"the setup file is not a 64-bit program (PE machine 0x{machine(data):04x})"
                )
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
        except OSError as error:
            raise SystemExit(f"{scan.REMOVED.format(name=out.name)}\n{error}") from None


def sums_with(text: str, name: str, digest: str) -> str:
    """SHA256SUMS with the line of `name` added or replaced; the other lines stay."""
    lines = [line for line in text.splitlines() if line.split("  ", 1)[-1] != name and line]
    return "".join(f"{line}\n" for line in [*lines, f"{digest}  {name}"])


def build(
    dist: Path, version: str, iscc: Path, test: bool = False, keys: tuple[Path, ...] = ()
) -> Path:
    if keys and not test:
        raise SystemExit(
            "a release takes only the setup keys of the repository: --setup-key is for --test"
        )
    keys = tuple(path.resolve() for path in keys or KEY_FILES)
    check_keys(keys)
    if not iscc.is_file():
        raise SystemExit(f"the Inno Setup compiler was not found: {iscc}")
    archive = dist / f"zevs-{version}.zip"
    sums = dist / "SHA256SUMS"
    for path in (archive, sums):
        if not path.is_file():
            raise SystemExit(f"{path} is missing: run tools/release.py first")
    data = archive.read_bytes()
    listed = sums.read_text(encoding="ascii")
    if f"{hashlib.sha256(data).hexdigest()}  {archive.name}" not in listed.splitlines():
        raise SystemExit(f"{archive.name} does not match its line in SHA256SUMS")
    found, files = read_release(data, test)
    if found != version:
        raise SystemExit(f"the ZIP holds version {found}, not {version}")
    if not test:
        check_sources(files, keys)
    # a test file has not the name of a release and no line in SHA256SUMS: it can never pass for one
    base = f"Zevs-Setup-{version}{'-TEST' if test else ''}"
    out = dist.resolve() / f"{base}.exe"
    # no line for the setup file until the scan has passed; an earlier build and its line go before compiling,
    # so that a build that stops leaves nothing that looks finished
    if not test:
        others = [line for line in listed.splitlines() if line.split("  ", 1)[-1] != out.name]
        sums.write_bytes("".join(f"{line}\n" for line in others).encode("ascii"))
    out.unlink(missing_ok=True)
    compile_setup(iscc.resolve(), version, files, base, test, keys, out)
    print(
        f"{len(files)} files of {archive.name} and {len(OWN)} of the setup, listed by the compiler"
    )
    if not scan.check([archive, out]) and not test:
        print("NOT SCANNED: do not sign or publish these files.")
    own = scan.digest(out)
    if not test:
        sums.write_bytes(sums_with(listed, out.name, own).encode("ascii"))
    print(f"{out}  {out.stat().st_size} bytes\n{own}  {out.name}")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Builds the setup file for Windows.")
    parser.add_argument("version", nargs="?", help="default: the version of the file VERSION")
    parser.add_argument(
        "--iscc", default=os.environ.get("ZEVS_ISCC"), help="ISCC.exe of Inno Setup"
    )
    parser.add_argument("--test", action="store_true", help="a test file, never a release")
    parser.add_argument(
        "--setup-key",
        type=Path,
        action="append",
        default=[],
        help="public key, twice; with --test only",
    )
    arguments = parser.parse_args()
    if not arguments.iscc:
        raise SystemExit("name the compiler: --iscc <ISCC.exe> or the variable ZEVS_ISCC")
    version = arguments.version or (ROOT / "VERSION").read_text("ascii").strip()
    build(ROOT / "dist", version, Path(arguments.iscc), arguments.test, tuple(arguments.setup_key))


if __name__ == "__main__":
    main()
