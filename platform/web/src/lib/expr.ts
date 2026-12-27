// Client-side mirror of the platform's expression grammar (platform/api/compiler/expr.py), used for
// inline errors and `$` auto-complete while typing. The server parses again on every compile, so
// this file can never make a graph valid: it only tells the user sooner.
//
//   expression = comparison ;
//   comparison = sum , [ ( "<" | "<=" | ">" | ">=" | "==" | "!=" ) , sum ] ;
//   sum        = product , { ( "+" | "-" ) , product } ;
//   product    = unary , { ( "*" | "/" ) , unary } ;
//   unary      = ( "-" | "+" ) , unary | postfix ;
//   postfix    = primary , [ "[" , integer , "]" ] ;   (only after a name or a $variable)
//   primary    = number | name | "$" identifier | function "(" args ")" | "(" expression ")" ;

export const MAX_EXPR_CHARS = 300;
export const MAX_TOKENS = 160;
export const MAX_NODES = 80;
export const MAX_DEPTH = 32;
export const MAX_NEST = 24;
export const MAX_LOOKBACK = 50;
export const MAX_LOOKBACK_SYMBOLS = 8;
export const MAX_LITERAL = 1e12;
export const MAX_ROUND_DIGITS = 10;

export const BUILTINS = ["close", "open", "high", "low", "volume", "position_qty", "entry_price"] as const;
export const INPUT_NAMES = ["a", "b", "c"] as const;
export const FUNCTIONS: Record<string, [number, number]> = {
  abs: [1, 1],
  min: [2, 4],
  max: [2, 4],
  round: [1, 2],
  sqrt: [1, 1],
  log: [1, 1],
  exp: [1, 1],
  pow: [2, 2],
};
export const RESERVED_VARIABLE_NAMES: ReadonlySet<string> = new Set([...BUILTINS, ...INPUT_NAMES, ...Object.keys(FUNCTIONS)]);
export const VARIABLE_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]{0,31}$/;
export const REF_RE = /^\$[A-Za-z_][A-Za-z0-9_]{0,31}$/;

export interface ExprError {
  message: string;
  /** 1-based column; 0 = the whole expression */
  pos: number;
}

export interface ExprResult {
  ok: boolean;
  error: ExprError | null;
  type: "number" | "bool" | null;
  /** `$name` references (without the `$`), sorted */
  variables: string[];
}

class Fail extends Error {
  pos: number;
  constructor(message: string, pos = 0) {
    super(message);
    this.pos = pos;
  }
}

interface Tok {
  kind: "num" | "ident" | "var" | "op" | "end";
  text: string;
  pos: number;
  value: number;
}

const isDigit = (c: string) => c >= "0" && c <= "9";
const isLetter = (c: string) => (c >= "a" && c <= "z") || (c >= "A" && c <= "Z") || c === "_";
const isIdent = (c: string) => isLetter(c) || isDigit(c);
const isSpace = (c: string) => c === " " || c === "\t" || c === "\r" || c === "\n";

function tokenize(text: string): Tok[] {
  const toks: Tok[] = [];
  const n = text.length;
  let i = 0;
  while (i < n) {
    const ch = text[i];
    if (isSpace(ch)) {
      i++;
      continue;
    }
    const start = i + 1;
    if (isDigit(ch) || (ch === "." && i + 1 < n && isDigit(text[i + 1]))) {
      let j = i;
      while (j < n && isDigit(text[j])) j++;
      if (j < n && text[j] === ".") {
        j++;
        if (j >= n || !isDigit(text[j])) throw new Fail("a number needs digits after the decimal point", j);
        while (j < n && isDigit(text[j])) j++;
      }
      if (j < n && (text[j] === "e" || text[j] === "E")) {
        let k = j + 1;
        if (k < n && (text[k] === "+" || text[k] === "-")) k++;
        if (k >= n || !isDigit(text[k])) throw new Fail("bad exponent in number", j + 1);
        while (k < n && isDigit(text[k])) k++;
        j = k;
      }
      if (j < n && isIdent(text[j])) throw new Fail("a number cannot be followed by letters", j + 1);
      const literal = text.slice(i, j);
      const value = Number(literal);
      if (!Number.isFinite(value) || Math.abs(value) > MAX_LITERAL) throw new Fail(`number ${literal} is out of range (max ${MAX_LITERAL.toExponential(0).replace("e+", "e")})`, start);
      toks.push({ kind: "num", text: literal, pos: start, value });
      i = j;
    } else if (isLetter(ch)) {
      let j = i;
      while (j < n && isIdent(text[j])) j++;
      toks.push({ kind: "ident", text: text.slice(i, j), pos: start, value: 0 });
      i = j;
    } else if (ch === "$") {
      let j = i + 1;
      if (j >= n || !isLetter(text[j])) throw new Fail("'$' must be followed by a variable name", start);
      while (j < n && isIdent(text[j])) j++;
      if (j - (i + 1) > 32) throw new Fail("variable names are at most 32 characters", start);
      toks.push({ kind: "var", text: text.slice(i + 1, j), pos: start, value: 0 });
      i = j;
    } else if (["<=", ">=", "==", "!="].includes(text.slice(i, i + 2))) {
      toks.push({ kind: "op", text: text.slice(i, i + 2), pos: start, value: 0 });
      i += 2;
    } else if ("+-*/()[],<>".includes(ch)) {
      toks.push({ kind: "op", text: ch, pos: start, value: 0 });
      i++;
    } else if (ch === "=" || ch === "!") {
      throw new Fail(`unexpected '${ch}' (did you mean '${ch}='?)`, start);
    } else {
      throw new Fail(`unexpected character '${ch}'`, start);
    }
    if (toks.length > MAX_TOKENS) throw new Fail(`expression is too long (more than ${MAX_TOKENS} tokens)`, start);
  }
  toks.push({ kind: "end", text: "", pos: n + 1, value: 0 });
  return toks;
}

type Tree =
  | { t: "num"; v: number }
  | { t: "sym"; kind: "builtin" | "input" | "var"; name: string; lag: number }
  | { t: "neg"; x: Tree }
  | { t: "bin"; op: string; l: Tree; r: Tree }
  | { t: "cmp"; op: string; l: Tree; r: Tree }
  | { t: "call"; fn: string; args: Tree[] };

class Parser {
  toks: Tok[];
  i = 0;
  allowInputs: boolean;
  count = 0;
  nest = 0;
  vars = new Set<string>();
  lags = new Map<string, number>();
  constructor(toks: Tok[], allowInputs: boolean) {
    this.toks = toks;
    this.allowInputs = allowInputs;
  }
  get tok(): Tok {
    return this.toks[this.i];
  }
  take(): Tok {
    return this.toks[this.i++];
  }
  isOp(...ops: string[]): boolean {
    return this.tok.kind === "op" && ops.includes(this.tok.text);
  }
  expect(op: string, why: string): void {
    if (!this.isOp(op)) throw new Fail(`expected '${op}' ${why}`, this.tok.pos);
    this.take();
  }
  node<T extends Tree>(tree: T): T {
    this.count++;
    if (this.count > MAX_NODES) throw new Fail(`expression is too complex (more than ${MAX_NODES} elements)`);
    return tree;
  }
  nested(f: () => Tree): Tree {
    this.nest++;
    if (this.nest > MAX_NEST) throw new Fail(`expression is nested too deeply (max ${MAX_NEST} levels)`, this.tok.pos);
    try {
      return f();
    } finally {
      this.nest--;
    }
  }
  expression(): Tree {
    let left = this.sum();
    if (this.isOp("<", "<=", ">", ">=", "==", "!=")) {
      const op = this.take();
      const right = this.sum();
      left = this.node({ t: "cmp", op: op.text, l: left, r: right });
      if (this.isOp("<", "<=", ">", ">=", "==", "!=")) throw new Fail("comparisons cannot be chained", this.tok.pos);
    }
    return left;
  }
  sum(): Tree {
    let left = this.product();
    while (this.isOp("+", "-")) {
      const op = this.take();
      left = this.node({ t: "bin", op: op.text, l: left, r: this.product() });
    }
    return left;
  }
  product(): Tree {
    let left = this.unary();
    while (this.isOp("*", "/")) {
      const op = this.take();
      left = this.node({ t: "bin", op: op.text, l: left, r: this.unary() });
    }
    return left;
  }
  unary(): Tree {
    const signs: string[] = [];
    while (this.isOp("-", "+")) signs.push(this.take().text);
    let tree = this.postfix();
    for (const sign of signs.reverse()) if (sign === "-") tree = this.node({ t: "neg", x: tree });
    return tree;
  }
  postfix(): Tree {
    const start = this.tok;
    let tree = this.primary();
    if (this.isOp("[")) {
      if (tree.t !== "sym" || tree.lag !== 0) throw new Fail("only a name or a $variable can be indexed, as in close[1]", start.pos);
      this.take();
      const t = this.tok;
      if (t.kind !== "num" || !/^\d+$/.test(t.text)) throw new Fail(`the lookback must be a whole number from 1 to ${MAX_LOOKBACK}`, t.pos);
      const lag = Number(t.text);
      if (lag < 1 || lag > MAX_LOOKBACK) throw new Fail(`the lookback must be from 1 to ${MAX_LOOKBACK}`, t.pos);
      this.take();
      this.expect("]", "after the lookback");
      const key = `${tree.kind}:${tree.name}`;
      this.lags.set(key, Math.max(this.lags.get(key) ?? 0, lag));
      if (this.lags.size > MAX_LOOKBACK_SYMBOLS) throw new Fail(`at most ${MAX_LOOKBACK_SYMBOLS} different values can use [k]`, t.pos);
      tree = { t: "sym", kind: tree.kind, name: tree.name, lag };
    }
    return tree;
  }
  primary(): Tree {
    const t = this.tok;
    if (t.kind === "num") {
      this.take();
      return this.node({ t: "num", v: t.value });
    }
    if (t.kind === "var") {
      this.take();
      this.vars.add(t.text);
      return this.node({ t: "sym", kind: "var", name: t.text, lag: 0 });
    }
    if (t.kind === "ident") {
      this.take();
      if (this.isOp("(")) return this.call(t);
      if (Object.hasOwn(FUNCTIONS, t.text)) throw new Fail(`${t.text} is a function: write ${t.text}(...)`, t.pos);
      if ((BUILTINS as readonly string[]).includes(t.text)) return this.node({ t: "sym", kind: "builtin", name: t.text, lag: 0 });
      if ((INPUT_NAMES as readonly string[]).includes(t.text)) {
        if (!this.allowInputs) throw new Fail(`'${t.text}' is a Calculus block input; it is not available here`, t.pos);
        return this.node({ t: "sym", kind: "input", name: t.text, lag: 0 });
      }
      const hint = VARIABLE_NAME_RE.test(t.text) ? " (variables are written $name)" : "";
      throw new Fail(`unknown name '${t.text}'${hint}`, t.pos);
    }
    if (this.isOp("(")) {
      this.take();
      const inner = this.nested(() => this.expression());
      this.expect(")", "to close the parenthesis");
      return inner;
    }
    if (t.kind === "end") throw new Fail("the expression ends too early", t.pos);
    throw new Fail(`unexpected '${t.text}'`, t.pos);
  }
  call(name: Tok): Tree {
    const spec = Object.hasOwn(FUNCTIONS, name.text) ? FUNCTIONS[name.text] : undefined;
    if (!spec) throw new Fail(`unknown function '${name.text}'`, name.pos);
    this.take(); // "("
    const args: Tree[] = [this.nested(() => this.expression())];
    while (this.isOp(",")) {
      this.take();
      args.push(this.nested(() => this.expression()));
      if (args.length > spec[1]) break;
    }
    this.expect(")", `to close ${name.text}(`);
    const [lo, hi] = spec;
    if (args.length < lo || args.length > hi) {
      const want = lo === hi ? String(lo) : `${lo} to ${hi}`;
      throw new Fail(`${name.text}() takes ${want} argument(s), got ${args.length}`, name.pos);
    }
    if (name.text === "round" && args.length === 2) {
      const d = args[1];
      if (d.t !== "num" || !Number.isInteger(d.v) || d.v < 0 || d.v > MAX_ROUND_DIGITS) throw new Fail(`round() digits must be a whole number from 0 to ${MAX_ROUND_DIGITS}`, name.pos);
    }
    return this.node({ t: "call", fn: name.text, args });
  }
}

function infer(tree: Tree): "number" | "bool" {
  switch (tree.t) {
    case "num":
    case "sym":
      return "number";
    case "neg":
      if (infer(tree.x) !== "number") throw new Fail("a comparison cannot be used in arithmetic");
      return "number";
    case "bin":
    case "cmp":
      if (infer(tree.l) !== "number" || infer(tree.r) !== "number") throw new Fail("a comparison cannot be used in arithmetic or inside another comparison");
      return tree.t === "bin" ? "number" : "bool";
    case "call":
      for (const a of tree.args) if (infer(a) !== "number") throw new Fail(`a comparison cannot be an argument of ${tree.fn}()`);
      return "number";
  }
}

function height(tree: Tree): number {
  switch (tree.t) {
    case "num":
    case "sym":
      return 1;
    case "neg":
      return 1 + height(tree.x);
    case "bin":
    case "cmp":
      return 1 + Math.max(height(tree.l), height(tree.r));
    case "call":
      return 1 + Math.max(...tree.args.map(height));
  }
}

/** Validate an expression. `allowInputs`: the wired inputs a, b, c exist (Calculus; not calculated variables). */
export function checkExpression(text: string, allowInputs: boolean): ExprResult {
  const fail = (e: Fail): ExprResult => ({ ok: false, error: { message: e.message, pos: e.pos }, type: null, variables: [] });
  try {
    if (typeof text !== "string") throw new Fail("an expression must be text");
    if (!text.trim()) throw new Fail("the expression is empty");
    if (text.length > MAX_EXPR_CHARS) throw new Fail(`expression is too long (${text.length} characters, max ${MAX_EXPR_CHARS})`);
    for (let k = 0; k < text.length; k++) {
      if (text.charCodeAt(k) > 127) throw new Fail(`unexpected character '${text[k]}' (ASCII only)`, k + 1);
    }
    const parser = new Parser(tokenize(text), allowInputs);
    const tree = parser.expression();
    if (parser.tok.kind !== "end") throw new Fail(`unexpected '${parser.tok.text}'`, parser.tok.pos);
    const type = infer(tree);
    if (height(tree) > MAX_DEPTH) throw new Fail(`expression is nested too deeply (max ${MAX_DEPTH} levels)`);
    return { ok: true, error: null, type, variables: [...parser.vars].sort() };
  } catch (e) {
    if (e instanceof Fail) return fail(e);
    // never throw into the render of the editor: anything unexpected is just "not valid"
    return fail(new Fail(e instanceof RangeError ? "expression is too complex" : "the expression cannot be checked"));
  }
}

// ---- auto-complete -----------------------------------------------------------------------------
export interface Suggestion {
  /** text shown and inserted */
  label: string;
  kind: "variable" | "builtin" | "function" | "input";
  detail: string;
}

export interface Completion {
  /** index in the text where the word being completed starts */
  from: number;
  items: Suggestion[];
}

export interface VarHint {
  name: string;
  kind: string;
}

/**
 * Suggestions for the word at `caret`: `$prefix` offers variables, a plain word offers built-ins,
 * functions and the Calculus inputs. Nothing is offered inside a number or without a prefix.
 */
export function completionsAt(text: string, caret: number, variables: VarHint[], allowInputs: boolean): Completion {
  let from = caret;
  while (from > 0 && (isIdent(text[from - 1]) || text[from - 1] === "$")) from--;
  const word = text.slice(from, caret);
  if (!word || /^\d/.test(word)) return { from, items: [] };
  const items: Suggestion[] = [];
  if (word.startsWith("$")) {
    const prefix = word.slice(1).toLowerCase();
    for (const v of variables) if (v.name.toLowerCase().startsWith(prefix) && `$${v.name}` !== word) items.push({ label: `$${v.name}`, kind: "variable", detail: v.kind });
  } else if (!word.includes("$")) {
    const prefix = word.toLowerCase();
    if (allowInputs) for (const n of INPUT_NAMES) if (n.startsWith(prefix) && n !== word) items.push({ label: n, kind: "input", detail: "wired input" });
    for (const n of BUILTINS) if (n.startsWith(prefix) && n !== word) items.push({ label: n, kind: "builtin", detail: "built-in" });
    for (const n of Object.keys(FUNCTIONS)) if (n.startsWith(prefix) && n !== word) items.push({ label: `${n}(`, kind: "function", detail: "function" });
  }
  return { from, items: items.slice(0, 8) };
}

/** `text` with the word [from, caret) replaced by `insert`; returns the new text and caret. */
export function applyCompletion(text: string, from: number, caret: number, insert: string): { text: string; caret: number } {
  return { text: text.slice(0, from) + insert + text.slice(caret), caret: from + insert.length };
}
