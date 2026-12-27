"""
Shim for the deployment manifest module shared with the node (`node/manifest.py`, stdlib only).

There is ONE implementation of manifest writing/validation. This module loads it from the first
place it exists: `_node_manifest.py` next to this file (copied there by the Docker build), the
repository's `node/manifest.py` (running from a checkout), or `/srv/node/manifest.py` (development
containers that mount `node/`), and re-exports its public names so that
`from . import manifest` / `platform_api.manifest.ManifestError` keep working everywhere.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
_CANDIDATES = (
    _HERE.with_name("_node_manifest.py"),
    _HERE.parents[2] / "node" / "manifest.py",
    Path("/srv/node/manifest.py"),
)


def _load() -> None:
    for path in _CANDIDATES:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("platform_api._node_manifest", path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            globals().update({k: v for k, v in vars(module).items() if not k.startswith("__")})
            return
    raise ImportError("node/manifest.py not found (expected next to this module or in node/)")


_load()
