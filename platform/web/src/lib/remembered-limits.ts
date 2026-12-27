// Patch D63: the size limits of the last mainnet deployment of a strategy are remembered by the API
// (`GET /api/deployments/remembered-limits`). The Deploy wizard asks once per strategy and coin set and fills the limit fields
// the owner has not typed in yet. Pure helpers only; the page does the request.

/** The answer of the API: nothing found, or the last mainnet deployment of the strategy on the first listed coin. */
export interface RememberedLimits {
  found: boolean;
  deployment_id?: string;
  created_at?: string;
  strategy_version?: number;
  environment?: string;
  risk?: {
    max_order_notional?: number | null;
    max_position_qty?: number | null;
    max_order_submit_rate?: string;
  };
  sizing_leverage?: number;
  /** the position cap of each requested coin that an earlier mainnet deployment of the strategy had */
  caps?: Record<string, number>;
}

/** The limit fields of the wizard (all texts, as typed). */
export interface LimitFields {
  maxNotional: string;
  maxQty: string;
  leverage: string;
  caps: Record<string, string>;
}

/** The names a "typed by the owner" set uses: `maxNotional`, `maxQty`, `leverage`, `cap:<instrument>`. */
export const capField = (coin: string): string => `cap:${coin}`;

const WHOLE_ID = /^[A-Z0-9]+-[A-Z]+\.[A-Z]+$/;

/** Whether a coin id is complete enough to ask about (a half-typed instrument is not). */
export function askableCoins(coins: string[]): boolean {
  return coins.length > 0 && coins.every((c) => WHOLE_ID.test(c));
}

/** One answer per strategy and coin set (the order of the coins does not matter except the first one, which the API uses). */
export function rememberedKey(strategyId: string, coins: string[]): string {
  return `${strategyId}|${coins.join(",")}`;
}

/** The request path (with the query) for a strategy and its coins. */
export function rememberedPath(strategyId: string, coins: string[]): string {
  const q = new URLSearchParams();
  q.set("strategy_id", strategyId);
  for (const c of coins) q.append("instrument_id", c);
  return `/deployments/remembered-limits?${q.toString()}`;
}

const pos = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v) && v > 0;
const text = (v: number): string => String(v);

/**
 * Which fields may be filled from a remembered answer, and with what. A field the owner typed in (`typed`) is never touched;
 * a value the API does not have leaves the field as it is. One coin fills the single position field, several coins fill each
 * coin's own cap. `leverage` is only filled when the form has that field (`hasLeverage`).
 */
export function fillableFields(
  rem: RememberedLimits | null | undefined,
  coins: string[],
  typed: ReadonlySet<string>,
  hasLeverage = true,
): { patch: Partial<Omit<LimitFields, "caps">> & { caps: Record<string, string> }; filled: string[] } {
  const patch: Partial<Omit<LimitFields, "caps">> & { caps: Record<string, string> } = { caps: {} };
  const filled: string[] = [];
  if (!rem || !rem.found || coins.length === 0) return { patch, filled };
  const risk = rem.risk ?? {};
  if (!typed.has("maxNotional") && pos(risk.max_order_notional)) {
    patch.maxNotional = text(risk.max_order_notional);
    filled.push("maxNotional");
  }
  if (hasLeverage && !typed.has("leverage") && pos(rem.sizing_leverage)) {
    patch.leverage = text(rem.sizing_leverage);
    filled.push("leverage");
  }
  const caps = rem.caps ?? {};
  if (coins.length === 1) {
    // only this coin's own cap: the head deployment's `risk.max_position_qty` can be another coin's units
    const cap = pos(caps[coins[0]]) ? caps[coins[0]] : null;
    if (!typed.has("maxQty") && pos(cap)) {
      patch.maxQty = text(cap);
      filled.push("maxQty");
    }
  } else {
    coins.forEach((c) => {
      const cap = pos(caps[c]) ? caps[c] : null;
      if (!typed.has(capField(c)) && pos(cap)) {
        patch.caps[c] = text(cap);
        filled.push(capField(c));
      }
    });
  }
  return { patch, filled };
}

/** "BTCUSDT" from "BTCUSDT-LINEAR.BYBIT". */
export const coinName = (id: string): string => id.split("-")[0];

/** The note shown next to the filled fields. */
export function rememberedNote(rem: RememberedLimits, coins: string[]): string {
  const day = (rem.created_at ?? "").slice(0, 10);
  const on = coins.map(coinName).join(", ");
  return `Filled in from your last mainnet deployment of this strategy on ${on}${day ? ` (${day})` : ""}. Change them if you want.`;
}
