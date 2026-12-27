// Patch D53: strategy runs and the Strategy ledger. A strategy run is one deployment's time on the node inside one paper
// session: from the moment the dashboard first sees it listed until you stop it, another deployment takes over its strategy
// id, or the session ends. The dashboard keeps the ended runs (a compact summary of each, in Redis beside the paper
// journal) and serves them through the paper-session endpoints: `GET /monitor/api/paper-sessions?ledger=runs` (a page of
// runs, newest first, with the totals of everything that passes the filters) and `GET /monitor/api/paper-sessions/<session>?run=<id>`
// (one run: its closed positions, fills, events and P&L curve). Paper mode only: testnet and mainnet history is at the exchange.
// This file is the model: parsing what the dashboard sends (every field checked, an unknown shape gives fewer rows, never
// an error), the words for how a run ended, the new-session line, and the two fetchers.

import { fmtClock } from "./format.ts";
import { parseRows as parseHistoryRows, type HistoryRow, type Money } from "./position-history.ts";
import { parseCurve, parseTotals, type PnlPoint, type PnlTotals } from "./strategy-pnl.ts";
import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

export type EndedBy = "stopped" | "removed" | "replaced" | "error" | "killed" | "paused" | "node_restart" | "paper_reset" | "mode_switch" | "unknown";

export interface OpenAtEnd {
  position_id: string | null;
  instrument_id: string | null;
  side: string | null;
  quantity: string | null;
  avg_px_open: string | null;
  close_px: string | null;
  pnl: Money | null;
  source: string;
}

/** One ended run; the counters and per-currency figures are those of a row of the P&L table. */
export interface LedgerRun extends PnlTotals {
  id: string;
  session: string;
  strategy_id: string;
  deployment_id: string | null;
  name: string | null;
  version: number | null;
  instrument_id: string | null;
  started_at: number;
  ended_at: number;
  duration_s: number;
  ended_by: EndedBy;
  /** the name (and version) of the deployment that took over the strategy id */
  replaced_by: string | null;
  /** the start or the end is not exact (an older session, or a run the dashboard met half way) */
  approx: boolean;
  /** another deployment used the same strategy id in that session */
  shared: boolean;
  source: "live" | "backfill";
  /** no fill at all */
  idle: boolean;
  open_at_end: OpenAtEnd[];
}

export interface LedgerTotals {
  runs: number;
  fills: number;
  trades: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  realized: Record<string, string>;
  total: Record<string, string>;
  fees: Record<string, string>;
}

/** How the live paper session began (from the dashboard's snapshot). */
export interface PaperSessionInfo {
  sid: string;
  started_at: number;
  previous: { ended_at: number; reason: string | null } | null;
  has_earlier: boolean;
}

export interface LedgerPage {
  runs: LedgerRun[];
  /** runs that pass the filters (the page is a part of them) */
  total: number;
  /** runs without a fill the filters let through but the switch hides */
  idleHidden: number;
  totals: LedgerTotals;
  coins: string[];
  stored: number;
  capacity: number;
  ready: boolean;
  paper: boolean;
  session: PaperSessionInfo | null;
}

export interface LedgerCurve {
  key: string;
  currency: string | null;
  points: PnlPoint[];
}

export interface LedgerDetail {
  run: LedgerRun;
  /** false: nothing of the session is stored any more (or the run had nothing to store); `reason` says which */
  available: boolean;
  reason: "idle" | "removed" | "unattributed" | null;
  positions: HistoryRow[];
  positionsTotal: number;
  fills: Record<string, unknown>[];
  fillsTotal: number;
  events: Record<string, unknown>[];
  eventsTotal: number;
  curve: LedgerCurve | null;
  truncated: boolean;
  skipped: number;
}

export const LEDGER_PAGE = 50;
/** a session counts as new for this long (the "a new paper session started" line stays above the live blocks) */
export const NEW_SESSION_S = 30 * 60;

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const strOrNull = (v: unknown): string | null => (typeof v === "string" && v ? v : null);
const count = (v: unknown): number => (finite(v) && v >= 0 ? Math.floor(v) : 0);
const ENDED: readonly string[] = ["stopped", "removed", "replaced", "error", "killed", "paused", "node_restart", "paper_reset", "mode_switch"];

function textMap(v: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (isObj(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string") out[k] = x;
  return out;
}

function parseMoney(v: unknown): Money | null {
  return isObj(v) && typeof v.amount === "string" && typeof v.currency === "string" ? { amount: v.amount, currency: v.currency } : null;
}

export function parseOpen(v: unknown): OpenAtEnd[] {
  if (!Array.isArray(v)) return [];
  return v.filter(isObj).map((o) => ({
    position_id: strOrNull(o.position_id),
    instrument_id: strOrNull(o.instrument_id),
    side: strOrNull(o.side),
    quantity: strOrNull(o.quantity),
    avg_px_open: strOrNull(o.avg_px_open),
    close_px: strOrNull(o.close_px),
    pnl: parseMoney(o.pnl),
    source: strOrNull(o.source) ?? "unknown",
  }));
}

/** One run as the dashboard sends it; null when it is not usable. */
export function parseRun(v: unknown): LedgerRun | null {
  if (!isObj(v) || typeof v.id !== "string" || !v.id || typeof v.session !== "string" || !v.session) return null;
  if (typeof v.strategy_id !== "string" || !v.strategy_id || !finite(v.started_at) || !finite(v.ended_at)) return null;
  const ended = Math.max(v.ended_at, v.started_at);
  const fills = count(v.fills);
  const trades = count(v.trades);
  return {
    id: v.id,
    session: v.session,
    strategy_id: v.strategy_id,
    deployment_id: strOrNull(v.deployment_id),
    name: strOrNull(v.name),
    version: finite(v.version) ? v.version : null,
    instrument_id: strOrNull(v.instrument_id),
    started_at: v.started_at,
    ended_at: ended,
    duration_s: ended - v.started_at,
    ended_by: (ENDED.includes(v.ended_by as string) ? v.ended_by : "unknown") as EndedBy,
    replaced_by: strOrNull(v.replaced_by),
    approx: v.approx === true,
    shared: v.shared === true,
    source: v.source === "backfill" ? "backfill" : "live",
    idle: typeof v.idle === "boolean" ? v.idle : fills === 0 && trades === 0,
    open_at_end: parseOpen(v.open_at_end),
    ...parseTotals(v),
  };
}

function parseLedgerTotals(v: unknown): LedgerTotals {
  const o = isObj(v) ? v : {};
  const trades = count(o.trades);
  const wins = count(o.wins);
  return {
    runs: count(o.runs),
    fills: count(o.fills),
    trades,
    wins,
    losses: count(o.losses),
    win_rate: finite(o.win_rate) ? o.win_rate : trades > 0 ? wins / trades : null,
    realized: textMap(o.realized),
    total: textMap(o.total),
    fees: textMap(o.fees),
  };
}

/** The live session's description (snapshot `paper_session`, or the ledger page's); null when there is none. */
export function parseSessionInfo(v: unknown): PaperSessionInfo | null {
  if (!isObj(v) || typeof v.sid !== "string" || !finite(v.started_at)) return null;
  const prev = isObj(v.previous) && finite(v.previous.ended_at) ? { ended_at: v.previous.ended_at, reason: strOrNull(v.previous.reason) } : null;
  return { sid: v.sid, started_at: v.started_at, previous: prev, has_earlier: v.has_earlier === true };
}

/**
 * A ledger page; null when the answer is not one (an older dashboard answers the plain list of sessions, which has no
 * `ledger` marker, so the block says the dashboard does not provide the ledger yet).
 */
export function parsePage(body: unknown): LedgerPage | null {
  if (!isObj(body) || body.ledger !== "runs" || !Array.isArray(body.runs)) return null;
  const runs = body.runs.map(parseRun).filter((r): r is LedgerRun => r !== null);
  return {
    runs,
    total: finite(body.total) ? Math.max(0, Math.floor(body.total)) : runs.length,
    idleHidden: count(body.idle_hidden),
    totals: parseLedgerTotals(body.totals),
    coins: Array.isArray(body.coins) ? body.coins.filter((c): c is string => typeof c === "string") : [],
    stored: count(body.stored),
    capacity: count(body.capacity),
    ready: body.ready !== false,
    paper: body.paper === true,
    session: parseSessionInfo(body.paper_session),
  };
}

function records(v: unknown): Record<string, unknown>[] {
  return Array.isArray(v) ? v.filter((r): r is Record<string, unknown> => isObj(r) && finite(r.ts) && typeof r.k === "string") : [];
}

/** One run's detail; null when the answer is not one (an older dashboard answers the plain session). */
export function parseDetail(body: unknown): LedgerDetail | null {
  if (!isObj(body) || body.ledger !== "run") return null;
  const run = parseRun(body.run);
  if (!run) return null;
  const curve = isObj(body.curve) && Array.isArray(body.curve.points) ? { key: strOrNull(body.curve.key) ?? run.id, currency: strOrNull(body.curve.currency), points: parseCurve(body.curve.points) } : null;
  const positions = parseHistoryRows(body.positions);
  const fills = records(body.fills);
  const events = records(body.events);
  return {
    run,
    available: body.available !== false,
    reason: body.reason === "idle" || body.reason === "removed" || body.reason === "unattributed" ? body.reason : null,
    positions,
    positionsTotal: finite(body.positions_total) ? count(body.positions_total) : positions.length,
    fills,
    fillsTotal: finite(body.fills_total) ? count(body.fills_total) : fills.length,
    events,
    eventsTotal: finite(body.events_total) ? count(body.events_total) : events.length,
    curve: curve && curve.points.length >= 2 ? curve : null,
    truncated: body.truncated === true,
    skipped: count(body.skipped),
  };
}

// ------------------------------------------------------------------------------------------------ words

/** How a run ended, in plain words (what the Ended column says). */
export function endedText(run: Pick<LedgerRun, "ended_by" | "replaced_by">): string {
  switch (run.ended_by) {
    case "stopped":
      return "You stopped it";
    case "removed":
      return "It was removed from Deployment";
    case "error":
      return "It ended with an error";
    case "killed":
      return "It was ended by the kill switch";
    case "paused":
      return "It is paused until the node restarts";
    case "replaced":
      return run.replaced_by ? `Replaced by ${run.replaced_by}` : "Replaced by another deployment";
    case "node_restart":
      return "Session ended: node restarted";
    case "paper_reset":
      return "Session ended: paper account reset";
    case "mode_switch":
      return "Session ended: mode switched";
    default:
      return "Ended";
  }
}

/** A longer line for the details of a run. */
export function endedDetail(run: LedgerRun): string {
  const base = endedText(run);
  if (run.ended_by === "stopped") return `${base} (removed from Deployment).`;
  if (run.ended_by === "removed") return `${base}: it left the list of running deployments. The Monitor cannot tell a stop by you from another removal.`;
  if (run.ended_by === "error" || run.ended_by === "killed" || run.ended_by === "paused") return `${base}. The node status said so when the deployment left the list of running ones.`;
  if (run.ended_by === "replaced") return `${base}, which uses the same strategy id on that coin.`;
  if (run.open_at_end.length > 0) return `${base}. ${run.open_at_end.length === 1 ? "A position was" : `${run.open_at_end.length} positions were`} still open and closed by the restart at the last mark price.`;
  return `${base}.`;
}

/** The name of a run: "SOL Momentum v7", else the strategy id. */
export function runName(run: Pick<LedgerRun, "name" | "version" | "strategy_id">): string {
  if (!run.name) return run.strategy_id;
  return run.version === null ? run.name : `${run.name} v${run.version}`;
}

/** Why a run's start or end may be a little off. */
export const APPROX_NOTE = "Approximate: the dashboard did not record exactly when this run started or stopped (it comes from an older session, or the dashboard met it half way). The figures are exact.";

/** What the detail says when there is nothing of the session to show. */
export function unavailableText(reason: LedgerDetail["reason"]): string {
  if (reason === "idle") return "This run did not trade, so nothing was recorded for it.";
  if (reason === "unattributed") return "The stored records of this session do not say which deployment made each trade of this strategy id, so none are listed for this run. The figures in the row are exact.";
  return "The details of this session are no longer stored (the dashboard keeps the details of the 30 newest sessions). The summary in the row stays.";
}

/** "HH:MM", local, as the new-session line says it. */
export function clockText(ts: number): string {
  return fmtClock(ts);
}

const REASON_WORDS: Record<string, string> = {
  node_restart: " because the node was restarted",
  paper_reset: " because the paper account was reset",
  mode_switch: " because the mode was switched",
};

/**
 * The one line the live blocks show while a paper session is new or the block is empty: when the session began, why, and
 * where the earlier history is (`below`: the block lists the earlier sessions itself, Patch D57). null when there is nothing
 * to say (no session, nothing earlier, or the session is old and the block has rows).
 */
export function newSessionLine(session: PaperSessionInfo | null, nowS: number, blockEmpty: boolean, below?: string): string | null {
  if (!session) return null;
  if (!session.previous && !session.has_earlier) return null;
  if (!blockEmpty && nowS - session.started_at > NEW_SESSION_S) return null;
  const why = session.previous?.reason ? (REASON_WORDS[session.previous.reason] ?? "") : "";
  // Patch D57: a block that lists the earlier sessions itself (the switch is on) says so, instead of sending the reader away
  if (below) return `A new paper session started at ${clockText(session.started_at)}${why}. ${below} More history is in Strategy ledger and Previous paper sessions.`;
  return `A new paper session started at ${clockText(session.started_at)}${why}. Earlier history is in Strategy ledger and Previous paper sessions.`;
}

/** The stats line of the ledger footer. */
export function footerLine(t: LedgerTotals, moneyText: (m: Record<string, string>, signed: boolean) => string): string {
  const rate = t.win_rate === null ? "—" : `${Math.round(t.win_rate * 1000) / 10}%`;
  return `${t.runs} run${t.runs === 1 ? "" : "s"} · ${t.trades} trades · ${t.wins} won · ${t.losses} lost · win rate ${rate} · realized ${moneyText(t.realized, true)} · fees ${moneyText(t.fees, false)}`;
}

// ------------------------------------------------------------------------------------------------ a ledger row opens its session

/** A ledger row asks Previous paper sessions to open the session of the run (the panel answers by setting `handled`). */
export const OPEN_SESSION_EVENT = "monitor:open-session";
export interface OpenSessionRequest {
  sid: string;
  handled: boolean;
}

// ------------------------------------------------------------------------------------------------ fetching

export interface LedgerQuery {
  limit?: number;
  offset?: number;
  instrumentId?: string;
  q?: string;
  idle?: boolean;
  session?: string;
}

/** The query string of a ledger page request. */
export function pageQuery(q: LedgerQuery): string {
  const p = new URLSearchParams({ ledger: "runs", limit: String(q.limit ?? LEDGER_PAGE), offset: String(q.offset ?? 0) });
  if (q.instrumentId) p.set("instrument_id", q.instrumentId);
  if (q.q && q.q.trim()) p.set("q", q.q.trim().slice(0, 64));
  if (q.idle) p.set("idle", "1");
  if (q.session) p.set("session", q.session);
  return p.toString();
}

/** A page of runs; "unavailable" for a dashboard that predates the ledger (404, or the plain list of sessions). */
export async function fetchLedger(query: LedgerQuery, signal?: AbortSignal, node: NodeId = "demo"): Promise<LedgerPage | "unavailable"> {
  const res = await fetch(`${monitorBase(node)}/api/paper-sessions?${pageQuery(query)}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  return parsePage(await res.json()) ?? "unavailable";
}

/** One run's detail; "unavailable" for a dashboard without the ledger, "gone" when the dashboard no longer knows the run. */
export async function fetchRun(session: string, id: string, signal?: AbortSignal, node: NodeId = "demo"): Promise<LedgerDetail | "unavailable" | "gone"> {
  const res = await fetch(`${monitorBase(node)}/api/paper-sessions/${encodeURIComponent(session)}?run=${encodeURIComponent(id)}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "gone";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  return parseDetail(await res.json()) ?? "unavailable";
}
