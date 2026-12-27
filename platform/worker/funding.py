"""
Patch D66: funding payments in a Realistic backtest.

Bybit perpetuals pay or receive funding at each funding time on the position open AT that instant:

    payment = - signed position size x mark price x funding rate        (signed, quote currency)

A long (positive size) pays when the rate is positive and receives when it is negative; a short the reverse.
A negative payment is a cost.

Which side of the instant counts. An order SENT at a candle close (a market entry, a market exit decided on the
candle) is filled just after the close, so a fill stamped exactly at the funding time T was filled AFTER the funding
was charged: such a trade that OPENS at T does not pay for T, one that CLOSES at T does. A RESTING order (a limit or a
stop-market entry) is different: the engine stamps its fill at the close of the candle in which the price reached it,
but it filled INSIDE that candle, before its close. A resting order (its `ts_init` is earlier than its fill) stamped at
T therefore counts as BEFORE T: the position was held at T. The position at T is the net of the fills stamped before T,
plus the resting fills stamped exactly at T.

The mark price at T is the close of the 1-minute mark candle that closes at T (the series the run holds already).
When that candle is missing the last known mark before T is used and the payment is counted in `mark_missing`.

The engine's own balance is not touched: position sizes inside the run are those of a run without funding. The
payments are a cost line added to the result after the run: per trade (`funding`), in the summary
(`funding_total`, `net_pnl` after funding, `net_pnl_before_funding`) and in the equity curve (at the first candle
close at or after each funding time).

Nothing here runs in a fast job.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from typing import Any

NS = 1_000_000_000
MS_NS = 1_000_000

# the job file of one realistic job carries at most this many funding rows (270 days of 1-hour funding are 6,480)
MAX_FUNDING_ROWS = 20_000
# a position smaller than this (float dust after a full close) is no position
DUST = 1e-9


@dataclass(frozen=True)
class Event:
    """
    One funding time at which a position was open.
    """

    t_ns: int
    qty: float  # signed position size at that instant (long positive)
    mark: float
    rate: float
    payment: float  # signed quote currency, negative = paid
    mark_missing: bool


def _iso(ns: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ns / NS, tz=UTC).strftime("%Y-%m-%d %H:%M")


class FundingPlan:
    """
    What a job asks for: the funding rows of its period and the ranges the API could not cover; after
    `compute` also what was applied.
    """

    def __init__(self) -> None:
        self.on = False
        self.rows: list[tuple[int, float]] = []  # (time ns, rate), oldest first
        self.uncovered: list[tuple[int, int]] = []  # ranges (ns) with no funding data
        self.covered: tuple[int, int] | None = None  # the range the data covers (ns)
        self.marks: Any = (
            None  # the mark candles of the run (`MarkSeries`), set by the realistic context
        )
        self.problem: str | None = (
            None  # why funding cannot be applied (the run goes on without it)
        )
        self.interval_hours: float | None = None
        # the result
        self.events: list[Event] = []
        self.total = 0.0
        self.in_trades = 0.0
        self.in_open = 0.0
        self.unattributed = 0.0
        self.computed = False
        self.resting: set[str] = (
            set()
        )  # ids of the orders that rested (their fills happened inside a candle)

    # ---- the job -------------------------------------------------------------------------------
    @classmethod
    def from_job(cls, raw: Any, *, inverse: bool = False) -> FundingPlan:
        """
        Read the `funding` object of a job. Anything that is wrong turns funding off with a `problem` that the
        result reports: funding is a small cost and never fails a job.
        """
        plan = cls()
        if not isinstance(raw, dict) or raw.get("on") is not True:
            return plan
        plan.on = True
        if inverse:
            plan.problem = "funding is not counted for inverse contracts (their balance is in the coin, not in USDT)"
            return plan
        rows = raw.get("rows")
        if not isinstance(rows, list):
            plan.problem = "the job carried no funding rows"
            return plan
        if len(rows) > MAX_FUNDING_ROWS:
            plan.problem = (
                f"the job carried {len(rows)} funding rows; at most {MAX_FUNDING_ROWS} can be used"
            )
            return plan
        parsed: dict[int, float] = {}
        for row in rows:
            if (
                not isinstance(row, (list, tuple))
                or len(row) != 2
                or isinstance(row[0], bool)
                or not isinstance(row[0], int)
                or isinstance(row[1], bool)
                or not isinstance(row[1], (int, float))
                or row[1] != row[1]
                or abs(row[1]) > 1.0
            ):
                plan.problem = "the funding rows of the job were not valid"
                return plan
            parsed[int(row[0]) * MS_NS] = float(row[1])
        plan.rows = sorted(parsed.items())
        unc = raw.get("uncovered")
        if isinstance(unc, list):
            for rng in unc:
                if (
                    isinstance(rng, (list, tuple))
                    and len(rng) == 2
                    and all(isinstance(x, int) and not isinstance(x, bool) for x in rng)
                    and rng[0] <= rng[1]
                ):
                    plan.uncovered.append((rng[0] * MS_NS, rng[1] * MS_NS))
        cov = raw.get("covered")
        if (
            isinstance(cov, (list, tuple))
            and len(cov) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in cov)
            and cov[0] < cov[1]
        ):
            plan.covered = (cov[0] * MS_NS, cov[1] * MS_NS)
        if len(plan.rows) >= 2:
            gaps = sorted(b[0] - a[0] for a, b in zip(plan.rows, plan.rows[1:], strict=False))
            plan.interval_hours = round(gaps[len(gaps) // 2] / 3_600 / NS, 2)
        return plan

    @property
    def applied(self) -> bool:
        return self.on and self.problem is None

    # ---- the payments --------------------------------------------------------------------------
    def compute(
        self,
        fills: list[dict[str, Any]],
        first_ns: int,
        last_ns: int,
        multiplier: float = 1.0,
    ) -> None:
        """
        The payment at every funding time in `(first_ns, last_ns]` at which a position was open. `fills` are
        `{ts, side, qty}` in time order (stable for equal times), with `init` (the time the order was sent; a fill with
        `init < ts` is a resting order that filled inside the candle; missing = not resting); `self.marks` has `.ts`
        (close times, sorted) and `.c`.
        """
        self.events = []
        marks = self.marks
        i, net = 0, 0.0
        mts = marks.ts
        for t, rate in self.rows:
            if not first_ns < t <= last_ns:
                continue
            while i < len(fills) and fills[i]["ts"] < t:
                f = fills[i]
                net += f["qty"] if f["side"] == "BUY" else -f["qty"]
                i += 1
            at = net  # plus the resting fills stamped exactly at T (the pointer stays: later times take them all)
            j = i
            while j < len(fills) and fills[j]["ts"] == t:
                f = fills[j]
                if f.get("init", t) < t:
                    at += f["qty"] if f["side"] == "BUY" else -f["qty"]
                j += 1
            if abs(at) < DUST:
                continue
            k = bisect.bisect_left(mts, t)
            missing = not (k < len(mts) and mts[k] == t)
            if missing:  # the last known mark before T; before the first mark candle: the first one (counted as missing)
                k = k - 1 if k > 0 else 0
            if not len(mts):
                continue
            mark = float(marks.c[k])
            self.events.append(Event(t, at, mark, rate, -at * mark * rate * multiplier, missing))
        self.total = sum(e.payment for e in self.events)
        self.computed = True

    def adjust_curve(self, curve: list[tuple[int, float]]) -> list[tuple[int, float]]:
        """
        The equity curve with the funding paid so far added at every point (a point at or after a funding time
        carries it).
        """
        out: list[tuple[int, float]] = []
        j, cum = 0, 0.0
        ev = self.events
        for ts, value in curve:
            while j < len(ev) and ev[j].t_ns <= ts:
                cum += ev[j].payment
                j += 1
            out.append((ts, value + cum))
        return out

    def attribute(self, trades: list[dict[str, Any]], open_entry_ns: int | None) -> None:
        """
        Put every payment on the trade that held the position: `entry < T <= exit`, where an entry (or an exit) that
        is a RESTING order fill stamped exactly at T counts as before T (see the module text). A payment of the
        position still open at the end goes to `in_open`. Every trade row gets `funding` (0.0 when none).
        """
        spans = sorted(
            ((int(t["_entry_ns"]), int(t["_exit_ns"]), t) for t in trades), key=lambda s: s[:2]
        )
        entries = [s[0] for s in spans]
        for t in trades:
            t["funding"] = 0.0
        self.in_trades = self.in_open = self.unattributed = 0.0
        resting = self.resting
        for e in self.events:
            k = bisect.bisect_right(entries, e.t_ns) - 1
            owner = None
            while k >= 0:
                entry, exit_, trade = spans[k]
                opened = entry < e.t_ns or (
                    entry == e.t_ns and str(trade.get("_open_oid")) in resting
                )
                kept = exit_ > e.t_ns or (
                    exit_ == e.t_ns and str(trade.get("_close_oid")) not in resting
                )
                if opened and kept:
                    owner = trade
                    break
                if entry < e.t_ns:
                    break
                k -= 1
            if owner is not None:
                owner["funding"] += e.payment
                self.in_trades += e.payment
            elif open_entry_ns is not None and open_entry_ns <= e.t_ns:
                self.in_open += e.payment
            else:
                self.unattributed += e.payment

    # ---- what the result says ------------------------------------------------------------------
    def meta(self, last_ns: int) -> dict[str, Any]:
        """
        `meta.realistic.funding`: what was asked for and what was applied.
        """
        doc: dict[str, Any] = {"requested": self.on, "applied": self.applied}
        if not self.on:
            return doc
        if self.problem:
            doc["reason"] = self.problem
            return doc
        doc.update(
            {
                "rows": sum(1 for t, _ in self.rows if t <= last_ns),
                "payments": len(self.events),
                "total": self.total,
                "in_open_position": self.in_open,
                "unattributed": self.unattributed,
                "mark_missing": sum(1 for e in self.events if e.mark_missing),
                "interval_hours": self.interval_hours,
                "covered_from": _iso(self.covered[0]) if self.covered else None,
                "covered_to": _iso(self.covered[1]) if self.covered else None,
                "uncovered": [{"from": _iso(a), "to": _iso(b)} for a, b in self.uncovered[:5]],
                "uncovered_ranges": len(self.uncovered),
            }
        )
        return doc

    def warnings(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if not self.on:
            return out
        if self.problem:
            out.append(
                {
                    "severity": "warning",
                    "code": "funding_not_applied",
                    "message": f"Funding was NOT counted in this backtest: {self.problem}.",
                }
            )
            return out
        if self.uncovered:
            first = self.uncovered[0]
            more = (
                f" and {len(self.uncovered) - 1} more range(s)" if len(self.uncovered) > 1 else ""
            )
            out.append(
                {
                    "severity": "warning",
                    "code": "funding_not_counted",
                    "message": (
                        "Funding is not counted for the part of the period the funding data does not cover: "
                        f"{_iso(first[0])} to {_iso(first[1])} UTC{more}. A position held then paid or "
                        "received nothing in this result."
                    ),
                }
            )
        missing = sum(1 for e in self.events if e.mark_missing)
        if missing:
            out.append(
                {
                    "severity": "warning",
                    "code": "funding_mark_missing",
                    "message": (
                        f"{missing} funding payment(s) fell on a minute with no mark price candle; the last "
                        "known mark price was used for them."
                    ),
                }
            )
        return out
