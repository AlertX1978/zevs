// Patch D57: earlier paper sessions in the Monitor's main blocks. After a node restart the live blocks start empty (a restart is
// a new paper session); the paper journal keeps the finished sessions. In paper mode the Position history block can list the
// closed positions of the stored sessions below the live ones, and the Orders block their fills, each session under its own
// dividing line. The dashboard serves them through `GET /monitor/api/paper-sessions?earlier=positions|fills` (a few sessions
// at a time, newest first, `after=<session>` for the next ones, with the totals of ALL earlier sessions) and
// `?earlier=totals` (only the totals, for the "All paper sessions" line of P&L per strategy). Nothing of it travels in the
// snapshot or the socket updates. This file is the model: parsing what the dashboard sends (every field checked, an unknown
// shape gives fewer rows, never an error), the words, the totals, the per-browser choice and the fetchers.

import { fmtDateTime } from "./format.ts";
import { endedText, parseOpen, parseSessionInfo, type EndedBy, type OpenAtEnd, type PaperSessionInfo } from "./ledger.ts";
import { moneyMapText } from "./paper-sessions.ts";
import type { PanelScope } from "./monitor-filter.ts";
import { footerText, parseRows, totals as historyTotals, type HistoryRow, type Money } from "./position-history.ts";
import { parseLabels, type LabelMap } from "./strategy-labels.ts";
import { sumTotals, type PnlTotals } from "./strategy-pnl.ts";
import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

export type EarlierKind = "positions" | "fills";
/** The rows of a kind: the Position history rows, or the stored fills. */
export type RowOf<K extends EarlierKind> = K extends "positions" ? HistoryRow : EarlierFill;

/** One stored fill as the journal kept it (the order's type, limit price, cumulative quantity, status and reason are not stored). */
export interface EarlierFill {
  id: string;
  ts: number;
  instrument_id: string | null;
  side: "BUY" | "SELL" | null;
  qty: string | null;
  px: string | null;
  fee: Money | null;
  strategy_id: string | null;
  order_id: string | null;
  trade_id: string | null;
  position_id: string | null;
}

/** One stored session: what the dividing line says, and its rows (positions or fills, newest first). */
export interface EarlierSession<R> {
  sid: string;
  started_at: number;
  ended_at: number;
  /** the start is not exact (the node's run id was not usable) */
  startedApprox: boolean;
  /** the dashboard noticed the end late: the end time is approximate */
  endedLate: boolean;
  /** node_restart, paper_reset, mode_switch; null when the journal did not say */
  endReason: string | null;
  /** the journal stopped recording this session (it keeps 5,000 records): the list may miss some */
  truncated: boolean;
  /** the session summary's own counts */
  fills: number;
  trades: number;
  /** the names the session knew its strategy ids by (a row is named with these, never with what the id means today) */
  labels: LabelMap;
  openAtEnd: OpenAtEnd[];
  openAtEndTotal: number;
  /** false: the records of the session are no longer stored */
  available: boolean;
  /** stored records that could not be used and were left out */
  skipped: number;
  /** the rows the session really has; `rows` holds the newest ones the dashboard sent */
  rowsTotal: number;
  rows: R[];
}

/** The totals of all earlier sessions, from the Strategy ledger (the same figures the stored session summaries hold). */
export interface EarlierTotals {
  runs: number;
  sessions: number;
  fills: number;
  trades: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  realized: Record<string, string>;
  unrealized: Record<string, string>;
  total: Record<string, string>;
  fees: Record<string, string>;
  /** runs and trades that belong to sessions whose details are no longer stored (null: not told) */
  /** positions the sessions still held when they ended: their realized part is in `realized`, they are not rows (null: not told) */
  openAtEnd: number | null;
  unlistedRuns: number | null;
  unlistedTrades: number | null;
  /** stored sessions the ledger holds no run of (recorded before per-strategy figures); they are not in the totals */
  withoutFigures: number | null;
}

export interface EarlierPage<R> {
  kind: EarlierKind;
  /** false: the dashboard is not in paper mode (nothing to list) */
  paper: boolean;
  ready: boolean;
  sessions: EarlierSession<R>[];
  /** ask `after=<this>` for the next older sessions; null at the end */
  next: string | null;
  /** stored sessions in all */
  stored: number;
  /** sessions that could not be read and were skipped */
  skipped: number;
  /** finished sessions the dashboard has not stored yet (ask again in a moment) */
  pending: number;
  totals: EarlierTotals | null;
  session: PaperSessionInfo | null;
}

export type EarlierStatus = "idle" | "loading" | "ready" | "unavailable" | "error";

/** What a block holds of the earlier sessions. */
export interface EarlierView<R> {
  status: EarlierStatus;
  sessions: EarlierSession<R>[];
  next: string | null;
  stored: number;
  skipped: number;
  pending: boolean;
  /** the dashboard still had not stored the session that just ended after every retry */
  stalled: boolean;
  /** "Show more" found its session gone (an old session was removed meanwhile) */
  cursorLost: boolean;
  totals: EarlierTotals | null;
  loadingMore: boolean;
  error: string | null;
}

export const EARLIER_PAGE_SESSIONS = 3;
/** a page can be short of the session just finished (the dashboard stores it a moment later): ask again this often, this long */
export const PENDING_RETRY_MS = 2000;
export const PENDING_RETRIES = 6;
/** the per-browser choice (localStorage): "0" while off; the key is removed when it is on again, so the default is on */
export const EARLIER_PREF_KEY = "monitor.earlier";
export const EARLIER_OFF_TEXT = "This dashboard does not provide earlier paper sessions in these blocks yet (it needs to be updated).";

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const strOrNull = (v: unknown): string | null => (typeof v === "string" && v ? v : null);
const count = (v: unknown): number => (finite(v) && v >= 0 ? Math.floor(v) : 0);
const countOrNull = (v: unknown): number | null => (finite(v) && v >= 0 ? Math.floor(v) : null);
const DECIMAL_RE = /^-?\d+(\.\d+)?$/;
const decimalStr = (v: unknown): string | null => (typeof v === "string" && DECIMAL_RE.test(v) ? v : null);

function textMap(v: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (isObj(v)) for (const [k, x] of Object.entries(v)) if (typeof x === "string" && DECIMAL_RE.test(x)) out[k] = x;
  return out;
}

function moneyOf(v: unknown): Money | null {
  if (!isObj(v)) return null;
  const amount = decimalStr(v.amount);
  const currency = strOrNull(v.currency);
  return amount !== null && currency !== null ? { amount, currency } : null;
}

/** A stored fill from untrusted data; null without an id and a time. */
export function parseFill(v: unknown): EarlierFill | null {
  if (!isObj(v)) return null;
  const id = strOrNull(v.id);
  if (id === null || !finite(v.ts)) return null;
  return {
    id,
    ts: v.ts,
    instrument_id: strOrNull(v.instrument_id),
    side: v.side === "BUY" || v.side === "SELL" ? v.side : null,
    qty: decimalStr(v.qty),
    px: decimalStr(v.px),
    fee: moneyOf(v.fee),
    strategy_id: strOrNull(v.strategy_id),
    order_id: strOrNull(v.order_id),
    trade_id: strOrNull(v.trade_id),
    position_id: strOrNull(v.position_id),
  };
}

export function parseFills(v: unknown): EarlierFill[] {
  return Array.isArray(v) ? v.map(parseFill).filter((f): f is EarlierFill => f !== null) : [];
}

export function parseTotals(v: unknown): EarlierTotals | null {
  if (!isObj(v)) return null;
  const trades = count(v.trades);
  const wins = count(v.wins);
  return {
    runs: count(v.runs),
    sessions: count(v.sessions),
    fills: count(v.fills),
    trades,
    wins,
    losses: count(v.losses),
    win_rate: finite(v.win_rate) ? v.win_rate : trades > 0 ? wins / trades : null,
    realized: textMap(v.realized),
    unrealized: textMap(v.unrealized),
    total: textMap(v.total),
    fees: textMap(v.fees),
    openAtEnd: countOrNull(v.open_at_end),
    unlistedRuns: countOrNull(v.unlisted_runs),
    unlistedTrades: countOrNull(v.unlisted_trades),
    withoutFigures: countOrNull(v.without_figures),
  };
}

function parseSession<R>(v: unknown, rowsOf: (rows: unknown) => R[]): EarlierSession<R> | null {
  if (!isObj(v) || typeof v.sid !== "string" || !v.sid || !finite(v.started_at)) return null;
  const rows = rowsOf(v.rows);
  const ended = finite(v.ended_at) ? Math.max(v.ended_at, v.started_at) : v.started_at;
  return {
    sid: v.sid,
    started_at: v.started_at,
    ended_at: ended,
    startedApprox: v.started_approx === true,
    endedLate: v.ended_late === true,
    endReason: strOrNull(v.end_reason),
    truncated: v.truncated === true,
    fills: count(v.fills),
    trades: count(v.trades),
    labels: parseLabels(v.labels, "journal"),
    openAtEnd: parseOpen(v.open_at_end),
    openAtEndTotal: count(v.open_at_end_total),
    available: v.available !== false,
    skipped: count(v.skipped),
    rowsTotal: finite(v.rows_total) ? Math.max(count(v.rows_total), rows.length) : rows.length,
    rows,
  };
}

/**
 * A page of earlier sessions; null when the answer is not one for `kind` (an older dashboard answers the plain list of
 * sessions, which has no `earlier` marker, so the switch says the dashboard does not provide it yet).
 */
export function parsePage<K extends EarlierKind>(body: unknown, kind: K): EarlierPage<RowOf<K>> | null {
  if (!isObj(body) || body.earlier !== kind || !Array.isArray(body.sessions)) return null;
  const rowsOf = (kind === "positions" ? parseRows : parseFills) as (rows: unknown) => RowOf<K>[];
  const sessions = body.sessions.map((s) => parseSession<RowOf<K>>(s, rowsOf)).filter((s): s is EarlierSession<RowOf<K>> => s !== null);
  return {
    kind,
    paper: body.paper === true,
    ready: body.ready !== false,
    sessions,
    next: strOrNull(body.next),
    stored: count(body.stored),
    skipped: count(body.skipped),
    pending: count(body.pending),
    totals: parseTotals(body.totals),
    session: parseSessionInfo(body.paper_session),
  };
}

// ------------------------------------------------------------------------------------------------ the view

export function emptyEarlier<R>(): EarlierView<R> {
  return { status: "idle", sessions: [], next: null, stored: 0, skipped: 0, pending: false, stalled: false, cursorLost: false, totals: null, loadingMore: false, error: null };
}

/** The view after the first page (it replaces everything held). */
export function viewFromPage<R>(page: EarlierPage<R>): EarlierView<R> {
  return { status: "ready", sessions: page.sessions, next: page.next, stored: page.stored, skipped: page.skipped, pending: page.pending > 0, stalled: false, cursorLost: false, totals: page.totals, loadingMore: false, error: null };
}

/** The view after "Show more": the older sessions are added below, a session already held is never added twice. */
export function appendPage<R>(view: EarlierView<R>, page: EarlierPage<R>): EarlierView<R> {
  const have = new Set(view.sessions.map((s) => s.sid));
  return { ...view, status: "ready", sessions: [...view.sessions, ...page.sessions.filter((s) => !have.has(s.sid))], next: page.next, stored: page.stored, skipped: view.skipped + page.skipped, cursorLost: page.sessions.length === 0 && page.skipped === 0, totals: page.totals ?? view.totals, loadingMore: false, error: null };
}

// ------------------------------------------------------------------------------------------------ words

/** How a stored session ended, in the words of Strategy ledger ("Session ended: node restarted"). */
export function sessionEndText(s: Pick<EarlierSession<unknown>, "endReason">): string {
  return s.endReason ? endedText({ ended_by: s.endReason as EndedBy, replaced_by: null }) : "Session ended";
}

/** The note that explains the "~" mark on an end time the dashboard noticed late. */
export const ENDED_LATE_NOTE = "Approximate: the dashboard noticed the end of this session late (it was not running, or lost the node). The closed positions are exact; a position still open at the end was settled at a price that may be an estimate.";
export const STARTED_APPROX_NOTE = "Approximate: the node did not give an exact start time for this session.";

export const PENDING_TEXT = "The session that just ended is still being saved; it will be listed here in a moment.";
export const STALLED_TEXT = "The session that just ended is not stored yet; reload the page later to see it here.";
export const CURSOR_LOST_TEXT = "An old session was removed while you were reading this list. Reload the page to see the current list.";

/** The same words in the footer note and in the tooltip of the All paper sessions line. */
export function openAtEndNote(n: number): string {
  return n === 1
    ? "1 position was still open when its session ended. Its realized part (the fee of the opening fill and any partial close) is in these totals, but it is not a row, so the realized figure can differ from the rows listed."
    : `${n} positions were still open when their session ended. Their realized part (the fee of the opening fill and any partial close) is in these totals, but they are not rows, so the realized figure can differ from the rows listed.`;
}

/** The dividing line of one session: "Session started ... · ended ... · Session ended: node restarted". */
export function dividerText(s: EarlierSession<unknown>): string {
  return `Earlier session: started ${fmtDateTime(s.started_at)}${s.startedApprox ? " ~" : ""} · ended ${fmtDateTime(s.ended_at)}${s.endedLate ? " ~" : ""} · ${sessionEndText(s)}`;
}

/** The plain notes under a session's line (what the list does not show, and why). */
export function sessionNotes(s: EarlierSession<unknown>, kind: EarlierKind, scope: PanelScope = "account"): string[] {
  const noun = kind === "positions" ? "closed position" : "fill";
  const notes: string[] = [];
  // in a strategy tab no sentence names a total or a count of the whole session
  if (!s.available) {
    notes.push(scope === "strategy" ? "The records of this session are no longer stored." : "The records of this session are no longer stored. The totals below still count it.");
    return notes;
  }
  if (s.truncated) notes.push(scope === "strategy" ? "This session was long: only the first recorded events are stored, so the list may miss some." : "This session was long: only the first recorded events are stored, so the list may miss some. The figures in the totals are complete.");
  if (s.rows.length < s.rowsTotal) notes.push(scope === "strategy" ? `Only the newest ${noun}s of this session are stored; older ones are missing.` : `Showing the newest ${s.rows.length} of ${s.rowsTotal} ${noun}s of this session.`);
  if (s.skipped > 0) notes.push(`${s.skipped} stored record${s.skipped === 1 ? " was" : "s were"} unreadable and left out.`);
  return notes;
}

/** How a position that was still open when the session ended was settled, in one line (as the session stored it, never as a fill). */
export function openAtEndText(o: OpenAtEnd): string {
  const what = [o.side, o.quantity, o.instrument_id].filter(Boolean).join(" ");
  const at = o.close_px ? ` at ${o.close_px}` : "";
  const pnl = o.pnl ? `, result ${o.pnl.amount} ${o.pnl.currency}` : "";
  const how = o.source === "node_paper_state" ? "price from the node's paper state" : o.source === "estimate" ? "estimate from the last mark the dashboard saw" : "closing price unknown";
  return `${what || "A position"}: closed by the restart${at}${pnl} (${how}). Not a trade of the list above.`;
}

/** The "all earlier sessions" line of the Position history footer. */
export function totalsLine(t: EarlierTotals): string {
  const rate = t.win_rate === null ? "—" : `${Math.round(t.win_rate * 1000) / 10}%`;
  return `All ${t.sessions} earlier session${t.sessions === 1 ? "" : "s"} with figures: ${t.trades} closed · ${t.wins} won · ${t.losses} lost · win rate ${rate} · realized ${moneyMapText(t.realized, true)} · fees ${moneyMapText(t.fees, false)}`;
}

/** What is shown of the earlier sessions, as the footer says it (the same exact sums as the live footer). */
export function shownLine(rows: HistoryRow[], sessions: number): string {
  return `Shown from ${sessions} earlier session${sessions === 1 ? "" : "s"}: ${footerText(historyTotals(rows))}`;
}

/** Notes that explain why the figures of all sessions can be more than the rows listed. */
export function totalsNotes(t: EarlierTotals, view: Pick<EarlierView<unknown>, "next" | "skipped">): string[] {
  const notes: string[] = [];
  if (t.openAtEnd !== null && t.openAtEnd > 0) notes.push(openAtEndNote(t.openAtEnd));
  if (t.unlistedTrades !== null && t.unlistedTrades > 0) notes.push(`${t.unlistedTrades} of these trades belong to older sessions whose details are no longer stored (the dashboard keeps the 30 newest); they are in the totals and in Strategy ledger, not in the list.`);
  if (t.withoutFigures !== null && t.withoutFigures > 0) notes.push(`${t.withoutFigures} stored session${t.withoutFigures === 1 ? " has" : "s have"} no per-strategy figures (recorded before they existed), so the totals do not count ${t.withoutFigures === 1 ? "it" : "them"}.`);
  if (view.skipped > 0) notes.push(`${view.skipped} stored session${view.skipped === 1 ? "" : "s"} could not be read and ${view.skipped === 1 ? "was" : "were"} skipped.`);
  return notes;
}

// ------------------------------------------------------------------------------------------------ the totals as a P&L row

/** The totals of the earlier sessions as the counters and per-currency figures of a P&L table row. */
export function totalsToPnl(t: EarlierTotals): PnlTotals {
  const currencies: PnlTotals["currencies"] = {};
  const names = new Set([...Object.keys(t.realized), ...Object.keys(t.unrealized), ...Object.keys(t.total), ...Object.keys(t.fees)]);
  const num = (m: Record<string, string>, k: string) => {
    const n = Number(m[k] ?? "0");
    return Number.isFinite(n) ? n : 0;
  };
  for (const k of names) currencies[k] = { realized: num(t.realized, k), unrealized: num(t.unrealized, k), total: num(t.total, k), fees: num(t.fees, k) };
  return { open_positions: 0, unpriced_positions: 0, fills: t.fills, trades: t.trades, wins: t.wins, losses: t.losses, win_rate: t.win_rate, currencies };
}

/**
 * The "All paper sessions" row: the earlier sessions (the Strategy ledger's totals, taken from the dashboard) plus the live
 * session as the table holds it (every ended run of it included), so a trade is in one of the two, never both.
 */
export function allSessionsRow(earlier: EarlierTotals, live: PnlTotals | null): PnlTotals {
  return sumTotals([totalsToPnl(earlier), ...(live ? [live] : [])]);
}

// ------------------------------------------------------------------------------------------------ the choice

export interface KeyValueStore {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/** True unless the browser stored "0": a browser that never chose, or whose storage cannot be read, shows the earlier sessions. */
export function readEarlierPref(store: KeyValueStore | null): boolean {
  if (!store) return true;
  try {
    return store.getItem(EARLIER_PREF_KEY) !== "0";
  } catch {
    return true;
  }
}

/** Remember the choice; "on" removes the key (the default). Never throws. */
export function writeEarlierPref(store: KeyValueStore | null, on: boolean): void {
  if (!store) return;
  try {
    if (on) store.removeItem(EARLIER_PREF_KEY);
    else store.setItem(EARLIER_PREF_KEY, "0");
  } catch {
    /* the choice is simply not remembered */
  }
}

// ------------------------------------------------------------------------------------------------ fetching

/** A page of earlier sessions; "unavailable" for a dashboard that predates the query (404, or the plain list of sessions). */
export async function fetchEarlier<K extends EarlierKind>(kind: K, after: string | null, signal?: AbortSignal, node: NodeId = "demo"): Promise<EarlierPage<RowOf<K>> | "unavailable"> {
  const params = new URLSearchParams({ earlier: kind, limit: String(EARLIER_PAGE_SESSIONS) });
  if (after) params.set("after", after);
  const res = await fetch(`${monitorBase(node)}/api/paper-sessions?${params.toString()}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  return parsePage(await res.json(), kind) ?? "unavailable";
}

/** The totals of all earlier sessions alone (memory on the dashboard, no stored session is read). */
export async function fetchEarlierTotals(signal?: AbortSignal, node: NodeId = "demo"): Promise<{ totals: EarlierTotals | null; session: PaperSessionInfo | null; ready: boolean } | "unavailable"> {
  const res = await fetch(`${monitorBase(node)}/api/paper-sessions?earlier=totals`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  const body: unknown = await res.json();
  if (!isObj(body) || body.earlier !== "totals") return "unavailable";
  return { totals: parseTotals(body.totals), session: parseSessionInfo(body.paper_session), ready: body.ready !== false };
}
