"""
Guards against malformed input (Patch DB1): one bad message or value must never hurt more than itself.

Two sides:

* **In** (parser, cache snapshot, node status): `loads_checked` is `json.loads` that also rejects text
  decoding to a lone surrogate (it cannot be encoded as UTF-8, so it would make every JSON response
  that holds it fail) and turns the `RecursionError` of absurdly nested JSON into a `ValueError`.
  Numbers are handled where each field is parsed (`parser._dec`, `telemetry._num`).
* **Out** (REST routes, WebSocket, defence in depth): `safe_response.SafeJSONResponse` and `dumps_compact` serialize
  as before and, only if that fails on a bad value, replace the offending values (a non-finite number
  becomes `null`, a lone surrogate becomes `?`) and answer. The failure is logged (rate limited) and
  counted in `STATS`, never silent.

The valid path costs one `in` test per payload and a `try`; nothing is walked unless a lone surrogate
escape (`\\ud...`) is present in the text or serialization already failed.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import deque
from typing import Any

LOG = logging.getLogger("dashboard.safe")

STATS = {"render_failures": 0, "scrubbed_values": 0}
LOG_EVERY_S = 60.0
_last_logged = float("-inf")


def _bad_text(text: str) -> bool:
    """
    Return whether `text` holds a lone surrogate (it cannot be encoded as UTF-8).
    """
    if text.isascii():
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def contains_lone_surrogate(value: Any) -> bool:
    """
    Return whether any string or dict key inside a decoded JSON value holds a lone surrogate.

    Iterative, so a deeply nested value cannot exhaust the stack.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _bad_text(item):
                return True
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str) and _bad_text(key):
                    return True
                stack.append(child)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def loads_checked(text: str) -> Any:
    """
    `json.loads` for untrusted text: raises `ValueError` for invalid JSON, for JSON nested too deeply
    to decode, and for JSON holding a lone surrogate (`TypeError` only for a value that is no text).
    """
    if text.__class__ is not str and isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8")  # UnicodeDecodeError is a ValueError
    try:
        value = json.loads(text)
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc
    # A lone surrogate comes from a `\ud800` style escape (valid UTF-8 cannot carry one); the cheap
    # substring test keeps the walk off the valid path (a legal surrogate pair is walked and passes)
    if "\\u" in text or not text.isascii():
        if contains_lone_surrogate(value):
            raise ValueError("lone surrogate in JSON text")
    return value


def finite_float(value: Any) -> float | None:
    """
    `float(value)` for an int or float, or `None` if it is not a number, not finite, or too large.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


# ------------------------------------------------------------------ the way out


MAX_SCRUB_DEPTH = 100  # real answers are a dozen levels deep; a cycle or absurd nesting ends here


def scrub(value: Any, _depth: int = 0) -> Any:
    """
    Return a copy of a JSON-like value without what makes serialization fail: a non-finite float
    (also as a dict key) becomes `None` (as a key: its text), a lone surrogate in a string or key
    becomes `?`, anything nested deeper than `MAX_SCRUB_DEPTH` (a cycle) becomes `None`. Never raises
    for such values; each replacement is counted in `STATS["scrubbed_values"]`.
    """
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        STATS["scrubbed_values"] += 1
        return None
    if isinstance(value, str):
        if not _bad_text(value):
            return value
        STATS["scrubbed_values"] += 1
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, (dict, list, tuple, set, frozenset, deque)):
        if _depth >= MAX_SCRUB_DEPTH:
            STATS["scrubbed_values"] += 1
            return None
        if isinstance(value, dict):
            return {_scrub_key(k, _depth): scrub(v, _depth + 1) for k, v in value.items()}
        return [scrub(v, _depth + 1) for v in value]
    return value


def _scrub_key(key: Any, depth: int) -> Any:
    if isinstance(key, float) and not math.isfinite(key):
        STATS["scrubbed_values"] += 1
        return str(key)
    return scrub(key, depth) if isinstance(key, str) else key


def replace_lone_surrogates(value: Any, _depth: int = 0) -> Any:
    """
    A copy of a decoded JSON value (a stored document) in which every string and dict key holding a
    lone surrogate has it replaced by `?`. Numbers and everything else are left alone; nesting deeper
    than `MAX_SCRUB_DEPTH` is returned as it is.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8") if _bad_text(value) else value
    if _depth >= MAX_SCRUB_DEPTH:
        return value
    if isinstance(value, dict):
        return {
            replace_lone_surrogates(k, _depth + 1): replace_lone_surrogates(v, _depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [replace_lone_surrogates(v, _depth + 1) for v in value]
    return value


class Throttle:
    """
    "At most once every `every` seconds" for a log line (used per owner, so a test or a restart of
    the owner starts fresh).
    """

    def __init__(self, every: float = LOG_EVERY_S) -> None:
        self.every = every
        self._last = float("-inf")

    def due(self) -> bool:
        now = time.monotonic()
        if now - self._last >= self.every:
            self._last = now
            return True
        return False


def note_failure(where: str, exc: BaseException) -> None:
    """
    Count a serialization failure caused by a bad value and log it (first one, then once a minute).
    """
    global _last_logged
    STATS["render_failures"] += 1
    now = time.monotonic()
    if now - _last_logged >= LOG_EVERY_S:
        _last_logged = now
        LOG.error(
            "%s carried a value JSON cannot hold (%s: %s); the bad value is replaced and the "
            "answer sent (%d failures so far)",
            where,
            type(exc).__name__,
            exc,
            STATS["render_failures"],
        )


def dumps_compact(payload: Any) -> str:
    """
    Compact JSON for the WebSocket; a bad value is replaced instead of silencing the push.
    """
    try:
        return json.dumps(payload, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError) as exc:
        note_failure("WebSocket message", exc)
        return json.dumps(scrub(payload), separators=(",", ":"), allow_nan=False)
