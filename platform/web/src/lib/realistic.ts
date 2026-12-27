// Patch D64: the backtest mode (Fast / Realistic). Pure helpers (no React): the page default, the three slippage
// fields in basis points with their validation, the request fields, the mode of a stored job, the texts of the
// result and the label of the new "downloading_data" phase. Run with `npm test`.

import type { RealisticMeta } from "./types.ts";

export type BacktestMode = "fast" | "realistic";

/** The three slippage figures of a Realistic run, in basis points (1 bp = 0.01 %). */
export interface SlippageBps {
  candle_close: number;
  stop: number;
  target: number;
}

export type SlippageKey = keyof SlippageBps;
export type SlippageTexts = Record<SlippageKey, string>;

/** The page opens on Realistic. The API itself defaults to Fast when a request has no mode. */
export const DEFAULT_MODE: BacktestMode = "realistic";

export const DEFAULT_SLIPPAGE_TEXTS: SlippageTexts = { candle_close: "1", stop: "5", target: "0" };

export const BPS_HINT = "1 bp = 0.01 %";

/** Patch D66: how a resting limit order fills in a Realistic run. */
export type LimitFill = "through" | "touch";

/** The page opens with funding counted and limit orders that fill only when the price trades through them. */
export const DEFAULT_FUNDING = true;
export const DEFAULT_LIMIT_FILL: LimitFill = "through";

export const FUNDING_LABEL = "Funding payments";
export const LIMIT_LABEL = "Limit orders fill";
export const LIMIT_CHOICES: { value: LimitFill; label: string }[] = [
  { value: "through", label: "When the price trades through" },
  { value: "touch", label: "On touch" },
];

export const FUNDING_SENTENCE: Record<"on" | "off", string> = {
  on: "Perpetual contracts pay or receive funding every few hours. It is counted as a cost, from Bybit's funding history.",
  off: "Funding is not counted.",
};

export const LIMIT_SENTENCE: Record<LimitFill, string> = {
  through: "A resting limit order fills only when the price goes past it by one tick. A candle cannot show the queue, so a touch is not enough.",
  touch: "A resting limit order fills as soon as a candle touches its price. This is the kind of fill the earlier Realistic mode gave.",
};

/** The longest period a Realistic backtest holds (the mark price adds four prices a minute); the API says the same. */
export const MAX_REALISTIC_DAYS = 270;

/**
 * Why a period is too long for Realistic mode (shown as a form problem before Start), or null. Fast has no such limit.
 * `startIso` / `endIso` are ISO times; a bad or empty one is not this function's business.
 */
export function periodProblem(mode: BacktestMode, startIso: string, endIso: string): string | null {
  if (mode !== "realistic" || !startIso || !endIso) return null;
  const a = Date.parse(startIso);
  const b = Math.min(Date.parse(endIso), Date.now()); // as the API: an end in the future counts as now
  if (!Number.isFinite(a) || !Number.isFinite(b) || b <= a) return null;
  const days = Math.ceil((b - a) / 86400e3);
  if (days <= MAX_REALISTIC_DAYS) return null;
  return `Realistic mode holds at most ${MAX_REALISTIC_DAYS} days and this period is ${days}. Choose a shorter period (see "Last ${MAX_REALISTIC_DAYS} days"), or use Fast mode.`;
}

/** The start of the last `days` days before `endIso`, never before `notBeforeIso` (the catalog's first time). */
export function lastDaysStart(endIso: string, days: number, notBeforeIso?: string): string {
  const start = Date.parse(endIso) - days * 86400e3;
  const floor = notBeforeIso ? Date.parse(notBeforeIso) : Number.NEGATIVE_INFINITY;
  return new Date(Math.max(start, floor)).toISOString();
}

export const BPS_MIN = 0;
export const BPS_MAX = 100;

export const MODE_LABEL: Record<BacktestMode, string> = { fast: "Fast", realistic: "Realistic" };

export const MODE_SENTENCE: Record<BacktestMode, string> = {
  fast: "Stop loss and take profit fill at their price the moment a candle touches it. Quickest.",
  realistic:
    "Stop loss and take profit follow the Bybit mark price, as the live node does, and orders fill a little against you. Slower, and it downloads mark price data the first time.",
};

/** The three fields in the order they are shown. */
export const SLIPPAGE_FIELDS: { key: SlippageKey; label: string }[] = [
  { key: "candle_close", label: "Orders at candle close" },
  { key: "stop", label: "Stop exits" },
  { key: "target", label: "Target exits" },
];

const NUMBER = /^-?(\d+\.?\d*|\.\d+)$/;

/** Message for one typed value, or null when it is fine. A blank or non-numeric text is a mistake, never 0. */
export function slippageProblem(key: SlippageKey, text: string): string | null {
  const label = SLIPPAGE_FIELDS.find((f) => f.key === key)?.label ?? key;
  const t = text.trim();
  if (!NUMBER.test(t)) return `${label} must be a number from ${BPS_MIN} to ${BPS_MAX}.`;
  const n = Number(t);
  if (n < 0) return key === "target" ? `${label} cannot be negative. A target exit never fills better than its price.` : `${label} cannot be negative.`;
  if (n > BPS_MAX) return `${label} cannot be more than ${BPS_MAX} basis points.`;
  return null;
}

/** The numbers of the three fields (null when any value is bad) and the message per bad field. */
export function checkSlippage(texts: SlippageTexts): { values: SlippageBps | null; errors: Partial<Record<SlippageKey, string>> } {
  const errors: Partial<Record<SlippageKey, string>> = {};
  for (const f of SLIPPAGE_FIELDS) {
    const p = slippageProblem(f.key, texts[f.key]);
    if (p) errors[f.key] = p;
  }
  if (Object.keys(errors).length > 0) return { values: null, errors };
  return { values: { candle_close: Number(texts.candle_close.trim()), stop: Number(texts.stop.trim()), target: Number(texts.target.trim()) }, errors };
}

/**
 * The mode fields of the request body of `POST /backtests` (and its pre-flight): `mode` always, `slippage_bps` for
 * Realistic only. Null when Realistic is chosen and a value is bad (the form blocks Start before this is used).
 */
export function modeFields(
  mode: BacktestMode,
  texts: SlippageTexts,
  switches?: { funding: boolean; limitFill: LimitFill },
): { mode: BacktestMode; slippage_bps?: SlippageBps; funding?: boolean; limit_fill?: LimitFill } | null {
  if (mode === "fast") return { mode: "fast" };
  const { values } = checkSlippage(texts);
  // Patch D66: the two switches are sent for Realistic only (a Fast request carries neither)
  if (!values) return null;
  return switches ? { mode: "realistic", slippage_bps: values, funding: switches.funding, limit_fill: switches.limitFill } : { mode: "realistic", slippage_bps: values };
}

/** The mode of a stored job or result; a missing or unknown value is Fast (runs stored before D64). */
export function modeOf(x: { mode?: unknown } | null | undefined): BacktestMode {
  return x?.mode === "realistic" ? "realistic" : "fast";
}

export function modeLabel(mode: BacktestMode): string {
  return MODE_LABEL[mode];
}

function isBps(v: unknown): v is SlippageBps {
  const o = v as Record<string, unknown> | null | undefined;
  return !!o && typeof o === "object" && ["candle_close", "stop", "target"].every((k) => typeof o[k] === "number" && Number.isFinite(o[k] as number));
}

/** "Slippage used: candle close 1 bp, stop 5 bp, target 0 bp"; null for Fast or when the figures are missing. */
export function slippageSentence(bps: unknown): string | null {
  if (!isBps(bps)) return null;
  return `Slippage used: candle close ${bps.candle_close} bp, stop ${bps.stop} bp, target ${bps.target} bp`;
}

function count(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
}

/** One short line per fact of a Realistic result (the exits judged on the mark price and the gaps); empty for Fast. */
export function realisticLines(meta: RealisticMeta | null | undefined): string[] {
  if (!meta || typeof meta !== "object") return [];
  const out: string[] = [];
  const unfilled = count(meta.limit_touched_unfilled);
  if (unfilled !== null && unfilled > 0) out.push(`${plural(unfilled, "limit order", "limit orders")} touched by the price but not filled`);
  const stops = count(meta.stop_entries);
  if (stops !== null && stops > 0) out.push(`${plural(stops, "stop entry", "stop entries")} priced with the stop slippage`);
  const onMark = count(meta.exits_on_mark);
  if (onMark !== null) out.push(`${plural(onMark, "exit", "exits")} judged on the mark price`);
  const gapped = count(meta.gap_exits);
  if (gapped !== null && gapped > 0) out.push(`${plural(gapped, "stop exit", "stop exits")} priced from the mark price after a gap`);
  const noLevel = count(meta.exits_without_level);
  if (noLevel !== null && noLevel > 0) out.push(`${plural(noLevel, "exit", "exits")} without a known stop or target level`);
  const onCandle = count(meta.candle_exits);
  if (onCandle !== null && onCandle > 0) out.push(`${plural(onCandle, "exit", "exits")} decided on the candle`);
  const holes = count(meta.mark_holes);
  if (holes !== null && holes > 0) {
    const mins = count(meta.mark_hole_minutes);
    out.push(`${plural(holes, "gap", "gaps")} in the mark price data${mins !== null ? ` (${plural(mins, "minute", "minutes")})` : ""}`);
  }
  return out;
}

/**
 * The funding line of a Realistic result: what was counted (total and number of payments), or that funding was not
 * counted. Null when funding was never asked for (or the result has no funding block: a Fast run, an older backtester).
 */
export function fundingSentence(meta: RealisticMeta | null | undefined): string | null {
  const f = meta?.funding;
  if (!f || typeof f !== "object" || f.requested !== true) return null;
  if (f.applied !== true) return "Funding was asked for but not counted in this result";
  const total = count(f.total);
  const payments = count(f.payments) ?? 0;
  const sign = total !== null && total > 0 ? "+" : "";
  const amount = total === null ? "" : ` ${sign}${total.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} USDT in all`;
  return `Funding counted: ${plural(payments, "payment", "payments")},${amount}`.replace(/,$/, "");
}

/** The result's mode: `meta.mode` first, then the job's, Fast when neither says. */
export function resultMode(result: { meta?: { mode?: unknown }; job?: { mode?: unknown } } | null | undefined): BacktestMode {
  if (result?.meta?.mode === "realistic" || result?.meta?.mode === "fast") return result.meta.mode;
  return modeOf(result?.job);
}

/** The result warnings that belong to Realistic runs. */
export const REALISTIC_WARNING_CODES = [
  "mark_data_holes",
  "exit_level_unknown",
  "stop_gap_exits",
  "realistic_custom_code",
  "realistic_sub_minute",
  "guarded_series_holes",
  "funding_not_counted",
  "funding_not_applied",
  "funding_mark_missing",
  "limit_touched_unfilled",
  "backtester_older",
  // Patch D80: refused orders, a position left open after refused closing orders, an account below zero (any mode)
  "orders_refused",
  "open_position_close_refused",
  "equity_below_zero",
];

export function realisticWarnings<T extends { code: string }>(warnings: T[] | undefined): T[] {
  return (warnings ?? []).filter((w) => REALISTIC_WARNING_CODES.includes(w.code));
}

/** The label under the stepper while a job downloads its data: "Downloading mark price and candle data 37 %". */
export function downloadingLabel(job: { phase: string; progress: number }): string | null {
  if (job.phase !== "downloading_data") return null;
  const p = Number.isFinite(job.progress) ? Math.max(0, Math.min(1, job.progress)) : 0;
  return `Downloading mark price and candle data ${Math.round(p * 100)} %`;
}

/** Whether a catalog series is the mark price series (never a strategy series). A missing price type is LAST. */
export function isMarkSeries(b: { price_type?: string | null } | null | undefined): boolean {
  return b?.price_type === "MARK";
}

export const MARK_LABEL_FALLBACK = "Mark price (used by Realistic backtests, not a strategy series)";

/** The text shown for a MARK catalog row: the API's label, or the built-in one. */
export function markLabel(b: { label?: string | null }): string {
  return typeof b.label === "string" && b.label.trim() ? b.label : MARK_LABEL_FALLBACK;
}
