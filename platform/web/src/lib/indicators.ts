// Patch D77: the "Indicators" block of the Monitor: the indicator values a running strategy already publishes (its telemetry,
// patches 4.2 / 4.3), drawn as a chart with several panes on one time axis. This file is the pure part: which value goes on which
// pane, how the rows the Monitor service sends become series, what the block says when there is nothing to draw, and how the
// block asks for its rows (only what is new). Nothing here reads the page or the network.
//
// What the telemetry tells (and what it does not): a strategy sends once per bar a value for every output of its indicator
// blocks, keyed "<index>.<port>", plus a block table (`meta`) that names each key: the block's label as the Builder shows it
// ("EMA (20)", "MACD (12,26) MACD line"), its node type ("ema", "rsi", ...), its kind (ind / cond / var / src) and a scale hint
// ("price" when the registry declares the output to be in the instrument's price unit, else "osc"). The Monitor service keeps a
// series (`[bar close time, value]`) for the indicator outputs only (16 keys per strategy, 1,000 points each, about 6 hours).
// Nothing in a row says anything about a value's size, so the size of a number is never used to decide where it is drawn.

import { lineData, type TeleBlock, type TeleMeta, type TeleSeries, type TeleValue } from "./telemetry.ts";
import { CANDLE_INTERVALS } from "./candles.ts";

/** the Monitor service keeps at most this many series per strategy (every `ind` row a block table can name), and the endpoint answers at most 8 keys per request */
export const MAX_SERIES_KEYS = 100;
/** what a Monitor service older than patch D77 keeps per strategy: the page then draws what it returns and says what is missing */
export const OLD_SERVICE_KEYS = 16;
export const REQUEST_KEYS = 8;
/** points kept per key (the service keeps 1,000) */
export const MAX_POINTS = 1000;
/** the Monitor service keeps about this long what it received (`DASHBOARD_TELEMETRY_HOURS`, default 6) */
export const RETENTION_HOURS = 6;
/** only a strategy compiled at this compiler version or later sends telemetry */
export const FIRST_COMPILER = 25;
/** the first compiler version that sends a strategy's whole block list (Patch D78: a larger message, block labels up to 60 characters) */
export const FULL_TABLE_COMPILER = 29;
/** a note "last evaluation N min ago" appears when the newest bar is older than this (and than three bars) */
export const STALE_NOTE_S = 300;
/** the price pane is at least this high, a sub-pane at least this high (the block scrolls inside when there are more panes than fit) */
export const PRICE_PANE_PX = 150;
export const SUB_PANE_PX = 56;

/** 24 colours per pane; past 24 lines on one pane the line style changes (solid, dashed, dotted, long dashes), so no two lines of a pane look alike up to 96 */
export const PALETTE = ["#f5b84b", "#6aa9ff", "#c18bff", "#4cd6d6", "#ff9d6a", "#a3e36a", "#ff7eb6", "#9aa9ff", "#e8e04a", "#2ed3a0", "#ff5d73", "#8fd3ff", "#d6a0ff", "#ffc9a0", "#b6ff6a", "#d0d6e0", "#ff8a3d", "#5aa0a0", "#a78bfa", "#f06fb0", "#7fd1a8", "#c2b280", "#6f8cff", "#e07a5f"];
/** lightweight-charts line styles: 0 solid, 2 dashed, 1 dotted, 3 long dashes */
export const DASHES = [0, 2, 1, 3] as const;
export type Dash = (typeof DASHES)[number];

export const PRICE_PANE = "price";

export interface PaneDef {
  /** "price" for the top pane, else the id of a scale group */
  id: string;
  title: string;
  /** reference lines (only where the kind is known and the reference is standard) */
  refs: number[];
}

export interface SeriesDef {
  key: string;
  /** the block's name as the Builder shows it */
  label: string;
  node: string;
  pane: string;
  color: string;
  /** line style (0 solid); changes only past 16 lines on one pane */
  dash: Dash;
}

export interface Grouping {
  /** the price pane first (always), then one pane per scale group in the order the blocks appear */
  panes: PaneDef[];
  series: SeriesDef[];
}

interface KnownScale {
  title: string;
  refs?: number[];
}

/**
 * The own-scale indicator kinds the Builder has, by node type: one pane per kind, so every output of a kind that shares a scale
 * (MACD line, signal and histogram; the two Stochastic lines; ADX and its two DI lines) sits together. `byPort` kinds put every
 * port on its own scale (the Kronos forecast change in percent and its spread are not the same unit).
 */
const KNOWN_SCALES: Record<string, KnownScale> = {
  rsi: { title: "RSI", refs: [30, 70] },
  stochastic: { title: "Stochastic", refs: [20, 80] },
  aroon: { title: "Aroon" },
  adx: { title: "ADX and DI" },
  macd: { title: "MACD" },
  directional_movement: { title: "Directional movement" },
  atr: { title: "ATR" },
  cci: { title: "CCI" },
  roc: { title: "Rate of change" },
  obv: { title: "On-balance volume" },
  zscore: { title: "Z-score" },
  efficiency_ratio: { title: "Efficiency ratio" },
};
const BY_PORT: Record<string, Record<string, KnownScale>> = {
  kronos_forecast: { pct: { title: "Kronos forecast change" }, spread: { title: "Kronos forecast spread" } },
  volume_profile_poc: { dist: { title: "Distance to the point of control" } },
};

const portOf = (key: string): string => key.slice(key.indexOf(".") + 1);

/**
 * Which pane a value belongs on. The rule, in this order:
 *  1. the block table says the output is in the price's own unit (`p` = "price": moving averages, bands, channels, levels): the top pane;
 *  2. a known own-scale kind (RSI, MACD, ADX, ...): the pane of that kind, shared by every value of the kind;
 *  3. anything else: a pane of its own. A value of a kind this page does not know is NEVER put on the price pane.
 * The size of a number is not looked at.
 */
export function paneOf(block: Pick<TeleBlock, "k" | "l" | "n"> & { p?: string }): PaneDef {
  if (block.p === "price") return { id: PRICE_PANE, title: "Price", refs: [] };
  const byPort = BY_PORT[block.n]?.[portOf(block.k)];
  if (byPort) return { id: `${block.n}.${portOf(block.k)}`, title: byPort.title, refs: byPort.refs ?? [] };
  const known = KNOWN_SCALES[block.n];
  if (known) return { id: block.n, title: known.title, refs: known.refs ?? [] };
  return { id: `own:${block.k}`, title: block.l || block.k, refs: [] };
}

/** the compiler cuts a block label at this many characters (before version 29; 60 from it on): a label this long may be a cut one */
export const LABEL_CUT = 40;
export const LABEL_CUT_FULL = 60;
/** where a strategy of compiler version `cv` cuts its block labels (`cv` is 0 when the strategy did not say) */
export const labelCut = (cv: number): number => (cv >= FULL_TABLE_COMPILER ? LABEL_CUT_FULL : LABEL_CUT);

/**
 * The names of the indicator rows, told apart. A label that two rows share, or that has the compiler's cut length (it may be
 * cut), gets the output port added ("... Value area vah"); a name that is still shared gets the key in brackets.
 */
export function uniqueLabels(rows: readonly Pick<TeleBlock, "k" | "l">[], cut: number = LABEL_CUT): string[] {
  const base = rows.map((r) => r.l || r.k);
  const count = new Map<string, number>();
  for (const b of base) count.set(b, (count.get(b) ?? 0) + 1);
  const named = base.map((b, i) => ((count.get(b) ?? 0) > 1 || b.length >= cut ? `${b} ${portOf(rows[i].k)}` : b));
  const again = new Map<string, number>();
  for (const n of named) again.set(n, (again.get(n) ?? 0) + 1);
  return named.map((n, i) => ((again.get(n) ?? 0) > 1 ? `${n} (${rows[i].k})` : n));
}

/**
 * The panes and the series of a strategy's block table: EVERY indicator output of the table (at most `MAX_SERIES_KEYS`), in table
 * order. Names are told apart and no two lines of one pane share a colour (and line style).
 */
export function groupBlocks(meta: TeleMeta | null): Grouping {
  const panes: PaneDef[] = [{ id: PRICE_PANE, title: "Price", refs: [] }];
  const rows: TeleBlock[] = [];
  for (const b of meta?.b ?? []) {
    if (b.c !== "ind" || rows.some((r) => r.k === b.k)) continue;
    if (rows.length >= MAX_SERIES_KEYS) break;
    rows.push(b);
  }
  const labels = uniqueLabels(rows, labelCut(meta?.cv ?? 0));
  const used = new Map<string, number>();
  const series: SeriesDef[] = rows.map((b, i) => {
    const pane = paneOf(b);
    if (!panes.some((p) => p.id === pane.id)) panes.push(pane);
    const n = used.get(pane.id) ?? 0;
    used.set(pane.id, n + 1);
    return { key: b.k, label: labels[i], node: b.n, pane: pane.id, color: PALETTE[n % PALETTE.length], dash: DASHES[Math.floor(n / PALETTE.length) % DASHES.length] };
  });
  return { panes, series };
}

/** A value that has not moved for this many bars while the strategy still evaluates is not drawn (the Monitor service no longer keeps it) */
export const STALE_BARS = 2;

export interface NotDrawn {
  key: string;
  label: string;
}

/**
 * What can be drawn: the outputs the Monitor service actually holds points for (the first answer says which), and that still move
 * (the last point is within `STALE_BARS` bars of the newest bar, when that is known). The others are returned in `missing`. Panes
 * come from what is drawn, the price pane always.
 */
export function drawn(g: Grouping, series: TeleSeries, newestBar: number | null, barSeconds: number): { grouping: Grouping; missing: NotDrawn[] } {
  const keep: SeriesDef[] = [];
  const missing: NotDrawn[] = [];
  for (const s of g.series) {
    const pts = cleanPoints(series[s.key]);
    const alive = pts.length > 0 && (newestBar === null || pts[pts.length - 1][0] >= newestBar - STALE_BARS * barSeconds);
    if (alive) keep.push(s);
    else missing.push({ key: s.key, label: s.label });
  }
  const panes = g.panes.filter((p) => p.id === PRICE_PANE || keep.some((s) => s.pane === p.id));
  return { grouping: { panes, series: keep }, missing };
}

/** The sentence under the legend for outputs that are in the table but not drawn; "" when none. */
export function notDrawnText(missing: readonly NotDrawn[], drawnCount: number): string {
  if (missing.length === 0) return "";
  const names = missing.slice(0, 8).map((m) => m.label).join(", ") + (missing.length > 8 ? ` and ${missing.length - 8} more` : "");
  const few = drawnCount === OLD_SERVICE_KEYS ? ` This Monitor service keeps at most ${OLD_SERVICE_KEYS} values per strategy.` : "";
  return `Not drawn, because the Monitor service holds no current values for them: ${names}.${few}`;
}

/** How many outputs the bar carries that the block list does not name (the compiler cut the list to fit one message). */
export function unnamedOutputs(meta: TeleMeta | null, x: Record<string, unknown> | undefined): number {
  if (!meta || !x) return 0;
  const named = new Set(meta.b.map((b) => b.k));
  return Object.keys(x).filter((k) => !named.has(k)).length;
}

/** What to do about outputs the block list does not name: only a strategy compiled before `FULL_TABLE_COMPILER` can be helped. */
export const UNNAMED_ADVICE = "To see them all, redeploy this strategy as a new version.";

/** Whether the advice (and its "How?" button) is shown: only for a strategy compiled before `FULL_TABLE_COMPILER`; no version (null) gives none. */
export const showAdvice = (cv: number | null): boolean => cv !== null && cv < FULL_TABLE_COMPILER;

/**
 * The steps behind the "How?" button, with the names as they are on the screen, in the order that works: the stop comes before the coin
 * (a running deployment holds its coin), and the position limit is not copied by "Deploy again" so it is typed again before Review.
 */
export const ADVICE_STEPS: readonly string[] = [
  "On the Deploy page, press \"Deploy again with other settings…\" on this strategy's card.",
  "On the same card, stop it: \"Stop & flatten…\" first if the position should be closed, then \"Stop deployment…\" and confirm.",
  "In the form, choose the same coin, fill in the limits (the position limit is not copied), go to Review and press \"Validate (deploys nothing)\". The strategy is compiled again by itself.",
  "Go back and check the inputs, then press \"Deploy…\" and confirm.",
];

/** The line under the steps. */
export const ADVICE_NOTE = "Do not reload the page during these steps. The strategy is not trading between the stop and the new deploy.";

/**
 * The sentence for outputs that are not named. `cv` is the strategy's compiler version (`meta.cv`; 0 when the strategy did not say):
 * below `FULL_TABLE_COMPILER` the sentence says what to do; from it on (an extreme graph) it does not, because a recompile would not help.
 * Without `cv` (null) there is no advice.
 */
export const unnamedText = (n: number, cv: number | null = null): string =>
  n === 0
    ? ""
    : `${n} more block output${n === 1 ? " is" : "s are"} not named in the strategy's block list (the list was too long for one message), so ${n === 1 ? "it" : "they"} cannot be drawn.` +
      (showAdvice(cv) ? ` ${UNNAMED_ADVICE}` : "");

/** The panes under the price pane that have at least one value (every pane the grouping holds does: panes come from series). */
export const subPanes = (g: Grouping): PaneDef[] => g.panes.filter((p) => p.id !== PRICE_PANE);

/** The least height of the chart (the chart otherwise takes what the card leaves under the legend; the panes share it). */
export const minChartHeight = (subPaneCount: number): number => PRICE_PANE_PX + subPaneCount * SUB_PANE_PX;

// ---- rows -> series ------------------------------------------------------------------------------

const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

/**
 * The `[time, value]` points of one key, from rows that may be out of order, repeated, or hold something that is not a number:
 * a point is kept only when both are finite numbers, they are sorted by time, and a time that appears twice keeps its LAST value.
 */
export function cleanPoints(raw: unknown): [number, number][] {
  if (!Array.isArray(raw)) return [];
  const byTime = new Map<number, number>();
  for (const p of raw) {
    if (!Array.isArray(p) || !finite(p[0]) || !finite(p[1])) continue;
    byTime.set(p[0], p[1]);
  }
  return [...byTime.entries()].sort((a, b) => a[0] - b[0]);
}

/** The points of a series as the chart draws them: on the open time of the chart's candle that holds the bar, one per candle. */
export function chartPoints(points: unknown, barSeconds: number, chartSeconds: number): { time: number; value: number }[] {
  return lineData(cleanPoints(points), barSeconds, chartSeconds);
}

/** The newest time of every key that has points. */
export function lastTimes(have: TeleSeries): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [k, pts] of Object.entries(have)) if (pts.length > 0) out[k] = pts[pts.length - 1][0];
  return out;
}

export interface SeriesRequest {
  keys: string[];
  /** only points newer than this (absent: everything the service has) */
  since?: number;
}

/**
 * The requests that bring `have` up to date: keys that have no points yet are asked for in full (a value that appears later has
 * nothing before it to miss), keys that have points only for what is newer than the oldest of their last times. At most 8 keys per
 * request (the endpoint's limit), so a strategy with 10 values costs two small requests per poll once it is up to date.
 */
export function planRequests(keys: readonly string[], last: Record<string, number>): SeriesRequest[] {
  const wanted = [...new Set(keys)].slice(0, MAX_SERIES_KEYS);
  const fresh = wanted.filter((k) => last[k] === undefined);
  const known = wanted.filter((k) => last[k] !== undefined);
  const out: SeriesRequest[] = [];
  for (let i = 0; i < fresh.length; i += REQUEST_KEYS) out.push({ keys: fresh.slice(i, i + REQUEST_KEYS) });
  for (let i = 0; i < known.length; i += REQUEST_KEYS) {
    const chunk = known.slice(i, i + REQUEST_KEYS);
    out.push({ keys: chunk, since: Math.min(...chunk.map((k) => last[k])) });
  }
  return out;
}

/** `have` plus what `got` brought (sorted, one value per time, at most `MAX_POINTS` per key); the SAME object when nothing is new. */
export function mergeSeries(have: TeleSeries, got: TeleSeries): TeleSeries {
  let next: TeleSeries | null = null;
  for (const [key, pts] of Object.entries(got)) {
    const before = have[key] ?? [];
    const merged = cleanPoints([...before, ...pts]).slice(-MAX_POINTS);
    const same = merged.length === before.length && merged.every((p, i) => p[0] === before[i][0] && p[1] === before[i][1]);
    if (same) continue;
    next ??= { ...have };
    next[key] = merged;
  }
  return next ?? have;
}

// ---- timeframe ----------------------------------------------------------------------------------------

/** The chart interval a block opens with: the strategy's own bar size when the chart has it, else the largest stored size below it, else 1 m. */
export function defaultInterval(barSeconds: number | null | undefined): string {
  const usable = CANDLE_INTERVALS.filter((i) => !i.liveOnly);
  if (!barSeconds || !Number.isFinite(barSeconds) || barSeconds <= 0) return "1-MINUTE";
  const exact = usable.find((i) => i.seconds === barSeconds);
  if (exact) return exact.id;
  const below = usable.filter((i) => i.seconds < barSeconds);
  return below.length > 0 ? below[below.length - 1].id : "1-MINUTE";
}

// ---- legend -----------------------------------------------------------------------------------------------

export interface LegendEntry {
  key: string;
  label: string;
  color: string;
  /** the newest value as text, "no value yet" when the series has no point */
  last: string;
  hidden: boolean;
  dash: Dash;
}

export interface LegendPane {
  id: string;
  title: string;
  entries: LegendEntry[];
}

const valueText = (v: TeleValue | undefined): string => {
  if (typeof v !== "number") return "no value yet";
  const a = Math.abs(v);
  if (a !== 0 && (a >= 1e7 || a < 1e-4)) return v.toExponential(3);
  return Number(v.toPrecision(6)).toString();
};

/** One legend per pane: the value names, the last value of each, and whether the user hid it. */
export function legendOf(g: Grouping, series: TeleSeries, hidden: ReadonlySet<string>): LegendPane[] {
  return g.panes
    .map((p) => ({
      id: p.id,
      title: p.title,
      entries: g.series
        .filter((s) => s.pane === p.id)
        .map((s) => {
          const pts = cleanPoints(series[s.key]);
          return { key: s.key, label: s.label, color: s.color, dash: s.dash, last: valueText(pts.length ? pts[pts.length - 1][1] : undefined), hidden: hidden.has(s.key) };
        }),
    }))
    .filter((p) => p.id === PRICE_PANE || p.entries.length > 0);
}

/** A price format that shows the digits a small number needs (ratios and percents are far smaller than a price). */
export function precisionFor(values: readonly number[]): number {
  let max = 0;
  for (const v of values) if (Number.isFinite(v)) max = Math.max(max, Math.abs(v));
  if (max === 0) return 2;
  if (max >= 1000) return 2;
  if (max >= 10) return 3;
  if (max >= 1) return 4;
  return Math.min(5, Math.max(4, Math.ceil(-Math.log10(max)) + 3));
}

// ---- what the block says ---------------------------------------------------------------------------------

export type IndicatorsStateKind = "pick" | "unavailable" | "loading" | "none" | "no-table" | "no-indicators" | "no-values" | "old" | "ok";

export interface IndicatorsState {
  kind: IndicatorsStateKind;
  /** one plain sentence (for "ok": a note, or "") */
  text: string;
  /** shorter sentences that say why, when a reason is likely */
  hints: string[];
}

export interface StateInput {
  /** a strategy tab (the strategy is known) or the All tab (the page's filter picks it) */
  scope: "tab" | "all";
  /** the All tab only: exactly one strategy is chosen in the filter, and every row belongs to it */
  oneStrategy: boolean;
  /** the Monitor service has no telemetry endpoints (an older service) */
  unavailable: boolean;
  /** the list of strategies that send telemetry has been answered */
  loaded: boolean;
  /** the telemetry row of the strategy on this coin: null when it sent nothing */
  row: { age_s: number | null } | null;
  /** the latest evaluation of the strategy has been answered (its block table is `meta`, null while the table has not arrived) */
  latestLoaded: boolean;
  meta: TeleMeta | null;
  grouping: Grouping;
  /** the series answer has arrived */
  seriesLoaded: boolean;
  /** points over all keys */
  points: number;
  /** the Mainnet node (telemetry is off there unless it was switched on) */
  mainnet: boolean;
  /** `hours` of the latest answer: how long the Monitor service keeps the decision log (a strategy older than this and than three bars is "old") */
  hours?: number;
}

export const TEXT = {
  pick: "Pick one strategy in the filter above, or open its strategy tab, to see its indicators.",
  unavailable: "The Monitor service does not offer strategy telemetry, so there are no indicator values to draw.",
  loading: "Loading the indicator values…",
  none: "No indicator values have arrived for this strategy yet.",
  noTable: "This strategy sends telemetry, but the list of its blocks has not arrived yet. It comes with the first bar and again at least every 10 minutes.",
  noIndicators: "This strategy sends telemetry but has no indicator blocks, so there is nothing to draw.",
  noValues: "The indicators of this strategy have not produced a value yet.",
} as const;

/** "5-minute", "1-hour", "1-day" for a bar size in seconds */
export function barName(bs: number): string {
  if (bs >= 86400 && bs % 86400 === 0) return `${bs / 86400}-day`;
  if (bs >= 3600 && bs % 3600 === 0) return `${bs / 3600}-hour`;
  if (bs >= 60 && bs % 60 === 0) return `${bs / 60}-minute`;
  return `${bs}-second`;
}

/** about how long the newest `MAX_POINTS` bars of a bar size are, as words */
export function keptText(bs: number): string {
  const hours = (MAX_POINTS * bs) / 3600;
  return hours < 100 ? `${Math.round(hours)} hours` : `${Math.round(hours / 24)} days`;
}

export const oldText = (hours: number): string => `The newest indicator value is more than ${Math.round(hours * 10) / 10} hours old and the strategy has sent nothing since, so nothing is drawn.`;

/** The hints under "no indicator values yet": the likely reasons, the Mainnet one only on the Mainnet node. */
export function noneHints(mainnet: boolean, bs = 60): string[] {
  return [
    `A strategy compiled before compiler version ${FIRST_COMPILER} sends none. Recompile it and deploy the new version.`,
    ...(mainnet ? ["Telemetry is off by default on the Mainnet node."] : []),
    `The Monitor service keeps the newest ${MAX_POINTS.toLocaleString("en-US")} values of each indicator in memory (about ${keptText(bs)} for ${barName(bs)} bars) and starts empty after a restart.`,
    "A strategy sends its first values when it has finished its first bar.",
  ];
}

/** What the block shows: a sentence in place of the chart, or "ok" (draw it, with an optional note under it). */
export function indicatorsState(i: StateInput): IndicatorsState {
  const say = (kind: IndicatorsStateKind, text: string, hints: string[] = []): IndicatorsState => ({ kind, text, hints });
  if (i.scope === "all" && !i.oneStrategy) return say("pick", TEXT.pick);
  if (i.unavailable) return say("unavailable", TEXT.unavailable);
  if (!i.loaded) return say("loading", TEXT.loading);
  if (!i.row) return say("none", TEXT.none, noneHints(i.mainnet));
  if (!i.latestLoaded) return say("loading", TEXT.loading);
  if (!i.meta) return say("no-table", TEXT.noTable);
  if (i.grouping.series.length === 0) return say("no-indicators", TEXT.noIndicators);
  if (!i.seriesLoaded) return say("loading", TEXT.loading);
  const age = i.row.age_s;
  const bs = i.meta.bs || 60;
  const hours = i.hours ?? RETENTION_HOURS;
  if (age !== null && age > Math.max(hours * 3600, 3 * bs)) return say("old", oldText(hours));
  if (i.points === 0) return say("no-values", TEXT.noValues);
  const limit = Math.max(STALE_NOTE_S, 3 * bs);
  return say("ok", age !== null && age > limit ? `The last evaluation was ${Math.round(age / 60)} minutes ago.` : "");
}
