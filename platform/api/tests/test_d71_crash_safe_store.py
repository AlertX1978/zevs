"""
Patch D71: the candle store survives a hard reboot.

What these tests can prove: for every step of every rewrite sequence (and for every state the engine
itself can be left in half way through a rewrite) the series ends, after the self-repair, with the union
of the old and the new bars, never fewer. A process killed with SIGKILL really dies at that step.
What they cannot prove: that bytes reached the platter. A test cannot cut the power, and the page
cache of this very machine serves reads of data that is not yet on disk, so "the data survived the
reboot" is only shown through the order of the `fsync` calls (recorded below) and the engine's
documented behaviour.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from nautilus_trader.model import NautilusDataType

from platform_api import catalog_ops, downloader, recorder
from platform_worker import fixtures

from .helpers import FakeRedis, logged_in_env

INSTR = fixtures.make_instrument("BTCUSDT")
BT = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
BT_5S = "BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL"
NS_DAY = 86_400 * 1_000_000_000


class Died(BaseException):
    """
    The machine died here (a BaseException: nothing in the code under test may catch it).
    """


def values(bars: list[Any]) -> dict[int, tuple[str, ...]]:
    """
    ts_event -> every value of the bar, so equal dictionaries mean equal bars.
    """
    return {
        int(b.ts_event): (str(b.open), str(b.high), str(b.low), str(b.close), str(b.volume))
        for b in bars
    }


class StoreCase(unittest.TestCase):
    bt = BT

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "catalog"
        self.cat = catalog_ops.open_catalog(self.root)
        self.cat.write_instruments([INSTR])
        self.bars = fixtures.make_bars(INSTR, 900)
        catalog_ops._GOOD.clear()
        self.addCleanup(setattr, catalog_ops, "_FAULT", None)

    # ---- helpers ----
    @property
    def sdir(self) -> Path:
        return catalog_ops.series_dir(self.root, self.bt)

    def write_chunks(self, bars: list[Any], size: int) -> None:
        for i in range(0, len(bars), size):
            self.cat.write_bars(bars[i : i + size])

    def read(self) -> dict[int, tuple[str, ...]]:
        rows = catalog_ops.open_catalog(self.root).query(
            NautilusDataType.Bar, identifiers=[self.bt]
        )
        out = values(rows)
        self.assertEqual(len(rows), len(out), "duplicate rows in the series")
        return out

    def file_names(self) -> list[str]:
        return [f.name for f in catalog_ops._parquet_files(self.sdir)]

    def die_at(self, step: str, nth: int = 1) -> None:
        count = {"n": 0}

        def hook(name: str) -> None:
            if name == step:
                count["n"] += 1
                if count["n"] == nth:
                    raise Died(f"{step}#{nth}")

        catalog_ops._FAULT = hook

    def run_locked(self, fn: Any) -> None:
        try:
            with catalog_ops.write_lock(self.root, timeout=5):
                fn()
        finally:
            catalog_ops._FAULT = None

    def dies(self, fn: Any, step: str, nth: int = 1) -> None:
        self.die_at(step, nth)
        with self.assertRaises(Died):
            self.run_locked(fn)

    def count_steps(self, fn: Any, step: str, locked: bool = True) -> int:
        """
        How many times a clean run of `fn` passes `step` (the series is spent afterwards).
        """
        seen = {"n": 0}

        def hook(name: str) -> None:
            seen["n"] += name == step

        catalog_ops._FAULT = hook
        try:
            if locked:
                self.run_locked(fn)
            else:
                fn()
        finally:
            catalog_ops._FAULT = None
        return seen["n"]

    def repaired_equals(self, expected: dict[int, tuple[str, ...]], note: str = "") -> None:
        """
        After the self-repair the series holds exactly `expected` (bars and values), its files
        are disjoint, and nothing is left in the recovery folder.
        """
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        got = self.read()
        self.assertEqual(sorted(got), sorted(expected), f"bars differ {note}")
        self.assertEqual(got, expected, f"values differ {note}")
        self.assertTrue(catalog_ops._disjoint(catalog_ops._parquet_files(self.sdir)), note)
        self.assertFalse((self.root / ".recovery").exists(), f"recovery left {note}")
        for f in catalog_ops._parquet_files(self.sdir):
            self.assertIsNone(catalog_ops.probe_parquet(f), note)

    def consolidate(self, cat: Any = None) -> None:
        catalog_ops.consolidate_series(self.root, cat or self.cat, self.bt)

    def combined_file(self) -> tuple[str, bytes]:
        """
        What the real engine writes when it consolidates this series (done on a copy).
        """
        copy = Path(self.tmp.name) / "copy"
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(self.root, copy)
        catalog_ops.open_catalog(copy).consolidate_data(NautilusDataType.Bar, self.bt)
        (only,) = catalog_ops._parquet_files(catalog_ops.series_dir(copy, self.bt))
        data = only.read_bytes()
        shutil.rmtree(copy)
        return only.name, data


# ---- the engine, half way through a rewrite ----------------------------------------------------
class HalfConsolidation:
    """
    Stands in for the catalog: performs part of what `consolidate_data` does to the files, then dies.
    mode: how the combined file is left (none, empty, half, full); removed: how many of the old files
    are already gone.
    """

    def __init__(self, real: Any, case: StoreCase, mode: str, removed: int) -> None:
        self.real, self.case, self.mode, self.removed = real, case, mode, removed
        self.name, self.data = case.combined_file()

    def consolidate_data(self, *_: Any, **__: Any) -> None:
        sdir = self.case.sdir
        old = catalog_ops._parquet_files(sdir)
        if self.mode != "none":
            target = sdir / self.name
            payload = {"empty": b"", "half": self.data[: len(self.data) // 2]}.get(
                self.mode, self.data
            )
            target.write_bytes(payload)
        for f in old[: self.removed]:
            f.unlink()
        raise Died(f"engine {self.mode} {self.removed}")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


class HalfMerge:
    """
    The delete + write of a merge, cut off: `deleted` of the files in the span removed (all when None)
    and the rewritten file left as `write` (none, empty, half).
    """

    def __init__(self, real: Any, case: StoreCase, deleted: int | None, write: str) -> None:
        self.real, self.case, self.deleted, self.write = real, case, deleted, write

    def delete_data_range(self, data_type: Any, bar_type: str, start: int, end: int) -> None:
        if self.deleted is None:
            self.real.delete_data_range(data_type, bar_type, start, end)
            return
        for f in catalog_ops._parquet_files(self.case.sdir)[: self.deleted]:
            f.unlink()
        raise Died(f"merge deleted {self.deleted}")

    def write_bars(self, rows: list[Any]) -> None:
        if self.write == "none":
            raise Died("merge before the write")
        before = set(self.case.file_names())
        self.real.write_bars(rows)
        (new,) = [f for f in catalog_ops._parquet_files(self.case.sdir) if f.name not in before]
        data = new.read_bytes()
        new.write_bytes(b"" if self.write == "empty" else data[: len(data) // 2])
        raise Died(f"merge write {self.write}")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


class TestRewriteProbes(StoreCase):
    def test_parquet_rows_matches_the_engine(self) -> None:
        self.write_chunks(self.bars[:300], 100)
        files = catalog_ops._parquet_files(self.sdir)
        self.assertEqual([catalog_ops.parquet_rows(f) for f in files], [100, 100, 100])
        self.assertIsNone(catalog_ops.parquet_rows(self.root / "nothing.parquet"))

    def test_probe_names_each_kind_of_damage(self) -> None:
        self.write_chunks(self.bars[:100], 100)
        (good,) = catalog_ops._parquet_files(self.sdir)
        data = good.read_bytes()
        cases = {
            b"": "empty",
            b"abc": "too short",
            b"x" * 400: "not a parquet file",
            data[: len(data) // 2]: "no footer",
            data[:-8] + b"\xff\xff\xff\x7fPAR1": "damaged",
        }
        for blob, word in cases.items():
            path = Path(self.tmp.name) / "x.parquet"
            path.write_bytes(blob)
            self.assertIn(word, catalog_ops.probe_parquet(path) or "", word)
        self.assertIsNone(catalog_ops.probe_parquet(good))

    def test_the_engine_does_not_rewrite_a_file_in_place(self) -> None:
        # the hard links of the recovery copy rely on this: a consolidation and a delete + write
        # create new files and unlink the old names, they never change the old bytes
        self.write_chunks(self.bars[:600], 100)
        old = {
            f.name: (f.stat().st_ino, f.read_bytes()) for f in catalog_ops._parquet_files(self.sdir)
        }
        links = Path(self.tmp.name) / "links"
        links.mkdir()
        for name in old:
            os.link(self.sdir / name, links / name)
        self.cat.consolidate_data(NautilusDataType.Bar, self.bt)
        for name, (ino, data) in old.items():
            self.assertEqual((links / name).read_bytes(), data)
            self.assertEqual((links / name).stat().st_ino, ino)
        self.assertEqual(len(self.file_names()), 1)


class TestConsolidationCrashes(StoreCase):
    """
    The consolidation (`downloader.write_symbol` when a series has more than eight files).
    """

    def setUp(self) -> None:
        super().setUp()
        self.write_chunks(self.bars[:900], 90)  # ten files
        self.expected = values(self.bars[:900])
        self.assertEqual(len(self.file_names()), 10)

    def test_no_crash(self) -> None:
        self.run_locked(self.consolidate)
        self.assertEqual(len(self.file_names()), 1)
        self.assertEqual(self.read(), self.expected)
        self.assertFalse((self.root / ".recovery").exists())

    def test_death_after_every_step_of_the_sequence(self) -> None:
        removals = self.count_steps(self.consolidate, "remove_step")
        self.assertEqual(removals, 11)
        steps = [
            ("recovery_linked", 1),  # the old files linked, nothing synced yet
            ("recovery_rows_written", 1),
            ("recovery_synced", 1),  # the scratch folder complete and synced, not yet committed
            ("recovery_committed", 1),  # committed, the engine has not started
            ("engine_done", 1),  # the engine finished, nothing verified or synced
            ("rewrite_synced", 1),  # new file verified and synced, recovery still there
            ("recovery_retired", 1),
            *[("remove_step", n) for n in range(1, removals + 1)],  # 10 links + the manifest
            ("recovery_removed", 1),
        ]
        for step, nth in steps:
            with self.subTest(step=step, nth=nth):
                self.reset()
                self.dies(self.consolidate, step, nth)
                self.repaired_equals(self.expected, f"after {step}#{nth}")

    def reset(self) -> None:
        """
        Back to ten fresh files before each subtest.
        """
        shutil.rmtree(self.root, ignore_errors=True)
        self.cat = catalog_ops.open_catalog(self.root)
        self.cat.write_instruments([INSTR])
        self.write_chunks(self.bars[:900], 90)
        catalog_ops._GOOD.clear()

    def test_death_inside_the_engine_in_every_state(self) -> None:
        old_count = len(self.file_names())
        for mode in ("none", "empty", "half", "full"):
            for removed in range(0, old_count + 1):
                with self.subTest(combined=mode, old_files_already_removed=removed):
                    self.reset()
                    engine = HalfConsolidation(self.cat, self, mode, removed)
                    with self.assertRaises(Died):
                        self.run_locked(lambda e=engine: self.consolidate(e))
                    self.repaired_equals(self.expected, f"{mode} {removed}")

    def test_the_incident_state_is_repaired(self) -> None:
        # only a 0-byte combined file, the old files gone: the whole history is in the recovery copy
        engine = HalfConsolidation(self.cat, self, "empty", 10)
        with self.assertRaises(Died):
            self.run_locked(lambda: self.consolidate(engine))
        self.assertEqual(self.file_names(), [engine.name])
        self.assertEqual((self.sdir / engine.name).stat().st_size, 0)
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        self.assertEqual(self.read(), self.expected)
        quarantined = list((self.root / ".broken").rglob(engine.name))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].stat().st_size, 0)

    def test_engine_returns_normally_with_a_broken_new_file(self) -> None:
        # not a crash: the engine "succeeds" but leaves a half file. The old files must not go.
        class Liar(HalfConsolidation):
            def consolidate_data(self, *_a: Any, **_k: Any) -> None:
                try:
                    super().consolidate_data()
                except Died:
                    return

        liar = Liar(self.cat, self, "half", 10)
        with self.assertRaises(catalog_ops.RewriteError):
            self.run_locked(lambda: self.consolidate(liar))
        self.assertEqual(self.read(), self.expected)
        self.assertFalse((self.root / ".recovery").exists())

    def test_a_death_during_the_repair_is_repaired_by_the_next_repair(self) -> None:
        engine = HalfConsolidation(self.cat, self, "half", 10)
        with self.assertRaises(Died):
            self.run_locked(lambda: self.consolidate(engine))
        for step in ("repair_held", "repair_written", "repair_synced", "recovery_retired"):
            with self.subTest(step=step):
                catalog_ops._GOOD.clear()
                self.die_at(step)
                with self.assertRaises(Died):
                    catalog_ops.self_repair(self.root)
                catalog_ops._FAULT = None
                self.repaired_equals(self.expected, f"repair died at {step}")
                # prepare the same broken state again for the next step
                if step != "recovery_retired":
                    self.reset()
                    engine = HalfConsolidation(self.cat, self, "half", 10)
                    with self.assertRaises(Died):
                        self.run_locked(lambda e=engine: self.consolidate(e))

    def test_write_symbol_repairs_before_it_writes(self) -> None:
        engine = HalfConsolidation(self.cat, self, "empty", 10)
        with self.assertRaises(Died):
            self.run_locked(lambda: self.consolidate(engine))
        more = fixtures.make_bars(INSTR, 20, start_ns=int(self.bars[899].ts_event) + 60_000_000_000)
        result = downloader.write_symbol(self.root, INSTR, self.bt, more)
        self.assertEqual(result["bars_added"], 20)
        self.assertEqual(self.read(), {**self.expected, **values(more)})


class TestMergeCrashes(StoreCase):
    """
    `merge_bars` healing a hole: delete the span, write it again.
    """

    def setUp(self) -> None:
        super().setUp()
        self.cat.write_bars(self.bars[:100])
        self.cat.write_bars(self.bars[200:300])
        self.expected = values(self.bars[:300])  # old bars and the new ones that fill the hole

    def merge(self, cat: Any = None) -> int:
        return catalog_ops.merge_bars(self.root, cat or self.cat, self.bt, self.bars[50:250])

    def reset(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        self.cat = catalog_ops.open_catalog(self.root)
        self.cat.write_instruments([INSTR])
        self.cat.write_bars(self.bars[:100])
        self.cat.write_bars(self.bars[200:300])
        catalog_ops._GOOD.clear()

    def test_no_crash(self) -> None:
        with catalog_ops.write_lock(self.root):
            self.assertEqual(self.merge(), 100)
        self.assertEqual(self.read(), self.expected)
        self.assertFalse((self.root / ".recovery").exists())

    def test_death_after_every_step_of_the_sequence(self) -> None:
        removals = self.count_steps(self.merge, "remove_step")
        self.assertEqual(removals, 4)  # two old links, the new bars, the manifest
        before_commit = {"recovery_linked", "recovery_rows_written", "recovery_synced"}
        steps = [
            ("recovery_linked", 1),
            ("recovery_rows_written", 1),
            ("recovery_synced", 1),
            ("recovery_committed", 1),
            ("span_deleted", 1),
            ("span_written", 1),
            ("engine_done", 1),
            ("rewrite_synced", 1),
            ("recovery_retired", 1),
            *[("remove_step", n) for n in range(1, removals + 1)],
            ("recovery_removed", 1),
        ]
        old_only = values(self.bars[:100]) | values(self.bars[200:300])
        for step, nth in steps:
            with self.subTest(step=step, nth=nth):
                self.reset()
                self.dies(self.merge, step, nth)
                # a death before the recovery copy is committed means the merge never began
                self.repaired_equals(
                    old_only if step in before_commit else self.expected, f"after {step}#{nth}"
                )

    def test_death_inside_the_engine_in_every_state(self) -> None:
        for deleted in (None, 0, 1):
            for write in ("none", "empty", "half"):
                with self.subTest(files_deleted=deleted, written=write):
                    self.reset()
                    engine = HalfMerge(self.cat, self, deleted, write)
                    with self.assertRaises(Died):
                        self.run_locked(lambda e=engine: self.merge(e))
                    self.repaired_equals(self.expected, f"{deleted} {write}")

    def test_the_new_bars_come_back_too(self) -> None:
        # death right after the span was deleted: only the recovery copy holds old AND new bars
        self.dies(self.merge, "span_deleted")
        self.assertEqual(self.read(), {})
        self.repaired_equals(self.expected)

    def test_append_into_a_gap_forces_the_new_file_to_disk(self) -> None:
        synced: list[str] = []
        real = os.fsync

        def spy(fd: int) -> None:
            synced.append(os.readlink(f"/proc/self/fd/{fd}"))
            real(fd)

        before = set(self.file_names())
        with (
            mock.patch.object(catalog_ops.os, "fsync", spy),
            catalog_ops.write_lock(self.root),
        ):
            catalog_ops.merge_bars(self.root, self.cat, self.bt, self.bars[400:450])
        (new,) = set(self.file_names()) - before
        self.assertIn(f"{self.sdir}/{new}", synced)
        self.assertIn(str(self.sdir), synced)

    def test_death_during_an_append_leaves_a_repairable_series(self) -> None:
        # the engine's new file is cut short: the old data stays, the half file is quarantined
        before = self.read()
        known = set(self.file_names())
        self.dies(
            lambda: catalog_ops.merge_bars(self.root, self.cat, self.bt, self.bars[400:450]),
            "appended",
        )
        (half,) = [f for f in catalog_ops._parquet_files(self.sdir) if f.name not in known]
        half.write_bytes(half.read_bytes()[: half.stat().st_size // 2])
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        self.assertEqual(self.read(), before)
        self.assertEqual(len(list((self.root / ".broken").rglob("*.parquet"))), 1)


class TestRetentionCrashes(StoreCase):
    bt = BT_5S

    def setUp(self) -> None:
        super().setUp()
        self.sec = fixtures.make_bars(INSTR, 400, interval="5-SECOND", source="INTERNAL")
        self.write_chunks(self.sec, 100)
        self.cutoff = int(self.sec[150].ts_event)  # inside the second file: that file is split
        self.now = self.cutoff + NS_DAY
        self.old = values(self.sec)

    def reset(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        self.cat = catalog_ops.open_catalog(self.root)
        self.cat.write_instruments([INSTR])
        self.write_chunks(self.sec, 100)
        catalog_ops._GOOD.clear()

    def retention(self) -> dict[str, Any]:
        return recorder.apply_retention(self.root, 1, self.now)

    def test_no_crash(self) -> None:
        result = self.retention()
        self.assertEqual(result["deleted_rows"], 150)
        self.assertEqual(self.read(), values(self.sec[150:]))
        self.assertFalse((self.root / ".recovery").exists())

    def test_death_after_every_step_never_loses_a_bar_that_stays(self) -> None:
        removals = self.count_steps(self.retention, "remove_step", locked=False)
        steps = [
            ("recovery_linked", 1),
            ("recovery_rows_written", 1),
            ("recovery_synced", 1),
            ("recovery_committed", 1),
            ("engine_done", 1),
            ("rewrite_synced", 1),
            ("recovery_retired", 1),
            *[("remove_step", n) for n in range(1, removals + 1)],
            ("recovery_removed", 1),
        ]
        keep = values(self.sec[150:])
        for step, nth in steps:
            with self.subTest(step=step, nth=nth):
                self.reset()
                self.die_at(step, nth)
                with self.assertRaises(Died):
                    self.retention()
                catalog_ops._FAULT = None
                catalog_ops._GOOD.clear()
                catalog_ops.self_repair(self.root)
                got = self.read()
                for ts, val in keep.items():  # every bar that was to stay is there, with its values
                    self.assertEqual(got.get(ts), val, f"bar {ts} lost after {step}")
                self.assertTrue(set(got) <= set(self.old))
                self.assertFalse((self.root / ".recovery").exists())
                # the next retention run finishes the trim
                self.retention()
                self.assertEqual(self.read(), keep)

    def test_death_inside_the_engine(self) -> None:
        keep = values(self.sec[150:])

        class Cut:
            def __init__(inner, real: Any) -> None:
                inner.real = real

            def delete_data_range(inner, *args: Any) -> None:
                before = set(self.file_names())
                inner.real.delete_data_range(*args)
                fresh = [f for f in catalog_ops._parquet_files(self.sdir) if f.name not in before]
                for f in fresh:  # the split-off file is cut short
                    f.write_bytes(f.read_bytes()[: f.stat().st_size // 2])
                raise Died("retention cut")

            def __getattr__(inner, name: str) -> Any:
                return getattr(inner.real, name)

        with self.assertRaises(Died):
            with catalog_ops.write_lock(self.root):
                catalog_ops.trim_series(
                    self.root,
                    Cut(self.cat),
                    self.bt,
                    int(self.sec[0].ts_event),
                    self.cutoff - 1,
                    150,
                )
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        got = self.read()
        self.assertTrue(all(got.get(ts) == v for ts, v in keep.items()))


class TestKilledProcess(StoreCase):
    """
    A real SIGKILL at a step of the sequence, in a child process; then the repair in this process.
    """

    CHILD = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from platform_api import catalog_ops, recorder
from platform_worker import fixtures
root, op, step, nth = sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
count = [0]
def hook(name):
    if name == step:
        count[0] += 1
        if count[0] == nth:
            os.kill(os.getpid(), signal.SIGKILL)
catalog_ops._FAULT = hook
cat = catalog_ops.open_catalog(root)
inst = fixtures.make_instrument("BTCUSDT")
bt = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
bars = fixtures.make_bars(inst, 900)
with catalog_ops.write_lock(root):
    if op == "consolidate":
        catalog_ops.consolidate_series(root, cat, bt)
    elif op == "merge":
        catalog_ops.merge_bars(root, cat, bt, bars[50:250])
"""

    def kill_at(self, op: str, step: str, nth: int = 1) -> None:
        code = Path(self.tmp.name) / "child.py"
        code.write_text(self.CHILD, encoding="utf-8")
        run = subprocess.run(
            [
                sys.executable,
                str(code),
                str(Path(catalog_ops.__file__).parents[1]),
                str(self.root),
                op,
                step,
                str(nth),
            ],
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr.decode()[-500:])

    def test_consolidation_killed_at_each_step(self) -> None:
        self.write_chunks(self.bars[:900], 90)
        expected = values(self.bars[:900])
        for step, nth in (
            ("recovery_synced", 1),
            ("recovery_committed", 1),
            ("engine_done", 1),
            ("rewrite_synced", 1),
            ("recovery_retired", 1),
            ("remove_step", 3),
        ):
            with self.subTest(step=step):
                shutil.rmtree(self.root, ignore_errors=True)
                self.cat = catalog_ops.open_catalog(self.root)
                self.cat.write_instruments([INSTR])
                self.write_chunks(self.bars[:900], 90)
                self.kill_at("consolidate", step, nth)
                self.repaired_equals(expected, step)

    def test_merge_killed_at_each_step(self) -> None:
        expected = values(self.bars[:300])
        for step in ("recovery_committed", "span_deleted", "span_written", "rewrite_synced"):
            with self.subTest(step=step):
                shutil.rmtree(self.root, ignore_errors=True)
                self.cat = catalog_ops.open_catalog(self.root)
                self.cat.write_instruments([INSTR])
                self.cat.write_bars(self.bars[:100])
                self.cat.write_bars(self.bars[200:300])
                self.kill_at("merge", step)
                self.repaired_equals(expected, step)


class TestIncident(StoreCase):
    """
    After a power loss the only file of a series is empty. Every kind of unusable file.
    """

    def setUp(self) -> None:
        super().setUp()
        self.write_chunks(self.bars[:300], 100)
        self.files = catalog_ops._parquet_files(self.sdir)
        self.good = values(self.bars[:300])

    def damage(self, kind: str, path: Path) -> bytes:
        data = path.read_bytes()
        blob = {
            "empty": b"",
            "truncated": data[: len(data) // 2],
            "not_parquet": b"this is not a parquet file\n" * 20,
        }[kind]
        path.write_bytes(blob)
        return blob

    def test_only_file_of_the_series_is_empty(self) -> None:
        shutil.rmtree(self.root)
        self.cat = catalog_ops.open_catalog(self.root)
        self.cat.write_bars(self.bars[:100])
        (only,) = catalog_ops._parquet_files(self.sdir)
        only.write_bytes(b"")
        with self.assertRaises(Exception) as ctx:  # the incident: the engine cannot read it
            catalog_ops.open_catalog(self.root).query(NautilusDataType.Bar, identifiers=[self.bt])
        self.assertIn("ts_init", str(ctx.exception))
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        kept = list((self.root / ".broken").rglob("*.parquet"))
        self.assertEqual([k.name for k in kept], [only.name])
        self.assertEqual(kept[0].stat().st_size, 0)
        self.assertEqual(
            kept[0].relative_to(self.root / ".broken").parts[1:4], ("data", "bars", self.bt)
        )
        self.assertFalse(self.sdir.exists())  # no empty series folder is left behind
        self.assertEqual(self.read(), {})
        # a flush now works and stores the bars
        result = downloader.write_symbol(self.root, INSTR, self.bt, self.bars[100:130])
        self.assertEqual(result["bars_added"], 30)
        self.assertEqual(self.read(), values(self.bars[100:130]))

    def test_every_kind_of_bad_file_next_to_good_ones(self) -> None:
        for kind in ("empty", "truncated", "not_parquet"):
            with self.subTest(kind=kind):
                shutil.rmtree(self.root, ignore_errors=True)
                self.cat = catalog_ops.open_catalog(self.root)
                self.write_chunks(self.bars[:300], 100)
                victim = catalog_ops._parquet_files(self.sdir)[1]
                blob = self.damage(kind, victim)
                catalog_ops._GOOD.clear()
                catalog_ops.self_repair(self.root)
                (kept,) = (self.root / ".broken").rglob(victim.name)
                self.assertEqual(kept.read_bytes(), blob)  # the bytes are preserved
                self.assertFalse(victim.exists())
                self.assertEqual(
                    self.read(), {**values(self.bars[:100]), **values(self.bars[200:300])}
                )
                self.assertEqual(len(self.file_names()), 2)

    def test_a_flush_repairs_by_itself_before_it_writes(self) -> None:
        victim = self.files[0]
        victim.write_bytes(b"")
        catalog_ops._GOOD.clear()
        rec = make_recorder(self.root)
        rec.buffers[self.bt] = self.bars[300:310]
        self.assertEqual(rec.flush(force=True), 10)
        self.assertEqual(len(list((self.root / ".broken").rglob(victim.name))), 1)
        self.assertEqual(self.read(), {**values(self.bars[100:300]), **values(self.bars[300:310])})
        self.assertEqual(rec.failing, {})

    def test_status_lists_the_quarantined_file(self) -> None:
        victim = self.files[0]
        victim.write_bytes(b"")
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        rec = make_recorder(self.root)
        status = json.loads(json.dumps(rec.status()))
        (entry,) = status["quarantined"]
        self.assertEqual(entry["series"], self.bt)
        self.assertEqual(entry["file"], victim.name)
        self.assertEqual(entry["bytes"], 0)
        self.assertTrue(entry["time"].endswith("Z"))
        self.assertTrue(entry["kept_in"].startswith(".broken/"))
        self.assertFalse(entry["history_back"])  # nothing covers that span any more
        self.assertEqual(status["flush_failing"], [])
        self.assertEqual(status["recovered"], [])

    def test_history_back_when_the_series_covers_the_span_again(self) -> None:
        victim = self.files[0]
        victim.write_bytes(b"")
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        self.assertFalse(catalog_ops.repair_notice(self.root)["quarantined"][0]["history_back"])
        with catalog_ops.write_lock(self.root):
            catalog_ops.merge_bars(
                self.root, self.cat, self.bt, self.bars[:100]
            )  # downloaded again
        self.assertTrue(catalog_ops.repair_notice(self.root)["quarantined"][0]["history_back"])

    def test_a_recovery_shows_in_the_status(self) -> None:
        self.write_chunks(self.bars[300:900], 100)
        engine = HalfConsolidation(self.cat, self, "empty", len(self.file_names()))
        with self.assertRaises(Died):
            self.run_locked(lambda: self.consolidate_with(engine))
        catalog_ops.self_repair(self.root)
        status = make_recorder(self.root).status()
        (rec,) = status["recovered"]
        self.assertEqual((rec["series"], rec["operation"]), (self.bt, "consolidate"))
        self.assertGreater(rec["bars_restored"], 0)

    def consolidate_with(self, engine: Any) -> None:
        catalog_ops.consolidate_series(self.root, engine, self.bt)

    def test_instrument_file_that_is_empty_is_quarantined_too(self) -> None:
        (inst,) = (self.root / "data").glob("crypto_perpetual/*/*.parquet")
        inst.write_bytes(b"")
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        self.assertEqual(len(list((self.root / ".broken").rglob(inst.name))), 1)
        notice = catalog_ops.repair_notice(self.root)["quarantined"]
        self.assertIsNone(notice[0]["series"])
        self.assertEqual(notice[0]["folder"], "BTCUSDT-LINEAR.BYBIT")

    def test_recovery_scratch_folders_are_removed(self) -> None:
        for name in (".building-1-a", ".removing-1-b", ".probe-abc"):
            (self.root / ".recovery" / name / "old").mkdir(parents=True)
        catalog_ops.self_repair(self.root)
        self.assertFalse((self.root / ".recovery").exists())
        self.assertEqual(self.read(), self.good)

    def test_legacy_merge_recovery_with_a_bad_file_is_quarantined_not_fatal(self) -> None:
        legacy = catalog_ops.open_catalog(self.root / ".recovery" / "merge-1-old")
        legacy.write_bars(self.bars[300:400])
        (bad,) = catalog_ops._parquet_files(
            catalog_ops.series_dir(self.root / ".recovery" / "merge-1-old", self.bt)
        )
        bad.write_bytes(b"")
        catalog_ops.self_repair(self.root)
        self.assertEqual(self.read(), self.good)
        self.assertEqual(len(list((self.root / ".broken").rglob(bad.name))), 1)


class TestFlushRetry(StoreCase):
    """
    A flush that fails on the catalog runs the self-repair for that series once and tries again.
    """

    def setUp(self) -> None:
        super().setUp()
        self.write_chunks(self.bars[:300], 100)
        # a file that has the structure of a parquet file but not the shape of a bar file: the quick
        # structure check accepts it, only the engine notices (this is what `force` looks for)
        (inst_file,) = (self.root / "data").glob("crypto_perpetual/*/*.parquet")
        first = catalog_ops._parquet_files(self.sdir)[0]
        self.alien = first
        first.write_bytes(inst_file.read_bytes())
        catalog_ops._GOOD.clear()

    def test_repair_then_retry_stores_the_bars(self) -> None:
        rec = make_recorder(self.root)
        rec.buffers[self.bt] = self.bars[
            50:150
        ]  # overlaps the damaged file: the merge must read it
        added = rec.flush(force=True)
        self.assertEqual(added, 50)  # bars 50 to 99 were gone with the damaged file
        self.assertEqual(rec.failing, {})
        self.assertEqual(len(list((self.root / ".broken").rglob(self.alien.name))), 1)
        self.assertEqual(rec.buffers[self.bt], [])
        self.assertGreaterEqual(len(self.read()), 200)

    def test_a_busy_lock_is_not_damage(self) -> None:
        # another writer holds the lock: no repair (it would wait for the same lock), no entry in
        # the list of failing series, the buffer stays and `last_error` says why
        rec = make_recorder(self.root)
        rec.buffers[self.bt] = self.bars[300:310]
        calls: list[str] = []
        with (
            mock.patch.object(downloader, "write_symbol", side_effect=TimeoutError("lock")),
            mock.patch.object(catalog_ops, "repair_series", lambda *a, **k: calls.append("x")),
        ):
            self.assertEqual(rec.flush(force=True), 0)
        self.assertEqual(calls, [])
        self.assertEqual(rec.failing, {})
        self.assertEqual(len(rec.buffers[self.bt]), 10)
        self.assertIn("TimeoutError", rec.last_error or "")

    def test_still_failing_keeps_the_buffer_and_publishes_it(self) -> None:
        rec = make_recorder(self.root)
        rec.buffers[self.bt] = self.bars[50:150]
        with mock.patch.object(catalog_ops, "repair_series", lambda *a, **k: 0):
            self.assertEqual(rec.flush(force=True), 0)
        self.assertEqual(len(rec.buffers[self.bt]), 100)  # kept
        self.assertIn(self.bt, rec.failing)
        status = json.loads(json.dumps(rec.status()))
        (fail,) = status["flush_failing"]
        self.assertEqual(fail["series"], self.bt)
        self.assertTrue(fail["error"])
        self.assertTrue(fail["since"].endswith("Z"))
        self.assertIn(self.bt, rec.last_error or "")
        # later the repair works and the series stores again: the entry clears
        self.assertEqual(rec.flush(force=True) >= 0, True)
        self.assertEqual(rec.failing, {})


def make_recorder(root: Path) -> recorder.Recorder:
    cfg = recorder.RecorderConfig({"CATALOG_DIR": str(root), "RECORDER_FLUSH_SECS": "1"})
    rec = recorder.Recorder(cfg, FakeRedis())
    rec.instruments[str(INSTR.id)] = INSTR  # no network in tests
    return rec


class TestSyncOrder(StoreCase):
    """
    The fsync calls are made, on the right files and folders, in the right order relative to the
    engine call and to the removal of the recovery copy. (This is the part of the guarantee a test
    can check; that the disk obeys fsync is the kernel's and the drive's job.)
    """

    def record(self, fn: Any, engine: Any) -> list[tuple[Any, ...]]:
        events: list[tuple[Any, ...]] = []
        real_fsync, real_rename, real_unlink = os.fsync, os.rename, os.unlink

        def fsync(fd: int) -> None:
            events.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
            real_fsync(fd)

        def rename(a: Any, b: Any) -> None:
            events.append(("rename", str(a), str(b)))
            real_rename(a, b)

        def unlink(p: Any, *args: Any, **kw: Any) -> None:
            events.append(("unlink", str(p)))
            real_unlink(p, *args, **kw)

        engine.events = events
        with (
            mock.patch.object(catalog_ops.os, "fsync", fsync),
            mock.patch.object(catalog_ops.os, "rename", rename),
            mock.patch.object(catalog_ops.os, "unlink", unlink),
            catalog_ops.write_lock(self.root),
        ):
            fn()
        return events

    def index(self, events: list[tuple[Any, ...]], match: Any, start: int = 0) -> int:
        for i in range(start, len(events)):
            if match(events[i]):
                return i
        self.fail(f"event not found after {start}: {events}")
        return -1

    def check_sequence(self, events: list[tuple[Any, ...]], old_names: list[str]) -> None:
        sdir = str(self.sdir)
        engine_at = self.index(events, lambda e: e[0] == "engine")
        # (1) before the engine: every old file synced, the recovery copy synced and committed
        for name in old_names:
            self.assertLess(
                self.index(events, lambda e, n=name: e == ("fsync", f"{sdir}/{n}")),
                engine_at,
                f"{name} not synced before the engine",
            )
        commit_at = self.index(
            events, lambda e: e[0] == "rename" and "/.building-" in e[1] and "/rewrite-" in e[2]
        )
        self.assertLess(commit_at, engine_at)
        manifest_at = self.index(
            events, lambda e: e[0] == "fsync" and e[1].endswith("rewrite.json")
        )
        self.assertLess(manifest_at, commit_at)
        linked_at = self.index(
            events,
            lambda e: e[0] == "fsync" and "/.building-" in e[1] and e[1].endswith(old_names[0]),
        )
        self.assertLess(linked_at, commit_at)
        rec_dir_at = self.index(
            events, lambda e: e[0] == "fsync" and e[1].endswith("/.recovery"), commit_at
        )
        self.assertLess(rec_dir_at, engine_at)  # the committed name is durable before the engine
        # (2) after the engine: new files synced, the folder synced, THEN the recovery copy is retired
        retire_at = self.index(
            events, lambda e: e[0] == "rename" and "/rewrite-" in e[1] and "/.removing-" in e[2]
        )
        self.assertGreater(retire_at, engine_at)
        new_synced = [
            i
            for i, e in enumerate(events)
            if e[0] == "fsync"
            and e[1].startswith(sdir + "/")
            and e[1].split("/")[-1] not in old_names
            and i > engine_at
        ]
        self.assertTrue(new_synced, "the new file was not synced")
        self.assertLess(max(new_synced), retire_at)
        self.assertLess(
            self.index(events, lambda e: e == ("fsync", sdir), engine_at),
            retire_at,
            "folder not synced",
        )
        # (3) no recovery file is unlinked before that
        for i, e in enumerate(events):
            if e[0] == "unlink" and "/.recovery/" in e[1]:
                self.assertGreater(i, retire_at)

    def test_consolidation(self) -> None:
        self.write_chunks(self.bars[:900], 90)
        old = self.file_names()

        class Spy:
            def __init__(inner, real: Any) -> None:
                inner.real = real

            def consolidate_data(inner, *a: Any) -> None:
                inner.events.append(("engine",))
                inner.real.consolidate_data(*a)

            def __getattr__(inner, n: str) -> Any:
                return getattr(inner.real, n)

        spy = Spy(self.cat)
        events = self.record(lambda: self.consolidate(spy), spy)
        self.check_sequence(events, old)

    def test_merge(self) -> None:
        self.cat.write_bars(self.bars[:100])
        self.cat.write_bars(self.bars[200:300])
        old = self.file_names()

        class Spy:
            def __init__(inner, real: Any) -> None:
                inner.real = real

            def delete_data_range(inner, *a: Any) -> None:
                inner.events.append(("engine",))
                inner.real.delete_data_range(*a)

            def __getattr__(inner, n: str) -> Any:
                return getattr(inner.real, n)

        spy = Spy(self.cat)
        events = self.record(
            lambda: catalog_ops.merge_bars(self.root, spy, self.bt, self.bars[50:250]), spy
        )
        self.check_sequence(events, old)

    def test_retention(self) -> None:
        self.bt = BT_5S
        sec = fixtures.make_bars(INSTR, 400, interval="5-SECOND", source="INTERNAL")
        self.write_chunks(sec, 100)
        old = self.file_names()

        class Spy:
            def __init__(inner, real: Any) -> None:
                inner.real = real

            def delete_data_range(inner, *a: Any) -> None:
                inner.events.append(("engine",))
                inner.real.delete_data_range(*a)

            def __getattr__(inner, n: str) -> Any:
                return getattr(inner.real, n)

        spy = Spy(self.cat)
        events = self.record(
            lambda: catalog_ops.trim_series(
                self.root, spy, self.bt, int(sec[0].ts_event), int(sec[150].ts_event) - 1, 150
            ),
            spy,
        )
        self.check_sequence(events, old)

    def test_quarantine_syncs_the_moves(self) -> None:
        self.write_chunks(self.bars[:100], 100)
        (f,) = catalog_ops._parquet_files(self.sdir)
        f.write_bytes(b"")
        events: list[tuple[Any, ...]] = []
        real = os.fsync

        def fsync(fd: int) -> None:
            events.append(os.readlink(f"/proc/self/fd/{fd}"))
            real(fd)

        with mock.patch.object(catalog_ops.os, "fsync", fsync):
            catalog_ops.self_repair(self.root)
        self.assertIn(str(self.sdir.parent), events)  # the folder the file left
        self.assertTrue(any("/.broken/" in e for e in events))  # the folder it arrived in
        self.assertIn(str(self.root), events)


class TestLocking(StoreCase):
    def test_two_writers_serialise_on_the_write_lock(self) -> None:
        self.write_chunks(self.bars[:900], 90)
        more = fixtures.make_bars(INSTR, 10, start_ns=int(self.bars[899].ts_event) + 60_000_000_000)
        inside = threading.Event()
        release = threading.Event()
        order: list[str] = []

        def first() -> None:  # the recorder, say, in the middle of its write
            with catalog_ops.write_lock(self.root):
                order.append("first in")
                inside.set()
                release.wait(10)
                order.append("first out")

        def second() -> None:  # a download writing the same series
            inside.wait(10)
            downloader.write_symbol(self.root, INSTR, self.bt, more)
            order.append("second done")

        a, b = threading.Thread(target=first), threading.Thread(target=second)
        a.start()
        b.start()
        time.sleep(0.5)
        self.assertNotIn("second done", order)  # blocked by the first writer
        release.set()
        a.join(20)
        b.join(60)
        self.assertEqual(order, ["first in", "first out", "second done"])
        self.assertEqual(len(self.read()), 910)

    def test_a_reader_waits_during_the_swap_and_then_sees_the_whole_series(self) -> None:
        self.write_chunks(self.bars[:900], 90)
        expected = values(self.bars[:900])
        paused = threading.Event()
        release = threading.Event()
        listed: dict[str, Any] = {}

        def hook(step: str) -> None:
            if (
                step == "engine_done"
            ):  # the swap is half way: engine done, recovery copy still there
                paused.set()
                release.wait(20)

        catalog_ops._FAULT = hook
        writer = threading.Thread(target=lambda: self.run_locked(self.consolidate))
        writer.start()
        self.assertTrue(paused.wait(20))

        # a reader that does NOT take the lock sees only the engine's state of the series folder:
        # the combined file; the recovery folder is outside `data/`, so no reader ever lists it
        listed["names"] = self.file_names()
        listed["recovery_inside_data"] = list((self.root / "data").rglob("rewrite-*"))

        got: dict[str, Any] = {}

        def reader() -> None:
            with catalog_ops.read_lock(self.root, timeout=30):
                got["t"] = time.monotonic()
                got["rows"] = self.read()
                got["names"] = self.file_names()

        r = threading.Thread(target=reader)
        r.start()
        time.sleep(0.6)
        self.assertNotIn("t", got, "the reader got in while the writer was swapping")
        release.set()
        writer.join(30)
        r.join(30)
        self.assertEqual(got["rows"], expected)
        self.assertEqual(len(got["names"]), 1)
        self.assertEqual(listed["recovery_inside_data"], [])
        self.assertEqual(len(listed["names"]), 1)

    def test_the_write_lock_is_held_during_the_whole_rewrite(self) -> None:
        self.write_chunks(self.bars[:900], 90)
        probes: list[bool] = []

        def hook(step: str) -> None:
            with open(self.root / ".write.lock", "a") as h:
                try:
                    fcntl.flock(h, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    probes.append(False)
                except BlockingIOError:
                    probes.append(True)

        catalog_ops._FAULT = hook
        self.run_locked(self.consolidate)
        self.assertTrue(probes and all(probes))


class TestApiAndStatus(unittest.TestCase):
    def test_the_recording_endpoint_carries_the_notice_without_a_recorder(self) -> None:
        redis = FakeRedis()
        env = logged_in_env(redis=redis)
        self.addCleanup(env.close)
        root = env.config.catalog_dir
        cat = catalog_ops.open_catalog(root)
        cat.write_bars(fixtures.make_bars(INSTR, 50))
        (f,) = catalog_ops._parquet_files(catalog_ops.series_dir(root, BT))
        f.write_bytes(b"")
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(root)
        body = env.client.get("/api/data/recording").json()
        self.assertFalse(body["recorder"]["alive"])
        (q,) = body["recorder"]["quarantined"]
        self.assertEqual((q["series"], q["file"]), (BT, f.name))
        self.assertEqual(body["recorder"]["flush_failing"], [])
        # with the recorder alive its own lists are passed on unchanged
        status = {
            "ts": time.time(),
            "quarantined": [],
            "recovered": [],
            "flush_failing": [{"series": BT, "error": "x", "since": "t", "last": "t"}],
        }
        redis.values[env.config.recorder_status_key] = json.dumps(status)
        body = env.client.get("/api/data/recording").json()
        self.assertTrue(body["recorder"]["alive"])
        self.assertEqual(body["recorder"]["flush_failing"][0]["series"], BT)
        self.assertEqual(body["recorder"]["quarantined"], [])

    def test_the_api_repairs_the_store_when_it_starts(self) -> None:
        from fastapi.testclient import TestClient

        from platform_api.main import build

        first = logged_in_env()
        self.addCleanup(first.close)
        root = first.config.catalog_dir
        catalog_ops.open_catalog(root).write_bars(fixtures.make_bars(INSTR, 50))
        (f,) = catalog_ops._parquet_files(catalog_ops.series_dir(root, BT))
        f.write_bytes(b"")
        catalog_ops._GOOD.clear()
        app = build(first.config, redis_client=FakeRedis())
        with TestClient(app, base_url="http://localhost"):
            pass
        self.assertFalse(f.exists())
        self.assertEqual(len(list((root / ".broken").rglob(f.name))), 1)

    def test_the_recorder_repairs_the_store_when_it_starts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "catalog"
            catalog_ops.open_catalog(root).write_bars(fixtures.make_bars(INSTR, 50))
            (f,) = catalog_ops._parquet_files(catalog_ops.series_dir(root, BT))
            f.write_bytes(b"")
            catalog_ops._GOOD.clear()
            rec = make_recorder(root)
            rec.self_repair()
            self.assertFalse(f.exists())
            self.assertEqual(len(list((root / ".broken").rglob(f.name))), 1)

    def test_the_recorder_loop_repairs_before_it_does_anything_else(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "catalog"
            catalog_ops.open_catalog(root).write_bars(fixtures.make_bars(INSTR, 50))
            (f,) = catalog_ops._parquet_files(catalog_ops.series_dir(root, BT))
            f.write_bytes(b"")
            catalog_ops._GOOD.clear()
            rec = make_recorder(root)
            rec._stop = True  # run() does its start-up work, then leaves the loop at once
            # (the retention repairs the catalog too: take it out, so only the start-up repair is seen)
            rec.run_retention = lambda *a, **k: {}  # type: ignore[method-assign]
            old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
            self.addCleanup(lambda: [signal.signal(s, h) for s, h in old.items()])
            self.assertEqual(rec.run(), 0)
            self.assertFalse(f.exists())
            self.assertEqual(len(list((root / ".broken").rglob(f.name))), 1)

    def test_a_failing_start_up_repair_never_stops_the_recorder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec = make_recorder(Path(tmp) / "catalog")
            with mock.patch.object(catalog_ops, "self_repair", side_effect=OSError("disk")):
                rec.self_repair()  # logs, does not raise


class TestDelete(StoreCase):
    def test_delete_series_syncs_and_repairs_first(self) -> None:
        self.write_chunks(self.bars[:300], 100)
        victim = catalog_ops._parquet_files(self.sdir)[0]
        victim.write_bytes(b"")
        catalog_ops._GOOD.clear()
        result = catalog_ops.delete_series(self.root, self.bt)
        self.assertEqual(result["rows"], 200)
        self.assertEqual(len(list((self.root / ".broken").rglob(victim.name))), 1)


if __name__ == "__main__":
    unittest.main()
