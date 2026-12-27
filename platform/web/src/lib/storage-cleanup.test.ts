// Unit tests of the pure logic of the Settings "Storage" block (Patch D81). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  KEPT_GROUPS,
  KEPT_TEXT,
  REMOVE_GROUPS,
  REMOVE_TEXT,
  STORAGE_NOTE,
  allTicked,
  chosenGroups,
  chosenTotals,
  cleanupDisabledReason,
  PLAN_CHANGED_NOTE,
  REMOVED_BACKTEST_NOTE,
  confirmLabel,
  expectedOf,
  formatCount,
  formatSize,
  isStorageDoc,
  progressOf,
  resultLine,
  toggleGroup,
  type GroupInfo,
  type RemoveGroup,
  type StorageDoc,
} from "./storage-cleanup.ts";

const g = (count: number, bytes: number, kind: "remove" | "kept" = "remove"): GroupInfo => ({ kind, count, bytes, trace_bytes: 0 });

const doc = (over: Partial<Record<string, GroupInfo>> = {}, cleanup: StorageDoc["cleanup"] = { state: "idle" }): StorageDoc => ({
  totals: { backtests: 9000, bytes: 8 * 1024 ** 3, trace_bytes: 5 * 1024 ** 3 },
  groups: {
    deleted_strategies: g(1200, 3 * 1024 ** 3),
    stuck: g(7, 0),
    orphan_files: g(0, 0),
    ...Object.fromEntries(KEPT_GROUPS.map((k) => [k, g(10, 1024, "kept")])),
    ...over,
  } as Record<string, GroupInfo>,
  cleanup,
});

test("counts have thousands separators and sizes are plain", () => {
  assert.equal(formatCount(4000), "4,000");
  assert.equal(formatCount(0), "0");
  assert.equal(formatSize(3 * 1024 ** 3), "3.00 GB");
  assert.equal(formatSize(812 * 1024 ** 2), "812 MB");
  assert.equal(formatSize(3 * 1024), "3 KB");
  assert.equal(formatSize(0), "0 B");
  assert.equal(formatSize(null), "—");
  assert.equal(formatSize(-1), "—");
});

test("the three removable groups and five kept groups all have a title and a reason", () => {
  assert.deepEqual([...REMOVE_GROUPS], ["deleted_strategies", "stuck", "orphan_files"]);
  assert.equal(KEPT_GROUPS.length, 5);
  for (const k of REMOVE_GROUPS) assert.ok(REMOVE_TEXT[k].title && REMOVE_TEXT[k].why, k);
  for (const k of KEPT_GROUPS) assert.ok(KEPT_TEXT[k].title && KEPT_TEXT[k].why, k);
});

test("every text is plain: no em dash and no jargon words", () => {
  const all = [...REMOVE_GROUPS.map((k) => REMOVE_TEXT[k]), ...KEPT_GROUPS.map((k) => KEPT_TEXT[k])].flatMap((t) => [t.title, t.why]);
  all.push(STORAGE_NOTE);
  for (const text of all) {
    assert.ok(!text.includes("—"), text);
    assert.ok(!/orphan|comparison_key|SQLite|row/i.test(text.replace("Comparisons with live trading", "")), text);
  }
});

test("the first view has all four groups ticked, and a click toggles one", () => {
  const t = allTicked();
  assert.deepEqual([...t].sort(), [...REMOVE_GROUPS].sort());
  const off = toggleGroup(t, "stuck");
  assert.equal(off.has("stuck"), false);
  assert.equal(t.has("stuck"), true); // the old set is not changed
  assert.equal(toggleGroup(off, "stuck").has("stuck"), true);
});

test("the request names the ticked groups that have something in them, in the API's order", () => {
  const d = doc();
  assert.deepEqual(chosenGroups(d, allTicked()), ["deleted_strategies", "stuck"]);
  assert.deepEqual(chosenGroups(d, new Set<RemoveGroup>(["stuck", "deleted_strategies"])), ["deleted_strategies", "stuck"]);
  assert.deepEqual(chosenGroups(d, new Set<RemoveGroup>()), []);
});

test("the total counts only what is ticked", () => {
  const d = doc();
  assert.deepEqual(chosenTotals(d, allTicked()), { count: 1200 + 7, leftover: 0, bytes: 3 * 1024 ** 3 });
  assert.deepEqual(chosenTotals(d, new Set<RemoveGroup>(["deleted_strategies"])), { count: 1200, leftover: 0, bytes: 3 * 1024 ** 3 });
  assert.deepEqual(chosenTotals(d, new Set<RemoveGroup>(["orphan_files"])), { count: 0, leftover: 0, bytes: 0 });
});

test("the confirming button names the number", () => {
  assert.equal(confirmLabel(4000), "Delete 4,000 backtests");
  assert.equal(confirmLabel(1), "Delete 1 backtest");
  assert.equal(confirmLabel(1200 + 7), "Delete 1,207 backtests");
});

test("the button is off, with a reason, when there is nothing to do", () => {
  assert.equal(cleanupDisabledReason(doc(), allTicked()), null);
  const empty = doc({ deleted_strategies: g(0, 0), stuck: g(0, 0), orphan_files: g(0, 0) });
  assert.equal(cleanupDisabledReason(empty, allTicked()), "There is nothing to clean up.");
  assert.equal(cleanupDisabledReason(doc(), new Set<RemoveGroup>()), "Tick a group that has something in it.");
  assert.equal(cleanupDisabledReason(doc(), new Set<RemoveGroup>(["orphan_files"])), "Tick a group that has something in it.");
  assert.equal(cleanupDisabledReason(doc({}, { state: "running", total: 10, removed: 2 }), allTicked()), "A cleanup is running.");
});

test("the progress says removed so far of the total", () => {
  assert.deepEqual(progressOf({ state: "running", total: null, removed: 0 }), { text: "Making the list…", fraction: null });
  assert.deepEqual(progressOf({ state: "running", total: 4000, removed: 600 }), { text: "Removed 600 of 4,000", fraction: 600 / 4000 });
  assert.deepEqual(progressOf({ state: "running", total: 0, removed: 0 }), { text: "Nothing to remove.", fraction: 1 });
  assert.equal(progressOf({ state: "running", total: 10, removed: 99 }).fraction, 1);
});

test("what a finished cleanup says", () => {
  assert.equal(resultLine({ state: "done", removed: 4000, bytes_freed: 4.5 * 1024 ** 3, failures: 0 }), "Removed 4,000 backtests and freed 4.50 GB.");
  assert.equal(resultLine({ state: "done", removed: 1, bytes_freed: 2048, failures: 0 }), "Removed 1 backtest and freed 2 KB.");
  assert.match(resultLine({ state: "done", removed: 5, bytes_freed: 100, failures: 2 }), /2 could not be removed\. They stay and the next cleanup tries again\.$/);
  assert.match(resultLine({ state: "failed", removed: 5, bytes_freed: 100 }), /stopped with an error after removing 5 backtests/);
});

test("the honest note says what stays", () => {
  assert.match(STORAGE_NOTE, /frees space inside the lab's storage/);
  assert.match(STORAGE_NOTE, /A removed backtest cannot be opened again/);
});

test("a document from an older or broken API is not accepted", () => {
  assert.equal(isStorageDoc(doc()), true);
  assert.equal(isStorageDoc(null), false);
  assert.equal(isStorageDoc({}), false);
  assert.equal(isStorageDoc({ totals: { backtests: 1, bytes: 1 }, groups: {} }), false);
});

test("leftover files are counted apart from backtests, in the total and on the button", () => {
  const d = doc({ orphan_files: g(4, 70) });
  assert.deepEqual(chosenTotals(d, allTicked()), { count: 1200 + 7, leftover: 4, bytes: 3 * 1024 ** 3 + 70 });
  assert.equal(confirmLabel(4007, 4), "Delete 4,007 backtests");
  assert.equal(confirmLabel(0, 4), "Delete 4 leftover files");
  assert.equal(confirmLabel(0, 1), "Delete 1 leftover file");
  assert.equal(confirmLabel(0, 0), "Delete 0 backtests");
});

test("only leftover files can be cleaned up when nothing else is there", () => {
  const only = doc({ deleted_strategies: g(0, 0), stuck: g(0, 0), orphan_files: g(3, 30) });
  assert.equal(cleanupDisabledReason(only, allTicked()), null);
});

test("the request carries the counts the page showed, one for every group it asks for", () => {
  const d = doc();
  assert.deepEqual(expectedOf(d, ["deleted_strategies", "stuck"]), { deleted_strategies: 1200, stuck: 7 });
  assert.deepEqual(expectedOf(d, []), {});
});

test("the note for a gone backtest and the note after a refused start are plain and honest", () => {
  assert.equal(REMOVED_BACKTEST_NOTE, "This backtest is no longer stored. A cleanup or a delete removed it.");
  assert.match(PLAN_CHANGED_NOTE, /nothing was removed/);
  assert.match(PLAN_CHANGED_NOTE, /confirm again/);
});

test("the words never name a product of another company", () => {
  const all = [...REMOVE_GROUPS.map((k) => REMOVE_TEXT[k]), ...KEPT_GROUPS.map((k) => KEPT_TEXT[k])].flatMap((t) => [t.title, t.why]);
  for (const text of [...all, STORAGE_NOTE, REMOVED_BACKTEST_NOTE, PLAN_CHANGED_NOTE]) assert.ok(!/claude/i.test(text), text);
});
