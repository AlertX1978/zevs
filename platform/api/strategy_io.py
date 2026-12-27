"""
Patch D17: strategy export / import (one `.zsl.json` file; `.nsl.json` files of before D67b still import).

Export builds a self-describing document from a stored version row (graph, input variables, compile
info and the generated Python, the latter for reference only). Import reads such a document and takes
ONLY the graph and the name from it: the embedded code, hashes and compile info are never trusted,
the new strategy is always validated and compiled by this platform's compiler.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# Patch D67b: new exports carry the new marker and the new extension. Files made before the rename carry the
# old ones and must keep importing, so both are accepted (never remove the old entries).
FORMAT = "zevs-strategy-lab/strategy"
OLD_FORMAT = "nautilus-strategy-lab/strategy"
ACCEPTED_FORMATS = (FORMAT, OLD_FORMAT)
FORMAT_VERSION = 1
IMPORT_MAX_BYTES = 2 * 1024 * 1024
NAME_MAX = 120
FILENAME_BASE_MAX = 60
FILE_SUFFIX = ".zsl.json"
OLD_FILE_SUFFIX = ".nsl.json"
ACCEPTED_SUFFIXES = (FILE_SUFFIX, OLD_FILE_SUFFIX)


class StrategyFileError(Exception):
    """
    A file that cannot be imported (`status` is the HTTP status, `code` the API error code).
    """

    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    stamp = datetime.fromtimestamp(float(ts), UTC).isoformat(timespec="seconds")
    return stamp.replace("+00:00", "Z")


def safe_filename(name: str, version: int) -> str:
    """
    `<name>-v<version>.zsl.json`, ASCII only, no path or quoting characters, bounded length.
    """
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_name).strip("-")[:FILENAME_BASE_MAX].strip("-")
    return f"{slug or 'strategy'}-v{int(version)}{FILE_SUFFIX}"


def build_export(
    *, name: str, row: dict[str, Any], description: str | None = None, now: float
) -> dict[str, Any]:
    """
    The export document for one stored version row (`strategy_versions`). Only whitelisted columns
    are read; nothing from deployments, settings or accounts is ever part of it.
    """
    graph = json.loads(row["graph_json"])
    info = json.loads(row["info_json"] or "{}")
    strategy: dict[str, Any] = {"name": name}
    if description:
        strategy["description"] = description
    version: dict[str, Any] = {
        "number": row["version"],
        "created_at": iso(row["created_at"]),
        "compiler_version": row["compiler_version"],
        "compile_ok": bool(row["compile_ok"]),
        "graph_sha256": row["graph_sha256"],
        "code_sha256": row["code_sha256"],
    }
    if row.get("note"):
        version["note"] = row["note"]
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "exported_at": iso(now),
        "strategy": strategy,
        "version": version,
        "graph": graph,
        "inputs": info.get("inputs", []),
        "info": info,
        "code": row["code"],
    }


@dataclass
class ParsedImport:
    name: str
    graph: dict[str, Any]
    file_compiler_version: int | None
    file_graph_sha256: str | None


def _clean_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join("".join(ch for ch in value if ch.isprintable()).split())
    return cleaned[:NAME_MAX].strip() or None


def clean_name(value: Any) -> str | None:
    """
    A strategy name as an import stores it (Patch D41: also used for a name given with a file).
    """
    return _clean_name(value)


def parse_import(raw: bytes) -> ParsedImport:
    """
    Check a file's bytes and extract what an import may use. Raises `StrategyFileError`.
    """
    if len(raw) > IMPORT_MAX_BYTES:
        raise StrategyFileError(
            "body_too_large",
            f"strategy file is too large (limit {IMPORT_MAX_BYTES // (1024 * 1024)} MB)",
            413,
        )
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise StrategyFileError(
            "not_json", "the file is not valid JSON (expected a .zsl.json strategy file)", 400
        ) from exc
    if not isinstance(doc, dict) or doc.get("format") not in ACCEPTED_FORMATS:
        raise StrategyFileError("bad_format", f'not a strategy file: "format" must be "{FORMAT}"')
    fv = doc.get("format_version")
    if isinstance(fv, bool) or not isinstance(fv, int) or fv != FORMAT_VERSION:
        raise StrategyFileError(
            "unsupported_format_version",
            f"unsupported format_version {fv!r}: this platform reads version {FORMAT_VERSION}",
        )
    graph = doc.get("graph")
    if not isinstance(graph, dict):
        raise StrategyFileError("bad_graph", 'the file has no "graph" object')
    strategy = doc.get("strategy")
    name = _clean_name(strategy.get("name") if isinstance(strategy, dict) else None)
    name = name or _clean_name(graph.get("name")) or "Imported strategy"
    version = doc.get("version")
    cv = version.get("compiler_version") if isinstance(version, dict) else None
    gh = version.get("graph_sha256") if isinstance(version, dict) else None
    return ParsedImport(
        name=name,
        graph=graph,
        file_compiler_version=cv if isinstance(cv, int) and not isinstance(cv, bool) else None,
        file_graph_sha256=gh if isinstance(gh, str) else None,
    )


def unique_name(name: str, existing: set[str]) -> str:
    """
    `name` if free (case-insensitive), else "name (imported)", "name (imported 2)", ...
    """
    taken = {e.casefold() for e in existing}
    if name.casefold() not in taken:
        return name
    n = 1
    while True:
        suffix = " (imported)" if n == 1 else f" (imported {n})"
        candidate = name[: NAME_MAX - len(suffix)].rstrip() + suffix
        if candidate.casefold() not in taken:
            return candidate
        n += 1
