"""
Builds dist/Zevs-Setup-<version>.exe, the setup file for Windows, from the release file dist/zevs-<version>.zip
and adds its line to dist/SHA256SUMS. Run it on Windows after tools/release.py:

    python tools/build_setup.py [version]     (default: the version of the file VERSION)

It needs nothing but Python and the C# compiler that is part of Windows. The ZIP is embedded as it is; its
SHA-256 is compiled in and checked before anything is unpacked.

csc of .NET Framework puts the time and a random number into every file it makes; both are replaced here by
values taken from the content, so that the same sources, ZIP and compiler give the same bytes.

SPDX-License-Identifier: AGPL-3.0-only
"""

from __future__ import annotations

import hashlib
import io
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

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "platform" / "setup-windows"
CSC = (
    Path(os.environ.get("WINDIR", "")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
)
CODE = ("Payload.cs", "Flow.cs", "SetupForm.cs", "Program.cs")
# name in the exe -> file
RESOURCES = ("zevs.ico", "zevs-setup-uninstall.ps1", "zevs-setup-start.cmd")
LIBRARIES = ("System.dll", "System.Drawing.dll", "System.Windows.Forms.dll")
LIBRARIES += ("System.IO.Compression.dll",)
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
    }}
}}
"""


def check_payload(data: bytes, version: str) -> None:
    """The ZIP is the release of this version and its installer speaks the words setup listens for."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        found = archive.read("VERSION").decode("ascii").strip()
        script = archive.read("install.ps1").decode("utf-8")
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
) -> Path:
    """Compiles one setup file. The tests use `extra` and `main_class` to add their own front end."""
    if not CSC.is_file():
        raise SystemExit("the C# compiler of Windows was not found (.NET Framework 4)")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit(f"not a version number: {version}")
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        (work / "payload.zip").write_bytes(payload)
        (work / "BuildInfo.cs").write_text(
            INFO.format(version=version, sha256=sha256), encoding="utf-8"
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
        normalise(work / "setup.exe")
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(work / "setup.exe", out)
    return out


def sums_with(text: str, name: str, digest: str) -> str:
    """SHA256SUMS with the line of `name` added or replaced; the other lines stay."""
    lines = [line for line in text.splitlines() if line.split("  ", 1)[-1] != name and line]
    return "".join(f"{line}\n" for line in [*lines, f"{digest}  {name}"])


def build(dist: Path, version: str) -> Path:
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
    check_payload(data, version)
    out = compile_setup(data, digest, version, dist / f"Zevs-Setup-{version}.exe")
    own = hashlib.sha256(out.read_bytes()).hexdigest()
    sums.write_bytes(sums_with(listed, out.name, own).encode("ascii"))
    print(f"{out}  {out.stat().st_size} bytes\n{own}  {out.name}")
    return out


def main() -> None:
    version = sys.argv[1] if len(sys.argv) > 1 else (ROOT / "VERSION").read_text("ascii").strip()
    build(ROOT / "dist", version)


if __name__ == "__main__":
    main()
