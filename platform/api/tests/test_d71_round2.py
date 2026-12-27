"""
Patch D71 round 2: what the review of round 1 asked for.

B1 the "good file" cache cannot grow, B2 "history is back" is decided from real bars, B3 a good
file is never moved because a check could not run; N1 leftover temp files, N2 one series applies
only its own recovery folder and a folder that cannot be applied is reported, N3 nothing is deleted
while a recovery is pending, N4 the engine's behaviour pins and the checks that were not covered,
N7 overlap check, N8 the repair swaps the union in, N9 the log is trimmed, plus a lock test with two
real processes.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from nautilus_trader.model import NautilusDataType

from platform_api import catalog_ops, recorder
from platform_worker import fixtures

from .helpers import FakeRedis, logged_in_env
from .test_d71_crash_safe_store import (
    BT,
    BT_5S,
    INSTR,
    Died,
    HalfConsolidation,
    StoreCase,
    make_recorder,
    values,
)

NS_MIN = 60_000_000_000


class TestGoodCache(StoreCase):
    def cached(self) -> int:
        return sum(len(v) for v in catalog_ops._GOOD.values())

    def test_the_cache_does_not_grow_with_the_flushes(self) -> None:
        # 50 one-bar flushes: consolidations remove files all the time
        from platform_api import downloader

        self.write_chunks(self.bars[:300], 100)
        more = fixtures.make_bars(INSTR, 50, start_ns=int(self.bars[299].ts_event) + NS_MIN)
        for bar in more:
            downloader.write_symbol(self.root, INSTR, self.bt, [bar])
        files = len(list((self.root / "data").rglob("*.parquet")))
        self.assertLessEqual(self.cached(), files)
        self.assertLessEqual(
            len(catalog_ops._GOOD), 3
        )  # the series folder and the instrument folder

    def test_a_folder_that_is_gone_is_forgotten(self) -> None:
        self.write_chunks(self.bars[:200], 100)
        catalog_ops.self_repair(self.root)
        self.assertGreater(self.cached(), 0)
        catalog_ops.delete_series(self.root, self.bt)
        catalog_ops.self_repair(self.root)
        self.assertFalse([k for k in catalog_ops._GOOD if k.endswith(self.bt)])

    def test_a_file_replaced_under_the_same_name_is_looked_at_again(self) -> None:
        self.write_chunks(self.bars[:300], 100)
        catalog_ops.self_repair(self.root)  # all three pass and are cached
        victim = catalog_ops._parquet_files(self.sdir)[1]
        victim.write_bytes(b"")  # the same name, new content
        with catalog_ops.write_lock(self.root):
            catalog_ops.restore_recoveries(self.root, self.cat, self.bt)
        self.assertEqual(len(list((self.root / ".broken").rglob(victim.name))), 1)


class TestHistoryBack(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_chunks(self.bars[:800], 100)  # eight files
        self.middle = catalog_ops._parquet_files(self.sdir)[3]
        self.middle.write_bytes(b"")
        catalog_ops.self_repair(self.root)

    def entry(self) -> dict[str, Any]:
        (e,) = catalog_ops.repair_notice(self.root)["quarantined"]
        return e

    def test_a_consolidation_over_the_hole_does_not_bring_the_history_back(self) -> None:
        from platform_api import downloader

        self.assertFalse(self.entry()["history_back"])
        more = fixtures.make_bars(INSTR, 10, start_ns=int(self.bars[799].ts_event) + NS_MIN)
        for bar in more:  # ten normal flushes; the series has now more than eight files
            downloader.write_symbol(self.root, INSTR, self.bt, [bar])
        with catalog_ops.write_lock(self.root):
            catalog_ops.consolidate_series(self.root, self.cat, self.bt)
        (only,) = self.file_names()
        span = catalog_ops._name_span(only)
        gap = catalog_ops._name_span(self.middle.name)
        assert span and gap and span[0] < gap[0] and span[1] > gap[1]  # the name spans the hole
        e = self.entry()
        self.assertFalse(e["history_back"], "the quarantined candles are still missing")
        self.assertEqual(e["span_start"], catalog_ops._iso(gap[0]))
        self.assertEqual(e["span_end"], catalog_ops._iso(gap[1]))

    def test_a_real_download_of_the_missing_bars_brings_it_back(self) -> None:
        self.assertFalse(self.entry()["history_back"])
        with catalog_ops.write_lock(self.root):
            catalog_ops.merge_bars(self.root, self.cat, self.bt, self.bars[300:400])
        self.assertTrue(self.entry()["history_back"])

    def test_most_but_not_all_of_the_bars_is_not_enough(self) -> None:
        with catalog_ops.write_lock(self.root):
            catalog_ops.merge_bars(self.root, self.cat, self.bt, self.bars[300:390])
        self.assertFalse(self.entry()["history_back"])

    def test_an_unknown_span_is_never_hidden(self) -> None:
        self.assertFalse(catalog_ops._history_back(self.root, BT, None))
        self.assertFalse(catalog_ops._history_back(self.root, None, [1, 2]))
        # a file whose name does not parse: no span in the log entry
        folder = self.sdir
        odd = folder / "not-a-span.parquet"
        odd.write_bytes(b"")
        with catalog_ops.write_lock(self.root):
            catalog_ops.restore_recoveries(self.root, self.cat, self.bt)
        entries = catalog_ops.repair_notice(self.root)["quarantined"]
        mine = [e for e in entries if e["file"] == "not-a-span.parquet"]
        self.assertEqual(len(mine), 1)
        self.assertIsNone(mine[0]["span_start"])
        self.assertFalse(mine[0]["history_back"])

    def test_a_new_file_at_the_end_does_not_start_a_new_count(self) -> None:
        from platform_api import downloader

        self.entry()
        more = fixtures.make_bars(INSTR, 3, start_ns=int(self.bars[799].ts_event) + NS_MIN)
        downloader.write_symbol(self.root, INSTR, self.bt, more)
        with mock.patch.object(catalog_ops, "_bars_between", side_effect=AssertionError("asked")):
            self.assertFalse(self.entry()["history_back"])

    def test_the_answer_is_kept_until_the_files_change(self) -> None:
        self.entry()
        with mock.patch.object(catalog_ops, "_bars_between", side_effect=AssertionError("asked")):
            self.entry()  # same files: no new query


class TestCheckThatCannotRun(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_chunks(self.bars[:300], 100)
        self.before = self.read()

    def repair(self) -> None:
        catalog_ops._GOOD.clear()
        catalog_ops.repair_series(self.root, self.bt)

    def assert_nothing_moved(self) -> None:
        self.assertFalse((self.root / ".broken").exists())
        self.assertEqual(self.read(), self.before)

    def test_a_scratch_folder_that_cannot_be_made_keeps_every_file(self) -> None:
        real_mkdir = Path.mkdir

        def mkdir(path: Path, *a: Any, **k: Any) -> None:
            if ".probe-" in str(path):
                raise OSError(errno.ENOSPC, "no space")
            real_mkdir(path, *a, **k)

        with mock.patch.object(Path, "mkdir", mkdir):
            self.repair()
        self.assert_nothing_moved()

    def test_a_plain_file_where_the_recovery_folder_should_be_keeps_every_file(self) -> None:
        (self.root / ".recovery").write_text("in the way")
        self.repair()
        self.assert_nothing_moved()

    def test_a_link_and_a_copy_that_both_fail_keep_every_file(self) -> None:
        with (
            mock.patch.object(catalog_ops.os, "link", side_effect=OSError(errno.EMFILE, "files")),
            mock.patch.object(
                catalog_ops.shutil, "copyfile", side_effect=OSError(errno.ENOSPC, "x")
            ),
        ):
            self.repair()
        self.assert_nothing_moved()

    def _with_engine_error(self, error: BaseException) -> None:
        real = catalog_ops.open_catalog

        class Broken:
            def query(self, *a: Any, **k: Any) -> Any:
                raise error

        def fake(path: Any) -> Any:
            return Broken() if ".probe-" in str(path) else real(path)

        with mock.patch.object(catalog_ops, "open_catalog", fake):
            self.repair()

    def test_a_full_disk_or_too_many_files_is_not_damage(self) -> None:
        for code in (errno.ENOSPC, errno.EMFILE, errno.ENOMEM):
            with self.subTest(errno=code):
                self._with_engine_error(OSError(code, "system"))
                self.assert_nothing_moved()

    def test_running_out_of_memory_is_not_damage(self) -> None:
        self._with_engine_error(MemoryError())
        self.assert_nothing_moved()

    def test_a_data_error_of_the_engine_is_damage(self) -> None:
        self._with_engine_error(OSError("Query failed: Schema error"))  # no errno: a data error
        self.assertEqual(len(list((self.root / ".broken").rglob("*.parquet"))), 3)


class TestLeftoverTempFile(StoreCase):
    def test_a_killed_engine_write_leaves_nothing_in_the_series_folder(self) -> None:
        self.write_chunks(self.bars[:200], 100)
        before = self.read()
        (good, _) = catalog_ops._parquet_files(self.sdir)
        leftover = self.sdir / (good.name + "#1")
        leftover.write_bytes(good.read_bytes()[:500])  # what a killed write leaves
        catalog_ops._GOOD.clear()
        catalog_ops.self_repair(self.root)
        self.assertFalse(leftover.exists())
        (kept,) = (self.root / ".broken").rglob(leftover.name)
        self.assertEqual(kept.stat().st_size, 500)
        self.assertEqual(self.read(), before)
        # a leftover is not a damaged candle file: the owner is not told to download again
        self.assertEqual(catalog_ops.repair_notice(self.root)["quarantined"], [])

    def test_a_flush_cleans_it_too(self) -> None:
        from platform_api import downloader

        self.write_chunks(self.bars[:100], 100)
        (good,) = catalog_ops._parquet_files(self.sdir)
        (self.sdir / (good.name + "#2")).write_bytes(b"x" * 10)
        downloader.write_symbol(self.root, INSTR, self.bt, self.bars[100:105])
        self.assertFalse([n for n in os.listdir(self.sdir) if "#" in n])


class TestRecoveryFolders(StoreCase):
    """
    N2 and N3: a series looks at its own recovery folder only, and a folder that cannot be applied is
    reported and blocks a delete.
    """

    OTHER = "BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL"

    def setUp(self) -> None:
        super().setUp()
        self.other_bars = fixtures.make_bars(INSTR, 400, interval="5-MINUTE")
        self.write_chunks(self.bars[:400], 100)
        self.cat.write_bars(self.other_bars[:200])
        self.cat.write_bars(self.other_bars[200:])
        for bt in (self.bt, self.OTHER):
            self.leave_recovery(bt)

    def leave_recovery(self, bt: str) -> None:
        catalog_ops._FAULT = lambda step: (
            (_ for _ in ()).throw(Died()) if step == "engine_done" else None
        )
        try:
            with self.assertRaises(Died), catalog_ops.write_lock(self.root):
                catalog_ops.consolidate_series(self.root, self.cat, bt)
        finally:
            catalog_ops._FAULT = None

    def folders(self) -> list[str]:
        return sorted(p.name for p in (self.root / ".recovery").glob("rewrite-*"))

    def test_a_series_applies_only_its_own_folder(self) -> None:
        self.assertEqual(len(self.folders()), 2)
        with catalog_ops.write_lock(self.root):
            catalog_ops.restore_recoveries(self.root, self.cat, self.bt)
        left = catalog_ops._open_recoveries(self.root)
        self.assertEqual(list(left.values()), [self.OTHER])
        with catalog_ops.write_lock(self.root):
            catalog_ops.restore_recoveries(self.root, self.cat)  # start-up: all of them
        self.assertFalse((self.root / ".recovery").exists())

    def damage_copy(self, bt: str) -> None:
        folder = next(
            p
            for p in (self.root / ".recovery").glob("rewrite-*")
            if catalog_ops._open_recoveries(self.root)[p.name] == bt
        )
        link = next((folder / "old").rglob("*.parquet"))
        link.unlink()
        link.write_bytes(b"")  # the copy is damaged; the live series is still whole

    def test_a_folder_that_cannot_be_applied_is_reported_and_not_retried_at_once(self) -> None:
        self.damage_copy(self.bt)
        calls: list[str] = []
        real = catalog_ops._apply_rewrite

        def spy(root: Path, cat: Any, folder: Path) -> int:
            calls.append(folder.name)
            return real(root, cat, folder)

        with mock.patch.object(catalog_ops, "_apply_rewrite", spy):
            with catalog_ops.write_lock(self.root):
                catalog_ops.restore_recoveries(self.root, self.cat, self.bt)
                catalog_ops.restore_recoveries(self.root, self.cat, self.bt)
        self.assertEqual(len(calls), 1, "a failed folder is not tried again within minutes")
        self.assertTrue(catalog_ops.recovery_pending(self.root, self.bt))
        notice = catalog_ops.repair_notice(self.root)
        (failed,) = notice["recovery_failed"]
        self.assertEqual(failed["series"], self.bt)
        self.assertEqual(len(catalog_ops.read_journal(self.root)), 1)  # written once
        status = json.loads(json.dumps(make_recorder(self.root).status()))
        self.assertEqual(status["recovery_failed"][0]["series"], self.bt)
        self.assertEqual(self.read(), values(self.bars[:400]))  # the live series is untouched

    def test_delete_is_refused_while_a_recovery_is_pending(self) -> None:
        self.damage_copy(self.bt)
        with self.assertRaises(catalog_ops.RecoveryPending):
            catalog_ops.delete_series(self.root, self.bt)
        self.assertEqual(self.read(), values(self.bars[:400]))  # nothing was deleted
        # the other series is not blocked
        self.assertEqual(catalog_ops.delete_series(self.root, self.OTHER)["rows"], 400)

    def test_the_retention_skips_a_series_with_a_pending_recovery(self) -> None:
        catalog_ops.delete_series(self.root, self.OTHER)
        shutil.rmtree(self.root / ".recovery")
        sec = fixtures.make_bars(INSTR, 400, interval="5-SECOND", source="INTERNAL")
        self.cat.write_bars(sec[:200])
        self.cat.write_bars(sec[200:])
        self.leave_recovery(BT_5S)
        self.damage_copy(BT_5S)
        result = recorder.apply_retention(self.root, 1, int(sec[300].ts_event) + 86_400 * 10**9)
        self.assertEqual(result["deleted_rows"], 0)
        got = catalog_ops.open_catalog(self.root).query(NautilusDataType.Bar, identifiers=[BT_5S])
        self.assertEqual(len(got), 400)

    def test_the_api_refuses_the_delete_with_a_plain_answer(self) -> None:
        env = logged_in_env(redis=FakeRedis())
        self.addCleanup(env.close)
        root = env.config.catalog_dir
        cat = catalog_ops.open_catalog(root)
        cat.write_instruments([INSTR])
        cat.write_bars(self.bars[:100])
        cat.write_bars(self.bars[100:200])
        catalog_ops._FAULT = lambda step: (
            (_ for _ in ()).throw(Died()) if step == "engine_done" else None
        )
        try:
            with self.assertRaises(Died), catalog_ops.write_lock(root):
                catalog_ops.consolidate_series(root, cat, BT)
        finally:
            catalog_ops._FAULT = None
        folder = next((root / ".recovery").glob("rewrite-*"))
        link = next((folder / "old").rglob("*.parquet"))
        link.unlink()
        link.write_bytes(b"")
        r = env.client.request("DELETE", f"/api/data/catalog/{BT}", headers=env.mh)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "recovery_pending")


class ShortConsolidation(HalfConsolidation):
    """
    The engine "succeeds" and leaves a complete, valid file that is missing bars: the last old file
    is gone before the real consolidation runs.
    """

    def consolidate_data(self, *args: Any, **kw: Any) -> None:
        catalog_ops._parquet_files(self.case.sdir)[-1].unlink()
        self.real.consolidate_data(*args, **kw)

    def __init__(self, real: Any, case: StoreCase) -> None:
        self.real, self.case = real, case


class TestVerification(StoreCase):
    def test_a_complete_file_that_is_missing_bars_is_refused_and_put_back(self) -> None:
        self.write_chunks(self.bars[:900], 90)
        engine = ShortConsolidation(self.cat, self)
        with self.assertRaises(catalog_ops.RewriteError):
            with catalog_ops.write_lock(self.root):
                catalog_ops.consolidate_series(self.root, engine, self.bt)
        self.assertEqual(self.read(), values(self.bars[:900]))
        self.assertFalse((self.root / ".recovery").exists())

    def test_a_deletion_on_purpose_is_accepted_through_the_slow_path(self) -> None:
        # the count the caller expects is off by one, so the footers do not add up and the bar-level
        # check runs; it must know which bars were to go (`keep`)
        sec = fixtures.make_bars(INSTR, 400, interval="5-SECOND", source="INTERNAL")
        self.bt = BT_5S
        self.write_chunks(sec, 100)
        cut = int(sec[150].ts_event)
        with catalog_ops.write_lock(self.root):
            catalog_ops.trim_series(self.root, self.cat, BT_5S, int(sec[0].ts_event), cut - 1, 149)
        self.assertEqual(self.read(), values(sec[150:]))
        self.assertFalse((self.root / ".recovery").exists())

    def test_overlapping_files_after_the_engine_call_are_refused(self) -> None:
        self.write_chunks(self.bars[:900], 90)

        class Overlap(HalfConsolidation):
            def __init__(inner, real: Any, case: StoreCase) -> None:
                inner.real, inner.case = real, case

            def consolidate_data(inner, *a: Any, **k: Any) -> None:
                inner.real.consolidate_data(*a, **k)
                (combined,) = catalog_ops._parquet_files(inner.case.sdir)
                first, last = catalog_ops._name_span(combined.name) or (0, 0)

                def stamp(ns: int) -> str:
                    t = time.gmtime(ns // 10**9)
                    return time.strftime("%Y-%m-%dT%H-%M-%S", t) + f"-{ns % 10**9:09d}Z"

                twin = combined.with_name(f"{stamp(first + NS_MIN)}_{stamp(last)}.parquet")
                shutil.copyfile(combined, twin)

        with self.assertRaises(catalog_ops.RewriteError):
            with catalog_ops.write_lock(self.root):
                catalog_ops.consolidate_series(self.root, Overlap(self.cat, self), self.bt)
        self.assertEqual(self.read(), values(self.bars[:900]))

    def test_files_that_overlap_by_name_are_refused_even_when_no_bar_repeats(self) -> None:
        # a stray file with bars of its own whose name overlaps the combined file: the counts and
        # the bars are fine, only the name check can see it
        self.write_chunks(self.bars[:900], 90)
        extra = fixtures.make_bars(INSTR, 10, start_ns=int(self.bars[899].ts_event) + NS_MIN)
        stage = Path(self.tmp.name) / "stage"
        catalog_ops.open_catalog(stage).write_bars(extra)
        (stray,) = catalog_ops._parquet_files(catalog_ops.series_dir(stage, self.bt))
        case = self

        class Stray(HalfConsolidation):
            def __init__(inner, real: Any) -> None:
                inner.real = real

            def consolidate_data(inner, *a: Any, **k: Any) -> None:
                inner.real.consolidate_data(*a, **k)
                (combined,) = catalog_ops._parquet_files(case.sdir)
                last = (catalog_ops._name_span(combined.name) or (0, 0))[1]
                stamp = (
                    time.strftime("%Y-%m-%dT%H-%M-%S", time.gmtime(last // 10**9))
                    + f"-{last % 10**9:09d}Z"
                )
                shutil.copyfile(
                    stray, case.sdir / f"{stamp}_{stamp}.parquet"
                )  # starts where it ends

        with self.assertRaises(catalog_ops.RewriteError):
            with catalog_ops.write_lock(self.root):
                catalog_ops.consolidate_series(self.root, Stray(self.cat), self.bt)
        # the repair keeps everything readable: the old bars and the stray file's bars
        self.assertEqual(self.read(), values(self.bars[:900]) | values(extra))


class TestEnginePins(StoreCase):
    """
    The recovery copy relies on the engine never changing an old file's bytes. Pins beyond the
    consolidation of round 1.
    """

    def links(self) -> dict[str, tuple[int, bytes]]:
        out = {}
        folder = Path(self.tmp.name) / "links"
        folder.mkdir(exist_ok=True)
        for f in catalog_ops._parquet_files(self.sdir):
            os.link(f, folder / f.name)
            out[f.name] = (f.stat().st_ino, f.read_bytes())
        self.link_dir = folder
        return out

    def unchanged(self, old: dict[str, tuple[int, bytes]]) -> None:
        for name, (ino, data) in old.items():
            self.assertEqual((self.link_dir / name).read_bytes(), data, name)
            self.assertEqual((self.link_dir / name).stat().st_ino, ino)

    def test_delete_data_range_on_a_straddling_file(self) -> None:
        self.write_chunks(self.bars[:400], 100)
        old = self.links()
        cut = int(self.bars[150].ts_event)
        self.cat.delete_data_range(NautilusDataType.Bar, self.bt, int(self.bars[0].ts_event), cut)
        self.unchanged(old)
        self.assertEqual(len(self.read()), 400 - 151)

    def test_write_bars_that_overlap_are_refused_and_change_nothing(self) -> None:
        self.write_chunks(self.bars[:300], 100)
        old = self.links()
        with self.assertRaises(OSError):
            self.cat.write_bars(self.bars[50:150])
        self.cat.write_bars(self.bars[:100])  # the identical range is skipped
        self.unchanged(old)


class TestRepairSwap(StoreCase):
    def test_the_series_is_untouched_until_the_union_is_ready(self) -> None:
        self.write_chunks(self.bars[:900], 90)
        engine = HalfConsolidation(
            self.cat, self, "full", 0
        )  # new file complete, old ones still there
        with self.assertRaises(Died):
            self.run_locked(lambda: self.consolidate(engine))
        seen: dict[str, Any] = {}

        def hook(step: str) -> None:
            if (
                step == "repair_written"
            ):  # the union is complete beside the series; nothing moved yet
                seen["live"] = [f.name for f in catalog_ops._parquet_files(self.sdir)]
            if step == "repair_held":
                seen["empty"] = catalog_ops._parquet_files(self.sdir) == []
            if step == "repair_swapped":
                seen["after"] = len(catalog_ops._parquet_files(self.sdir))

        catalog_ops._FAULT = hook
        try:
            catalog_ops.self_repair(self.root)
        finally:
            catalog_ops._FAULT = None
        self.assertEqual(len(seen["live"]), 11)  # nothing moved yet: ten old files and the new one
        self.assertTrue(seen["empty"])  # only between the move and the rename: no work in between
        self.assertEqual(seen["after"], 1)
        self.assertEqual(self.read(), values(self.bars[:900]))

    def test_a_death_at_every_step_of_the_repair_loses_nothing(self) -> None:
        for step in (
            "repair_written",
            "repair_held",
            "repair_swapped",
            "repair_synced",
            "recovery_retired",
        ):
            with self.subTest(step=step):
                shutil.rmtree(self.root, ignore_errors=True)
                self.cat = catalog_ops.open_catalog(self.root)
                self.cat.write_instruments([INSTR])
                self.write_chunks(self.bars[:900], 90)
                catalog_ops._GOOD.clear()
                engine = HalfConsolidation(self.cat, self, "empty", 10)
                with self.assertRaises(Died):
                    self.run_locked(lambda e=engine: self.consolidate(e))
                self.die_at(step)
                with self.assertRaises(Died):
                    catalog_ops.self_repair(self.root)
                catalog_ops._FAULT = None
                # whatever the state, no bar is gone from live + recovery; the next repair finishes
                self.repaired_equals(values(self.bars[:900]), step)


class TestJournalTrim(StoreCase):
    def test_old_entries_go_young_ones_stay(self) -> None:
        log = self.root / catalog_ops.JOURNAL_NAME
        now = time.time()
        lines = [
            {"ts": now - 10 * 86400, "kind": "recovery", "series": "old"},
            {"ts": now - 6.9 * 86400, "kind": "recovery", "series": "young1"},
            {"ts": now - 60, "kind": "recovery", "series": "young2"},
        ]
        log.write_text("".join(json.dumps(x) + "\n" for x in lines))
        catalog_ops._journal_add(self.root, kind="recovery", series="new")
        kept = [json.loads(line)["series"] for line in log.read_text().splitlines()]
        self.assertEqual(kept, ["young1", "young2", "new"])
        self.assertFalse(log.with_name(log.name + ".tmp").exists())


LOCK_CHILD = """
import sys
sys.path.insert(0, sys.argv[1])
from platform_api import catalog_ops
with catalog_ops.write_lock(sys.argv[2]):
    print("locked", flush=True)
    sys.stdin.readline()
print("released", flush=True)
"""


class TestTwoProcesses(StoreCase):
    def test_the_write_lock_holds_across_processes(self) -> None:
        script = Path(self.tmp.name) / "child.py"
        script.write_text(LOCK_CHILD, encoding="utf-8")
        self.root.mkdir(exist_ok=True)
        child = subprocess.Popen(
            [
                sys.executable,
                str(script),
                str(Path(catalog_ops.__file__).parents[1]),
                str(self.root),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert child.stdout is not None and child.stdin is not None
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaises(TimeoutError):  # another process holds it
                with catalog_ops.write_lock(self.root, timeout=1.0):
                    pass
            # a flush of the recorder waits for the lock too and fails the same way
            rec = make_recorder(self.root)
            rec.buffers[self.bt] = self.bars[:5]
            with mock.patch.object(catalog_ops.time, "monotonic", side_effect=[0.0, 1e9, 2e9]):
                self.assertEqual(rec.flush(force=True), 0)
            child.stdin.write("go\n")
            child.stdin.flush()
            self.assertEqual(child.stdout.readline().strip(), "released")
            with catalog_ops.write_lock(self.root, timeout=5.0):  # now it is free
                pass
        finally:
            child.kill()
            child.wait()


class TestNoticeFields(StoreCase):
    def test_the_status_names_the_span_and_has_the_new_list(self) -> None:
        self.write_chunks(self.bars[:200], 100)
        first = catalog_ops._parquet_files(self.sdir)[0]
        span = catalog_ops._name_span(first.name)
        first.write_bytes(b"")
        catalog_ops.self_repair(self.root)
        status = json.loads(json.dumps(make_recorder(self.root).status()))
        (q,) = status["quarantined"]
        assert span
        self.assertEqual(
            (q["span_start"], q["span_end"]), (catalog_ops._iso(span[0]), catalog_ops._iso(span[1]))
        )
        self.assertEqual(status["recovery_failed"], [])


if __name__ == "__main__":
    unittest.main()
