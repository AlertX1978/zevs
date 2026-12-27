// Patch D75: the layout of a strategy tab of the Monitor, as pure functions.
//
// A strategy tab uses the same 24-column grid as the "All" tab (layout.ts: rows of 14 px, `fit`, `compact`), with two differences.
// A chart block names no coin: it names a SLOT, the position of a coin in the deployment (0 = its first coin), so the same layout
// fits every strategy. A slot the deployment has no coin for is not drawn and takes no room (the block stays in the stored layout).
// And only the blocks whose data belongs to one strategy exist here (`TAB_INFO_KINDS`): the account's balances, the account equity
// curve, the paged strategy ledger and the paper sessions are not offered. The server (platform/api/tab_layouts.py) enforces the
// same rules; `parseTabSpec` mirrors them so a layout the server returned is checked before it is drawn.
//
// A new kind of block is added to `TabPanel` here and to the server's list. Patch D77: the strategy's indicator chart ("indicators") is
// the second block that names a coin SLOT, like a chart: only `slot` and the box (its timeframe is kept in the page, it has no `fit`
// because, like a chart, it fills its cell and scrolls inside). Several may be on a layout (one per coin of the deployment).
//
// What a strategy tab opens with, in this order: the strategy's own stored layout, the shared layout ("for all strategies"), a
// generated default (`defaultTabSpec`).

import { CANDLE_INTERVALS, DEFAULT_CANDLE_INTERVAL } from "./candles.ts";
import {
  DEFAULT_H,
  DEFAULT_W,
  GRID_COLS,
  GRID_VERSION,
  INDICATORS_KIND,
  KIND_META,
  MAX_PANELS,
  MAX_ROWS,
  V3_LIMITS,
  applyPositions,
  type AnyPanel,
  type ChartKind,
  type GridItem,
  type InfoKind,
  type LayoutSpec,
  type PanelSpec,
} from "./layout.ts";

export const TAB_VERSION = 1;
/** a deployment has at most 20 coins */
export const MAX_SLOT = 19;
/** the blocks a strategy tab can hold, in page order; what is left out carries the whole account (equity, balances) or a paged list of the whole session (ledger, sessions) */
export const TAB_INFO_KINDS = ["deployments", "pnl", "decision", "positions", "history", "orders", "events"] as const satisfies readonly InfoKind[];
export type TabInfoKind = (typeof TAB_INFO_KINDS)[number];
export const isTabInfoKind = (s: unknown): s is TabInfoKind => typeof s === "string" && (TAB_INFO_KINDS as readonly string[]).includes(s);

interface Box {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface TabChart extends Box {
  kind: "chart";
  /** the position of the coin in the deployment: 0 = its first coin */
  slot: number;
  interval: string;
  chart: ChartKind;
  volume: boolean;
}

export interface TabInfo extends Box {
  kind: TabInfoKind;
  /** absent = on: the block is as high as its content needs, at most `h` */
  fit?: boolean;
}

/** Patch D77: the indicator chart of the coin at `slot` of the deployment */
export interface TabIndicators extends Box {
  kind: typeof INDICATORS_KIND;
  slot: number;
}

export type TabPanel = TabChart | TabInfo | TabIndicators;

export interface TabSpec {
  version: 1;
  /** absent = on */
  compact?: boolean;
  panels: TabPanel[];
}

export const isTabChart = (p: TabPanel): p is TabChart => p.kind === "chart";
export const isTabIndicators = (p: TabPanel): p is TabIndicators => p.kind === INDICATORS_KIND;
/** a block that names a coin slot (a chart or the indicator chart) */
export const isSlotBlock = (p: TabPanel): p is TabChart | TabIndicators => p.kind === "chart" || p.kind === INDICATORS_KIND;
export const isTabInfo = (p: TabPanel): p is TabInfo => !isSlotBlock(p);

/** The part of a chart block the "Configure" form changes. */
export type TabChartConfig = Pick<TabChart, "slot" | "interval" | "chart" | "volume">;

const PANEL_ID_RE = /^[A-Za-z0-9_-]{1,16}$/;
const CHART_KEYS = ["id", "kind", "slot", "interval", "chart", "volume", "x", "y", "w", "h"];
const INFO_KEYS = ["id", "kind", "fit", "x", "y", "w", "h"];
const INDICATORS_KEYS = ["id", "kind", "slot", "x", "y", "w", "h"];
const isInt = (n: unknown, lo: number, hi: number): n is number => typeof n === "number" && Number.isInteger(n) && n >= lo && n <= hi;
const isInterval = (s: unknown): s is string => typeof s === "string" && CANDLE_INTERVALS.some((i) => i.id === s);

/** A block exactly as the server accepts it, or null. */
export function parseTabPanel(x: unknown): TabPanel | null {
  if (!x || typeof x !== "object" || Array.isArray(x)) return null;
  const r = x as Record<string, unknown>;
  const lim = V3_LIMITS;
  if (typeof r.id !== "string" || !PANEL_ID_RE.test(r.id)) return null;
  if (!isInt(r.x, 0, lim.cols - lim.minW) || !isInt(r.y, 0, lim.maxRows - lim.minH)) return null;
  if (!isInt(r.w, lim.minW, lim.cols) || !isInt(r.h, lim.minH, lim.maxH)) return null;
  if (r.x + r.w > lim.cols || r.y + r.h > lim.maxRows) return null;
  const box = { x: r.x, y: r.y, w: r.w, h: r.h };
  if (r.kind === "chart") {
    if (Object.keys(r).some((k) => !CHART_KEYS.includes(k))) return null;
    if (!isInt(r.slot, 0, MAX_SLOT) || !isInterval(r.interval)) return null;
    if (r.chart !== "candles" && r.chart !== "line") return null;
    if (typeof r.volume !== "boolean") return null;
    return { id: r.id, kind: "chart", slot: r.slot, interval: r.interval, chart: r.chart, volume: r.volume, ...box };
  }
  if (r.kind === INDICATORS_KIND) {
    if (Object.keys(r).some((k) => !INDICATORS_KEYS.includes(k)) || !isInt(r.slot, 0, MAX_SLOT)) return null; // no fit, no interval, no chart type
    return { id: r.id, kind: INDICATORS_KIND, slot: r.slot, ...box };
  }
  if (!isTabInfoKind(r.kind) || Object.keys(r).some((k) => !INFO_KEYS.includes(k))) return null;
  if (r.fit !== undefined && typeof r.fit !== "boolean") return null;
  return { id: r.id, kind: r.kind, ...box, ...(r.fit === undefined ? {} : { fit: r.fit }) };
}

/** A layout document exactly as the server accepts it, or null when anything in it is invalid. */
export function parseTabSpec(x: unknown): TabSpec | null {
  if (!x || typeof x !== "object" || Array.isArray(x)) return null;
  const r = x as Record<string, unknown>;
  if (r.version !== TAB_VERSION) return null;
  if (Object.keys(r).some((k) => k !== "version" && k !== "panels" && k !== "compact")) return null;
  if (!Array.isArray(r.panels) || r.panels.length > MAX_PANELS) return null;
  if (r.compact !== undefined && typeof r.compact !== "boolean") return null;
  const panels: TabPanel[] = [];
  const ids = new Set<string>();
  const kinds = new Set<string>();
  const slots = new Set<number>();
  for (const p of r.panels) {
    const panel = parseTabPanel(p);
    if (!panel || ids.has(panel.id)) return null;
    ids.add(panel.id);
    if (isTabInfo(panel)) {
      if (kinds.has(panel.kind)) return null;
      kinds.add(panel.kind);
    }
    if (isTabIndicators(panel)) {
      if (slots.has(panel.slot)) return null; // one Indicators block per coin
      slots.add(panel.slot);
    }
    panels.push(panel);
  }
  return { version: TAB_VERSION, ...(r.compact === undefined ? {} : { compact: r.compact }), panels };
}

// ------------------------------------------------------------------------------------------------ the default

/** the blocks of the default arrangement that are not charts of a coin (Decision ... P&L) */
const DEFAULT_INFO = ["decision", "positions", "orders", "history", "events", "pnl"] as const;

/**
 * The default layout of a strategy tab for a deployment with `coinCount` coins: its chart(s), each followed directly by the
 * Indicators block of the same coin (Patch D77: for one coin both full width; for several, two coins per row and the indicator
 * blocks of that pair in the row under them), then Decision, Positions, Orders, Position history, Events, P&L. A layout holds
 * 24 blocks at most, so with very many coins only the first coins get an Indicators block (all 12 charts and 6 info blocks stay).
 */
export function defaultTabSpec(coinCount: number): TabSpec {
  // the taller block (room for the price pane, two sub-panes and the time axis) while the layout still fits the 600 rows, else the picker's height
  const tall = buildDefault(coinCount, DEFAULT_INDICATORS_H);
  return tall.panels.every((p) => p.y + p.h <= MAX_ROWS) ? tall : buildDefault(coinCount, KIND_META[INDICATORS_KIND].h);
}

/** the height of an Indicators block in the generated default (rows of 14 px): price pane, two sub-panes, the legend and the time axis fit */
export const DEFAULT_INDICATORS_H = 54;

/** How many of the coins the generated default draws a chart for have NO Indicators block (a layout holds 24 blocks at most). */
export function defaultTabOmitted(coinCount: number): number {
  const charts = Math.max(1, Math.min(coinCount, 12));
  return charts - Math.min(charts, Math.max(0, MAX_PANELS - charts - DEFAULT_INFO.length));
}

function buildDefault(coinCount: number, indicatorsH: number): TabSpec {
  const charts = Math.max(1, Math.min(coinCount, 12));
  const withIndicators = Math.min(charts, Math.max(0, MAX_PANELS - charts - DEFAULT_INFO.length));
  const wide = charts === 1;
  const ind = { h: indicatorsH };
  const panels: TabPanel[] = [];
  let y = 0;
  for (let first = 0; first < charts; first += wide ? 1 : 2) {
    const row = wide ? [first] : [first, first + 1].filter((n) => n < charts);
    for (const n of row) {
      panels.push({
        id: `c${n + 1}`,
        kind: "chart",
        slot: n,
        interval: DEFAULT_CANDLE_INTERVAL,
        chart: "candles",
        volume: true,
        x: wide ? 0 : (n % 2) * DEFAULT_W,
        y,
        w: wide ? GRID_COLS : DEFAULT_W,
        h: DEFAULT_H,
      });
    }
    y += DEFAULT_H;
    const below = row.filter((n) => n < withIndicators);
    for (const n of below) panels.push({ id: `i${n + 1}`, kind: INDICATORS_KIND, slot: n, x: wide ? 0 : (n % 2) * DEFAULT_W, y, w: wide ? GRID_COLS : DEFAULT_W, h: ind.h });
    if (below.length > 0) y += ind.h;
  }
  for (const kind of DEFAULT_INFO) {
    const meta = KIND_META[kind];
    panels.push({ id: kind, kind, x: 0, y, w: GRID_COLS, h: meta.h, fit: true });
    y += meta.h;
  }
  return { version: TAB_VERSION, compact: true, panels };
}

// ------------------------------------------------------------------------------------------------ the drawn view

/**
 * The layout the grid draws for a deployment whose coins are `coins`: every chart block with a coin at its slot becomes a chart of
 * that coin (as a layout of the "All" tab holds it), a block whose slot has no coin is left out (`absent` names it). Ids are kept.
 */
export function toView(spec: TabSpec, coins: readonly string[]): { view: LayoutSpec; absent: string[] } {
  const absent: string[] = [];
  const panels: AnyPanel[] = [];
  for (const p of spec.panels) {
    if (isTabInfo(p)) {
      panels.push(p);
      continue;
    }
    const coin = coins[p.slot];
    if (coin === undefined) {
      absent.push(p.id);
      continue;
    }
    if (isTabIndicators(p)) {
      panels.push({ id: p.id, kind: INDICATORS_KIND, coin, x: p.x, y: p.y, w: p.w, h: p.h });
      continue;
    }
    const chart: PanelSpec = { id: p.id, kind: "chart", instrument_id: coin, interval: p.interval, chart: p.chart, volume: p.volume, x: p.x, y: p.y, w: p.w, h: p.h };
    panels.push(chart);
  }
  return { view: { version: GRID_VERSION, ...(spec.compact === undefined ? {} : { compact: spec.compact }), panels }, absent };
}

/**
 * Take over the positions the grid reports (see `applyPositions`: the same limits and minimum sizes) for the blocks the grid draws;
 * a block that is not drawn keeps its place. The same object when nothing moved.
 */
export function tabApplyPositions(spec: TabSpec, coins: readonly string[], items: readonly GridItem[], folded: ReadonlySet<string> = new Set()): TabSpec {
  const { view } = toView(spec, coins);
  const next = applyPositions(view, items, folded);
  if (next === view) return spec;
  const byId = new Map(next.panels.map((p) => [p.id, p]));
  let changed = false;
  const panels = spec.panels.map((p): TabPanel => {
    const v = byId.get(p.id);
    if (!v || (v.x === p.x && v.y === p.y && v.w === p.w && v.h === p.h)) return p;
    changed = true;
    return { ...p, x: v.x, y: v.y, w: v.w, h: v.h };
  });
  return changed ? { ...spec, panels } : spec;
}

// ------------------------------------------------------------------------------------------------ edits

const bottomOf = (spec: TabSpec): number => spec.panels.reduce((m, p) => Math.max(m, p.y + p.h), 0);

function nextId(spec: TabSpec): string {
  const used = new Set(spec.panels.map((p) => p.id));
  for (let n = 1; ; n++) if (!used.has(`p${n}`)) return `p${n}`;
}

export const tabInfoKindsIn = (spec: TabSpec): Set<TabInfoKind> => new Set(spec.panels.filter(isTabInfo).map((p) => p.kind));

export function canAddTab(spec: TabSpec, kind: "chart" | typeof INDICATORS_KIND | TabInfoKind): boolean {
  if (spec.panels.length >= MAX_PANELS) return false;
  return kind === "chart" || kind === INDICATORS_KIND || !tabInfoKindsIn(spec).has(kind);
}

/** A new chart block of coin slot `slot` below the others (unchanged when the layout is full or the slot is out of range). */
export function tabAddChart(spec: TabSpec, slot: number): TabSpec {
  if (spec.panels.length >= MAX_PANELS || !isInt(slot, 0, MAX_SLOT)) return spec;
  const y = Math.min(bottomOf(spec), MAX_ROWS - DEFAULT_H);
  const panel: TabChart = { id: nextId(spec), kind: "chart", slot, interval: DEFAULT_CANDLE_INTERVAL, chart: "candles", volume: true, x: 0, y, w: DEFAULT_W, h: DEFAULT_H };
  return { ...spec, panels: [...spec.panels, panel] };
}

/** Patch D77: a new indicator block of coin slot `slot` below the others (unchanged when the layout is full or the slot is out of range). */
export function tabAddIndicators(spec: TabSpec, slot: number): TabSpec {
  if (spec.panels.length >= MAX_PANELS || !isInt(slot, 0, MAX_SLOT) || spec.panels.some((p) => isTabIndicators(p) && p.slot === slot)) return spec;
  const meta = KIND_META[INDICATORS_KIND];
  const y = Math.min(bottomOf(spec), MAX_ROWS - meta.h);
  const panel: TabIndicators = { id: nextId(spec), kind: INDICATORS_KIND, slot, x: 0, y, w: meta.w, h: meta.h };
  return { ...spec, panels: [...spec.panels, panel] };
}

/** A new info block below the others (unchanged when the kind is already there or the layout is full). */
export function tabAddInfo(spec: TabSpec, kind: TabInfoKind): TabSpec {
  if (!isTabInfoKind(kind) || !canAddTab(spec, kind)) return spec;
  const meta = KIND_META[kind];
  const used = new Set(spec.panels.map((p) => p.id));
  const id = used.has(kind) ? nextId(spec) : kind;
  const y = Math.min(bottomOf(spec), MAX_ROWS - meta.h);
  return { ...spec, panels: [...spec.panels, { id, kind, x: 0, y, w: meta.w, h: meta.h, fit: true }] };
}

export function tabRemove(spec: TabSpec, id: string): TabSpec {
  if (!spec.panels.some((p) => p.id === id)) return spec;
  return { ...spec, panels: spec.panels.filter((p) => p.id !== id) };
}

/** Change one chart block (invalid values are ignored); the same object when nothing changes. An indicator block only has its coin slot. */
export function tabConfigure(spec: TabSpec, id: string, patch: Partial<TabChartConfig>): TabSpec {
  let changed = false;
  const panels = spec.panels.map((p): TabPanel => {
    if (p.id !== id || !isSlotBlock(p)) return p;
    if (isTabIndicators(p)) {
      if (patch.slot === undefined || !isInt(patch.slot, 0, MAX_SLOT) || patch.slot === p.slot || spec.panels.some((q) => isTabIndicators(q) && q.slot === patch.slot)) return p;
      changed = true;
      return { ...p, slot: patch.slot };
    }
    const next = { ...p };
    if (patch.slot !== undefined && isInt(patch.slot, 0, MAX_SLOT)) next.slot = patch.slot;
    if (patch.interval !== undefined && isInterval(patch.interval)) next.interval = patch.interval;
    if (patch.chart === "candles" || patch.chart === "line") next.chart = patch.chart;
    if (typeof patch.volume === "boolean") next.volume = patch.volume;
    if (next.slot === p.slot && next.interval === p.interval && next.chart === p.chart && next.volume === p.volume) return p;
    changed = true;
    return next;
  });
  return changed ? { ...spec, panels } : spec;
}

export function tabSetFit(spec: TabSpec, id: string, on: boolean): TabSpec {
  let changed = false;
  const panels = spec.panels.map((p): TabPanel => {
    if (p.id !== id || !isTabInfo(p) || (p.fit !== false) === on) return p;
    changed = true;
    return { ...p, fit: on };
  });
  return changed ? { ...spec, panels } : spec;
}

export function tabSetCompact(spec: TabSpec, on: boolean): TabSpec {
  if ((spec.compact !== false) === on) return spec;
  return { ...spec, compact: on };
}

// ------------------------------------------------------------------------------------------------ canonical form

/** The form sent to the server and compared: blocks ordered by row, column, id; a fixed key order; `fit` and `compact` written out. */
export function canonicalTab(spec: TabSpec): TabSpec {
  const panels = [...spec.panels]
    .sort((a, b) => a.y - b.y || a.x - b.x || a.id.localeCompare(b.id))
    .map((p): TabPanel => {
      if (isTabChart(p)) return { id: p.id, kind: "chart", slot: p.slot, interval: p.interval, chart: p.chart, volume: p.volume, x: p.x, y: p.y, w: p.w, h: p.h };
      if (isTabIndicators(p)) return { id: p.id, kind: INDICATORS_KIND, slot: p.slot, x: p.x, y: p.y, w: p.w, h: p.h };
      return { id: p.id, kind: p.kind, x: p.x, y: p.y, w: p.w, h: p.h, fit: p.fit !== false };
    });
  return { version: TAB_VERSION, compact: spec.compact !== false, panels };
}

export const sameTab = (a: TabSpec, b: TabSpec): boolean => JSON.stringify(canonicalTab(a)) === JSON.stringify(canonicalTab(b));

/** What the Monitor holds for one strategy: its own layout and the shared one (each null when none is stored or it is unreadable). */
export interface TabLayouts {
  own: TabSpec | null;
  ownInvalid: boolean;
  shared: TabSpec | null;
  sharedInvalid: boolean;
  /** how many strategies have a layout of their own (the shared layout is not counted) */
  ownCount: number;
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** One stored layout of the answer: the document, or null when none is stored; `invalid` when one is stored but unreadable. */
function slot(v: unknown): { spec: TabSpec | null; invalid: boolean } {
  if (!isObj(v)) return { spec: null, invalid: false };
  const spec = v.invalid === true ? null : parseTabSpec(v.spec);
  return { spec, invalid: v.invalid === true || spec === null };
}

/** The answer of `GET /monitor/tab-layouts/{strategy_id}` (an unknown shape gives "nothing stored", never an error). */
export function parseTabLayouts(v: unknown): TabLayouts {
  const o = isObj(v) ? v : {};
  const own = slot(o.own);
  const shared = slot(o.shared);
  const count = typeof o.own_count === "number" && Number.isFinite(o.own_count) && o.own_count >= 0 ? Math.floor(o.own_count) : 0;
  return { own: own.spec, ownInvalid: own.invalid, shared: shared.spec, sharedInvalid: shared.invalid, ownCount: count };
}

/** The layout a strategy tab opens with and where it came from. */
export function openTabSpec(stored: TabLayouts | null, coinCount: number): { spec: TabSpec; source: "own" | "shared" | "default" } {
  if (stored?.own) return { spec: stored.own, source: "own" };
  if (stored?.shared) return { spec: stored.shared, source: "shared" };
  return { spec: defaultTabSpec(coinCount), source: "default" };
}
