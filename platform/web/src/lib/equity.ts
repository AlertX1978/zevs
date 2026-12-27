// Patch D20: running equity and drawdown of the account on the Monitor.
//
// The dashboard samples equity (account balance + unrealized PnL of the open positions) every few seconds while the
// value changes and on fills. The Monitor loads the series once per snapshot from GET /monitor/api/equity and then
// appends the points of the WebSocket updates (capped). In paper mode the dashboard also stores the series with each
// finished session (at most 2,000 points), which the "Previous paper sessions" detail draws.

import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

/** [epoch s, equity, drawdown %] */
export type EquityPoint = [number, number, number];

export interface EquitySummary {
  /** bumped when the series starts over (a node restart, a currency change) */
  generation: number;
  currency: string | null;
  points: number;
  equity: number | null;
  peak: number | null;
  drawdown_pct: number | null;
  max_drawdown_pct: number;
  /** the oldest points were thinned out to stay within the cap */
  thinned: boolean;
  /** open positions that could not be priced (not in the equity) */
  unpriced_positions: number;
  /** Patch D21: epoch s when this series started (null: an older dashboard) */
  started_at: number | null;
  /** Patch D21: why the series started: "start" (the monitor began), "restart" (node restart), "currency"; an older dashboard: null */
  reset_reason: string | null;
  /** Patch D75: the equity of the first sample of the series (the KPI cards measure P&L from it); absent on an older dashboard */
  start_equity?: number;
  /** Patch D75: the deepest fall below the peak as an amount (a positive number); absent on an older dashboard */
  max_drawdown_amount?: number;
}

/** What the Monitor holds of the live series. */
export interface EquityView {
  summary: EquitySummary | null;
  points: EquityPoint[];
  /** the series endpoint has answered for the current snapshot */
  loaded: boolean;
  /** an older dashboard without the endpoint */
  unavailable: boolean;
  /** dashboard clock minus this browser's clock, in seconds (from `server_time` of the series response; 0 until known) */
  clockOffsetS?: number;
}

export const MAX_EQUITY_POINTS = 5000;

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const numOrNull = (v: unknown): number | null => (finite(v) ? v : null);

export function emptyEquity(): EquityView {
  return { summary: null, points: [], loaded: false, unavailable: false };
}

export function parseSummary(v: unknown): EquitySummary | null {
  if (!isObj(v) || !finite(v.generation)) return null;
  return {
    generation: v.generation,
    currency: typeof v.currency === "string" ? v.currency : null,
    points: finite(v.points) ? v.points : 0,
    equity: numOrNull(v.equity),
    peak: numOrNull(v.peak),
    drawdown_pct: numOrNull(v.drawdown_pct),
    max_drawdown_pct: finite(v.max_drawdown_pct) ? v.max_drawdown_pct : 0,
    thinned: v.thinned === true,
    unpriced_positions: finite(v.unpriced_positions) ? v.unpriced_positions : 0,
    started_at: numOrNull(v.started_at),
    reset_reason: typeof v.reset_reason === "string" ? v.reset_reason : null,
    // only when the dashboard sends them: the KPI cards show "—" for what is absent
    ...(finite(v.start_equity) ? { start_equity: v.start_equity } : {}),
    ...(finite(v.max_drawdown_amount) && v.max_drawdown_amount >= 0 ? { max_drawdown_amount: v.max_drawdown_amount } : {}),
  };
}

/** Valid points only, oldest first and strictly increasing in time. */
export function parsePoints(v: unknown): EquityPoint[] {
  if (!Array.isArray(v)) return [];
  const out: EquityPoint[] = [];
  for (const p of v) {
    if (!Array.isArray(p) || p.length < 3 || !finite(p[0]) || !finite(p[1]) || !finite(p[2])) continue;
    if (out.length && p[0] <= out[out.length - 1][0]) continue;
    out.push([p[0], p[1], p[2]]);
  }
  return out;
}

/** Merge two series by time (a later point at the same time wins) and keep the newest `cap` points. */
export function mergePoints(base: EquityPoint[], extra: EquityPoint[], cap = MAX_EQUITY_POINTS): EquityPoint[] {
  if (extra.length === 0) return base.length > cap ? base.slice(-cap) : base;
  const byTime = new Map<number, EquityPoint>();
  for (const p of base) byTime.set(p[0], p);
  for (const p of extra) byTime.set(p[0], p);
  const merged = [...byTime.values()].sort((a, b) => a[0] - b[0]);
  return merged.length > cap ? merged.slice(-cap) : merged;
}

export const equityLine = (points: EquityPoint[]): [number, number][] => points.map((p) => [p[0], p[1]]);
export const drawdownLine = (points: EquityPoint[]): [number, number][] => points.map((p) => [p[0], p[2]]);

/** A tail is only drawn for data that is this fresh (seconds since the last sample). */
export const MAX_TAIL_AGE_S = 300;

/**
 * Patch D21: the live "now" extension. The dashboard samples a flat account only every few seconds, so the last value
 * is drawn on to the current time (a growing flat line instead of an ending one). `nowS` is the DASHBOARD's time (the
 * browser clock plus the offset learned from the series response). Nothing is added when the feed is not live
 * (socket closed, node stale, Redis down), when there is no point, when the last point is less than a second old (or
 * in the future of `nowS`), or when the data is older than MAX_TAIL_AGE_S (the panel then says "No new data since").
 */
export function withLiveTail(points: EquityPoint[], nowS: number, opts: { live: boolean }): EquityPoint[] {
  if (!opts.live || points.length === 0) return points;
  const last = points[points.length - 1];
  const age = nowS - last[0];
  if (!(age >= 1) || age > MAX_TAIL_AGE_S) return points;
  return [...points, [nowS, last[1], last[2]]];
}

/** True when the newest point is too old for a tail ("No new data since ..."). */
export const isStaleSeries = (points: EquityPoint[], nowS: number): boolean => points.length > 0 && nowS - points[points.length - 1][0] > MAX_TAIL_AGE_S;

export type NewSessionNote = { kind: "restart" | "currency" | "collecting"; text: string } | null;

/**
 * Patch D21: the note under the figures, chosen by why the series started. `since` is a formatted time ("" if unknown).
 * An older dashboard without `reset_reason` counts as a restart when the series restarted (generation > 1).
 */
export function newSessionNote(summary: EquitySummary | null, points: EquityPoint[], paper: boolean, since: string): NewSessionNote {
  const at = since ? ` since ${since}` : "";
  const reason = summary?.reset_reason ?? (summary && summary.generation > 1 ? "restart" : "start");
  const first = points.length === 0 ? " The first sample follows within a few seconds." : "";
  if (reason === "currency") return { kind: "currency", text: `New series${at}: the account currency changed${summary?.currency ? ` to ${summary.currency}` : ""}.${first}` };
  if (reason === "restart") {
    return {
      kind: "restart",
      text: paper
        ? `New paper session${at} (the node restarted, e.g. after a deploy); the previous session's curve is in Previous paper sessions.${first}`
        : `New series${at} (the node restarted, e.g. after a deploy).${first}`,
    };
  }
  // "start": the monitor service began; nothing says a session started
  if (points.length === 0) return { kind: "collecting", text: `Collecting${at} (the monitor service started).${first}` };
  return null;
}

/**
 * Patch D21: when the series started, for the "new session" note: the dashboard's own start time, else the first
 * point; null when neither is known (an older dashboard before its first sample).
 */
export function seriesStart(summary: EquitySummary | null, points: EquityPoint[]): number | null {
  if (summary?.started_at) return summary.started_at;
  if (points.length) return points[0][0];
  return null;
}

/** "-3.21%" (always signed for a drawdown; "—" when unknown). */
export function fmtPct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v.toFixed(digits)}%`;
}

/** "10,055.50 USDT" */
export function fmtEquity(v: number | null | undefined, currency: string | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${currency ? ` ${currency}` : ""}`;
}

export interface EquityResponse {
  summary: EquitySummary | null;
  series: EquityPoint[];
  paper: boolean;
  /** the dashboard's clock when it answered (epoch s), null if absent */
  serverTime: number | null;
}

export function parseEquityResponse(body: unknown): EquityResponse {
  const o = isObj(body) ? body : {};
  return { summary: parseSummary(o), series: parsePoints(o.series), paper: o.paper === true, serverTime: numOrNull(o.server_time) };
}

/** The live series; "unavailable" for a dashboard that predates the endpoint (404). */
export async function fetchEquity(signal?: AbortSignal, node: NodeId = "demo"): Promise<EquityResponse | "unavailable"> {
  const res = await fetch(`${monitorBase(node)}/api/equity`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  return parseEquityResponse(await res.json());
}

/** The equity document of a finished paper session (null: none was recorded, e.g. an older session). */
export interface SessionEquity {
  currency: string | null;
  peak: number | null;
  max_drawdown_pct: number | null;
  points: EquityPoint[];
}

export function parseSessionEquity(v: unknown): SessionEquity | null {
  if (!isObj(v)) return null;
  const points = parsePoints(v.points);
  if (points.length === 0) return null;
  return { currency: typeof v.currency === "string" ? v.currency : null, peak: numOrNull(v.peak), max_drawdown_pct: numOrNull(v.max_drawdown_pct), points };
}

/** The compact equity summary of a session in the list. */
export interface SessionEquitySummary {
  currency: string | null;
  points: number;
  start: number | null;
  end: number | null;
  peak: number | null;
  max_drawdown_pct: number | null;
}

export function parseSessionEquitySummary(v: unknown): SessionEquitySummary | null {
  if (!isObj(v)) return null;
  return { currency: typeof v.currency === "string" ? v.currency : null, points: finite(v.points) ? v.points : 0, start: numOrNull(v.start), end: numOrNull(v.end), peak: numOrNull(v.peak), max_drawdown_pct: numOrNull(v.max_drawdown_pct) };
}
