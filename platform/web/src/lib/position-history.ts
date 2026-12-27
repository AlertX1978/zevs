// Patch D43: the Monitor's "Position history" block. The dashboard keeps the closed positions (round-trip trades) of the
// running session; the snapshot and the socket updates carry the newest rows and GET /monitor/api/positions/history pages
// through the rest. This file is the row model: parsing what the dashboard sends, merging, filtering, totals and the
// number formatting. Money stays a decimal STRING all the way (sums are exact, done on integers), never a float.

import { fmtDateTime, fmtDuration, fmtPct, splitInstrument } from "./format.ts";
import { matches, type MonitorFilter, type PanelScope } from "./monitor-filter.ts";
import type { LabelMap } from "./strategy-labels.ts";
import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

export interface Money {
  amount: string;
  currency: string;
}

/** One closed position as the dashboard sends it; everything it could not attribute is null. */
export interface HistoryRow {
  id: string;
  position_id: string;
  instrument_id: string | null;
  strategy_id: string | null;
  deployment_id: string | null;
  side: "LONG" | "SHORT" | null;
  /** the largest size the position reached */
  quantity: string | null;
  avg_px_open: string | null;
  avg_px_close: string | null;
  ts_opened: number | null;
  ts_closed: number;
  duration_s: number | null;
  /** what the node reported for the position: net of the commissions, partial closes included */
  realized_pnl: Money | null;
  /** the commissions of the trade, only when the dashboard could attribute them with certainty */
  fees: Money | null;
  /** realized PnL as a percentage of the entry notional (a decimal string) */
  return_pct: string | null;
  exit_reason: string | null;
  /**
   * Patch D51: the version of this row. The dashboard raises it each time the row is added or changed, so of two copies of
   * the same row the one with the larger number is the newer. Absent from a dashboard that predates it.
   */
  rev?: number;
}

export interface HistoryView {
  /** the rows held, newest first */
  rows: HistoryRow[];
  /** rows the dashboard holds in all */
  total: number;
  /** the oldest rows the dashboard's cap pushed out */
  dropped: number;
  capacity: number;
  /** changes when the dashboard discarded the trading state (a paper restart or reset) */
  generation: number | null;
  /** the first answer arrived (or it is known there will be none) */
  loaded: boolean;
  /** a dashboard that predates the history (404) */
  unavailable: boolean;
  loadingMore: boolean;
  /** why the last "Show more" failed */
  error: string | null;
  /** older closes may be missing (the journal behind a restored list was truncated) */
  incomplete: boolean;
}

export const HISTORY_PAGE = 100;
export const MAX_HELD_ROWS = 1000;

export function emptyHistory(): HistoryView {
  return { rows: [], total: 0, dropped: 0, capacity: MAX_HELD_ROWS, generation: null, loaded: false, unavailable: false, loadingMore: false, error: null, incomplete: false };
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" && v !== "" ? v : null);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const DECIMAL_RE = /^-?\d+(\.\d+)?$/;
const decimalStr = (v: unknown): string | null => (typeof v === "string" && DECIMAL_RE.test(v) ? v : null);

function money(v: unknown): Money | null {
  if (!isObj(v)) return null;
  const amount = decimalStr(v.amount);
  const currency = str(v.currency);
  return amount !== null && currency !== null ? { amount, currency } : null;
}

/** A row from untrusted data; null when it has no id or no close time (it could not be told apart or placed). */
export function parseRow(v: unknown): HistoryRow | null {
  if (!isObj(v)) return null;
  const id = str(v.id);
  const closed = num(v.ts_closed);
  if (id === null || closed === null) return null;
  const rev = num(v.rev);
  return {
    id,
    position_id: str(v.position_id) ?? "",
    instrument_id: str(v.instrument_id),
    strategy_id: str(v.strategy_id),
    deployment_id: str(v.deployment_id),
    side: v.side === "LONG" || v.side === "SHORT" ? v.side : null,
    quantity: decimalStr(v.quantity),
    avg_px_open: decimalStr(v.avg_px_open),
    avg_px_close: decimalStr(v.avg_px_close),
    ts_opened: num(v.ts_opened),
    ts_closed: closed,
    duration_s: num(v.duration_s),
    realized_pnl: money(v.realized_pnl),
    fees: money(v.fees),
    return_pct: decimalStr(v.return_pct),
    exit_reason: str(v.exit_reason),
    ...(rev !== null && rev >= 0 ? { rev } : {}),
  };
}

export function parseRows(v: unknown): HistoryRow[] {
  return Array.isArray(v) ? v.map(parseRow).filter((r): r is HistoryRow => r !== null) : [];
}

/** The figures that come with every answer (snapshot block, update block, endpoint page). */
export interface HistoryBlock {
  generation: number;
  total: number;
  dropped: number;
  capacity: number;
  rows: HistoryRow[];
  /** an update left rows out (a burst): the page asks the endpoint for the newest again */
  cut: boolean;
  /** the paper journal this list was restored from was truncated: older closes may be missing */
  incomplete: boolean;
}

export function parseBlock(v: unknown): HistoryBlock | null {
  if (!isObj(v)) return null;
  const generation = num(v.generation);
  const total = num(v.total);
  if (generation === null || total === null || !Array.isArray(v.rows)) return null;
  return { generation, total, dropped: num(v.dropped) ?? 0, capacity: num(v.capacity) ?? MAX_HELD_ROWS, rows: parseRows(v.rows), cut: v.cut === true, incomplete: v.incomplete === true };
}

const newestFirst = (a: HistoryRow, b: HistoryRow) => b.ts_closed - a.ts_closed || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0);

/** Whether `a` is a later version of a row than `b`: both carry a version and `a`'s is larger. Unknown versions never decide. */
const isNewerVersion = (a: HistoryRow, b: HistoryRow): boolean => a.rev !== undefined && b.rev !== undefined && a.rev > b.rev;

/**
 * `incoming` over `rows` (a row with a known id is replaced), newest first, at most `MAX_HELD_ROWS`. Patch D51: a held copy
 * that is a later version than the incoming one is kept (a page built before a socket update must not undo it, and a page
 * built after one must replace it); when either copy has no version the incoming one wins, as before.
 */
export function mergeRows(rows: HistoryRow[], incoming: HistoryRow[]): HistoryRow[] {
  if (incoming.length === 0) return rows;
  const byId = new Map(rows.map((r) => [r.id, r]));
  for (const r of incoming) {
    const have = byId.get(r.id);
    if (have && isNewerVersion(have, r)) continue;
    byId.set(r.id, r);
  }
  return [...byId.values()].sort(newestFirst).slice(0, MAX_HELD_ROWS);
}

/** The view after a snapshot: the snapshot's block replaces everything. */
export function fromSnapshot(block: HistoryBlock): HistoryView {
  return { ...emptyHistory(), rows: [...block.rows].sort(newestFirst), total: block.total, dropped: block.dropped, capacity: block.capacity, generation: block.generation, loaded: true, incomplete: block.incomplete };
}

/**
 * The view after an update block. A block of another generation does not belong to these rows (the dashboard started over:
 * the next snapshot replaces them); the caller asks the endpoint again.
 */
export function applyUpdate(view: HistoryView, block: HistoryBlock): HistoryView {
  if (view.generation !== null && block.generation !== view.generation) return view;
  return { ...view, rows: mergeRows(view.rows, block.rows), total: block.total, dropped: block.dropped, capacity: block.capacity, generation: block.generation, loaded: true, unavailable: false, incomplete: block.incomplete };
}

/** The view after a page the endpoint answered (the first page, or "Show more"). */
export function applyPage(view: HistoryView, block: HistoryBlock, replace = false): HistoryView {
  if (replace || (view.generation !== null && block.generation !== view.generation && view.rows.length > 0)) {
    // the newest page after a burst (or another session): the rows held may leave a gap behind it, so they go,
    // except those the socket delivered meanwhile that are newer than the page's oldest row (the same session)
    const fresh = fromSnapshot(block);
    if (view.generation !== block.generation || block.rows.length === 0) return fresh;
    const oldest = Math.min(...block.rows.map((r) => r.ts_closed));
    const rows = mergeRows(fresh.rows, view.rows.filter((r) => r.ts_closed > oldest));
    return { ...fresh, rows, total: settledTotal(view, block, rows) };
  }
  const rows = mergeRows(view.rows, block.rows);
  return { ...view, incomplete: block.incomplete, rows, total: settledTotal(view, block, rows), dropped: block.dropped, capacity: block.capacity, generation: block.generation, loaded: true, unavailable: false, loadingMore: false, error: null };
}

/**
 * Patch D51: the count after a page was merged. A page is built at one moment and answers later; socket updates that arrived
 * in between may have added rows, and an update's count is newer than the page's. Within one generation the dashboard's
 * count only grows, so the largest of the page's count, the count the view already had and the rows now held is right at
 * once ("Show more" shows exactly when rows are still missing, and the rows never outnumber the total).
 */
function settledTotal(view: HistoryView, block: HistoryBlock, rows: HistoryRow[]): number {
  const known = view.generation === block.generation && view.loaded ? view.total : 0;
  return Math.max(block.total, known, rows.length);
}

/** One page, newest first; "unavailable" for a dashboard that predates the endpoint (404). */
export async function fetchHistoryPage(limit: number, offset: number, signal?: AbortSignal, node: NodeId = "demo"): Promise<HistoryBlock | "unavailable"> {
  const res = await fetch(`${monitorBase(node)}/api/positions/history?limit=${limit}&offset=${offset}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  const block = parseBlock(await res.json());
  if (!block) throw new Error("unreadable position history");
  return block;
}

// ------------------------------------------------------------------------------------------------ the filter

/** The rows that pass the Monitor's strategy / coin filter (the same rule as the positions and orders blocks). */
export function filterRows(rows: HistoryRow[], filter: MonitorFilter, labels: LabelMap): HistoryRow[] {
  return rows.filter((r) => matches(filter, r, labels, r.deployment_id));
}

// ------------------------------------------------------------------------------------------------ exact sums

/** `a + b` of two decimal strings, exactly (integers scaled by the longer fraction); the result has no trailing zeros. */
export function addDecimal(a: string, b: string): string {
  const parts = (s: string) => {
    const neg = s.startsWith("-");
    const [i, f = ""] = (neg ? s.slice(1) : s).split(".");
    return { neg, i, f };
  };
  const x = parts(a);
  const y = parts(b);
  const scale = Math.max(x.f.length, y.f.length);
  const toInt = (p: ReturnType<typeof parts>) => (p.neg ? -1n : 1n) * BigInt(p.i + p.f.padEnd(scale, "0"));
  const sum = toInt(x) + toInt(y);
  const neg = sum < 0n;
  const digits = (neg ? -sum : sum).toString().padStart(scale + 1, "0");
  const whole = digits.slice(0, digits.length - scale);
  const frac = scale === 0 ? "" : digits.slice(digits.length - scale).replace(/0+$/, "");
  const text = frac ? `${whole}.${frac}` : whole;
  return neg && /[1-9]/.test(text) ? `-${text}` : text;
}

export interface HistoryTotals {
  count: number;
  wins: number;
  losses: number;
  /** closed with a result of exactly zero, or without a known result */
  flat: number;
  /** wins / count (null with no rows), the same rule as the per-strategy table */
  winRate: number | null;
  /** the net realized result per currency, exact decimal strings */
  net: Record<string, string>;
}

/** The footer figures of the rows shown: a win has a result above zero, a loss below zero. */
export function totals(rows: HistoryRow[]): HistoryTotals {
  const t: HistoryTotals = { count: rows.length, wins: 0, losses: 0, flat: 0, winRate: null, net: {} };
  for (const r of rows) {
    const m = r.realized_pnl;
    if (!m) {
      t.flat++;
      continue;
    }
    t.net[m.currency] = addDecimal(t.net[m.currency] ?? "0", m.amount);
    const sign = m.amount.startsWith("-") ? (/[1-9]/.test(m.amount) ? -1 : 0) : /[1-9]/.test(m.amount) ? 1 : 0;
    if (sign > 0) t.wins++;
    else if (sign < 0) t.losses++;
    else t.flat++;
  }
  t.winRate = t.count > 0 ? t.wins / t.count : null;
  return t;
}

// ------------------------------------------------------------------------------------------------ display

const group = (s: string) => s.replace(/\B(?=(\d{3})+(?!\d))/g, ",");

/** A decimal string as the node gave it, with thousands separators; "—" for none. */
export function fmtDecimal(v: string | null | undefined): string {
  if (v === null || v === undefined || v === "") return "—";
  const m = /^(-?)(\d+)(\.\d+)?$/.exec(v);
  return m ? m[1] + group(m[2]) + (m[3] ?? "") : v;
}

/** Trailing zeros of the fraction removed ("0.84994000" -> "0.84994"). */
export function trimDecimal(v: string): string {
  return v.includes(".") ? v.replace(/0+$/, "").replace(/\.$/, "") : v;
}

/** "-7.20619 USDT" / "+1.5 USDT"; "—" for none. */
export function fmtMoney(m: Money | null | undefined, signed = false): string {
  if (!m) return "—";
  const amount = trimDecimal(m.amount);
  const plus = signed && !amount.startsWith("-") && /[1-9]/.test(amount) ? "+" : "";
  return `${plus}${fmtDecimal(amount)} ${m.currency}`;
}

/** The colour class of a result: "pos", "neg" or "". */
export function resultTone(m: Money | null | undefined): "pos" | "neg" | "" {
  if (!m || !/[1-9]/.test(m.amount)) return "";
  return m.amount.startsWith("-") ? "neg" : "pos";
}

/** "-0.50%" / "+1.20%" from the dashboard's percentage string; "—" for none. */
export function fmtReturn(v: string | null | undefined): string {
  if (v === null || v === undefined) return "—";
  return fmtPct(Number(v), 2, true);
}

/** The totals' net result per currency, "-3.2 USDT, +1 USDC" ("—" with no money). */
export function fmtNet(net: Record<string, string>): string {
  const parts = Object.entries(net)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([currency, amount]) => fmtMoney({ amount, currency }, true));
  return parts.length ? parts.join(", ") : "—";
}

/** The footer line of the block: count, wins / losses, win rate, net result. */
export function footerText(t: HistoryTotals): string {
  const rate = t.winRate === null ? "—" : `${Math.round(t.winRate * 1000) / 10}%`;
  const flat = t.flat > 0 ? ` · ${t.flat} break-even` : "";
  return `${t.count} closed · ${t.wins} won · ${t.losses} lost${flat} · win rate ${rate} · net ${fmtNet(t.net)}`;
}

export const fmtClosed = (ts: number): string => fmtDateTime(ts);
export const fmtHeld = (s: number | null): string => (s === null ? "—" : fmtDuration(s));
export const coinOf = (instrumentId: string | null): string => (instrumentId ? splitInstrument(instrumentId)[0] : "—");

/** The note under the rows when the dashboard holds more than the page has, or has dropped rows. */
export function coverageNote(view: HistoryView, shown: number, filtered: boolean, scope: PanelScope = "account"): string | null {
  const parts: string[] = [];
  if (scope === "strategy") {
    // a strategy tab: no count of the whole session's closed positions
    if (view.rows.length < view.total) parts.push("Older closed positions are not loaded yet.");
    if (view.incomplete) parts.push("Some older closes may be missing: the session's journal was truncated.");
    if (view.dropped > 0) parts.push(`Some older closed positions were dropped (the dashboard keeps the newest ${view.capacity}).`);
    return parts.length ? parts.join(" ") : null;
  }
  if (view.rows.length < view.total) parts.push(`${filtered ? `${shown} of the ` : ""}${view.rows.length} newest of ${view.total} closed positions are loaded${filtered ? " (the filter applies to them)" : ""}.`);
  if (view.incomplete) parts.push("Some older closes may be missing: the session's journal was truncated (it keeps 5,000 records).");
  if (view.dropped > 0) parts.push(`${view.dropped} older closed position${view.dropped === 1 ? " was" : "s were"} dropped (the dashboard keeps the newest ${view.capacity}).`);
  return parts.length ? parts.join(" ") : null;
}

/** The sort value of every sortable column (the table's header click). */
export const SORT = {
  closed: (r: HistoryRow) => r.ts_closed,
  coin: (r: HistoryRow) => r.instrument_id,
  strategy: (r: HistoryRow) => r.strategy_id,
  side: (r: HistoryRow) => r.side,
  qty: (r: HistoryRow) => (r.quantity === null ? null : Number(r.quantity)),
  entry: (r: HistoryRow) => (r.avg_px_open === null ? null : Number(r.avg_px_open)),
  exit: (r: HistoryRow) => (r.avg_px_close === null ? null : Number(r.avg_px_close)),
  duration: (r: HistoryRow) => r.duration_s,
  result: (r: HistoryRow) => (r.realized_pnl === null ? null : Number(r.realized_pnl.amount)),
  fees: (r: HistoryRow) => (r.fees === null ? null : Number(r.fees.amount)),
  ret: (r: HistoryRow) => (r.return_pct === null ? null : Number(r.return_pct)),
  reason: (r: HistoryRow) => r.exit_reason,
};
