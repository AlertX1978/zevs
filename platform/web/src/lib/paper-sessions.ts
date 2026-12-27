// Earlier paper sessions (Patch D18): the read-only dashboard keeps a journal of every finished paper session
// (a paper node run starts from a fresh simulation, so the live Monitor only shows the current one). These are
// the GET-only endpoints behind the platform login (/monitor/api/paper-sessions) and the pure helpers the panel uses.

import { parseSessionEquity, parseSessionEquitySummary, type SessionEquity, type SessionEquitySummary } from "./equity.ts";
import { parseLabels, type LabelMap } from "./strategy-labels.ts";
import { parseSessionPnl, parseSessionPnlSeries, type SessionPnl, type SessionPnlSeries } from "./strategy-pnl.ts";
import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

export type Money = { amount: string; currency: string };
export type Balance = { currency?: string | null; total?: string | null; free?: string | null; locked?: string | null; ts?: number };

/** How a position that was still open at the end was closed. */
export interface RestartClose {
  position_id: string;
  instrument_id?: string | null;
  strategy_id?: string | null;
  side?: string | null;
  quantity?: string | null;
  avg_px_open?: string | null;
  close_px?: string | null;
  pnl?: Money | null;
  /** node_paper_state: the node's own stored paper account; estimate: the last mark the dashboard saw; unknown */
  source: "node_paper_state" | "estimate" | "unknown" | string;
  note?: string;
}

export interface PaperSession {
  sid: string;
  started_at: number;
  ended_at: number | null;
  end_reason: "node_restart" | "paper_reset" | "mode_switch" | string | null;
  /** ended while the dashboard was not running: the end time is the last time it saw the node */
  end_detected_late?: boolean;
  strategies: string[];
  /** Patch D20: the real name and version of each strategy id, recorded when the session was (absent for older sessions) */
  strategy_labels?: LabelMap;
  /** Patch D20: totals of the stored equity curve (absent for older sessions) */
  equity_summary?: SessionEquitySummary | null;
  /** Patch 4.4: realized / settled P&L, fees, trades and win rate per strategy (absent for sessions recorded before 4.4) */
  strategy_pnl?: SessionPnl | null;
  fills: number;
  trades: number;
  realized_pnl: Record<string, string>;
  fees: Record<string, string>;
  start_balance: Balance | null;
  end_balance: Balance | null;
  end_equity: { currency?: string | null; total: string } | null;
  closed_by_restart: RestartClose[];
  end_estimated?: boolean;
  truncated?: boolean;
  records?: number;
}

export interface SessionRecord {
  k: string;
  ts: number;
  eid?: string;
  event?: string;
  instrument_id?: string | null;
  side?: string | null;
  qty?: string | null;
  px?: string | null;
  status?: string | null;
  strategy_id?: string | null;
  order_id?: string | null;
  detail?: string | null;
  fee?: Money | null;
  position_id?: string | null;
  avg_px_open?: string | null;
  avg_px_close?: string | null;
  realized_pnl?: Money | null;
}

export interface PaperSessionDetail {
  session: PaperSession;
  fills: SessionRecord[];
  trades: SessionRecord[];
  events: SessionRecord[];
  events_total: number;
  /** Patch D20: the stored equity / drawdown curve (null: none was recorded) */
  equity: SessionEquity | null;
  /** Patch 4.4: the stored P&L curve of each strategy (null: none was recorded) */
  strategy_pnl_series: SessionPnlSeries | null;
}

export const REASON_LABEL: Record<string, string> = {
  node_restart: "Node restart",
  paper_reset: "Paper account reset",
  mode_switch: "Mode switch",
};

export function reasonLabel(reason: string | null | undefined): string {
  if (!reason) return "—";
  return REASON_LABEL[reason] ?? reason;
}

/** How a position that was open at the end got its closing price, in one honest phrase. */
export function closeSourceLabel(source: string): string {
  if (source === "node_paper_state") return "price from the node's paper state";
  if (source === "estimate") return "estimate from the last mark the dashboard saw";
  return "closing price unknown";
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" ? v : null);

function textMap(v: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (isObj(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string") out[k] = x;
  return out;
}

function parseMoney(v: unknown): Money | null {
  return isObj(v) && typeof v.amount === "string" && typeof v.currency === "string" ? { amount: v.amount, currency: v.currency } : null;
}

function parseBalance(v: unknown): Balance | null {
  return isObj(v) ? { currency: str(v.currency), total: str(v.total), free: str(v.free), locked: str(v.locked), ts: num(v.ts) ?? undefined } : null;
}

/** One session summary as the dashboard sends it; null when it is unusable (an unknown shape must not break the page). */
export function parseSession(v: unknown): PaperSession | null {
  if (!isObj(v) || typeof v.sid !== "string") return null;
  const started = num(v.started_at);
  if (started === null) return null;
  const equity = isObj(v.end_equity) && typeof v.end_equity.total === "string" ? { currency: str(v.end_equity.currency), total: v.end_equity.total } : null;
  return {
    sid: v.sid,
    started_at: started,
    ended_at: num(v.ended_at),
    end_reason: str(v.end_reason),
    end_detected_late: v.end_detected_late === true,
    strategies: Array.isArray(v.strategies) ? v.strategies.filter((s): s is string => typeof s === "string") : [],
    strategy_labels: parseLabels(v.strategy_labels, "journal"),
    equity_summary: parseSessionEquitySummary(v.equity_summary),
    strategy_pnl: parseSessionPnl(v.strategy_pnl),
    fills: num(v.fills) ?? 0,
    trades: num(v.trades) ?? 0,
    realized_pnl: textMap(v.realized_pnl),
    fees: textMap(v.fees),
    start_balance: parseBalance(v.start_balance),
    end_balance: parseBalance(v.end_balance),
    end_equity: equity,
    closed_by_restart: Array.isArray(v.closed_by_restart)
      ? v.closed_by_restart.filter(isObj).map((c) => ({
          position_id: str(c.position_id) ?? "",
          instrument_id: str(c.instrument_id),
          strategy_id: str(c.strategy_id),
          side: str(c.side),
          quantity: str(c.quantity),
          avg_px_open: str(c.avg_px_open),
          close_px: str(c.close_px),
          pnl: parseMoney(c.pnl),
          source: str(c.source) ?? "unknown",
          note: str(c.note) ?? undefined,
        }))
      : [],
    end_estimated: v.end_estimated === true,
    truncated: v.truncated === true,
    records: num(v.records) ?? undefined,
  };
}

export function parseSessions(body: unknown): PaperSession[] {
  const list = isObj(body) && Array.isArray(body.sessions) ? body.sessions : [];
  return list.map(parseSession).filter((s): s is PaperSession => s !== null);
}

function parseRecords(v: unknown): SessionRecord[] {
  return Array.isArray(v) ? v.filter((r): r is SessionRecord => isObj(r) && typeof r.ts === "number" && typeof r.k === "string") : [];
}

export function parseDetail(body: unknown): PaperSessionDetail | null {
  if (!isObj(body)) return null;
  const session = parseSession(body.session);
  if (!session) return null;
  const events = parseRecords(body.events);
  return { session, fills: parseRecords(body.fills), trades: parseRecords(body.trades), events, events_total: num(body.events_total) ?? events.length, equity: parseSessionEquity(body.equity), strategy_pnl_series: parseSessionPnlSeries(body.strategy_pnl_series) };
}

export function trimZeros(v: string | null | undefined): string {
  if (v === null || v === undefined || v === "") return "—";
  const m = /^(-?\d+)(\.\d*)?$/.exec(v);
  if (!m) return v;
  const frac = (m[2] ?? "").replace(/0+$/, "").replace(/\.$/, "");
  return m[1] + frac;
}

/** "+12.5 USDT" per currency, joined; "—" when there is nothing. */
export function moneyMapText(map: Record<string, string> | null | undefined, signed = true): string {
  const parts = Object.entries(map ?? {}).map(([ccy, amount]) => `${signed && Number(amount) > 0 ? "+" : ""}${trimZeros(amount)} ${ccy}`);
  return parts.length ? parts.join(", ") : "—";
}

/** Colour class of a PnL map: the sign of its first non-zero amount (currencies are never added together). */
export function pnlTone(map: Record<string, string> | null | undefined): "pos" | "neg" | "" {
  const first = Object.values(map ?? {}).map(Number).find((n) => Number.isFinite(n) && n !== 0);
  return first === undefined ? "" : first > 0 ? "pos" : "neg";
}

export function balanceText(b: Balance | null | undefined): string {
  return b && b.total ? `${trimZeros(b.total)} ${b.currency ?? ""}`.trim() : "—";
}

/** The finished sessions, newest first; "unavailable" for a dashboard that predates the journal (404). */
export async function fetchSessions(signal?: AbortSignal, node: NodeId = "demo"): Promise<PaperSession[] | "unavailable"> {
  const res = await fetch(`${monitorBase(node)}/api/paper-sessions`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  return parseSessions(await res.json());
}

export async function fetchSessionDetail(sid: string, signal?: AbortSignal, node: NodeId = "demo"): Promise<PaperSessionDetail> {
  const res = await fetch(`${monitorBase(node)}/api/paper-sessions/${encodeURIComponent(sid)}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  const detail = parseDetail(await res.json());
  if (!detail) throw new Error("unexpected answer from the monitor");
  return detail;
}
