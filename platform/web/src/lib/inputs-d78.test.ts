// Patch D78: what a recompile keeps of the wizard's inputs (the pure rule behind a recompile on the Deploy page).

import assert from "node:assert/strict";
import { test } from "node:test";
import { initialInputTexts, keepInputs, resetNotice } from "./inputs.ts";
import type { InputSpec } from "./types.ts";

const FAST: InputSpec = { name: "fast", default: 8, min: 2, max: 50, integer: true };
const SLOW: InputSpec = { name: "slow", default: 21, min: 3, max: 200, integer: true };
const BAND: InputSpec = { name: "band", default: 0.5, min: 0, max: 5, integer: false };

test("D78: an unchanged recompile keeps every typed input, exactly as typed", () => {
  const specs = [FAST, SLOW, BAND];
  const typed = { fast: "5", slow: " 30 ", band: "1.50" };
  const kept = keepInputs(specs, typed, specs);
  assert.deepEqual(kept.texts, typed);
  assert.deepEqual(kept.reset, []);
  assert.equal(resetNotice(kept.reset), "");
});

test("D78: a new input takes its default and is named, the others stay", () => {
  const kept = keepInputs([FAST], { fast: "5" }, [FAST, SLOW]);
  assert.deepEqual(kept.texts, { fast: "5", slow: "21" });
  assert.deepEqual(kept.reset, ["slow"]);
});

test("D78: an input that is gone is named; the rest stay", () => {
  const kept = keepInputs([FAST, SLOW], { fast: "5", slow: "30" }, [FAST]);
  assert.deepEqual(kept.texts, { fast: "5" });
  assert.deepEqual(kept.reset, ["slow"]);
});

test("D78: an input whose kind changed (whole numbers or not) takes the default", () => {
  const kept = keepInputs([{ ...FAST, integer: true }], { fast: "5" }, [{ ...FAST, integer: false }]);
  assert.deepEqual(kept.texts, { fast: "8" });
  assert.deepEqual(kept.reset, ["fast"]);
});

test("D78: a typed value that no longer passes the new range, or is not a number, takes the default", () => {
  const narrower = { ...FAST, max: 4 };
  assert.deepEqual(keepInputs([FAST], { fast: "5" }, [narrower]), { texts: { fast: "8" }, reset: ["fast"] });
  assert.deepEqual(keepInputs([FAST], { fast: "5" }, [narrower]).reset, ["fast"]);
  assert.deepEqual(keepInputs([FAST], { fast: "abc" }, [FAST]), { texts: { fast: "8" }, reset: ["fast"] });
  assert.deepEqual(keepInputs([FAST], { fast: "5.5" }, [FAST]).reset, ["fast"]); // not whole
  assert.deepEqual(keepInputs([FAST], { fast: "4" }, [narrower]).reset, []); // still inside
});

test("D78: a range that only widened keeps the value; an input without typed text takes the default and is named", () => {
  assert.deepEqual(keepInputs([FAST], { fast: "5" }, [{ ...FAST, max: 100, default: 9 }]), { texts: { fast: "5" }, reset: [] });
  assert.deepEqual(keepInputs([FAST], {}, [FAST]), { texts: initialInputTexts([FAST]), reset: ["fast"] });
});

test("D78: no inputs before or after is no notice", () => {
  assert.deepEqual(keepInputs([], {}, []), { texts: {}, reset: [] });
});

test("D78: the notice is one plain sentence naming the inputs", () => {
  assert.equal(resetNotice(["fast", "slow"]), "Inputs that are new, gone, changed or not valid are back at their defaults: fast, slow. Check them before you deploy.");
  assert.equal(resetNotice(["fast"]), "Inputs that are new, gone, changed or not valid are back at their defaults: fast. Check it before you deploy.");
  assert.ok(!resetNotice(["fast"]).includes("—"));
});
