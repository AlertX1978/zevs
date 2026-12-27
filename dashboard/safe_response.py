"""
`JSONResponse` that survives a bad value in memory (Patch DB1, defence in depth; see `safe.py`).
"""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from .safe import note_failure, scrub


class SafeJSONResponse(JSONResponse):
    """
    Serializes exactly like `JSONResponse`; if that fails on a bad value (a non-finite number, or a
    lone surrogate that is not UTF-8) the offending values are replaced, the failure is counted and
    logged, and the answer is sent. Any other error still raises.
    """

    def render(self, content: Any) -> bytes:
        try:
            return super().render(content)
        except (ValueError, RecursionError) as exc:
            note_failure("HTTP response", exc)
            return super().render(scrub(content))
