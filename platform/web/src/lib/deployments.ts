// Patch 3.2: pure helpers for SEVERAL deployments of the same strategy (multi engine): the name each one carries
// ("<strategy> v<version> · <coins> · <short inputs>", the same text the API generates), grouping by strategy, the
// per-deployment unrealized P&L from the open positions of its strategy ids, and what "Deploy again with other
// settings" carries over from a running deployment.

import type { Deployment, InputSpec, RiskLimits } from "./types.ts";

export const LABEL_SEP = " · ";
export const LABEL_MAX = 120;
const MAX_COINS = 3;
const MAX_INPUTS = 4;

/** `BTCUSDT-LINEAR.BYBIT` -> `BTCUSDT` */
export function shortCoin(instrumentId: string): string {
  return instrumentId.split("-")[0].split(".")[0];
}

/** `5`, `0.01`, `30.5` (no trailing zeros, like Python's `:g` for the numbers a user types). */
function num(v: number): string {
  return String(Number(v.toPrecision(6)));
}

/** The inputs that differ from the declared defaults, "fast=5 slow=30" (at most 4, then "+N"); "" when none. */
export function changedInputsText(values: Record<string, number> | null | undefined, specs: InputSpec[] | undefined): string {
  if (!values) return "";
  const defaults = new Map((specs ?? []).map((s) => [s.name, s.default]));
  const changed = Object.entries(values)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .filter(([k, v]) => !defaults.has(k) || defaults.get(k) !== v);
  if (changed.length === 0) return "";
  const shown = changed.slice(0, MAX_INPUTS).map(([k, v]) => `${k}=${num(v)}`).join(" ");
  return changed.length > MAX_INPUTS ? `${shown} +${changed.length - MAX_INPUTS}` : shown;
}

/**
 * The generated deployment name. Mirrors `platform_api.deployments.default_label` so the wizard can show the name the
 * API will give when the user does not type one. `specs` known and every input at its default: "default inputs".
 */
export function defaultLabel(name: string, version: number | string, coins: string[], values: Record<string, number> | null | undefined, specs: InputSpec[] | undefined): string {
  const parts = [`${name} v${version}`];
  if (coins.length > 0) {
    const short = coins.map(shortCoin);
    parts.push(short.slice(0, MAX_COINS).join(", ") + (short.length > MAX_COINS ? ` +${short.length - MAX_COINS}` : ""));
  }
  if (values && Object.keys(values).length > 0) {
    const changed = changedInputsText(values, specs);
    if (changed) parts.push(changed);
    else if (specs && specs.length > 0) parts.push("default inputs");
  }
  return parts.join(LABEL_SEP).slice(0, LABEL_MAX);
}

/** The deployment's name: the user's / generated label, else strategy and version. */
export function deploymentLabel(d: Pick<Deployment, "label" | "strategy_name" | "strategy_version">): string {
  return d.label && d.label.trim() ? d.label : `${d.strategy_name} v${d.strategy_version}`;
}

/** "fast = 5 · slow = 30" of the values a deployment runs with ("" when it has none). */
export function inputsLine(values: Record<string, number> | undefined): string {
  return Object.entries(values ?? {}).map(([k, v]) => `${k} = ${num(v)}`).join(" · ");
}

export interface StrategyGroup {
  strategy_id: string;
  name: string;
  deployments: Deployment[];
}

/** Deployments grouped by strategy (first appearance keeps the order; inside a group the order is kept too). */
export function groupByStrategy(list: Deployment[]): StrategyGroup[] {
  const groups = new Map<string, StrategyGroup>();
  for (const d of list) {
    const g = groups.get(d.strategy_id);
    if (g) g.deployments.push(d);
    else groups.set(d.strategy_id, { strategy_id: d.strategy_id, name: d.strategy_name, deployments: [d] });
  }
  return [...groups.values()];
}

/** The Nautilus strategy ids a deployment runs under (one per coin; the single engine runs "GraphStrategy-NNN"). */
export function deploymentStrategyIds(d: Pick<Deployment, "nautilus_strategy_id" | "instances">): string[] {
  const ids = new Set<string>();
  if (d.nautilus_strategy_id) ids.add(d.nautilus_strategy_id);
  for (const i of d.instances ?? []) if (i.nautilus_strategy_id) ids.add(i.nautilus_strategy_id);
  return [...ids];
}

interface PnlPosition {
  strategy_id?: string;
  unrealized_pnl?: { amount: string; currency: string } | null;
}

export interface Pnl {
  /** open positions of this deployment's strategy ids */
  positions: number;
  /** summed per currency; empty when no open position reports a value */
  byCurrency: Record<string, number>;
}

/**
 * Unrealized P&L of one deployment, from the monitor's open positions of ITS strategy ids (one id per coin, so two
 * deployments of one strategy never share a position). Realized P&L per deployment needs the fills per strategy id:
 * roadmap item 4.4.
 */
export function deploymentPnl(d: Pick<Deployment, "nautilus_strategy_id" | "instances">, positions: PnlPosition[] | null | undefined): Pnl {
  const ids = new Set(deploymentStrategyIds(d));
  const out: Pnl = { positions: 0, byCurrency: {} };
  for (const p of positions ?? []) {
    if (!p.strategy_id || !ids.has(p.strategy_id)) continue;
    out.positions += 1;
    const amount = p.unrealized_pnl ? Number(p.unrealized_pnl.amount) : NaN;
    if (Number.isFinite(amount) && p.unrealized_pnl) out.byCurrency[p.unrealized_pnl.currency] = (out.byCurrency[p.unrealized_pnl.currency] ?? 0) + amount;
  }
  return out;
}

/** "+1.25 USDT" / "-0.4 USDT, ..." ; "flat" without open positions, "—" when none reports a value. */
export function pnlText(p: Pnl): string {
  if (p.positions === 0) return "flat";
  const parts = Object.entries(p.byCurrency).map(([c, v]) => `${v > 0 ? "+" : ""}${num(Math.round(v * 1e8) / 1e8)} ${c}`);
  return parts.length ? parts.join(", ") : "—";
}

/** What "Deploy again with other settings" prefills from a running deployment (the coin is left for the user). */
export interface AgainSeed {
  strategy_id: string;
  version: number;
  inputs: Record<string, number>;
  dry_run: boolean;
  risk: RiskLimits;
  sizing_leverage: number;
  label: string;
  /** the deployment it was copied from, for the side-by-side "running" column */
  from_id: string;
  from_label: string;
  /** changes on every click so the wizard re-applies it */
  nonce: number;
  /** Patch D62b ("Deploy to mainnet"): the wizard opens on the Target step with this node chosen, and the coins are copied too */
  target?: "mainnet";
  instruments?: string[];
  risk_by_instrument?: Record<string, { max_position_qty: number }>;
}

export function againSeed(d: Deployment, nonce: number): AgainSeed {
  return {
    strategy_id: d.strategy_id,
    version: d.strategy_version,
    inputs: { ...(d.inputs ?? {}) },
    dry_run: d.dry_run,
    risk: d.risk,
    sizing_leverage: d.sizing_leverage ?? 1,
    label: deploymentLabel(d),
    from_id: d.id,
    from_label: deploymentLabel(d),
    nonce,
  };
}

/**
 * Patch D62b: "Deploy to mainnet" from a demo deployment (running or stopped): the same strategy version, coin(s), inputs and
 * risk caps with the target Mainnet. It only prefills the wizard; nothing is sent until the owner presses Deploy. The sizing
 * leverage starts at 1 (a demo deployment sized with the paper account leverage, which has no meaning on the exchange) and
 * "dry-run" is copied as it was.
 */
export function promoteSeed(d: Deployment, nonce: number): AgainSeed {
  const coins = d.instruments && d.instruments.length > 0 ? [...d.instruments] : [d.instrument_id];
  return {
    ...againSeed(d, nonce),
    sizing_leverage: 1,
    target: "mainnet",
    instruments: coins,
    risk_by_instrument: d.risk_by_instrument ? { ...d.risk_by_instrument } : undefined,
  };
}

/** Whether a deployment of the same strategy and version is already active (to word the wizard's note). */
export function sameStrategyDeployed(active: Pick<Deployment, "strategy_id" | "strategy_version">[], strategyId: string, version: number | string): number {
  return active.filter((d) => d.strategy_id === strategyId && String(d.strategy_version) === String(version)).length;
}
