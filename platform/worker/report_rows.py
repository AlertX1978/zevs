"""
Patch D46: the rows of a result, built straight from the engine's cache, one object at a time.

The engine's report functions (`generate_fills_report`, `generate_positions_report`, ...) turn EVERY order,
position and account state into a dict (a position's dict holds its fill events twice), put them all into
one pandas frame and then `to_dict("records")` copies the frame again: with tens of thousands of trades the
copies need more address space than the sandbox's limit allows (`MemoryError` inside the positions report).
This module reads the same objects the reports read (`cache.orders()`, `cache.positions()` +
`cache.position_snapshots()`, the account's events), takes the SAME `to_dict()` of each (so every value is
the report's value), keeps only the few fields the result uses and drops the rest before the next object.

Same result, not just a similar one: the order of the rows is the report's. The reports sort their rows with
pandas (`sort_index` / `sort_values`), whose order among equal keys is not specified, so the permutation is
computed with the SAME pandas calls on the key columns alone (a few bytes a row instead of a 40-column frame).
The tests compare every function here with the engine's own report on real runs.
"""

from __future__ import annotations

import re
from typing import Any

from . import results as R


def _frame_order(index: list[Any]) -> list[int]:
    """
    The row order `DataFrame.sort_index()` gives a frame with this index, as positions.
    """
    import pandas as pd

    if not index:
        return []
    frame = pd.DataFrame({"i": range(len(index))}, index=pd.Index(index))
    return [int(i) for i in frame.sort_index()["i"]]


def _values_order(rows: list[dict[str, Any]], by: list[str]) -> list[int]:
    """
    The row order `DataFrame.sort_values(by)` gives a frame of these (key only) rows, as positions.
    """
    import pandas as pd

    if not rows:
        return []
    frame = pd.DataFrame(data=rows).sort_values(by)
    return [int(i) for i in frame.index]


def _int_column(values: list[Any]) -> list[Any]:
    """
    What a pandas column makes of ints: with a missing value (None) it becomes float64, so the ints lose
    the digits a float cannot hold. Mirrored here so that a result is the same whichever path made it.
    """
    if any(v is None for v in values):
        return [float("nan") if v is None else float(v) for v in values]
    return values


def fill_rows(orders: list[Any]) -> list[dict[str, Any]]:
    """
    The fills (every OrderFilled event of every order) as `{ts, side, qty, px, fee, order_id}`, in the order of
    `engine.generate_fills_report()` (client order id, as pandas sorts it).
    """
    from nautilus_trader.model import OrderFilled

    ids: list[Any] = []
    rows: list[dict[str, Any]] = []
    for order in orders:
        for event in order.events():
            if not isinstance(event, OrderFilled):
                continue
            d = event.to_dict()
            ids.append(d["client_order_id"])
            rows.append(
                {
                    "ts": int(d["ts_event"] or 0),
                    "side": str(d["order_side"]),
                    "qty": float(d["last_qty"]),
                    "px": float(d["last_px"]),
                    "fee": R.money_amount(d.get("commission")),
                    "order_id": str(d["client_order_id"]),
                }
            )
    return [rows[i] for i in _frame_order(ids)]


def account_steps(account: Any) -> tuple[list[tuple[int, float]], list[tuple[float, float]]]:
    """
    `(balance_steps, margin_rows)` of the account: `(ts_ns, total)` and `(locked, free)` per balance of every
    account state, in the order of `engine.generate_account_report()` (event time, as pandas sorts it). Empty
    when the account has no states.
    """
    if account is None:
        return [], []
    states = account.events
    stamps: list[int] = []
    amounts: list[tuple[float, float, float]] = []
    for state in states:
        d = state.to_dict()
        for balance in d.get("balances") or []:
            stamps.append(int(d["ts_event"]))
            amounts.append(
                (float(balance["total"]), float(balance["locked"]), float(balance["free"]))
            )
    order = _frame_order(stamps)
    steps = [(stamps[i], amounts[i][0]) for i in order]
    margins = [(amounts[i][1], amounts[i][2]) for i in order]
    return steps, margins


# the fields of a position's dict the result uses (the dict holds the fill events too: kept only per object)
_POSITION_KEYS = (
    "position_id",
    "ts_opened",
    "ts_closed",
    "opening_order_id",
    "closing_order_id",
    "entry",
    "side",
    "quantity",
    "peak_qty",
    "avg_px_open",
    "avg_px_close",
    "realized_pnl",
    "realized_return",
    "commissions",
    "duration_ns",
)


# the sort of the positions report is (opened, closed, position id). D48: a position id is a random UUID, new in
# every process, so it cannot order two trades that open and close at the same instant (they came in a random
# order). The ids of the opening and the closing order are made by the run itself (the clock and a counter per
# strategy that only grows): the same in every process and different for every trade. The counters, as numbers,
# put tied trades in the order the orders were made (`-9` before `-10`); the id strings and the position id
# come last. The two counters are used for the sort only and are never part of a result.
_ORDER_KEYS = (
    "ts_opened",
    "ts_closed",
    "_open_seq",
    "_close_seq",
    "opening_order_id",
    "closing_order_id",
    "position_id",
)


def _seq(oid: Any) -> int:
    """
    The counter at the end of a client order id (`O-20250101-000000-001-000-12` is 12); -1 when there is none.
    """
    found = re.search(r"-(\d+)$", str(oid or ""))
    return int(found.group(1)) if found else -1


def order_id(value: Any) -> str | None:
    """
    A client order id from a report cell; a missing one (None / NaN) stays None, not "None".
    """
    text = str(value) if value is not None else ""
    return None if text in ("", "None", "nan", "NaN", "<NA>") else text


def position_trades(
    positions: list[Any], snapshots: list[Any]
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """
    `(trades, open_row)` from the positions and their snapshots, in the order of
    `engine.generate_positions_report()` (opened, closed, id; trades that open and close at the same instant
    are put in the order of their opening and closing order ids, the same in every process): the closed
    positions once each (a snapshot and the position it was taken from are one trade), with the private keys `_entry_ns`, `_exit_ns`, `_open_oid`,
    `_close_oid`; and the last position that is still open, as `{side, qty, ts_opened, avg_px_open}` (or None).
    """
    keep: list[dict[str, Any]] = []
    for source in (positions, snapshots):
        for position in source:
            d = position.to_dict()
            keep.append({k: d.get(k) for k in _POSITION_KEYS})
    durations = _int_column([r["duration_ns"] for r in keep])
    for r, duration in zip(keep, durations, strict=True):
        r["duration_ns"] = duration
        r["_open_seq"] = _seq(r.get("opening_order_id"))
        r["_close_seq"] = _seq(r.get("closing_order_id"))
    # D48: a total order that is the same in every process (see _ORDER_KEYS); trades whose opening and closing
    # time differ keep the report's order
    order = _values_order(
        [{k: r[k] for k in _ORDER_KEYS} for r in keep],
        list(_ORDER_KEYS),
    )
    trades: list[dict[str, Any]] = []
    open_row: dict[str, Any] | None = None
    seen: set[tuple[str, str]] = set()
    for i in order:
        r = keep[i]
        if r["ts_closed"] is not None:
            key = (str(r["opening_order_id"]), str(r["closing_order_id"]))
            if key in seen:
                continue
            seen.add(key)
            entry_ns, exit_ns = int(r["ts_opened"]), int(r["ts_closed"])
            trades.append(
                {
                    "id": len(trades) + 1,
                    "side": "LONG" if str(r["entry"]) == "BUY" else "SHORT",
                    "qty": float(r["peak_qty"]),
                    "entry_time": R.iso(entry_ns),
                    "entry_price": float(r["avg_px_open"]),
                    "exit_time": R.iso(exit_ns),
                    "exit_price": float(r["avg_px_close"]),
                    "pnl": R.money_amount(r["realized_pnl"]),
                    "return_pct": R.clean_number(float(r["realized_return"]) * 100.0),
                    "fees": R.money_list_total(r.get("commissions")),
                    "duration_s": int(r["duration_ns"]) / 1e9,
                    "_entry_ns": entry_ns,
                    "_exit_ns": exit_ns,
                    "_open_oid": order_id(r.get("opening_order_id")),
                    "_close_oid": order_id(r.get("closing_order_id")),
                },
            )
        elif str(r.get("side")) not in ("FLAT", "NO_POSITION_SIDE"):
            open_row = {
                "side": str(r["side"]),
                "qty": float(r["quantity"]),
                "ts_opened": int(r["ts_opened"]),
                "avg_px_open": float(r["avg_px_open"]),
            }
    return trades, open_row


def order_table(orders: list[Any], limit: int) -> tuple[list[dict[str, Any]], int]:
    """
    `(rows, total)`: the first `limit` rows of the orders table (sorted by time, ties in the report's order of
    client order id) as the result lists them, and the number of orders. Rows are built only for those that
    are kept; the others cost one short tuple.
    """
    ids: list[Any] = []
    raw: list[tuple[Any, ...]] = []
    for order in orders:
        d = order.to_dict()
        ids.append(d["client_order_id"])
        raw.append(
            (
                d["client_order_id"],
                d.get("ts_last"),
                d["ts_init"],
                d["status"],
                d["side"],
                d["type"],
                d["quantity"],
                d["filled_qty"],
                d.get("avg_px"),
                d.get("is_reduce_only"),
                d.get("commissions"),
            )
        )
    sorted_raw = [raw[i] for i in _frame_order(ids)]
    # a filled order is listed at its fill time (a resting level order of Patch 2.7 is created bars before it
    # fills; a market order fills when it is created)
    # a column with a missing value is float64 in pandas: its ints (the time of a fill) lose digits
    last = _int_column([r[1] for r in sorted_raw])
    keyed: list[tuple[str, int]] = []
    times: list[str | None] = []
    for n, (r, ts_last) in enumerate(zip(sorted_raw, last, strict=True)):
        filled = str(r[3]) == "FILLED" and ts_last
        times.append(R.iso(R.ts_ns(ts_last if filled else r[2])))
        keyed.append((times[n] or "", n))
    keyed.sort(key=lambda k: k[0])  # stable: equal times keep the id order
    rows: list[dict[str, Any]] = []
    for _, n in keyed[: max(0, limit)]:
        r = sorted_raw[n]
        rows.append(
            {
                "id": str(r[0]),
                "time": times[n],
                "side": str(r[4]),
                "type": str(r[5]),
                "qty": float(r[6]),
                "filled_qty": float(r[7]),
                "avg_price": R.clean_number(r[8]),
                "status": str(r[3]),
                "reduce_only": bool(r[9]),
                "fees": R.money_list_total(r[10]),
            }
        )
    return rows, len(sorted_raw)
