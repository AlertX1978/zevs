"""
Post-processing of a finished backtest into a JSON-serialisable result.

Everything here works on plain Python values and pandas frames returned by the engine's report
generators; it has no network or filesystem access.
"""

from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal
from typing import Any

NS_PER_SEC = 1_000_000_000
SECONDS_PER_YEAR = 365 * 24 * 3600


def money_amount(value: Any) -> float:
    """
    Parse `'-2.85 USDT'` (or a bare number) into a float.
    """
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text or text.lower() in ("none", "nan"):
        return 0.0
    return float(text.split()[0].replace(",", ""))


def money_list_total(values: Any) -> float:
    """
    Sum a list of money strings (the `commissions` column).
    """
    if values is None:
        return 0.0
    if isinstance(values, (list, tuple)):
        return sum(money_amount(v) for v in values)
    return money_amount(values)


def ts_ns(value: Any) -> int:
    """
    Convert an int ns / pandas Timestamp to integer nanoseconds.
    """
    if hasattr(value, "value"):  # pandas.Timestamp
        return int(value.value)
    return int(value)


def iso(ts_ns: int | None) -> str | None:
    """
    UTC ISO-8601 (millisecond precision) of a nanosecond timestamp.
    """
    if ts_ns is None:
        return None
    from datetime import UTC, datetime

    return (
        datetime.fromtimestamp(ts_ns / NS_PER_SEC, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        + "Z"
    )


def downsample_bars(bars: list[dict[str, Any]], max_points: int) -> list[dict[str, Any]]:
    """
    Merge consecutive bars into at most `max_points` candles (first open, max high, min low,
    last close, summed volume), preserving the overall shape for the chart.
    """
    if max_points <= 0 or len(bars) <= max_points:
        return bars
    k = math.ceil(len(bars) / max_points)
    out: list[dict[str, Any]] = []
    for i in range(0, len(bars), k):
        chunk = bars[i : i + k]
        out.append(
            {
                "t": chunk[0]["t"],
                "o": chunk[0]["o"],
                "h": max(b["h"] for b in chunk),
                "l": min(b["l"] for b in chunk),
                "c": chunk[-1]["c"],
                "v": sum(b["v"] for b in chunk),
            },
        )
    return out


def downsample_series(points: list[dict[str, Any]], max_points: int) -> list[dict[str, Any]]:
    """
    Thin a time series to at most `max_points`, always keeping the first and last point.
    """
    n = len(points)
    if max_points <= 1 or n <= max_points:
        return points
    step = (n - 1) / (max_points - 1)
    picked = sorted({round(i * step) for i in range(max_points)} | {n - 1})
    return [points[i] for i in picked]


def downsample_curve(curve: list[tuple[int, float]], max_points: int) -> list[dict[str, Any]]:
    """
    `downsample_series` of `[{"t": ts // 1e9, "v": value}]` for the curve's `(ts_ns, value)` pairs, without
    making a dict per bar first (Patch D46): only the points that are kept become dicts.
    """
    n = len(curve)
    if max_points <= 1 or n <= max_points:
        return [{"t": ts // NS_PER_SEC, "v": v} for ts, v in curve]
    step = (n - 1) / (max_points - 1)
    picked = sorted({round(i * step) for i in range(max_points)} | {n - 1})
    return [{"t": curve[i][0] // NS_PER_SEC, "v": curve[i][1]} for i in picked]


def build_equity_curve(
    bar_closes: list[tuple[int, float]],
    fills: list[dict[str, Any]],
    balance_steps: list[tuple[int, float]],
    starting_balance: float,
    multiplier: float,
) -> list[tuple[int, float]]:
    """
    Mark-to-market equity at every bar close: realised balance (after fees) plus the unrealised
    PnL of the net position implied by the fills (linear contracts).

    Parameters
    ----------
    bar_closes : list of (ts_ns, close)
    fills : chronological fills with `ts`, `side` (BUY/SELL), `qty`, `px`
    balance_steps : chronological (ts_ns, total_balance) from the account report
    """
    curve: list[tuple[int, float]] = []
    fi = bi = 0
    net = 0.0
    avg = 0.0
    balance = starting_balance
    for ts, close in bar_closes:
        while fi < len(fills) and fills[fi]["ts"] <= ts:
            f = fills[fi]
            signed = f["qty"] if f["side"] == "BUY" else -f["qty"]
            if net == 0 or (net > 0) == (signed > 0):
                total = abs(net) + abs(signed)
                avg = (avg * abs(net) + f["px"] * abs(signed)) / total if total else 0.0
                net += signed
            else:
                new_net = net + signed
                if new_net == 0 or (new_net > 0) != (net > 0):
                    avg = f["px"] if new_net != 0 else 0.0
                net = new_net
            fi += 1
        while bi < len(balance_steps) and balance_steps[bi][0] <= ts:
            balance = balance_steps[bi][1]
            bi += 1
        unrealised = net * (close - avg) * multiplier if net != 0 else 0.0
        curve.append((ts, balance + unrealised))
    return curve


def max_drawdown(values: list[float]) -> tuple[float, float]:
    """
    Return `(max_drawdown_abs, max_drawdown_pct)` of an equity series (pct is 0..1).
    """
    peak = -math.inf
    worst_abs = 0.0
    worst_pct = 0.0
    for v in values:
        peak = max(peak, v)
        dd = peak - v
        if dd > worst_abs:
            worst_abs = dd
        if peak > 0:
            worst_pct = max(worst_pct, dd / peak)
    return worst_abs, worst_pct


SIDES = ("all", "long", "short")


def _exit_seconds(trade: dict[str, Any]) -> int:
    """
    Close time of a trade in epoch seconds (`_exit_ns` while collecting, else the ISO `exit_time`).
    """
    if "_exit_ns" in trade:
        return int(trade["_exit_ns"]) // NS_PER_SEC
    return int(datetime.fromisoformat(str(trade["exit_time"])).timestamp())


def realised_curve(
    pnls: list[float], times: list[int], starting_balance: float, start_t: int, end_t: int
) -> tuple[list[float], list[dict[str, float]]]:
    """
    Patch D14: the realised equity of a set of trades: starting balance + cumulative net PnL, stepping
    at each trade's close.

    Returns `(values, points)`: `values` is the unmerged series `[start, after trade 1, ...]` (used for
    the statistics) and `points` the chart series `[{"t", "v"}]` with strictly increasing `t` (trades
    closing in the same second are merged, the last value wins), first point at `start_t`, last at `end_t`.
    """
    values = [starting_balance]
    steps: dict[int, float] = {}
    total = starting_balance
    for pnl, t in zip(pnls, times, strict=True):
        total += pnl
        values.append(total)
        steps[t] = total
    points: list[dict[str, float]] = [{"t": start_t, "v": starting_balance}]
    for t in sorted(steps):
        if t > points[-1]["t"]:
            points.append({"t": t, "v": steps[t]})
        else:  # closes at (or before) the start second: it replaces the start point's value
            points[-1] = {"t": points[-1]["t"], "v": steps[t]}
    if end_t > points[-1]["t"]:
        points.append({"t": end_t, "v": points[-1]["v"]})
    return values, points


def side_stats(trades: list[dict[str, Any]], values: list[float]) -> dict[str, Any]:
    """
    Patch D14: the KPI block of one set of trades (all / long / short).

    `values` is the realised equity series of the set (see `realised_curve`). A win is `pnl > 0`, a
    loss `pnl < 0` (a break-even trade is neither, as in the summary). `profit_factor` is gross win /
    gross loss; it is null when the set has no losses and `profit_factor_infinite` says whether that
    is because there are wins but no losses.
    """
    pnls = [float(t["pnl"]) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    avg_win = (gross_win / len(wins)) if wins else None
    avg_loss = (-gross_loss / len(losses)) if losses else None
    dd_abs, dd_pct = max_drawdown(values)
    durations = [float(t["duration_s"]) for t in trades if t.get("duration_s") is not None]
    return {
        "trades": len(pnls),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate": (len(wins) / len(pnls)) if pnls else None,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "profit_factor_infinite": gross_loss <= 0 < gross_win,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "avg_win_loss_ratio": (avg_win / abs(avg_loss))
        if avg_win is not None and avg_loss
        else None,
        "net_pnl": sum(pnls),
        "largest_win": max(wins) if wins else None,
        "largest_loss": min(losses) if losses else None,
        "avg_duration_s": (sum(durations) / len(durations)) if durations else None,
        "max_drawdown": dd_abs,
        "max_drawdown_pct": dd_pct * 100.0,
        "max_equity": max(values),
        "final_equity": values[-1],
    }


def side_breakdown(
    trades: list[dict[str, Any]],
    starting_balance: float,
    start_t: int,
    end_t: int,
    max_points: int = 1500,
    after_funding: bool = False,
) -> dict[str, Any]:
    """
    Patch D14: KPIs and realised equity curves for All / Long / Short trades.

    A trade belongs to the side it was OPENED on (`trade["side"]`); a reversal is two positions in the
    engine (one closed, one opened) and so two trades, one per side. Each curve is the starting balance
    plus the cumulative realised PnL (net of commissions, as the engine reports it) of its trades,
    stepping at each close; drawdown is below the curve's own running maximum.
    All must be given the COMPLETE trade list (not the truncated table).

    With `after_funding` the trades' `pnl` already holds their funding (so every figure here does too), and
    each side's stats also carry `funding`, the payments inside them.

    Returns `{"basis": "realised_at_close", "stats": {side: {...}}, "curves": {side: [{"t","v"}]}}`.
    """
    ordered = sorted(trades, key=_exit_seconds)
    groups = {
        "all": ordered,
        "long": [t for t in ordered if t["side"] == "LONG"],
        "short": [t for t in ordered if t["side"] == "SHORT"],
    }
    stats: dict[str, Any] = {}
    curves: dict[str, Any] = {}
    for side, group in groups.items():
        values, points = realised_curve(
            [float(t["pnl"]) for t in group],
            [_exit_seconds(t) for t in group],
            starting_balance,
            start_t,
            end_t,
        )
        stats[side] = side_stats(group, values)
        if after_funding:
            stats[side]["funding"] = sum(float(t["funding"]) for t in group)
        curves[side] = downsample_series(points, max_points)
    return {"basis": "realised_at_close", "stats": stats, "curves": curves}


def ratio_stats(values: list[float], bar_seconds: float) -> dict[str, float | None]:
    """
    Annualised Sharpe/Sortino from per-bar equity returns (risk-free rate 0).
    """
    rets = [(b - a) / a for a, b in zip(values, values[1:], strict=False) if a not in (0, 0.0)]
    if len(rets) < 3 or bar_seconds <= 0:
        return {"sharpe": None, "sortino": None}
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    std = math.sqrt(var)
    downside = [min(r, 0.0) for r in rets]
    dvar = sum(r * r for r in downside) / len(rets)
    dstd = math.sqrt(dvar)
    factor = math.sqrt(SECONDS_PER_YEAR / bar_seconds)
    return {
        "sharpe": (mean / std * factor) if std > 0 else None,
        "sortino": (mean / dstd * factor) if dstd > 0 else None,
    }


def clean_number(value: Any) -> float | None:
    """
    JSON-safe float (NaN/inf become None).
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def clean_mapping(mapping: Any) -> Any:
    """
    Recursively make a stats mapping JSON-safe.
    """
    if isinstance(mapping, dict):
        return {str(k): clean_mapping(v) for k, v in mapping.items()}
    if isinstance(mapping, (int, float)) and not isinstance(mapping, bool):
        return clean_number(mapping)
    return mapping


# Skip reasons that only mean "already at the position cap" (expected, not a sizing mistake).
INFORMATIONAL_SKIP_REASONS = frozenset({"max_position_reached"})
MAX_SKIP_ROWS = 20  # the strategy (custom code) controls the mapping: bound the document
MAX_SKIP_COUNT = 10**12


def skipped_entries(stats: Any) -> dict[str, Any]:
    """
    Normalise a strategy's `skip_stats` (reason -> {count, detail}) into the result document form
    `{"total": n, "by_reason": [{"reason", "count", "detail"}]}`, most frequent first.

    The mapping comes from the strategy, so every value is type-checked and truncated.
    """
    rows: list[dict[str, Any]] = []
    if isinstance(stats, dict):
        for reason, entry in stats.items():
            if not isinstance(entry, dict):
                continue
            count = entry.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                continue
            count = min(count, MAX_SKIP_COUNT)
            detail = entry.get("detail")
            rows.append(
                {
                    "reason": str(reason)[:60],
                    "count": count,
                    "detail": detail[:300] if isinstance(detail, str) else "",
                },
            )
    rows.sort(key=lambda r: (-r["count"], r["reason"]))
    rows = rows[:MAX_SKIP_ROWS]
    return {"total": sum(r["count"] for r in rows), "by_reason": rows}


MARGIN_DENIAL_CODES = frozenset(
    {
        "NOTIONAL_EXCEEDS_FREE_BALANCE",
        "CUMULATIVE_NOTIONAL_EXCEEDS_FREE_BALANCE",
        "INITIAL_MARGIN_EXCEEDS_FREE_BALANCE",
        "CUMULATIVE_INITIAL_MARGIN_EXCEEDS_FREE_BALANCE",
    }
)


def margin_stats(
    account_rows: list[tuple[float, float]],
    denied_reasons: list[str],
    leverage: float,
    starting_balance: float,
    sizing_applied: bool = True,
) -> dict[str, Any]:
    """
    Patch D4: margin figures straight from the engine's account states.

    `account_rows` are `(locked, free)` of every account report row (locked = margin held for open
    positions and orders, free = balance not locked). `denied_reasons` are the reasons of the
    orders the risk engine denied; those that mention margin / free balance count as margin-denied.
    """
    locked = [r[0] for r in account_rows]
    free = [r[1] for r in account_rows]
    margin_denied = sum(1 for r in denied_reasons if _is_margin_denial(r))
    return {
        "leverage": float(leverage),
        # False: a strategy compiled before compiler v7 (or custom code) does not scale its size
        "sizing_applied": bool(sizing_applied),
        "peak_margin_used": max(locked) if locked else 0.0,
        "peak_margin_pct_of_start": (max(locked) / starting_balance * 100.0)
        if locked and starting_balance
        else 0.0,
        "lowest_free_balance": min(free) if free else float(starting_balance),
        "margin_denied_orders": margin_denied,
        "denied_orders": len(denied_reasons),
    }


def _is_margin_denial(reason: str) -> bool:
    return reason.split(":", 1)[0].strip().upper() in MARGIN_DENIAL_CODES


MAX_DENIED_ROWS = (
    5  # reasons kept in the result: a run can have tens of thousands of refused orders
)
DENIED_PLAIN = {
    "QUANTITY_EXCEEDS_MAXIMUM": "the order was bigger than the largest order the instrument allows",
    "QUANTITY_BELOW_MINIMUM": "the order was smaller than the smallest order the instrument allows",
    "NOTIONAL_EXCEEDS_MAX_PER_ORDER": "the order was worth more than the order value limit",
    "NOTIONAL_BELOW_MINIMUM": "the order was worth less than the smallest order value",
    "REDUCE_ONLY_WOULD_INCREASE_POSITION": "a closing order would have made the position bigger",
}


def denied_code(reason: str) -> str:
    """
    The reason code of a refused order: the text before the first colon ("QUANTITY_EXCEEDS_MAXIMUM").
    """
    code = reason.split(":", 1)[0].strip()
    return (code or "UNKNOWN")[:60]


def denied_orders(denied: list[tuple[str, bool]]) -> dict[str, Any]:
    """
    Patch D80: the orders the risk engine refused, in a compact form. `denied` is `(reason, reduce_only)` of each one.
    `by_reason` holds the most frequent codes (at most `MAX_DENIED_ROWS`), each with its count and the text of the
    first order refused for it; `total` counts all, `margin` those refused for lack of margin, `other` the rest and
    `closing` the refused reduce-only (closing) orders, whatever the reason.
    """
    counts: dict[str, list[Any]] = {}
    for reason, _reduce_only in denied:
        row = counts.setdefault(denied_code(reason), [0, reason[:200]])
        row[0] += 1
    rows = [{"reason": c, "count": v[0], "example": v[1]} for c, v in counts.items()]
    rows.sort(key=lambda r: (-r["count"], r["reason"]))
    margin = sum(1 for reason, _ in denied if _is_margin_denial(reason))
    return {
        "total": len(denied),
        "margin": margin,
        "other": len(denied) - margin,
        "closing": sum(1 for _, reduce_only in denied if reduce_only),
        "by_reason": rows[:MAX_DENIED_ROWS],
    }


def _times(n: int) -> str:
    return f"{n:,} time{'' if n == 1 else 's'}"


def _orders_were(n: int) -> str:
    return f"{n:,} order{' was' if n == 1 else 's were'}"


def order_warnings(
    denied: dict[str, Any] | None,
    open_position: dict[str, Any] | None,
    ending_equity: float | None,
    lowest_equity: float | None,
) -> list[dict[str, str]]:
    """
    Patch D80: warnings in plain words about what the risk engine refused and what it left behind.
    """
    out: list[dict[str, str]] = []
    if denied and denied.get("other", 0) > 0:
        # the most frequent reason that is not a margin one
        top = next((r for r in denied["by_reason"] if not _is_margin_denial(r["reason"])), None)
        text = (
            f"{_orders_were(int(denied['other']))} refused by the trading rules of the test, "
            "not for lack of margin."
        )
        if top is not None:
            plain = DENIED_PLAIN.get(top["reason"])
            text += f" Most often {top['reason']} ({_times(int(top['count']))})"
            text += f": {plain}." if plain else "."
            if top["example"]:
                text += f" Example: {top['example']}."
        text += " A refused order never happened, so the result may not show what the strategy meant to do."
        out.append({"severity": "warning", "code": "orders_refused", "message": text})
    closing = int((denied or {}).get("closing", 0))
    if open_position and closing > 0:
        qty = open_position.get("qty")
        held = ""
        if isinstance(qty, (int, float)) and not isinstance(qty, bool) and math.isfinite(qty):
            held = " of " + format(Decimal(repr(qty)).normalize(), ",f")
        out.append(
            {
                "severity": "warning",
                "code": "open_position_close_refused",
                "message": (
                    f"A position{held} was still open at the end, and {_orders_were(closing)} refused "
                    "when the strategy tried to close it. The result does not show a real close."
                ),
            }
        )
    low = min(
        (v for v in (ending_equity, lowest_equity) if isinstance(v, (int, float))),
        default=None,
    )
    if low is not None and low < 0:
        end = f", at the end {ending_equity:,.2f}" if (ending_equity or 0) < 0 else ""
        out.append(
            {
                "severity": "warning",
                "code": "equity_below_zero",
                "message": (
                    f"The account went below zero (lowest {low:,.2f}{end}). A real account would have "
                    "been closed out before that, so the result is not a real one."
                ),
            }
        )
    return out


def result_warnings(
    skipped: dict[str, Any],
    trades: int,
    fills: int = 0,
    *,
    denied: dict[str, Any] | None = None,
    open_position: dict[str, Any] | None = None,
    ending_equity: float | None = None,
    lowest_equity: float | None = None,
) -> list[dict[str, str]]:
    """
    Human-readable warnings for a result: skipped entries (stronger when nothing traded at all), then (Patch D80)
    refused orders, a position left open after refused closing orders, and an account below zero.
    """
    return [
        *_skipped_warnings(skipped, trades, fills),
        *order_warnings(denied, open_position, ending_equity, lowest_equity),
    ]


def _skipped_warnings(skipped: dict[str, Any], trades: int, fills: int) -> list[dict[str, str]]:
    actionable = [r for r in skipped["by_reason"] if r["reason"] not in INFORMATIONAL_SKIP_REASONS]
    count = sum(r["count"] for r in actionable)
    if count <= 0:
        return []
    causes = "; ".join(f"{r['reason']}: {r['detail']}" for r in actionable[:3])
    if trades == 0 and fills == 0:
        return [
            {
                "severity": "warning",
                "code": "no_trades_entries_skipped",
                "message": (
                    f"0 trades and no fills: {count} entr{'y was' if count == 1 else 'ies were'} "
                    f"skipped because of the order size ({causes}). "
                    "Fix the size settings and run again."
                ),
            },
        ]
    return [
        {
            "severity": "warning",
            "code": "entries_skipped",
            "message": f"{count} entr{'y' if count == 1 else 'ies'} skipped because of the order size ({causes}).",
        },
    ]
