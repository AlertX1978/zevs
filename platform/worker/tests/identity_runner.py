"""
Test stand-in for the runner: reports the identity and reach of the job process (RUNNER_MODULE).
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path


def can_write(directory: str) -> bool:
    try:
        probe = Path(directory) / f".probe-{uuid.uuid4().hex}"
        probe.write_text("x")
        probe.unlink()
        return True
    except OSError:
        return False


def can_list(directory: str) -> bool:
    try:
        os.listdir(directory)
        return True
    except OSError:
        return False


def cap_eff() -> str:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("CapEff:"):
            return line.split()[1]
    return "?"


def main(argv: list[str]) -> int:
    job_path, result_path = Path(argv[1]), Path(argv[2])
    catalog = argv[4]
    job = json.loads(job_path.read_text())
    jobs_root = job["jobs_root"]
    facts = {
        "uid": os.getuid(),
        "euid": os.geteuid(),
        "gid": os.getgid(),
        "groups": os.getgroups(),
        "can_write_jobs": can_write(jobs_root) or can_write(f"{jobs_root}/results"),
        "can_list_jobs": can_list(jobs_root),
        "can_write_catalog": can_write(catalog),
        "can_write_own_work": can_write(str(result_path.parent)),
        "caps_eff": cap_eff(),
    }
    result_path.write_text(json.dumps({"status": "completed", "summary": {"facts": facts}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
