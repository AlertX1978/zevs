// Patch D14: KPIs and curves by side (All / Long / Short): display helpers and the fallback that
// derives them from a stored trade list when the result predates `by_side`. Pure functions, no DOM.
//
// Definitions (identical to platform/worker/results.py `side_breakdown`):
//  - a trade belongs to the side it was OPENED on; a reversal is two trades, one per side
//  - win = pnl > 0, loss = pnl < 0 (break-even is neither); pnl is net of commissions
//  - realised curve = starting balance + cumulative pnl of the set's trades, stepping at each close
//  - drawdown = peak-to-trough below the curve's own running maximum (absolute and % of that maximum)

import { fmtDuration, fmtNum, fmtPct, fmtSigned } from "./format.ts";
import type { BacktestResult, BySide, EquityPoint, Side, SideStats, Summary, Trade } from "./types.ts";

export const SIDES: Side[] = ["all", "long", "short"];
export const SIDE_LABEL: Record<Side, string> = { all: "All", long: "Long", short: "Short" };

/** Plain-language definition shown in the info tooltip */
export const SIDE_CURVE_HELP =
  "Long / Short curves are realised at close: the starting balance plus the cumulative net PnL (after commissions) of that side's trades, " +
  "stepping when each trade closes. A trade counts for the side it was opened on (a reversal is one trade per side). " +
  "“Equity (All, mark-to-market)” is the engine's equity at every bar close, including the unrealised PnL of the open position; " +
  "“Equity (All, realised)” uses the same realised-at-close rule as Long and Short, so the three compare like for like. " +
  "Drawdown is measured from each curve's own running maximum; the chart samples the realised curves at the equity curve's timestamps, so its drawdown can be shallower than the table's maximum, which uses every trade.";

/** Added to the tooltip for a result whose trade figures include funding */
export const SIDE_FUNDING_HELP = "In this result each trade's PnL also includes the funding it paid or received.";

/**
 * True when the runs shown together count funding by both rules: at least one with every figure after funding
 * and at least one older run that has it in the net profit only. A run without funding belongs to neither.
 */
export function mixedFundingRules(summaries: Pick<Summary, "funding_total" | "figures_after_funding">[]): boolean {
  const funded = summaries.filter((s) => typeof s.funding_total === "number");
  return funded.some((s) => s.figures_after_funding === true) && funded.some((s) => s.figures_after_funding !== true);
}

function maxDrawdown(values: number[]): { abs: number; pct: number } {
  let peak = -Infinity;
  let abs = 0;
  let pct = 0;
  for (const v of values) {
    peak = Math.max(peak, v);
    const dd = peak - v;
    if (dd > abs) abs = dd;
    if (peak > 0) pct = Math.max(pct, dd / peak);
  }
  return { abs, pct: pct * 100 };
}

function statsOf(trades: Trade[], values: number[]): SideStats {
  const pnls = trades.map((t) => t.pnl);
  const wins = pnls.filter((p) => p > 0);
  const losses = pnls.filter((p) => p < 0);
  const sum = (a: number[]) => a.reduce((x, y) => x + y, 0);
  const grossWin = sum(wins);
  const grossLoss = -sum(losses);
  const avgWin = wins.length ? grossWin / wins.length : null;
  const avgLoss = losses.length ? -grossLoss / losses.length : null;
  const dd = maxDrawdown(values);
  const durations = trades.map((t) => t.duration_s).filter((d) => d !== null && d !== undefined && Number.isFinite(d));
  return {
    trades: pnls.length,
    winning_trades: wins.length,
    losing_trades: losses.length,
    win_rate: pnls.length ? wins.length / pnls.length : null,
    profit_factor: grossLoss > 0 ? grossWin / grossLoss : null,
    profit_factor_infinite: grossLoss <= 0 && grossWin > 0,
    gross_win: grossWin,
    gross_loss: grossLoss,
    avg_win: avgWin,
    avg_loss: avgLoss,
    avg_win_loss_ratio: avgWin !== null && avgLoss !== null && avgLoss !== 0 ? avgWin / Math.abs(avgLoss) : null,
    net_pnl: sum(pnls),
    largest_win: wins.length ? Math.max(...wins) : null,
    largest_loss: losses.length ? Math.min(...losses) : null,
    avg_duration_s: durations.length ? sum(durations) / durations.length : null,
    max_drawdown: dd.abs,
    max_drawdown_pct: dd.pct,
    max_equity: Math.max(...values),
    final_equity: values[values.length - 1],
  };
}

function curveOf(trades: Trade[], startingBalance: number, startT: number, endT: number): { values: number[]; points: EquityPoint[] } {
  const values = [startingBalance];
  const steps = new Map<number, number>();
  let total = startingBalance;
  for (const t of trades) {
    total += t.pnl;
    values.push(total);
    steps.set(Math.floor(new Date(t.exit_time).getTime() / 1000), total);
  }
  const points: EquityPoint[] = [{ t: startT, v: startingBalance }];
  for (const t of [...steps.keys()].sort((a, b) => a - b)) {
    const v = steps.get(t) as number;
    if (t > points[points.length - 1].t) points.push({ t, v });
    else points[points.length - 1] = { t: points[points.length - 1].t, v };
  }
  if (endT > points[points.length - 1].t) points.push({ t: endT, v: points[points.length - 1].v });
  return { values, points };
}

/** Same result as the worker's `side_breakdown` (curves are not thinned). */
export function computeBySide(trades: Trade[], startingBalance: number, startT: number, endT: number): BySide {
  const ordered = [...trades].sort((a, b) => new Date(a.exit_time).getTime() - new Date(b.exit_time).getTime());
  const groups: Record<Side, Trade[]> = {
    all: ordered,
    long: ordered.filter((t) => t.side === "LONG"),
    short: ordered.filter((t) => t.side === "SHORT"),
  };
  const stats = {} as Record<Side, SideStats>;
  const curves = {} as Record<Side, EquityPoint[]>;
  for (const side of SIDES) {
    const { values, points } = curveOf(groups[side], startingBalance, startT, endT);
    stats[side] = statsOf(groups[side], values);
    curves[side] = points;
  }
  return { basis: "realised_at_close", stats, curves };
}

export type BySideSource = "stored" | "computed" | "unavailable";

/**
 * The per-side data of a result: the stored `by_side` (Patch D14 and later), else derived from the
 * stored trades when that list is complete (the API keeps at most 5000 trades, `summary.trades` is
 * the true count), else unavailable ("re-run the backtest").
 */
export function resolveBySide(result: Pick<BacktestResult, "by_side" | "trades" | "summary">): { by: BySide | null; source: BySideSource } {
  if (result.by_side && result.by_side.stats && result.by_side.curves) return { by: result.by_side, source: "stored" };
  const s = result.summary;
  const trades = result.trades ?? [];
  if (trades.length !== s.trades) return { by: null, source: "unavailable" };
  const start = Math.floor(new Date(s.period_start).getTime() / 1000);
  const end = Math.floor(new Date(s.period_end).getTime() / 1000);
  if (!Number.isFinite(start) || !Number.isFinite(end)) return { by: null, source: "unavailable" };
  return { by: computeBySide(trades, s.starting_balance, start, end), source: "computed" };
}

/**
 * Sample a step curve onto a time grid: at each grid time the last curve value with time <= t (the
 * first value before the curve starts). Keeps every chart series on the SAME timestamps (the chart
 * spaces the union of all series' times evenly), so the mark-to-market line is not warped.
 */
export function alignToGrid(curve: EquityPoint[], times: number[]): EquityPoint[] {
  if (curve.length === 0) return [];
  let i = 0;
  return times.map((t) => {
    while (i + 1 < curve.length && curve[i + 1].t <= t) i++;
    return { t, v: curve[i].v };
  });
}

/** Drawdown of a curve in percent below its running maximum (0 or negative), for the chart. */
export function drawdownPct(points: EquityPoint[]): EquityPoint[] {
  let peak = -Infinity;
  return points.map((p) => {
    peak = Math.max(peak, p.v);
    return { t: p.t, v: peak > 0 ? (p.v / peak - 1) * 100 : 0 };
  });
}

// ----- formatting

export function fmtProfitFactor(s: SideStats): string {
  if (s.trades === 0) return "—";
  if (s.profit_factor_infinite) return "∞";
  return s.profit_factor === null ? "—" : fmtNum(s.profit_factor, 2);
}

export function fmtWinRate(s: SideStats): string {
  return s.win_rate === null ? "—" : fmtPct(s.win_rate * 100, 1);
}

export function fmtRatio(v: number | null | undefined): string {
  return v === null || v === undefined || !Number.isFinite(v) ? "—" : fmtNum(v, 2);
}

/** "123.45 (4.20%)" */
export function fmtDrawdown(s: SideStats): string {
  return `${fmtNum(s.max_drawdown)} (${fmtPct(s.max_drawdown_pct, 2)})`;
}

export interface KpiRow {
  key: string;
  label: string;
  value: (s: SideStats) => string;
  /** colour class of the value: pos / neg / "" */
  tone?: (s: SideStats) => string;
}

const sign = (v: number | null) => (v === null || v === 0 ? "" : v > 0 ? "pos" : "neg");

export const KPI_ROWS: KpiRow[] = [
  { key: "trades", label: "Trades", value: (s) => String(s.trades) },
  { key: "win_rate", label: "Win rate", value: fmtWinRate },
  { key: "profit_factor", label: "Profit factor", value: fmtProfitFactor, tone: (s) => (s.profit_factor_infinite ? "pos" : s.profit_factor === null ? "" : s.profit_factor >= 1 ? "pos" : "neg") },
  { key: "avg_win", label: "Average win", value: (s) => fmtSigned(s.avg_win), tone: (s) => sign(s.avg_win) },
  { key: "avg_loss", label: "Average loss", value: (s) => fmtSigned(s.avg_loss), tone: (s) => sign(s.avg_loss) },
  { key: "ratio", label: "Avg win / avg loss", value: (s) => fmtRatio(s.avg_win_loss_ratio) },
  { key: "net_pnl", label: "Net PnL", value: (s) => fmtSigned(s.net_pnl), tone: (s) => sign(s.net_pnl) },
  { key: "max_dd", label: "Max drawdown", value: fmtDrawdown },
  { key: "max_equity", label: "Max equity", value: (s) => fmtNum(s.max_equity) },
  { key: "final_equity", label: "Final equity", value: (s) => fmtNum(s.final_equity) },
  { key: "largest_win", label: "Largest win", value: (s) => fmtSigned(s.largest_win), tone: (s) => sign(s.largest_win) },
  { key: "largest_loss", label: "Largest loss", value: (s) => fmtSigned(s.largest_loss), tone: (s) => sign(s.largest_loss) },
  { key: "avg_duration", label: "Avg trade duration", value: (s) => fmtDuration(s.avg_duration_s) },
];

/** Plain rows for export / comparison: label -> [all, long, short] */
export function kpiTable(by: BySide): { key: string; label: string; cells: string[] }[] {
  return KPI_ROWS.map((r) => ({ key: r.key, label: r.label, cells: SIDES.map((side) => r.value(by.stats[side])) }));
}
