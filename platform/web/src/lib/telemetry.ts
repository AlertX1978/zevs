// Patch 4.2 + 4.3: strategy telemetry on the Monitor.
//
// A strategy compiled by v25+ publishes, once per processed bar, its block values (indicators, conditions,
// variables), the actions that fired, its position and its exit levels, plus entry / exit / skip events. The
// dashboard keeps them in bounded memory and serves them read-only:
//   GET /monitor/api/telemetry/latest?strategy_id=   the latest evaluation (+ block table), or a summary of all
//   GET /monitor/api/telemetry/log?strategy_id=&since=&limit=&kind=   the timestamped decision log
//   GET /monitor/api/telemetry/series?strategy_id=&key=   block values over time (chart overlays)
// This file parses those answers (untrusted) and turns them into what the Monitor draws and says: chart overlays,
// markers, price lines for the exit levels, and the "why was / wasn't an order sent" decision text.

import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

export type TeleValue = number | boolean | null;
export type TeleKind = "ind" | "cond" | "var" | "src";

export interface TeleBlock {
  /** `<index>.<port>`: the node's place in the generated code and its output port */
  k: string;
  c: TeleKind;
  /** block name and main parameters, e.g. "EMA (20)" */
  l: string;
  /** node type */
  n: string;
  /** scale hint: "price" for values on the price scale */
  p: "price" | "osc";
  /** input wires: [port, key of the value that feeds it] */
  o: [string, string][];
}

export interface TeleAction {
  x: number;
  n: string;
  l: string;
  o: [string, string][];
}

export interface TeleMeta {
  m: string;
  cv: number;
  bs: number;
  b: TeleBlock[];
  a: TeleAction[];
}

export interface TeleBar {
  /** close time of the evaluated bar, UNIX s */
  t: number;
  c: number | null;
  /** block values (present on a full `latest` only) */
  x?: Record<string, TeleValue>;
  /** indices (into `meta.a`) of the actions whose condition held */
  g: number[];
  /** [side, quantity, entry price] while a position is open */
  p: ["LONG" | "SHORT", string, number | null] | null;
  /** exit levels: sl, tp, tr (trailing level), ta (armed), be, ba */
  l: Record<string, TeleValue>;
  /** [emission failures, size cuts, dropped messages] of the strategy */
  q: number[];
  tc: number;
}

export interface TeleSummary {
  strategy_id: string;
  instrument_id: string;
  bars: number;
  events: number;
  age_s: number | null;
  bar: TeleBar | null;
}

export interface TeleLogEntry {
  /** UNIX s the entry was made */
  ts: number;
  /** close time of the bar it belongs to */
  bt: number;
  kind: string;
  text: string;
  detail: string;
  price: number | null;
  /** strategy id */
  s: string;
  i: string;
  n: number;
}

export interface TeleLatest extends TeleSummary {
  /** Patch D77: how many hours the Monitor service keeps the decision log (`hours` of the answer; 6 when it says nothing) */
  hours: number;
  meta: TeleMeta | null;
  recent: TeleLogEntry[];
}

export type TeleSeries = Record<string, [number, number][]>;

export const LOG_KINDS: { id: string; label: string }[] = [
  { id: "entry", label: "Entries" },
  { id: "exit", label: "Exits" },
  { id: "signal", label: "Signals" },
  { id: "skip", label: "Skipped" },
  { id: "noentry", label: "Refused" },
  { id: "denied", label: "Denied" },
  { id: "flip", label: "Conditions" },
  { id: "act", label: "Other actions" },
];
export const KIND_LABEL: Record<string, string> = Object.fromEntries(LOG_KINDS.map((k) => [k.id, k.label]));
export const MAX_OVERLAY_LINES = 6;
export const MAX_MARKERS = 300;
const PALETTE = ["#f5b84b", "#6aa9ff", "#c18bff", "#4cd6d6", "#ff9d6a", "#a3e36a"];
export const LEVEL_COLORS: Record<string, string> = { sl: "#ff5d73", tp: "#2ed3a0", tr: "#f5b84b", be: "#6aa9ff" };
export const LEVEL_TITLES: Record<string, string> = { sl: "SL", tp: "TP", tr: "Trail", be: "BE" };

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const num = (v: unknown): number | null => (finite(v) ? v : null);
const str = (v: unknown, max = 300): string => (typeof v === "string" ? v.slice(0, max) : "");
const value = (v: unknown): TeleValue => (typeof v === "boolean" ? v : finite(v) ? v : null);

function wires(v: unknown): [string, string][] {
  const out: [string, string][] = [];
  if (!Array.isArray(v)) return out;
  for (const w of v) if (Array.isArray(w) && typeof w[0] === "string" && typeof w[1] === "string") out.push([w[0], w[1]]);
  return out.slice(0, 8);
}

export function parseMeta(v: unknown): TeleMeta | null {
  if (!isObj(v) || !Array.isArray(v.b)) return null;
  const b: TeleBlock[] = [];
  for (const x of v.b.slice(0, 120)) {
    if (!isObj(x) || typeof x.k !== "string") continue;
    const c: TeleKind = x.c === "ind" || x.c === "cond" || x.c === "src" ? x.c : "var";
    b.push({ k: x.k, c, l: str(x.l, 60), n: str(x.n, 40), p: x.p === "price" ? "price" : "osc", o: wires(x.o) });
  }
  const a: TeleAction[] = [];
  for (const x of Array.isArray(v.a) ? v.a.slice(0, 40) : []) {
    if (isObj(x) && finite(x.x)) a.push({ x: x.x, n: str(x.n, 40), l: str(x.l, 60), o: wires(x.o) });
  }
  return { m: str(v.m, 16), cv: num(v.cv) ?? 0, bs: num(v.bs) ?? 60, b, a };
}

function parseBar(v: unknown): TeleBar | null {
  if (!isObj(v) || !finite(v.t)) return null;
  let x: Record<string, TeleValue> | undefined;
  if (isObj(v.x)) {
    x = {};
    for (const [k, val] of Object.entries(v.x).slice(0, 150)) x[k] = value(val);
  }
  const l: Record<string, TeleValue> = {};
  if (isObj(v.l)) for (const k of ["sl", "tp", "tr", "ta", "be", "ba"]) if (k in v.l) l[k] = value(v.l[k]);
  const p = Array.isArray(v.p) && v.p.length === 3 && (v.p[0] === "LONG" || v.p[0] === "SHORT") ? ([v.p[0], str(v.p[1], 32), num(v.p[2])] as TeleBar["p"]) : null;
  return {
    t: v.t,
    c: num(v.c),
    ...(x ? { x } : {}),
    g: Array.isArray(v.g) ? v.g.filter((i): i is number => Number.isInteger(i)).slice(0, 40) : [],
    p,
    l,
    q: Array.isArray(v.q) ? v.q.filter(finite).slice(0, 3) : [0, 0, 0],
    tc: num(v.tc) ?? 0,
  };
}

export function parseLogEntry(v: unknown): TeleLogEntry | null {
  if (!isObj(v) || !finite(v.ts) || typeof v.kind !== "string" || typeof v.s !== "string") return null;
  return { ts: v.ts, bt: num(v.bt) ?? v.ts, kind: v.kind, text: str(v.text, 200), detail: str(v.detail), price: num(v.price), s: v.s, i: str(v.i, 40), n: num(v.n) ?? 0 };
}

function parseSummaryRow(v: unknown): TeleSummary | null {
  if (!isObj(v) || typeof v.strategy_id !== "string") return null;
  return { strategy_id: v.strategy_id, instrument_id: str(v.instrument_id, 40), bars: num(v.bars) ?? 0, events: num(v.events) ?? 0, age_s: num(v.age_s), bar: parseBar(v.bar) };
}

/** The summary of every strategy that sent telemetry (`latest` without a strategy id). */
export function parseSummary(v: unknown): TeleSummary[] | null {
  if (!isObj(v) || !Array.isArray(v.strategies)) return null;
  return v.strategies.map(parseSummaryRow).filter((r): r is TeleSummary => r !== null);
}

/** The latest evaluation of one strategy; null when the strategy is unknown (`{}`) or the shape is wrong. */
export function parseLatest(v: unknown): TeleLatest | null {
  const row = parseSummaryRow(v);
  if (!row || !isObj(v)) return null;
  return { ...row, hours: finite(v.hours) && v.hours > 0 ? v.hours : 6, meta: parseMeta(v.meta), recent: (Array.isArray(v.recent) ? v.recent : []).map(parseLogEntry).filter((e): e is TeleLogEntry => e !== null) };
}

export function parseLog(v: unknown): TeleLogEntry[] | null {
  if (!isObj(v) || !Array.isArray(v.entries)) return null;
  return v.entries.map(parseLogEntry).filter((e): e is TeleLogEntry => e !== null);
}

export function parseSeries(v: unknown): TeleSeries | null {
  if (!isObj(v) || !isObj(v.series)) return null;
  const out: TeleSeries = {};
  for (const [key, points] of Object.entries(v.series)) {
    if (!Array.isArray(points)) continue;
    out[key] = points.filter((p): p is [number, number] => Array.isArray(p) && finite(p[0]) && finite(p[1])).map((p) => [p[0], p[1]]);
  }
  return out;
}

// ---- fetch (all GET, same login) ----------------------------------------------------------------

/** the dashboard has no telemetry endpoints (an older dashboard): polling them again cannot succeed */
export class TelemetryUnavailable extends Error {}

async function getJson(path: string, query: Record<string, string | number | undefined>, signal?: AbortSignal, node: NodeId = "demo"): Promise<unknown> {
  const q = new URLSearchParams();
  for (const [k, val] of Object.entries(query)) if (val !== undefined && val !== "") q.set(k, String(val));
  const res = await fetch(`${monitorBase(node)}/api/telemetry/${path}${q.size ? `?${q}` : ""}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) throw new TelemetryUnavailable("telemetry endpoints not available");
  if (!res.ok) throw new Error(`telemetry HTTP ${res.status}`);
  return res.json();
}

export async function fetchSummary(signal?: AbortSignal, node: NodeId = "demo"): Promise<TeleSummary[]> {
  const parsed = parseSummary(await getJson("latest", {}, signal, node));
  if (!parsed) throw new Error("telemetry: unexpected answer");
  return parsed;
}

export async function fetchLatest(strategyId: string, signal?: AbortSignal, node: NodeId = "demo"): Promise<TeleLatest | null> {
  return parseLatest(await getJson("latest", { strategy_id: strategyId }, signal, node));
}

export async function fetchLog(opts: { strategyId?: string; since?: number; limit?: number; kinds?: string[] }, signal?: AbortSignal, node: NodeId = "demo"): Promise<TeleLogEntry[]> {
  const parsed = parseLog(await getJson("log", { strategy_id: opts.strategyId, since: opts.since, limit: opts.limit, kind: opts.kinds?.join(",") }, signal, node));
  if (!parsed) throw new Error("telemetry: unexpected answer");
  return parsed;
}

/** `since` (Patch D77): only the points newer than this UNIX time, so a block that already holds the older ones asks for what is new */
export async function fetchSeries(strategyId: string, keys: string[], signal?: AbortSignal, node: NodeId = "demo", since?: number): Promise<TeleSeries> {
  if (keys.length === 0) return {};
  const parsed = parseSeries(await getJson("series", { strategy_id: strategyId, key: keys.slice(0, 8).join(","), since }, signal, node));
  if (!parsed) throw new Error("telemetry: unexpected answer");
  return parsed;
}

// ---- values as text -----------------------------------------------------------------------------

export function fmtValue(v: TeleValue | undefined): string {
  if (v === undefined || v === null) return "no value";
  if (typeof v === "boolean") return v ? "true" : "false";
  const a = Math.abs(v);
  if (a !== 0 && (a >= 1e7 || a < 1e-4)) return v.toExponential(3);
  return Number(v.toPrecision(6)).toString();
}

const OPERATORS: Record<string, string> = {
  greater_than: ">",
  less_than: "<",
  crosses_above: "crosses above",
  crosses_below: "crosses below",
};

export interface BlockIndex {
  byKey: Map<string, TeleBlock>;
}

export const indexBlocks = (meta: TeleMeta | null): BlockIndex => ({ byKey: new Map((meta?.b ?? []).map((b) => [b.k, b])) });

const nameOf = (idx: BlockIndex, key: string) => idx.byKey.get(key)?.l || key;

/** "RSI (14) 48.2 < Constant 35" for a comparison block, "a EMA (10) = 101.2; b EMA (30) = 100.9" otherwise */
export function operandText(block: TeleBlock, idx: BlockIndex, values: Record<string, TeleValue>): string {
  const op = OPERATORS[block.n];
  const [first, second] = block.o;
  if (op && first && second) return `${nameOf(idx, first[1])} ${fmtValue(values[first[1]])} ${op} ${nameOf(idx, second[1])} ${fmtValue(values[second[1]])}`;
  return block.o.map(([port, key]) => `${port} ${nameOf(idx, key)} = ${fmtValue(values[key])}`).join("; ");
}

// ---- the decision ---------------------------------------------------------------------------------

export interface CondView {
  key: string;
  label: string;
  value: TeleValue;
  /** the values that drove it */
  detail: string;
}

export interface ActionView {
  index: number;
  label: string;
  fired: boolean;
  /** the conditions wired into the action, with their values */
  inputs: CondView[];
}

export interface Decision {
  conditions: CondView[];
  actions: ActionView[];
  /** one line: what happened on this bar and why */
  headline: string;
  /** the log entries of this bar (events of the strategy while it evaluated the bar) */
  events: TeleLogEntry[];
}

export function condView(block: TeleBlock, idx: BlockIndex, values: Record<string, TeleValue>): CondView {
  return { key: block.k, label: block.l, value: values[block.k] ?? null, detail: operandText(block, idx, values) };
}

/** Which conditions passed and why an order was or was not sent on the latest bar. */
export function decide(meta: TeleMeta | null, bar: TeleBar | null, recent: TeleLogEntry[]): Decision | null {
  if (!bar || !bar.x) return null;
  const values = bar.x;
  const idx = indexBlocks(meta);
  const conditions = (meta?.b ?? []).filter((b) => b.c === "cond").map((b) => condView(b, idx, values));
  const actions: ActionView[] = (meta?.a ?? []).map((a) => ({
    index: a.x,
    label: a.l || a.n,
    fired: bar.g.includes(a.x),
    inputs: a.o.map(([, key]) => idx.byKey.get(key)).filter((b): b is TeleBlock => !!b).map((b) => condView(b, idx, values)),
  }));
  const events = recent.filter((e) => e.bt === bar.t && e.kind !== "flip");
  const sent = events.find((e) => e.kind === "entry");
  const blocked = events.find((e) => e.kind === "skip" || e.kind === "noentry" || e.kind === "denied");
  const exit = events.find((e) => e.kind === "exit");
  let headline: string;
  if (sent) headline = `Order sent: ${sent.text}${sent.price !== null ? ` at ${fmtValue(sent.price)}` : ""}`;
  else if (blocked) headline = `Signal fired, no order: ${blocked.text}${blocked.detail ? ` (${blocked.detail})` : ""}`;
  else if (exit) headline = `Exit: ${exit.text}`;
  else if (!meta) headline = "Waiting for the strategy's block table (it is re-sent at least every 10 minutes)";
  else if (actions.some((a) => a.fired)) headline = `Signal fired for ${actions.filter((a) => a.fired).map((a) => a.label).join(", ")}; no order recorded on this bar`;
  else if (actions.length > 0) {
    const reasons = actions.map((a) => {
      const failing = a.inputs.find((c) => c.value !== true);
      return failing ? `${a.label}: condition false, ${failing.label}${failing.detail ? ` (${failing.detail})` : ""}` : `${a.label}: not triggered`;
    });
    headline = `No order: ${reasons.join(" | ")}`;
  } else headline = "No action block in this strategy";
  return { conditions, actions, headline, events };
}

// ---- chart overlays ------------------------------------------------------------------------------

export interface OverlayCandidate {
  key: string;
  label: string;
  /** drawn on the price scale; false: an oscillator or another scale, listed with a note */
  onPrice: boolean;
  color: string;
}

/** The strategy's indicators and whether each can sit on the price chart (its value is of the price's size). */
export function overlayCandidates(meta: TeleMeta | null, bar: TeleBar | null): OverlayCandidate[] {
  const out: OverlayCandidate[] = [];
  const close = bar?.c ?? null;
  for (const b of meta?.b ?? []) {
    if (b.c !== "ind") continue;
    const v = bar?.x?.[b.k];
    const near = typeof v === "number" && close !== null && close !== 0 ? Math.abs(v - close) / Math.abs(close) < 0.5 : b.p === "price";
    out.push({ key: b.k, label: b.l, onPrice: b.p === "price" && near, color: PALETTE[out.length % PALETTE.length] });
  }
  return out;
}

export interface LineData {
  key: string;
  label: string;
  color: string;
  data: { time: number; value: number }[];
}

/** The open time of the chart candle (of `chartSeconds`) that holds the strategy bar closing at `t` (of `barSeconds`). */
export const candleTime = (t: number, barSeconds: number, chartSeconds: number): number => Math.floor((t - barSeconds) / chartSeconds) * chartSeconds;

/**
 * A series as chart points, one per chart candle (the last strategy bar inside it wins), strictly increasing. Telemetry stamps
 * the CLOSE of a bar; a chart candle is stamped with its open. Points on candle times keep the chart's bar spacing intact
 * whatever the strategy's own timeframe is.
 */
export function lineData(points: [number, number][] | undefined, barSeconds: number, chartSeconds: number): { time: number; value: number }[] {
  const out: { time: number; value: number }[] = [];
  for (const [t, v] of points ?? []) {
    const time = candleTime(t, barSeconds, chartSeconds);
    const last = out[out.length - 1];
    if (last && last.time === time) last.value = v;
    else if (!last || time > last.time) out.push({ time, value: v });
  }
  return out;
}

export interface OverlayMarker {
  time: number;
  position: "aboveBar" | "belowBar";
  shape: "arrowUp" | "arrowDown" | "circle" | "square";
  color: string;
  text: string;
}

/** Entry / exit / signal markers at the bar they belong to. At most the newest `MAX_MARKERS`, sorted by time. */
export function markersFrom(log: TeleLogEntry[], barSeconds: number, chartSeconds: number, kinds: { entries: boolean; exits: boolean; signals: boolean }): OverlayMarker[] {
  const out: OverlayMarker[] = [];
  for (const e of log) {
    const time = candleTime(e.bt, barSeconds, chartSeconds);
    if (e.kind === "entry" && kinds.entries) {
      const short = /SELL/i.test(e.text);
      out.push({ time, position: short ? "aboveBar" : "belowBar", shape: short ? "arrowDown" : "arrowUp", color: short ? "#ff5d73" : "#2ed3a0", text: short ? "Sell" : "Buy" });
    } else if (e.kind === "exit" && kinds.exits) {
      out.push({ time, position: "aboveBar", shape: "square", color: "#f5b84b", text: `Exit ${e.text}`.slice(0, 24) });
    } else if (e.kind === "signal" && kinds.signals) {
      out.push({ time, position: "belowBar", shape: "circle", color: "#8aa0b8", text: "" });
    }
  }
  out.sort((a, b) => a.time - b.time);
  return out.slice(-MAX_MARKERS);
}

export interface LevelLine {
  id: string;
  price: number;
  color: string;
  title: string;
}

/** The live stop loss / take profit / trailing / break-even lines of the open position (none when flat). */
export function levelLines(bar: TeleBar | null): LevelLine[] {
  if (!bar || !bar.p) return [];
  const out: LevelLine[] = [];
  for (const id of ["sl", "tp", "tr", "be"] as const) {
    const price = bar.l[id];
    if (typeof price !== "number") continue;
    if (id === "tr" && bar.l.ta !== true) continue; // a trailing level only counts once the trail is armed
    if (id === "be" && bar.l.ba !== true) continue;
    out.push({ id, price, color: LEVEL_COLORS[id], title: LEVEL_TITLES[id] });
  }
  return out;
}

// ---- the decision log -------------------------------------------------------------------------------

export interface LogFilter {
  /** kind ids; empty = all */
  kinds: string[];
  /** strategy ids; empty = all */
  strategies: string[];
  /** free text over the text and detail */
  query: string;
}

export const NO_LOG_FILTER: LogFilter = { kinds: [], strategies: [], query: "" };

export function filterLog(entries: TeleLogEntry[], f: LogFilter, limit = 150): TeleLogEntry[] {
  const q = f.query.trim().toLowerCase();
  const out = entries.filter(
    (e) =>
      (f.kinds.length === 0 || f.kinds.includes(e.kind)) &&
      (f.strategies.length === 0 || f.strategies.includes(e.s)) &&
      (q === "" || e.text.toLowerCase().includes(q) || e.detail.toLowerCase().includes(q)),
  );
  return out.slice(-limit).reverse(); // newest first
}
