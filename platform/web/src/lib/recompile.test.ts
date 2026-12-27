// Patch D83: the decisions of the wizard that compiles a version of an older compiler again by itself.

import assert from "node:assert/strict";
import { test } from "node:test";
import { afterRecompile, compileFailure, compiledNoteText, offersButton, olderCompiler, onRefusal, saveWouldDelete, stopText, type Mismatch, type StopReason } from "./recompile.ts";

const M: Mismatch = { stored: 28, current: 30, deployed: false };
const OK = { stale: false, full: false, failure: null, to: 52, reset: [], coinsBefore: ["BTC"], coinsAfter: ["BTC"] };

test("only the older-compiler refusal is acted on", () => {
  assert.deepEqual(olderCompiler("hash_mismatch", { stored_compiler_version: 28, compiler_version: 30, deployed_before: true }), { stored: 28, current: 30, deployed: true });
  assert.deepEqual(olderCompiler("hash_mismatch", { stored_compiler_version: null, compiler_version: 30 }), { stored: null, current: 30, deployed: false });
  assert.equal(olderCompiler("hash_mismatch", {}), null); // the stored module is missing or corrupt
  assert.equal(olderCompiler("hash_mismatch", { expected: "a".repeat(64) }), null); // the code_sha256 pin
  assert.equal(olderCompiler("hash_mismatch", { compiler_version: "30" }), null);
  assert.equal(olderCompiler("compile_failed", { compiler_version: 30 }), null);
  assert.equal(olderCompiler(undefined, undefined), null);
});

test("a refusal is shown, ignored, stops or recompiles", () => {
  assert.equal(onRefusal(null, { stale: false, tried: false }), "report");
  assert.equal(onRefusal(null, { stale: true, tried: true }), "report");
  assert.equal(onRefusal(M, { stale: true, tried: false }), "ignore");
  assert.equal(onRefusal(M, { stale: false, tried: true }), "stop");
  assert.equal(onRefusal(M, { stale: false, tried: false }), "recompile");
});

test("a compile answer that saved nothing is a failure", () => {
  assert.equal(compileFailure({ ok: true, persisted: true }), null);
  assert.equal(compileFailure({}), null);
  assert.equal(compileFailure({ ok: false, errors: [{ message: "no bars block" }] }), "no bars block");
  assert.equal(compileFailure({ ok: false, errors: [] }), "the strategy does not compile any more");
  assert.equal(compileFailure({ ok: true, persisted: false }), "the new compile was not saved");
});

test("after a recompile: validate or size check once, never deploy", () => {
  assert.deepEqual(afterRecompile("validate", OK), { kind: "continue", repeat: "validate" });
  assert.deepEqual(afterRecompile("sizing", OK), { kind: "continue", repeat: "sizing" });
  assert.deepEqual(afterRecompile("deploy", OK), { kind: "continue", repeat: "validate" });
  assert.deepEqual(afterRecompile("button", OK), { kind: "continue", repeat: null });
});

test("after a recompile: every stop", () => {
  for (const step of ["validate", "sizing", "deploy", "button"] as const) {
    assert.deepEqual(afterRecompile(step, { ...OK, stale: true, failure: "x" }), { kind: "ignore" });
    assert.deepEqual(afterRecompile(step, { ...OK, failure: "limit" }), { kind: "stop", reason: { kind: "failed", message: "limit" } });
  }
  assert.deepEqual(afterRecompile("deploy", { ...OK, to: 138, reset: ["fast"] }), { kind: "stop", reason: { kind: "reset", names: ["fast"], to: 138 } });
  for (const coinsAfter of [["SOL"], [], ["BTC", "SOL"]]) {
    assert.deepEqual(afterRecompile("validate", { ...OK, coinsAfter }), { kind: "stop", reason: { kind: "coins", to: 52 } });
  }
  // the Recompile button has the same two stops (it only never repeats a step)
  assert.deepEqual(afterRecompile("button", { ...OK, reset: ["fast"] }), { kind: "stop", reason: { kind: "reset", names: ["fast"], to: 52 } });
  assert.deepEqual(afterRecompile("button", { ...OK, coinsAfter: ["SOL"] }), { kind: "stop", reason: { kind: "coins", to: 52 } });
  // a version that was not saved because the strategy is full
  assert.deepEqual(afterRecompile("validate", { ...OK, full: true }), { kind: "stop", reason: { kind: "full" } });
  assert.deepEqual(afterRecompile("validate", { ...OK, full: true, stale: true }), { kind: "ignore" });
});

test("the note says only what is certain, for any pair of compiler versions", () => {
  assert.equal(
    compiledNoteText({ from: 52, to: 52, stored: 28, current: 30 }),
    "Version 52 was stored by an older compiler (28). It was compiled again with the current one (30). The strategy blocks are unchanged; the generated code is new. Nothing was deployed by this. Check the summary and deploy.",
  );
  assert.equal(
    compiledNoteText({ from: 52, to: 138, stored: 12, current: 30 }),
    "Version 52 was stored by an older compiler (12). It was compiled again with the current one (30) and saved as version 138; version 52 stays as it was. The strategy blocks are unchanged; the generated code is new. Nothing was deployed by this. Check the summary and deploy.",
  );
  assert.match(compiledNoteText({ from: 1, to: 1, stored: null, current: 30 }), /^Version 1 was stored by an older compiler\. It/);
  assert.match(compiledNoteText({ from: 1, to: 1, stored: 31, current: 30 }), /^Version 1 was stored by a different compiler \(31\)\./);
  assert.equal(
    compiledNoteText({ from: 1, to: 1, stored: 30, current: 30 }),
    "The stored code of version 1 is not what the lab's compiler (30) makes now. It was compiled again. The strategy blocks are unchanged; the generated code is new. Nothing was deployed by this. Check the summary and deploy.",
  );
});

test("the alert of a stop", () => {
  const lead = "Version 52 was stored by an older compiler (28). The lab now uses compiler 30. ";
  const text = (r: StopReason) => stopText(52, M, r);
  assert.equal(text({ kind: "failed", message: "version limit reached" }), `${lead}Compiling it again did not finish: version limit reached. Nothing was deployed.`);
  assert.equal(text({ kind: "failed", message: "Full." }), `${lead}Compiling it again did not finish: Full. Nothing was deployed.`);
  assert.equal(text({ kind: "again" }), `${lead}It was already tried once, and the version is still refused. Nothing was deployed.`);
  assert.equal(text({ kind: "reset", names: ["fast", "slow"], to: 138 }), `${lead}It was compiled again and saved as version 138, but these inputs went back to their defaults: fast, slow. Check them on the Risk limits step, then validate. Nothing was deployed.`);
  assert.equal(text({ kind: "coins", to: 52 }), `${lead}It was compiled again, but the coins are not the same as before. Check them on the Target step, then validate. Nothing was deployed.`);
});

test("equal compiler numbers are not called old and new", () => {
  assert.equal(stopText(1, { stored: 30, current: 30, deployed: false }, { kind: "again" }), "The stored code of version 1 is not what the lab's compiler (30) makes now. It was already tried once, and the version is still refused. Nothing was deployed.");
});

test("one more version deletes one only when the strategy is full (the rule of Database.add_version)", () => {
  const upTo = (n: number) => Array.from({ length: n }, (_, i) => i + 1);
  assert.equal(saveWouldDelete([], []), false);
  assert.equal(saveWouldDelete(upTo(199), [199]), false); // 199 kept: the 200th fits
  assert.equal(saveWouldDelete(upTo(200), [200]), true); // the 201st deletes version 1
  assert.equal(saveWouldDelete(upTo(201), [1]), true); // 201 kept (version 1 deployed): version 2 goes
  assert.equal(saveWouldDelete(upTo(200), [1]), false); // the only old one is deployed: it stays
  assert.equal(saveWouldDelete([7, ...upTo(199).map((v) => v + 100)], [7]), false); // old numbers that are deployed; 101 is above the cut
  assert.equal(saveWouldDelete([7, 400], []), true); // the numbers count, not how many rows are left
  assert.equal(
    stopText(52, { stored: 28, current: 30, deployed: true }, { kind: "full" }),
    "Version 52 was stored by an older compiler (28). The lab now uses compiler 30. This strategy already has 200 versions. Saving one more can delete its oldest version that was never deployed. Press the button to do it anyway. Nothing was deployed.",
  );
});

test("the Recompile button stays only while the version is not compiled again", () => {
  assert.equal(offersButton({ kind: "full" }), true);
  assert.equal(offersButton({ kind: "failed", message: "x" }), true);
  assert.equal(offersButton({ kind: "again" }), true);
  assert.equal(offersButton({ kind: "reset", names: ["a"], to: 2 }), false);
  assert.equal(offersButton({ kind: "coins", to: 2 }), false);
});
