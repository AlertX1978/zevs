// Patch D4: leverage that sizes positions ("% of equity" = % of equity x leverage). Pure helpers for the
// deploy wizard (field validation, confirm-dialog wording) and the backtest results. No React.

import type { SizingSummary } from "./types.ts";

export const MAX_SIZING_LEVERAGE = 100;

/** Parsed leverage field: a number in 1..100, or an error message. Empty input means the default 1x. */
export function parseLeverage(text: string): { value: number; error: null } | { value: null; error: string } {
  const t = text.trim();
  if (t === "") return { value: 1, error: null };
  if (!/^\d+(\.\d+)?$/.test(t)) return { value: null, error: "Leverage (sizing) must be a number." };
  const n = Number(t);
  if (!Number.isFinite(n)) return { value: null, error: "Leverage (sizing) must be a number." };
  if (n < 1 || n > MAX_SIZING_LEVERAGE) return { value: null, error: `Leverage (sizing) must be between 1 and ${MAX_SIZING_LEVERAGE}.` };
  return { value: n, error: null };
}

const num = (v: number, digits = 2) => Number(v.toFixed(digits)).toString();

/** `1% of equity x 10 = 10% of equity` for the position-size nodes that use a percentage. */
export function describeEffectiveSize(s: SizingSummary): string[] {
  const out: string[] = [];
  for (const row of s.sizes) {
    if (row.mode === "percent_equity") {
      out.push(`${num(row.value)}% of equity × ${num(s.leverage)} = ${num(row.value * s.leverage)}% of equity per entry`);
    } else {
      out.push(`fixed ${num(row.value, 8)} (leverage does not change a fixed quantity)`);
    }
  }
  return out;
}

/** Margin line of one row: an amount when the balance is known, else a share of equity. */
export function describeMargin(s: SizingSummary, i: number): string {
  const row = s.sizes[i];
  if (!row) return "";
  if (row.notional !== null && row.margin !== null) {
    const caveat = s.paper ? "" : ` if Bybit's leverage for the symbol is ${num(s.leverage)}×; a lower Bybit leverage locks more`;
    return `≈ ${num(row.notional)} USDT notional, ≈ ${num(row.margin)} USDT initial margin${caveat}${row.capped_by ? ` (capped by ${row.capped_by === "max_position" ? "max position" : "max order notional"})` : ""}`;
  }
  if (row.margin_percent !== null) {
    if (s.paper) return `initial margin ≈ ${num(row.margin_percent, 3)}% of equity (catalog margin rate ${num(s.margin_rate, 4)})`;
    return `initial margin ≈ ${num(row.margin_percent, 3)}% of equity if Bybit's leverage for the symbol is ${num(s.leverage)}× (catalog margin rate ${num(s.margin_rate, 4)}); a lower Bybit leverage locks more`;
  }
  return "";
}

export const EXCHANGE_LEVERAGE_NOTE =
  "Bybit's own leverage setting for this symbol must be at least this value. The platform never changes exchange settings.";
