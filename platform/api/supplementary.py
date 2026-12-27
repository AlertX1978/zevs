"""
Patch D45a: the temporary refusal of strategies that read another coin's bars (D45c removed it from the deploy path).

Stage D45a builds the compiler and the generated runtime for supplementary coins (Market bars blocks,
`info["feeds"]`). Stage D45b (done) replaced the backtest-side refusals (backtest create, pre-flight, coverage:
see `feeds_backtest.py`). What is left is the deploy side, stage D45c: a
strategy version whose compile has `info["feeds"]` is refused at the deploy check (`# D45c` in
`deployments.py`) with ONE error code and message until the live node's history handover exists. Saving,
compiling, exporting and importing such a strategy keep working.

Stage D45c (live node and web) REMOVED the deploy refusal: `deployments.py` now checks the node's `extra_feeds`
capability and the other coins (registry, product type, traded coin). `CODE`, `MESSAGE` and `refusal_body()` stay
(nothing calls them any more); `feed_summary()` is what the deployment and strategy documents show.
"""

from __future__ import annotations

from typing import Any

# Patch D45c: what the live node prepares (`node/feed_warmup.py` has the same numbers; a test pins that they are
# equal): at most MAX_FEED_HISTORY_BARS bars of history per other coin (need + FEED_HISTORY_MARGIN)
MAX_FEED_HISTORY_BARS = 10_000
FEED_HISTORY_MARGIN = 2

CODE = "feeds_not_supported_yet"
MESSAGE = (
    "supplementary coins are not available in this build yet: a strategy with a Market bars block "
    "(another coin's bars) can be built, saved, compiled, exported and imported, but not backtested "
    "or deployed in this build"
)


def uses_feeds(info: dict[str, Any] | None) -> bool:
    """
    Whether a compile's `info` has supplementary coins (used Market bars blocks).
    """
    return bool((info or {}).get("feeds"))


def refusal_body() -> dict[str, Any]:
    """
    The JSON body of the refusal (`error` + `message`, like every other error of the API).
    """
    return {"error": CODE, "message": MESSAGE}


def feed_pairs(info: dict[str, Any] | None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """
    Patch D45d: `(summary, raw info row)` of every other coin of a compile's `info`, in feed order, built in ONE
    pass so a summary is never paired with another coin's row (a row without an `instrument_id` is left out of
    BOTH lists; `feeds_without_instrument` names it). The summary is `{node_id, instrument_id, intervals}` (the
    used timeframes of each block, shortest first).
    """
    out: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for feed in (info or {}).get("feeds") or []:
        if not isinstance(feed, dict) or not feed.get("instrument_id"):
            continue
        frames = [
            str(t["interval"])
            for t in feed.get("timeframes") or []
            if isinstance(t, dict) and t.get("interval") and t.get("used", True)
        ]
        base = [str(feed["base_interval"])] if feed.get("base_interval") else []
        summary = {
            "node_id": feed.get("node_id"),
            "instrument_id": str(feed["instrument_id"]),
            "intervals": frames or base,
        }
        out.append((summary, feed))
    return out


def feed_summary(info: dict[str, Any] | None) -> list[dict[str, Any]]:
    """
    Patch D45c: the other coins of a compile's `info` for documents: `{node_id, instrument_id, intervals}`
    (the used timeframes of each block, shortest first), in feed order; [] without Market bars blocks.
    """
    return [summary for summary, _ in feed_pairs(info)]


def feeds_without_instrument(info: dict[str, Any] | None) -> list[str]:
    """
    Patch D45d: the Market bars blocks of a compile whose row has no `instrument_id` (never in a real compile:
    the compiler refuses a block without one), named by node id (or by position). A deploy check refuses
    them rather than pairing the other rows with the wrong summaries.
    """
    out: list[str] = []
    for position, feed in enumerate((info or {}).get("feeds") or []):
        if not isinstance(feed, dict) or not feed.get("instrument_id"):
            node_id = feed.get("node_id") if isinstance(feed, dict) else None
            out.append(str(node_id) if node_id else f"#{position + 1}")
    return out
