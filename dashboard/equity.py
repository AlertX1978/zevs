"""
Running equity and drawdown (Patch D20) of the account the Monitor shows.

Equity = account balance + the unrealized PnL of the open positions (the same mark-price estimate
the positions table shows), in the account currency. The drawdown is `equity / running peak - 1`
in percent; the maximum drawdown is the deepest value seen. This is the ACCOUNT total: per-strategy
curves are roadmap item 4.4.

`EquityTracker` is synchronous and free of I/O. It keeps the series in memory with a hard cap (when
it is full every second point is dropped and the sampling gap doubles, so a long session keeps its
whole shape at a lower resolution). Peak and maximum drawdown are tracked exactly and do not depend
on which points survive.
"""

from __future__ import annotations

import math
import time
from collections import deque
from decimal import Decimal
from typing import Any

SAMPLE_INTERVAL_S = 5.0  # while anything changes
HEARTBEAT_INTERVAL_S = 60.0  # an unchanged value is still recorded this often
EARLY_WINDOW_S = (
    60.0  # Patch D21: a new series is sampled every interval (changed or not) for this long
)
FORCE_MIN_GAP_S = 1.0  # a fill samples at once, but never more often than this
MAX_POINTS = 4000  # the live series in memory (about 5.5 h at 5 s before thinning)


def thin(points: list[list[float]], limit: int) -> list[list[float]]:
    """
    Halve `points` (keep every second one, always keeping the last) until at most `limit` remain.
    """
    out = points
    while len(out) > limit:
        out = [p for i, p in enumerate(out) if i % 2 == 0 or i == len(out) - 1]
    return out


def _decimal(value: Any) -> Decimal | None:
    """
    A finite Decimal from a stored number or text; None when it is missing or unusable.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return number if number.is_finite() and math.isfinite(float(number)) else None


def _deepest_drop(points: list[list[float]]) -> Decimal:
    """
    The deepest fall below the running peak the stored points show, as an amount (0 when none).
    """
    deepest = Decimal(0)
    top: Decimal | None = None
    for point in points:
        value = _decimal(point[1])
        if value is None:
            continue
        top = value if top is None or value > top else top
        deepest = max(deepest, top - value)
    return deepest


class EquityTracker:
    """
    The equity series, its running peak and maximum drawdown.
    """

    def __init__(self, max_points: int = MAX_POINTS, interval_s: float = SAMPLE_INTERVAL_S) -> None:
        self.max_points = max_points
        self.base_interval_s = interval_s
        self.generation = 0
        self.reset("start")

    def reset(self, reason: str = "restart") -> None:
        """
        Start over (the trading state was reset: a node restart or a mode switch). `reason` tells the
        web why: "start" (this process began), "restart" (node restart / mode switch), "currency".
        """
        self.reset_reason = reason
        self.points: deque[list[float]] = deque()  # [ts, equity, drawdown %]
        self.currency: str | None = None
        self.peak: Decimal | None = None
        self.max_drawdown_pct = 0.0
        # Patch D75: the equity of the first sample of this series (the figure the KPI cards measure P&L from) and the deepest
        # drop below the peak as an amount (the percent above is the deepest as a share of the peak)
        self.start_equity: Decimal | None = None
        self.max_drawdown_amount = Decimal(0)
        self.last_equity: Decimal | None = None
        self.last_ts = 0.0
        self.interval_s = self.base_interval_s
        self.generation += 1
        self.thinned = False
        self.started_at = (
            time.time()
        )  # Patch D21: when this series started (shown as "new session since")

    # ------------------------------------------------------------------ sampling

    def due(self, now: float, equity: Decimal, *, force: bool = False) -> bool:
        """
        Whether a sample of `equity` taken at `now` should be recorded.
        """
        if self.last_equity is None:
            return True
        gap = now - self.last_ts
        if force:
            return gap >= FORCE_MIN_GAP_S
        if gap < self.interval_s:
            return False
        if equity != self.last_equity or gap >= HEARTBEAT_INTERVAL_S:
            return True
        # Patch D21: a flat account must still draw a line soon after a (re)start, so the first
        # minute of a series is sampled every interval even when nothing changes
        return bool(self.points) and now - self.points[0][0] < EARLY_WINDOW_S

    def add(self, now: float, equity: Decimal, currency: str) -> list[float] | None:
        """
        Record a sample; returns the stored point `[ts, equity, drawdown %]` (None if it is older than
        the last one). A change of currency starts a new series.
        """
        if self.currency is not None and currency != self.currency:
            self.reset("currency")
        if now < self.last_ts:
            return None
        if not math.isfinite(float(equity)):  # Patch DB1: a sum beyond the range of a float
            return None
        self.currency = currency
        if self.peak is None or equity > self.peak:
            self.peak = equity
        drawdown = float((equity / self.peak - 1) * 100) if self.peak > 0 else 0.0
        if not math.isfinite(drawdown):
            return None
        drawdown = min(0.0, round(drawdown, 6))
        self.max_drawdown_pct = min(self.max_drawdown_pct, drawdown)
        if self.start_equity is None:
            self.start_equity = equity
        self.max_drawdown_amount = max(self.max_drawdown_amount, self.peak - equity)
        point = [round(now, 3), float(equity), drawdown]
        self.points.append(point)
        self.last_equity, self.last_ts = equity, now
        if len(self.points) > self.max_points:
            self.points = deque(thin(list(self.points), self.max_points // 2 + 1))
            self.interval_s *= 2
            self.thinned = True
        return point

    def restore(
        self,
        points: list[list[float]],
        currency: str | None,
        peak: str | float | None,
        max_drawdown_pct: float | None,
        start_equity: str | float | None = None,
        max_drawdown_amount: str | float | None = None,
    ) -> None:
        """
        Continue a stored series (a dashboard restart inside a paper session). Patch D75: the starting equity
        is the stored one (else the first stored point) and the deepest drop as an amount is the stored one or
        the deepest the stored points show, whichever is larger.
        """
        if not points:
            return
        stored_start = _decimal(start_equity)
        if stored_start is None:
            stored_start = _decimal(points[0][1])
        stored_amount = max(_decimal(max_drawdown_amount) or Decimal(0), _deepest_drop(points))
        if self.points:
            # this process already sampled (a slow journal load): keep those, add the older stored
            # points and never let the fresh tracker lower the stored peak / raise the stored drawdown
            first = self.points[0][0]
            older = [list(p) for p in points if p[0] < first]
            self.points = deque(thin(older + list(self.points), self.max_points))
            try:
                if peak is not None and (self.peak is None or Decimal(str(peak)) > self.peak):
                    self.peak = Decimal(str(peak))
            except ArithmeticError:
                pass
            self.max_drawdown_pct = min(self.max_drawdown_pct, float(max_drawdown_pct or 0.0))
            self.max_drawdown_amount = max(self.max_drawdown_amount, stored_amount)
            if older:  # the series began earlier than this process's first sample
                self.started_at = min(self.started_at, float(older[0][0]))
                if stored_start is not None:
                    self.start_equity = stored_start
            return
        self.points = deque([list(p) for p in points[-self.max_points :]])
        self.started_at = min(self.started_at, float(points[0][0]))
        self.currency = currency
        try:
            self.peak = Decimal(str(peak)) if peak is not None else None
        except ArithmeticError:
            self.peak = None
        if self.peak is None:
            self.peak = Decimal(str(max(p[1] for p in points)))
        self.max_drawdown_pct = min(0.0, float(max_drawdown_pct or 0.0))
        self.start_equity = stored_start
        self.max_drawdown_amount = stored_amount
        self.last_ts = float(points[-1][0])
        self.last_equity = Decimal(str(points[-1][1]))

    # -------------------------------------------------------------------- views

    def summary(self) -> dict[str, Any]:
        """
        The small block of the snapshot / updates: no points.
        """
        last = self.points[-1] if self.points else None
        return {
            "generation": self.generation,
            "currency": self.currency,
            "points": len(self.points),
            "equity": None if last is None else last[1],
            "peak": None if self.peak is None else float(self.peak),
            "drawdown_pct": None if last is None else last[2],
            "max_drawdown_pct": self.max_drawdown_pct,
            # Patch D75 (the KPI cards): extra keys, an older web ignores them
            "start_equity": None if self.start_equity is None else float(self.start_equity),
            "max_drawdown_amount": float(self.max_drawdown_amount),
            "thinned": self.thinned,
            "started_at": round(self.started_at, 3),
            "reset_reason": self.reset_reason,
        }

    def series(self) -> list[list[float]]:
        """
        All points, oldest first.
        """
        return [list(p) for p in self.points]
