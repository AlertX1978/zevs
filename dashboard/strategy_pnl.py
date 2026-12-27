"""
Per-strategy P&L (Patch 4.4): realized, unrealized, total, fees, trade count and win rate per
Nautilus strategy id, rolled up to deployments, plus a bounded P&L curve per strategy.

Everything here is synchronous, free of I/O and fed by the events the dashboard already follows
(fills and position events); nothing is read from or written to the node. The accounting is
plain dicts of decimal strings so the paper journal can store the same structure:

* `stats` of one strategy: `{"fills", "trades", "wins", "losses", "realized": {ccy: amount},
  "fees": {ccy: amount}}`. `realized` is the sum of the final `realized_pnl` of the positions the
  strategy closed (a position's `realized_pnl` already contains its partial closes); the partial
  closes of positions that are still open are added when the table is built.
* A "trade" is a closed position. It is a win when its realized PnL is above zero, a loss when
  below zero; a break-even trade counts as a trade only.
* Fees are the commissions of the fills. `realized_pnl` as the node reports it is already net of the
  commissions charged in the settlement currency, so the total is NOT reduced by the fees again;
  they are shown so the user can see what trading cost.

A strategy's P&L curve is `realized + unrealized` in one currency over time, starting at 0 when the
strategy first shows activity. Series are capped (`MAX_POINTS` per strategy, `MAX_SERIES`
strategies) and thinned the same way as the account equity curve (`equity.thin`).
"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .equity import thin
from .labels import SINGLE_ENGINE_ID_RE, SINGLE_ENGINE_STRATEGY_ID

UNATTRIBUTED = "unattributed"  # an event without a strategy id
OTHER = "(other)"  # strategies beyond the cap
MAX_STRATEGIES = 40  # strategy ids tracked (rows of the table)
MAX_SERIES = 20  # strategies with a P&L curve (the multi engine runs at most 20 instances)
MAX_POINTS = 1000  # points per strategy curve in memory
SAMPLE_INTERVAL_S = 5.0  # while a strategy's value changes
HEARTBEAT_INTERVAL_S = 60.0  # an unchanged value is still recorded this often
FORCE_MIN_GAP_S = 1.0  # a fill samples at once, but never more often than this
MAX_CLOSE_KEYS = 5000  # closed positions remembered to ignore a repeated close event
PNL_PLACES = 4
FEE_PLACES = 6


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _fmt(value: Decimal, places: int = PNL_PLACES) -> str:
    try:
        value = round(value, places)
    except InvalidOperation:  # Patch DB1: too many digits to round (a price of 1e300)
        pass
    return format(value, "f")


def money_parts(money: Any) -> tuple[Decimal, str] | None:
    """
    `(amount, currency)` of a `{"amount", "currency"}` money value; None when unusable.
    """
    if not isinstance(money, Mapping):
        return None
    amount, currency = _dec(money.get("amount")), money.get("currency")
    if amount is None or not isinstance(currency, str) or not currency:
        return None
    return amount, currency


def _add(into: dict[str, str], money: Any, places: int = 8) -> None:
    parts = money_parts(money)
    if parts is None:
        return
    amount, currency = parts
    into[currency] = _fmt((_dec(into.get(currency)) or Decimal(0)) + amount, places)


def new_stats() -> dict[str, Any]:
    """
    An empty per-strategy accounting record.
    """
    return {"fills": 0, "trades": 0, "wins": 0, "losses": 0, "realized": {}, "fees": {}}


def add_fill(stats: dict[str, Any], commission: Any) -> None:
    """
    A fill: counted, and its commission added to the fees.
    """
    stats["fills"] += 1
    _add(stats["fees"], commission)


def add_close(stats: dict[str, Any], realized: Any) -> None:
    """
    A closed position with its final realized PnL (None: unknown, counted as a break-even trade).
    """
    stats["trades"] += 1
    _add(stats["realized"], realized)
    parts = money_parts(realized)
    if parts is not None:
        if parts[0] > 0:
            stats["wins"] += 1
        elif parts[0] < 0:
            stats["losses"] += 1


def win_rate(wins: int, trades: int) -> float | None:
    """
    Share of the closed trades that won (None before the first closed trade).
    """
    return None if trades <= 0 else round(wins / trades, 4)


class Acc:
    """
    Decimal accumulator of one row of the table (a strategy, a deployment or the whole account).
    """

    def __init__(self) -> None:
        self.fills = self.trades = self.wins = self.losses = 0
        self.open_positions = self.unpriced = 0
        self.realized: dict[str, Decimal] = {}
        self.unrealized: dict[str, Decimal] = {}
        self.fees: dict[str, Decimal] = {}

    @staticmethod
    def _bump(into: dict[str, Decimal], ccy: str, amount: Decimal) -> None:
        into[ccy] = into.get(ccy, Decimal(0)) + amount

    def add_stats(self, stats: Mapping[str, Any]) -> None:
        for key in ("fills", "trades", "wins", "losses"):
            setattr(self, key, getattr(self, key) + int(stats.get(key) or 0))
        for ccy, amount in (stats.get("realized") or {}).items():
            if (number := _dec(amount)) is not None:
                self._bump(self.realized, ccy, number)
        for ccy, amount in (stats.get("fees") or {}).items():
            if (number := _dec(amount)) is not None:
                self._bump(self.fees, ccy, number)

    def add_position(self, realized: Any, unrealized: Any, *, priced: bool) -> None:
        """
        An open position: its partial-close realized PnL and its unrealized PnL.
        """
        self.open_positions += 1
        parts = money_parts(realized)
        if parts is not None:
            self._bump(self.realized, parts[1], parts[0])
        parts = money_parts(unrealized)
        if priced and parts is not None:
            self._bump(self.unrealized, parts[1], parts[0])
        else:
            self.unpriced += 1

    def merge(self, other: Acc) -> None:
        for key in ("fills", "trades", "wins", "losses", "open_positions", "unpriced"):
            setattr(self, key, getattr(self, key) + getattr(other, key))
        for mine, theirs in (
            (self.realized, other.realized),
            (self.unrealized, other.unrealized),
            (self.fees, other.fees),
        ):
            for ccy, amount in theirs.items():
                self._bump(mine, ccy, amount)

    def total(self, currency: str) -> Decimal:
        return self.realized.get(currency, Decimal(0)) + self.unrealized.get(currency, Decimal(0))

    def currencies(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for ccy in sorted({*self.realized, *self.unrealized, *self.fees}):
            realized = self.realized.get(ccy, Decimal(0))
            unrealized = self.unrealized.get(ccy, Decimal(0))
            out[ccy] = {
                "realized": _fmt(realized),
                "unrealized": _fmt(unrealized),
                "total": _fmt(realized + unrealized),
                "fees": _fmt(self.fees.get(ccy, Decimal(0)), FEE_PLACES),
            }
        return out

    def row(self) -> dict[str, Any]:
        return {
            "open_positions": self.open_positions,
            "unpriced_positions": self.unpriced,
            "fills": self.fills,
            "trades": self.trades,
            "wins": self.wins,
            "losses": self.losses,
            "win_rate": win_rate(self.wins, self.trades),
            "currencies": self.currencies(),
        }


def rollup(
    accs: Mapping[str, Acc],
    segs: Mapping[str, tuple[str, Mapping[str, Any] | None]],
    labels: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """
    Build the three views of the table: `(strategies, deployments, combined)`.

    `accs` is keyed by segment key (see `Segments`) and `segs[key]` is `(strategy id, label the
    segment was recorded under)`. A segment row keeps the name of the deployment that earned it,
    even after the strategy id was reused by another deployment; the current `labels` only refresh
    the name while they still name the same deployment. A deployment is the group of segments that
    share the `deployment_id` (a segment without one is its own group).
    """
    labels = labels or {}
    strategies: list[dict[str, Any]] = []
    groups: dict[str, dict[str, Any]] = {}
    combined = Acc()
    for key in sorted(accs):
        acc = accs[key]
        sid, stored = segs.get(key, (key, None))
        current = resolve_label(sid, labels)
        stored_dep = (stored or {}).get("deployment_id")
        cur_dep = (current or {}).get("deployment_id")
        label = (
            current if (stored is None or stored_dep is None or cur_dep == stored_dep) else stored
        )
        label = label or {}
        dep = label.get("deployment_id") if isinstance(label.get("deployment_id"), str) else None
        row: dict[str, Any] = {
            "key": key,
            "strategy_id": sid,
            "deployment_id": dep,
            "name": label.get("name"),
            "version": label.get("version"),
            "instrument_id": label.get("instrument_id"),
            **acc.row(),
        }
        strategies.append(row)
        combined.merge(acc)
        gkey = dep or key
        group = groups.get(gkey)
        if group is None:
            group = groups[gkey] = {
                "acc": Acc(),
                "deployment_id": dep,
                "key": gkey,
                "name": label.get("name"),
                "version": label.get("version"),
                "instances": [],
                "instrument_ids": [],
            }
        group["acc"].merge(acc)
        group["instances"].append(sid)
        if label.get("instrument_id") and label["instrument_id"] not in group["instrument_ids"]:
            group["instrument_ids"].append(label["instrument_id"])
    deployments = [
        {
            "key": g["key"],
            "deployment_id": g["deployment_id"],
            "name": g["name"],
            "version": g["version"],
            "instances": g["instances"],
            "instrument_ids": g["instrument_ids"],
            **g["acc"].row(),
        }
        for g in sorted(groups.values(), key=lambda g: g["key"])
    ]
    return strategies, deployments, combined.row()


def resolve_label(sid: str, labels: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """
    The label of a strategy id; the single engine's `GraphStrategy-001` label also names any other
    `GraphStrategy-NNN` id (the node numbers the strategy by registration order).
    """
    if sid in labels:
        return labels[sid]
    single = labels.get(SINGLE_ENGINE_STRATEGY_ID)
    if single is not None and SINGLE_ENGINE_ID_RE.fullmatch(sid):
        return single
    return None


_LABEL_FIELDS = ("name", "version", "deployment_id", "instrument_id")
MAX_SEGMENTS = 2 * MAX_STRATEGIES


class Segments:
    """
    Which deployment a Nautilus strategy id belongs to, over time (Patch 4.4 review fix).

    A strategy id can be reused by another deployment (a single-engine redeploy always runs as
    `GraphStrategy-001`; the multi engine reuses `GraphStrategy-<slot>` when a deployment on the same
    coin is replaced). The figures are therefore kept per SEGMENT `(strategy id, deployment id)`, key
    `"<sid>@<dep>"` (just `"<sid>"` while no deployment id was ever labelled). A new segment starts only
    when a DIFFERENT, non-empty deployment id is labelled for the id; a missing label (status lag, a
    restart) keeps the current one, and the first deployment id of a segment without one is adopted
    by it. The state is one JSON-friendly dict (`{"current": {sid: key}, "info": {key: {...}}}`) so the
    paper journal can store it in its meta.
    """

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data if data is not None else {}
        self.data.setdefault("current", {})
        self.data.setdefault("info", {})

    @property
    def current(self) -> dict[str, str]:
        return self.data["current"]

    @property
    def info(self) -> dict[str, dict[str, Any]]:
        return self.data["info"]

    @staticmethod
    def _dep(label: Mapping[str, Any] | None) -> str | None:
        dep = label.get("deployment_id") if isinstance(label, Mapping) else None
        return dep if isinstance(dep, str) and dep else None

    def peek(self, sid: str, label: Mapping[str, Any] | None) -> str:
        """
        The key an event of `sid` would be recorded under now (nothing is changed).
        """
        dep = self._dep(label)
        cur = self.current.get(sid)
        if cur is None:
            return f"{sid}@{dep}" if dep else sid
        cur_dep = self.info.get(cur, {}).get("dep")
        if dep and cur_dep != dep:
            return f"{sid}@{dep}"
        return cur

    def key_for(
        self, sid: str, label: Mapping[str, Any] | None
    ) -> tuple[str, tuple[str, str] | None]:
        """
        The segment key of an event of `sid` (starting or adopting a segment as the rules say), and
        `(old key, new key)` when a segment without a deployment id was renamed by adopting one.
        """
        key = self.peek(sid, label)
        dep = self._dep(label)
        moved: tuple[str, str] | None = None
        cur = self.current.get(sid)
        if key not in self.info:
            if len(self.info) >= MAX_SEGMENTS:
                return OTHER, None
            if cur is not None and dep and self.info.get(cur, {}).get("dep") is None:
                info = self.info.pop(
                    cur
                )  # the segment had no deployment id yet: it keeps its figures
                info["dep"] = dep
                self.info[key] = info
                moved = (cur, key)
            else:
                self.info[key] = {"sid": sid, "dep": dep, "label": None}
        self.current[sid] = key
        if isinstance(label, Mapping) and label.get("name"):
            self.info[key]["label"] = {k: label[k] for k in _LABEL_FIELDS if k in label}
        return key, moved


class PnlCurve:
    """
    One strategy's P&L curve `[time, pnl]`, capped; when full every second point is dropped and the
    sampling gap doubles (the newest point is always kept).
    """

    def __init__(self, max_points: int = MAX_POINTS) -> None:
        self.max_points = max_points
        self.points: deque[list[float]] = deque()
        self.interval_s = SAMPLE_INTERVAL_S
        self.last_value: Decimal | None = None
        self.last_ts = 0.0
        self.thinned = False

    def due(self, now: float, value: Decimal, *, force: bool = False) -> bool:
        if self.last_value is None:
            return True
        gap = now - self.last_ts
        if force:
            return gap >= FORCE_MIN_GAP_S
        if gap < self.interval_s:
            return False
        return value != self.last_value or gap >= HEARTBEAT_INTERVAL_S

    def add(self, now: float, value: Decimal) -> list[float] | None:
        """
        Record a sample; returns the stored point, None when it is older than the last one.
        """
        if self.points and now <= self.last_ts:
            return None
        try:
            point = [round(now, 3), float(round(value, 6))]
        except ArithmeticError:  # Patch DB1: more digits than a Decimal rounds
            return None
        if not math.isfinite(point[1]):  # Patch DB1: beyond the range of a float
            return None
        self.points.append(point)
        self.last_value, self.last_ts = value, now
        if len(self.points) > self.max_points:
            self.points = deque(thin(list(self.points), self.max_points // 2 + 1))
            self.interval_s *= 2
            self.thinned = True
        return point

    def restore(self, points: Iterable[list[float]]) -> None:
        """
        Continue a stored curve (a dashboard restart inside a paper session). Points this process
        already sampled are kept; older stored points go in front.
        """
        stored = [[float(p[0]), float(p[1])] for p in points]
        if not stored:
            return
        if self.points:
            first = self.points[0][0]
            older = [p for p in stored if p[0] < first]
            self.points = deque(thin(older + list(self.points), self.max_points))
            return
        self.points = deque(thin(stored, self.max_points))
        self.last_ts = self.points[-1][0]
        self.last_value = Decimal(str(self.points[-1][1]))

    def series(self) -> list[list[float]]:
        return [list(p) for p in self.points]


MAX_RISK_CURRENCIES = 8  # currencies tracked per strategy row (the account has one or two)
DEPLOYMENT_RISK_PREFIX = (
    "dep:"  # the figures of a whole deployment (all its instances added up) are kept under dep:<id>
)
MAX_RISK_KEYS = 4 * MAX_STRATEGIES  # rows, plus the deployments they roll up to


class StrategyRisk:
    """
    Patch D75: the best P&L a strategy row has shown and the deepest fall from it, per currency.

    A row is a segment (`<strategy id>@<deployment id>`). Per currency the row keeps its `peak` (the highest `total`
    = realized + unrealized it has shown, never below 0: every row starts at 0) and its `max_drawdown` (the deepest
    `peak - total` so far). The drawdown NOW is `peak - total` for the total at the moment, so it is not stored.
    `observe` is called with the current total at every sampling tick (so fills, closes and mark-price changes
    all count), and a restore never lowers a peak or makes the deepest fall shallower. Memory only here; the paper
    journal stores `dump()` with the curves and gives it back through `restore`.
    """

    def __init__(self) -> None:
        self.rows: dict[
            str, dict[str, list[Decimal]]
        ] = {}  # key -> currency -> [peak, max drawdown]

    def clear(self) -> None:
        self.rows = {}

    def observe(self, key: str, currency: str, total: Decimal) -> bool:
        """
        Take the current `total` of a row; returns whether a stored figure changed.
        """
        if not total.is_finite():
            return False
        by_ccy = self.rows.setdefault(key, {})
        entry = by_ccy.get(currency)
        if entry is None:
            if len(by_ccy) >= MAX_RISK_CURRENCIES:
                return False
            peak = max(Decimal(0), total)
            entry = by_ccy[currency] = [peak, peak - total]
            return True
        changed = False
        if total > entry[0]:
            entry[0], changed = total, True
        fall = entry[0] - total
        if fall > entry[1]:
            entry[1], changed = fall, True
        return changed

    def move(self, old: str, new: str) -> None:
        """
        A segment without a deployment id adopted one: its figures follow the new key.
        """
        if old in self.rows and old != new:
            moved = self.rows.pop(old)
            mine = self.rows.setdefault(new, {})
            for ccy, (peak, deepest) in moved.items():
                self._raise(mine, ccy, peak, deepest)

    @staticmethod
    def _raise(
        by_ccy: dict[str, list[Decimal]], currency: str, peak: Decimal, deepest: Decimal
    ) -> None:
        entry = by_ccy.get(currency)
        if entry is None:
            if len(by_ccy) < MAX_RISK_CURRENCIES:
                by_ccy[currency] = [max(Decimal(0), peak), max(Decimal(0), deepest)]
            return
        entry[0] = max(entry[0], peak)
        entry[1] = max(entry[1], deepest)

    def restore(self, stored: Any) -> None:
        """
        Merge stored figures (`dump()` of an earlier process of the same session): never lower a peak, never
        make the deepest fall shallower. Anything malformed is skipped.
        """
        if not isinstance(stored, Mapping):
            return
        for key, by_ccy in list(stored.items())[:MAX_RISK_KEYS]:
            if not isinstance(key, str) or not isinstance(by_ccy, Mapping):
                continue
            for ccy, pair in list(by_ccy.items())[:MAX_RISK_CURRENCIES]:
                if not isinstance(ccy, str) or not ccy:
                    continue
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                peak, deepest = _dec(pair[0]), _dec(pair[1])
                if peak is None or deepest is None:
                    continue
                self._raise(self.rows.setdefault(key, {}), ccy, peak, deepest)

    def restore_curve(self, key: str, currency: str | None, points: Iterable[Any]) -> None:
        """
        The same for a stored P&L curve `[time, pnl]` (the account currency): its highest value is a peak and
        its deepest fall from a running peak a fall, so an older journal without stored figures still restores.
        """
        if not currency:
            return
        top = Decimal(0)
        deepest = Decimal(0)
        for point in points:
            value = _dec(point[1]) if isinstance(point, (list, tuple)) and len(point) >= 2 else None
            if value is None:
                continue
            top = max(top, value)
            deepest = max(deepest, top - value)
        self._raise(self.rows.setdefault(key, {}), currency, top, deepest)

    def restore_sum(self, key: str, currency: str | None, curves: Iterable[Iterable[Any]]) -> None:
        """
        The same for a whole deployment from the stored curves of its rows, for a journal that has no figures of
        its own. The curves are sampled and thinned one by one, so a row's value between two of its points is NOT
        known, and adding them as step functions could overstate the sum. The sum is therefore taken only at the
        instants where EVERY row that has started has a stored point at exactly that time (a row counts 0 before
        its first point; its curve starts at 0); there the sum is exact. The best value (never below 0) and the
        deepest fall of those instants are merged in: they can be lower than the truth, never higher. With no such
        instant (or only one) nothing is stored (the page then shows a dash).
        """
        if not currency:
            return
        series: list[list[tuple[float, Decimal]]] = []
        for curve in curves:
            if not isinstance(curve, (list, tuple)):
                continue
            pts: list[tuple[float, Decimal]] = []
            for point in curve:
                if not isinstance(point, (list, tuple)) or len(point) < 2:
                    continue
                value = _dec(point[1])
                try:
                    ts = float(point[0])
                except (TypeError, ValueError):
                    continue
                if value is not None and math.isfinite(ts):
                    pts.append((ts, value))
            if pts:
                series.append(sorted(pts, key=lambda p: p[0]))
        if not series:
            return
        at = [dict(pts) for pts in series]
        first = [pts[0][0] for pts in series]
        top = Decimal(0)
        deepest = Decimal(0)
        seen = 0
        for ts in sorted({ts for pts in series for ts, _ in pts}):
            if any(f <= ts and ts not in values for f, values in zip(first, at, strict=True)):
                continue  # a row that has started has no stored point here: its value is not known
            seen += 1
            total = sum((values.get(ts, Decimal(0)) for values in at), Decimal(0))
            top = max(top, total)
            deepest = max(deepest, top - total)
        if seen >= 2:  # one instant is no basis for a figure
            self._raise(self.rows.setdefault(key, {}), currency, top, deepest)

    def dump(self) -> dict[str, dict[str, list[str]]]:
        """
        What the journal stores: key -> currency -> [peak, deepest fall] as decimal text.
        """
        return {
            key: {ccy: [_fmt(p, 8), _fmt(d, 8)] for ccy, (p, d) in by_ccy.items()}
            for key, by_ccy in self.rows.items()
        }

    def view(
        self,
        key: str,
        totals: Mapping[str, Decimal],
        start_equity: Decimal | None,
        equity_ccy: str | None,
    ) -> dict[str, dict[str, Any]]:
        """
        The figures of one row for the table: per currency `peak`, `drawdown` (now), `max_drawdown` as text, and
        `drawdown_pct` / `max_drawdown_pct` as a percent of the ACCOUNT's starting equity (only in the account's
        own currency and while the starting equity is known, else None).
        """
        out: dict[str, dict[str, Any]] = {}
        for ccy, (peak, deepest) in self.rows.get(key, {}).items():
            total = totals.get(ccy, Decimal(0))
            fall = max(Decimal(0), peak - total)
            deepest = max(deepest, fall)
            use_pct = ccy == equity_ccy and start_equity is not None and start_equity > 0
            out[ccy] = {
                "peak": _fmt(peak),
                "drawdown": _fmt(fall),
                "max_drawdown": _fmt(deepest),
                "drawdown_pct": _pct(fall, start_equity) if use_pct else None,
                "max_drawdown_pct": _pct(deepest, start_equity) if use_pct else None,
            }
        return out


def _pct(amount: Decimal, base: Decimal | None) -> float | None:
    if base is None or base <= 0:
        return None
    try:
        value = float(amount / base * 100)
    except (ArithmeticError, ValueError, OverflowError):
        return None
    return round(value, 4) if math.isfinite(value) else None


class StrategyPnlBook:
    """
    The accounting records and the P&L curves of the strategies of the current trading state.
    """

    def __init__(self) -> None:
        self.generation = 0
        self.reset("start")

    def reset(self, reason: str = "restart") -> None:
        """
        Forget everything (the trading state was reset: a node restart or a mode switch).
        """
        self.stats: dict[str, dict[str, Any]] = {}
        self.curves: dict[str, PnlCurve] = {}
        self.first_seen: dict[str, float] = {}
        self.seg = Segments()
        self.risk = StrategyRisk()  # Patch D75: peaks and drawdowns, reset with everything else
        self.currency: str | None = None
        self._close_keys: deque[str] = deque()
        self._close_set: set[str] = set()
        self.generation += 1
        self.reset_reason = reason
        self.truncated = False
        self.started_at = time.time()

    def stats_of(
        self, strategy_id: Any, label: Mapping[str, Any] | None, now: float
    ) -> dict[str, Any]:
        """
        The accounting record of the segment an event of `strategy_id` belongs to (past the cap the
        extra segments fold into `(other)`).
        """
        sid = strategy_id if isinstance(strategy_id, str) and strategy_id else UNATTRIBUTED
        key, moved = self.seg.key_for(sid, label)
        if moved and moved[0] in self.stats:
            self.stats[moved[1]] = self.stats.pop(moved[0])
            if moved[0] in self.curves:
                self.curves[moved[1]] = self.curves.pop(moved[0])
            if moved[0] in self.first_seen:
                self.first_seen[moved[1]] = self.first_seen.pop(moved[0])
            self.risk.move(moved[0], moved[1])
        if key not in self.stats and len(self.stats) >= MAX_STRATEGIES:
            self.truncated = True
            key = OTHER
        stats = self.stats.get(key)
        if stats is None:
            stats = self.stats[key] = new_stats()
            self.first_seen.setdefault(key, now)
        return stats

    def touch(self, strategy_id: Any, label: Mapping[str, Any] | None, now: float) -> None:
        """
        The strategy shows activity (a position or a fill): it gets a row and, later, a curve.
        """
        self.stats_of(strategy_id, label, now)

    def on_fill(
        self, strategy_id: Any, label: Mapping[str, Any] | None, commission: Any, now: float
    ) -> None:
        add_fill(self.stats_of(strategy_id, label, now), commission)

    def on_close(
        self,
        strategy_id: Any,
        label: Mapping[str, Any] | None,
        realized: Any,
        close_key: str,
        now: float,
    ) -> bool:
        """
        A closed position; False (and nothing counted) when `close_key` was already seen.
        """
        if close_key in self._close_set:
            return False
        self._close_set.add(close_key)
        self._close_keys.append(close_key)
        if len(self._close_keys) > MAX_CLOSE_KEYS:
            self._close_set.discard(self._close_keys.popleft())
        add_close(self.stats_of(strategy_id, label, now), realized)
        return True

    def curve(self, sid: str) -> PnlCurve | None:
        """
        The curve of `sid`, created on demand; None past `MAX_SERIES` curves.
        """
        curve = self.curves.get(sid)
        if curve is None:
            if len(self.curves) >= MAX_SERIES:
                return None
            curve = self.curves[sid] = PnlCurve()
        return curve

    def clear_curves(self) -> None:
        self.curves = {}
        self.generation += 1
