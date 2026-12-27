// Pure logic of the Kronos forecast block (Patch 5.3): the Settings card (whole-number "every N bars" per
// interval, the PUT body), the backtest pre-flight summary (per block, estimated time), the two refusals
// of the API, the job phase label and the result meta line. No React and no network, so `npm test`
// covers it directly.

import type { ForecastBlock, ForecastCandles, ForecastDoc, ForecastEngine, ForecastTimeframe, ForecastInfo, ForecasterStatus, KronosInfoRow, KronosMeta } from "./types";

/** Catalog id of the Kronos block, and the sentence the Inspector adds for it. */
export const KRONOS_NODE_ID = "kronos_forecast";
export const KRONOS_INSPECTOR_NOTE =
  "Needs the forecaster service, which starts with the lab by itself. A forecast made at the close of bar t uses bars up to t and is usable from bar t+1; with no forecast the outputs have no value, except fresh, which is false (so a rule on not fresh is true then). On a Bars block with several timeframes, wire it to any port: it forecasts from the candles of that port's own timeframe.";

/** Patch D73: the forecaster starts with the lab; there is no command to run. */
export const FORECASTER_STARTS_WITH_LAB = "The forecaster starts with the lab by itself.";

/** Warning code of the pre-flight that holds a run back, and the two refusal codes. */
export const KRONOS_WARN_CODE = "kronos_many_forecasts";
export const KRONOS_TOO_MANY = "kronos_too_many_forecasts";
/** Patch D79: the size limit (one backtest carries at most so many forecasts, stored or not); KRONOS_TOO_MANY is the compute limit (forecasts still to compute) */
export const KRONOS_TOO_LARGE = "kronos_backtest_too_large";
export const KRONOS_UNAVAILABLE = "forecaster_unavailable";

// ------------------------------------------------------------------ settings card

/** "5-SECOND" -> "5 seconds", "1-MINUTE" -> "1 minute", "4-HOUR" -> "4 hours"; unknown text is returned as it is. */
export function intervalLabel(interval: string): string {
  const m = /^(\d+)-(SECOND|MINUTE|HOUR|DAY)$/.exec(interval);
  if (!m) return interval;
  const n = Number(m[1]);
  return `${n} ${m[2].toLowerCase()}${n === 1 ? "" : "s"}`;
}

export interface EveryNCheck {
  /** the parsed whole number, null while invalid */
  value: number | null;
  message: string | null;
}

/** Whole number from `min` to `max` (digits only, no sign, no decimals, no exponent). */
export function checkEveryN(text: string, min: number, max: number): EveryNCheck {
  const t = text.trim();
  if (t === "") return { value: null, message: "Enter a whole number." };
  if (!/^\d+$/.test(t)) return { value: null, message: "Must be a whole number (digits only)." };
  const n = Number(t);
  if (!Number.isSafeInteger(n)) return { value: null, message: `Must be between ${min} and ${max}.` };
  if (n < min) return { value: null, message: `Minimum is ${min}.` };
  if (n > max) return { value: null, message: `Maximum is ${max}.` };
  return { value: n, message: null };
}

/** What the inputs show for the stored document: the effective value of every interval, as text. */
export function draftFromDoc(doc: ForecastDoc): Record<string, string> {
  const out: Record<string, string> = {};
  for (const i of doc.intervals) out[i] = String(doc.every_n[i] ?? doc.defaults[i] ?? "");
  return out;
}

/** The built-in defaults, as text (the "Reset to defaults" button). */
export function defaultsDraft(doc: ForecastDoc): Record<string, string> {
  const out: Record<string, string> = {};
  for (const i of doc.intervals) out[i] = String(doc.defaults[i] ?? "");
  return out;
}

/** Interval -> message for every invalid input of the draft (an empty map = valid). */
export function draftProblems(doc: ForecastDoc, draft: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = {};
  for (const i of doc.intervals) {
    const c = checkEveryN(draft[i] ?? "", doc.min, doc.max);
    if (c.message) out[i] = c.message;
  }
  return out;
}

/** True when the draft differs from the stored values (compared as numbers; an invalid input counts as changed). */
export function isDraftDirty(doc: ForecastDoc, draft: Record<string, string>): boolean {
  return doc.intervals.some((i) => {
    const c = checkEveryN(draft[i] ?? "", doc.min, doc.max);
    return c.value === null || c.value !== (doc.every_n[i] ?? doc.defaults[i]);
  });
}

/** True when the interval's value in the draft is a valid number other than the built-in default. */
export function differsFromDefault(doc: ForecastDoc, interval: string, text: string): boolean {
  const c = checkEveryN(text, doc.min, doc.max);
  return c.value !== null && c.value !== doc.defaults[interval];
}

/** Body of PUT /api/settings/forecast: the full set of values wanted; null while any input is invalid. */
export function buildPutBody(doc: ForecastDoc, draft: Record<string, string>): { every_n: Record<string, number> } | null {
  const every_n: Record<string, number> = {};
  for (const i of doc.intervals) {
    const c = checkEveryN(draft[i] ?? "", doc.min, doc.max);
    if (c.value === null) return null;
    every_n[i] = c.value;
  }
  return { every_n };
}

/** The status line of the forecaster: kind for the badge, headline and the detail (message, model). */
export function describeForecaster(f: ForecasterStatus | undefined | null): { kind: "ok" | "warn" | "neutral"; headline: string; detail: string | null; model: string | null } {
  if (!f) return { kind: "neutral", headline: "Forecaster status unknown", detail: null, model: null };
  if (!f.configured) {
    return { kind: "neutral", headline: "Forecaster not configured", detail: f.message || FORECASTER_STARTS_WITH_LAB, model: null };
  }
  if (f.reachable) return { kind: "ok", headline: "Forecaster reachable", detail: f.message || null, model: f.model ?? null };
  return { kind: "warn", headline: "Forecaster not reachable", detail: f.message || null, model: f.model ?? null };
}

/**
 * Patch D61: the engine line of the Settings card: the sentence the API wrote ("Forecast engine: fast (version ...)")
 * and how many stored forecasts belong to this engine and to others. Null for an API older than D61.
 */
export function describeEngine(e: ForecastEngine | undefined | null): { headline: string; detail: string | null } | null {
  if (!e || !e.text) return null;
  const parts: string[] = [];
  if (e.label) parts.push(`${count(e.stored_current)} stored forecasts belong to this engine`);
  if (e.stored_other > 0) parts.push(`${count(e.stored_other)} belong to other engines (kept, not used)`);
  if (e.changed_from) parts.push(`the engine changed from ${e.changed_from}`);
  return { headline: e.text, detail: parts.length ? `${parts.join("; ")}.` : null };
}

/** True when the API answered 404 (an API older than this patch has no such endpoint). */
export function isEndpointMissing(e: unknown): boolean {
  return typeof e === "object" && e !== null && (e as { status?: unknown }).status === 404;
}

// ------------------------------------------------------------------ pre-flight summary

/** Duration for people: "< 1 min", "42 s", "42 min", "1 h 12 min", "2 h"; "unknown" without a finite number. */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return "unknown";
  if (seconds < 60) return seconds < 1 ? "< 1 min" : `${Math.round(seconds)} s`;
  const totalMin = Math.round(seconds / 60);
  if (totalMin < 60) return `${totalMin} min`;
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  return m === 0 ? `${h} h` : `${h} h ${m} min`;
}

export function isForecastInfo(v: unknown): v is ForecastInfo {
  if (typeof v !== "object" || v === null) return false;
  const o = v as Record<string, unknown>;
  return Array.isArray(o.blocks) && typeof o.forecasts === "number";
}

/** Where the block's N comes from. */
export function everySourceText(b: Pick<ForecastBlock, "every_n" | "every_source">): string {
  return b.every_source === "settings" ? `${b.every_n} bars (Settings default)` : `${b.every_n} bars (set on the block)`;
}

function count(n: number): string {
  return Math.round(n).toLocaleString("en-US");
}

/** One line per block for the pre-flight panel (a block of an additional timeframe names it: "Block kr (1-HOUR): ..."). */
export function blockLine(b: ForecastBlock): string {
  const secs = b.seconds_each_source === "measured" ? "measured" : "estimated";
  const tf = b.interval ? ` (${b.interval})` : "";
  return `Block ${b.node_id}${tf}: every ${everySourceText(b)}; ${count(b.forecasts)} forecasts (${count(b.cached)} cached, ${count(b.missing)} to compute); ${b.seconds_each.toFixed(2)} s each (${secs})`;
}

/** A time per forecast for a sentence: "0.38 s", "8 min", "less than 0.01 s". */
function eachText(seconds: number): string {
  if (seconds < 0.01) return "less than 0.01 s";
  return seconds < 60 ? `${seconds.toFixed(2)} s` : formatDuration(seconds);
}

/** Patch D69: one sentence when the saved time per forecast of a block looked wrong and was not used, else null. */
export function ignoredCostLine(b: ForecastBlock): string | null {
  const v = b.seconds_measured_ignored;
  if (typeof v !== "number" || !Number.isFinite(v) || v < 0) return null;
  const tf = b.interval ? ` (${b.interval})` : "";
  return `Block ${b.node_id}${tf}: the saved time of ${eachText(v)} for each forecast looked wrong, so it was not used. The time shown is an estimate.`;
}

/** The totals line: forecasts, cached/missing and the estimated time. */
export function totalLine(f: ForecastInfo): string {
  return `${count(f.forecasts)} forecasts in total (${count(f.cached)} cached, ${count(f.missing)} to compute); estimated time ${formatDuration(f.est_seconds)}`;
}

/** Patch D44: the per-timeframe split is shown with more than one timeframe, or when a timeframe reads its own candles. */
export function showTimeframes(f: ForecastInfo): boolean {
  const t = f.timeframes;
  return Array.isArray(t) && t.length > 0 && (t.length > 1 || t.some((x) => !!x.candles));
}

const CANDLE_SOURCE: Record<ForecastCandles["source"], string> = {
  catalog: "from the catalog",
  mixed: "catalog and aggregated",
  aggregated: "aggregated from the base candles",
  none: "no candles found",
};

/** One line per timeframe: "1-HOUR: 2 blocks; 1,200 forecasts (0 cached, 1,200 to compute); own candles 24,000 (from the catalog)". */
export function timeframeLine(t: ForecastTimeframe): string {
  let s = `${t.interval}: ${count(t.blocks)} block${t.blocks === 1 ? "" : "s"}; ${count(t.forecasts)} forecasts (${count(t.cached)} cached, ${count(t.missing)} to compute)`;
  if (t.skipped > 0) s += `; ${count(t.skipped)} skipped`;
  if (t.candles) {
    s += `; own candles ${count(t.candles.rows)} (${CANDLE_SOURCE[t.candles.source] ?? t.candles.source}`;
    if (t.candles.missing > 0) s += `, ${count(t.candles.missing)} missing`;
    s += ")";
  }
  return s;
}

/** Lines of the whole summary, for the panel and tests: blocks, then (when it matters) the timeframes, then the total. */
export function summaryLines(f: ForecastInfo): string[] {
  const tf = showTimeframes(f) ? (f.timeframes ?? []).map(timeframeLine) : [];
  const blocks = f.blocks.flatMap((b) => {
    const ignored = ignoredCostLine(b);
    return ignored ? [blockLine(b), ignored] : [blockLine(b)];
  });
  return [...blocks, ...tf, totalLine(f)];
}

// ------------------------------------------------------------------ refusals and phases

export type ForecastRefusal =
  | { kind: "too_many"; message: string; forecast: ForecastInfo | null }
  | { kind: "too_large"; message: string; forecast: ForecastInfo | null }
  | { kind: "unavailable"; message: string };

/**
 * The API refusals that the backtest page shows in the panel (and never submits after):
 * 422 kronos_too_many_forecasts (too many forecasts still to compute), 422 kronos_backtest_too_large (Patch D79:
 * too many forecasts in one backtest) and 503/422 forecaster_unavailable. Any other error: null (as before).
 */
export function forecastRefusal(e: unknown): ForecastRefusal | null {
  if (typeof e !== "object" || e === null) return null;
  const x = e as { status?: unknown; code?: unknown; message?: unknown; payload?: unknown };
  const message = typeof x.message === "string" && x.message ? x.message : "";
  if (x.code === KRONOS_TOO_MANY && x.status === 422) {
    const p = x.payload as { forecast?: unknown } | undefined;
    return { kind: "too_many", message: message || "Too many Kronos forecasts to compute for this run.", forecast: p && isForecastInfo(p.forecast) ? p.forecast : null };
  }
  if (x.code === KRONOS_TOO_LARGE && x.status === 422) {
    const p = x.payload as { forecast?: unknown } | undefined;
    return { kind: "too_large", message: message || "Too many Kronos forecasts for one backtest.", forecast: p && isForecastInfo(p.forecast) ? p.forecast : null };
  }
  if (x.code === KRONOS_UNAVAILABLE && (x.status === 503 || x.status === 422)) {
    return { kind: "unavailable", message: message || "The Kronos forecaster is not available." };
  }
  return null;
}

/** The pre-flight warnings that hold the run back: everything but the "could not check" notices. */
export function actionableWarnings<T extends { code: string }>(warnings: T[]): T[] {
  return warnings.filter((x) => x.code !== "sizing_unchecked" && x.code !== "price_unknown");
}

/** "Computing Kronos forecasts 37 %" while a job precomputes forecasts; null for any other phase. */
export function forecastingLabel(job: { phase: string; progress: number }): string | null {
  if (job.phase !== "forecasting") return null;
  const p = Number.isFinite(job.progress) ? Math.max(0, Math.min(1, job.progress)) : 0;
  return `Computing Kronos forecasts ${Math.round(p * 100)} %`;
}

/** Text for the run's meta line: "Kronos: 2,880 forecasts" / "Kronos: not used (message)"; null without meta. */
export function kronosMetaText(meta: KronosMeta | undefined | null): string | null {
  if (!meta) return null;
  if (!meta.used) return meta.message ? `Kronos: not used (${meta.message})` : "Kronos: not used";
  const n = typeof meta.forecasts === "number" ? meta.forecasts : null;
  return n === null ? "Kronos: used" : `Kronos: ${count(n)} forecast${n === 1 ? "" : "s"}`;
}

/** Result warnings that concern Kronos (shown on the result page). */
export function kronosWarnings<T extends { code: string }>(warnings: T[] | undefined): T[] {
  return (warnings ?? []).filter((w) => w.code.startsWith("kronos_"));
}

// ------------------------------------------------------------------ compile info (Patch D44)

const BAR_PORT = ["bar", "bar_2", "bar_3", "bar_4"];

/** One text per Kronos block of a compile (`info.kronos`): the timeframe it reads and the Bars port it is wired to. */
export function kronosInfoLines(rows: KronosInfoRow[] | undefined | null): string[] {
  if (!Array.isArray(rows)) return [];
  return rows.map((r, i) => {
    const port = typeof r.slot === "number" && r.slot >= 1 && r.slot <= 4 ? BAR_PORT[r.slot - 1] : null;
    const tf = r.interval ? `${r.interval}${port ? ` (${port})` : ""}` : `block ${i + 1}`;
    return `${tf}: ${r.base === false ? "forecasts from the candles of its own timeframe" : "forecasts from the base series"}`;
  });
}

/** The compile asks the running node for features it may not have yet; text for the code panel, null when nothing is needed. */
export function needsNodeText(needs: string[] | undefined | null): string | null {
  if (!Array.isArray(needs) || !needs.includes("timeframe_blocks")) return null;
  return "Uses a Kronos forecast or a Volume Profile on an additional timeframe of the Bars block: a node that does not support it yet has to be restarted into the new image before this strategy can be deployed.";
}
