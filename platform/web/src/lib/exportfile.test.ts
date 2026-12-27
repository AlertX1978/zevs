import assert from "node:assert/strict";
import { test } from "node:test";
import { dispositionFilename, parseSnapshotBars, traceBody } from "./exportfile.ts";

test("filename from Content-Disposition", () => {
  assert.equal(dispositionFilename('attachment; filename="ema-cross-abc123.backtest.json"', "x"), "ema-cross-abc123.backtest.json");
  assert.equal(dispositionFilename("attachment; filename=a.backtest.json", "x"), "a.backtest.json");
  assert.equal(dispositionFilename("attachment; filename*=UTF-8''my%20run.backtest.json", "x"), "my run.backtest.json");
  assert.equal(dispositionFilename(null, "fb.json"), "fb.json");
  assert.equal(dispositionFilename("attachment", "fb.json"), "fb.json");
  assert.equal(dispositionFilename('attachment; filename=""', "fb.json"), "fb.json");
});

test("a server-chosen path is flattened", () => {
  assert.equal(dispositionFilename('attachment; filename="../../etc/passwd"', "fb"), "etc-passwd");
  assert.equal(dispositionFilename('attachment; filename="C:\\x\\y.json"', "fb"), "C-x-y.json");
});

test("snapshot bars: whole numbers 0..50", () => {
  assert.equal(parseSnapshotBars("5"), 5);
  assert.equal(parseSnapshotBars(" 0 "), 0);
  assert.equal(parseSnapshotBars("50"), 50);
  for (const bad of ["", "51", "-1", "2.5", "abc", "1e1", "1000"]) assert.equal(parseSnapshotBars(bad), null, bad);
});

test("the default trace options are not sent", () => {
  assert.equal(traceBody(5, false), undefined);
  assert.deepEqual(traceBody(5, true), { snapshot_bars: 5, full: true });
  assert.deepEqual(traceBody(12, false), { snapshot_bars: 12, full: false });
});
