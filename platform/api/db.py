"""
SQLite persistence (named volume `platform_data`): strategies and versions, compiled code,
backtest jobs, data jobs, deployments and the audit log.

One connection guarded by a lock; every statement is parameterised.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    current_version INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS strategy_versions (
    strategy_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    graph_json TEXT NOT NULL,
    graph_sha256 TEXT,
    code TEXT,
    code_sha256 TEXT,
    compiler_version INTEGER,
    compile_ok INTEGER NOT NULL DEFAULT 0,
    issues_json TEXT NOT NULL DEFAULT '[]',
    info_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    note TEXT,
    PRIMARY KEY (strategy_id, version)
);
CREATE TABLE IF NOT EXISTS backtests (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    strategy_id TEXT,
    strategy_version INTEGER,
    name TEXT,
    code_sha256 TEXT NOT NULL,
    params_json TEXT NOT NULL,
    state TEXT NOT NULL,
    phase TEXT,
    progress REAL NOT NULL DEFAULT 0,
    error TEXT,
    summary_json TEXT,
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS data_jobs (
    id TEXT PRIMARY KEY,
    params_json TEXT NOT NULL,
    state TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0,
    message TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS deployments (
    id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    strategy_version INTEGER NOT NULL,
    strategy_name TEXT,
    code_sha256 TEXT NOT NULL,
    environment TEXT NOT NULL,
    instrument_id TEXT NOT NULL,
    risk_json TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    places_orders INTEGER NOT NULL DEFAULT 0,
    manifest_sha256 TEXT,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    stopped_at REAL,
    stop_reason TEXT
);
CREATE TABLE IF NOT EXISTS funding_rates (
    symbol TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    rate TEXT NOT NULL,
    PRIMARY KEY (symbol, ts_ms)
);
CREATE TABLE IF NOT EXISTS funding_coverage (
    symbol TEXT NOT NULL,
    from_ms INTEGER NOT NULL,
    to_ms INTEGER NOT NULL,
    PRIMARY KEY (symbol, from_ms)
);
CREATE TABLE IF NOT EXISTS settings_kv (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS instruments (
    instrument_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    product TEXT NOT NULL,
    status TEXT NOT NULL,
    base_coin TEXT NOT NULL DEFAULT '',
    quote_coin TEXT NOT NULL DEFAULT '',
    contract_type TEXT,
    tick_size TEXT,
    lot_step TEXT,
    min_qty TEXT,
    max_qty TEXT,
    max_mkt_qty TEXT,
    min_notional REAL,
    max_leverage REAL,
    launch_ms INTEGER,
    last_price REAL,
    turnover_24h REAL NOT NULL DEFAULT 0,
    delisted INTEGER NOT NULL DEFAULT 0,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    synced_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_instruments_filter ON instruments (product, delisted, quote_coin);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_layouts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    spec_json TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_tab_layouts (
    scope TEXT PRIMARY KEY,
    spec_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""

MAX_VERSIONS_PER_STRATEGY = 200

log = logging.getLogger("platform")


def new_id() -> str:
    """
    A fresh random identifier (UUID4, dashed).
    """
    return str(uuid.uuid4())


class Database:
    """
    Thin synchronous wrapper around one SQLite connection.
    """

    def __init__(self, path: Path | str) -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            try:  # migration: flatten-only deployments
                self._conn.execute(
                    "ALTER TABLE deployments ADD COLUMN flatten_only INTEGER NOT NULL DEFAULT 0",
                )
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch 1.2 review): contract type of a registry created before it
                self._conn.execute("ALTER TABLE instruments ADD COLUMN contract_type TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch D80): Bybit's largest market order (NULL = not known yet; the next sync fills it)
                self._conn.execute("ALTER TABLE instruments ADD COLUMN max_mkt_qty TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration: listing time of a registry created before it (the next sync fills it)
                self._conn.execute("ALTER TABLE instruments ADD COLUMN launch_ms INTEGER")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch D4): leverage that scales percent-of-equity sizing
                self._conn.execute(
                    "ALTER TABLE deployments ADD COLUMN sizing_leverage REAL NOT NULL DEFAULT 1",
                )
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch D7): the id that keys the strategy's persisted state
                self._conn.execute("ALTER TABLE deployments ADD COLUMN state_id TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch 2.1): the input parameter values of a deployment (JSON)
                self._conn.execute("ALTER TABLE deployments ADD COLUMN inputs_json TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch 3.1): the coins of a multi-instrument deployment (JSON list)
                self._conn.execute("ALTER TABLE deployments ADD COLUMN instruments_json TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch 3.2): the user's label of a deployment (text)
                self._conn.execute("ALTER TABLE deployments ADD COLUMN label TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch D65): the key `<deployment>|<coin>` of a comparison backtest (NULL = an ordinary run)
                self._conn.execute("ALTER TABLE backtests ADD COLUMN comparison_key TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            try:  # migration (Patch D62a): the node a deployment runs on; every older row ran on the demo node
                self._conn.execute(
                    "ALTER TABLE deployments ADD COLUMN node TEXT NOT NULL DEFAULT 'demo'"
                )
            except sqlite3.OperationalError:
                pass  # column already exists
            # migration (Patch D41a): when a strategy was soft-deleted (NULL = not deleted). A
            # metadata-only change in SQLite (no table rewrite, no scan, no long lock).
            try:
                self._conn.execute("ALTER TABLE strategies ADD COLUMN deleted_at REAL")
            except sqlite3.OperationalError:
                pass  # column already exists
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_strategy_versions_code "
                "ON strategy_versions (code_sha256)"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, params).rowcount

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """
        Several statements as one unit (the lock is held, so no other thread interleaves).
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                # also after a failed COMMIT (full disk): nothing may stay open. SQLite may have rolled back itself
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---- strategies ------------------------------------------------------------------------
    def create_strategy(self, name: str) -> str:
        sid, now = new_id(), time.time()
        self.execute(
            "INSERT INTO strategies (id, name, created_at, updated_at) VALUES (?,?,?,?)",
            (sid, name, now, now),
        )
        return sid

    def get_strategy(self, sid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM strategies WHERE id=? AND deleted=0", (sid,))

    def list_strategies(self) -> list[dict[str, Any]]:
        return self.all(
            "SELECT s.*, v.compile_ok, v.code_sha256, v.graph_sha256, v.info_json "
            "FROM strategies s LEFT JOIN strategy_versions v "
            "ON v.strategy_id=s.id AND v.version=s.current_version "
            "WHERE s.deleted=0 ORDER BY s.updated_at DESC"
        )

    def rename_strategy(self, sid: str, name: str) -> None:
        self.execute(
            "UPDATE strategies SET name=?, updated_at=? WHERE id=?", (name, time.time(), sid)
        )

    def delete_strategy(self, sid: str) -> bool:
        return (
            self.execute(
                "UPDATE strategies SET deleted=1, deleted_at=? WHERE id=? AND deleted=0",
                (time.time(), sid),
            )
            > 0
        )

    def add_version(
        self,
        sid: str,
        graph: dict[str, Any],
        compiled: dict[str, Any],
        note: str | None = None,
    ) -> int:
        """
        Append a graph version (with its compile result) and make it current.
        """
        with self._lock:
            row = self.one(
                "SELECT COALESCE(MAX(version),0) AS v FROM strategy_versions WHERE strategy_id=?",
                (sid,),
            )
            version = (row["v"] if row else 0) + 1
            now = time.time()
            self.execute(
                "INSERT INTO strategy_versions (strategy_id, version, graph_json, graph_sha256, "
                "code, code_sha256, compiler_version, compile_ok, issues_json, info_json, "
                "created_at, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    version,
                    json.dumps(graph, separators=(",", ":")),
                    compiled.get("graph_sha256"),
                    compiled.get("code"),
                    compiled.get("code_sha256"),
                    compiled.get("compiler_version"),
                    1 if compiled.get("ok") else 0,
                    json.dumps(
                        {
                            "errors": compiled.get("errors", []),
                            "warnings": compiled.get("warnings", []),
                        },
                    ),
                    json.dumps(compiled.get("info", {})),
                    now,
                    note,
                ),
            )
            self.execute(
                "UPDATE strategies SET current_version=?, updated_at=? WHERE id=?",
                (version, now, sid),
            )
            # keep the history bounded, but never drop a version that was ever deployed:
            # "Stop & flatten" and "Resume" re-publish the deployed version
            self.execute(
                "DELETE FROM strategy_versions WHERE strategy_id=? AND version <= ? "
                "AND version NOT IN (SELECT strategy_version FROM deployments WHERE strategy_id=?)",
                (sid, version - MAX_VERSIONS_PER_STRATEGY, sid),
            )
        return version

    def get_version(self, sid: str, version: int) -> dict[str, Any] | None:
        return self.one(
            "SELECT * FROM strategy_versions WHERE strategy_id=? AND version=?",
            (sid, version),
        )

    def list_versions(self, sid: str) -> list[dict[str, Any]]:
        return self.all(
            "SELECT strategy_id, version, graph_sha256, code_sha256, compile_ok, created_at, note "
            "FROM strategy_versions WHERE strategy_id=? ORDER BY version DESC",
            (sid,),
        )

    # ---- non-secret settings (key/value) -------------------------------------------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        """
        A JSON value stored with `kv_set`, or `default`.
        """
        row = self.one("SELECT value_json FROM settings_kv WHERE key=?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except ValueError:
            return default

    def kv_set(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings_kv (key, value_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
            "updated_at=excluded.updated_at",
            (key, json.dumps(value), time.time()),
        )

    def kv_delete(self, key: str) -> None:
        self.execute("DELETE FROM settings_kv WHERE key=?", (key,))

    # ---- instrument registry (Patch 1.2) ----------------------------------------------------
    def instruments_apply(
        self, product: str, rows: list[dict[str, Any]], now: float
    ) -> dict[str, int]:
        """
        Merge a COMPLETE listing of one product into the registry, atomically: rows are inserted or
        updated, a listed instrument that was marked delisted is revived, and an instrument of the
        product that is missing from `rows` is marked delisted (never deleted). `turnover_24h` /
        `last_price` of None keep the stored value. Returns the counts.
        """
        counts = {"added": 0, "updated": 0, "unchanged": 0, "delisted": 0, "revived": 0}
        compared = (
            "symbol",
            "status",
            "base_coin",
            "quote_coin",
            "contract_type",
            "tick_size",
            "lot_step",
            "min_qty",
            "max_qty",
            "max_mkt_qty",
            "min_notional",
            "max_leverage",
            "launch_ms",
        )
        with self._lock:
            known = {
                r["instrument_id"]: r
                for r in self.all("SELECT * FROM instruments WHERE product=?", (product,))
            }
            self._conn.execute("BEGIN")
            try:
                for row in rows:
                    old = known.get(row["instrument_id"])
                    if old is None:
                        counts["added"] += 1
                    elif old["delisted"]:
                        counts["revived"] += 1
                    elif any(old[k] != row.get(k) for k in compared):
                        counts["updated"] += 1
                    else:
                        counts["unchanged"] += 1
                    self._conn.execute(
                        "INSERT INTO instruments (instrument_id, symbol, product, status, "
                        "base_coin, quote_coin, contract_type, tick_size, lot_step, min_qty, max_qty, "
                        "max_mkt_qty, min_notional, max_leverage, launch_ms, last_price, turnover_24h, "
                        "delisted, first_seen, last_seen, synced_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,COALESCE(?,0),0,?,?,?) "
                        "ON CONFLICT(instrument_id) DO UPDATE SET symbol=excluded.symbol, "
                        "status=excluded.status, base_coin=excluded.base_coin, "
                        "quote_coin=excluded.quote_coin, contract_type=excluded.contract_type, "
                        "tick_size=excluded.tick_size, "
                        "lot_step=excluded.lot_step, min_qty=excluded.min_qty, "
                        "max_qty=excluded.max_qty, max_mkt_qty=excluded.max_mkt_qty, "
                        "min_notional=excluded.min_notional, "
                        "max_leverage=excluded.max_leverage, launch_ms=excluded.launch_ms, "
                        "last_price=COALESCE(?, instruments.last_price), "
                        "turnover_24h=COALESCE(?, instruments.turnover_24h), delisted=0, "
                        "last_seen=excluded.last_seen, synced_at=excluded.synced_at",
                        (
                            row["instrument_id"],
                            row["symbol"],
                            product,
                            row["status"],
                            row.get("base_coin", ""),
                            row.get("quote_coin", ""),
                            row.get("contract_type"),
                            row.get("tick_size"),
                            row.get("lot_step"),
                            row.get("min_qty"),
                            row.get("max_qty"),
                            row.get("max_mkt_qty"),
                            row.get("min_notional"),
                            row.get("max_leverage"),
                            row.get("launch_ms"),
                            row.get("last_price"),
                            row.get("turnover_24h"),
                            now,
                            now,
                            now,
                            row.get("last_price"),
                            row.get("turnover_24h"),
                        ),
                    )
                listed = {r["instrument_id"] for r in rows}
                gone = [i for i, r in known.items() if i not in listed and not r["delisted"]]
                for instrument_id in gone:
                    self._conn.execute(
                        "UPDATE instruments SET delisted=1, status='Delisted', synced_at=? "
                        "WHERE instrument_id=?",
                        (now, instrument_id),
                    )
                counts["delisted"] = len(gone)
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        return counts

    def instruments_list(
        self,
        *,
        product: str | None = None,
        quote: str | None = None,
        status: str | None = None,
        min_turnover: float = 0.0,
        query: str = "",
        only: list[str] | None = None,
        sort: str = "turnover",
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """
        Registry rows matching the filters and the number of all matches. `status` is a Bybit
        status ("Trading", "PreLaunch", ...) or "Delisted" (marked by the sync); None = any.
        `only` restricts to those instrument ids (favourites).
        """
        where: list[str] = []
        params: list[Any] = []
        if product:
            where.append("product=?")
            params.append(product)
        if quote:
            where.append("quote_coin=?")
            params.append(quote)
        if status:
            if status.lower() == "delisted":
                where.append("delisted=1")
            else:
                where.append("delisted=0 AND LOWER(status)=?")
                params.append(status.lower())
        if min_turnover > 0:
            where.append("turnover_24h>=?")
            params.append(min_turnover)
        if query:
            where.append("(instr(UPPER(symbol), ?)>0 OR instr(UPPER(base_coin), ?)>0)")
            params += [query.upper(), query.upper()]
        if only is not None:
            if not only:
                return [], 0
            where.append("instrument_id IN (%s)" % ",".join("?" * len(only)))
            params += only
        clause = " AND ".join(where) or "1=1"
        order = "symbol ASC" if sort == "symbol" else "turnover_24h DESC, symbol ASC"
        total = self.one(f"SELECT COUNT(*) AS n FROM instruments WHERE {clause}", tuple(params))
        rows = self.all(
            f"SELECT * FROM instruments WHERE {clause} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return rows, int(total["n"]) if total else 0

    def instrument_get(self, instrument_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM instruments WHERE instrument_id=?", (instrument_id,))

    def instruments_summary(self) -> dict[str, int]:
        row = self.one(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN delisted=0 AND status='Trading' THEN 1 ELSE 0 END),0) "
            "AS trading, COALESCE(SUM(delisted),0) AS delisted FROM instruments"
        )
        return {k: int(v) for k, v in (row or {}).items()}

    # ---- audit -----------------------------------------------------------------------------
    def audit(self, actor: str, action: str, detail: dict[str, Any]) -> int:
        with self._lock:
            self.execute(
                "INSERT INTO audit_log (ts, actor, action, detail_json) VALUES (?,?,?,?)",
                (time.time(), actor, action, json.dumps(detail, default=str)),
            )
            row = self.one("SELECT last_insert_rowid() AS id")
        return int(row["id"]) if row else 0

    def audit_if_possible(self, actor: str, action: str, detail: dict[str, Any]) -> None:
        """
        For signing in and out and for Stop, Flatten and Kill only: a full disk never stops them because of
        this line. Everything else uses `audit`.
        """
        try:
            self.audit(actor, action, detail)
        except (sqlite3.Error, OSError) as exc:
            log.error("the audit line %s could not be saved: %s", action, exc)

    def list_audit(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        for row in rows:
            row["detail"] = json.loads(row.pop("detail_json"))
        return rows
