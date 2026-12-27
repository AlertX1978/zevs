"use client";

// Client for the read-only dashboard backend (proxied at /monitor/): GET /monitor/api/state and the
// WebSocket /monitor/ws (one "snapshot" message, then batched "update" messages). Patch D62b: the mainnet node has its own
// backend at /monitor-mainnet/ (same paths); every fetcher and the socket take the node, the demo node is the default.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fromTuple, pushCandle, type Candle } from "./candles.ts";
import { parseSessionInfo, type PaperSessionInfo } from "./ledger.ts";
import { emptyEquity, fetchEquity, mergePoints, parsePoints, parseSummary, type EquityView } from "./equity.ts";
import { HISTORY_PAGE, applyPage, applyUpdate, emptyHistory, fetchHistoryPage, fromSnapshot, parseBlock, type HistoryView } from "./position-history.ts";
import { parseLabels, type LabelMap } from "./strategy-labels.ts";
import { emptyPnl, fetchPnlSeries, fetchPnlTable, mergeCurve, parseCurve, parseTable, type PnlView } from "./strategy-pnl.ts";
import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

export interface MonStatus {
  /** the active mode the node runs: demo | testnet | mainnet */
  environment: string;
  /** true in Demo mode: the account is the local paper (simulated) account */
  paper: boolean;
  mode: string;
  msgbus_streams: boolean;
  redis_connected: boolean;
  redis_error: string | null;
  streams: number;
  /** Patch D55: which streams the dashboard does not follow (read it with `parseStreamsNote`); absent on an older dashboard */
  streams_note?: unknown;
  /** Patch D72: one plain line when the Monitor's open positions differ from the node's account (read it with `parseMonitorNote`); absent when there is nothing to say */
  monitor_note?: unknown;
  node_age_s: number | null;
  heartbeat_age_s: number | null;
  node_stale: boolean;
  messages: number;
}

export interface MonInstrument {
  instrument_id: string;
  quote?: { bid: string; ask: string; bid_size?: string; ask_size?: string; ts: number } | null;
  mid?: string | null;
  spread?: string | null;
  spread_bps?: number | null;
  trade?: { price: string; size?: string; side?: string; ts: number } | null;
  mark?: { value: string; ts: number } | null;
  index?: { value: string; ts: number } | null;
  funding?: { rate: string; interval_min?: number; next_funding_ts?: number; ts: number } | null;
  age_s?: number | null;
  history?: [number, number][];
  points?: [number, number][];
}

export interface MonBalance {
  currency: string;
  total: string;
  locked: string;
  free: string;
}

export interface MonAccount {
  account_id: string;
  account_type?: string;
  source?: string;
  updated?: number;
  balances: MonBalance[];
  margins?: { currency: string; instrument_id?: string | null; initial: string; maintenance: string }[];
}

export interface MonPosition {
  position_id: string;
  instrument_id: string;
  side?: string;
  quantity: string;
  avg_px_open?: string;
  unrealized_pnl?: { amount: string; currency: string; source?: string } | null;
  strategy_id?: string;
}

export interface MonOrder {
  client_order_id: string;
  instrument_id?: string;
  side?: string;
  order_type?: string;
  quantity?: string;
  filled_qty?: string;
  price?: string | null;
  trigger_price?: string | null;
  avg_px?: string | null;
  status: string;
  reason?: string;
  updated: number;
  strategy_id?: string | null;
}

export interface MonEvent {
  ts: number;
  kind: string;
  event: string;
  instrument_id?: string;
  side?: string;
  quantity?: string;
  price?: string;
  status?: string;
  detail?: string;
  /** Patch D20: the Nautilus strategy id (absent on an older dashboard) */
  strategy_id?: string | null;
}

export interface MonSnapshot {
  type: "snapshot";
  status: MonStatus;
  instruments: Record<string, MonInstrument>;
  accounts: MonAccount[];
  positions: MonPosition[];
  orders: MonOrder[];
  events: MonEvent[];
  /** Patch D20: strategy id -> name/version (absent on an older dashboard), and the equity summary (no points) */
  strategies?: unknown;
  equity?: unknown;
  /** Patch 4.4: the per-strategy P&L table (summary figures, no curves; absent on an older dashboard) */
  strategy_pnl?: unknown;
  /** Patch D43: the closed positions of the session (the figures and the newest rows; absent on an older dashboard) */
  position_history?: unknown;
  /** Patch D53: the live paper session (when it started, how the one before ended); null outside paper mode, absent on an older dashboard */
  paper_session?: unknown;
}

export interface MonUpdate {
  type: "update";
  status: MonStatus;
  instruments: Record<string, MonInstrument>;
  accounts: MonAccount[];
  positions: MonPosition[];
  orders: MonOrder[];
  removed: { positions: string[]; orders: string[] };
  events: MonEvent[];
  /** candles that closed since the previous update: instrument -> interval -> [t, o, h, l, c, v][]; absent on an older dashboard */
  candles?: Record<string, Record<string, unknown[]>>;
  /** Patch D20: present only when the labels changed / when equity points were added (summary + `new_points`) */
  strategies?: unknown;
  equity?: unknown;
  /** Patch 4.4: the table (at most every 2 s, only when it changed) and/or `new_points` (strategy id -> new curve points) */
  strategy_pnl?: unknown;
  /** Patch D43: the rows closed (or changed) since the previous update, with the figures of the whole list */
  position_history?: unknown;
}

export async function fetchMonitorState(signal?: AbortSignal, node: NodeId = "demo"): Promise<MonSnapshot> {
  const res = await fetch(`${monitorBase(node)}/api/state`, { signal, cache: "no-store", credentials: "same-origin" });
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  return (await res.json()) as MonSnapshot;
}

export interface MonitorState {
  /** Patch D62b: the node this state was read from (state of another node is never handed out as this node's) */
  node: NodeId;
  wsOpen: boolean;
  /** Date.now() at which `status` last arrived (for age extrapolation) */
  statusAt: number;
  status: MonStatus | null;
  instruments: Map<string, MonInstrument>;
  /** per-instrument [epoch s, mid] points, oldest first */
  series: Map<string, [number, number][]>;
  accounts: Map<string, MonAccount>;
  positions: Map<string, MonPosition>;
  orders: Map<string, MonOrder>;
  events: MonEvent[];
  /** live candles received over the socket: instrument -> interval -> ascending list (bounded) */
  candles: Map<string, Map<string, Candle[]>>;
  /** Patch D20: strategy id -> real name and version, from the node status */
  strategies: LabelMap;
  /** Patch D20: the running equity and drawdown of the account (since the dashboard / paper session started) */
  equity: EquityView;
  /** Patch 4.4: per-strategy P&L (the table, and the curves of the strategies the page asked for) */
  pnl: PnlView;
  /** Patch 4.4: tell the monitor which strategy ids' P&L curves to load and follow (stable) */
  wantSeries: (ids: string[]) => void;
  /** Patch D43: the closed positions of the running session (newest first) and the way to page further back */
  history: HistoryView;
  moreHistory: () => void;
  /** Patch D53: the live paper session (null outside paper mode, or from a dashboard without strategy runs) */
  paperSession: PaperSessionInfo | null;
  /** bumped on every applied message */
  rev: number;
  /** bumped when instrument series were replaced (snapshot): charts reset */
  epoch: number;
}

const MAX_SERIES = 4000;
const MAX_EVENTS = 300;
const WATCHDOG_MS = 6000;
const NO_IDS: string[] = [];

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

function emptyState(node: NodeId = "demo"): MonitorState {
  return {
    node,
    wsOpen: false,
    statusAt: 0,
    status: null,
    instruments: new Map(),
    series: new Map(),
    accounts: new Map(),
    positions: new Map(),
    orders: new Map(),
    events: [],
    candles: new Map(),
    strategies: {},
    equity: emptyEquity(),
    pnl: emptyPnl(),
    wantSeries: () => {},
    history: emptyHistory(),
    moreHistory: () => {},
    paperSession: null,
    rev: 0,
    epoch: 0,
  };
}

/**
 * Live monitor state from the dashboard WebSocket (auto-reconnect, stall watchdog). `wantSeries(ids)` names the strategy ids
 * whose P&L curves the page draws (Patch 4.4): only those are loaded (from /monitor/api/strategies/pnl/series, at most 20)
 * and then followed through the updates. It is stable and cheap to call with the same ids again.
 */
export function useMonitor(node: NodeId = "demo"): MonitorState {
  const store = useRef<MonitorState>(emptyState(node));
  const [view, setView] = useState<MonitorState>(() => emptyState(node));
  const wanted = useRef<string[]>(NO_IDS);
  const loadSeriesRef = useRef<() => void>(() => {});
  const moreHistoryRef = useRef<() => void>(() => {});
  const moreHistory = useCallback(() => moreHistoryRef.current(), []);
  const wantSeries = useCallback((ids: string[]) => {
    if (ids.join("|") === wanted.current.join("|")) return;
    wanted.current = ids;
    loadSeriesRef.current();
  }, []);

  useEffect(() => {
    // a switch of node starts from nothing: the state of the other node is dropped before anything is asked
    if (store.current.node !== node) store.current = emptyState(node);
    // the mainnet backend may simply not run: ask for it less often (a slower back-off than the demo node's)
    const maxRetryMs = node === "mainnet" ? 30000 : 10000;
    let socket: WebSocket | null = null;
    let retryMs = 1000;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let watchdog: ReturnType<typeof setTimeout> | undefined;
    let closed = false;
    let raf = 0;
    let equityLoad = 0;
    let pnlLoad = 0;
    let historyLoad = 0;
    const pnlRequested = new Set<string>();

    const bump = () => {
      store.current.rev++;
      if (!raf) {
        raf = requestAnimationFrame(() => {
          raf = 0;
          setView({ ...store.current });
        });
      }
    };
    const arm = () => {
      clearTimeout(watchdog);
      watchdog = setTimeout(() => socket?.close(), WATCHDOG_MS);
    };

    // The equity series is too big for the snapshot: load it once per snapshot, then follow the updates.
    const loadEquity = () => {
      const load = ++equityLoad;
      fetchEquity(undefined, node)
        .then((r) => {
          if (closed || load !== equityLoad) return;
          const e = store.current.equity;
          if (r === "unavailable") {
            store.current.equity = { ...e, loaded: true, unavailable: true };
          } else {
            const mine = e.summary?.generation ?? 0;
            const theirs = r.summary?.generation ?? mine;
            if (theirs >= mine) {
              store.current.equity = { summary: r.summary ?? e.summary, points: theirs === mine ? mergePoints(r.series, e.points) : r.series, loaded: true, unavailable: false, clockOffsetS: r.serverTime === null ? e.clockOffsetS : r.serverTime - Date.now() / 1000 };
            } else {
              store.current.equity = { ...e, loaded: true };
            }
          }
          bump();
        })
        .catch(() => {
          if (closed || load !== equityLoad) return;
          store.current.equity = { ...store.current.equity, loaded: true };
          bump();
        });
    };

    // Patch 4.4: the curves of the wanted strategies that have one and were not asked for yet (a started-over generation
    // clears the set with the snapshot); points that arrive before the answer are merged with it.
    const loadSeries = () => {
      const p = store.current.pnl;
      if (p.unavailable) return;
      const have = p.table ? new Set(p.table.series) : null;
      const ids = wanted.current.filter((id) => !pnlRequested.has(id) && (have === null || have.has(id))).slice(0, 20);
      if (ids.length === 0) return;
      ids.forEach((id) => pnlRequested.add(id));
      const generation = p.table?.generation;
      fetchPnlSeries(ids, undefined, node)
        .then((r) => {
          if (closed) return;
          const cur = store.current.pnl;
          if (generation !== undefined && cur.table && cur.table.generation !== generation) return;
          if (r === "unavailable") {
            store.current.pnl = { ...cur, unavailable: true };
          } else {
            const series = { ...cur.series };
            for (const id of ids) series[id] = mergeCurve(r.series[id] ?? [], series[id] ?? []);
            store.current.pnl = { ...cur, series };
          }
          bump();
        })
        .catch(() => {
          ids.forEach((id) => pnlRequested.delete(id)); // asked for again with the next table
        });
    };
    loadSeriesRef.current = loadSeries;

    // An older snapshot without `strategy_pnl` (a dashboard from before 4.4 answers 404 here): ask once.
    const loadPnlTable = () => {
      const load = ++pnlLoad;
      fetchPnlTable(undefined, node)
        .then((r) => {
          if (closed || load !== pnlLoad) return;
          store.current.pnl = r === "unavailable" ? { ...store.current.pnl, unavailable: true, loaded: true } : { ...store.current.pnl, table: r, unavailable: false, loaded: true };
          bump();
          loadSeries();
        })
        .catch(() => {
          if (closed || load !== pnlLoad) return;
          store.current.pnl = { ...store.current.pnl, loaded: true };
          bump();
        });
    };

    // Patch D43: the position history. The snapshot carries the newest rows; older ones (and everything, for a snapshot
    // without the block or an update that was cut) come from the endpoint, a page at a time.
    const loadHistory = (more: boolean) => {
      const have = store.current.history;
      if (more && (have.loadingMore || have.rows.length >= have.total)) return;
      const load = ++historyLoad;
      if (more) {
        store.current.history = { ...have, loadingMore: true, error: null };
        bump();
      }
      fetchHistoryPage(HISTORY_PAGE, more ? have.rows.length : 0, undefined, node)
        .then((r) => {
          if (closed || load !== historyLoad) return;
          const cur = store.current.history;
          store.current.history = r === "unavailable" ? { ...cur, loaded: true, unavailable: true, loadingMore: false } : applyPage(cur, r, !more);
          bump();
        })
        .catch(() => {
          if (closed || load !== historyLoad) return;
          const cur = store.current.history;
          store.current.history = { ...cur, loaded: true, loadingMore: false, error: more ? "Could not load more closed positions." : cur.error };
          bump();
        });
    };
    moreHistoryRef.current = () => loadHistory(true);

    const onSnapshot = (m: MonSnapshot) => {
      const s = store.current;
      s.status = m.status;
      s.statusAt = Date.now();
      s.instruments = new Map();
      s.series = new Map();
      for (const v of Object.values(m.instruments)) {
        s.instruments.set(v.instrument_id, v);
        s.series.set(v.instrument_id, (v.history ?? []).slice(-MAX_SERIES));
      }
      s.accounts = new Map(m.accounts.map((a) => [a.account_id, a]));
      s.positions = new Map(m.positions.map((p) => [p.position_id, p]));
      s.orders = new Map(m.orders.map((o) => [o.client_order_id, o]));
      s.events = m.events.slice(-MAX_EVENTS);
      s.strategies = parseLabels(m.strategies);
      s.equity = { summary: parseSummary(m.equity), points: [], loaded: false, unavailable: false, clockOffsetS: s.equity.clockOffsetS };
      loadEquity();
      pnlRequested.clear();
      pnlLoad++;
      const table = parseTable(m.strategy_pnl);
      s.pnl = { table, series: {}, unavailable: false, loaded: table !== null };
      if (table) loadSeries();
      else loadPnlTable();
      historyLoad++;
      const history = parseBlock(m.position_history);
      s.history = history ? fromSnapshot(history) : emptyHistory();
      if (!history) loadHistory(false);
      s.paperSession = parseSessionInfo(m.paper_session);
      s.epoch++;
      bump();
    };

    const onUpdate = (m: MonUpdate) => {
      const s = store.current;
      s.status = m.status;
      s.statusAt = Date.now();
      for (const v of Object.values(m.instruments)) {
        const prev = s.instruments.get(v.instrument_id);
        s.instruments.set(v.instrument_id, { ...(prev ?? {}), ...v, history: undefined });
        let arr = s.series.get(v.instrument_id);
        if (!arr) {
          arr = [];
          s.series.set(v.instrument_id, arr);
        }
        for (const p of v.points ?? []) {
          const last = arr.length ? arr[arr.length - 1][0] : 0;
          if (p[0] < last) continue; // the server re-sends the last delivered bucket
          if (p[0] === last) arr[arr.length - 1] = p;
          else arr.push(p);
        }
        if (arr.length > MAX_SERIES) arr.splice(0, arr.length - MAX_SERIES);
      }
      for (const a of m.accounts) s.accounts.set(a.account_id, a);
      for (const p of m.positions) s.positions.set(p.position_id, p);
      for (const id of m.removed.positions) s.positions.delete(id);
      for (const o of m.orders) s.orders.set(o.client_order_id, o);
      for (const id of m.removed.orders) s.orders.delete(id);
      if (m.events.length) s.events = [...s.events, ...m.events].slice(-MAX_EVENTS);
      if (m.strategies !== undefined) s.strategies = parseLabels(m.strategies);
      const summary = parseSummary(m.equity);
      if (summary) {
        const fresh = parsePoints((m.equity as { new_points?: unknown }).new_points);
        const same = s.equity.summary?.generation === summary.generation;
        s.equity = { ...s.equity, summary, points: same ? mergePoints(s.equity.points, fresh) : fresh };
      }
      if (isObj(m.strategy_pnl)) {
        const table = parseTable(m.strategy_pnl);
        if (table) s.pnl = { ...s.pnl, table, loaded: true, unavailable: false };
        const fresh = m.strategy_pnl.new_points;
        if (isObj(fresh)) {
          const series = { ...s.pnl.series };
          let changed = false;
          for (const [id, pts] of Object.entries(fresh)) {
            if (!pnlRequested.has(id)) continue; // not drawn: the curve is loaded whole when it is wanted
            series[id] = mergeCurve(series[id] ?? [], parseCurve(pts));
            changed = true;
          }
          if (changed) s.pnl = { ...s.pnl, series };
        }
        if (table) loadSeries();
      }
      const history = parseBlock(m.position_history);
      if (history) {
        if (s.history.generation !== null && history.generation !== s.history.generation) {
          loadHistory(false); // the dashboard started over: a snapshot follows; ask for the rows meanwhile
        } else {
          s.history = applyUpdate(s.history, history);
          if (history.cut) loadHistory(false);
        }
      }
      for (const [instrumentId, byInterval] of Object.entries(m.candles ?? {})) {
        let series = s.candles.get(instrumentId);
        if (!series) {
          series = new Map();
          s.candles.set(instrumentId, series);
        }
        for (const [interval, rows] of Object.entries(byInterval ?? {})) {
          let list = series.get(interval);
          if (!list) {
            list = [];
            series.set(interval, list);
          }
          if (!Array.isArray(rows)) continue;
          for (const row of rows) {
            const c = fromTuple(row);
            if (c) pushCandle(list, c);
          }
        }
      }
      bump();
    };

    const connect = () => {
      if (closed) return;
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${scheme}://${location.host}${monitorBase(node)}/ws`);
      socket = ws;
      ws.onopen = () => {
        store.current.wsOpen = true;
        retryMs = 1000;
        arm();
        bump();
      };
      ws.onmessage = (ev) => {
        arm();
        let msg: MonSnapshot | MonUpdate;
        try {
          msg = JSON.parse(ev.data as string);
        } catch {
          return;
        }
        if (msg.type === "snapshot") onSnapshot(msg);
        else if (msg.type === "update") onUpdate(msg);
      };
      ws.onclose = () => {
        clearTimeout(watchdog);
        store.current.wsOpen = false;
        socket = null;
        bump();
        if (!closed) {
          retryTimer = setTimeout(connect, retryMs);
          retryMs = Math.min(retryMs * 2, maxRetryMs);
        }
      };
      ws.onerror = () => ws.close();
    };
    connect();
    return () => {
      closed = true;
      clearTimeout(retryTimer);
      clearTimeout(watchdog);
      if (raf) cancelAnimationFrame(raf);
      socket?.close();
    };
  }, [node]);

  // state read from another node is never returned (not even for one render after a switch)
  return useMemo(() => ({ ...(view.node === node ? view : emptyState(node)), wantSeries, moreHistory }), [view, node, wantSeries, moreHistory]);
}
