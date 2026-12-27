"""
Static safety checks for strategy modules.

Every compiled module is parsed with `ast` and its imports are checked against an allowlist.
Free-form (custom) code additionally gets a banned-name scan. These checks are
defence in depth: for free-form code the real security boundary is the network-less,
read-only, unprivileged sandbox container.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

# `__future__` is allowed for `from __future__ import annotations` (it imports nothing at runtime).
ALLOWED_IMPORT_ROOTS = frozenset(
    {"nautilus_trader", "decimal", "math", "collections", "typing", "__future__"},
)

# Names that give code a way out of the allowlist or onto the filesystem/process.
BANNED_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "globals",
        "locals",
        "vars",
        "input",
        "breakpoint",
        "getattr",
        "setattr",
        "delattr",
        "memoryview",
        "exit",
        "quit",
    },
)
BANNED_ATTRS = frozenset(
    {
        "__class__",
        "__bases__",
        "__subclasses__",
        "__mro__",
        "__globals__",
        "__builtins__",
        "__code__",
        "__dict__",
        "__import__",
        "__loader__",
        "__spec__",
        "__getattribute__",
    },
)


@dataclass(frozen=True)
class SafetyIssue:
    line: int
    message: str

    def to_json(self) -> dict[str, object]:
        return {"line": self.line, "message": self.message}


def _import_issues(tree: ast.AST) -> list[SafetyIssue]:
    issues: list[SafetyIssue] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORT_ROOTS:
                    issues.append(
                        SafetyIssue(node.lineno, f"import of {alias.name!r} is not allowed")
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                issues.append(SafetyIssue(node.lineno, "relative imports are not allowed"))
                continue
            module = node.module or ""
            if module.split(".")[0] not in ALLOWED_IMPORT_ROOTS:
                issues.append(SafetyIssue(node.lineno, f"import from {module!r} is not allowed"))
    return issues


def _name_issues(tree: ast.AST) -> list[SafetyIssue]:
    issues: list[SafetyIssue] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            issues.append(SafetyIssue(node.lineno, f"use of {node.id!r} is not allowed"))
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_ATTRS:
            issues.append(SafetyIssue(node.lineno, f"access to {node.attr!r} is not allowed"))
    return issues


def check_source(source: str, *, strict_names: bool = False) -> list[SafetyIssue]:
    """
    Parse `source` and return every safety issue (empty list = passed).

    `strict_names=True` adds the banned-name scan used for free-form code.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [SafetyIssue(exc.lineno or 0, f"syntax error: {exc.msg}")]
    issues = _import_issues(tree)
    if strict_names:
        issues.extend(_name_issues(tree))
    return sorted(issues, key=lambda i: i.line)
