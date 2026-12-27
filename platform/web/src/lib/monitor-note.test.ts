// Unit tests of the Monitor note (Patch D72). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import { MONITOR_NOTE_MAX, parseMonitorNote } from "./monitor-note.ts";

test("a text is the note, trimmed", () => {
  assert.equal(parseMonitorNote("  The Monitor's open positions differ from the paper account's.  "), "The Monitor's open positions differ from the paper account's.");
});

test("an absent, empty or odd value gives no note", () => {
  for (const raw of [undefined, null, "", "   ", 5, true, {}, ["x"]]) assert.equal(parseMonitorNote(raw), null);
});

test("a very long text is cut, not refused", () => {
  assert.equal(parseMonitorNote("x".repeat(MONITOR_NOTE_MAX + 50))?.length, MONITOR_NOTE_MAX);
});
