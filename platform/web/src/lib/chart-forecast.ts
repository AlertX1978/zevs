// Patch 5.4: Kronos "ghost candles" on the Monitor charts and the forecast panel - the pure logic.
//
// `GET /api/forecast/chart` answers, for a coin and a candle interval of 1 minute or more, with the predicted candles
// that follow the LAST CLOSED real candle (the forecast is anchored to it and made from closed candles only), or with a
// state: the forecaster is busy (live strategies come first), the newest candle is not there yet, too few candles. This
// file parses that answer (untrusted), builds what the chart draws, and the texts / timings of the panel. No network here.

import type { Candle } from "./candles.ts";
import type { TeleBar, TeleMeta } from "./telemetry.ts";

/** the intervals a forecast makes sense for: closed candles of 1 minute and up (second candles have no history to forecast from) */
export const FORECAST_INTERVAL_SECONDS: Record<string, number> = {
  "1-MINUTE": 60,
  "3-MINUTE": 180,
  "5-MINUTE": 300,
  "15-MINUTE": 900,
  "30-MINUTE": 1800,
  "1-HOUR": 3600,
  "4-HOUR": 14400,
  "1-DAY": 86400,
};
/** what the chart asks for (the server's defaults; the page never sends other values) */
export const FORECAST_DEFAULTS = { lookback: 256, horizon: 20, samples: 1 } as const;
/** the most ghost candles drawn (the server allows 256) */
export const MAX_GHOST_CANDLES = 256;
/** a poll waits at most this long after a ready answer (the next closed bar usually comes first) */
export const MAX_WAIT_S = 600;
/** seconds after a bar closed before the page asks for the next forecast (the candle must be stored first) */
export const BAR_GRACE_S = 3;
export const MIN_WAIT_S = 3;

export const canForecast = (interval: string): boolean => interval in FORECAST_INTERVAL_SECONDS;

export interface ForecastSummary {
  close: number;
  high: number;
  low: number;
  spread: number | null;
  base_close: number;
  pct: number;
  high_pct: number;
  low_pct: number;
}

export interface ForecastModel {
  name: string;
  revision: string;
  tokenizer: string;
  kronos_commit: string;
  torch: string;
  code_version: string;
}

export interface BandPoint {
  t: number;
  p10: number;
  p50: number;
  p90: number;
}

export interface ForecastReady {
  state: "ready";
  instrument_id: string;
  interval: string;
  interval_seconds: number;
  lookback: number;
  horizon: number;
  samples: number;
  seed: number;
  cached: boolean;
  server_time: number;
  /** the last closed bar the forecast was made on: its open time, close time and close price */
  anchor: { t: number; closed_at: number; close: number };
  candles: Candle[];
  band: BandPoint[] | null;
  summary: ForecastSummary;
  model: ForecastModel;
  elapsed_ms: number | null;
  computed_at: number | null;
}

export type WaitState = "busy" | "waiting_for_candles" | "insufficient_data";

export interface ForecastWait {
  state: WaitState;
  interval_seconds: number;
  reason: string;
  message: string;
  retry_after: number | null;
  lookback: number;
}

export type ChartForecast = ForecastReady | ForecastWait;

export type ForecastResult =
  | { kind: "ok"; forecast: ChartForecast }
  /** the forecaster is off / unreachable (HTTP 503 `forecaster_unavailable`): no ghost candles */
  | { kind: "unavailable"; message: string }
  | { kind: "error"; message: string };

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const text = (v: unknown, max = 300): string => (typeof v === "string" ? v.slice(0, max) : "");
const numOrNull = (v: unknown): number | null => (finite(v) ? v : null);

function candleOf(v: unknown): Candle | null {
  if (!isObj(v)) return null;
  const { t, o, h, l, c, v: vol } = v;
  if (!finite(t) || !finite(o) || !finite(h) || !finite(l) || !finite(c)) return null;
  return { t, o, h, l, c, v: finite(vol) ? vol : 0 };
}

/** Parse an answer of `GET /api/forecast/chart` (HTTP 200); null when it is not one. Never throws. */
export function parseChartForecast(v: unknown): ChartForecast | null {
  if (!isObj(v)) return null;
  const step = v.interval_seconds;
  if (!finite(step) || step <= 0) return null;
  const state = v.state;
  if (state === "busy" || state === "waiting_for_candles" || state === "insufficient_data") {
    return {
      state,
      interval_seconds: step,
      reason: text(v.reason, 60),
      message: text(v.message),
      retry_after: numOrNull(v.retry_after),
      lookback: finite(v.lookback) ? v.lookback : FORECAST_DEFAULTS.lookback,
    };
  }
  if (state !== "ready") return null;
  const anchor = v.anchor;
  const summary = v.summary;
  const model = v.model;
  if (!isObj(anchor) || !isObj(summary) || !isObj(model) || !Array.isArray(v.candles)) return null;
  if (!finite(anchor.t) || !finite(anchor.closed_at) || !finite(anchor.close)) return null;
  const candles = v.candles.slice(0, MAX_GHOST_CANDLES).map(candleOf);
  if (candles.length === 0 || candles.some((c) => c === null)) return null;
  const sum = ["close", "high", "low", "base_close", "pct", "high_pct", "low_pct"] as const;
  if (!sum.every((k) => finite(summary[k]))) return null;
  let band: BandPoint[] | null = null;
  if (Array.isArray(v.band)) {
    band = [];
    for (const p of v.band.slice(0, MAX_GHOST_CANDLES)) {
      if (!isObj(p) || !finite(p.t) || !finite(p.p10) || !finite(p.p50) || !finite(p.p90)) return null;
      band.push({ t: p.t, p10: p.p10, p50: p.p50, p90: p.p90 });
    }
  }
  return {
    state: "ready",
    instrument_id: text(v.instrument_id, 80),
    interval: text(v.interval, 20),
    interval_seconds: step,
    lookback: finite(v.lookback) ? v.lookback : FORECAST_DEFAULTS.lookback,
    horizon: finite(v.horizon) ? v.horizon : candles.length,
    samples: finite(v.samples) ? v.samples : 1,
    seed: finite(v.seed) ? v.seed : 0,
    cached: v.cached === true,
    server_time: finite(v.server_time) ? v.server_time : 0,
    anchor: { t: anchor.t, closed_at: anchor.closed_at, close: anchor.close },
    candles: candles as Candle[],
    band,
    summary: {
      close: summary.close as number,
      high: summary.high as number,
      low: summary.low as number,
      spread: numOrNull(summary.spread),
      base_close: summary.base_close as number,
      pct: summary.pct as number,
      high_pct: summary.high_pct as number,
      low_pct: summary.low_pct as number,
    },
    model: {
      name: text(model.name, 80),
      revision: text(model.revision, 20),
      tokenizer: text(model.tokenizer, 80),
      kronos_commit: text(model.kronos_commit, 20),
      torch: text(model.torch, 30),
      code_version: text(model.code_version, 20),
    },
    elapsed_ms: numOrNull(v.elapsed_ms),
    computed_at: numOrNull(v.computed_at),
  };
}

// ---- what the chart draws -----------------------------------------------------------------------

export interface GhostData {
  /** open time of the last closed bar the forecast was made on */
  anchorT: number;
  /** the predicted candles, ascending, every one AFTER the anchor and one bar apart */
  candles: { time: number; open: number; high: number; low: number; close: number }[];
  /** p10 / p90 of the predicted closes (samples >= 2), same times; null without */
  band: { lower: { time: number; value: number }[]; upper: { time: number; value: number }[] } | null;
}

/**
 * The ghost series of a forecast. Times are re-derived from the anchor and the bar length (anchor + k x bar), so they are
 * always after the last closed real candle and exactly one bar apart, whatever the answer held. `lastRealT` (open time
 * of the newest real closed candle on the chart): predicted candles at or before it are left out, a ghost never sits on
 * a real candle.
 */
export function ghostFrom(f: ForecastReady, lastRealT: number | null = null): GhostData {
  const step = f.interval_seconds;
  const floor = Math.max(f.anchor.t, lastRealT ?? f.anchor.t);
  const candles: GhostData["candles"] = [];
  f.candles.slice(0, MAX_GHOST_CANDLES).forEach((c, i) => {
    const time = f.anchor.t + step * (i + 1);
    if (time <= floor) return;
    candles.push({ time, open: c.o, high: Math.max(c.h, c.o, c.c), low: Math.min(c.l, c.o, c.c), close: c.c });
  });
  let band: GhostData["band"] = null;
  if (f.band && f.band.length > 0) {
    const lower: { time: number; value: number }[] = [];
    const upper: { time: number; value: number }[] = [];
    f.band.forEach((p, i) => {
      const time = f.anchor.t + step * (i + 1);
      if (time <= floor) return;
      lower.push({ time, value: Math.min(p.p10, p.p90) });
      upper.push({ time, value: Math.max(p.p10, p.p90) });
    });
    if (lower.length > 0) band = { lower, upper };
  }
  return { anchorT: f.anchor.t, candles, band };
}

// ---- staleness and timing -----------------------------------------------------------------------

/** Closed bars since the forecast's anchor: 0 = the anchor is the newest closed bar. */
export function barsBehind(f: ForecastReady, nowS: number): number {
  const newest = Math.floor(nowS / f.interval_seconds) - 1;
  return Math.max(0, newest - Math.floor(f.anchor.t / f.interval_seconds));
}

export function stalenessText(f: ForecastReady, nowS: number): string {
  const n = barsBehind(f, nowS);
  if (n === 0) return "current: made on the newest closed candle";
  return `${n} closed candle${n === 1 ? "" : "s"} behind: a newer forecast is being fetched`;
}

/** Seconds until the page should ask again. */
export function nextPollSeconds(result: ForecastResult | null, nowS: number): number {
  if (!result || result.kind === "unavailable" || result.kind === "error") return 30;
  const f = result.forecast;
  if (f.state !== "ready") return f.state === "insufficient_data" ? 60 : Math.max(MIN_WAIT_S, f.retry_after ?? 5);
  if (barsBehind(f, nowS) > 0) return 5; // a newer bar has closed: its forecast is due
  const nextClose = (Math.floor(nowS / f.interval_seconds) + 1) * f.interval_seconds;
  return Math.min(MAX_WAIT_S, Math.max(MIN_WAIT_S, nextClose + BAR_GRACE_S - nowS));
}

// ---- panel texts --------------------------------------------------------------------------------

export function fmtForecastPrice(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const a = Math.abs(v);
  const digits = a >= 1000 ? 2 : a >= 10 ? 3 : a >= 1 ? 4 : 6;
  return v.toFixed(digits);
}

export function fmtPctSigned(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(Math.abs(v) < 1 ? 3 : 2)}%`;
}

export function paramsText(f: ForecastReady): string {
  return `lookback ${f.lookback} · horizon ${f.horizon} · samples ${f.samples} · seed ${f.seed}`;
}

export function modelText(m: ForecastModel): string {
  return `${m.name || "unknown model"}${m.revision ? ` @ ${m.revision}` : ""}`;
}

export function waitText(f: ForecastWait): string {
  if (f.state === "busy") {
    const why = f.reason === "live_priority" ? "a deployed Kronos strategy is asking for its forecast" : f.reason === "forecaster_busy" ? "the forecaster is busy" : "another forecast is being computed";
    return `Waiting: ${why}. Live strategies come first; this chart retries by itself.`;
  }
  if (f.state === "waiting_for_candles") return "Waiting for the newest closed candle to be stored; retrying.";
  return f.message || `Fewer than ${f.lookback} consecutive closed candles are available for this coin.`;
}

// ---- the strategy's own forecast (4.2 telemetry) ---------------------------------------------------

export interface StrategyForecastRow {
  /** the block's index in the strategy ("5" of "5.close") */
  index: string;
  label: string;
  close: number | null;
  high: number | null;
  low: number | null;
  pct: number | null;
  spread: number | null;
  /** True / false from the block's `fresh` output; null: no value */
  fresh: boolean | null;
}

/**
 * The Kronos blocks of a strategy and their latest outputs, from the strategy's telemetry (the block table `meta` and
 * the latest evaluated `bar`). Empty for a strategy without Kronos blocks.
 */
export function strategyForecastRows(meta: TeleMeta | null, bar: TeleBar | null): StrategyForecastRow[] {
  if (!meta) return [];
  const rows = new Map<string, StrategyForecastRow>();
  for (const b of meta.b) {
    if (b.n !== "kronos_forecast") continue;
    const dot = b.k.indexOf(".");
    const index = dot < 0 ? b.k : b.k.slice(0, dot);
    // the block table labels an output "Kronos forecast (128,10) Predicted close": keep the block part
    const m = /^(.*?\))\s/.exec(b.l);
    if (!rows.has(index)) rows.set(index, { index, label: m ? m[1] : "Kronos forecast", close: null, high: null, low: null, pct: null, spread: null, fresh: null });
  }
  const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
  for (const row of rows.values()) {
    const x = bar?.x ?? {};
    row.close = num(x[`${row.index}.close`]);
    row.high = num(x[`${row.index}.high`]);
    row.low = num(x[`${row.index}.low`]);
    row.pct = num(x[`${row.index}.pct`]);
    row.spread = num(x[`${row.index}.spread`]);
    const fresh = x[`${row.index}.fresh`];
    row.fresh = typeof fresh === "boolean" ? fresh : null;
  }
  return [...rows.values()];
}
