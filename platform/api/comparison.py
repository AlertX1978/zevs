"""
Patch D65: a deployment against a backtest of its own period. Pure functions, no I/O, standard library only.

* `live_trade` / `backtest_trade`: one closed trade of the dashboard (live) or of a Realistic result, as one shape;
* `match_trades`: pairs the two lists by side and entry time (one live trade with at most one backtest trade);
* `measure_slippage`: the live slippage per kind (candle close, stop, target) in basis points against the order;
* `build_report`: the pairs, the unmatched trades, the totals, the measured slippage and the notes.

"""

from __future__ import annotations

import bisect
import math
import statistics
from datetime import UTC, datetime
from typing import Any

# A live entry follows the candle close the backtest entered on by seconds. It is matched to the backtest entry of the
# same side that is nearest in time, and never further away than half a candle, at most ENTRY_TOLERANCE_S, at least
# ENTRY_TOLERANCE_MIN_S (candles of a few seconds).
ENTRY_TOLERANCE_S = 30.0
ENTRY_TOLERANCE_MIN_S = 2.0
# Two exits of a matched pair that are further apart than this many minutes ended differently (the mark price
# candles the backtest decides on are one minute long).
EXIT_TOLERANCE_MIN = 2.0
# A live exit with no recorded reason takes its kind from the matched backtest exit when the two exits are at most this
# many seconds apart (Patch D65a). The live node decides within a second, the backtest places the minute's extremes on a
# 15-second grid, a minute leaves room and stays far from a different event.
ASSUMED_EXIT_WINDOW_S = 60.0
# ... and only when the live exit price is at most this many basis points from the price the backtest priced that exit from
# (its reference: the level, or the candle close). A live exit further away is not the same event, so no sample
# is taken from it (Patch D69). Exactly this many basis points is still inside.
ASSUMED_EXIT_MAX_BP = 25.0
# A matched pair whose quantities differ by more than this share (of the live one) is listed as "sizes differ".
SIZE_TOLERANCE_PCT = 10.0
# At least this many matched fills of a kind are needed before the owner can store its measured number.
MIN_MEASURED_FILLS = 5
# The default slippage of a Realistic backtest (the same as the backtester's) and the limits of a stored number.
DEFAULT_SLIPPAGE_BPS = {"candle_close": 1.0, "stop": 5.0, "target": 0.0}
SLIPPAGE_KINDS = ("candle_close", "stop", "target")
BPS_MAX = 100.0
# Rows a report lists; the rest is counted, never dropped silently.
MAX_PAIR_ROWS = 200
MAX_UNMATCHED_ROWS = 100

STOP_CLASSES = ("stop_loss", "trailing_stop", "break_even")
CLASS_LABEL = {
    "stop_loss": "stop loss",
    "take_profit": "take profit",
    "trailing_stop": "trailing stop",
    "break_even": "break-even stop",
    "signal": "strategy exit",
    "unknown": "not known",
}


# ---- reading rows -------------------------------------------------------------------------------
def number(value: Any) -> float | None:
    """
    A finite float from a number or a decimal text; None for anything else.
    """
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def money(value: Any) -> float | None:
    """
    An amount from `{"amount": "1.5", "currency": "USDT"}`, or from a plain number or text.
    """
    if isinstance(value, dict):
        return number(value.get("amount"))
    return number(value)


def parse_time(value: Any) -> float | None:
    """
    Epoch seconds from an epoch number (seconds, milliseconds, microseconds or nanoseconds) or an ISO-8601 text (`Z` or an offset); None when it is neither.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        number_ = float(value)
        size = abs(number_)
        # the dashboard keeps some times in nanoseconds (or milliseconds): a time of the year 2025 is about 1.8e9 in
        # seconds, 1.8e12 in milliseconds, 1.8e15 in microseconds and 1.8e18 in nanoseconds
        if size >= 1e17:
            return number_ / 1e9
        if size >= 1e14:
            return number_ / 1e6
        if size >= 1e11:
            return number_ / 1e3
        return number_
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def iso(ts: float | None) -> str | None:
    """
    UTC ISO-8601 text of epoch seconds, to the second.
    """
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def exit_class(reason: Any) -> str:
    """
    The kind of an exit from the reason the strategy gave: stop_loss, take_profit, trailing_stop, break_even,
    signal (any other reason) or unknown (no reason).
    """
    text = reason.strip().lower() if isinstance(reason, str) else ""
    if not text:
        return "unknown"
    if text.startswith("stop loss"):
        return "stop_loss"
    if text.startswith("take profit"):
        return "take_profit"
    if text.startswith("trailing"):
        return "trailing_stop"
    if text.startswith("break-even") or text.startswith("break even"):
        return "break_even"
    return "signal"


def price_return_pct(side: str, entry: float, exit_: float) -> float:
    """
    The price return of a trade in percent (a short gains when the price falls). Fees are not in it.
    """
    move = exit_ / entry - 1.0
    return (move if side == "LONG" else -move) * 100.0


def _trade(
    side: Any,
    qty: Any,
    entry_ts: Any,
    exit_ts: Any,
    entry_px: Any,
    exit_px: Any,
    pnl: Any,
    reason: Any,
) -> dict[str, Any] | None:
    side_text = str(side).upper() if side is not None else ""
    entry_t, exit_t = parse_time(entry_ts), parse_time(exit_ts)
    entry_p, exit_p = number(entry_px), number(exit_px)
    quantity = number(qty)
    if (
        side_text not in ("LONG", "SHORT")
        or entry_t is None
        or exit_t is None
        or entry_p is None
        or exit_p is None
        or entry_p <= 0
        or exit_p <= 0
    ):
        return None
    return {
        "side": side_text,
        "qty": abs(quantity) if quantity is not None else None,
        "entry_ts": entry_t,
        "exit_ts": exit_t,
        "entry_px": entry_p,
        "exit_px": exit_p,
        "pnl": money(pnl),
        "reason": reason.strip() if isinstance(reason, str) and reason.strip() else None,
        "class": exit_class(reason),
        "return_pct": price_return_pct(side_text, entry_p, exit_p),
    }


def live_trade(row: Any) -> dict[str, Any] | None:
    """
    One closed position of the dashboard (`/api/positions/history` or an earlier session) as a trade; None when the
    row lacks a side, a time or a price.
    """
    if not isinstance(row, dict):
        return None
    trade = _trade(
        row.get("side"),
        row.get("quantity"),
        row.get("ts_opened"),
        row.get("ts_closed"),
        row.get("avg_px_open"),
        row.get("avg_px_close"),
        row.get("realized_pnl"),
        row.get("exit_reason"),
    )
    if trade is not None:
        trade["session"] = row.get("session")
        trade["id"] = row.get("id")
    return trade


def backtest_trade(row: Any) -> dict[str, Any] | None:
    """
    One trade row of a Realistic result, with the fields the backtester adds to it (patch D65).
    """
    if not isinstance(row, dict):
        return None
    trade = _trade(
        row.get("side"),
        row.get("qty"),
        row.get("entry_time"),
        row.get("exit_time"),
        row.get("entry_price"),
        row.get("exit_price"),
        # The live side's profit has no funding in it, so the backtest's side is read without it too
        row["pnl_before_funding"] if "pnl_before_funding" in row else row.get("pnl"),
        row.get("exit_reason"),
    )
    if trade is None:
        return None
    trade["entry_ref"] = number(row.get("entry_reference"))
    trade["exit_ref"] = number(row.get("exit_reference"))
    trade["entry_kind"] = row.get("entry_kind")
    trade["exit_kind"] = row.get("exit_kind")
    trade["gap"] = row.get("exit_gap") is True
    trade["mixed"] = row.get("exit_mixed") is True
    trade["no_level"] = row.get("exit_level_found") is False
    trade["id"] = row.get("id")
    return trade


# ---- matching -----------------------------------------------------------------------------------
def entry_tolerance_s(interval_s: float | None) -> float:
    """
    The widest gap between a live entry and the backtest entry it is matched to: half a candle, at most
    `ENTRY_TOLERANCE_S`, at least `ENTRY_TOLERANCE_MIN_S`.
    """
    if not interval_s or interval_s <= 0:
        return ENTRY_TOLERANCE_S
    return max(ENTRY_TOLERANCE_MIN_S, min(ENTRY_TOLERANCE_S, interval_s / 2.0))


def match_trades(
    live: list[dict[str, Any]], backtest: list[dict[str, Any]], tolerance_s: float
) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    """
    `(pairs, live_only, backtest_only)` as indexes. A live and a backtest trade pair when they have the SAME SIDE and
    their entries are at most `tolerance_s` seconds apart; the nearest pairs are made first, so two entries on
    neighbouring candles each find their own, and a trade belongs to at most one pair.
    """
    by_side: dict[str, list[tuple[float, int]]] = {"LONG": [], "SHORT": []}
    for j, b in enumerate(backtest):
        by_side[b["side"]].append((b["entry_ts"], j))
    for side in by_side:
        by_side[side].sort()
    candidates: list[tuple[float, int, int]] = []
    for i, trade in enumerate(live):
        entries = by_side[trade["side"]]
        keys = [e[0] for e in entries]
        lo = bisect.bisect_left(keys, trade["entry_ts"] - tolerance_s)
        hi = bisect.bisect_right(keys, trade["entry_ts"] + tolerance_s)
        for ts, j in entries[lo:hi]:
            candidates.append((abs(ts - trade["entry_ts"]), i, j))
    candidates.sort()
    used_live: set[int] = set()
    used_bt: set[int] = set()
    pairs: list[tuple[int, int]] = []
    for _gap, i, j in candidates:
        if i in used_live or j in used_bt:
            continue
        used_live.add(i)
        used_bt.add(j)
        pairs.append((i, j))
    pairs.sort()
    live_only = [i for i in range(len(live)) if i not in used_live]
    bt_only = [j for j in range(len(backtest)) if j not in used_bt]
    return pairs, live_only, bt_only


# ---- one pair -----------------------------------------------------------------------------------
def _bps(live_px: float, bt_px: float) -> float:
    return (live_px - bt_px) / bt_px * 1e4


def _pair_row(live: dict[str, Any], bt: dict[str, Any]) -> dict[str, Any]:
    exit_gap_s = live["exit_ts"] - bt["exit_ts"]
    why: list[str] = []
    live_class, bt_class = live["class"], bt["class"]
    if live_class != "unknown" and bt_class != "unknown" and live_class != bt_class:
        why.append(
            f"live ended on a {CLASS_LABEL[live_class]}, the backtest on a {CLASS_LABEL[bt_class]}"
        )
    if abs(exit_gap_s) > EXIT_TOLERANCE_MIN * 60.0:
        why.append(
            f"the exits are {abs(exit_gap_s) / 60.0:.1f} minutes apart (more than {EXIT_TOLERANCE_MIN:g})"
        )
    qty_live, qty_bt = live["qty"], bt["qty"]
    sizes_differ = (
        qty_live is not None
        and qty_bt is not None
        and qty_live > 0
        and abs(qty_live - qty_bt) / qty_live * 100.0 > SIZE_TOLERANCE_PCT
    )
    return {
        "side": live["side"],
        "entry_time_live": iso(live["entry_ts"]),
        "entry_time_backtest": iso(bt["entry_ts"]),
        "entry_diff_s": round(live["entry_ts"] - bt["entry_ts"], 1),
        "entry_price_live": live["entry_px"],
        "entry_price_backtest": bt["entry_px"],
        "entry_diff_bps": round(_bps(live["entry_px"], bt["entry_px"]), 2),
        "exit_time_live": iso(live["exit_ts"]),
        "exit_time_backtest": iso(bt["exit_ts"]),
        "exit_diff_s": round(exit_gap_s, 1),
        "exit_price_live": live["exit_px"],
        "exit_price_backtest": bt["exit_px"],
        "exit_diff_bps": round(_bps(live["exit_px"], bt["exit_px"]), 2),
        "exit_kind_live": live_class,
        "exit_kind_backtest": bt_class,
        "exit_reason_live": live["reason"],
        "exit_reason_backtest": bt["reason"],
        "return_pct_live": round(live["return_pct"], 4),
        "return_pct_backtest": round(bt["return_pct"], 4),
        "return_diff_pct": round(live["return_pct"] - bt["return_pct"], 4),
        "qty_live": qty_live,
        "qty_backtest": qty_bt,
        "sizes_differ": sizes_differ,
        "pnl_live": live["pnl"],
        "pnl_backtest": bt["pnl"],
        "ended_differently": bool(why),
        "why": why,
        "gap_exit_backtest": bt["gap"],
        "exit_kind_live_assumed": False,
        "session": live.get("session"),
    }


# ---- the measured slippage ----------------------------------------------------------------------
def entry_slippage_bps(side: str, live_px: float, reference: float) -> float:
    """
    How far, in basis points, a live entry filled against the order from the reference price (positive = worse: a
    buy that paid more, a sell that got less).
    """
    return (
        (live_px - reference) / reference * 1e4
        if side == "LONG"
        else (reference - live_px) / reference * 1e4
    )


def exit_slippage_bps(
    side: str, live_entry: float, live_exit: float, bt_entry: float, bt_exit_ref: float
) -> float:
    """
    How far a live stop or target exit filled against the order from the level the backtest priced it from, in
    basis points of the price. Each exit is taken relative to ITS OWN entry fill (the live exit to the live entry, the
    backtest's reference to the backtest's entry), so a different entry price does not move the number. Positive =
    worse than the level; negative = better.
    """
    sign = 1.0 if side == "LONG" else -1.0
    live_move = sign * (live_exit / live_entry - 1.0) * 1e4
    reference_move = sign * (bt_exit_ref / bt_entry - 1.0) * 1e4
    return reference_move - live_move


def _stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "median": None, "min": None, "max": None}
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 3),
        "median": round(statistics.median(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def exit_candle_close_slippage_bps(side: str, live_exit: float, reference: float) -> float:
    """
    How far a live exit at a candle close (a strategy's own exit signal) filled against the order from the backtest's
    reference (the candle close): a long sells, so a lower price is worse; a short buys, so a higher price is worse.
    """
    return (
        (reference - live_exit) / reference * 1e4
        if side == "LONG"
        else (live_exit - reference) / reference * 1e4
    )


def _bps_from(price: float, reference: float) -> float:
    """
    How far `price` is from `reference`, in basis points of the reference (never negative).
    """
    return abs(price - reference) / reference * 1e4


def _kind_fits(kind: Any, cls: str, mixed: bool) -> bool:
    """
    Whether an exit of this class is one the measurement of `kind` is about (a stop kind, a take profit, a strategy exit).
    """
    if kind == "stop":
        return cls in STOP_CLASSES
    if kind == "target":
        return cls == "take_profit"
    if kind == "candle_close":
        return cls == "signal" and not mixed
    return False


def measure_slippage(
    matched: list[tuple[dict[str, Any], dict[str, Any], bool]],
    tolerance_s: float = ENTRY_TOLERANCE_S,
) -> dict[str, Any]:
    """
    The live slippage per kind from the matched pairs `(live, backtest, ended_differently)`.

    * `candle_close`: every live entry against the backtest's entry reference (its candle close), and every exit
      that both sides made as a strategy's own exit at a candle close, against the exit's reference, in the exit's
      direction;
    * `stop`: stop loss and break-even exits that both sides ended as such, from `exit_slippage_bps`;
    * `target`: take profit exits that both sides ended as such.

    A live exit with NO recorded reason (kind `unknown`) takes the kind of the matched backtest exit when the two exits
    are at most `ASSUMED_EXIT_WINDOW_S` seconds apart (Patch D65a) and the live exit price is at most
    `ASSUMED_EXIT_MAX_BP` basis points from the backtest exit's reference (Patch D69). Its sample is then measured as
    for that kind and counted in `kinds[kind]["assumed"]`; the index of such a pair is in `assumed_pairs`. A live exit
    of a KNOWN kind is never changed. An unknown live exit further away in time goes to `left_out["no_live_reason"]`
    of the backtest exit's kind; one that is near in time but too far in price goes to `left_out["assumed_too_far"]`.

    No sample, and counted in `kinds[kind]["left_out"]` (when the live exit was of that kind): a TRAILING stop (its
    level follows the best price, not the entry, so dividing by the entry fill would put the difference of the two
    entry slippages into the number and the stored numbers would feed back into the measurement), an exit closed in
    orders of different kinds (a partial take profit and then a stop: its reference mixes two kinds), and an exit
    whose level the backtest could not find (priced from the latest mark). A pair that ended differently, a backtest
    exit priced from the mark after a gap (its reference is not the level) and a trade without references give no
    sample either.
    """
    samples: dict[str, list[float]] = {k: [] for k in SLIPPAGE_KINDS}
    assumed: dict[str, int] = dict.fromkeys(SLIPPAGE_KINDS, 0)
    assumed_pairs: list[int] = []
    other_candle = 0
    no_reason_candle = 0
    too_far_candle = 0
    stop_entries = 0  # Patch D66: entries made by a resting stop order, priced from its trigger
    left: dict[str, dict[str, int]] = {
        k: {"trailing": 0, "mixed": 0, "no_level": 0, "no_live_reason": 0, "assumed_too_far": 0}
        for k in ("stop", "target")
    }
    for index, (live, bt, differs) in enumerate(matched):
        side = live["side"]
        ref = bt.get("entry_ref")
        if ref and ref > 0 and bt.get("entry_kind") == "candle_close":
            samples["candle_close"].append(entry_slippage_bps(side, live["entry_px"], ref))
        elif bt.get("entry_kind") == "stop_entry":
            stop_entries += (
                1  # its reference is a trigger price, not a candle close: no sample, but counted
            )
        usable = not (bt.get("gap") or not bt.get("exit_ref") or bt["exit_ref"] <= 0)
        kind = bt.get("exit_kind")
        live_class = live["class"]
        took_kind = False
        if (
            live_class == "unknown"
            and usable
            and _kind_fits(kind, bt["class"], bool(bt.get("mixed")))
        ):
            if abs(live["exit_ts"] - bt["exit_ts"]) > ASSUMED_EXIT_WINDOW_S:
                if kind == "candle_close":
                    no_reason_candle += 1
                else:
                    left[kind]["no_live_reason"] += 1
                continue
            if _bps_from(live["exit_px"], bt["exit_ref"]) > ASSUMED_EXIT_MAX_BP + 1e-9:
                if kind == "candle_close":
                    too_far_candle += 1
                else:
                    left[kind]["assumed_too_far"] += 1
                continue
            live_class = bt["class"]
            took_kind = True
        if differs or not usable:
            continue
        if kind == "candle_close":
            if live_class == "signal" and bt["class"] == "signal" and not bt.get("mixed"):
                if abs(live["exit_ts"] - bt["exit_ts"]) <= tolerance_s:
                    samples["candle_close"].append(
                        exit_candle_close_slippage_bps(side, live["exit_px"], bt["exit_ref"])
                    )
                    if took_kind:
                        assumed["candle_close"] += 1
                        assumed_pairs.append(index)
                else:  # another candle: the price moved, the fill is not what is measured
                    other_candle += 1
            continue
        if not (
            (kind == "stop" and live_class in STOP_CLASSES)
            or (kind == "target" and live_class == "take_profit")
        ):
            continue
        if bt["class"] == "trailing_stop":
            left[kind]["trailing"] += 1
        elif bt.get("mixed"):
            left[kind]["mixed"] += 1
        elif bt.get("no_level"):
            left[kind]["no_level"] += 1
        else:
            samples[kind].append(
                exit_slippage_bps(
                    side, live["entry_px"], live["exit_px"], bt["entry_px"], bt["exit_ref"]
                )
            )
            if took_kind:
                assumed[kind] += 1
                assumed_pairs.append(index)
    kinds = {k: _stats(v) for k, v in samples.items()}
    for k, counts in left.items():
        kinds[k]["left_out"] = counts
    kinds["candle_close"]["left_out"] = {
        "other_candle": other_candle,
        "no_live_reason": no_reason_candle,
        "assumed_too_far": too_far_candle,
        "stop_entry": stop_entries,
    }
    for k in SLIPPAGE_KINDS:
        kinds[k]["assumed"] = assumed[k]
    ready = [k for k in SLIPPAGE_KINDS if kinds[k]["count"] >= MIN_MEASURED_FILLS]
    return {
        "kinds": kinds,
        "min_fills": MIN_MEASURED_FILLS,
        "ready": ready,
        "can_save": bool(ready),
        "assumed_pairs": assumed_pairs,
    }


def clamp_bps(value: float) -> float:
    """
    A measured number as it is stored: 0 to 100 basis points, two decimals. A negative one (better than the level)
    is stored as 0.
    """
    if not math.isfinite(value):
        return 0.0
    return round(min(BPS_MAX, max(0.0, value)), 2)


def numbers_to_store(
    measured: dict[str, Any], current: dict[str, float] | None
) -> dict[str, Any] | None:
    """
    What "Use these for Realistic backtests of <coin>" stores: for every kind with at least `MIN_MEASURED_FILLS`
    matched fills its measured average (clamped); every other kind keeps its current number (the coin's stored one,
    else the default). None when no kind has enough fills.
    """
    kinds = measured["kinds"]
    ready = [k for k in SLIPPAGE_KINDS if kinds[k]["count"] >= MIN_MEASURED_FILLS]
    if not ready:
        return None
    base = {**DEFAULT_SLIPPAGE_BPS, **(current or {})}
    numbers = {
        k: clamp_bps(kinds[k]["mean"]) if k in ready else float(base[k]) for k in SLIPPAGE_KINDS
    }
    return {
        **numbers,
        "counts": {k: int(kinds[k]["count"]) for k in SLIPPAGE_KINDS},
        "assumed": {k: int(kinds[k].get("assumed", 0)) for k in SLIPPAGE_KINDS},
        "measured_kinds": ready,
    }


# ---- totals -------------------------------------------------------------------------------------
def totals_of(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Trades, wins (a trade with a profit), win rate, the sum of the price returns in percent and the net profit in
    USDT as each side reports it (a trade without a profit is counted in `pnl_missing`).
    """
    known = [t["pnl"] for t in trades if t["pnl"] is not None]
    wins = sum(1 for p in known if p > 0)
    return {
        "trades": len(trades),
        "wins": wins,
        "win_rate": (wins / len(known)) if known else None,
        "sum_return_pct": round(sum(t["return_pct"] for t in trades), 4),
        "net_usdt": round(sum(known), 4) if known else None,
        "pnl_missing": len(trades) - len(known),
    }


# ---- the report ---------------------------------------------------------------------------------
def _unmatched_row(trade: dict[str, Any]) -> dict[str, Any]:
    return {
        "side": trade["side"],
        "entry_time": iso(trade["entry_ts"]),
        "entry_price": trade["entry_px"],
        "exit_time": iso(trade["exit_ts"]),
        "exit_price": trade["exit_px"],
        "exit_kind": trade["class"],
        "exit_reason": trade["reason"],
        "return_pct": round(trade["return_pct"], 4),
        "qty": trade["qty"],
        "pnl": trade["pnl"],
        "session": trade.get("session"),
    }


def build_report(
    *,
    live_rows: list[Any],
    backtest_rows: list[Any],
    period_start: float,
    period_end: float,
    interval_s: float | None,
    backtest_total: int | None = None,
    drop_closing_after_end: bool = False,
) -> dict[str, Any]:
    """
    The comparison of the live trades of one deployment and coin with the trades of its backtest: matched pairs,
    the trades only one side has, totals of both sides, the measured slippage and the notes about what the numbers
    cannot show (the notes about the live history and the backtest's data are added by the caller).
    `backtest_total`: the number of trades the backtest made, when its list was cut (a note says so).
    Live trades that began before the period (a deployment older than the longest backtest) or after it are left out
    and counted in a note. With `drop_closing_after_end` (a deployment that still ran when the period was cut) a live
    trade that began inside the period but closed after its end is left out too: the backtest closes its open
    position at the end of the run, so the two exits would not be the same event.
    """
    notes: list[str] = []
    tolerance = entry_tolerance_s(interval_s)
    live_all = [t for t in (live_trade(r) for r in live_rows) if t is not None]
    bt_all = [t for t in (backtest_trade(r) for r in backtest_rows) if t is not None]
    unusable_live = len(live_rows) - len(live_all)
    unusable_bt = len(backtest_rows) - len(bt_all)
    # live trades that began after the period (a deployment that was still running when the backtest was made)
    before = [t for t in live_all if t["entry_ts"] < period_start - tolerance]
    after_list = [t for t in live_all if t["entry_ts"] > period_end]
    inside = [t for t in live_all if period_start - tolerance <= t["entry_ts"] <= period_end]
    closing = [t for t in inside if drop_closing_after_end and t["exit_ts"] > period_end]
    closing_ids = {id(t) for t in closing}
    live = [t for t in inside if id(t) not in closing_ids]
    after = len(after_list)
    live.sort(key=lambda t: t["entry_ts"])
    bt_all.sort(key=lambda t: t["entry_ts"])
    pairs_idx, live_only_idx, bt_only_idx = match_trades(live, bt_all, tolerance)
    matched = [(live[i], bt_all[j]) for i, j in pairs_idx]
    rows = [_pair_row(a, b) for a, b in matched]
    measured = measure_slippage(
        [(a, b, r["ended_differently"]) for (a, b), r in zip(matched, rows, strict=True)],
        tolerance,
    )
    for i in measured.pop("assumed_pairs"):
        rows[i]["exit_kind_live_assumed"] = True
    differing = sum(1 for r in rows if r["ended_differently"])
    sizes = sum(1 for r in rows if r["sizes_differ"])
    only_live = [_unmatched_row(live[i]) for i in live_only_idx]
    only_bt = [_unmatched_row(bt_all[j]) for j in bt_only_idx]
    # the rows that differ come first, so a cut list still shows them
    rows_sorted = sorted(
        rows, key=lambda r: (not r["ended_differently"], r["entry_time_live"] or "")
    )
    shown = rows_sorted[:MAX_PAIR_ROWS]
    if unusable_live:
        notes.append(
            f"{unusable_live} live trade(s) lacked a time, a side or a price and are not counted."
        )
    if unusable_bt:
        notes.append(
            f"{unusable_bt} backtest trade(s) lacked a time, a side or a price and are not counted."
        )
    if before:
        notes.append(
            f"{len(before)} live trade(s) began before the period compared and are not counted."
        )
    if after:
        notes.append(
            f"{after} live trade(s) began after the end of the period compared and are not counted."
        )
    if closing:
        notes.append(
            f"{len(closing)} live trade(s) began inside the period but closed after its end (the deployment was "
            "still running); they are not counted, because the backtest closes its open position at the end of the run."
        )
    stop_entry = measured["kinds"]["candle_close"]["left_out"]["stop_entry"]
    if stop_entry:
        notes.append(
            f"{stop_entry} entry(ies) were made by a resting stop (breakout) order. Their price is measured from the "
            "trigger, not from a candle close, so they are not in the measured candle-close slippage."
        )
    other = measured["kinds"]["candle_close"]["left_out"]["other_candle"]
    if other:
        notes.append(
            f"{other} strategy exit(s) at a candle close were made on a different candle by the two sides; they are "
            "not in the measured slippage (the price moved between the candles)."
        )
    for kind, label in (("stop", "stop"), ("target", "target")):
        left = measured["kinds"][kind]["left_out"]
        if left["trailing"] or left["mixed"] or left["no_level"]:
            notes.append(
                f"Some {label} exits are not in the measured slippage: {left['trailing']} trailing stop(s) (their level "
                f"follows the best price, not the entry), {left['mixed']} closed in orders of different kinds, "
                f"{left['no_level']} priced without a level."
            )
    assumed_total = sum(measured["kinds"][k]["assumed"] for k in SLIPPAGE_KINDS)
    if assumed_total:
        notes.append(
            f"{assumed_total} exit(s) had no recorded reason on the live side; their kind was taken from the backtest "
            f"exit at the same time (at most {ASSUMED_EXIT_WINDOW_S:g} seconds apart)."
        )
    no_reason = sum(measured["kinds"][k]["left_out"]["no_live_reason"] for k in SLIPPAGE_KINDS)
    if no_reason:
        notes.append(
            f"{no_reason} exit(s) had no recorded reason on the live side and were more than "
            f"{ASSUMED_EXIT_WINDOW_S:g} seconds from the backtest exit; they are not in the measured slippage."
        )
    too_far = sum(measured["kinds"][k]["left_out"]["assumed_too_far"] for k in SLIPPAGE_KINDS)
    if too_far:
        notes.append(
            f"{too_far} exit(s) had no recorded reason on the live side and filled more than {ASSUMED_EXIT_MAX_BP:g} "
            "basis points from the price the backtest priced its exit from; their kind was not taken from the "
            "backtest and they are not in the measured slippage."
        )
    if backtest_total is not None and backtest_total > len(backtest_rows):
        notes.append(
            f"The backtest made {backtest_total} trades but its result lists {len(backtest_rows)}; "
            f"the other {backtest_total - len(backtest_rows)} are left out of this comparison."
        )
    if sizes:
        notes.append(
            f"The sizes differ by more than {SIZE_TOLERANCE_PCT:g} % in {sizes} of {len(rows)} matched trades "
            "(the accounts are not the same size), so compare the returns in percent, not the amounts in USDT."
        )
    return {
        "tolerance": {
            "entry_s": tolerance,
            "exit_min": EXIT_TOLERANCE_MIN,
            "size_pct": SIZE_TOLERANCE_PCT,
        },
        "counts": {
            "live": len(live),
            "backtest": len(bt_all),
            "matched": len(rows),
            "ended_differently": differing,
            "only_live": len(only_live),
            "only_backtest": len(only_bt),
            "sizes_differ": sizes,
            "pairs_listed": len(shown),
            "pairs_left_out": len(rows) - len(shown),
            "only_live_listed": min(len(only_live), MAX_UNMATCHED_ROWS),
            "only_live_left_out": max(0, len(only_live) - MAX_UNMATCHED_ROWS),
            "only_backtest_listed": min(len(only_bt), MAX_UNMATCHED_ROWS),
            "only_backtest_left_out": max(0, len(only_bt) - MAX_UNMATCHED_ROWS),
        },
        "pairs": shown,
        "only_live": only_live[:MAX_UNMATCHED_ROWS],
        "only_backtest": only_bt[:MAX_UNMATCHED_ROWS],
        "totals": {"live": totals_of(live), "backtest": totals_of(bt_all)},
        "slippage": measured,
        "notes": notes,
    }
