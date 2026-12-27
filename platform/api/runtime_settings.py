"""
Shim for the runtime settings document shared with the node (`node/runtime_settings.py`).
"""

from __future__ import annotations

from ._shared import load

load("runtime_settings", globals())
