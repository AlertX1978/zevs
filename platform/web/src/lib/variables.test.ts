import assert from "node:assert/strict";
import { test } from "node:test";
import { collectInputs, describeRange, initialInputTexts, parseInput } from "./inputs.ts";
import { refProblem, uniqueVariableName, usageOf, variablesOf, type VarNode } from "./variables.ts";
import type { InputSpec, ParamDef } from "./types.ts";

const p = (name: string, type: ParamDef["type"], extra: Partial<ParamDef> = {}): ParamDef => ({ name, type, label: name, default: 0, ...extra });
const VAR_DEF = { id: "variable", params: [p("name", "ident"), p("kind", "enum"), p("value", "float"), p("expr", "expr"), p("state", "enum")] };
const EMA_DEF = { id: "ema", params: [p("period", "int", { ref: "static" })] };
const CALC_DEF = { id: "calculus", params: [p("expr", "expr")] };
const GET_DEF = { id: "get_variable", params: [p("variable", "ident")] };

const node = (id: string, def: VarNode["data"]["def"], params: VarNode["data"]["params"]): VarNode => ({ id, data: { def, params } });

test("variablesOf lists valid variable blocks with the fields of their kind", () => {
  const nodes = [
    node("a", VAR_DEF, { name: "len", kind: "input", value: 12 }),
    node("b", VAR_DEF, { name: "calc", kind: "calculated", expr: "close * 2", value: 5 }),
    node("c", VAR_DEF, { name: "bad name", kind: "constant", value: 1 }),
    node("d", EMA_DEF, { period: 10 }),
  ];
  const vars = variablesOf(nodes);
  assert.deepEqual(vars.map((v) => v.name), ["len", "calc"]);
  assert.equal(vars[0].value, 12);
  assert.equal(vars[1].value, null);
  assert.equal(vars[1].expr, "close * 2");
});

test("usageOf counts $name parameters, expressions and Get variable blocks", () => {
  const nodes = [
    node("a", VAR_DEF, { name: "len", kind: "input", value: 12 }),
    node("b", VAR_DEF, { name: "calc", kind: "calculated", expr: "close * $len" }),
    node("c", VAR_DEF, { name: "idle", kind: "constant", expr: "$len + $len" }), // inactive expr: not a use
    node("e", EMA_DEF, { period: "$len" }),
    node("f", CALC_DEF, { expr: "a - $len + $calc[1]" }),
    node("g", GET_DEF, { variable: "calc" }),
  ];
  const usage = usageOf(nodes, variablesOf(nodes));
  assert.equal(usage.get("len"), 3); // the EMA period, the calculated variable, the Calculus
  assert.equal(usage.get("calc"), 2); // the Calculus and the Get variable
  assert.equal(usage.get("idle"), 0);
});

test("uniqueVariableName numbers the name and skips taken and reserved ones", () => {
  assert.equal(uniqueVariableName([]), "var1");
  assert.equal(uniqueVariableName(["var1"]), "var2");
  assert.equal(uniqueVariableName(["VAR1", "var2"]), "var3");
  assert.equal(uniqueVariableName(["x1"], "x"), "x2");
});

test("refProblem", () => {
  const vars = variablesOf([node("a", VAR_DEF, { name: "len", kind: "input", value: 12 })]);
  assert.equal(refProblem("$len", vars), null);
  assert.match(refProblem("$nope", vars) ?? "", /No variable named \$nope/);
  assert.match(refProblem("len", vars) ?? "", /Write a number/);
});

const spec: InputSpec = { name: "fast", default: 8, min: 2, max: 50, integer: true };
const real: InputSpec = { name: "stop", default: 1.5, min: 0.1, max: 10, integer: false };

test("parseInput: numbers in range only", () => {
  assert.deepEqual(parseInput(spec, "12"), { value: 12, error: null });
  assert.deepEqual(parseInput(spec, " 12 "), { value: 12, error: null });
  assert.deepEqual(parseInput(real, "2.5e0"), { value: 2.5, error: null });
  assert.deepEqual(parseInput(real, ".5"), { value: 0.5, error: null });
  for (const text of ["", "abc", "1,5", "0x10", "NaN", "Infinity", "--1", "1e999", "1 2"]) {
    assert.equal(parseInput(real, text).value, null, text);
  }
  assert.match(parseInput(spec, "2.5").error ?? "", /whole number/);
  assert.match(parseInput(spec, "1").error ?? "", /between 2 and 50/);
  assert.match(parseInput(spec, "51").error ?? "", /between 2 and 50/);
  assert.match(parseInput(real, "0.05").error ?? "", /between 0.1 and 10/);
});

test("collectInputs returns all values or the errors", () => {
  assert.deepEqual(collectInputs([spec, real], initialInputTexts([spec, real])), { values: { fast: 8, stop: 1.5 }, errors: {} });
  assert.deepEqual(collectInputs([spec, real], { fast: "9", stop: "2" }).values, { fast: 9, stop: 2 });
  const r = collectInputs([spec, real], { fast: "1", stop: "2" });
  assert.equal(r.values, null);
  assert.deepEqual(Object.keys(r.errors), ["fast"]);
  assert.deepEqual(collectInputs([], {}), { values: {}, errors: {} });
});

test("describeRange", () => {
  assert.equal(describeRange(spec), "2 … 50, whole numbers");
  assert.equal(describeRange({ name: "x", default: 0, min: -1e12, max: 1e12, integer: false }), "−∞ … ∞");
});
