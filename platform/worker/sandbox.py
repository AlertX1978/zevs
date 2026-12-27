"""
Restricted loading of strategy modules (defence in depth).

The strategy source is executed with its OWN `__builtins__`: `__import__` only resolves allowlisted
modules, and `open`, `eval`, `exec`, `compile`, `input`, `breakpoint`, ... are removed. Modules
imported by NautilusTrader itself are not affected because they keep the normal builtins.

This is NOT a security boundary (Python cannot be reliably sandboxed in-process). The boundary
is the container: no network, no secrets, read-only root, unprivileged user, resource limits.
"""

from __future__ import annotations

import builtins
import types
from typing import Any

ALLOWED_IMPORT_ROOTS = frozenset(
    {"nautilus_trader", "decimal", "math", "collections", "typing", "__future__"},
)
REMOVED_BUILTINS = (
    "open",
    "eval",
    "exec",
    "compile",
    "input",
    "breakpoint",
    "exit",
    "quit",
    "help",
    "globals",
    "locals",
    "vars",
    "memoryview",
)


class ImportBlocked(ImportError):
    """
    Raised when strategy code tries to import a module outside the allowlist.
    """


def _guarded_import(
    name: str,
    globals_: dict | None = None,
    locals_: dict | None = None,
    fromlist: tuple = (),
    level: int = 0,
) -> types.ModuleType:
    root = name.split(".")[0]
    if level != 0 or root not in ALLOWED_IMPORT_ROOTS:
        raise ImportBlocked(f"import of {name!r} is not allowed in strategy code")
    return builtins.__import__(name, globals_, locals_, fromlist, level)


def restricted_builtins() -> dict[str, Any]:
    """
    Return a copy of the builtins with the dangerous names removed and `__import__` guarded.
    """
    table = dict(vars(builtins))
    for name in REMOVED_BUILTINS:
        table.pop(name, None)
    table["__import__"] = _guarded_import
    return table


def load_strategy_module(source: str, module_name: str = "user_strategy") -> types.ModuleType:
    """
    Execute `source` in a fresh module namespace with restricted builtins and return the module.
    """
    module = types.ModuleType(module_name)
    module.__dict__["__builtins__"] = restricted_builtins()
    module.__dict__["__file__"] = f"<{module_name}>"
    code = compile(source, f"<{module_name}>", "exec", dont_inherit=True)
    exec(code, module.__dict__)  # noqa: S102 - the point of this module; see docstring
    return module
