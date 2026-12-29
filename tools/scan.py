"""
Report-only virus scan of the finished release files with the Kaspersky of the computer that builds them.
tools/build_setup_inno.py calls it for the ZIP and the setup file; by hand:

    python tools/scan.py [file ...]     (default: the ZIP and the setup file of the version in VERSION)

The scanner is told to report only (/i0): no setting is changed, nothing is excluded, this tool uploads nothing. Its
memory of files it saw before is not used (/iChecker=off /iSwift=off). The real-time protection stays what it
is and may remove or lock a reported file by itself.

A file counts as clean only when the scanner says that it scanned it to the end and found nothing, and the file
is still there, unchanged, afterwards. Everything else stops. Ends with 0 (clean), 1 (not clean) or 2 (no scanner).
A clean result is one scanner on one day, no promise for tomorrow or for other scanners.

SPDX-License-Identifier: AGPL-3.0-only
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NO_SCANNER = (
    "NOT SCANNED: no virus scanner was found (Kaspersky, avp.com). Scan these files yourself:"
)
REMOVED = (
    "{name} cannot be read any more. A virus scanner may have removed or locked it: look at its reports. "
    "Do not restore it and do not publish it."
)
# lines of the statistics that have to be 0
ZERO = (
    "Total detected",
    "Suspicions",
    "Total skipped",
    "Password protected",
    "Corrupted",
    "Errors",
)


def find() -> Path | None:
    """avp.com of the newest Kaspersky that is installed."""
    found = []
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(variable)
        if base:
            found += Path(base, "Kaspersky Lab").glob("*/avp.com")

    def number(path: Path) -> list[int]:
        return [int(part) for part in re.findall(r"\d+", path.parent.name)]

    return max(found, key=number, default=None)


def digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise SystemExit(f"{REMOVED.format(name=path.name)}\n{error}") from None


def verdict(report: str, path: str) -> str:
    """What is wrong according to the scanner's report; nothing when it says clean."""
    lines = report.splitlines()
    named = [line for line in lines if "\tsuspicion\t" in line or "\tdetected\t" in line]
    if named:
        return "REPORTED:\n" + "\n".join(sorted(set(named)))
    counts = dict(re.findall(r"^; ([A-Za-z ]+):\t(\d+)\s*$", report, re.MULTILINE))
    scanned = int(counts.get("Processed objects", 0))
    # a scan that was broken off has numbers that match too: ask for the file's own line, which comes after
    # everything inside it, and for the end of the task
    whole = any(line.endswith(f"\t{path}\tok") for line in lines)
    ended = re.search(r"\tScan_Objects\$\d+\s+completed\s*$", report, re.MULTILINE)
    if whole and ended and scanned and counts.get("Total OK") == str(scanned):
        if all(counts.get(name) == "0" for name in ZERO):
            return ""
    return "the scanner gave no clear verdict:\n" + "\n".join(lines[-20:])


def scan_one(scanner: Path, path: Path) -> None:
    before = digest(path)
    command = [str(scanner), "SCAN", str(path.resolve()), "/i0", "/iChecker=off", "/iSwift=off"]
    try:
        done = subprocess.run(command, capture_output=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"{path.name}: the scan did not run to its end: {error}") from None
    report = done.stdout.decode("utf-8", errors="replace")
    # old virus data is seen here, for example after a licence ended
    for line in report.splitlines():
        if line.startswith("AV bases release date:"):
            print(line)
    wrong = verdict(report, str(path.resolve()))
    if wrong.startswith("REPORTED"):
        raise SystemExit(f"{path.name} is {wrong}\nDo not publish it.")
    if digest(path) != before:
        raise SystemExit(f"{path.name} changed while it was scanned: build it again.")
    if wrong or done.returncode != 0:
        wrong = wrong or f"the scanner ended with {done.returncode}"
        raise SystemExit(
            f"{path.name} was built, it is only not confirmed as clean. Do not publish it yet: {wrong}"
        )
    print(f"scanned, nothing reported: {path.name}  {before}")


def check(paths: list[Path]) -> bool:
    """True: all scanned and clean. False: no scanner here. Stops the program otherwise."""
    for path in paths:
        digest(path)
    scanner = find()
    if scanner is None:
        print(NO_SCANNER, *(path.name for path in paths))
        return False
    for path in paths:
        scan_one(scanner, path)
    return True


def main() -> None:
    paths = [Path(a) for a in sys.argv[1:]]
    if not paths:
        version = (ROOT / "VERSION").read_text("ascii").strip()
        paths = [ROOT / "dist" / f"zevs-{version}.zip", ROOT / "dist" / f"Zevs-Setup-{version}.exe"]
    if not check(paths):
        sys.exit(2)


if __name__ == "__main__":
    main()
