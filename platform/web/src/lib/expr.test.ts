import assert from "node:assert/strict";
import { test } from "node:test";
import { applyCompletion, checkExpression, completionsAt, MAX_EXPR_CHARS } from "./expr.ts";

const ok = (text: string, inputs = true) => {
  const r = checkExpression(text, inputs);
  assert.equal(r.ok, true, `${text}: ${r.error?.message}`);
  return r;
};
const bad = (text: string, message: RegExp, inputs = true) => {
  const r = checkExpression(text, inputs);
  assert.equal(r.ok, false, text);
  assert.match(r.error?.message ?? "", message, text);
  return r;
};

test("accepts the grammar of the server's parser and reports the result type", () => {
  assert.equal(ok("(a - b) / close * 100").type, "number");
  assert.equal(ok("a > $slow").type, "bool");
  assert.equal(ok("(close > open)").type, "bool");
  assert.equal(ok("-2 * 3 + .5 - 1e3 + 2.5E-1").type, "number");
  assert.equal(ok("max(abs(a), round(b, 2), min(1, 2, 3, 4)) >= sqrt(log(exp(1))) + pow(2, 3)").type, "bool");
  assert.equal(ok("close[1] + $x[50] + a[3]").type, "number");
  assert.equal(ok("position_qty == 0").type, "bool");
  assert.equal(ok("entry_price != 0").type, "bool");
  assert.deepEqual(ok("$fast - $slow + $fast").variables, ["fast", "slow"]);
});

test("rejects what the server rejects, with a position", () => {
  bad("", /empty/);
  bad("   ", /empty/);
  bad("a +", /ends too early/);
  bad("a +* b", /unexpected '\*'/);
  assert.equal(checkExpression("a +* b", true).error?.pos, 4);
  bad("__import__", /unknown name '__import__'/);
  bad("__import__('os')", /unexpected character/);
  bad("close.real", /unexpected character '\.'/);
  bad("a['x']", /unexpected character|lookback/);
  bad("'abc'", /unexpected character/);
  bad("lambda x", /unknown name 'lambda'/);
  bad("a and b", /unexpected 'and'|unknown name/);
  bad("a if b else c", /unexpected 'if'|unknown name/);
  bad("a ** 2", /unexpected '\*'/);
  bad("a = 1", /did you mean '=='/);
  bad("!a", /did you mean '!='/);
  bad("$", /'\$' must be followed/);
  bad("$1x", /'\$' must be followed/);
  bad("foo(1)", /unknown function/);
  bad("foo", /unknown name 'foo'/);
  bad("abs", /is a function/);
  bad("abs()", /unexpected '\)'/);
  bad("abs(1, 2)", /takes 1 argument/);
  bad("min(1)", /takes 2 to 4/);
  bad("round(1, 1.5)", /round\(\) digits/);
  bad("round(1, -1)", /round\(\) digits/);
  bad("1.", /digits after the decimal point/);
  bad("2a", /followed by letters/);
  bad("1e999", /out of range/);
  bad("1e13", /out of range/);
  bad("a < b < c", /cannot be chained/);
  bad("(a > b) + 1", /comparison cannot be used in arithmetic/);
  bad("abs(a > b)", /cannot be an argument of abs/);
  bad("close[0]", /from 1 to 50/);
  bad("close[51]", /from 1 to 50/);
  bad("close[1.5]", /whole number/);
  bad("close[a]", /whole number/);
  bad("(a + b)[1]", /only a name or a \$variable can be indexed/);
  bad("1[1]", /only a name or a \$variable can be indexed/);
  bad("a[1][1]", /unexpected '\['/);
  bad("é", /ASCII only/);
});

test("names that exist on Object.prototype are unknown, never a crash", () => {
  for (const name of ["toString", "constructor", "valueOf", "__proto__", "hasOwnProperty"]) {
    bad(`${name}(1)`, /unknown function/);
    bad(name, /unknown name/);
  }
  bad("hasOwnProperty(1,2)", /unknown function/);
  bad("valueOf(close)", /unknown function/);
});

test("the Calculus inputs a, b, c exist only where the block has inputs", () => {
  ok("a + b + c", true);
  bad("a + 1", /Calculus block input/, false);
  ok("close + $x", false);
});

test("limits: length, tokens, nodes, nesting depth, lookback symbols", () => {
  ok("1" + " ".repeat(MAX_EXPR_CHARS - 1));
  bad("1" + " ".repeat(MAX_EXPR_CHARS), /too long/);
  for (const depth of [25, 40]) bad("(".repeat(depth) + "1" + ")".repeat(depth), /nested too deeply/);
  for (const depth of [100, 290]) bad("(".repeat(depth) + "1" + ")".repeat(depth), /nested too deeply|too long/);
  ok("(".repeat(20) + "1" + ")".repeat(20));
  bad("abs(".repeat(70) + "1" + ")".repeat(70), /nested too deeply|too long/);
  bad("-".repeat(100) + "1", /too complex|too long/);
  bad("a" + "+a".repeat(85), /too long|too complex/);
  bad("a" + "+a".repeat(40), /nested too deeply|too complex/);
  ok("a" + "+a".repeat(10));
  bad(Array.from({ length: 9 }, (_, i) => `$${String.fromCharCode(97 + i)}[1]`).join(" + "), /at most 8 different/);
});

test("random garbage never throws: it is accepted or reported", () => {
  let seed = 12345;
  const rnd = () => {
    seed = (seed * 1103515245 + 12345) & 0x7fffffff;
    return seed / 0x7fffffff;
  };
  const tokens = ["1", "2.5", ".5", "a", "b", "close", "$x", "+", "-", "*", "/", "(", ")", "[", "]", ",", "<", ">=", "==", "!=", "abs", "min", "round", "[1]", " ", "foo", "$", ".", "=", "!", "é", "\u0000"];
  let accepted = 0;
  for (let i = 0; i < 4000; i++) {
    let text = "";
    const n = Math.floor(rnd() * 25);
    for (let k = 0; k < n; k++) text += tokens[Math.floor(rnd() * tokens.length)];
    const r = checkExpression(text, true);
    assert.equal(typeof r.ok, "boolean");
    if (r.ok) accepted++;
    else assert.ok(r.error && r.error.message.length > 0, text);
  }
  assert.ok(accepted > 5);
  for (const text of ["(".repeat(100000), "a".repeat(100000), "1+".repeat(100000), "-".repeat(100000) + "1", "$".repeat(100000), "9".repeat(100000)]) {
    assert.equal(checkExpression(text, true).ok, false);
  }
});

test("completions: $ offers variables, plain words offer built-ins and functions", () => {
  const vars = [
    { name: "len", kind: "input" },
    { name: "calc", kind: "calculated" },
    { name: "Level", kind: "constant" },
  ];
  assert.deepEqual(completionsAt("a + $", 5, vars, true).items.map((i) => i.label), ["$len", "$calc", "$Level"]);
  assert.deepEqual(completionsAt("a + $le", 7, vars, true).items.map((i) => i.label), ["$len", "$Level"]);
  assert.equal(completionsAt("a + $le", 7, vars, true).from, 4);
  assert.deepEqual(completionsAt("clo", 3, vars, true).items.map((i) => i.label), ["close"]);
  assert.deepEqual(completionsAt("sq", 2, vars, true).items.map((i) => i.label), ["sqrt("]);
  assert.deepEqual(completionsAt("x + a", 5, vars, true).items.map((i) => i.label), ["abs("]); // `a` itself is not offered back
  assert.deepEqual(completionsAt("x + a", 5, vars, false).items.map((i) => i.label), ["abs("]);
  assert.ok(completionsAt("p", 1, vars, true).items.some((i) => i.label === "position_qty"));
  // nothing inside a number, after an operator or for an exact match
  assert.deepEqual(completionsAt("12", 2, vars, true).items, []);
  assert.deepEqual(completionsAt("a + ", 4, vars, true).items, []);
  assert.deepEqual(completionsAt("$len", 4, vars, true).items, []);
  assert.deepEqual(completionsAt("", 0, vars, true).items, []);
  assert.deepEqual(applyCompletion("a + $le - b", 4, 7, "$len"), { text: "a + $len - b", caret: 8 });
});
