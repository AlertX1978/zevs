"""
Strategy ledger (Patch D53): the ended runs of the deployments of the paper sessions.

A strategy run is one deployment's time on the node inside one paper session: from the moment the
dashboard first sees it listed in the node status until the user stops it, another deployment takes
over its strategy id, or the session ends (node restart, paper reset, mode switch). This module is
the synchronous, I/O-free half: the validated summary of a run (`clean_entry`), the bounded in-memory
index the endpoint pages through (`Ledger`), the entries built from the finished sessions that were
stored before this patch (`entries_from_meta`) and the rules that pick a run's records out of its
session (`select_records`). `journal.py` creates the entries and stores them in Redis next to the
paper journal; paper mode only (testnet and mainnet history lives at the exchange).

Every stored document is untrusted: `clean_entry` rebuilds an entry from known fields only and gives
None for anything that is not shaped right, so a malformed document never reaches a page.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .safe import contains_lone_surrogate, finite_float
from .strategy_pnl import Acc, win_rate

SCHEMA = 1
MAX_RUNS = 2000  # runs kept in the ledger, all sessions together
MAX_IDLE_RUNS = 400  # of those, runs without a fill (they are dropped first)
MAX_PAGE = 200
DEFAULT_PAGE = 50
MAX_OFFSET = 5000
MAX_OPEN_AT_END = 5
MAX_COINS = 100  # coins offered by the filter
MAX_SIDS = 4
MAX_CURRENCIES = 6
DETAIL_ROWS = 300  # per list in a run's detail
RECORD_SLACK_S = 5.0  # a run's records are looked for from this long before it started

MAX_FIGURE = Decimal(10) ** 15  # no stored figure is accepted at or beyond this

# how a run ended (the web writes the words): `removed` = it left the node status (a user stop cannot be told from
# another removal), `stopped` = the status itself says stopped, `error`, `killed` (kill switch), `paused`
ENDED_BY = (
    "stopped",
    "removed",
    "replaced",
    "error",
    "killed",
    "paused",
    "node_restart",
    "paper_reset",
    "mode_switch",
)
SOURCES = ("live", "backfill")

# the order of the keys of an entry as the endpoint sends it
ENTRY_KEYS = (
    "id",
    "session",
    "strategy_id",
    "deployment_id",
    "name",
    "version",
    "instrument_id",
    "started_at",
    "ended_at",
    "duration_s",
    "ended_by",
    "replaced_by",
    "approx",
    "shared",
    "source",
    "idle",
    "open_positions",
    "unpriced_positions",
    "fills",
    "trades",
    "wins",
    "losses",
    "win_rate",
    "currencies",
    "open_at_end",
    "sids",
    "keys",
)


def run_id(session: str, key: str) -> str:
    """
    The stable id of a run: the same session and segment key always give the same id (so a stored
    session can be turned into entries again without doubling them).
    """
    return hashlib.blake2s(f"{session}|{key}".encode(), digest_size=8).hexdigest()


# --------------------------------------------------------------------------- validation


def _text(value: Any, limit: int) -> str | None:
    if (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and not contains_lone_surrogate(value)
        and "\x00" not in value
    ):
        return value
    return None


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, 10**9)


def _decimal_text(value: Any) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= 48:
        return None
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    # beyond 1e15 no figure of a paper account is real, and sums of it could not be rounded (Patch D53 review)
    return value if number.is_finite() and abs(number) < MAX_FIGURE else None


def _currencies(value: Any) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    if not isinstance(value, Mapping):
        return out
    for ccy, row in value.items():
        if len(out) >= MAX_CURRENCIES:
            break
        name = _text(ccy, 20)
        if name is None or not isinstance(row, Mapping):
            continue
        parts = {k: _decimal_text(row.get(k)) for k in ("realized", "unrealized", "total", "fees")}
        if all(v is not None for v in parts.values()):
            out[name] = {k: str(v) for k, v in parts.items()}
    return out


def _open_at_end(value: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in value if isinstance(value, list) else []:
        if len(out) >= MAX_OPEN_AT_END:
            break
        if not isinstance(item, Mapping):
            continue
        pnl = item.get("pnl")
        money = None
        if isinstance(pnl, Mapping):
            amount, ccy = _decimal_text(pnl.get("amount")), _text(pnl.get("currency"), 20)
            if amount is not None and ccy is not None:
                money = {"amount": amount, "currency": ccy}
        out.append(
            {
                "position_id": _text(item.get("position_id"), 160),
                "instrument_id": _text(item.get("instrument_id"), 64),
                "side": _text(item.get("side"), 8),
                "quantity": _text(item.get("quantity"), 48),
                "avg_px_open": _text(item.get("avg_px_open"), 48),
                "close_px": _text(item.get("close_px"), 48),
                "pnl": money,
                "source": _text(item.get("source"), 24) or "unknown",
            }
        )
    return out


def _texts(value: Any, limit: int, size: int) -> list[str]:
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        text = _text(item, size)
        if text is not None and text not in out and len(out) < limit:
            out.append(text)
    return out


def clean_entry(doc: Any) -> dict[str, Any] | None:
    """
    A ledger entry rebuilt from an untrusted document (a stored one): known fields only, each
    checked; None when the document is not a usable entry.
    """
    if not isinstance(doc, Mapping):
        return None
    rid, session = _text(doc.get("id"), 32), _text(doc.get("session"), 64)
    started, ended = finite_float(doc.get("started_at")), finite_float(doc.get("ended_at"))
    sids, keys = _texts(doc.get("sids"), MAX_SIDS, 64), _texts(doc.get("keys"), MAX_SIDS, 140)
    strategy_id = _text(doc.get("strategy_id"), 64) or (sids[0] if sids else None)
    if rid is None or session is None or started is None or ended is None or strategy_id is None:
        return None
    if isinstance(doc.get("started_at"), bool) or isinstance(doc.get("ended_at"), bool):
        return None
    ended = max(ended, started)
    version = doc.get("version")
    ended_by = doc.get("ended_by")
    source = doc.get("source")
    fills, trades = _count(doc.get("fills")), _count(doc.get("trades"))
    wins, losses = min(_count(doc.get("wins")), trades), _count(doc.get("losses"))
    losses = min(losses, trades - wins)
    open_end = _open_at_end(doc.get("open_at_end"))
    entry: dict[str, Any] = {
        "id": rid,
        "session": session,
        "strategy_id": strategy_id,
        "deployment_id": _text(doc.get("deployment_id"), 64),
        "name": _text(doc.get("name"), 80),
        "version": version
        if isinstance(version, int) and not isinstance(version, bool) and version >= 0
        else None,
        "instrument_id": _text(doc.get("instrument_id"), 64),
        "started_at": round(started, 3),
        "ended_at": round(ended, 3),
        "duration_s": round(ended - started, 3),
        "ended_by": ended_by if ended_by in ENDED_BY else "unknown",
        "replaced_by": _text(doc.get("replaced_by"), 64),
        "approx": doc.get("approx") is True,
        "shared": doc.get("shared") is True,
        "source": source if source in SOURCES else "live",
        "idle": fills == 0 and trades == 0 and not open_end,
        "open_positions": _count(doc.get("open_positions")),
        "unpriced_positions": _count(doc.get("unpriced_positions")),
        "fills": fills,
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate(wins, trades),
        "currencies": _currencies(doc.get("currencies")),
        "open_at_end": open_end,
        "sids": sids or [strategy_id],
        "keys": keys,
    }
    return {k: entry[k] for k in ENTRY_KEYS}


def build_entry(
    *,
    session: str,
    key: str,
    sids: list[str],
    keys: list[str],
    deployment_id: str | None,
    label: Mapping[str, Any] | None,
    started_at: float,
    ended_at: float,
    ended_by: str,
    acc: Acc,
    replaced_by: str | None = None,
    approx: bool = False,
    shared: bool = False,
    source: str = "live",
    open_at_end: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """
    The entry of one run from the figures of its segments (`acc`, the same accumulator the P&L table
    uses, so the runs of a session add up to the table). None when the result does not validate.
    """
    label = label or {}
    row = acc.row()
    doc = {
        "id": run_id(session, key),
        "session": session,
        "strategy_id": sids[0] if sids else key,
        "deployment_id": deployment_id,
        "name": label.get("name"),
        "version": label.get("version"),
        "instrument_id": label.get("instrument_id"),
        "started_at": started_at,
        "ended_at": ended_at,
        "ended_by": ended_by,
        "replaced_by": replaced_by,
        "approx": approx,
        "shared": shared,
        "source": source,
        "open_at_end": open_at_end or [],
        "sids": sids,
        "keys": keys,
        **{k: row[k] for k in _FIGURES},
    }
    return clean_entry(doc)


_FIGURES = (
    "open_positions",
    "unpriced_positions",
    "fills",
    "trades",
    "wins",
    "losses",
    "currencies",
)


def with_figures(
    entry: Mapping[str, Any], acc: Acc, shared: bool | None = None
) -> dict[str, Any] | None:
    """
    The entry with its figures replaced by those of `acc` (the final table of the session), and
    `shared` when it is known now (a strategy id another deployment used later).
    """
    row = acc.row()
    doc = {**entry, **{k: row[k] for k in _FIGURES}}
    if shared is not None:
        doc["shared"] = entry.get("shared") is True or shared
    return clean_entry(doc)


# --------------------------------------------------------------------------- the index


def _dec(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def _sum_money(into: dict[str, Decimal], ccy: str, amount: Any) -> None:
    into[ccy] = into.get(ccy, Decimal(0)) + _dec(amount)


def _plain(map_: Mapping[str, Decimal]) -> dict[str, str]:
    out: dict[str, str] = {}
    for ccy, v in sorted(map_.items()):
        try:
            out[ccy] = format(round(v, 6), "f")
        except ArithmeticError:
            continue  # a sum too large to round: that currency is left out, the page is not
    return out


def totals_of(entries: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """
    The totals of a list of entries: runs, fills, trades, wins, losses, win rate and the realized
    P&L, the settled remainder, their total and the fees per currency (currencies are never added).
    """
    runs = fills = trades = wins = losses = 0
    realized: dict[str, Decimal] = {}
    unrealized: dict[str, Decimal] = {}
    total: dict[str, Decimal] = {}
    fees: dict[str, Decimal] = {}
    for e in entries:
        runs += 1
        fills += e["fills"]
        trades += e["trades"]
        wins += e["wins"]
        losses += e["losses"]
        for ccy, row in e["currencies"].items():
            _sum_money(realized, ccy, row["realized"])
            _sum_money(unrealized, ccy, row["unrealized"])
            _sum_money(total, ccy, row["total"])
            _sum_money(fees, ccy, row["fees"])
    return {
        "runs": runs,
        "fills": fills,
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate(wins, trades),
        "realized": _plain(realized),
        "unrealized": _plain(unrealized),
        "total": _plain(total),
        "fees": _plain(fees),
    }


class Ledger:
    """
    The ended runs, newest first, bounded: at most `max_runs` entries, of which at most `max_idle`
    have no fill. A put that goes over a bound drops the oldest idle entries first, then the
    oldest entries; the ids dropped are returned so the store can delete them.
    """

    def __init__(self, max_runs: int = MAX_RUNS, max_idle: int = MAX_IDLE_RUNS) -> None:
        self.max_runs = max_runs
        self.max_idle = max_idle
        self.entries: dict[str, dict[str, Any]] = {}
        self._order: list[dict[str, Any]] | None = None
        self._idle = 0

    def __len__(self) -> int:
        return len(self.entries)

    def get(self, rid: str) -> dict[str, Any] | None:
        return self.entries.get(rid)

    def idle_count(self) -> int:
        return self._idle

    def _newest_first(self) -> list[dict[str, Any]]:
        if self._order is None:
            self._order = sorted(
                self.entries.values(),
                key=lambda e: (e["ended_at"], e["started_at"], e["id"]),
                reverse=True,
            )
        return self._order

    @staticmethod
    def _age(e: Mapping[str, Any]) -> tuple[float, float, str]:
        return (e["ended_at"], e["started_at"], e["id"])

    def _remove(self, rid: str) -> None:
        gone = self.entries.pop(rid, None)
        if gone is not None and gone["idle"]:
            self._idle -= 1
        self._order = None

    def put(self, entry: dict[str, Any]) -> list[str]:
        """
        Add (or replace) an entry; returns the ids dropped to stay inside the bounds. The usual put
        touches nothing else; past a bound the oldest victim is found by one scan (never a sort).
        """
        old = self.entries.get(entry["id"])
        if old is not None and old["idle"]:
            self._idle -= 1
        self.entries[entry["id"]] = entry
        if entry["idle"]:
            self._idle += 1
        self._order = None
        dropped: list[str] = []
        while self._idle > self.max_idle:
            victim = min((e for e in self.entries.values() if e["idle"]), key=self._age)
            dropped.append(victim["id"])
            self._remove(victim["id"])
        while len(self.entries) > self.max_runs:
            idle = [e for e in self.entries.values() if e["idle"]] if self._idle else []
            victim = min(idle or self.entries.values(), key=self._age)
            dropped.append(victim["id"])
            self._remove(victim["id"])
        return dropped

    def delete(self, rid: str) -> bool:
        present = rid in self.entries
        self._remove(rid)
        return present

    def of_session(self, session: str) -> list[dict[str, Any]]:
        return [e for e in self._newest_first() if e["session"] == session]

    def page(
        self,
        limit: int,
        offset: int,
        *,
        instrument_id: str | None = None,
        q: str | None = None,
        include_idle: bool = False,
        session: str | None = None,
    ) -> dict[str, Any]:
        """
        One page of the entries that pass the filters, newest first, with the totals of everything
        that passes (not only the page) and how many runs without a fill the switch would add.
        """
        needle = q.casefold() if q else None
        passing: list[dict[str, Any]] = []
        idle_hidden = 0
        for e in self._newest_first():
            if session is not None and e["session"] != session:
                continue
            if instrument_id is not None and e["instrument_id"] != instrument_id:
                continue
            if needle is not None:
                named = e["name"] or ""
                if e["version"] is not None:
                    named = f"{named} v{e['version']}".strip()
                hay = " ".join(
                    str(x).casefold()
                    for x in (named, e["strategy_id"], e["deployment_id"], e["instrument_id"])
                    if x
                )
                if needle not in hay:
                    continue
            if e["idle"] and not include_idle:
                idle_hidden += 1
                continue
            passing.append(e)
        return {
            "runs": passing[offset : offset + limit],
            "total": len(passing),
            "idle_hidden": idle_hidden,
            "totals": totals_of(passing),
            "coins": sorted(
                {e["instrument_id"] for e in self.entries.values() if e["instrument_id"]}
            )[:MAX_COINS],
        }


# --------------------------------------------------------------------------- stored sessions


def entries_from_meta(meta: Mapping[str, Any]) -> list[dict[str, Any]]:
    """
    The ledger entries of a finished session stored before this patch (or by an older dashboard), from
    its per-strategy summary: one run per row (a segment: a strategy id and the deployment that used
    it). Sessions recorded before Patch 4.4 have no per-strategy figures and give nothing. The times
    of a run are the session's (nothing recorded when a deployment was stopped), so these entries are
    marked approximate, and a run is listed under the strategy id when its deployment is unknown.
    """
    session = _text(meta.get("sid"), 64)
    started, ended = finite_float(meta.get("started_at")), finite_float(meta.get("ended_at"))
    block = meta.get("strategy_pnl")
    rows = block.get("strategies") if isinstance(block, Mapping) else None
    if session is None or started is None or not isinstance(rows, list):
        return []
    if ended is None:
        ended = finite_float(meta.get("last_seen"))
    ended = started if ended is None else max(started, ended)
    reason = meta.get("end_reason")
    ended_by = reason if reason in ENDED_BY else "unknown"
    per_sid: dict[str, int] = {}
    for row in rows:
        sid = row.get("strategy_id") if isinstance(row, Mapping) else None
        if isinstance(sid, str):
            per_sid[sid] = per_sid.get(sid, 0) + 1
    closed = meta.get("closed_by_restart")
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        sid, key = _text(row.get("strategy_id"), 64), _text(row.get("key"), 140)
        if sid is None or key is None:
            continue
        acc = Acc()
        acc.fills, acc.trades = _count(row.get("fills")), _count(row.get("trades"))
        acc.wins, acc.losses = _count(row.get("wins")), _count(row.get("losses"))
        acc.open_positions = _count(row.get("open_positions"))
        acc.unpriced = _count(row.get("unpriced_positions"))
        for ccy, fig in (
            row["currencies"].items() if isinstance(row.get("currencies"), Mapping) else ()
        ):
            if isinstance(fig, Mapping) and _text(ccy, 20):
                acc.realized[ccy] = _dec(fig.get("realized"))
                acc.unrealized[ccy] = _dec(fig.get("unrealized"))
                acc.fees[ccy] = _dec(fig.get("fees"))
        open_end = [
            c
            for c in (closed if isinstance(closed, list) else [])
            if isinstance(c, Mapping) and c.get("strategy_id") == sid
        ]
        dep = _text(row.get("deployment_id"), 64)
        entry = build_entry(
            session=session,
            key=key,
            sids=[sid],
            keys=[key],
            deployment_id=dep,
            label=row,
            started_at=started,
            ended_at=ended,
            ended_by=ended_by,
            acc=acc,
            approx=True,
            shared=per_sid.get(sid, 0) > 1,
            source="backfill",
            open_at_end=open_end,
        )
        if entry is not None:
            out.append(entry)
    return out


# --------------------------------------------------------------------------- one run's records


def select_records(
    entry: Mapping[str, Any], records: Iterable[Mapping[str, Any]]
) -> tuple[list[Mapping[str, Any]], int]:
    """
    The stored records of a run's session that belong to the run, and how many could not be
    attributed. A strategy id used by one deployment only is simple: all its records. A strategy id
    several deployments used in the session: a closed position names its deployment (`dep`, since
    D51); the rest of a live run is told apart by time; a run built from an older stored session
    (`approx`) cannot be told apart, so nothing is claimed for it (never a wrong deployment's).
    """
    sids = set(entry["sids"])
    lo, hi = entry["started_at"] - RECORD_SLACK_S, entry["ended_at"] + RECORD_SLACK_S
    chosen: list[Mapping[str, Any]] = []
    skipped = 0
    for rec in records:
        if not isinstance(rec, Mapping) or rec.get("k") not in {"order", "fill", "position"}:
            continue
        if rec.get("strategy_id") not in sids:
            continue
        if not entry["shared"]:
            chosen.append(rec)
            continue
        if rec.get("k") == "position" and rec.get("event") == "PositionClosed" and "dep" in rec:
            if rec["dep"] == entry["deployment_id"]:
                chosen.append(rec)
            continue
        ts = rec.get("ts")
        if entry["approx"] or not isinstance(ts, (int, float)):
            skipped += 1
        elif lo <= ts <= hi:
            chosen.append(rec)
    return chosen, skipped
