"""
Paper-account bookkeeping (standard library only, no Nautilus import).

Semantics of the Demo (paper) account
-------------------------------------
* One *epoch* = one paper account, created by the platform (first start, or "Reset paper account").
  It starts with the configured starting balance (`settings.json` -> `paper.starting_balance`).
* The node restarts for every deploy, stop and mode change. A restart does NOT reset the account:
  the reporter inside the node publishes the account (balance, open positions with their
  unrealized PnL) and the supervisor stores the last state in Redis
  (`trader-<ID>:platform:paper_account`, no expiry). The next start of the SAME epoch begins with
  the stored *equity*: the realized balance plus the unrealized PnL of the positions that were open,
  i.e. open paper positions are closed at the last known mark/mid price when the node restarts
  (no fee is charged for that implicit close) and are not carried over. Orders in flight are
  discarded. A new epoch (reset) ignores the stored state.
* The paper account never touches the Redis cache database (the node runs with an in-memory
  cache), so stale paper orders/positions can never be reloaded into a fresh simulation.

Standard library only.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

import node_status
import redis_min
import runtime_settings

STATE_VERSION = 1


def _dec(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def fmt(value: Decimal, places: int = 8) -> str:
    """
    Fixed-point text without exponent.
    """
    return format(round(value, places), "f")


def build_account_report(
    *,
    account_id: str | None,
    balances: list[Mapping[str, Any]],
    positions: list[Mapping[str, Any]],
    paper: bool,
    epoch: str | None,
    currency: str,
    now: float | None = None,
    orders_open: int | None = None,
) -> dict[str, Any]:
    """
    The document the in-node reporter writes (and the supervisor publishes).

    `balances`: ``{"currency", "total", "free", "locked"}`` per currency (decimal strings).
    `positions`: ``{"instrument_id", "side", "quantity", "avg_px_open", "last_px", "unrealized"}``
    (decimal strings; `unrealized` in the settlement currency or None when no price is known).
    ``equity`` = total balance in `currency` + the unrealized PnL of every open position.
    `orders_open` (Patch D25): working + in-flight orders of the venue; None = the reporter could not
    count them (the document then has no ``orders_known``).
    """
    unrealized = Decimal(0)
    priced = True
    for position in positions:
        if position.get("unrealized") is None:
            priced = False
            continue
        unrealized += _dec(position["unrealized"])
    balance = Decimal(0)
    for row in balances:
        if row.get("currency") == currency:
            balance += _dec(row.get("total"))
    report = {
        "v": STATE_VERSION,
        "account_id": account_id,
        "paper": paper,
        "epoch": epoch,
        "currency": currency,
        "balances": [dict(b) for b in balances],
        "positions": [dict(p) for p in positions],
        "balance": fmt(balance),
        "unrealized": fmt(unrealized),
        "equity": fmt(balance + unrealized),
        "all_positions_priced": priced,
        # the reporter looked at the venue's positions (the API may rely on `positions`)
        "positions_known": True,
        "updated_at": time.time() if now is None else now,
    }
    if orders_open is not None:
        report["orders_known"] = True
        report["orders_open"] = int(orders_open)
    return report


def carry_equity(state: Mapping[str, Any] | None, epoch: str) -> float | None:
    """
    Equity to start the paper account of `epoch` with, from the stored state of the previous run;
    None when there is nothing to carry over (new epoch, no state, unusable state).
    """
    if not state or state.get("epoch") != epoch or state.get("v") != STATE_VERSION:
        return None
    if state.get("all_positions_priced") is False and state.get("positions"):
        # a position without any known price: settle at the realized balance only (never invent PnL)
        value = _dec(state.get("balance"))
    else:
        value = _dec(state.get("equity"))
    number = float(value)
    if not math.isfinite(number) or number > runtime_settings.MAX_STARTING_BALANCE:
        return None  # forged/corrupt value: fall back to the configured starting balance
    return max(0.0, number)


def loadable(report: Mapping[str, Any] | None, epoch: str) -> bool:
    """
    Whether `report` (the reporter's file) is a paper state worth persisting for `epoch`.
    """
    return bool(
        report
        and report.get("paper")
        and report.get("epoch") == epoch
        and report.get("v") == STATE_VERSION
        and report.get("balances")
    )


def read_state(host: str, port: int, password: str | None, trader_id: str) -> dict[str, Any] | None:
    """
    The stored paper state, or None (absent, unreadable, Redis down).
    """
    try:
        raw = redis_min.get_text(host, port, password, node_status.paper_key(trader_id))
    except redis_min.RedisError:
        return None
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def write_state(
    host: str,
    port: int,
    password: str | None,
    trader_id: str,
    report: Mapping[str, Any],
) -> None:
    """
    Persist the reporter's document (no expiry). Raises `redis_min.RedisError`.
    """
    redis_min.set_persistent(
        host, port, password, node_status.paper_key(trader_id), json.dumps(dict(report))
    )
