"""
Patch D46: measure the memory of one backtest job, the way the worker runs it.

    python -m platform_worker.memory_probe --bars 390000 --period 9           # a trade-dense strategy
    python -m platform_worker.memory_probe --bars 800000 --strategy golden:feeds_acceptance --period 40

It writes a synthetic catalog (in a process of its own), then runs the job through `worker.process_job` (the
worker's own child: `RLIMIT_AS` 3800 MB, its environment, its look at the address space, its result checks) and
prints one line `PROBE {json}`: the outcome (what the API would be given), the peak virtual and resident memory
of the child as seen from outside every 20 ms, and the time. `--direct` runs `runner.main` in a child instead
and adds the memory at each phase (the marks, read from `/proc/self/status`). Run it in a throw-away container
with the backtester service's limits. Nothing here is
imported by the worker; it never reads the real catalog.

Strategies: `dense` (a free-form strategy that opens and closes a position every `--period` bars, alternating
long and short) or `golden:<name>` (a compiled module of `golden/` with the same dense overlay, so its feeds,
Kronos table and block trace are the real ones).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import memory_guard

MIN_NS, HOUR_NS = 60 * 10**9, 3600 * 10**9
LIMIT_MB = 3800  # the worker's RLIMIT_AS for a job (worker.py MEMORY_LIMIT_MB)

DENSE_CODE = """
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import BarType, InstrumentId, OrderSide
from nautilus_trader.trading import Strategy

PERIOD = {period}


class DenseConfig(StrategyConfig):
    def __new__(cls, *args, **kwargs):
        return super().__new__(cls)

    def __init__(self, *, instrument_id, bar_type, **_kwargs):
        super().__init__()
        self.instrument_id = instrument_id
        self.bar_type = bar_type


class Dense(Strategy):
    def __init__(self, config):
        super().__init__(config)
        self._iid = InstrumentId.from_str(config.instrument_id)
        self._bt = BarType.from_str(config.bar_type)
        self._n = 0
        self._cycle = 0
        self._open = False

    def on_start(self):
        self.subscribe_bars(self._bt)

    def on_bar(self, bar):
        self._n += 1
        if self._n % PERIOD:
            return
        if self._open:
            self.close_all_positions(self._iid)
            self._open = False
            return
        instrument = self.cache.instrument(self._iid)
        side = OrderSide.BUY if self._cycle % 2 == 0 else OrderSide.SELL
        self._cycle += 1
        self.submit_order(self.order_factory.market(self._iid, side, instrument.make_qty(0.001)))
        self._open = True


def create_strategy(instrument_id, bar_type, options):
    return Dense(DenseConfig(instrument_id=instrument_id, bar_type=bar_type))
"""

OVERLAY = """

# ---- D46 probe overlay: extra trades on top of the compiled strategy (every PERIOD bars) ----
PERIOD = {period}
_Compiled = GraphStrategy


class GraphStrategy(_Compiled):
    def on_start(self):
        super().on_start()
        self._dn = 0
        self._dopen = False
        self._dcycle = 0

    def on_bar(self, bar):
        super().on_bar(bar)
        self._dn += 1
        if self._dn % PERIOD:
            return
        if self._dopen:
            self.close_all_positions(self._instrument_id)
            self._dopen = False
            return
        instrument = self.cache.instrument(self._instrument_id)
        side = OrderSide.BUY if self._dcycle % 2 == 0 else OrderSide.SELL
        self._dcycle += 1
        self.submit_order(self.order_factory.market(self._instrument_id, side, instrument.make_qty(0.001)))
        self._dopen = True
"""


def vm() -> dict[str, int]:
    """
    Virtual and resident size and their high-water marks of this process, in MB.
    """
    out: dict[str, int] = {}
    with open("/proc/self/status") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            if key in ("VmSize", "VmPeak", "VmRSS", "VmHWM"):
                out[key] = int(rest.split()[0]) // 1024
    return out


def strategy_code(spec: str, golden_dir: str, period: int) -> tuple[str, str, list[str]]:
    """
    (code, code_origin, names of the other coins) of a strategy spec.
    """
    if spec == "dense":
        return DENSE_CODE.format(period=period), "free", []
    name = spec.split(":", 1)[1]
    code = Path(golden_dir, f"{name}.py").read_text()
    if period > 0:
        code += OVERLAY.format(period=period)
    from .sandbox import load_strategy_module

    module = load_strategy_module(code)
    return code, "compiled", [f[1].split("-")[0] for f in getattr(module, "FEEDS", ())]


def write_catalog(directory: str, per_series: int, names: list[str], back: int) -> None:
    from nautilus_trader.persistence import ParquetDataCatalog

    from . import fixtures

    start = fixtures.T0_NS // HOUR_NS * HOUR_NS
    os.makedirs(directory, exist_ok=True)
    catalog = ParquetDataCatalog(directory)
    for k, symbol in enumerate(["SOLUSDT", *names]):
        instrument = fixtures.make_instrument(symbol)
        catalog.write_instruments([instrument])
        lead = 0 if k == 0 else back
        catalog.write_bars(
            fixtures.make_bars(
                instrument, per_series + lead, start_ns=start - lead * MIN_NS, seed=3 + 2 * k
            )
        )


def make_job(args: argparse.Namespace, code: str, origin: str, names: list[str]) -> dict[str, Any]:
    from .sandbox import load_strategy_module

    job: dict[str, Any] = {
        "job_id": "probe",
        "kind": "backtest",
        "code": code,
        "code_origin": origin,
        "instrument_id": "SOLUSDT-LINEAR.BYBIT",
        "bar_type": "SOLUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
        "start": "2025-10-01T00:00:00Z",
        "end": "2030-01-01T00:00:00Z",
        "starting_balance": 1_000_000,  # fees of 200k trades must not end the run in denied orders
        "options": {"level_exits": True},
    }
    if names:
        module = load_strategy_module(code)
        job["feeds"] = [
            {"index": f[0], "instrument_id": f[1], "bar_type": f[2]} for f in module.FEEDS
        ]
    if args.trace != "off":
        job["trace"] = {"snapshot_bars": 5, "full": args.trace == "full", "cap_rows": 200000}
    return job


# ---- the child: runs runner.main under the limit and logs a mark with the memory at each phase ----
def child_main(argv: list[str]) -> int:
    job_path, result_path, status_path, catalog, marks_path, limit_mb, max_bars = argv
    mem = int(limit_mb) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    t0 = time.time()
    marks = open(marks_path, "w", buffering=1)  # noqa: SIM115 - kept for the whole run

    def mark(name: str, **extra: Any) -> None:
        marks.write(
            json.dumps({"name": name, "t": round(time.time() - t0, 2), **vm(), **extra}) + "\n"
        )

    from . import results as R
    from . import runner
    from . import trace as T

    try:
        from . import report_rows as rows_module
    except ImportError:  # HEAD has no such module
        rows_module = None

    def wrap(owner: Any, attr: str, label: str, before: bool = False) -> None:
        original = getattr(owner, attr, None) if owner is not None else None
        if original is None:
            return

        def wrapper(*a: Any, **k: Any) -> Any:
            if before:
                mark(label + ":start")
            out = original(*a, **k)
            mark(label)
            return out

        wrapper.__name__ = attr
        setattr(owner, attr, wrapper)

    if int(max_bars) > 0:  # measuring past the cap: lift it in this process only
        runner.MAX_BARS = int(max_bars)
    original_write = runner._write_json_atomic

    def write(path: Path, payload: dict[str, Any]) -> None:
        mark("write:" + (payload.get("phase") or path.name))
        original_write(path, payload)
        mark("written:" + path.name)

    runner._write_json_atomic = write
    for owner, attr in (
        (runner, "build_engine"),
        (runner, "_rows"),
        (runner, "collect_result"),
        (R, "build_equity_curve"),
        (R, "side_breakdown"),
        (T.TraceRecorder, "finish"),
        # D46 names (absent at HEAD: skipped)
        (rows_module, "fill_rows"),
        (rows_module, "account_steps"),
        (rows_module, "position_trades"),
        (rows_module, "order_table"),
    ):
        wrap(owner, attr, attr.lstrip("_"), before=attr in ("collect_result", "finish"))

    def sampler() -> (
        None
    ):  # the growth between the marks (a run is one call): every 100 MB of address space
        last = 0
        while True:
            size = vm()["VmSize"]
            if size >= last + 32:
                last = size
                mark("tick")
            time.sleep(0.02)

    threading.Thread(target=sampler, daemon=True).start()
    mark("start")
    try:
        code = runner.main(["runner", job_path, result_path, status_path, catalog])
    except MemoryError:
        mark("MemoryError")
        code = 90
    mark("end")
    return int(code)


# ---- the parent ----
def _watch(pid_of: Any, alive: Any) -> dict[str, int]:
    """
    Watch a process from outside every 20 ms until `alive()` is false: its own threads are not scheduled
    while the engine runs, and a process that dies leaves no figures behind. `pid_of()` finds its pid.
    """
    seen = {"VmPeak": 0, "VmSize": 0, "VmHWM": 0, "VmRSS": 0, "maps": 0}
    ticks = 0
    pid = None
    while alive():
        pid = pid or pid_of()
        if pid:
            try:
                with open(f"/proc/{pid}/status") as handle:
                    for line in handle:
                        key, _, rest = line.partition(":")
                        if key in seen:
                            seen[key] = max(seen[key], int(rest.split()[0]) // 1024)
                if ticks % 25 == 0:
                    with open(f"/proc/{pid}/maps") as handle:
                        seen["maps"] = max(seen["maps"], sum(1 for _ in handle))
            except OSError:
                pass
        ticks += 1
        time.sleep(0.02)
    return seen


def run_direct(
    tmp: str, catalog: str, job: dict[str, Any], args: argparse.Namespace
) -> tuple[str, str, int, str, dict[str, int]]:
    """
    `runner.main` in a child process under the limit, with a mark of the memory at each phase.
    """
    job_path = os.path.join(tmp, "job.json")
    Path(job_path).write_text(json.dumps(job))
    result_path = os.path.join(tmp, "result.json")
    marks_path = os.path.join(tmp, "marks.jsonl")
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "platform_worker.memory_probe",
            "--child",
            job_path,
            result_path,
            os.path.join(tmp, "status.json"),
            catalog,
            marks_path,
            str(args.limit_mb),
            str(args.max_bars),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            **({} if args.no_memory_env else memory_guard.child_environment()),
        },
    )
    errs: list[str] = []
    drain = [
        threading.Thread(target=child.stdout.read, daemon=True),
        threading.Thread(target=lambda: errs.append(child.stderr.read()), daemon=True),
    ]
    for t in drain:
        t.start()
    seen = _watch(lambda: child.pid, lambda: child.poll() is None)
    for t in drain:
        t.join(timeout=5)
    return result_path, marks_path, child.returncode, "".join(errs), seen


def _runner_pid() -> int | None:
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as handle:
                    if b"platform_worker.runner" in handle.read():
                        return int(entry)
            except OSError:
                continue
    return None


def run_via_worker(
    tmp: str, catalog: str, job: dict[str, Any], args: argparse.Namespace
) -> tuple[str, str, int, str, dict[str, int]]:
    """
    The job through `worker.process_job`: the worker's child process with its limits, its environment, its
    watch on the address space and its result checks; what the API would get back is read from `results/`.
    """
    from . import worker

    if args.no_memory_env:
        memory_guard.MEMORY_ENV.clear()
    root = Path(tmp) / "jobs"
    worker.ensure_dirs(root)
    job = {**job, "job_id": "probe-" + job["job_id"], "timeout_secs": 3000, "kind": "backtest"}
    path = root / "inbox" / f"{job['job_id']}.json"
    path.write_text(json.dumps(job))
    state: list[str] = []
    thread = threading.Thread(
        target=lambda: state.append(
            worker.process_job(path, root, Path(catalog), Path(tmp) / "work")
        ),
        daemon=True,
    )
    thread.start()
    seen = _watch(_runner_pid, thread.is_alive)
    thread.join()
    return str(root / "results" / f"{job['job_id']}.json"), "", 0, "", seen


def run(args: argparse.Namespace) -> dict[str, Any]:
    golden = args.golden_dir or os.environ.get("GOLDEN_DIR", "/srv/golden")
    code, origin, names = strategy_code(args.strategy, golden, args.period)
    feeds_n = args.feeds
    if names:
        names = names[:feeds_n] if feeds_n else names
    per_series = args.bars if not names else args.bars // (len(names) + 1)
    with tempfile.TemporaryDirectory(dir=args.tmp) as tmp:
        catalog = os.path.join(tmp, "catalog")
        # the catalog is written by a separate process: the job's own process starts clean, as a worker child does
        gen = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from platform_worker import memory_probe as m; "
                "m.write_catalog(sys.argv[1], int(sys.argv[2]), sys.argv[4].split(',') if sys.argv[4] else [], int(sys.argv[3]))",
                catalog,
                str(per_series),
                str(args.back),
                ",".join(names),
            ],
            capture_output=True,
            text=True,
        )
        if gen.returncode != 0:
            return {"outcome": "catalog_failed", "detail": (gen.stdout + gen.stderr)[-500:]}
        job = make_job(args, code, origin, names)
        if names:
            job["feeds"] = job["feeds"][: len(names)]
        started = time.time()
        if args.direct:
            result_path, marks_path, returncode, stderr, seen = run_direct(tmp, catalog, job, args)
        else:
            result_path, marks_path, returncode, stderr, seen = run_via_worker(
                tmp, catalog, job, args
            )
        marks_path = marks_path or ""

        class _Done:
            pass

        proc = _Done()
        proc.returncode = returncode
        proc.stderr = stderr
        elapsed = time.time() - started
        marks = []
        if os.path.exists(marks_path):
            for line in Path(marks_path).read_text().splitlines():
                try:
                    marks.append(json.loads(line))
                except ValueError:
                    pass  # a half-written last line of a process that was killed
        doc: dict[str, Any] = {
            "strategy": args.strategy,
            "period": args.period,
            "trace": args.trace,
            "bars_per_series": per_series,
            "other_coins": len(names),
            "exit_code": proc.returncode,
            "seconds": round(elapsed, 1),
            "peak_virtual_mb": max([m.get("VmPeak", 0) for m in marks] + [seen["VmPeak"]]),
            "peak_resident_mb": max([m.get("VmHWM", 0) for m in marks] + [seen["VmHWM"]]),
            "marks": [
                {
                    k: v
                    for k, v in m.items()
                    if k in ("name", "t", "VmSize", "VmPeak", "VmRSS", "VmHWM")
                }
                for m in marks
            ],
            "stderr_tail": proc.stderr[-600:],
            "seen_from_outside": seen,
            "via": "runner.main" if args.direct else "worker.process_job",
        }
        if os.path.exists(result_path):
            result = json.loads(Path(result_path).read_text())
            doc["status"] = result.get("status")
            if result.get("status") == "completed":
                summary = result["summary"]
                doc["trades"], doc["orders"], doc["fills"], doc["bars"] = (
                    summary["trades"],
                    summary["orders"],
                    summary["fills"],
                    summary["bars"],
                )
                doc["result_bytes"] = os.path.getsize(result_path)
            else:
                doc["error"] = result.get("error")
                doc["kind"] = result.get("kind")
            if args.keep:
                os.makedirs(args.keep, exist_ok=True)
                trace = Path(result_path).with_name(
                    "trace.json" if args.direct else Path(result_path).stem + ".trace.json"
                )
                for source, name in ((Path(result_path), "result.json"), (trace, "trace.json")):
                    if source.exists():
                        Path(args.keep, name).write_bytes(source.read_bytes())
            doc["result_sha256"] = hashlib.sha256(Path(result_path).read_bytes()).hexdigest()[:16]
        else:
            doc["status"] = "no_result"
        return doc


def main(argv: list[str]) -> int:
    if argv and argv[0] == "--child":
        return child_main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--bars", type=int, required=True, help="bars in all (split over the coins)"
    )
    parser.add_argument(
        "--period",
        type=int,
        default=9,
        help="a position every N bars (0: the strategy's own trades)",
    )
    parser.add_argument("--strategy", default="dense", help="dense | golden:<name>")
    parser.add_argument(
        "--feeds", type=int, default=0, help="other coins (golden modules with feeds)"
    )
    parser.add_argument(
        "--back", type=int, default=1200, help="history bars before the start of each other coin"
    )
    parser.add_argument("--trace", choices=("off", "snapshots", "full"), default="off")
    parser.add_argument("--limit-mb", type=int, default=LIMIT_MB)
    parser.add_argument(
        "--max-bars",
        type=int,
        default=0,
        help="lift runner.MAX_BARS for this run (measuring past it)",
    )
    parser.add_argument("--golden-dir", default=None)
    parser.add_argument("--tmp", default=None)
    parser.add_argument(
        "--keep", default=None, help="a folder to keep result.json and trace.json in"
    )
    parser.add_argument(
        "--no-memory-env",
        action="store_true",
        help="do not set the allocator settings (the HEAD behaviour)",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="run runner.main in a child (with phase marks) instead of worker.process_job",
    )
    parser.add_argument("--marks", action="store_true", help="print the marks too")
    args = parser.parse_args(argv)
    doc = run(args)
    if not args.marks:
        doc.pop("marks", None)
    print("PROBE " + json.dumps(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
