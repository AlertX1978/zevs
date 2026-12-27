"""
Strict expression language for Variables and Calculus blocks (Patch 2.1 + 2.2).

User text is NEVER evaluated and never reaches generated code. It is tokenised by a hand-written
scanner, parsed by a recursive-descent parser into a small tuple tree, validated (names, types,
limits) and only then turned into Python by `emit()`, which produces nothing but calls to the fixed
helper functions in `HELPERS_SOURCE` (`_x_add(a, b)` ...) and the symbol expressions the code
generator supplies. Neither `eval`, `exec` nor the `ast` module is used on user text.

Grammar (EBNF)
--------------
    expression = comparison ;
    comparison = sum , [ ( "<" | "<=" | ">" | ">=" | "==" | "!=" ) , sum ] ;
    sum        = product , { ( "+" | "-" ) , product } ;
    product    = unary , { ( "*" | "/" ) , unary } ;
    unary      = ( "-" | "+" ) , unary | postfix ;
    postfix    = primary , [ "[" , integer , "]" ] ;       (* only after a name or a $variable *)
    primary    = number | name | variable | call | "(" , expression , ")" ;
    call       = function , "(" , expression , { "," , expression } , ")" ;
    variable   = "$" , identifier ;
    name       = "close" | "open" | "high" | "low" | "volume" | "position_qty" | "entry_price"
               | "a" | "b" | "c" ;                          (* a, b, c only where inputs exist *)
    function   = "abs" | "min" | "max" | "round" | "sqrt" | "log" | "exp" | "pow" ;
    number     = digits , [ "." , digits ] , [ exponent ] | "." , digits , [ exponent ] ;
    exponent   = ( "e" | "E" ) , [ "+" | "-" ] , digits ;
    identifier = ( letter | "_" ) , { letter | digit | "_" } ;   (* ASCII only *)

Types: a comparison is a boolean, everything else a number. Arithmetic and function arguments need
numbers, so a comparison can only be the whole expression (or sit inside parentheses at the top).

Semantics ("no value this bar")
-------------------------------
Every value is a finite float or None. None propagates through every operator and function and a
comparison with None is None. Division by zero, log of a non-positive number, sqrt of a negative
number, an overflowing exp/pow, a complex pow result and any non-finite intermediate result are None
too, so an expression can neither raise nor produce NaN/inf. `x[k]` is the value of `x` k bars ago
(None while there are fewer than k bars of history). `round(x)` / `round(x, n)` rounds half to even
(Python `round`: `round(2.5)` is 2). `(close)[1]` is accepted too and means `close[1]`.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# ---- limits ----------------------------------------------------------------------------------
MAX_EXPR_CHARS = 300
MAX_TOKENS = 160
MAX_NODES = 80  # nodes of the parse tree
MAX_DEPTH = 32  # height of the parse tree
MAX_NEST = 24  # parentheses / function calls inside each other (bounds the parser's recursion)
MAX_LOOKBACK = 50
MAX_LOOKBACK_SYMBOLS = 8  # distinct subscripted symbols per expression
MAX_LITERAL = 1e12
MAX_ROUND_DIGITS = 10

BUILTINS = ("close", "open", "high", "low", "volume", "position_qty", "entry_price")
INPUT_NAMES = ("a", "b", "c")
FUNCTIONS: dict[str, tuple[int, int]] = {  # name -> (min args, max args)
    "abs": (1, 1),
    "min": (2, 4),
    "max": (2, 4),
    "round": (1, 2),
    "sqrt": (1, 1),
    "log": (1, 1),
    "exp": (1, 1),
    "pow": (2, 2),
}
# names a variable may not take: they would read ambiguously next to the built-ins
RESERVED_VARIABLE_NAMES = frozenset({*BUILTINS, *INPUT_NAMES, *FUNCTIONS})
VARIABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")
REF_RE = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_]{0,31}$")

_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_DIGITS = frozenset("0123456789")
_IDENT = _LETTERS | _DIGITS
_SPACE = frozenset(" \t\r\n")
_ONE = frozenset("+-*/()[],<>")
_TWO = frozenset({"<=", ">=", "==", "!="})


class ExprError(ValueError):
    """
    A clean, user-facing expression error (`pos` is the 1-based column, 0 = whole expression).
    """

    def __init__(self, message: str, pos: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.pos = pos

    def __str__(self) -> str:
        return f"{self.message} (at position {self.pos})" if self.pos else self.message


# Tree nodes (tuples):
#   ("num", float)                      ("sym", kind, name, lag)  kind: builtin | input | var
#   ("neg", x)                          ("bin", op, l, r)         op: + - * /
#   ("cmp", op, l, r)                   ("call", fn, (args...))
Tree = tuple[Any, ...]


@dataclass(frozen=True)
class Parsed:
    """
    A validated expression.
    """

    text: str
    tree: Tree
    type: str  # "number" | "bool"
    variables: tuple[str, ...]  # `$name` references (without the `$`), sorted
    inputs: tuple[str, ...]  # a / b / c used, sorted
    builtins: tuple[str, ...]  # built-ins used, sorted
    lookbacks: tuple[tuple[str, str, int], ...]  # (kind, name, deepest lag), sorted
    nodes: int
    depth: int

    @property
    def max_lag(self) -> int:
        return max((lag for _, _, lag in self.lookbacks), default=0)


@dataclass(frozen=True)
class _Tok:
    kind: str  # num | ident | var | op | end
    text: str
    pos: int  # 1-based column
    value: float = 0.0


def _tokenize(text: str) -> list[_Tok]:
    toks: list[_Tok] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in _SPACE:
            i += 1
            continue
        start = i + 1
        if ch in _DIGITS or (ch == "." and i + 1 < n and text[i + 1] in _DIGITS):
            j = i
            while j < n and text[j] in _DIGITS:
                j += 1
            if j < n and text[j] == ".":
                j += 1
                if j >= n or text[j] not in _DIGITS:
                    raise ExprError("a number needs digits after the decimal point", j)
                while j < n and text[j] in _DIGITS:
                    j += 1
            if j < n and text[j] in "eE":
                k = j + 1
                if k < n and text[k] in "+-":
                    k += 1
                if k >= n or text[k] not in _DIGITS:
                    raise ExprError("bad exponent in number", j + 1)
                while k < n and text[k] in _DIGITS:
                    k += 1
                j = k
            if j < n and text[j] in _IDENT:
                raise ExprError("a number cannot be followed by letters", j + 1)
            literal = text[i:j]
            value = float(literal)
            if not math.isfinite(value) or abs(value) > MAX_LITERAL:
                raise ExprError(f"number {literal} is out of range (max {MAX_LITERAL:g})", start)
            toks.append(_Tok("num", literal, start, value))
            i = j
        elif ch in _LETTERS:
            j = i
            while j < n and text[j] in _IDENT:
                j += 1
            toks.append(_Tok("ident", text[i:j], start))
            i = j
        elif ch == "$":
            j = i + 1
            if j >= n or text[j] not in _LETTERS:
                raise ExprError("'$' must be followed by a variable name", start)
            while j < n and text[j] in _IDENT:
                j += 1
            if j - (i + 1) > 32:
                raise ExprError("variable names are at most 32 characters", start)
            toks.append(_Tok("var", text[i + 1 : j], start))
            i = j
        elif text[i : i + 2] in _TWO:
            toks.append(_Tok("op", text[i : i + 2], start))
            i += 2
        elif ch in _ONE:
            toks.append(_Tok("op", ch, start))
            i += 1
        elif ch in "=!":
            raise ExprError(f"unexpected {ch!r} (did you mean '{ch}='?)", start)
        else:
            shown = ch if ch.isprintable() and ch.isascii() else f"U+{ord(ch):04X}"
            raise ExprError(f"unexpected character {shown!r}", start)
        if len(toks) > MAX_TOKENS:
            raise ExprError(f"expression is too long (more than {MAX_TOKENS} tokens)", start)
    toks.append(_Tok("end", "", n + 1))
    return toks


class _Parser:
    def __init__(self, toks: list[_Tok], inputs: tuple[str, ...]) -> None:
        self.toks = toks
        self.i = 0
        self.inputs = inputs
        self.count = 0
        self.nest = 0
        self.vars: set[str] = set()
        self.used_inputs: set[str] = set()
        self.used_builtins: set[str] = set()
        self.lags: dict[tuple[str, str], int] = {}

    # ---- helpers ---------------------------------------------------------------------------
    @property
    def tok(self) -> _Tok:
        return self.toks[self.i]

    def take(self) -> _Tok:
        t = self.toks[self.i]
        self.i += 1
        return t

    def is_op(self, *ops: str) -> bool:
        return self.tok.kind == "op" and self.tok.text in ops

    def expect(self, op: str, why: str) -> _Tok:
        if not self.is_op(op):
            raise ExprError(f"expected '{op}' {why}", self.tok.pos)
        return self.take()

    def nested(self, parse_inner: Callable[[], Tree]) -> Tree:
        self.nest += 1
        if self.nest > MAX_NEST:
            raise ExprError(
                f"expression is nested too deeply (max {MAX_NEST} levels)", self.tok.pos
            )
        try:
            return parse_inner()
        finally:
            self.nest -= 1

    def node(self, tree: Tree) -> Tree:
        self.count += 1
        if self.count > MAX_NODES:
            raise ExprError(f"expression is too complex (more than {MAX_NODES} elements)")
        return tree

    # ---- grammar ---------------------------------------------------------------------------
    def expression(self) -> Tree:
        left = self.sum()
        if self.is_op("<", "<=", ">", ">=", "==", "!="):
            op = self.take()
            right = self.sum()
            left = self.node(("cmp", op.text, left, right))
            if self.is_op("<", "<=", ">", ">=", "==", "!="):
                raise ExprError("comparisons cannot be chained", self.tok.pos)
        return left

    def sum(self) -> Tree:
        left = self.product()
        while self.is_op("+", "-"):
            op = self.take()
            left = self.node(("bin", op.text, left, self.product()))
        return left

    def product(self) -> Tree:
        left = self.unary()
        while self.is_op("*", "/"):
            op = self.take()
            left = self.node(("bin", op.text, left, self.unary()))
        return left

    def unary(self) -> Tree:
        signs: list[str] = []
        while self.is_op("-", "+"):
            signs.append(self.take().text)
        tree = self.postfix()
        for sign in reversed(signs):
            if sign == "-":
                tree = self.node(("neg", tree))
        return tree

    def postfix(self) -> Tree:
        start = self.tok
        tree = self.primary()
        if self.is_op("["):
            if tree[0] != "sym" or tree[3] != 0:
                raise ExprError(
                    "only a name or a $variable can be indexed, as in close[1]", start.pos
                )
            self.take()
            t = self.tok
            if t.kind != "num" or not t.text.isdigit():
                raise ExprError(
                    f"the lookback must be a whole number from 1 to {MAX_LOOKBACK}", t.pos
                )
            lag = int(t.text)
            if not 1 <= lag <= MAX_LOOKBACK:
                raise ExprError(f"the lookback must be from 1 to {MAX_LOOKBACK}", t.pos)
            self.take()
            self.expect("]", "after the lookback")
            key = (tree[1], tree[2])
            self.lags[key] = max(self.lags.get(key, 0), lag)
            if len(self.lags) > MAX_LOOKBACK_SYMBOLS:
                raise ExprError(
                    f"at most {MAX_LOOKBACK_SYMBOLS} different values can use [k]", t.pos
                )
            tree = ("sym", tree[1], tree[2], lag)
        return tree

    def primary(self) -> Tree:
        t = self.tok
        if t.kind == "num":
            self.take()
            return self.node(("num", t.value))
        if t.kind == "var":
            self.take()
            self.vars.add(t.text)
            return self.node(("sym", "var", t.text, 0))
        if t.kind == "ident":
            self.take()
            if self.is_op("("):
                return self.call(t)
            if t.text in FUNCTIONS:
                raise ExprError(f"{t.text} is a function: write {t.text}(...)", t.pos)
            if t.text in BUILTINS:
                self.used_builtins.add(t.text)
                return self.node(("sym", "builtin", t.text, 0))
            if t.text in INPUT_NAMES:
                if t.text not in self.inputs:
                    raise ExprError(
                        f"'{t.text}' is a Calculus block input; it is not available here", t.pos
                    )
                self.used_inputs.add(t.text)
                return self.node(("sym", "input", t.text, 0))
            hint = " (variables are written $name)" if VARIABLE_NAME_RE.fullmatch(t.text) else ""
            raise ExprError(f"unknown name {t.text!r}{hint}", t.pos)
        if self.is_op("("):
            self.take()
            inner = self.nested(self.expression)
            self.expect(")", "to close the parenthesis")
            return inner
        if t.kind == "end":
            raise ExprError("the expression ends too early", t.pos)
        raise ExprError(f"unexpected {t.text!r}", t.pos)

    def call(self, name: _Tok) -> Tree:
        spec = FUNCTIONS.get(name.text)
        if spec is None:
            raise ExprError(f"unknown function {name.text!r}", name.pos)
        self.take()  # "("
        args: list[Tree] = [self.nested(self.expression)]
        while self.is_op(","):
            self.take()
            args.append(self.nested(self.expression))
            if len(args) > spec[1]:
                break
        self.expect(")", f"to close {name.text}(")
        lo, hi = spec
        if not lo <= len(args) <= hi:
            want = str(lo) if lo == hi else f"{lo} to {hi}"
            raise ExprError(f"{name.text}() takes {want} argument(s), got {len(args)}", name.pos)
        if name.text == "round" and len(args) == 2:
            digits = args[1]
            if (
                digits[0] != "num"
                or digits[1] != int(digits[1])
                or not 0 <= digits[1] <= MAX_ROUND_DIGITS
            ):
                raise ExprError(
                    f"round() digits must be a whole number from 0 to {MAX_ROUND_DIGITS}", name.pos
                )
        return self.node(("call", name.text, tuple(args)))


def _infer(tree: Tree) -> str:
    """
    Type of a tree ("number" | "bool"); raises on a boolean used as a number.
    """
    kind = tree[0]
    if kind in ("num", "sym"):
        return "number"
    if kind == "neg":
        if _infer(tree[1]) != "number":
            raise ExprError("a comparison cannot be used in arithmetic")
        return "number"
    if kind in ("bin", "cmp"):
        if _infer(tree[2]) != "number" or _infer(tree[3]) != "number":
            raise ExprError(
                "a comparison cannot be used in arithmetic or inside another comparison"
            )
        return "number" if kind == "bin" else "bool"
    for arg in tree[2]:
        if _infer(arg) != "number":
            raise ExprError(f"a comparison cannot be an argument of {tree[1]}()")
    return "number"


def _height(tree: Tree) -> int:
    kind = tree[0]
    if kind in ("num", "sym"):
        return 1
    if kind == "neg":
        return 1 + _height(tree[1])
    if kind in ("bin", "cmp"):
        return 1 + max(_height(tree[2]), _height(tree[3]))
    return 1 + max(_height(a) for a in tree[2])


def parse(text: Any, inputs: tuple[str, ...] = INPUT_NAMES) -> Parsed:
    """
    Parse and validate an expression. Raises `ExprError` (and nothing else) on any bad input.

    `inputs` are the wired Calculus inputs the expression may use (none for a calculated variable).
    `$name` references are collected but NOT resolved here (the graph validator does that).
    """
    if not isinstance(text, str):
        raise ExprError("an expression must be text")
    if not text.strip():
        raise ExprError("the expression is empty")
    if len(text) > MAX_EXPR_CHARS:
        raise ExprError(f"expression is too long ({len(text)} characters, max {MAX_EXPR_CHARS})")
    if not text.isascii():
        bad = next(c for c in text if not c.isascii())
        raise ExprError(f"unexpected character U+{ord(bad):04X} (ASCII only)", text.index(bad) + 1)
    parser = _Parser(_tokenize(text), inputs)
    tree = parser.expression()
    if parser.tok.kind != "end":
        raise ExprError(f"unexpected {parser.tok.text!r}", parser.tok.pos)
    kind = _infer(tree)
    depth = _height(tree)
    if depth > MAX_DEPTH:
        raise ExprError(f"expression is nested too deeply (max {MAX_DEPTH} levels)")
    return Parsed(
        text=text,
        tree=tree,
        type=kind,
        variables=tuple(sorted(parser.vars)),
        inputs=tuple(sorted(parser.used_inputs)),
        builtins=tuple(sorted(parser.used_builtins)),
        lookbacks=tuple(sorted((k, n, lag) for (k, n), lag in parser.lags.items())),
        nodes=parser.count,
        depth=depth,
    )


# ---- code generation -------------------------------------------------------------------------
_BIN_FN = {"+": "_x_add", "-": "_x_sub", "*": "_x_mul", "/": "_x_div"}
_CMP_FN = {
    "<": "_x_lt",
    "<=": "_x_le",
    ">": "_x_gt",
    ">=": "_x_ge",
    "==": "_x_eq",
    "!=": "_x_ne",
}
_CALL_FN = {name: f"_x_{name}" for name in FUNCTIONS}
SymbolFn = Callable[[str, str, int], str]


def emit(tree: Tree, symbol: SymbolFn) -> str:
    """
    Python source of a validated tree: nested calls of the fixed `_x_*` helpers. `symbol(kind,
    name, lag)` supplies the (generated, never user-written) expression of a name; every other
    token comes from the fixed tables above or from `repr()` of a validated number.
    """
    kind = tree[0]
    if kind == "num":
        return repr(float(tree[1]))
    if kind == "sym":
        return symbol(tree[1], tree[2], tree[3])
    if kind == "neg":
        return f"_x_neg({emit(tree[1], symbol)})"
    if kind == "bin":
        return f"{_BIN_FN[tree[1]]}({emit(tree[2], symbol)}, {emit(tree[3], symbol)})"
    if kind == "cmp":
        return f"{_CMP_FN[tree[1]]}({emit(tree[2], symbol)}, {emit(tree[3], symbol)})"
    if kind == "call":
        args = ", ".join(
            repr(int(a[1])) if tree[1] == "round" and i == 1 else emit(a, symbol)
            for i, a in enumerate(tree[2])
        )
        return f"{_CALL_FN[tree[1]]}({args})"
    raise ValueError(f"unknown tree node {kind!r}")  # pragma: no cover - parser output only


# The helper functions every generated module with an expression carries (static text, vetted).
# They are the ONLY definition of the numeric semantics; `evaluate()` below is a reference
# implementation of the same rules used by the tests to cross-check them.
HELPERS_SOURCE = """\
def _x_fin(v):
    # a finite float, else None ("no value this bar"): nan and inf can never propagate
    return v if v - v == 0.0 else None


def _x_add(a, b):
    return None if a is None or b is None else _x_fin(a + b)


def _x_sub(a, b):
    return None if a is None or b is None else _x_fin(a - b)


def _x_mul(a, b):
    return None if a is None or b is None else _x_fin(a * b)


def _x_div(a, b):
    if a is None or b is None or b == 0.0:
        return None
    return _x_fin(a / b)


def _x_neg(a):
    return None if a is None else _x_fin(-a)


def _x_abs(a):
    return None if a is None else _x_fin(abs(a))


def _x_min(*xs):
    return None if None in xs else _x_fin(min(xs))


def _x_max(*xs):
    return None if None in xs else _x_fin(max(xs))


def _x_round(a, n=0):
    return None if a is None else _x_fin(round(a, n))


def _x_sqrt(a):
    return None if a is None or a < 0.0 else _x_fin(sqrt(a))


def _x_log(a):
    return None if a is None or a <= 0.0 else _x_fin(log(a))


def _x_exp(a):
    if a is None:
        return None
    try:
        return _x_fin(exp(a))
    except OverflowError:
        return None


def _x_pow(a, b):
    if a is None or b is None:
        return None
    try:
        r = a**b
    except (OverflowError, ZeroDivisionError):
        return None
    return _x_fin(r) if isinstance(r, float) else None


def _x_bad(a, b):
    # no value, or a non-finite value (never produced by a bar or an indicator, but never trusted)
    return a is None or b is None or a - a != 0.0 or b - b != 0.0


def _x_lt(a, b):
    return None if _x_bad(a, b) else a < b


def _x_le(a, b):
    return None if _x_bad(a, b) else a <= b


def _x_gt(a, b):
    return None if _x_bad(a, b) else a > b


def _x_ge(a, b):
    return None if _x_bad(a, b) else a >= b


def _x_eq(a, b):
    return None if _x_bad(a, b) else a == b


def _x_ne(a, b):
    return None if _x_bad(a, b) else a != b


def _x_prev(h, k):
    # the value k bars ago (h holds the previous bars' values, oldest first)
    return h[-k] if len(h) >= k else None
"""


# ---- reference evaluator (tests, previews) ---------------------------------------------------
def _fin(v: float) -> float | None:
    return v if math.isfinite(v) else None


def evaluate(tree: Tree, env: Callable[[str, str, int], float | None]) -> float | bool | None:
    """
    Reference implementation of the semantics in the module docstring. `env(kind, name, lag)`
    returns the value of a symbol (None = no value).
    """
    kind = tree[0]
    if kind == "num":
        return float(tree[1])
    if kind == "sym":
        return env(tree[1], tree[2], tree[3])
    if kind == "neg":
        v = evaluate(tree[1], env)
        return None if v is None else _fin(-float(v))
    if kind == "bin":
        a, b = evaluate(tree[2], env), evaluate(tree[3], env)
        if a is None or b is None:
            return None
        a, b = float(a), float(b)
        op = tree[1]
        if op == "/":
            return None if b == 0.0 else _fin(a / b)
        return _fin(a + b if op == "+" else a - b if op == "-" else a * b)
    if kind == "cmp":
        a, b = evaluate(tree[2], env), evaluate(tree[3], env)
        if a is None or b is None or not math.isfinite(a) or not math.isfinite(b):
            return None
        op = tree[1]
        return {
            "<": a < b,
            "<=": a <= b,
            ">": a > b,
            ">=": a >= b,
            "==": a == b,
            "!=": a != b,
        }[op]
    fn, args = tree[1], [evaluate(a, env) for a in tree[2]]
    if any(v is None for v in args):
        return None
    xs = [float(v) for v in args]  # type: ignore[arg-type]
    try:
        if fn == "abs":
            return _fin(abs(xs[0]))
        if fn == "min":
            return _fin(min(xs))
        if fn == "max":
            return _fin(max(xs))
        if fn == "round":
            return _fin(round(xs[0], int(xs[1]) if len(xs) > 1 else 0))
        if fn == "sqrt":
            return None if xs[0] < 0.0 else _fin(math.sqrt(xs[0]))
        if fn == "log":
            return None if xs[0] <= 0.0 else _fin(math.log(xs[0]))
        if fn == "exp":
            return _fin(math.exp(xs[0]))
        if fn == "pow":
            r = xs[0] ** xs[1]
            return _fin(r) if isinstance(r, float) else None
    except (OverflowError, ZeroDivisionError):
        return None
    raise ValueError(f"unknown function {fn!r}")  # pragma: no cover - parser output only
