// Patch D78: the Indicators block says what to do when outputs are not named in the strategy's block list.
// A strategy compiled before version 29 sends a block list cut to fit a small message: it can be helped by deploying it again as a new
// version. From version 29 on the list only loses rows in an extreme graph, and a recompile would not help.

import assert from "node:assert/strict";
import { test } from "node:test";
import { FIRST_COMPILER, FULL_TABLE_COMPILER, LABEL_CUT, LABEL_CUT_FULL, UNNAMED_ADVICE, ADVICE_STEPS, ADVICE_NOTE, showAdvice, groupBlocks, labelCut, uniqueLabels, unnamedOutputs, unnamedText } from "./indicators.ts";
import type { TeleMeta } from "./telemetry.ts";

const BASE = "40 more block outputs are not named in the strategy's block list (the list was too long for one message), so they cannot be drawn.";

test("D78: a strategy compiled before 29 is told what to do", () => {
  assert.equal(FULL_TABLE_COMPILER, 29);
  assert.equal(unnamedText(40, 28), `${BASE} ${UNNAMED_ADVICE}`);
  assert.equal(unnamedText(40, FIRST_COMPILER), `${BASE} ${UNNAMED_ADVICE}`);
  assert.equal(unnamedText(1, 28), `1 more block output is not named in the strategy's block list (the list was too long for one message), so it cannot be drawn. ${UNNAMED_ADVICE}`);
});

test("D78: from version 29 on the sentence is the old one, without advice", () => {
  assert.equal(unnamedText(40, 29), BASE);
  assert.equal(unnamedText(40, 30), BASE);
  assert.equal(unnamedText(40, 1000), BASE);
});

test("D78: a strategy that did not say its version (0, as the page reads a missing one) is told what to do, a page without meta is not", () => {
  assert.equal(unnamedText(40, 0), `${BASE} ${UNNAMED_ADVICE}`);
  assert.equal(unnamedText(40, null), BASE);
  assert.equal(unnamedText(40), BASE);
});

test("D78: nothing unnamed, nothing said, whatever the version", () => {
  for (const cv of [null, 0, 28, 29, 30]) assert.equal(unnamedText(0, cv), "");
});

test("D78: the advice is one short sentence that fits one breath", () => {
  assert.equal(UNNAMED_ADVICE, "To see them all, redeploy this strategy as a new version.");
  assert.ok(UNNAMED_ADVICE.length <= 70);
  assert.equal(UNNAMED_ADVICE.split(". ").length, 1);
  assert.ok(UNNAMED_ADVICE.endsWith("."));
  for (const word of ["docker", ".env", "compose", "restart the node", "API", "version 29", "v29", "compiler", "—"]) assert.ok(!UNNAMED_ADVICE.includes(word), word);
});

test("D78: the How? button goes with the advice: below 29 and with a version only", () => {
  for (const cv of [0, 25, 28]) assert.equal(showAdvice(cv), true, String(cv));
  for (const cv of [29, 30, 1000, null]) assert.equal(showAdvice(cv), false, String(cv));
});

test("D78: the steps name the buttons as the page does, in the order that works", () => {
  const text = ADVICE_STEPS.join("\n");
  const E = "…";
  const order = ["Deploy again with other settings" + E, "Stop & flatten" + E, "Stop deployment" + E, "choose the same coin", "Validate (deploys nothing)", "compiled again", "check the inputs", "Deploy" + E];
  let from = 0;
  for (const t of order) {
    const at = text.indexOf(t, from);
    assert.ok(at >= from, t);
    from = at + t.length;
  }
  assert.equal(ADVICE_STEPS.length, 4);
  // each step holds its own names: a name moved to another step breaks the order a person must follow
  const E2 = "…";
  const holds = (step: number, names: string[]) => { for (const n of names) assert.ok(ADVICE_STEPS[step].includes(n), `step ${step + 1}: ${n}`); };
  holds(0, ["Deploy again with other settings" + E2]);
  holds(1, ["Stop & flatten" + E2, "Stop deployment" + E2]);
  holds(2, ["choose the same coin", "Validate (deploys nothing)", "compiled again"]);
  holds(3, ["check the inputs", "Deploy" + E2]);
  for (const [step, names] of [[0, ["same coin", "Validate", "Stop"]], [1, ["same coin", "Validate", "Recompile"]], [2, ["Stop", "Deploy again"]], [3, ["Validate", "Recompile", "Stop", "same coin"]]] as [number, string[]][]) for (const n of names) assert.ok(!ADVICE_STEPS[step].includes(n), `step ${step + 1} must not hold ${n}`);
  assert.ok(ADVICE_STEPS[0].includes("this strategy's card"));
  assert.ok(ADVICE_STEPS[2].includes("limits"));
  assert.ok(ADVICE_STEPS[2].includes("not copied")); // the position limit is typed again
  for (const step of ADVICE_STEPS) for (const word of ["docker", ".env", "compose", "API", "—"]) assert.ok(!step.includes(word), word);
  assert.ok(ADVICE_NOTE.includes("Do not reload the page"));
  assert.ok(ADVICE_NOTE.includes("not trading"));
});

test("D78: the version the page passes is the one meta carries", () => {
  const meta: TeleMeta = { m: "abc", cv: 28, bs: 60, b: [{ k: "1.value", c: "ind", l: "EMA (20)", n: "ema", p: "price", o: [] }], a: [] };
  const x = { "1.value": 1, "2.value": 2, "3.value": 3 };
  const n = unnamedOutputs(meta, x);
  assert.equal(n, 2);
  assert.ok(unnamedText(n, meta.cv).endsWith(UNNAMED_ADVICE));
  assert.ok(!unnamedText(n, 29).includes("Deploy page"));
});

// ---- labels: version 28 cuts a block label at 40 characters, version 29 at 60

const POC = "Volume Profile POC (100,245) Previous POC"; // 41 characters: whole at version 29, may be cut at version 28
const WIDE = (cv: number, l: string): TeleMeta => ({ m: "abc", cv, bs: 60, b: [{ k: "2.prev_poc", c: "ind", l, n: "volume_profile_poc", p: "price", o: [] }], a: [] });

test("D78: where a strategy cuts its labels depends on its compiler version", () => {
  assert.equal(LABEL_CUT, 40);
  assert.equal(LABEL_CUT_FULL, 60);
  assert.equal(labelCut(28), 40);
  assert.equal(labelCut(0), 40);
  assert.equal(labelCut(29), 60);
  assert.equal(labelCut(31), 60);
  assert.equal(POC.length, 41);
});

test("D78: a label of 40 to 59 characters is whole at version 29 and keeps its name; at version 28 it may be cut and gets its port", () => {
  assert.deepEqual(groupBlocks(WIDE(29, POC)).series.map((s) => s.label), [POC]);
  assert.deepEqual(groupBlocks(WIDE(28, POC)).series.map((s) => s.label), [`${POC} prev_poc`]);
  assert.deepEqual(groupBlocks(WIDE(0, POC)).series.map((s) => s.label), [`${POC} prev_poc`]);
});

test("D78: a label of 60 characters may still be a cut one at version 29", () => {
  const sixty = "x".repeat(60);
  const fifty9 = "x".repeat(59);
  assert.deepEqual(groupBlocks(WIDE(29, sixty)).series.map((s) => s.label), [`${sixty} prev_poc`]);
  assert.deepEqual(groupBlocks(WIDE(29, fifty9)).series.map((s) => s.label), [fifty9]);
});

test("D78: uniqueLabels without a cut length keeps the version 28 rule", () => {
  assert.deepEqual(uniqueLabels([{ k: "2.prev_poc", l: POC }]), [`${POC} prev_poc`]);
  assert.deepEqual(uniqueLabels([{ k: "2.prev_poc", l: POC }], 60), [POC]);
});
