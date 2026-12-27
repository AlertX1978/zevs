// Patch D65: a deployment against a backtest of its own period. Pure helpers (no React): the shapes of
// `GET /api/deployments/{id}/comparison`, who can be compared, the texts of the page and the slippage numbers
// the Backtest page prefills from a coin's stored setting. Run with `npm test`.

export type ComparisonState = "none" | "preparing" | "running" | "failed" | "ready";

/** The three slippage kinds, in the order they are shown. */
export const KINDS = ["candle_close", "stop", "target"] as const;
export type Kind = (typeof KINDS)[number];

export const KIND_LABEL: Record<Kind, string> = {
  candle_close: "Entries (at the candle close)",
  stop: "Stop exits",
  target: "Target exits",
};

export type Bps = Record<Kind, number>;

export interface StoredSlippage extends Bps {
  counts?: Partial<Record<Kind, number>>;
  matched?: number | null;
  measured_at?: string | null;
  deployment_id?: string | null;
  measured_kinds?: Kind[];
  /** how many of the samples of each kind took the live exit kind from the backtest (Patch D65a) */
  assumed?: Partial<Record<Kind, number>>;
}

export interface KindStats {
  count: number;
  mean: number | null;
  median: number | null;
  min: number | null;
  max: number | null;
  /** stop and target only: exits left out of the measurement (trailing stops, mixed exits, exits without a level) */
  left_out?: { trailing?: number; mixed?: number; no_level?: number; no_live_reason?: number; assumed_too_far?: number };
  /** samples whose live exit had no recorded reason, so the kind was taken from the backtest exit (Patch D65a) */
  assumed?: number;
}

export interface PairRow {
  side: "LONG" | "SHORT";
  entry_time_live: string | null;
  entry_time_backtest: string | null;
  entry_diff_s: number;
  entry_price_live: number;
  entry_price_backtest: number;
  entry_diff_bps: number;
  exit_time_live: string | null;
  exit_time_backtest: string | null;
  exit_diff_s: number;
  exit_price_live: number;
  exit_price_backtest: number;
  exit_diff_bps: number;
  exit_kind_live: string;
  exit_kind_backtest: string;
  exit_reason_live: string | null;
  exit_reason_backtest: string | null;
  return_pct_live: number;
  return_pct_backtest: number;
  return_diff_pct: number;
  qty_live: number | null;
  qty_backtest: number | null;
  sizes_differ: boolean;
  pnl_live: number | null;
  pnl_backtest: number | null;
  ended_differently: boolean;
  why: string[];
  /** the live exit had no recorded reason and its kind was taken from the backtest exit (Patch D65a) */
  exit_kind_live_assumed?: boolean;
}

export interface OnlyRow {
  side: "LONG" | "SHORT";
  entry_time: string | null;
  entry_price: number;
  exit_time: string | null;
  exit_price: number;
  exit_kind: string;
  exit_reason: string | null;
  return_pct: number;
  qty: number | null;
  pnl: number | null;
}

export interface Totals {
  trades: number;
  wins: number;
  win_rate: number | null;
  sum_return_pct: number;
  net_usdt: number | null;
  pnl_missing: number;
}

export interface Report {
  tolerance: { entry_s: number; exit_min: number; size_pct: number };
  counts: {
    live: number;
    backtest: number;
    matched: number;
    ended_differently: number;
    only_live: number;
    only_backtest: number;
    sizes_differ: number;
    pairs_listed: number;
    pairs_left_out: number;
    only_live_listed: number;
    only_live_left_out: number;
    only_backtest_listed: number;
    only_backtest_left_out: number;
  };
  pairs: PairRow[];
  only_live: OnlyRow[];
  only_backtest: OnlyRow[];
  totals: { live: Totals | null; backtest: Totals };
  slippage: {
    kinds: Record<Kind, KindStats>;
    min_fills: number;
    ready: Kind[];
    can_save: boolean;
    stored: StoredSlippage | null;
    would_store: (Bps & { counts: Record<Kind, number>; measured_kinds: Kind[] }) | null;
  };
  notes: string[];
  /** Patch D66: whether funding was counted in the comparison backtest (what it applied, not what was asked) */
  funding?: { asked: boolean; counted: boolean; total: number | null; note: string };
  live: { available: boolean; message: string | null; known_from: string | null; sessions: { sid: string; started_at: string | null; ended_at: string | null; end_reason: string | null }[] };
  backtest_link: string;
}

export interface ComparisonView {
  state: ComparisonState;
  message: string;
  eligible: boolean;
  problem: string | null;
  instrument_id: string;
  instruments: string[];
  deployment: { id: string; label: string; strategy_name: string; strategy_version: number; node: string; state: string; created_at: number; stopped_at: number | null };
  backtest?: { id: string; state: string; phase: string; progress: number; error: string | null; slippage_bps: Bps | null; slippage_source: string | null };
  period?: { start: string | null; end: string | null; limited_to_days: number | null; deployment_running: boolean; starting_balance: number | null; balance_source: string };
  stored_slippage: StoredSlippage | null;
  default_slippage: Bps;
  min_fills: number;
  report?: Report;
}

/** Whether a deployment placed orders, so it has trades to compare (a dry run, log-only or flatten-only one has none). */
export function canCompare(d: { places_orders: boolean; dry_run: boolean; flatten_only?: boolean }): boolean {
  return d.places_orders && !d.dry_run && !d.flatten_only;
}

/** The page of one deployment's comparison; `coin` picks one coin of a deployment with several. */
export function compareHref(deploymentId: string, coin?: string | null): string {
  const q = new URLSearchParams({ deployment: deploymentId });
  if (coin) q.set("coin", coin);
  return `/compare?${q.toString()}`;
}

export function isBusy(state: ComparisonState | undefined): boolean {
  return state === "preparing" || state === "running";
}

export const STATE_LABEL: Record<ComparisonState, string> = {
  none: "Not run yet",
  preparing: "Preparing data",
  running: "Running the backtest",
  failed: "Failed",
  ready: "Ready",
};

const KIND_TEXT: Record<string, string> = {
  stop_loss: "stop loss",
  take_profit: "take profit",
  trailing_stop: "trailing stop",
  break_even: "break-even stop",
  signal: "strategy exit",
  unknown: "not known",
};

export function exitKindText(kind: string): string {
  return KIND_TEXT[kind] ?? kind;
}

/** Basis points with a sign and one decimal: "+1.2 bp". A missing value is a dash. */
export function fmtBp(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(1)} bp`;
}

/** A time gap in seconds: "+3 s", "-2.5 min". */
export function fmtGap(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  const sign = seconds > 0 ? "+" : seconds < 0 ? "-" : "";
  const abs = Math.abs(seconds);
  return abs < 120 ? `${sign}${Math.round(abs)} s` : `${sign}${(abs / 60).toFixed(1)} min`;
}

/** "3 trailing stops, 1 mixed exit are not measured", or "" when every exit of the kind was measured. */
export function leftOutText(stats: KindStats | undefined): string {
  const l = stats?.left_out;
  if (!l) return "";
  const parts: string[] = [];
  if (l.trailing) parts.push(`${l.trailing} trailing stop${l.trailing === 1 ? "" : "s"}`);
  if (l.mixed) parts.push(`${l.mixed} exit${l.mixed === 1 ? "" : "s"} closed in orders of different kinds`);
  if (l.no_level) parts.push(`${l.no_level} exit${l.no_level === 1 ? "" : "s"} without a known level`);
  if (l.no_live_reason) parts.push(`${l.no_live_reason} exit${l.no_live_reason === 1 ? "" : "s"} with no recorded live reason and more than 60 seconds from the backtest exit`);
  if (l.assumed_too_far) parts.push(`${l.assumed_too_far} exit${l.assumed_too_far === 1 ? "" : "s"} with no recorded live reason and a price more than 25 basis points from the backtest's price`);
  return parts.length ? `${parts.join(", ")} not measured` : "";
}

/** "5 assumed" for a kind whose samples took the live exit kind from the backtest, or "" when none did. */
export function assumedText(stats: KindStats | undefined): string {
  const n = stats?.assumed ?? 0;
  return n > 0 ? `${n} assumed` : "";
}

/** The sentence under the measured slippage table: why the button is off, or what it stores. */
export function slippageHint(view: ComparisonView): string {
  const slip = view.report?.slippage;
  if (!slip) return "";
  if (!view.report?.live.available) return "Live trades cannot be read now, so nothing can be measured.";
  if (!slip.can_save) return `A kind needs at least ${slip.min_fills} matched fills before its number can be stored.`;
  const w = slip.would_store;
  if (!w) return "";
  const kept = KINDS.filter((k) => !w.measured_kinds.includes(k)).map((k) => KIND_LABEL[k].toLowerCase());
  const base = `Stores entries ${w.candle_close} bp, stop exits ${w.stop} bp, target exits ${w.target} bp.`;
  return kept.length ? `${base} Kinds with too few fills (${kept.join(", ")}) keep their current number.` : base;
}

/** "Measured from 12 live trades on 2026-10-01", or null when the numbers are not the stored ones any more. */
export function measuredNote(stored: StoredSlippage | null | undefined, texts: Record<Kind, string>): string | null {
  if (!stored) return null;
  const same = KINDS.every((k) => Number(texts[k]) === stored[k]);
  if (!same) return null;
  const n = stored.matched ?? Math.max(0, ...KINDS.map((k) => stored.counts?.[k] ?? 0));
  const date = stored.measured_at ? stored.measured_at.slice(0, 10) : "an earlier date";
  return `Measured from ${n} live trade${n === 1 ? "" : "s"} on ${date}`;
}

/** The texts of the three slippage fields for a stored setting. */
export function textsOf(bps: Bps): Record<Kind, string> {
  return { candle_close: String(bps.candle_close), stop: String(bps.stop), target: String(bps.target) };
}

export const SOURCE_LABEL: Record<string, string> = { default: "default numbers", measured: "measured from live trades", given: "numbers given in the request" };
