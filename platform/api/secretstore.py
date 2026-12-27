"""
Shim for the encrypted key store shared with the node (`node/secretstore.py`).
"""

from __future__ import annotations

from ._shared import load

load("secretstore", globals())
