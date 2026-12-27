// Patch D75: the figures of the Monitor's KPI cards (the whole account) and of the figures line of a strategy tab, as pure
// functions. Nothing here is stored: every number is worked out from what the Monitor service sends.
//
// Account cards (`kpiOf`), from the equity summary:
//   Equity   now = the latest equity; max = the peak of the series.
//   P&L      now = equity now - starting equity; max = peak - starting equity; both also as a percent of the starting equity.
//   Drawdown now = the fall below the peak (percent from the Monitor, amount = equity now - peak); max = the deepest fall so far.
// Starting equity = the equity of the first sample of the series (the Monitor service sends it as `start_equity`). A figure
// whose inputs are missing (no sample yet, an older Monitor service) is null, and the card shows "—", never 0 or NaN.
//
// Strategy figures (`strategyFigures`), from the P&L rows of one deployment: P&L now = the sum of its rows' totals; the best
// P&L and the falls come from the Monitor service (`deployment_risk`, else the one row of a single-coin deployment).

import { deploymentStrategyIds, shortCoin } from "./deployments.ts";
import type { EquitySummary } from "./equity.ts";
import { deploymentCoins } from "./multi-instrument.ts";
import type { PnlRisk, PnlRow, PnlTable } from "./strategy-pnl.ts";
import type { Deployment } from "./types.ts";

export interface Kpi {
  currency: string | null;
  equityNow: number | null;
  equityMax: number | null;
  startEquity: number | null;
  pnlNow: number | null;
  pnlNowPct: number | null;
  pnlMax: number | null;
  pnlMaxPct: number | null;
  /** at or below 0: how far equity is below its peak */
  ddNowAmount: number | null;
  ddNowPct: number | null;
  ddMaxAmount: number | null;
  ddMaxPct: number | null;
  /** epoch s: when the series these figures cover began (null when not known) */
  since: number | null;
}

const fin = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const num = (v: unknown): number | null => (fin(v) ? v : null);

/** Round away float noise so a flat account does not read "-0.00". */
const clean = (v: number | null): number | null => (v === null ? null : Math.abs(v) < 1e-9 ? 0 : v);

const EMPTY: Kpi = { currency: null, equityNow: null, equityMax: null, startEquity: null, pnlNow: null, pnlNowPct: null, pnlMax: null, pnlMaxPct: null, ddNowAmount: null, ddNowPct: null, ddMaxAmount: null, ddMaxPct: null, since: null };

export function kpiOf(s: EquitySummary | null | undefined): Kpi {
  if (!s || !fin(s.equity)) return EMPTY; // no sample yet: nothing is known, nothing is shown as 0
  const equity = s.equity;
  const peak = num(s.peak);
  const start = num(s.start_equity);
  const base = start !== null && start > 0 ? start : null;
  const pnlNow = start === null ? null : equity - start;
  const pnlMax = start === null || peak === null ? null : peak - start;
  const ddNowAmount = peak === null ? null : Math.min(0, equity - peak);
  const ddNowPct = num(s.drawdown_pct) ?? (peak !== null && peak > 0 ? Math.min(0, (equity / peak - 1) * 100) : null);
  const deepest = num(s.max_drawdown_amount);
  return {
    currency: s.currency,
    equityNow: equity,
    equityMax: peak,
    startEquity: start,
    pnlNow: clean(pnlNow),
    pnlNowPct: pnlNow === null || base === null ? null : clean((pnlNow / base) * 100),
    pnlMax: clean(pnlMax),
    pnlMaxPct: pnlMax === null || base === null ? null : clean((pnlMax / base) * 100),
    ddNowAmount: clean(ddNowAmount),
    ddNowPct: clean(ddNowPct),
    ddMaxAmount: deepest === null ? null : clean(-deepest),
    ddMaxPct: num(s.max_drawdown_pct) === null ? null : clean(Math.min(0, s.max_drawdown_pct)),
    since: num(s.started_at),
  };
}

/** "10,055.50" (no unit; the card shows the currency once). "—" for a missing number. */
export function fmtMoney(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/** "+55.50" / "-44.50" / "0.00": always signed except zero. */
export function fmtSignedMoney(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return (v > 0 ? "+" : "") + fmtMoney(v);
}

/** "+0.56%" / "-1.98%" / "0.00%". */
export function fmtSignedPct(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(2)}%`;
}

/** The tooltip on the Mainnet cards: deposits and withdrawals move the figures. */
export const MAINNET_KPI_NOTE = "On Mainnet the figures follow the account balance, so a deposit or a withdrawal moves them like a profit or a loss.";

// ------------------------------------------------------------------------------------------------ strategy figures

export interface StrategyFigures {
  currency: string | null;
  coins: string;
  /** the P&L rows of this deployment the figures are worked out from (0: nothing traded yet) */
  rows: number;
  pnlNow: number | null;
  /** the best P&L the deployment has shown (never below 0 once it has traded) */
  pnlMax: number | null;
  ddNowAmount: number | null;
  ddNowPct: number | null;
  ddMaxAmount: number | null;
  ddMaxPct: number | null;
  trades: number | null;
  winRate: number | null;
  state: { label: string; kind: "ok" | "warn" | "bad" | "info" };
}

/** The rows of the P&L table that belong to a deployment (the instances of a multi-coin deployment, the row of a redeploy by its own id). */
export function rowsOfDeployment(rows: readonly PnlRow[], d: Pick<Deployment, "id" | "nautilus_strategy_id" | "instances">): PnlRow[] {
  const ids = new Set(deploymentStrategyIds(d));
  return rows.filter((r) => (r.deployment_id ? r.deployment_id === d.id : ids.has(r.strategy_id)));
}

/** "running" / "stopped" / what the node says (starting, paused, ...). */
export function deploymentRunState(d: Pick<Deployment, "state" | "node_state" | "deployment_state" | "paused_restart">): StrategyFigures["state"] {
  if (d.state !== "active") return { label: "stopped", kind: "warn" };
  if (d.paused_restart || d.node_state === "paused_restart" || d.deployment_state === "paused_restart") return { label: "paused", kind: "bad" };
  if (d.node_state === "loaded" || d.deployment_state === "running") return { label: "running", kind: "ok" };
  if (d.node_state === "error") return { label: "refused", kind: "bad" };
  return { label: d.node_state ?? d.deployment_state ?? "waiting", kind: "warn" };
}

const sum = (xs: (number | null)[]): number | null => (xs.length > 0 && xs.every((x) => x !== null) ? (xs as number[]).reduce((a, b) => a + b, 0) : null);

export function strategyFigures(d: Deployment, table: PnlTable | null): StrategyFigures {
  const rows = table ? rowsOfDeployment(table.strategies, d) : [];
  const ccy = table?.currency ?? rows.flatMap((r) => Object.keys(r.currencies))[0] ?? null;
  const base = { coins: deploymentCoins(d).map(shortCoin).join(", "), state: deploymentRunState(d), currency: ccy, rows: rows.length };
  if (!table || rows.length === 0 || ccy === null) {
    return { ...base, pnlNow: null, pnlMax: null, ddNowAmount: null, ddNowPct: null, ddMaxAmount: null, ddMaxPct: null, trades: table && rows.length === 0 ? 0 : null, winRate: null };
  }
  const trades = rows.reduce((n, r) => n + r.trades, 0);
  const wins = rows.reduce((n, r) => n + r.wins, 0);
  const risk: PnlRisk | undefined = table.deploymentRisk?.[d.id]?.[ccy] ?? (rows.length === 1 ? rows[0].risk?.[ccy] : undefined);
  return {
    ...base,
    pnlNow: clean(sum(rows.map((r) => (r.currencies[ccy] ? r.currencies[ccy].total : 0)))),
    pnlMax: risk ? clean(risk.peak) : null,
    ddNowAmount: risk ? clean(-risk.drawdown) : null,
    ddNowPct: risk && risk.drawdown_pct !== null ? clean(-risk.drawdown_pct) : null,
    ddMaxAmount: risk ? clean(-risk.max_drawdown) : null,
    ddMaxPct: risk && risk.max_drawdown_pct !== null ? clean(-risk.max_drawdown_pct) : null,
    trades,
    winRate: trades > 0 ? wins / trades : null,
  };
}
