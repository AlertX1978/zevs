"""
Loader for the modules shared with the node (`node/*.py`).

There is ONE implementation of each shared module (deployment manifest, runtime settings, encrypted
key store). The Docker build copies them next to this file as `_node_<name>.py`; when running from
a checkout they are found in `node/`, and in development containers that mount `node/`
at `/srv/node/`. The shims (`manifest.py`, `runtime_settings.py`, `secretstore.py`) re-export the
public names so `from . import manifest` works everywhere.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent


def load(name: str, namespace: dict[str, Any]) -> None:
    """
    Load node module `name` and merge its public names into `namespace` (the shim's globals).
    """
    candidates = (
        _HERE / f"_node_{name}.py",
        _HERE.parents[1] / "node" / f"{name}.py",
        Path("/srv/node") / f"{name}.py",
    )
    for path in candidates:
        if path.is_file():
            module_name = f"platform_api._node_{name}"
            spec = importlib.util.spec_from_file_location(module_name, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
            namespace.update({k: v for k, v in vars(module).items() if not k.startswith("__")})
            return
    raise ImportError(f"node/{name}.py not found (expected next to this module or in node/)")
