"""
Deterministic visual-graph -> NautilusTrader v2 strategy compiler.

`compile_graph(raw_graph)` validates the graph, renders the module from vetted templates,
and re-checks the generated source (`ast.parse` + import allowlist). The same graph always
produces byte-identical code and therefore the same `code_sha256`.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from . import codegen, graph, registry, safety
from .graph import Analysis, Issue


@dataclass
class CompileResult:
    """
    Output of `compile_graph`.
    """

    ok: bool
    issues: list[Issue] = field(default_factory=list)
    code: str | None = None
    code_sha256: str | None = None
    graph_sha256: str | None = None
    info: dict[str, Any] = field(default_factory=dict)
    compiler_version: int = codegen.COMPILER_VERSION

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "code_sha256": self.code_sha256,
            "graph_sha256": self.graph_sha256,
            "compiler_version": self.compiler_version,
            "info": self.info,
            "errors": [i.to_json() for i in self.issues if i.severity == "error"],
            "warnings": [i.to_json() for i in self.issues if i.severity == "warning"],
        }


def sha256_text(text: str) -> str:
    """
    SHA-256 hex digest of UTF-8 text.
    """
    return hashlib.sha256(text.encode()).hexdigest()


def compile_graph(raw: Any) -> CompileResult:
    """
    Validate and compile a raw graph document.
    """
    analysis: Analysis = graph.analyze(raw)
    if not analysis.ok:
        return CompileResult(ok=False, issues=analysis.issues)
    code = codegen.generate(analysis)
    problems = safety.check_source(code)
    if problems:  # a template bug, never user input
        issues = [
            *analysis.issues,
            *(Issue("error", "unsafe_output", f"line {p.line}: {p.message}") for p in problems),
        ]
        return CompileResult(ok=False, issues=issues)
    return CompileResult(
        ok=True,
        issues=analysis.issues,
        code=code,
        code_sha256=sha256_text(code),
        graph_sha256=graph.graph_hash(analysis),
        info=analysis.info,
    )


__all__ = [
    "CompileResult",
    "analyze",
    "compile_graph",
    "registry",
    "safety",
    "sha256_text",
]

analyze = graph.analyze
