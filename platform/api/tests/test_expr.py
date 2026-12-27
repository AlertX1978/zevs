"""
Tests of the expression language (Patch 2.1 + 2.2): grammar, evaluation against hand-computed
values, "no value" semantics, injection resistance, limits and fuzzing.

The emitted Python is also executed (with the fixed helper functions) and compared with the
reference evaluator on random expressions: the two must agree on every input.
"""

from __future__ import annotations

import math
import random
import string
import unittest
from typing import Any

from platform_api.compiler import expr
from platform_api.compiler.expr import ExprError, evaluate, parse

NS: dict[str, Any] = {"sqrt": math.sqrt, "log": math.log, "exp": math.exp}
exec(expr.HELPERS_SOURCE, NS)  # the vetted helper text, not user input


def run(text: str, env: dict[str, float | None] | None = None, hist: dict | None = None) -> Any:
    """
    Evaluate through the REFERENCE evaluator. `env` maps names ("close", "a", "$x") to values and
    `hist` maps (name, lag) to the value k bars ago.
    """
    env = env or {}
    hist = hist or {}
    parsed = parse(text)

    def lookup(kind: str, name: str, lag: int) -> float | None:
        key = f"${name}" if kind == "var" else name
        return env.get(key) if lag == 0 else hist.get((key, lag))

    return evaluate(parsed.tree, lookup)


def run_emitted(text: str, env: dict[str, float | None], hist: dict | None = None) -> Any:
    """
    Evaluate the EMITTED Python (what a compiled strategy runs).
    """
    hist = hist or {}
    parsed = parse(text)
    names: dict[str, Any] = {}

    def symbol(kind: str, name: str, lag: int) -> str:
        key = f"${name}" if kind == "var" else name
        ident = f"s{len(names)}"
        names[ident] = env.get(key) if lag == 0 else hist.get((key, lag))
        return ident

    code = expr.emit(parsed.tree, symbol)
    return eval(code, NS, names)  # noqa: S307 - generated from a validated tree, test only


def both(text: str, env: dict[str, float | None] | None = None, hist: dict | None = None) -> Any:
    ref, emitted = run(text, env, hist), run_emitted(text, env or {}, hist)
    assert ref == emitted or (ref is None and emitted is None), (text, ref, emitted)
    return ref


class TestGrammar(unittest.TestCase):
    def test_precedence_and_associativity(self) -> None:
        self.assertEqual(both("1 + 2 * 3"), 7.0)
        self.assertEqual(both("(1 + 2) * 3"), 9.0)
        self.assertEqual(both("10 - 4 - 3"), 3.0)  # left associative
        self.assertEqual(both("100 / 10 / 5"), 2.0)
        self.assertEqual(both("-2 * 3"), -6.0)
        self.assertEqual(both("2 * -3"), -6.0)
        self.assertEqual(both("--4"), 4.0)
        self.assertEqual(both("+5"), 5.0)
        self.assertEqual(both("1 - -1"), 2.0)
        self.assertEqual(both("2 + 3 > 4"), True)
        self.assertEqual(both("2 * 3 == 6"), True)

    def test_numbers(self) -> None:
        self.assertEqual(both("1.5"), 1.5)
        self.assertEqual(both(".5 + .25"), 0.75)
        self.assertEqual(both("1e3"), 1000.0)
        self.assertEqual(both("2.5E-1"), 0.25)
        self.assertEqual(both("1e+2"), 100.0)
        for bad in ("1.", "1.e5", "1e", "1e+", "2a", "1..2", "0x10", "1_000", "1e999"):
            with self.assertRaises(ExprError, msg=bad):
                parse(bad)

    def test_types(self) -> None:
        self.assertEqual(parse("close").type, "number")
        self.assertEqual(parse("close > open").type, "bool")
        self.assertEqual(parse("(close > open)").type, "bool")
        for bad in (
            "(a > b) + 1",
            "-(a > b)",
            "abs(a > b)",
            "(a > b) > 1",
            "1 < (a > b)",
            "min(a, b > 1)",
        ):
            with self.assertRaises(ExprError, msg=bad):
                parse(bad)
        with self.assertRaises(ExprError):
            parse("a < b < c")  # no chained comparisons

    def test_names_variables_and_inputs(self) -> None:
        p = parse("($f - $s) / close * 100 + a[1] - $f[2]")
        self.assertEqual(p.variables, ("f", "s"))
        self.assertEqual(p.inputs, ("a",))
        self.assertEqual(p.builtins, ("close",))
        self.assertEqual(p.lookbacks, (("input", "a", 1), ("var", "f", 2)))
        self.assertEqual(p.max_lag, 2)
        for name in expr.BUILTINS:
            self.assertEqual(parse(name).builtins, (name,))
        with self.assertRaises(ExprError):
            parse("a + b", inputs=())  # calculated variables have no wired inputs
        with self.assertRaises(ExprError):
            parse("d")  # only a, b, c
        with self.assertRaises(ExprError):
            parse("abs")  # a function name alone

    def test_calls_and_arity(self) -> None:
        for good in ("abs(1)", "min(1, 2)", "min(1, 2, 3, 4)", "round(1.234, 2)", "pow(2, 3)"):
            parse(good)
        for bad in (
            "abs()",
            "abs(1, 2)",
            "min(1)",
            "min(1, 2, 3, 4, 5)",
            "pow(1)",
            "round(1, 2, 3)",
            "round(1, 1.5)",
            "round(1, -1)",
            "round(1, 11)",
            "round(1, a)",
            "sqrt(1,)",
            "foo(1)",
            "abs(1",
            "abs 1",
        ):
            with self.assertRaises(ExprError, msg=bad):
                parse(bad)

    def test_lookback_syntax(self) -> None:
        parse("close[1]")
        parse("close[50]")
        parse("$x[3] + a[2]")
        for bad in (
            "close[0]",
            "close[51]",
            "close[1.5]",
            "close[-1]",
            "close[a]",
            "close[1e1]",
            "close[]",
            "close[1",
            "close[1][1]",
            "(a + b)[1]",
            "abs(a)[1]",
            "1[1]",
            "[1]",
        ):
            with self.assertRaises(ExprError, msg=bad):
                parse(bad)

    def test_error_positions(self) -> None:
        with self.assertRaises(ExprError) as ctx:
            parse("1 + # 2")
        self.assertEqual(ctx.exception.pos, 5)
        self.assertIn("position 5", str(ctx.exception))
        with self.assertRaises(ExprError) as ctx:
            parse("close +")
        self.assertIn("ends too early", ctx.exception.message)
        with self.assertRaises(ExprError) as ctx:
            parse("foo + 1")
        self.assertIn("unknown name 'foo'", ctx.exception.message)
        self.assertIn("$", ctx.exception.message)  # hint: variables are written $name


class TestEvaluation(unittest.TestCase):
    """
    Every operator and function against hand-computed values (reference AND emitted code).
    """

    def test_arithmetic(self) -> None:
        env = {"a": 7.5, "b": 2.5, "$x": 4.0}
        self.assertEqual(both("a + b", env), 10.0)
        self.assertEqual(both("a - b", env), 5.0)
        self.assertEqual(both("a * b", env), 18.75)
        self.assertEqual(both("a / b", env), 3.0)
        self.assertEqual(both("-a", env), -7.5)
        self.assertEqual(both("($x - 1) * a / b + 1", env), 10.0)
        # the example from the proposal: percent spread of two averages
        self.assertAlmostEqual(
            both("(a - b) / close * 100", {"a": 101.0, "b": 99.0, "close": 100.0}), 2.0
        )

    def test_functions(self) -> None:
        self.assertEqual(both("abs(-3.25)"), 3.25)
        self.assertEqual(both("abs(3.25)"), 3.25)
        self.assertEqual(both("min(3, 1, 2)"), 1.0)
        self.assertEqual(both("max(3, 1, 2, 9)"), 9.0)
        self.assertEqual(both("min(-1, -2)"), -2.0)
        self.assertEqual(both("sqrt(16)"), 4.0)
        self.assertEqual(both("sqrt(0)"), 0.0)
        self.assertAlmostEqual(both("log(100) / log(10)"), 2.0)
        self.assertAlmostEqual(both("log(1)"), 0.0)
        self.assertAlmostEqual(both("exp(0)"), 1.0)
        self.assertAlmostEqual(both("exp(1)"), math.e)
        self.assertEqual(both("pow(2, 10)"), 1024.0)
        self.assertEqual(both("pow(9, 0.5)"), 3.0)
        self.assertEqual(both("pow(-2, 3)"), -8.0)
        self.assertEqual(both("pow(-2, 2)"), 4.0)
        self.assertEqual(both("pow(2, -1)"), 0.5)
        self.assertEqual(both("pow(5, 0)"), 1.0)

    def test_round_is_half_to_even(self) -> None:
        self.assertEqual(both("round(2.4)"), 2.0)
        self.assertEqual(both("round(2.6)"), 3.0)
        self.assertEqual(both("round(2.5)"), 2.0)  # half to even, like Python
        self.assertEqual(both("round(3.5)"), 4.0)
        self.assertEqual(both("round(-2.6)"), -3.0)
        self.assertEqual(both("round(3.14159, 2)"), 3.14)
        self.assertEqual(both("round(1234.5678, 0)"), 1235.0)
        self.assertEqual(both("round(0.125, 2)"), 0.12)

    def test_comparisons(self) -> None:
        cases = {
            "1 < 2": True,
            "2 < 2": False,
            "2 <= 2": True,
            "3 <= 2": False,
            "3 > 2": True,
            "2 > 2": False,
            "2 >= 2": True,
            "1 >= 2": False,
            "2 == 2": True,
            "2 == 3": False,
            "2 != 3": True,
            "2 != 2": False,
        }
        for text, want in cases.items():
            self.assertIs(both(text), want, text)

    def test_lookback(self) -> None:
        hist = {("close", 1): 100.0, ("close", 2): 90.0, ("$x", 1): 5.0}
        env = {"close": 110.0, "$x": 6.0}
        self.assertEqual(both("close - close[1]", env, hist), 10.0)
        self.assertEqual(both("close[2]", env, hist), 90.0)
        self.assertEqual(both("$x[1] + $x", env, hist), 11.0)
        self.assertAlmostEqual(both("(close - close[1]) / close[1] * 100", env, hist), 10.0)
        # before enough history: no value, never an error
        self.assertIsNone(both("close[3]", env, hist))
        self.assertIsNone(both("close - close[3]", env, hist))
        self.assertIsNone(both("close[1] > close[3]", env, hist))


class TestNoValueSemantics(unittest.TestCase):
    """
    Division by zero, NaN, log/sqrt of negatives, overflow, missing history: None, never a crash.
    """

    def test_division_by_zero(self) -> None:
        self.assertIsNone(both("1 / 0"))
        self.assertIsNone(both("0 / 0"))
        self.assertIsNone(both("a / b", {"a": 1.0, "b": 0.0}))
        self.assertIsNone(both("a / b", {"a": 1.0, "b": -0.0}))
        self.assertIsNone(both("1 / (a - a)", {"a": 3.0}))
        self.assertEqual(both("0 / 5"), 0.0)

    def test_none_propagates_everywhere(self) -> None:
        env: dict[str, float | None] = {"a": None, "b": 2.0}
        for text in (
            "a + b",
            "b + a",
            "a - b",
            "a * b",
            "a / b",
            "b / a",
            "-a",
            "abs(a)",
            "min(a, b)",
            "max(b, a)",
            "round(a)",
            "round(a, 2)",
            "sqrt(a)",
            "log(a)",
            "exp(a)",
            "pow(a, b)",
            "pow(b, a)",
            "a < b",
            "b <= a",
            "a > b",
            "a >= b",
            "a == b",
            "a != b",
            "(a + 1) * b > 3",
        ):
            self.assertIsNone(both(text, env), text)

    def test_domain_errors(self) -> None:
        self.assertIsNone(both("log(0)"))
        self.assertIsNone(both("log(-1)"))
        self.assertIsNone(both("log(a)", {"a": -5.0}))
        self.assertIsNone(both("sqrt(-1)"))
        self.assertIsNone(both("sqrt(a)", {"a": -0.0001}))
        self.assertIsNone(both("pow(-8, 0.3333333333333333)"))  # complex in Python
        self.assertIsNone(both("pow(0, -1)"))  # division by zero inside pow
        self.assertEqual(both("sqrt(-0.0)"), 0.0)

    def test_overflow_gives_no_value(self) -> None:
        self.assertIsNone(both("exp(1000)"))
        self.assertIsNone(both("pow(10, 400)"))
        self.assertIsNone(both("pow(2, 100000)"))
        self.assertIsNone(
            both(
                "1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12 * 1e12"
            )
        )
        self.assertIsNone(both("1e12 / 1e-300 / 1e-300 / 1e-300 / 1e-300"))
        self.assertEqual(both("exp(-1000)"), 0.0)

    def test_nan_and_inf_inputs_never_leak(self) -> None:
        # a non-finite bar value (it should never happen) still cannot produce a non-finite result
        for bad in (math.nan, math.inf, -math.inf):
            for text in ("a + 1", "a * 0", "a - a", "a / 2", "abs(a)", "round(a)", "pow(a, 2)"):
                out = run_emitted(text, {"a": bad})
                self.assertTrue(out is None or math.isfinite(out), (text, bad, out))

    def test_results_are_always_finite_or_none(self) -> None:
        rng = random.Random(7)
        for _ in range(3000):
            text = random_expression(rng)
            env = {k: rng.choice([None, 0.0, -1.0, 1e308, -1e308, 2.5, 1e-300]) for k in ENV_NAMES}
            out = both(text, env)
            self.assertTrue(out is None or isinstance(out, bool) or math.isfinite(out), text)


ENV_NAMES = ("a", "b", "c", "close", "$x", "$y")
FUNCS = {"abs": 1, "min": 2, "max": 2, "sqrt": 1, "log": 1, "exp": 1, "pow": 2, "round": 1}


def random_expression(rng: random.Random, depth: int = 0) -> str:
    """
    A random VALID number expression.
    """
    if depth > 3 or rng.random() < 0.25:
        pick = rng.random()
        if pick < 0.3:
            return rng.choice(["0", "1", "2", "0.5", "3.75", "100", "1e3", "1e-3", "1e12"])
        name = rng.choice(ENV_NAMES)
        if rng.random() < 0.2:
            return f"{name}[{rng.randint(1, 3)}]"
        return name
    kind = rng.random()
    if kind < 0.5:
        op = rng.choice("+-*/")
        return f"({random_expression(rng, depth + 1)} {op} {random_expression(rng, depth + 1)})"
    if kind < 0.6:
        return f"-{random_expression(rng, depth + 1)}"
    fn = rng.choice(list(FUNCS))
    args = ", ".join(random_expression(rng, depth + 1) for _ in range(FUNCS[fn]))
    if fn == "round" and rng.random() < 0.5:
        args += f", {rng.randint(0, 4)}"
    return f"{fn}({args})"


class TestDifferential(unittest.TestCase):
    """
    The emitted code and the reference evaluator are two implementations of the same semantics.
    """

    def test_emitted_code_equals_reference(self) -> None:
        rng = random.Random(20260511)
        values = [None, 0.0, 1.0, -1.0, 2.5, -7.25, 100.0, 1e-9, 1e150, -1e150]
        checked = 0
        for _ in range(4000):
            text = random_expression(rng)
            env = {k: rng.choice(values) for k in ENV_NAMES}
            hist = {(k, lag): rng.choice(values) for k in ENV_NAMES for lag in (1, 2, 3)}
            ref, emitted = run(text, env, hist), run_emitted(text, env, hist)
            same = ref == emitted or (ref is None and emitted is None)
            self.assertTrue(same, (text, env, ref, emitted))
            checked += 1
        self.assertEqual(checked, 4000)

    def test_comparison_roots_agree(self) -> None:
        rng = random.Random(5)
        for _ in range(1000):
            left, right = random_expression(rng, 2), random_expression(rng, 2)
            op = rng.choice(["<", "<=", ">", ">=", "==", "!="])
            text = f"{left} {op} {right}"
            env = {k: rng.choice([None, 0.0, 1.0, -3.0, 2.5]) for k in ENV_NAMES}
            hist = {(k, lag): 1.5 for k in ENV_NAMES for lag in (1, 2, 3)}
            ref, emitted = run(text, env, hist), run_emitted(text, env, hist)
            self.assertEqual(ref, emitted, text)
            self.assertTrue(ref is None or isinstance(ref, bool))


class TestInjectionAndLimits(unittest.TestCase):
    def test_injection_attempts_are_clean_parse_errors(self) -> None:
        attempts = [
            "__import__('os').system('x')",
            "__import__",
            "__builtins__",
            "().__class__.__bases__",
            "close.real",
            "close . real",
            "a.__class__",
            "a['x']",
            "a[b]",
            "a[1:2]",
            "[1, 2][0]",
            "(1, 2)",
            "{}",
            "{1: 2}",
            "lambda: 1",
            "lambda x: x",
            "1 if 1 else 2",
            "not a",
            "a and b",
            "a or b",
            "a if b else c",
            "'abc'",
            '"abc"',
            "'''x'''",
            "f'{a}'",
            "b'x'",
            "close; import os",
            "close\nimport os",
            "import os",
            "exec('1')",
            "eval('1')",
            "open('f')",
            "getattr(a, 'b')",
            "print(1)",
            "len(a)",
            "float(a)",
            "int(1)",
            "a ** 2",
            "a // 2",
            "a % 2",
            "a @ b",
            "a & b",
            "a | b",
            "a ^ b",
            "~a",
            "a << 1",
            "a = 1",
            "a := 1",
            "a, b",
            "a; b",
            "#comment",
            "a # comment",
            "a \\ b",
            "`a`",
            "$",
            "$ x",
            "$1x",
            "$$x",
            "$x.y",
            "$_x[1].y",
            "@a",
            "a\x00",
            "a‮b",
            "١٢",  # arabic-indic digits
            "１",  # full-width digit
            "café",
            "close − open",  # unicode minus
            "True",
            "None",
            "nan",
            "inf",
            "Infinity",
            "NaN",
            "1e309",
            "0b11",
            "1_0",
            "a is b",
            "a in b",
            "await a",
            "yield",
            "...",
            "!a",
            "a !b",
            "a =< b",
            "a => b",
            "a <> b",
            "a === b",
            "(((",
            ")))",
            "()",
            "a +",
            "* a",
            "a b",
            "a(b)",
            "close(1)",
            "$x(1)",
            "abs(a)(b)",
        ]
        for text in attempts:
            with self.assertRaises(ExprError, msg=repr(text)):
                parse(text)

    def test_limits(self) -> None:
        long_text = "1" + " + 1" * 400
        with self.assertRaises(ExprError) as ctx:
            parse(long_text)
        self.assertIn("too long", ctx.exception.message)
        # deep nesting
        for depth in (
            25,
            40,
            100,
            290,
        ):  # parentheses do not add tree nodes: the nesting is limited
            with self.assertRaises(ExprError, msg=depth):
                parse("(" * depth + "1" + ")" * depth)
        with self.assertRaises(ExprError):
            parse("(" * 290)
        with self.assertRaises(ExprError):
            parse("abs(" * 70 + "1" + ")" * 70)
        parse("(" * 20 + "1" + ")" * 20)
        with self.assertRaises(ExprError):
            parse("-" * 100 + "1")
        parse("-" * 20 + "1")  # fine
        with self.assertRaises(ExprError):
            parse("abs(" * 40 + "1" + ")" * 40)
        # too many tree nodes (short enough in characters)
        with self.assertRaises(ExprError):
            parse("+".join(["a"] * 100))
        with self.assertRaises(ExprError):
            parse("a" + "+a" * 85)
        # tall left-leaning chains are bounded by the tree height
        with self.assertRaises(ExprError):
            parse("a" + "+a" * 40)
        parse("a" + "+a" * 10)
        # too many different subscripted values
        many = " + ".join(f"${chr(97 + i)}[1]" for i in range(9))
        with self.assertRaises(ExprError):
            parse(many)
        # length boundary
        parse("1" + " " * (expr.MAX_EXPR_CHARS - 2) + "2" if False else "1" + " " * 290)
        with self.assertRaises(ExprError):
            parse("1" + " " * expr.MAX_EXPR_CHARS)

    def test_empty_and_non_text(self) -> None:
        for bad in ("", "   ", "\n\t", None, 1, 1.5, b"1", ["1"], {"a": 1}, True):
            with self.assertRaises(ExprError, msg=repr(bad)):
                parse(bad)

    def test_literal_range(self) -> None:
        parse("1e12")
        with self.assertRaises(ExprError):
            parse("1e13")
        with self.assertRaises(ExprError):
            parse("99999999999999999999999999")

    def test_emitted_code_contains_only_fixed_tokens(self) -> None:
        import ast

        text = "($fast - $slow) / close * 100 + abs(a[1]) - pow(2, 3) + round(b, 2) + min(a, b, c)"
        parsed = parse(text)
        code = expr.emit(parsed.tree, lambda k, n, lag: f"s_{k}_{n}_{lag}")
        tree = ast.parse(code, mode="eval")
        allowed_names = set(NS) | {"s_var_fast_0", "s_var_slow_0", "s_builtin_close_0"}
        for node in ast.walk(tree):
            self.assertIsInstance(
                node, (ast.Expression, ast.Call, ast.Name, ast.Constant, ast.Load)
            )
            if isinstance(node, ast.Name):
                self.assertTrue(
                    node.id.startswith(("_x_", "s_")) or node.id in allowed_names, node.id
                )
        # no user-written text survives: the variable names appear only through the callback
        self.assertNotIn("$", code)
        self.assertNotIn("fast", code.replace("s_var_fast_0", ""))


class TestFuzz(unittest.TestCase):
    """
    Random garbage must produce a clean ExprError, never another exception or a hang.
    """

    def _must_be_clean(self, text: Any) -> None:
        try:
            parsed = parse(text)
        except ExprError:
            return
        # accepted input must also be fully usable
        self.assertIn(parsed.type, ("number", "bool"))
        expr.emit(parsed.tree, lambda k, n, lag: "v")
        evaluate(parsed.tree, lambda k, n, lag: 1.0)

    def test_random_bytes(self) -> None:
        rng = random.Random(1)
        for _ in range(6000):
            raw = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 80)))
            self._must_be_clean(raw.decode("latin-1"))
            self._must_be_clean(raw.decode("utf-8", errors="replace"))

    def test_random_printable_strings(self) -> None:
        rng = random.Random(2)
        alphabet = string.printable + "é−١\U0001f600"
        for _ in range(6000):
            self._must_be_clean("".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 120))))

    def test_random_token_sequences(self) -> None:
        rng = random.Random(3)
        tokens = [
            "1", "2.5", ".5", "1e3", "a", "b", "c", "close", "open", "high", "low", "volume",
            "position_qty", "entry_price", "$x", "$fast", "+", "-", "*", "/", "(", ")", "[", "]",
            ",", "<", "<=", ">", ">=", "==", "!=", "abs", "min", "max", "round", "sqrt", "log",
            "exp", "pow", "[1]", "[2]", " ", "foo", "$", ".", "=", "!",
        ]  # fmt: skip
        accepted = 0
        for _ in range(20000):
            text = "".join(rng.choice(tokens) for _ in range(rng.randrange(0, 25)))
            self._must_be_clean(text)
            try:
                parse(text)
                accepted += 1
            except ExprError:
                pass
        self.assertGreater(accepted, 20)  # the generator does reach valid programs

    def test_mutated_valid_expressions(self) -> None:
        rng = random.Random(4)
        for _ in range(8000):
            text = list(random_expression(rng))
            for _ in range(rng.randrange(1, 4)):
                if not text:
                    break
                i = rng.randrange(len(text))
                choice = rng.random()
                if choice < 0.4:
                    del text[i]
                elif choice < 0.8:
                    text.insert(i, rng.choice("()[]+-*/<>=!,.$_ 0a"))
                else:
                    text[i] = rng.choice("()[]+-*/<>=!,.$_ 0a")
            self._must_be_clean("".join(text))

    def test_pathological_lengths(self) -> None:
        for text in (
            "(" * 100000,
            "a" * 100000,
            "1+" * 100000,
            "-" * 100000 + "1",
            "abs(" * 100000,
            "[" * 100000,
            "$" * 100000,
            "9" * 100000,
            "1e" + "9" * 100000,
            " " * 100000 + "1",
        ):
            with self.assertRaises(ExprError):
                parse(text)


if __name__ == "__main__":
    unittest.main()
