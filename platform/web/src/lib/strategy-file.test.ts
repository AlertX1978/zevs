import assert from "node:assert/strict";
import { test } from "node:test";
import { ACCEPTED_STRATEGY_FILE_FORMATS, IMPORT_MAX_BYTES, OLD_STRATEGY_FILE_FORMAT, STRATEGY_FILE_FORMAT, fallbackFilename, filenameFromDisposition, precheckImport } from "./strategy-file.ts";

test("fallbackFilename: ascii slug, version, bounded", () => {
  assert.equal(fallbackFilename("EMA cross", 3), "EMA-cross-v3.zsl.json");
  assert.equal(fallbackFilename("../../etc/passwd", 1), "etc-passwd-v1.zsl.json");
  assert.equal(fallbackFilename("日本語", 2), "strategy-v2.zsl.json");
  assert.equal(fallbackFilename("é ü", 2), "e-u-v2.zsl.json");
  assert.match(fallbackFilename("a".repeat(500), 12), /^a{60}-v12\.zsl\.json$/);
});

test("filenameFromDisposition: plain attachment names only", () => {
  assert.equal(filenameFromDisposition('attachment; filename="EMA-v2.zsl.json"'), "EMA-v2.zsl.json");
  assert.equal(filenameFromDisposition('attachment; filename="EMA-v2.nsl.json"'), "EMA-v2.nsl.json");
  assert.equal(filenameFromDisposition(null), null);
  assert.equal(filenameFromDisposition("attachment"), null);
  assert.equal(filenameFromDisposition('attachment; filename="../x.json"'), null);
  assert.equal(filenameFromDisposition('attachment; filename="a b.json"'), null);
});

test("D67a: a file exported before the rename (old marker) still passes the check; the refusal names the new product", () => {
  assert.equal(OLD_STRATEGY_FILE_FORMAT, "nautilus-strategy-lab/strategy");
  const old = JSON.stringify({ format: "nautilus-strategy-lab/strategy", format_version: 1, graph: {} });
  assert.equal(precheckImport(old).ok, true);
  const bad = precheckImport(JSON.stringify({ format: "other" }));
  assert.equal(bad.ok, false);
  if (!bad.ok) assert.match(bad.message, /Zevs Strategy Lab and Trader strategy file/);
});

test("D67b: new exports carry the new marker; both markers pass the check, any other does not", () => {
  assert.equal(STRATEGY_FILE_FORMAT, "zevs-strategy-lab/strategy");
  assert.deepEqual([...ACCEPTED_STRATEGY_FILE_FORMATS], ["zevs-strategy-lab/strategy", "nautilus-strategy-lab/strategy"]);
  for (const format of ["zevs-strategy-lab/strategy", "nautilus-strategy-lab/strategy"]) {
    assert.equal(precheckImport(JSON.stringify({ format, format_version: 1, graph: {} })).ok, true, format);
  }
  for (const format of ["nautilus-backtest-export", "zevs-backtest-export", "zevs", "", null, 5, ["zevs-strategy-lab/strategy"]]) {
    assert.equal(precheckImport(JSON.stringify({ format, format_version: 1, graph: {} })).ok, false, String(format));
  }
});

test("precheckImport: accepts a strategy file, refuses everything else with a message", () => {
  const good = JSON.stringify({ format: STRATEGY_FILE_FORMAT, format_version: 1, graph: {} });
  const ok = precheckImport(good);
  assert.equal(ok.ok, true);
  assert.equal(precheckImport("﻿" + good).ok, true);
  for (const bad of ["", "not json", "[1]", "null", '"x"', JSON.stringify({ format: "other" }), "{}"]) {
    const r = precheckImport(bad);
    assert.equal(r.ok, false, bad);
    if (!r.ok) assert.ok(r.message.length > 10);
  }
  const big = precheckImport(good, IMPORT_MAX_BYTES + 1);
  assert.equal(big.ok, false);
});
