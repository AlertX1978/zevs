"""
A big old candle file is split into parts before it is filled, and no rewrite starts without room for it.
"""

from __future__ import annotations

import fcntl
import shutil
import subprocess
import sys
import unittest
from collections import namedtuple
from pathlib import Path
from typing import Any
from unittest import mock

from nautilus_trader.model import NautilusDataType

from platform_api import catalog_ops, downloader, recorder
from platform_worker import fixtures

from .test_d71_crash_safe_store import INSTR, StoreCase, values

PART = 100
Usage = namedtuple("Usage", "total used free")
# two old files that touch, and holes in them; [199:201] lies on a border of two parts
FILES = (range(0, 450), range(450, 900))
HOLES = (range(150, 160), range(199, 201), range(500, 505), range(699, 700))


def small_parts(test: unittest.TestCase) -> None:
    patch = mock.patch.object(catalog_ops, "SPLIT_PART", PART)
    patch.start()
    test.addCleanup(patch.stop)


class SplitCase(StoreCase):
    interval = "1-MINUTE"

    def setUp(self) -> None:
        super().setUp()
        small_parts(self)
        self.make(self.interval)

    def make(self, interval: str) -> None:
        self.bt = f"BTCUSDT-LINEAR.BYBIT-{interval}-LAST-EXTERNAL"
        self.bars = fixtures.make_bars(INSTR, 900, interval=interval)
        gone = {i for hole in HOLES for i in hole}
        for span in FILES:
            self.cat.write_bars([self.bars[i] for i in span if i not in gone])
        self.old = values([b for i, b in enumerate(self.bars) if i not in gone])
        self.full = values(self.bars)

    def fill(self, *holes: range) -> int:
        added = 0
        with catalog_ops.write_lock(self.root, timeout=5):
            cat = catalog_ops.open_catalog(self.root)
            for hole in holes or HOLES:
                added += catalog_ops.merge_bars(
                    self.root, cat, self.bt, [self.bars[i] for i in hole]
                )
        return added

    def rows(self) -> list[int]:
        return [catalog_ops.parquet_rows(f) or 0 for f in catalog_ops._parquet_files(self.sdir)]

    def inodes(self) -> dict[str, int]:
        return {f.name: f.stat().st_ino for f in catalog_ops._parquet_files(self.sdir)}

    def assert_clean(self) -> None:
        self.assertTrue(catalog_ops._disjoint(catalog_ops._parquet_files(self.sdir)))
        self.assertFalse((self.root / catalog_ops.RECOVERY_DIRNAME).exists())


class TestSplit(SplitCase):
    def test_several_holes_are_filled_for_every_candle_length(self) -> None:
        for interval in ("1-MINUTE", "5-MINUTE", "1-HOUR"):
            with self.subTest(interval=interval):
                if interval != self.interval:
                    self.make(interval)
                self.assertEqual(self.fill(), 18)
                self.assertEqual(self.read(), self.full)
                self.assertLessEqual(max(self.rows()), 2 * PART)
                self.assert_clean()

    def test_only_a_file_that_is_about_to_be_filled_is_split(self) -> None:
        before = self.inodes()
        with catalog_ops.write_lock(self.root, timeout=5):
            cat = catalog_ops.open_catalog(self.root)
            # candles that are there already, and candles after the end
            self.assertEqual(catalog_ops.merge_bars(self.root, cat, self.bt, self.bars[10:20]), 0)
            later = fixtures.make_bars(INSTR, 5, start_ns=int(self.bars[-1].ts_event))
            self.assertEqual(catalog_ops.merge_bars(self.root, cat, self.bt, later), 5)
        self.assertEqual({k: self.inodes()[k] for k in before}, before)
        self.fill(HOLES[0])
        self.assertEqual(self.inodes()[max(before)], before[max(before)])  # the other big file

    def _spoil_then_fill(self, spoil: Any, after: int = 1) -> None:
        before = self.inodes()
        done: list[bool] = []  # one entry per part written

        def hook(step: str) -> None:
            if step != "split_part_written":
                return
            done.append(True)
            if len(done) == after:
                base = self.root / catalog_ops.RECOVERY_DIRNAME
                spoil(next(base.glob(".building-split-*")))

        catalog_ops._FAULT = hook
        with self.assertRaisesRegex(catalog_ops.RewriteError, "same candles"):
            self.fill(HOLES[0])
        catalog_ops._FAULT = None
        self.assertEqual(self.inodes(), before)
        self.assertEqual(self.read(), self.old)
        self.assert_clean()

    def test_a_part_that_is_missing_leaves_the_old_file(self) -> None:
        # the second of them: the first and the last part are there, only a middle one is gone
        self._spoil_then_fill(lambda b: sorted(b.rglob("*.parquet"))[-1].unlink(), after=2)

    def test_a_part_with_other_values_leaves_the_old_file(self) -> None:
        def spoil(building: Path) -> None:
            part = next(building.rglob("*.parquet"))
            rows = catalog_ops.open_catalog(building).query(
                NautilusDataType.Bar, identifiers=[self.bt]
            )
            part.unlink()
            other = fixtures.make_bars(INSTR, len(rows), seed=99)  # same times, other prices
            catalog_ops.open_catalog(building).write_bars(other)

        self._spoil_then_fill(spoil)

    def test_an_interrupted_split_is_undone_without_reading_candles(self) -> None:
        for step, nth in (("split_old_removed", 1), ("split_part_moved", 2)):
            with self.subTest(step=step):
                self.dies(
                    lambda: catalog_ops.split_file(
                        self.root,
                        catalog_ops.open_catalog(self.root),
                        self.bt,
                        catalog_ops._parquet_files(self.sdir)[0],
                    ),
                    step,
                    nth,
                )
                with mock.patch.object(
                    catalog_ops, "_query_series", side_effect=AssertionError("candles were read")
                ):
                    catalog_ops.self_repair(self.root)
                self.assertEqual(self.read(), self.old)
                self.assertEqual(len(self.file_names()), 2)
                self.assert_clean()

    CHILD = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from platform_api import catalog_ops, downloader
from platform_worker import fixtures

root, at, way, interval = Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5]
catalog_ops.SPLIT_PART = downloader.PART_BARS = 100
instrument = fixtures.make_instrument("BTCUSDT")
bars = fixtures.make_bars(instrument, 900, interval=interval)
seen = [0]

def fault(step):
    seen[0] += 1
    if seen[0] == at:
        os._exit(9)

catalog_ops._FAULT = fault
if way == "download":
    downloader.write_symbol(root, instrument, str(bars[0].bar_type), bars[150:160])
else:
    with catalog_ops.write_lock(root):
        catalog_ops.merge_bars(root, catalog_ops.open_catalog(root), str(bars[0].bar_type), bars[150:160])
"""

    def child(self, at: int, way: str, interval: str) -> subprocess.CompletedProcess[bytes]:
        code = Path(self.tmp.name) / "child.py"
        code.write_text(self.CHILD, encoding="utf-8")
        package = str(Path(catalog_ops.__file__).parents[1])
        return subprocess.run(
            [sys.executable, str(code), package, str(self.root), str(at), way, interval],
            capture_output=True,
            timeout=120,
        )

    def test_the_process_ends_after_every_step(self) -> None:
        for way, interval in (
            ("merge", "1-MINUTE"),
            ("download", "1-MINUTE"),
            ("download", "5-MINUTE"),
            ("download", "1-HOUR"),
        ):
            with self.subTest(way=way, interval=interval):
                shutil.rmtree(self.root)
                self.cat = catalog_ops.open_catalog(self.root)
                self.cat.write_instruments([INSTR])
                self.make(interval)
                self.ends_after_every_step(way, interval)

    def ends_after_every_step(self, way: str, interval: str) -> None:
        pristine = {f.name: f.read_bytes() for f in catalog_ops._parquet_files(self.sdir)}
        filled = values([self.bars[i] for i in HOLES[0]])
        at = 0
        while True:
            at += 1
            for f in catalog_ops._parquet_files(self.sdir):
                f.unlink()
            for name, data in pristine.items():
                (self.sdir / name).write_bytes(data)
            run = self.child(at, way, interval)
            if run.returncode == 0:
                break
            self.assertEqual(run.returncode, 9, run.stderr.decode()[-800:])
            with self.subTest(step=at):
                catalog_ops._GOOD.clear()
                catalog_ops.self_repair(self.root)
                got = self.read()
                self.assertIn(got, (self.old, {**self.old, **filled}))
                self.assert_clean()
                self.fill()
                self.assertEqual(self.read(), self.full)
        self.assertGreater(at, 20)  # the split's own steps and the merge's


class TestTwoLocks(SplitCase):
    """
    A download writes the parts under a shared lock and only swaps them under the exclusive one.
    """

    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.object(downloader, "PART_BARS", PART)
        patch.start()
        self.addCleanup(patch.stop)

    def download(self, hole: range = HOLES[0]) -> int:
        bars = [self.bars[i] for i in hole]
        return downloader.write_symbol(self.root, INSTR, self.bt, bars)["bars_added"]

    def free(self, how: int) -> bool:
        with (self.root / ".write.lock").open("rb") as handle:
            try:
                fcntl.flock(handle, how | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(handle, fcntl.LOCK_UN)
            return True

    def filled(self, *holes: range) -> dict[int, tuple[str, ...]]:
        return {**self.old, **values([self.bars[i] for hole in holes for i in hole])}

    def once_between_the_locks(self, act: Any) -> list[str]:
        """
        Run `act` when the parts are ready and no lock is held; returns the steps passed afterwards.
        """
        after: list[str] = []

        def hook(step: str) -> None:
            if step != "split_prepared":
                after.append(step)
                return
            catalog_ops._FAULT = None
            self.assertEqual(len(list((self.root / ".recovery").glob(".ready-split-*"))), 1)
            act()
            catalog_ops._FAULT = hook

        catalog_ops._FAULT = hook
        return after

    def test_a_reader_gets_the_lock_while_the_parts_are_written(self) -> None:
        seen: dict[str, set[tuple[bool, bool]]] = {}

        def hook(step: str) -> None:
            seen.setdefault(step, set()).add((self.free(fcntl.LOCK_SH), self.free(fcntl.LOCK_EX)))

        catalog_ops._FAULT = hook
        self.assertEqual(self.download(), 10)
        for step in ("split_part_written", "split_checked", "split_synced"):
            self.assertEqual(seen[step], {(True, False)}, step)  # readers go on, writers wait
        self.assertEqual(seen["split_old_removed"], {(False, False)})
        self.assertEqual(self.read(), self.filled(HOLES[0]))
        self.assert_clean()

    def test_prepared_parts_are_swapped_in_and_not_written_again(self) -> None:
        ran: list[bool] = []
        after = self.once_between_the_locks(lambda: ran.append(True))
        self.assertEqual(self.download(), 10)
        self.assertEqual(ran, [True])
        self.assertIn("split_old_removed", after[after.index("split_checked") + 1 :])
        self.assertEqual(after.count("split_synced"), 1)
        self.assertEqual(self.read(), self.filled(HOLES[0]))
        self.assert_clean()

    def test_a_file_that_changes_between_the_locks_is_split_again(self) -> None:
        def other_writer() -> None:
            # fills a part of the hole without splitting: the same file, rewritten
            with mock.patch.object(catalog_ops, "SPLIT_PART", 100_000):
                self.assertEqual(self.fill(HOLES[0][:5]), 5)

        after = self.once_between_the_locks(other_writer)
        self.assertEqual(self.download(), 5)
        self.assertEqual(after.count("split_synced"), 2)  # prepared, and again under the lock
        self.assertEqual(self.read(), self.filled(HOLES[0]))
        # (the second old file is not touched and stays as it was)
        self.assertLessEqual(max(self.rows()[:-1]), 2 * PART)
        self.assert_clean()

    def test_a_file_that_another_writer_split_meanwhile(self) -> None:
        self.once_between_the_locks(lambda: self.fill(HOLES[0][:5]))
        self.assertEqual(self.download(), 5)
        self.assertEqual(self.read(), self.filled(HOLES[0]))
        self.assert_clean()

    def test_a_series_that_is_deleted_between_the_locks(self) -> None:
        self.once_between_the_locks(lambda: catalog_ops.delete_series(self.root, self.bt))
        self.assertEqual(self.download(), 10)
        self.assertEqual(self.read(), values([self.bars[i] for i in HOLES[0]]))
        self.assert_clean()

    def test_the_process_ends_before_the_swap(self) -> None:
        before = self.inodes()

        def hook(step: str) -> None:
            if step == "split_prepared":
                raise KeyboardInterrupt

        catalog_ops._FAULT = hook
        with mock.patch.object(downloader, "discard_splits"):  # nothing of it runs any more
            with self.assertRaises(KeyboardInterrupt):
                self.download()
        catalog_ops._FAULT = None

        def ready() -> list[Path]:
            return list((self.root / ".recovery").glob(".ready-split-*"))

        self.assertEqual(len(ready()), 1)
        with catalog_ops.write_lock(self.root, timeout=5):  # the repair of one series leaves them
            catalog_ops.restore_recoveries(self.root, catalog_ops.open_catalog(self.root), self.bt)
        self.assertEqual(len(ready()), 1)
        catalog_ops.self_repair(self.root)
        self.assertEqual(self.inodes(), before)
        self.assertEqual(self.read(), self.old)
        self.assert_clean()

    def test_a_disk_that_is_full_while_the_parts_are_written(self) -> None:
        before = self.inodes()
        written: list[bool] = []

        def hook(step: str) -> None:
            if step == "split_part_written":
                written.append(True)
                if len(written) == 2:
                    raise OSError(28, "No space left on device")

        catalog_ops._FAULT = hook
        with self.assertRaisesRegex(OSError, "No space left"):
            self.download()
        catalog_ops._FAULT = None
        self.assertEqual(self.inodes(), before)
        self.assertEqual(self.read(), self.old)
        self.assert_clean()


class TestRetentionWithLittleSpace(StoreCase):
    bt = "BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL"
    OLD = "ETHUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL"  # old as a whole: nothing to write

    def setUp(self) -> None:
        super().setUp()
        self.sec = fixtures.make_bars(INSTR, 400, interval="5-SECOND", source="INTERNAL")
        eth = fixtures.make_instrument("ETHUSDT")
        self.cat.write_bars(self.sec)
        self.cat.write_bars(fixtures.make_bars(eth, 100, interval="5-SECOND", source="INTERNAL"))
        self.now = int(self.sec[150].ts_event) + 86_400 * 10**9

    def old_left(self) -> list[Path]:
        return catalog_ops._parquet_files(catalog_ops.series_dir(self.root, self.OLD))

    def retention(self, free: int) -> Any:
        with mock.patch.object(
            catalog_ops.shutil, "disk_usage", return_value=Usage(10**12, 0, free)
        ):
            return recorder.apply_retention(self.root, 1, self.now)

    def test_old_second_candles_are_deleted_with_20_mb_free(self) -> None:
        result = self.retention(20 * 1024**2)
        self.assertEqual(result["series_trimmed"], 2)
        self.assertEqual(self.old_left(), [])
        self.assertEqual(self.read(), values(self.sec[150:]))

    def test_a_series_that_cannot_be_trimmed_does_not_stop_the_next_one(self) -> None:
        with self.assertRaisesRegex(catalog_ops.DiskFull, "the disk is full"):
            self.retention(0)
        self.assertEqual(self.old_left(), [])
        self.assertEqual(self.read(), values(self.sec))


class TestSpace(SplitCase):
    def tight(self, free: int = 1024) -> Any:
        return mock.patch.object(
            catalog_ops.shutil, "disk_usage", return_value=Usage(10**12, 0, free)
        )

    def refused(self, fn: Any) -> str:
        before = self.inodes()
        with self.tight(), self.assertRaises(catalog_ops.DiskFull) as caught:
            fn()
        self.assertEqual(self.inodes(), before)
        self.assertFalse((self.root / catalog_ops.RECOVERY_DIRNAME).exists())
        return str(caught.exception)

    def test_too_little_space_leaves_the_series_unchanged(self) -> None:
        message = self.refused(lambda: self.fill(HOLES[0]))
        self.assertRegex(message, r"0\.0\d GB are needed and 0\.00 GB are free")
        with mock.patch.object(catalog_ops, "SPLIT_PART", 100_000):
            self.refused(lambda: self.fill(HOLES[0]))  # a rewrite without a split
        self.refused(
            lambda: catalog_ops.consolidate_series(
                self.root, catalog_ops.open_catalog(self.root), self.bt
            )
        )

    def test_unknown_free_space_goes_on(self) -> None:
        with mock.patch.object(catalog_ops.shutil, "disk_usage", side_effect=OSError("?")):
            self.assertEqual(self.fill(HOLES[0]), 10)

    def test_a_disk_that_fills_meanwhile_says_that_a_restart_is_needed(self) -> None:
        full = OSError(28, "No space left on device")
        filled = values([self.bars[i] for i in HOLES[0]])
        # while the old file is split (nothing is filled in yet), and in a rewrite without a split
        for part, after in ((PART, self.old), (100_000, {**self.old, **filled})):
            with self.subTest(part=part):
                with (
                    mock.patch.object(catalog_ops, "SPLIT_PART", part),
                    mock.patch.object(catalog_ops, "_apply_rewrite", side_effect=full),
                    mock.patch.object(catalog_ops, "_verify_rewrite", side_effect=full),
                    self.assertRaisesRegex(
                        catalog_ops.DiskFull, "Your candles are safe.*restart Zevs"
                    ),
                ):
                    self.fill(HOLES[0])
                catalog_ops._APPLY_FAILED.clear()
                catalog_ops.self_repair(self.root)
                self.assertEqual(self.read(), after)
                self.assert_clean()


class TestJoining(SplitCase):
    def test_big_files_do_not_count_towards_joining(self) -> None:
        joined: list[bool] = []
        for i in range(9):  # nine files that are full, and then a small one
            self.cat.write_bars(
                fixtures.make_bars(
                    INSTR, PART, start_ns=int(self.bars[-1].ts_event) + i * PART * 60 * 10**9
                )
            )
        last = int(self.bars[-1].ts_event) + 9 * PART * 60 * 10**9
        with (
            mock.patch.object(downloader, "PART_BARS", PART),
            mock.patch.object(downloader, "consolidate_small", lambda *_: joined.append(True)),
        ):
            downloader.write_symbol(
                self.root, INSTR, self.bt, fixtures.make_bars(INSTR, 3, start_ns=last)
            )
        self.assertGreater(len(self.file_names()), 8)
        self.assertEqual(joined, [])


class TestMemory(unittest.TestCase):
    """
    Filling a hole in a file of a year of 1-minute candles, in a process of its own.
    """

    CHILD = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from platform_api import catalog_ops
from platform_worker import fixtures

mode, root = sys.argv[2], Path(sys.argv[3])
instrument = fixtures.make_instrument("BTCUSDT")
bars = fixtures.make_bars(instrument, 525_600 if mode == "make" else 263_000)
bt = str(bars[0].bar_type)
hole = bars[262_000:263_000]
with catalog_ops.write_lock(root):
    catalog = catalog_ops.open_catalog(root)
    if mode == "make":
        catalog.write_instruments([instrument])
        catalog.write_bars(bars[:262_000] + bars[263_000:])
    else:
        bars = None
        assert catalog_ops.merge_bars(root, catalog, bt, hole) == 1000
        # VmHWM: the peak of this process alone (ru_maxrss starts at the peak of the process that started it)
        status = Path("/proc/self/status").read_text()
        print(int(status.split("VmHWM:")[1].split()[0]) // 1024)
"""

    def test_a_year_old_file_is_filled_in_little_memory(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            code = Path(tmp) / "child.py"
            code.write_text(self.CHILD, encoding="utf-8")
            args = [sys.executable, str(code), str(Path(catalog_ops.__file__).parents[1])]
            for mode in ("make", "fill"):
                run = subprocess.run(
                    [*args, mode, str(Path(tmp) / "catalog")], capture_output=True, timeout=600
                )
                self.assertEqual(run.returncode, 0, run.stderr.decode()[-800:])
        peak = int(run.stdout.split()[-1])
        print(f"\nfilling a year file peaked at {peak} MB", file=sys.stderr)
        self.assertLess(peak, 650)
