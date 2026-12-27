// Patch 4.4: per-strategy and combined P&L on the Monitor.
//
// The dashboard accounts, per Nautilus strategy id (the multi engine's instances, or the single engine's one strategy),
// the realized P&L of the closed positions (partial closes included), the unrealized P&L of the open ones (the Positions
// table's own mark-price figure), the fees, the trade count and the win rate. The table travels in the snapshot and,
// throttled, in the WebSocket updates (`strategy_pnl`); `GET /monitor/api/strategies/pnl` is the same table, and
// `GET /monitor/api/strategies/pnl/series?ids=...` the bounded P&L curves (realized + unrealized over time, from 0).
// This module holds the shapes, the parsing and the pure helpers the Monitor uses: instances roll up to their
// deployment (by the label's deployment id), a filter can restrict the rows, and the curves of a deployment's
// instances are summed.

import { labelText, resolveLabel, type LabelMap } from "./strategy-labels.ts";
import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

export type PnlPoint = [number, number];

/** One currency's figures of a row (numbers, for display). */
export interface PnlMoney {
  realized: number;
  unrealized: number;
  total: number;
  fees: number;
}

/** The counters and per-currency figures shared by an instance row, a deployment group and the combined row. */
export interface PnlTotals {
  open_positions: number;
  unpriced_positions: number;
  fills: number;
  trades: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  currencies: Record<string, PnlMoney>;
}

/**
 * One segment of the table: a strategy id (an instance) together with the deployment that ran under it. A strategy id
 * can be reused by another deployment (a redeploy), which is then another row with its own `key`.
 */
export interface PnlRow extends PnlTotals {
  /** the segment: `<strategy id>@<deployment id>` (just the id for an older dashboard); what curves are looked up by */
  key: string;
  strategy_id: string;
  deployment_id: string | null;
  name: string | null;
  version: number | null;
  instrument_id: string | null;
  /** Patch D53: "stopping" = removed from Deployment but it still holds an open position (an older dashboard sends none: running) */
  run_state: "running" | "stopping";
  /** Patch D75: the best P&L this row has shown and the fall from it, per currency (an older dashboard sends none) */
  risk?: Record<string, PnlRisk>;
}

/** Patch D75: the peak of a P&L, the fall from it now and the deepest fall so far, in one currency (amounts; the percents are of the ACCOUNT's starting equity, null when not known or not the account currency). */
export interface PnlRisk {
  peak: number;
  drawdown: number;
  max_drawdown: number;
  drawdown_pct: number | null;
  max_drawdown_pct: number | null;
}

export interface PnlTable {
  /** bumped when the figures start over (a node restart, a mode switch) */
  generation: number;
  paper: boolean;
  /** "session": the current paper session; "since_monitor_start": a real mode, live only and not stored */
  scope: string;
  since: number | null;
  currency: string | null;
  /** the strategies that run (Patch D53: from a dashboard that has strategy runs, the ones you stopped are in the ledger, not here) */
  strategies: PnlRow[];
  /** the strategy ids that have a P&L curve */
  series: string[];
  truncated: boolean;
  serverTime: number | null;
  /** Patch D53: the whole session's figures including the runs that ended (null: an older dashboard, where the rows are everything) */
  session: PnlTotals | null;
  /** Patch D53: how many ended runs are in `session` but not in the rows */
  endedRuns: number;
  /** Patch D75: the same figures for a whole deployment (its instances added up), by deployment id; absent on an older dashboard */
  deploymentRisk?: Record<string, Record<string, PnlRisk>>;
}

/** What the Monitor holds of the per-strategy P&L. */
export interface PnlView {
  table: PnlTable | null;
  /** the curves loaded so far, by strategy id (only the ones the page asked for) */
  series: Record<string, PnlPoint[]>;
  /** an older dashboard without the endpoints (and no `strategy_pnl` in its snapshot) */
  unavailable: boolean;
  /** the table has been answered for the current snapshot */
  loaded: boolean;
}

export const MAX_PNL_POINTS = 1500;

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const numOrNull = (v: unknown): number | null => (finite(v) ? v : null);
const strOrNull = (v: unknown): string | null => (typeof v === "string" && v ? v : null);
const count = (v: unknown): number => (finite(v) && v >= 0 ? Math.floor(v) : 0);
const amount = (v: unknown): number => {
  const n = typeof v === "string" ? Number(v) : typeof v === "number" ? v : NaN;
  return Number.isFinite(n) ? n : 0;
};

export function emptyPnl(): PnlView {
  return { table: null, series: {}, unavailable: false, loaded: false };
}

export function parseCurrencies(v: unknown): Record<string, PnlMoney> {
  const out: Record<string, PnlMoney> = {};
  if (!isObj(v)) return out;
  for (const [ccy, raw] of Object.entries(v)) {
    if (!isObj(raw)) continue;
    const realized = amount(raw.realized);
    const unrealized = amount(raw.unrealized);
    out[ccy] = { realized, unrealized, total: raw.total === undefined ? realized + unrealized : amount(raw.total), fees: amount(raw.fees) };
  }
  return out;
}

/** Patch D75: the risk figures of a row or a deployment (an unknown shape gives fewer currencies, never an error). */
export function parseRisk(v: unknown): Record<string, PnlRisk> {
  const out: Record<string, PnlRisk> = {};
  if (!isObj(v)) return out;
  for (const [ccy, raw] of Object.entries(v)) {
    if (!isObj(raw)) continue;
    const strict = (x: unknown) => (typeof x === "string" && x.trim() !== "") || typeof x === "number" ? Number(x) : NaN;
    const peak = strict(raw.peak);
    const drawdown = strict(raw.drawdown);
    const deepest = strict(raw.max_drawdown);
    if (![peak, drawdown, deepest].every(Number.isFinite)) continue;
    out[ccy] = { peak, drawdown, max_drawdown: deepest, drawdown_pct: numOrNull(raw.drawdown_pct), max_drawdown_pct: numOrNull(raw.max_drawdown_pct) };
  }
  return out;
}

export function parseTotals(o: Record<string, unknown>): PnlTotals {
  const trades = count(o.trades);
  const wins = count(o.wins);
  return {
    open_positions: count(o.open_positions),
    unpriced_positions: count(o.unpriced_positions),
    fills: count(o.fills),
    trades,
    wins,
    losses: count(o.losses),
    win_rate: finite(o.win_rate) ? o.win_rate : trades > 0 ? wins / trades : null,
    currencies: parseCurrencies(o.currencies),
  };
}

/** The rows of a table; an unknown shape gives fewer rows, never an error. */
export function parseRows(v: unknown): PnlRow[] {
  if (!Array.isArray(v)) return [];
  const rows: PnlRow[] = [];
  for (const raw of v) {
    if (!isObj(raw) || typeof raw.strategy_id !== "string" || !raw.strategy_id) continue;
    rows.push({
      key: typeof raw.key === "string" && raw.key ? raw.key : raw.strategy_id,
      strategy_id: raw.strategy_id,
      deployment_id: strOrNull(raw.deployment_id),
      name: strOrNull(raw.name),
      version: numOrNull(raw.version),
      instrument_id: strOrNull(raw.instrument_id),
      run_state: raw.run_state === "stopping" ? "stopping" : "running",
      ...(isObj(raw.risk) ? { risk: parseRisk(raw.risk) } : {}),
      ...parseTotals(raw),
    });
  }
  return rows;
}

/** A table as the snapshot, an update or the endpoint carries it (null when it is not one). */
export function parseTable(v: unknown): PnlTable | null {
  if (!isObj(v) || !finite(v.generation) || !Array.isArray(v.strategies)) return null;
  return {
    generation: v.generation,
    paper: v.paper === true,
    scope: typeof v.scope === "string" ? v.scope : v.paper === true ? "session" : "since_monitor_start",
    since: numOrNull(v.since),
    currency: strOrNull(v.currency),
    strategies: parseRows(v.strategies),
    series: Array.isArray(v.series) ? v.series.filter((s): s is string => typeof s === "string") : [],
    truncated: v.truncated === true,
    serverTime: numOrNull(v.server_time),
    session: isObj(v.session) ? parseTotals(v.session) : null,
    endedRuns: count(v.ended_runs),
    ...(isObj(v.deployment_risk) ? { deploymentRisk: Object.fromEntries(Object.entries(v.deployment_risk).map(([dep, r]) => [dep, parseRisk(r)])) } : {}),
  };
}

/** Valid [time, value] points only, strictly increasing in time. */
export function parseCurve(v: unknown): PnlPoint[] {
  if (!Array.isArray(v)) return [];
  const out: PnlPoint[] = [];
  for (const p of v) {
    if (!Array.isArray(p) || p.length < 2 || !finite(p[0]) || !finite(p[1])) continue;
    if (out.length && p[0] <= out[out.length - 1][0]) continue;
    out.push([p[0], p[1]]);
  }
  return out;
}

export function parseCurves(v: unknown): Record<string, PnlPoint[]> {
  const out: Record<string, PnlPoint[]> = {};
  if (!isObj(v)) return out;
  for (const [id, pts] of Object.entries(v)) out[id] = parseCurve(pts);
  return out;
}

/** Merge two curves by time (a later point at the same time wins) and keep the newest `cap` points. */
export function mergeCurve(base: PnlPoint[], extra: PnlPoint[], cap = MAX_PNL_POINTS): PnlPoint[] {
  if (extra.length === 0) return base.length > cap ? base.slice(-cap) : base;
  const byTime = new Map<number, PnlPoint>();
  for (const p of base) byTime.set(p[0], p);
  for (const p of extra) byTime.set(p[0], p);
  const merged = [...byTime.values()].sort((a, b) => a[0] - b[0]);
  return merged.length > cap ? merged.slice(-cap) : merged;
}

export interface SeriesResponse {
  generation: number | null;
  currency: string | null;
  series: Record<string, PnlPoint[]>;
  unknown: string[];
}

export function parseSeriesResponse(body: unknown): SeriesResponse {
  const o = isObj(body) ? body : {};
  return {
    generation: numOrNull(o.generation),
    currency: strOrNull(o.currency),
    series: parseCurves(o.series),
    unknown: Array.isArray(o.unknown) ? o.unknown.filter((s): s is string => typeof s === "string") : [],
  };
}

/** The table; "unavailable" for a dashboard that predates the endpoint (404). */
export async function fetchPnlTable(signal?: AbortSignal, node: NodeId = "demo"): Promise<PnlTable | "unavailable"> {
  const res = await fetch(`${monitorBase(node)}/api/strategies/pnl`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  const table = parseTable(await res.json());
  if (!table) throw new Error("unexpected answer from the monitor");
  return table;
}

/** The curves of up to 20 strategy ids. */
export async function fetchPnlSeries(ids: string[], signal?: AbortSignal, node: NodeId = "demo"): Promise<SeriesResponse | "unavailable"> {
  const query = ids.length ? `?ids=${ids.map(encodeURIComponent).join(",")}` : "";
  const res = await fetch(`${monitorBase(node)}/api/strategies/pnl/series${query}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return "unavailable";
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  return parseSeriesResponse(await res.json());
}

// ---------------------------------------------------------------------------------------------------- roll-up

/** The deployment a row belongs to: the row's own deployment id (the one it was recorded under), else the label's, else the id itself. */
export function deploymentKey(id: string, labels: LabelMap, row?: Pick<PnlRow, "deployment_id">): string {
  return row?.deployment_id ?? resolveLabel(id, labels)?.deployment_id ?? id;
}

/** The label of the deployment with this id (any strategy id that carries it). */
export function labelForDeployment(deploymentId: string, labels: LabelMap): LabelMap[string] | undefined {
  return Object.values(labels).find((l) => l.deployment_id === deploymentId);
}

/** Add the figures of several rows together (money per currency; the win rate is recomputed). */
export function sumTotals(rows: PnlTotals[]): PnlTotals {
  const out: PnlTotals = { open_positions: 0, unpriced_positions: 0, fills: 0, trades: 0, wins: 0, losses: 0, win_rate: null, currencies: {} };
  for (const r of rows) {
    out.open_positions += r.open_positions;
    out.unpriced_positions += r.unpriced_positions;
    out.fills += r.fills;
    out.trades += r.trades;
    out.wins += r.wins;
    out.losses += r.losses;
    for (const [ccy, m] of Object.entries(r.currencies)) {
      const t = (out.currencies[ccy] ??= { realized: 0, unrealized: 0, total: 0, fees: 0 });
      t.realized += m.realized;
      t.unrealized += m.unrealized;
      t.total += m.total;
      t.fees += m.fees;
    }
  }
  out.win_rate = out.trades > 0 ? out.wins / out.trades : null;
  return out;
}

/** One deployment of the table: its instances (one per coin in the multi engine) and their sum. */
export interface PnlGroup extends PnlTotals {
  key: string;
  deployment_id: string | null;
  /** "SOL Momentum v7" or the deployment's own name; the raw id when nothing names it */
  label: string;
  /** hover: the ids behind it */
  title: string;
  rows: PnlRow[];
}

/** Roll the instance rows up to deployments (first appearance keeps the order). */
export function groupRows(rows: PnlRow[], labels: LabelMap): PnlGroup[] {
  const byKey = new Map<string, PnlRow[]>();
  for (const r of rows) {
    const key = deploymentKey(r.strategy_id, labels, r);
    const list = byKey.get(key);
    if (list) list.push(r);
    else byKey.set(key, [r]);
  }
  return [...byKey.entries()].map(([key, list]) => {
    const first = list[0];
    // the name of the deployment that earned the figures: its own label, or the id's label while it still names that deployment
    const byId = resolveLabel(first.strategy_id, labels);
    const label = labelForDeployment(key, labels) ?? (byId && (!first.deployment_id || byId.deployment_id === first.deployment_id) ? byId : undefined);
    const text = label ? labelText(label) : first.name ? (first.version === null ? first.name : `${first.name} v${first.version}`) : first.strategy_id;
    return {
      key,
      deployment_id: first.deployment_id ?? label?.deployment_id ?? null,
      label: text,
      title: `${list.map((r) => r.strategy_id).join(", ")}${key !== first.strategy_id ? ` · deployment ${key}` : ""}`,
      rows: list,
      ...sumTotals(list),
    };
  });
}

/** "+12.5 USDT, -3 USDC" for one field of a totals block ("—" when it has no money at all). */
export function moneyText(t: PnlTotals, field: keyof PnlMoney, digits = 2): string {
  const parts = Object.entries(t.currencies)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([ccy, m]) => `${field !== "fees" && m[field] > 0 ? "+" : ""}${round(m[field], digits)} ${ccy}`);
  return parts.length ? parts.join(", ") : "—";
}

function round(n: number, digits: number): string {
  const v = Math.round(n * 10 ** digits) / 10 ** digits;
  return (Object.is(v, -0) ? 0 : v).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

/** "+12.5" sign of the first non-zero currency of a field, for the colour. */
export function moneyTone(t: PnlTotals, field: keyof PnlMoney): "pos" | "neg" | "" {
  const first = Object.values(t.currencies).map((m) => m[field]).find((n) => n !== 0);
  return first === undefined ? "" : first > 0 ? "pos" : "neg";
}

export const fmtWinRate = (r: number | null): string => (r === null ? "—" : `${(r * 100).toFixed(1)}%`);

// ---------------------------------------------------------------------------------------------------- curves

/**
 * Add several curves together: the union of their times, each curve carried forward from its last point (a curve
 * contributes 0 before its first point, where every curve starts).
 */
export function sumCurves(curves: PnlPoint[][]): PnlPoint[] {
  const live = curves.filter((c) => c.length > 0);
  if (live.length === 0) return [];
  if (live.length === 1) return live[0];
  const times = [...new Set(live.flatMap((c) => c.map((p) => p[0])))].sort((a, b) => a - b);
  const idx = live.map(() => 0);
  const last = live.map(() => 0);
  const out: PnlPoint[] = [];
  for (const t of times) {
    let sum = 0;
    live.forEach((c, i) => {
      while (idx[i] < c.length && c[idx[i]][0] <= t) last[i] = c[idx[i]++][1];
      sum += last[i];
    });
    out.push([t, Math.round(sum * 1e6) / 1e6]);
  }
  return out;
}

export interface NamedCurve {
  key: string;
  label: string;
  points: PnlPoint[];
}

/** One curve per deployment group: the sum of the curves of its (filtered) instances; groups without points are left out. */
export function groupCurves(groups: PnlGroup[], series: Record<string, PnlPoint[]>): NamedCurve[] {
  const out: NamedCurve[] = [];
  for (const g of groups) {
    const points = sumCurves(g.rows.map((r) => series[r.key] ?? []));
    if (points.length > 0) out.push({ key: g.key, label: g.label, points });
  }
  return out;
}

/** The ids of the instance rows of these groups that have a curve (what to ask the series endpoint for; at most 20). */
export function curveIds(groups: PnlGroup[], withCurve: string[], limit = 20): string[] {
  const have = new Set(withCurve);
  const ids = groups.flatMap((g) => g.rows.map((r) => r.key)).filter((id) => have.has(id));
  return ids.slice(0, limit);
}

// ---------------------------------------------------------------------------------- earlier paper sessions

/** The per-strategy summary a finished paper session stores (absent for sessions recorded before 4.4). */
export interface SessionPnl {
  strategies: PnlRow[];
  combined: PnlTotals;
  /** how the open remainder was valued: "settled_at_restart" (the position was closed by the restart) */
  unrealizedIs: string;
}

export function parseSessionPnl(v: unknown): SessionPnl | null {
  if (!isObj(v)) return null;
  const strategies = parseRows(v.strategies);
  if (strategies.length === 0) return null;
  return { strategies, combined: isObj(v.combined) ? parseTotals(v.combined) : sumTotals(strategies), unrealizedIs: typeof v.unrealized_is === "string" ? v.unrealized_is : "settled_at_restart" };
}

/** The stored per-strategy curves of a finished session. */
export interface SessionPnlSeries {
  currency: string | null;
  series: Record<string, PnlPoint[]>;
}

export function parseSessionPnlSeries(v: unknown): SessionPnlSeries | null {
  if (!isObj(v)) return null;
  const series = parseCurves(v.series);
  for (const id of Object.keys(series)) if (series[id].length < 2) delete series[id];
  return Object.keys(series).length === 0 ? null : { currency: strOrNull(v.currency), series };
}
