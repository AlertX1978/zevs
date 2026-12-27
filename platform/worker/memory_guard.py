"""
Patch D46: what a job may use of the sandbox's memory, and what happens when it does not fit.

The worker gives every job `RLIMIT_AS` (address space, 3800 MB). A job that does not fit used to end in one
of three bad ways: a Python `MemoryError` text in the middle of the engine's report, a Rust abort (exit -6,
no result at all) or the engine's own `memory allocation ... failed`. Now:

* `MEMORY_ENV` is the allocator setting of the job's process (below);
* the worker (`worker.py`) watches the job process's address space from outside while it runs (`vm_size_mb(pid)`)
  and, `MARGIN_MB` before the limit, ends the job with a job error that says what ran out and what to do (the
  engine's own allocations cannot be caught: they abort the process, and a thread inside the job is not
  scheduled while the engine runs);
* `report_budget` is the check made right after the run, before the engine's orders, fills and positions are
  turned into the result: the result needs memory in proportion to them (measured), so a run that has too many for what is left is refused first;
* `MAX_TRADES` is the number of trades the result document (and the worker, which reads back at most 32 MB of
  it) can carry.
"""

from __future__ import annotations

import resource

# The engine's allocator (mimalloc) reserves address space for its heap in steps of 1 GB by default, and the
# first reservation is made at start: with a limit on the address space (RLIMIT_AS) that is 1-2 GB of the 3.8
# that is never used. A step of 64 MiB makes the address space follow the memory the engine really uses
# (resident memory is unchanged). glibc reserves 64 MB per thread that allocates; one arena is enough here.
MEMORY_ENV = {
    "MIMALLOC_ARENA_RESERVE": "64MiB",
    "MALLOC_ARENA_MAX": "1",
}

# the trades one result can carry: about 200 bytes of result for each trade over a base of about 2 MB, and the
# worker reads back at most 32 MB of a result (worker.MAX_RESULT_BYTES):
# the number of trades below fits with room to spare
MAX_TRADES = 100_000

# how close to the limit a job may come (MB of address space): a job above `limit - MARGIN_MB` is ended by the
# worker, which looks every 50 ms. The engine's growth is in jumps (a vector that doubles asks for a large block
# at once) and the allocation that does not fit aborts the process, so the margin is a little more than the
# largest jump seen
MARGIN_MB = 380

# MEASURED: the address space the result needs after the run, in KB per
# order (its fill, its row, its share of the position and account records: 3.7) and per bar of the traded coin
# (0.14 without the block trace; 0.26 with the full trace of a 1.5M-bar run, which is built at the end), with a
# safety factor on top
REPORT_KB_PER_ORDER = 3.7
REPORT_KB_PER_BAR = 0.15
REPORT_KB_PER_BAR_TRACED = 0.28
REPORT_SAFETY = 1.15


class MemoryExhausted(Exception):
    """
    The job does not fit in the sandbox's memory (the runner turns it into a job error).
    """


def limit_mb() -> int | None:
    """
    The address-space limit of this process in MB (None when it has none).
    """
    soft, _hard = resource.getrlimit(resource.RLIMIT_AS)
    return None if soft == resource.RLIM_INFINITY else int(soft) // (1024 * 1024)


def ceiling_mb(limit: int) -> int:
    """
    The address space (MB) above which a job is ended: the limit less the margin (at most a tenth of it).
    """
    return limit - min(MARGIN_MB, limit // 10)


def vm_size_mb(pid: int | str = "self") -> int:
    """
    The address space of a process (default: this one) now, in MB (0 where /proc or the process is missing).
    """
    try:
        with open(f"/proc/{pid}/status") as handle:
            for line in handle:
                if line.startswith("VmSize:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return 0


# what the job was doing, for the message ("while loading the bars")
_DOING = {
    "validating": "starting",
    "loading_data": "loading the bars",
    "loading_other_coins": "loading the other coins' bars",
    "running": "running the strategy",
    "reporting": "building the result",
}
REMEDY = "Shorten the period, use a longer bar interval, or make the strategy trade less often."


def out_of_memory_message(phase: str, used_mb: int | None = None, limit: int | None = None) -> str:
    """
    The job error of a run that used up the memory, in the phase it happened in. The cause comes first, so that
    a shortened error still says it.
    """
    limit = limit_mb() if limit is None else limit
    used = f" ({used_mb} of {limit} MB used)" if used_mb and limit else ""
    return (
        "out of memory: this backtest has too many bars, trades or orders for this backtester; it ran out "
        f"of memory while {_DOING.get(phase, phase)}{used}. {REMEDY}"
    )


def report_budget(
    *,
    orders: int,
    positions: int,
    bars: int,
    traced: bool = False,
    vm_mb: int | None = None,
    limit: int | None = None,
) -> None:
    """
    Raise `MemoryExhausted` (with the message of the job error) when the run made more trades or orders than the
    result can be built from: the number of trades the result can carry, or the memory the result needs (about
    3.7 KB an order and 0.15 KB a bar, 0.28 with the block trace, 15 % on top) against what is left of the limit
    after the margin. `vm_mb` / `limit` default to this process.
    """
    if positions > MAX_TRADES:
        raise MemoryExhausted(
            f"too many trades: this backtest made {positions:,}, more than the {MAX_TRADES:,} this "
            f"backtester can report. {REMEDY}"
        )
    limit = limit_mb() if limit is None else limit
    if not limit:
        return
    used = vm_size_mb() if vm_mb is None else vm_mb
    per_bar = REPORT_KB_PER_BAR_TRACED if traced else REPORT_KB_PER_BAR
    need = int((orders * REPORT_KB_PER_ORDER + bars * per_bar) * REPORT_SAFETY / 1024)
    left = ceiling_mb(limit) - used
    if need > left:
        raise MemoryExhausted(
            f"too many trades and orders: this backtest made {positions:,} trades and {orders:,} orders; "
            f"building the result needs about {need} MB and only {max(left, 0)} MB of the {limit} MB this "
            f"backtester has are left. {REMEDY}"
        )


def child_environment() -> dict[str, str]:
    """
    The memory settings every job child gets (merged into the child's environment by worker.py).
    """
    return dict(MEMORY_ENV)


__all__ = [
    "MAX_TRADES",
    "MEMORY_ENV",
    "REMEDY",
    "MemoryExhausted",
    "ceiling_mb",
    "child_environment",
    "limit_mb",
    "out_of_memory_message",
    "report_budget",
    "vm_size_mb",
]
