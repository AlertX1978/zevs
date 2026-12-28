"""
Builds dist/Zevs-Setup-<version>.exe, the setup file for Windows, from the release file dist/zevs-<version>.zip
and adds its line to dist/SHA256SUMS. Run it on Windows after tools/release.py:

    python tools/build_setup.py [--test [--test-keys]] [version]   (default: the version of the file VERSION)

The release keys of platform/premium/zevs_premium/keys.py are built in; without one nothing is built. A test
build (--test) makes Zevs-Setup-<version>-TEST.exe, which says in its window that it is a test file and gets no
line in SHA256SUMS. Only it may take the public test keys of tests/contract/update-v1.json, with --test-keys; a
keys.py that holds one of them stops every build.

A ZIP without images.lock.yml is a test release (tools/release.py --test) and is refused without --test here too.

It needs nothing but Python and the C# compiler that is part of Windows. The ZIP is embedded as it is; its
SHA-256 is compiled in and checked before anything is unpacked.

csc of .NET Framework puts the time and a random number into every file it makes; both are replaced here by
values taken from the content, so that the same sources, ZIP and compiler give the same bytes.

The finished ZIP and setup file are then scanned, report only (tools/scan.py). When something is reported, or
the scanner removed or locked a file, the build stops and SHA256SUMS gets no line for the setup file.

SPDX-License-Identifier: AGPL-3.0-only
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

import scan

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "platform" / "setup-windows"
CSC = (
    Path(os.environ.get("WINDIR", "")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
)
CODE = ("Payload.cs", "Flow.cs", "SetupForm.cs", "Program.cs")
CODE += ("Ed25519.cs", "Newest.cs", "NewestForm.cs")
# the one place that has the release keys
KEYS_FILE = ROOT / "platform" / "premium" / "zevs_premium" / "keys.py"
# name in the exe -> file
RESOURCES = ("zevs.ico", "zevs-setup-uninstall.ps1", "zevs-setup-start.cmd")
LIBRARIES = ("System.dll", "System.Drawing.dll", "System.Windows.Forms.dll")
LIBRARIES += ("System.IO.Compression.dll", "System.Numerics.dll", "System.Web.Extensions.dll")
# install.ps1 begins each of its "restart Windows" texts so; setup recognises them by it
RESTART_ADVICE = "Restart the computer, then double-click"

INFO = """\
using System.Reflection;

[assembly: AssemblyTitle("Zevs Setup")]
[assembly: AssemblyDescription("Setup of Zevs Strategy Lab and Trader, free version (AGPL-3.0-only)")]
[assembly: AssemblyProduct("Zevs Strategy Lab and Trader")]
[assembly: AssemblyCompany("Zevs (zevs.app)")]
[assembly: AssemblyCopyright("Copyright (C) 2026 Zevs (zevs.app). AGPL-3.0-only")]
[assembly: AssemblyVersion("{version}.0")]
[assembly: AssemblyFileVersion("{version}.0")]
[assembly: AssemblyInformationalVersion("{version}")]

namespace ZevsSetup
{{
    public static class BuildInfo
    {{
        public const string Version = "{version}";
        public const string Sha256 = "{sha256}";
        public const string ReleaseKeys = "{keys}";
        // not constants: the compiler would call one of the two words unreachable
        public static readonly bool TestFile = {test_file};
        public static readonly string Title = "{title}";
    }}
}}
"""


def is_contract_key(key: str) -> bool:
    """Every key of the contract, by its 32 bytes: base64 spells the same key in several ways."""
    contract = json.loads((ROOT / "tests" / "contract" / "update-v1.json").read_bytes())
    public = {base64.b64decode(k["public_base64"]) for k in contract["keys"].values()}
    return base64.b64decode(key) in public


def release_keys(path: Path = KEYS_FILE) -> tuple[str, ...]:
    """The public release keys of keys.py. Without one no setup file could ever believe zevs.app."""
    found: dict[str, object] = {}
    exec(compile(path.read_text(encoding="utf-8"), path.name, "exec"), found)
    keys = tuple(
        key
        for key in (found["RELEASE_PUBLIC_KEY"], found["RELEASE_PUBLIC_KEY_SPARE"])
        if isinstance(key, str) and key
    )
    if not keys:
        raise SystemExit(f"{path.name} has no release key: fill it in before building a setup file")
    for key in keys:
        if not re.fullmatch(r"[A-Za-z0-9+/]{43}=", key):
            raise SystemExit(f"{path.name} holds a release key that is not 32 bytes in base64")
        if is_contract_key(key):
            raise SystemExit(
                f"{path.name} holds a test key of the contract: its private half is public"
            )
    return keys


def contract_keys() -> tuple[str, ...]:
    """The public keys of the contract. Their private halves are public too: for test files only."""
    contract = json.loads((ROOT / "tests" / "contract" / "update-v1.json").read_bytes())
    return tuple(contract["keys"][name]["public_base64"] for name in ("release", "release_spare"))


def check_payload(data: bytes, version: str, test: bool = False) -> None:
    """The ZIP is the release of this version and its installer speaks the words setup listens for."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        found = archive.read("VERSION").decode("ascii").strip()
        script = archive.read("install.ps1").decode("utf-8")
        fixed = "images.lock.yml" in archive.namelist()
    if not fixed and not test:
        raise SystemExit(
            "the ZIP has no images.lock.yml: it is a test release; to build its setup file use --test"
        )
    if found != version:
        raise SystemExit(f"the ZIP holds version {found}, not {version}")
    if RESTART_ADVICE not in script:
        raise SystemExit(
            "install.ps1 in the ZIP no longer asks for a restart in the words setup knows"
        )


def metadata_start(data: bytes) -> int:
    """
    Where the .NET metadata begins, as the headers of the program say. Its first four letters are not searched
    for: the embedded ZIP may hold them too.
    """
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    count, optional_size = (struct.unpack_from("<H", data, pe + at)[0] for at in (6, 20))
    optional = pe + 24
    directories = optional + (112 if struct.unpack_from("<H", data, optional)[0] == 0x20B else 96)
    sections = [
        struct.unpack_from("<IIII", data, optional + optional_size + 40 * number + 8)
        for number in range(count)
    ]

    def offset(address: int) -> int:
        for virtual_size, virtual, raw_size, raw in sections:
            if virtual <= address < virtual + max(virtual_size, raw_size):
                return raw + address - virtual
        raise SystemExit("the compiled file is not laid out as expected")

    # directory 14 is the .NET header; the metadata's address is 8 bytes into it
    header = offset(struct.unpack_from("<I", data, directories + 14 * 8)[0])
    start = offset(struct.unpack_from("<I", data, header + 8)[0])
    if data[start : start + 4] != b"BSJB":
        raise SystemExit("the compiled file is not laid out as expected")
    return start


def normalise(path: Path) -> None:
    """Replaces the compile time, the checksum and the module number by values from the content."""
    data = bytearray(path.read_bytes())
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    stamp, checksum = pe + 8, pe + 24 + 64
    data[stamp : stamp + 4] = bytes(4)
    data[checksum : checksum + 4] = bytes(4)
    # the module number (MVID) is the only entry of the #GUID heap of the .NET metadata
    metadata = metadata_start(data)
    length = struct.unpack_from("<I", data, metadata + 12)[0]
    at = metadata + 16 + length + 2
    streams = struct.unpack_from("<H", data, at)[0]
    at += 2
    guids = None
    for _ in range(streams):
        offset, size = struct.unpack_from("<II", data, at)
        end = data.index(b"\0", at + 8)
        name = bytes(data[at + 8 : end])
        at += 8 + (len(name) // 4 + 1) * 4
        if name == b"#GUID":
            guids = (metadata + offset, size)
    if guids is None or guids[1] != 16:
        raise SystemExit("the compiled file is not laid out as expected")
    mvid = bytes(data[guids[0] : guids[0] + 16])
    # csc also names a helper class after a random number
    names = set(re.findall(rb"<PrivateImplementationDetails>\{([0-9A-Fa-f-]{36})\}", bytes(data)))
    for number, found in enumerate(sorted(names, key=data.index)):
        data = data.replace(found, f"00000000-0000-0000-0000-{number:012d}".encode("ascii"))
    data[guids[0] : guids[0] + 16] = bytes(16)
    new = uuid.UUID(bytes=hashlib.sha256(data).digest()[:16], version=4).bytes_le
    if len(mvid) != 16:
        raise SystemExit("the compiled file is not laid out as expected")
    data[guids[0] : guids[0] + 16] = new
    path.write_bytes(data)


def compile_setup(
    payload: bytes,
    sha256: str,
    version: str,
    out: Path,
    extra: tuple[Path, ...] = (),
    target: str = "winexe",
    main_class: str = "ZevsSetup.Program",
    sources: Path = SOURCES,
    keys: tuple[str, ...] | None = None,
    test_file: bool = False,
    contract_allowed: bool = False,
) -> Path:
    """Compiles one setup file. The tests use `extra` and `main_class` to add their own front end."""
    if not CSC.is_file():
        raise SystemExit("the C# compiler of Windows was not found (.NET Framework 4)")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit(f"not a version number: {version}")
    keys = release_keys() if keys is None else keys
    if not (test_file or contract_allowed) and any(is_contract_key(k) for k in keys):
        raise SystemExit("the test keys of the contract are never built into a release")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        work = Path(folder)
        (work / "payload.zip").write_bytes(payload)
        (work / "BuildInfo.cs").write_text(
            INFO.format(
                version=version,
                sha256=sha256,
                keys=";".join(keys),
                test_file=str(test_file).lower(),
                title="Zevs Setup (test file, not a release)" if test_file else "Zevs Setup",
            ),
            encoding="utf-8",
        )
        for name in (*CODE, *RESOURCES, "app.manifest"):
            shutil.copy(sources / name, work / name)
        for path in extra:
            shutil.copy(path, work / path.name)
        command = [
            str(CSC),
            "/nologo",
            "/noconfig",
            f"/target:{target}",
            "/platform:anycpu",
            "/optimize+",
            "/debug-",
            "/warn:4",
            "/warnaserror+",
            "/codepage:65001",
            f"/main:{main_class}",
            "/out:setup.exe",
            "/win32manifest:app.manifest",
            "/win32icon:zevs.ico",
            "/resource:payload.zip,payload.zip",
            *(f"/resource:{name},{name}" for name in RESOURCES),
            *(f"/reference:{name}" for name in LIBRARIES),
            "BuildInfo.cs",
            *CODE,
            *(path.name for path in extra),
        ]
        # relative names only, from inside the folder: no path of this computer gets into the file
        done = subprocess.run(command, cwd=work, capture_output=True, text=True, errors="replace")
        if done.returncode != 0:
            raise SystemExit(f"csc failed:\n{done.stdout}{done.stderr}")
        try:
            normalise(work / "setup.exe")
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(work / "setup.exe", out)
        except OSError as error:
            raise SystemExit(f"{scan.REMOVED.format(name=out.name)}\n{error}") from None
    return out


def sums_with(text: str, name: str, digest: str) -> str:
    """SHA256SUMS with the line of `name` added or replaced; the other lines stay."""
    lines = [line for line in text.splitlines() if line.split("  ", 1)[-1] != name and line]
    return "".join(f"{line}\n" for line in [*lines, f"{digest}  {name}"])


def build(dist: Path, version: str, test: bool = False, test_keys: bool = False) -> Path:
    if test_keys and not test:
        raise SystemExit("--test-keys is only for a test build: give --test too")
    archive = dist / f"zevs-{version}.zip"
    sums = dist / "SHA256SUMS"
    for path in (archive, sums):
        if not path.is_file():
            raise SystemExit(f"{path} is missing: run tools/release.py first")
    data = archive.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    listed = sums.read_text(encoding="ascii")
    if f"{digest}  {archive.name}" not in listed.splitlines():
        raise SystemExit(f"{archive.name} does not match its line in SHA256SUMS")
    check_payload(data, version, test)
    # a test file has not the name of a release and no line in SHA256SUMS: it can never pass for one
    out = dist / f"Zevs-Setup-{version}{'-TEST' if test else ''}.exe"
    # no line for the setup file until the scan has passed; an earlier build and its line go before compiling,
    # so that a build that stops leaves nothing that looks finished
    if not test:
        others = [line for line in listed.splitlines() if line.split("  ", 1)[-1] != out.name]
        sums.write_bytes("".join(f"{line}\n" for line in others).encode("ascii"))
    out.unlink(missing_ok=True)
    compile_setup(
        data,
        digest,
        version,
        out,
        keys=contract_keys() if test_keys else None,
        test_file=test,
    )
    scan.check([archive, out])
    own = scan.digest(out)
    if not test:
        sums.write_bytes(sums_with(listed, out.name, own).encode("ascii"))
    print(f"{out}  {out.stat().st_size} bytes\n{own}  {out.name}")
    return out


def main() -> None:
    test = "--test" in sys.argv[1:]
    test_keys = "--test-keys" in sys.argv[1:]
    named = [a for a in sys.argv[1:] if a not in ("--test", "--test-keys")]
    version = named[0] if named else (ROOT / "VERSION").read_text("ascii").strip()
    build(ROOT / "dist", version, test, test_keys)


if __name__ == "__main__":
    main()
