// Patch 4.4: the Monitor's strategy / coin filter, as pure functions.
//
// Two multi-select filters, "All" (nothing selected) by default:
//   * strategies: DEPLOYMENTS. An option is a deployment key: the label's deployment id (the instances of a multi-coin
//     deployment share it), else the Nautilus strategy id itself. The option text is the D20 / 3.2 label ("EMA v3 · BTCUSDT
//     · fast=5", or "SOL Momentum v7").
//   * coins: instrument ids.
// The choice lives in the URL query (?strategy=a,b&coin=X,Y; shareable) and in localStorage (per browser). The URL wins
// when it names a filter. Pinned coins keep their chart visible whatever the coin filter says.

import { splitInstrument } from "./format.ts";
import { readMigrated } from "./storage-migrate.ts";
import { labelText, resolveLabel, type LabelMap } from "./strategy-labels.ts";

export interface MonitorFilter {
  /** deployment keys; empty = all */
  strategies: string[];
  /** instrument ids; empty = all */
  coins: string[];
}

/**
 * Patch D75: what a Monitor block may count. "account": today's Monitor (a filtered block also shows a few lines that are not
 * filtered: the whole session, all earlier sessions). "strategy": a strategy tab: nothing but that strategy's own figures.
 */
export type PanelScope = "account" | "strategy";

export const NO_FILTER: MonitorFilter = { strategies: [], coins: [] };
export const FILTER_STORAGE_KEY = "zevs.monitor.filter.v1";
export const PINNED_STORAGE_KEY = "zevs.monitor.pinned.v1";
/** the names before patch D67b: read once, copied to the new key, removed (see storage-migrate.ts) */
export const OLD_FILTER_STORAGE_KEY = "nautilus.monitor.filter.v1";
export const OLD_PINNED_STORAGE_KEY = "nautilus.monitor.pinned.v1";
const MAX_ITEMS = 50;
const MAX_LEN = 128;

export const isFiltering = (f: MonitorFilter): boolean => f.strategies.length > 0 || f.coins.length > 0;

function cleanList(v: unknown): string[] {
  if (!Array.isArray(v)) return [];
  const out: string[] = [];
  for (const x of v) {
    if (typeof x === "string" && x.length > 0 && x.length <= MAX_LEN && !out.includes(x)) out.push(x);
    if (out.length >= MAX_ITEMS) break;
  }
  return out;
}

/** A filter from untrusted data (a stored value, a query); unknown shapes give "all". */
export function cleanFilter(v: unknown): MonitorFilter {
  if (typeof v !== "object" || v === null) return NO_FILTER;
  const o = v as Record<string, unknown>;
  return { strategies: cleanList(o.strategies), coins: cleanList(o.coins) };
}

function listParam(params: URLSearchParams, name: string): string[] {
  const out: string[] = [];
  for (const raw of params.getAll(name)) for (const part of raw.split(",")) if (part) out.push(part);
  return cleanList(out);
}

/** The filter a query string names (`?strategy=...&coin=...`), or null when it names none. */
export function parseFilterQuery(search: string): MonitorFilter | null {
  const params = new URLSearchParams(search);
  if (!params.has("strategy") && !params.has("coin")) return null;
  return { strategies: listParam(params, "strategy"), coins: listParam(params, "coin") };
}

/** `search` with the filter set (other parameters are kept; an empty filter removes both). Returns "" or "?...". */
export function filterToQuery(f: MonitorFilter, search = ""): string {
  const params = new URLSearchParams(search);
  params.delete("strategy");
  params.delete("coin");
  // commas stay literal, so the address reads ?strategy=a,b
  const rest = params.toString();
  const parts = [rest, f.strategies.length ? `strategy=${f.strategies.map(encodeURIComponent).join(",")}` : "", f.coins.length ? `coin=${f.coins.map(encodeURIComponent).join(",")}` : ""].filter(Boolean);
  return parts.length ? `?${parts.join("&")}` : "";
}

export interface KeyValueStore {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export function loadStoredFilter(store: KeyValueStore | null): MonitorFilter | null {
  if (!store) return null;
  try {
    const raw = readMigrated(store, FILTER_STORAGE_KEY, OLD_FILTER_STORAGE_KEY);
    return raw ? cleanFilter(JSON.parse(raw)) : null;
  } catch {
    return null;
  }
}

export function saveFilter(store: KeyValueStore | null, f: MonitorFilter): void {
  try {
    store?.setItem(FILTER_STORAGE_KEY, JSON.stringify(f));
  } catch {
    // storage full or blocked: the URL still carries the choice
  }
}

export function loadPinned(store: KeyValueStore | null): string[] {
  if (!store) return [];
  try {
    const raw = readMigrated(store, PINNED_STORAGE_KEY, OLD_PINNED_STORAGE_KEY);
    return raw ? cleanList(JSON.parse(raw)) : [];
  } catch {
    return [];
  }
}

export function savePinned(store: KeyValueStore | null, pinned: string[]): void {
  try {
    store?.setItem(PINNED_STORAGE_KEY, JSON.stringify(pinned));
  } catch {
    // ignore
  }
}

/** Toggle a value in a list (kept in first-selected order). */
export function toggle(list: string[], value: string): string[] {
  return list.includes(value) ? list.filter((x) => x !== value) : [...list, value];
}

// ------------------------------------------------------------------------------------------------ matching

/** The deployment key of a strategy id (see `deploymentKey` in strategy-pnl.ts; kept here so the filter stands alone). */
export function strategyKey(id: string, labels: LabelMap): string {
  return resolveLabel(id, labels)?.deployment_id ?? id;
}

export function matchesStrategy(f: MonitorFilter, strategyId: string | null | undefined, labels: LabelMap, rowDeploymentId?: string | null): boolean {
  if (f.strategies.length === 0) return true;
  if (!strategyId) return false;
  const key = rowDeploymentId ?? resolveLabel(strategyId, labels)?.deployment_id ?? strategyId;
  return f.strategies.includes(key) || f.strategies.includes(strategyId);
}

export function matchesCoin(f: MonitorFilter, instrumentId: string | null | undefined): boolean {
  if (f.coins.length === 0) return true;
  return !!instrumentId && f.coins.includes(instrumentId);
}

/** A row with a strategy id and an instrument (position, order, event, P&L instance): both filters apply. */
export function matches(f: MonitorFilter, row: { strategy_id?: string | null; instrument_id?: string | null }, labels: LabelMap, rowDeploymentId?: string | null): boolean {
  return matchesStrategy(f, row.strategy_id, labels, rowDeploymentId) && matchesCoin(f, row.instrument_id);
}

/** A chart card is shown when no coin is selected, its coin is selected, or it is pinned. */
export function chartVisible(f: MonitorFilter, pinned: string[], instrumentId: string): boolean {
  return f.coins.length === 0 || f.coins.includes(instrumentId) || pinned.includes(instrumentId);
}

/** A deployment (platform row) passes when its id or one of its strategy ids is selected and one of its coins is. */
export function matchesDeployment(f: MonitorFilter, d: { id: string; nautilus_strategy_id?: string; instrument_id: string; instruments?: string[]; instances?: { nautilus_strategy_id?: string }[] }, labels: LabelMap): boolean {
  if (f.strategies.length > 0) {
    const ids = [d.nautilus_strategy_id, ...(d.instances ?? []).map((i) => i.nautilus_strategy_id)].filter((x): x is string => !!x);
    const keys = new Set([d.id, ...ids.map((id) => strategyKey(id, labels))]);
    if (!f.strategies.some((s) => keys.has(s))) return false;
  }
  if (f.coins.length > 0) {
    const coins = d.instruments && d.instruments.length > 0 ? d.instruments : [d.instrument_id];
    if (!coins.some((c) => f.coins.includes(c))) return false;
  }
  return true;
}

// ------------------------------------------------------------------------------------------------ options

export interface FilterOption {
  value: string;
  label: string;
  title: string;
  /** selected but not present any more (a stopped strategy, a coin without data) */
  missing?: boolean;
}

/** The strategy options: one per deployment key among the ids the Monitor has seen, named by the D20 / 3.2 labels. */
export function strategyOptions(ids: Iterable<string>, labels: LabelMap, selected: string[] = [], extra: FilterOption[] = []): FilterOption[] {
  const byKey = new Map<string, string[]>();
  for (const id of ids) {
    if (!id) continue;
    const key = strategyKey(id, labels);
    const list = byKey.get(key);
    if (list) list.push(id);
    else byKey.set(key, [id]);
  }
  const out: FilterOption[] = [];
  for (const [key, list] of byKey) {
    const label = resolveLabel(list[0], labels);
    out.push({ value: key, label: label ? labelText(label) : list[0], title: `${list.join(", ")}${key !== list[0] ? ` · deployment ${key}` : ""}` });
  }
  // deployments that only the P&L table knows (a finished one whose strategy id another deployment reuses)
  for (const e of extra) if (!byKey.has(e.value)) out.push(e);
  for (const s of selected) if (!byKey.has(s) && !extra.some((e) => e.value === s)) out.push({ value: s, label: s, title: "not seen on the monitor now", missing: true });
  return out.sort((a, b) => a.label.localeCompare(b.label) || a.value.localeCompare(b.value));
}

/** The coin options: the instruments the Monitor knows (positions, orders, P&L rows, deployments) plus the selected ones. */
export function coinOptions(instruments: Iterable<string>, selected: string[] = []): FilterOption[] {
  const known = new Set<string>();
  for (const i of instruments) if (i) known.add(i);
  const out: FilterOption[] = [...known].map((i) => {
    const [symbol, product] = splitInstrument(i);
    return { value: i, label: product ? `${symbol} ${product}` : symbol, title: i };
  });
  for (const s of selected) if (!known.has(s)) out.push({ value: s, label: splitInstrument(s)[0], title: `${s} (no data now)`, missing: true });
  return out.sort((a, b) => a.label.localeCompare(b.label));
}

/** "All", "2 selected" or the single option's name, for the button. */
export function summaryText(selected: string[], options: FilterOption[]): string {
  if (selected.length === 0) return "All";
  if (selected.length === 1) return options.find((o) => o.value === selected[0])?.label ?? selected[0];
  return `${selected.length} selected`;
}
