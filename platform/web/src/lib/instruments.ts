// Helpers of the instrument picker (Patch 1.2): query building, selection rules, formatting.
// Pure functions, unit tested in instruments.test.ts.

import type { Product } from "./types.ts";

export const PRODUCTS: Product[] = ["LINEAR", "SPOT", "INVERSE"];
export const STATUS_CHOICES = [
  { value: "Trading", label: "Trading" },
  { value: "Delisted", label: "Delisted" },
  { value: "", label: "Any status" },
];
export const TURNOVER_CHOICES = [
  { value: 0, label: "Any turnover" },
  { value: 100_000, label: "≥ 100 K" },
  { value: 1_000_000, label: "≥ 1 M" },
  { value: 10_000_000, label: "≥ 10 M" },
  { value: 100_000_000, label: "≥ 100 M" },
];
export const PAGE_SIZE = 100;
export const INSTRUMENT_ID_RE = /^[A-Z0-9]{2,20}-(SPOT|LINEAR|INVERSE)\.BYBIT$/;
export const SYMBOL_RE = /^[A-Z0-9]{2,20}$/;

export interface PickerFilters {
  q: string;
  product: Product | "";
  quote: string;
  status: string;
  minTurnover: number;
  favoritesOnly: boolean;
}

export const DEFAULT_FILTERS: PickerFilters = { q: "", product: "", quote: "", status: "Trading", minTurnover: 0, favoritesOnly: false };

/** Query string of GET /api/instruments for the filters (empty filters are left out). */
export function instrumentsQuery(f: PickerFilters, limit = PAGE_SIZE): string {
  const p = new URLSearchParams();
  if (f.q.trim()) p.set("q", f.q.trim());
  if (f.product) p.set("product", f.product);
  if (f.quote) p.set("quote", f.quote);
  if (f.status) p.set("status", f.status);
  if (f.minTurnover > 0) p.set("min_turnover", String(f.minTurnover));
  if (f.favoritesOnly) p.set("favorites", "true");
  p.set("limit", String(limit));
  return p.toString();
}

/** Compact 24 h turnover: 1.2 K / 3.4 M / 5.6 B (quote currency). */
export function fmtTurnover(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v) || v <= 0) return "—";
  const units: [number, string][] = [[1e9, "B"], [1e6, "M"], [1e3, "K"]];
  for (const [size, tag] of units) if (v >= size) return `${(v / size).toFixed(v / size >= 100 ? 0 : 1)} ${tag}`;
  return v.toFixed(0);
}

/** Toggle `id` in a selection. Single mode replaces; multi mode respects the cap (unchanged when full). */
export function toggleSelection(selected: string[], id: string, mode: "single" | "multi", max = Infinity): string[] {
  if (mode === "single") return [id];
  if (selected.includes(id)) return selected.filter((x) => x !== id);
  return selected.length >= max ? selected : [...selected, id];
}

export function symbolOf(instrumentId: string): string {
  return instrumentId.split("-")[0] ?? instrumentId;
}

export function idOf(symbol: string, product: Product): string {
  return `${symbol}-${product}.BYBIT`;
}

export function sameSet(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((x) => b.includes(x));
}

/** A typed value the picker may offer as a custom entry: a full id, or a bare symbol with a locked product. */
export function customCandidate(q: string, lockProduct: Product | null): string | null {
  const t = q.trim().toUpperCase();
  if (INSTRUMENT_ID_RE.test(t)) return t;
  if (lockProduct && SYMBOL_RE.test(t)) return idOf(t, lockProduct);
  return null;
}
