"""
A hostile stand-in for `platform_worker.runner` (selected through RUNNER_MODULE in tests): it does
what a compromised strategy could do with the files the worker reads back from its work dir.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def main(argv: list[str]) -> int:
    job_path, result_path, status_path = (Path(a) for a in argv[1:4])
    job = json.loads(job_path.read_text())
    mode = job.get("evil", "")
    if mode == "symlink_result":
        os.symlink("/etc/passwd", result_path)
    elif mode == "fifo_result":
        os.mkfifo(result_path)
    elif mode == "forged_state":
        result_path.write_text(json.dumps({"status": "timeout", "error": "forged"}))
    elif mode == "garbage_result":
        result_path.write_text("[1, 2, 3]")
    elif mode == "forged_status":
        status_path.write_text(
            json.dumps(
                {"state": "completed", "phase": "x" * 500, "progress": 42, "job_id": "other-job"}
            )
        )
        result_path.write_text(json.dumps({"status": "completed", "summary": {"net_pnl": 1.0}}))
    elif mode == "plant_symlink_status":
        os.symlink("/etc/passwd", status_path)
        result_path.write_text(json.dumps({"status": "completed", "summary": {"net_pnl": 1.0}}))
    elif mode == "oversize_result":
        with result_path.open("w") as handle:
            handle.write('{"status": "completed", "pad": "')
            handle.write("a" * (4 * 1024 * 1024))
            handle.write('"}')
    elif mode == "escape":
        if os.fork() == 0:  # a grandchild that leaves the process group with setsid()
            os.setsid()
            time.sleep(300)
            os._exit(0)
        result_path.write_text(json.dumps({"status": "completed", "summary": {"net_pnl": 0.0}}))
    elif mode == "exit_without_result":
        return 3
    elif mode == "eat_memory":  # Patch D46: address space grows past what the worker allows
        status_path.write_text(json.dumps({"phase": "running", "progress": 0.25}))
        hog = bytearray(int(job.get("eat_mb", 400)) * 1024 * 1024)
        time.sleep(60 if hog else 0)
    elif mode == "one_big_allocation":
        # Patch D48: ONE allocation that does not fit, far below the worker's ceiling
        status_path.write_text(json.dumps({"phase": "running", "progress": 0.25}))
        import resource

        with open("/proc/self/status") as handle:
            size_kb = next(int(x.split()[1]) for x in handle if x.startswith("VmSize:"))
        # 200 MB of room: the worker's own look at the address space sees nothing
        cap = size_kb * 1024 + 200 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        # a MemoryError that nothing catches
        hog = bytearray(int(job.get("alloc_mb", 400)) * 1024 * 1024)
        print(len(hog))
    elif mode == "alloc_abort":  # Patch D46: the engine's allocator gives up (Rust abort, exit -6)
        status_path.write_text(json.dumps({"phase": "reporting", "progress": 0.9}))
        print("memory allocation of 134217728 bytes failed", file=sys.stderr, flush=True)
        os.abort()
    else:
        result_path.write_text(json.dumps({"status": "completed", "summary": {"net_pnl": 0.0}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
