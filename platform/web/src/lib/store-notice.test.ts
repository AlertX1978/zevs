import assert from "node:assert/strict";
import { test } from "node:test";
import { seriesLabel, shortUtc, storeNotices, type RecorderStatus } from "./store-notice.ts";

const BT = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL";
const base = (over: Partial<RecorderStatus> = {}): RecorderStatus => ({
  alive: true,
  ts: 1,
  bars_written_total: 0,
  last_flush: null,
  last_error: null,
  streams: [],
  bar_types: {},
  ...over,
});
const q = (over: Record<string, unknown> = {}) => ({ time: "2026-11-23T11:00:34Z", series: BT, file: "a.parquet", reason: "the file is empty (0 bytes)", bytes: 0, kept_in: ".broken/x/a.parquet", history_back: false, ...over });

test("series are named the way people say them", () => {
  assert.equal(seriesLabel(BT), "BTCUSDT-LINEAR 1-MINUTE");
  assert.equal(seriesLabel("XRPUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL"), "XRPUSDT-LINEAR 5-MINUTE");
  assert.equal(seriesLabel(null), "a candle file");
  assert.equal(shortUtc("2026-11-23T11:00:34Z"), "2026-11-23 11:00 UTC");
});

test("nothing is said when nothing is wrong, or when there is no recorder", () => {
  assert.deepEqual(storeNotices(null), []);
  assert.deepEqual(storeNotices(base()), []);
  assert.deepEqual(storeNotices(base({ quarantined: [], flush_failing: [], recovered: [] })), []);
});

test("a quarantined file names the series and tells the owner to download again", () => {
  const n = storeNotices(base({ quarantined: [q()] }));
  assert.equal(n.length, 1);
  assert.equal(n[0].kind, "bad");
  assert.match(n[0].title, /Download the history again for these series/);
  assert.deepEqual(n[0].lines, ["BTCUSDT-LINEAR 1-MINUTE: a damaged file was moved aside at 2026-11-23 11:00 UTC."]);
  const w = storeNotices(base({ quarantined: [q({ span_start: "2026-08-09T18:01:00Z", span_end: "2026-11-23T11:00:00Z" })] }));
  assert.equal(w[0].lines[0], "BTCUSDT-LINEAR 1-MINUTE: a damaged file was moved aside at 2026-11-23 11:00 UTC; it held candles from 2026-08-09 18:01 UTC to 2026-11-23 11:00 UTC.");
});

test("a quarantined file whose history is back is not listed", () => {
  assert.deepEqual(storeNotices(base({ quarantined: [q({ history_back: true })] })), []);
  assert.equal(storeNotices(base({ quarantined: [q({ history_back: true }), q({ series: "ETHUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL" })] }))[0].lines.length, 1);
});

test("a series that cannot be stored shows its last error", () => {
  const n = storeNotices(base({ flush_failing: [{ series: BT, error: "OSError: Query failed", since: "2026-11-23T11:01:00Z", last: "2026-11-23T11:05:00Z" }] }));
  assert.equal(n[0].kind, "bad");
  assert.match(n[0].lines[0], /^BTCUSDT-LINEAR 1-MINUTE: OSError: Query failed \(since 2026-11-23 11:01 UTC\)$/);
});

test("a recovery is a plain notice, shown after the problems", () => {
  const n = storeNotices(base({ recovered: [{ time: "2026-11-23T12:00:00Z", series: BT, operation: "consolidate", bars_restored: 5 }], quarantined: [q()] }));
  assert.deepEqual(n.map((x) => x.kind), ["bad", "warn"]);
  assert.match(n[1].title, /It was repaired and no candles were lost/);
  assert.match(n[1].title, /Nothing to do/);
  assert.doesNotMatch(n[1].title, /crash|finished it again/);
});

test("a damaged instrument file is named by its instrument", () => {
  const n = storeNotices(base({ quarantined: [q({ series: null, folder: "BTCUSDT-LINEAR.BYBIT" })] }));
  assert.deepEqual(n[0].lines, ["the definition of BTCUSDT-LINEAR.BYBIT: a damaged file was moved aside at 2026-11-23 11:00 UTC."]);
});

test("a repair that could not be finished is shown first, with what to do", () => {
  const n = storeNotices(base({ quarantined: [q()], recovery_failed: [{ time: "2026-11-23T12:00:00Z", series: BT, reason: "x" }] }));
  assert.equal(n[0].kind, "bad");
  assert.match(n[0].title, /could not be finished/);
  assert.match(n[0].title, /Download the history again for these series/);
  assert.deepEqual(n[0].lines, ["BTCUSDT-LINEAR 1-MINUTE: not repaired yet (since 2026-11-23 12:00 UTC)."]);
  assert.equal(n.length, 2);
});
