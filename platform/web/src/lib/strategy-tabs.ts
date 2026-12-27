// Patch D75: the sub-tabs of the Monitor, one per deployment of the node being viewed.
//
// A tab is keyed by the DEPLOYMENT id (it changes with every deploy) and is named "<strategy name> v<version>". Two tabs with
// the same name get the coins added ("BTC Trend v7 · BTCUSDT"); if they are still the same, the deployment's own
// name (its label) is used, and as a last resort a piece of the deployment id. The chosen tab is in the address (`?tab=<deployment
// id>`), so a reload and a shared link keep it; the address of the "All" tab has no `tab`.
//
// A strategy tab shows ONE deployment: `strategyTabFilter` is the filter that makes every Monitor panel show that deployment
// only (every Nautilus strategy id of it, whatever its coins), optionally narrowed to some of its coins. It is held in memory by the
// page; it is never written to the stored filter of the "All" tab.

import { deploymentLabel, deploymentStrategyIds, shortCoin } from "./deployments.ts";
import type { MonitorFilter } from "./monitor-filter.ts";
import { deploymentCoins } from "./multi-instrument.ts";
import { resolveLabel, type LabelMap } from "./strategy-labels.ts";
import type { Deployment } from "./types.ts";

export const TAB_PARAM = "tab";
export const ALL_TAB = "all";
const MAX_TAB_ID = 128;

export interface StrategyTab {
  /** the deployment id */
  id: string;
  title: string;
  deployment: Deployment;
}

/** "BTCUSDT" / "BTCUSDT, ETHUSDT" / "BTCUSDT, ETHUSDT, SOLUSDT +2" */
export function coinsText(d: Pick<Deployment, "instrument_id" | "instruments">): string {
  const short = deploymentCoins(d).map(shortCoin);
  return short.slice(0, 3).join(", ") + (short.length > 3 ? ` +${short.length - 3}` : "");
}

/**
 * The tabs of `deployments`, in the order given (the order of the Deployments panel). A title that two tabs share gets the coins
 * added to those tabs; a title that is still shared gets the deployment's name instead; then a piece of the id. Tabs with a
 * title of their own never change.
 */
export function strategyTabs(deployments: readonly Deployment[]): StrategyTab[] {
  const seen = new Set<string>();
  const unique = deployments.filter((d) => d && typeof d.id === "string" && d.id !== "" && !seen.has(d.id) && !!seen.add(d.id));
  // a deployment without a strategy name (an odd API answer) is named by its own label, else by a piece of its id
  const base = (d: Deployment) => (d.strategy_name ? (typeof d.strategy_version === "number" ? `${d.strategy_name} v${d.strategy_version}` : d.strategy_name) : d.label?.trim() ? d.label.trim() : `Deployment ${d.id.slice(0, 6)}`);
  const steps: ((d: Deployment) => string)[] = [base, (d) => `${base(d)} · ${coinsText(d)}`, (d) => deploymentLabel(d), (d) => `${deploymentLabel(d)} · ${d.id.slice(0, 6)}`];
  const level = new Map<string, number>(unique.map((d) => [d.id, 0]));
  for (let round = 0; round < steps.length - 1; round++) {
    const titles = new Map<string, Deployment[]>();
    for (const d of unique) {
      const t = steps[level.get(d.id) as number](d);
      titles.set(t, [...(titles.get(t) ?? []), d]);
    }
    let moved = false;
    for (const group of titles.values()) {
      if (group.length < 2) continue;
      for (const d of group) {
        level.set(d.id, Math.min(steps.length - 1, (level.get(d.id) as number) + 1));
        moved = true;
      }
    }
    if (!moved) break;
  }
  return unique.map((d) => ({ id: d.id, title: steps[level.get(d.id) as number](d), deployment: d }));
}

/** The tab a query string names (`?tab=<deployment id>`), or null for the "All" tab. */
export function parseTabQuery(search: string): string | null {
  const v = new URLSearchParams(search).get(TAB_PARAM);
  return v && v !== ALL_TAB && v.length <= MAX_TAB_ID ? v : null;
}

/** `search` with the tab set (the other parameters are kept exactly as they are; null removes it). Returns "" or "?...". */
export function tabToQuery(tab: string | null, search = ""): string {
  const raw = search.startsWith("?") ? search.slice(1) : search;
  const parts = raw.split("&").filter((part) => part !== "" && part !== TAB_PARAM && !part.startsWith(`${TAB_PARAM}=`));
  if (tab) parts.push(`${TAB_PARAM}=${encodeURIComponent(tab)}`);
  return parts.length ? `?${parts.join("&")}` : "";
}

/**
 * The filter that makes every panel show this deployment only; `coins` narrows it to some of its coins (empty = all of them).
 * A row is this deployment's when its deployment key is (a P&L row names its deployment; a position, order or event is
 * attributed through the label of its strategy id). A strategy id is listed itself only while no label names the deployment it
 * runs for: an id that another deployment has taken over must not let that deployment's rows into this tab.
 */
export function strategyTabFilter(d: Deployment, coins: readonly string[] = [], labels: LabelMap = {}): MonitorFilter {
  const mine = new Set(deploymentCoins(d));
  const unlabelled = deploymentStrategyIds(d).filter((id) => !resolveLabel(id, labels)?.deployment_id);
  return { strategies: [d.id, ...unlabelled], coins: coins.filter((c) => mine.has(c)) };
}

/** The coin a chart `slot` of a strategy layout means for this deployment: its n-th coin (0 = the first), undefined when it has no such coin. */
export const coinAtSlot = (d: Pick<Deployment, "instrument_id" | "instruments">, slot: number): string | undefined => deploymentCoins(d)[slot];
