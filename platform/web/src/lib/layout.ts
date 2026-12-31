// Monitor layouts (Patch 4.1): the model of a custom chart layout, as pure functions.
// A layout is data (never code): a list of panels on a 12-column grid. The same rules are enforced by
// platform-api (platform/api/layouts.py), which stores named layouts; `parseSpec` mirrors them so a layout the
// server returned (or the browser holds) is checked before it is drawn. The default layout is today's cards:
// one panel per instrument the Monitor knows, two per row, candles with volume and the live 1-second interval.
//
// Patch 5.4: every panel of the Monitor is part of the layout, not only the charts. A panel has a `kind`: "chart" (the 4.1
// panels; `kind` is simply absent in a 4.1 document) or one of the single-instance info panels (deployments, P&L, equity and
// drawdown, decision, balances, positions, orders, events, previous paper sessions). Spec version 1 = charts only (as in
// 4.1); version 2 = panels may have a kind. A version 1 layout opens as version 2 with the info panels appended below the
// charts, in the order of today's page, so nothing disappears (`openSpec`).
//
// Patch D43: one more info panel, "history" (Position history: the closed positions of the running session), listed after
// "positions". It has no spec version of its own: a layout that holds it is an ordinary version 2 document (an older page
// leaves the unknown kind out with a note, see `parseSaved`). A version 2 layout saved BEFORE it existed opens as saved, as
// the rule above says, and that would hide the new panel from whoever uses a saved layout; so `missingLateKinds` names the
// panels added later that such a layout lacks, and the Monitor draws them under the grid (like the panels that do not fit)
// with a note, until the user adds them to the grid or hides them.
//
// Patch D53: one more info panel, "ledger" (Strategy ledger: the ended strategy runs), listed after "events" and before the
// previous paper sessions. Same rules as "history": an ordinary version 2 panel, and a late panel for layouts saved before it.

//
// Patch D74: spec version 3, a finer grid. 24 columns (twice as many) and rows of 14 px (a third of the old 42 px step), so a
// block can be placed and sized in fine steps. Versions 1 and 2 stay valid with their OWN limits (12 columns, rows of 42 px);
// when one is opened it is converted exactly (`migrateToV3`: x and w times 2, y and h times 3) and it is stored as version 3 only
// when the user saves. Version 3 adds two optional settings: `fit` on an info panel (the panel is as high as its content needs, at
// most its stored height) and `compact` on the layout (vertical gaps close by themselves; off = free placement).
//
// Patch D77: one more block kind, "indicators" (the multi-pane chart of one strategy's indicator values). It is single-instance like
// an info panel, but it exists in version 3 documents only, it has NO `fit` (like a chart it has no natural height: it fills its cell
// and scrolls inside), it names no coin (on the "All" tab it follows the page's strategy and coin filter; in a strategy tab it names a
// coin slot, see tab-layout.ts) and its timeframe is kept in the page, not in the layout. It is not in `INFO_KINDS` (so the default
// arrangement, "Reset to default" and the number of panels a default layout leaves room for stay exactly as they were); the picker lists it.

import { CANDLE_INTERVALS, DEFAULT_CANDLE_INTERVAL } from "./candles.ts";
import { INSTRUMENT_ID_RE } from "./instruments.ts";

export const SPEC_VERSION = 1;
/** the version of a layout whose panels may have a `kind` (Patch 5.4) */
export const KINDS_VERSION = 2;
/** Patch D74: the 24-column grid with rows of 14 px; panels may have `fit`, the layout `compact` */
export const GRID_VERSION = 3;
export const GRID_COLS = 24;
export const MAX_PANELS = 24;
export const MAX_LAYOUTS = 50;
export const MAX_ROWS = 600;
export const MIN_W = 4;
export const MIN_H = 6;
export const MAX_H = 180;
/** one grid row in pixels, and the visible gap between two blocks (each block keeps half of it, 7 px, as padding inside its cell) */
export const ROW_HEIGHT = 14;
export const GRID_GAP = 14;
export const CELL_PAD = GRID_GAP / 2;
export const DEFAULT_W = 12;
export const DEFAULT_H = 33;
export const NAME_MAX = 64;
/** a block that follows its content is never drawn lower than this many rows (a header and a line) */
export const FIT_MIN_ROWS = 3;
/** the rows a folded block takes until its header has been measured (about the old 70 px) */
export const FOLDED_FALLBACK_ROWS = 6;
/** below this container width the blocks are stacked in one column, in the order of the layout */
export const NARROW_PX = 640;

/** The limits of a spec version: versions 1 and 2 keep the 12-column grid they were saved on. */
export interface GridLimits {
  cols: number;
  minW: number;
  minH: number;
  maxH: number;
  maxRows: number;
}
export const LEGACY_LIMITS: GridLimits = { cols: 12, minW: 2, minH: 6, maxH: 60, maxRows: 200 };
export const V3_LIMITS: GridLimits = { cols: GRID_COLS, minW: MIN_W, minH: MIN_H, maxH: MAX_H, maxRows: MAX_ROWS };
export const limitsFor = (version: number): GridLimits => (version === GRID_VERSION ? V3_LIMITS : LEGACY_LIMITS);
/** the exact factors of the version 1 / 2 to 3 conversion: a column is half as wide, a row a third as high */
export const MIGRATE_X = 2;
export const MIGRATE_Y = 3;

export type ChartKind = "candles" | "line";

/** The single-instance info panels, in the order of the page (Patch 5.4). */
export const INFO_KINDS = ["deployments", "pnl", "equity", "decision", "balances", "positions", "history", "orders", "events", "ledger", "sessions"] as const;
/** Patch D77: the block kind of the indicator chart (version 3 only, no `fit`) */
export const INDICATORS_KIND = "indicators" as const;
export type InfoKind = (typeof INFO_KINDS)[number] | typeof INDICATORS_KIND;
export type PanelKind = "chart" | InfoKind;
export const isInfoKind = (s: unknown): s is InfoKind => typeof s === "string" && ((INFO_KINDS as readonly string[]).includes(s) || s === INDICATORS_KIND);
/** the kinds the picker offers, in order: the info panels of the page, then the indicator chart */
export const PICKER_KINDS: readonly InfoKind[] = [...INFO_KINDS, INDICATORS_KIND];

/** What the picker and the edit bar call a panel, and its size: default (w x h) and minimum (the grid refuses to resize below it). */
export interface KindMeta {
  label: string;
  w: number;
  h: number;
  minW: number;
  minH: number;
}
// (Patch D74: the sizes of the 12-column grid, 2 times wider and 3 times higher on the 24-column grid.)
export const KIND_META: Record<PanelKind, KindMeta> = {
  chart: { label: "Chart", w: DEFAULT_W, h: DEFAULT_H, minW: MIN_W, minH: 3 * 6 },
  deployments: { label: "Deployments", w: 24, h: 27, minW: 8, minH: 18 },
  pnl: { label: "P&L per strategy", w: 24, h: 30, minW: 8, minH: 18 },
  equity: { label: "Equity and drawdown", w: 24, h: 45, minW: 8, minH: 30 },
  decision: { label: "Decision", w: 24, h: 48, minW: 8, minH: 24 },
  balances: { label: "Balances", w: 12, h: 27, minW: 6, minH: 18 },
  positions: { label: "Positions", w: 12, h: 27, minW: 6, minH: 18 },
  history: { label: "Position history", w: 24, h: 36, minW: 8, minH: 18 },
  orders: { label: "Orders", w: 24, h: 33, minW: 8, minH: 18 },
  events: { label: "Events", w: 24, h: 33, minW: 8, minH: 18 },
  ledger: { label: "Strategy ledger", w: 24, h: 39, minW: 8, minH: 18 },
  sessions: { label: "Previous paper sessions", w: 24, h: 36, minW: 8, minH: 18 },
  indicators: { label: "Indicators", w: 24, h: 45, minW: 8, minH: 24 },
};

interface PanelBox {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

/** A chart panel (every panel of a 4.1 layout). `kind` is absent in a version 1 document. */
export interface PanelSpec extends PanelBox {
  kind?: "chart";
  instrument_id: string;
  interval: string;
  chart: ChartKind;
  volume: boolean;
}

/**
 * An info panel: a kind, a place and (version 3) `fit`. Single-instance: a layout holds each kind at most once.
 * `fit` (absent = on): the panel is drawn as high as its content needs, at most `h`.
 */
export interface InfoPanelSpec extends PanelBox {
  kind: InfoKind;
  /** never on "indicators" */
  fit?: boolean;
  /** Patch D77, what a strategy tab draws (never stored, never parsed): the coin an "indicators" block of that tab charts */
  coin?: string;
}

export type AnyPanel = PanelSpec | InfoPanelSpec;
export const isChart = (p: AnyPanel): p is PanelSpec => p.kind === undefined || p.kind === "chart";
export const kindOf = (p: AnyPanel): PanelKind => p.kind ?? "chart";
/** Patch D77: a block that draws its own header and card and fills its cell (a chart, the indicator chart) instead of getting the grid's edit bar with "Fit to content" */
export const ownsCell = (p: AnyPanel): boolean => isChart(p) || p.kind === INDICATORS_KIND;

/** `P` narrows the panels (the default layout and a chart-only document hold chart panels only). */
export interface LayoutSpec<P extends AnyPanel = AnyPanel> {
  version: 1 | 2 | 3;
  /** version 3 only: vertical gaps close by themselves (absent = on); off = free placement, blocks never overlap */
  compact?: boolean;
  panels: P[];
}

/** A layout as platform-api returns it. */
export interface SavedLayout {
  id: string;
  name: string;
  is_default: boolean;
  created_at: number;
  updated_at: number;
  /** an empty document when `invalid` */
  spec: LayoutSpec;
  /** the stored document is unreadable (the server flags it): listed so it can be deleted or overwritten */
  invalid?: boolean;
  /** panels of a kind this page does not know (a newer platform-api) that were left out */
  dropped?: number;
}

/** The part of a chart panel the "Configure" form changes. */
export type PanelConfig = Pick<PanelSpec, "instrument_id" | "interval" | "chart" | "volume">;

/** A position as the grid library reports it. */
export interface GridItem {
  i: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

const PANEL_ID_RE = /^[A-Za-z0-9_-]{1,16}$/;
const CHART_KEYS = ["id", "instrument_id", "interval", "chart", "volume", "x", "y", "w", "h"];
const PANEL_KEYS = [...CHART_KEYS, "kind"];
const INFO_KEYS = ["id", "kind", "x", "y", "w", "h"];
const INFO_KEYS_V3 = [...INFO_KEYS, "fit"];

export const isInstrumentId = (s: unknown): s is string => typeof s === "string" && INSTRUMENT_ID_RE.test(s);
const isInterval = (s: unknown): s is string => typeof s === "string" && CANDLE_INTERVALS.some((i) => i.id === s);
const isInt = (n: unknown, lo: number, hi: number): n is number => typeof n === "number" && Number.isInteger(n) && n >= lo && n <= hi;

/**
 * A panel exactly as the server accepts it, or null (unknown keys, bad values and out-of-grid boxes are rejected). The limits are
 * those of the document's `version` (1 and 2: the 12-column grid; 3: the 24-column grid); `fit` exists in version 3 only, on info panels.
 */
export function parsePanel(x: unknown, version: number = GRID_VERSION): AnyPanel | null {
  if (!x || typeof x !== "object" || Array.isArray(x)) return null;
  const r = x as Record<string, unknown>;
  const lim = limitsFor(version);
  if (typeof r.id !== "string" || !PANEL_ID_RE.test(r.id)) return null;
  if (!isInt(r.x, 0, lim.cols - lim.minW) || !isInt(r.y, 0, lim.maxRows - lim.minH)) return null;
  if (!isInt(r.w, lim.minW, lim.cols) || !isInt(r.h, lim.minH, lim.maxH)) return null;
  if (r.x + r.w > lim.cols || r.y + r.h > lim.maxRows) return null;
  const box = { x: r.x, y: r.y, w: r.w, h: r.h };
  if (r.kind !== undefined && r.kind !== "chart") {
    const keys = version === GRID_VERSION ? INFO_KEYS_V3 : INFO_KEYS;
    if (!isInfoKind(r.kind) || Object.keys(r).some((k) => !keys.includes(k))) return null;
    if (r.kind === INDICATORS_KIND) {
      if (version !== GRID_VERSION || r.fit !== undefined) return null; // version 3 only, and no `fit`
      return { id: r.id, kind: r.kind, ...box };
    }
    if (r.fit !== undefined && typeof r.fit !== "boolean") return null;
    return { id: r.id, kind: r.kind, ...box, ...(r.fit === undefined ? {} : { fit: r.fit }) };
  }
  if (Object.keys(r).some((k) => !PANEL_KEYS.includes(k))) return null;
  if (!isInstrumentId(r.instrument_id) || !isInterval(r.interval)) return null;
  if (r.chart !== "candles" && r.chart !== "line") return null;
  if (typeof r.volume !== "boolean") return null;
  const chart: PanelSpec = { id: r.id, instrument_id: r.instrument_id, interval: r.interval, chart: r.chart, volume: r.volume, ...box };
  return r.kind === "chart" ? { ...chart, kind: "chart" } : chart;
}

/**
 * A layout document exactly as the server accepts it, or null when anything in it is invalid. Version 1 is the 4.1
 * document (charts only); version 2 may hold info panels, each kind at most once; version 3 is the 24-column grid and may
 * carry `compact` (the layout) and `fit` (an info panel).
 */
export function parseSpec(x: unknown): LayoutSpec | null {
  if (!x || typeof x !== "object" || Array.isArray(x)) return null;
  const r = x as Record<string, unknown>;
  const version = r.version;
  if (version !== SPEC_VERSION && version !== KINDS_VERSION && version !== GRID_VERSION) return null;
  if (Object.keys(r).some((k) => k !== "version" && k !== "panels" && !(version === GRID_VERSION && k === "compact"))) return null;
  if (!Array.isArray(r.panels) || r.panels.length > MAX_PANELS) return null;
  if (r.compact !== undefined && typeof r.compact !== "boolean") return null;
  const panels: AnyPanel[] = [];
  const seen = new Set<string>();
  const kinds = new Set<string>();
  for (const p of r.panels) {
    const panel = parsePanel(p, version);
    if (!panel || seen.has(panel.id)) return null;
    seen.add(panel.id);
    if (!isChart(panel)) {
      if (version === SPEC_VERSION || kinds.has(panel.kind)) return null; // info panels need version 2 and exist once
      kinds.add(panel.kind);
    }
    panels.push(panel);
  }
  return { version, ...(r.compact === undefined ? {} : { compact: r.compact }), panels };
}

/** A panel of a kind this page does not know (a newer platform-api): left out of a saved layout, with a note. */
function unknownKind(p: unknown): boolean {
  if (!p || typeof p !== "object") return false;
  const k = (p as Record<string, unknown>).kind;
  return typeof k === "string" && k !== "chart" && !isInfoKind(k);
}

/** A saved layout from the API, or null when it is malformed (the page then ignores it). */
export function parseSaved(x: unknown): SavedLayout | null {
  if (!x || typeof x !== "object") return null;
  const r = x as Record<string, unknown>;
  if (typeof r.id !== "string" || typeof r.name !== "string" || r.name.length === 0) return null;
  let source: unknown = r.spec;
  let dropped = 0;
  const doc = r.spec as Record<string, unknown> | null;
  if (doc && typeof doc === "object" && Array.isArray(doc.panels)) {
    const known = doc.panels.filter((p) => !unknownKind(p));
    dropped = doc.panels.length - known.length;
    if (dropped > 0) source = { ...doc, panels: known };
  }
  const parsed = parseSpec(source);
  // the server marks an unreadable row `invalid` (spec null); any other unreadable spec is flagged here
  const spec = parsed ?? { version: SPEC_VERSION, panels: [] };
  const invalid = parsed === null;
  return {
    invalid,
    ...(parsed && dropped > 0 ? { dropped } : {}),
    id: r.id,
    name: r.name,
    is_default: r.is_default === true,
    created_at: typeof r.created_at === "number" ? r.created_at : 0,
    updated_at: typeof r.updated_at === "number" ? r.updated_at : 0,
    spec,
  };
}

/** A name the server accepts: 1-64 characters after trimming, no control characters; otherwise the problem as text. */
export function nameProblem(name: string): string | null {
  const t = name.trim();
  if (t.length === 0) return "Enter a name for the layout.";
  if ([...t].length > NAME_MAX) return `Use at most ${NAME_MAX} characters.`;
  if (/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/.test(t)) return "The name must not contain control or direction-override characters.";
  return null;
}

/** A short deterministic id for the panel of an instrument in the default layout (stable while instruments come and go). */
function defaultPanelId(instrumentId: string): string {
  let h = 2166136261;
  for (let i = 0; i < instrumentId.length; i++) {
    h ^= instrumentId.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return `d${h.toString(36)}`;
}

/** Today's chart cards: one per known instrument (alphabetical), two per row, candles with volume, 1 s live. */
export function defaultLayout(instrumentIds: readonly string[], limit = MAX_PANELS): LayoutSpec<PanelSpec> {
  const ids = [...new Set(instrumentIds)].filter(isInstrumentId).sort().slice(0, limit);
  const panels = ids.map((instrument_id, n) => ({
    id: defaultPanelId(instrument_id),
    instrument_id,
    interval: DEFAULT_CANDLE_INTERVAL,
    chart: "candles" as const,
    volume: true,
    x: (n % 2) * DEFAULT_W,
    y: Math.floor(n / 2) * DEFAULT_H,
    w: DEFAULT_W,
    h: DEFAULT_H,
  }));
  return { version: GRID_VERSION, panels };
}

/** The lowest free row below every panel. */
function bottomOf(spec: LayoutSpec): number {
  return spec.panels.reduce((m, p) => Math.max(m, p.y + p.h), 0);
}

export function nextPanelId(spec: LayoutSpec): string {
  const used = new Set(spec.panels.map((p) => p.id));
  for (let n = 1; ; n++) if (!used.has(`p${n}`)) return `p${n}`;
}

/** The info panels of a layout. */
export const infoKindsIn = (spec: LayoutSpec): Set<InfoKind> => new Set(spec.panels.filter((p): p is InfoPanelSpec => !isChart(p)).map((p) => p.kind));

/** A new chart panel below the others; the layout is returned unchanged when it already has the maximum number of panels. */
export function addPanel<P extends AnyPanel>(spec: LayoutSpec<P>, instrumentId: string): LayoutSpec<P | PanelSpec> {
  if (spec.panels.length >= MAX_PANELS || !isInstrumentId(instrumentId)) return spec;
  const y = Math.min(bottomOf(spec), MAX_ROWS - DEFAULT_H);
  const panel: PanelSpec = { id: nextPanelId(spec), instrument_id: instrumentId, interval: DEFAULT_CANDLE_INTERVAL, chart: "candles", volume: true, x: 0, y, w: DEFAULT_W, h: DEFAULT_H };
  return { ...spec, panels: [...spec.panels, panel] };
}

/** A new info panel below the others; unchanged when the kind is already on the layout (single-instance) or the layout is full. */
export function addInfoPanel(spec: LayoutSpec, kind: InfoKind): LayoutSpec {
  if (!isInfoKind(kind) || spec.panels.length >= MAX_PANELS || infoKindsIn(spec).has(kind)) return spec;
  const meta = KIND_META[kind];
  const used = new Set(spec.panels.map((p) => p.id));
  const id = used.has(kind) ? nextPanelId(spec) : kind;
  const y = Math.min(bottomOf(spec), MAX_ROWS - meta.h);
  const panel: InfoPanelSpec = kind === INDICATORS_KIND ? { id, kind, x: 0, y, w: meta.w, h: meta.h } : { id, kind, x: 0, y, w: meta.w, h: meta.h, fit: true };
  return { ...spec, version: GRID_VERSION, panels: [...spec.panels, panel] };
}

/** Which of the picker's panel types can be added now: a chart while there is room, an info panel while it is not on the layout. */
export function canAdd(spec: LayoutSpec, kind: PanelKind): boolean {
  if (spec.panels.length >= MAX_PANELS) return false;
  return kind === "chart" || !infoKindsIn(spec).has(kind);
}

/**
 * The coin the picker preselects: the first of `instrumentIds` (as listed) that has no chart panel yet, else the first.
 * A coin already on the layout stays selectable (the same coin at another interval is valid).
 */
export function firstUnusedCoin(spec: LayoutSpec, instrumentIds: readonly string[]): string | undefined {
  const used = new Set(spec.panels.filter(isChart).map((p) => p.instrument_id));
  return instrumentIds.find((i) => !used.has(i)) ?? instrumentIds[0];
}

/** The Monitor's coin picker order: coins without a chart panel first, those already on the layout last (still selectable). */
export function coinChoices(spec: LayoutSpec, instrumentIds: readonly string[]): { id: string; onLayout: boolean }[] {
  const used = new Set(spec.panels.filter(isChart).map((p) => p.instrument_id));
  const all = [...new Set(instrumentIds)];
  return [...all.filter((i) => !used.has(i)).map((id) => ({ id, onLayout: false })), ...all.filter((i) => used.has(i)).map((id) => ({ id, onLayout: true }))];
}

export function removePanel<P extends AnyPanel>(spec: LayoutSpec<P>, id: string): LayoutSpec<P> {
  if (!spec.panels.some((p) => p.id === id)) return spec;
  return { ...spec, panels: spec.panels.filter((p) => p.id !== id) };
}

/** Change the configuration of one chart panel (invalid values are ignored); the same object when nothing changes. */
export function configurePanel<P extends AnyPanel>(spec: LayoutSpec<P>, id: string, patch: Partial<PanelConfig>): LayoutSpec<P> {
  let changed = false;
  const panels = spec.panels.map((p): P => {
    if (p.id !== id || !isChart(p)) return p;
    const next = { ...p };
    if (patch.instrument_id !== undefined && isInstrumentId(patch.instrument_id)) next.instrument_id = patch.instrument_id;
    if (patch.interval !== undefined && isInterval(patch.interval)) next.interval = patch.interval;
    if (patch.chart === "candles" || patch.chart === "line") next.chart = patch.chart;
    if (typeof patch.volume === "boolean") next.volume = patch.volume;
    if (CHART_KEYS.every((k) => next[k as keyof PanelSpec] === p[k as keyof PanelSpec])) return p;
    changed = true;
    return next as P;
  });
  return changed ? { ...spec, panels } : spec;
}

const clamp = (n: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, Math.round(n)));

/** An info panel follows its content unless `fit` is off; a chart has no natural height and never does. */
export const panelFit = (p: AnyPanel): boolean => !isChart(p) && p.kind !== INDICATORS_KIND && p.fit !== false;

/** What the page knows about the panels besides the layout: editing, which are folded, how many rows each one's content needs. */
export interface ShownView {
  editing: boolean;
  folded: ReadonlySet<string>;
  /** panel id -> rows its content needs (see `rowsForPx`); a panel not measured yet is drawn at its stored height */
  measured: ReadonlyMap<string, number>;
  /** the default view: a chart card keeps its natural height (as the page always drew it), whatever its stored height */
  naturalCharts?: boolean;
  /** a narrow window: the deployments card is as high as its rows, so no Stop or Kill button waits inside a scrolling box */
  wholeDeployments?: boolean;
}

/** The grid rows that give a block (a card with 7 px of cell padding above and below) a visible height of at least `px`. */
export const rowsForPx = (px: number): number => Math.max(1, Math.ceil((px + GRID_GAP) / ROW_HEIGHT));

/**
 * How many rows a panel is drawn with. The stored `h` is the maximum, never changed by this. A folded panel takes the rows of
 * its header only. Editing shows every other panel at its set size. A panel that follows its content is as high as the content
 * (at least FIT_MIN_ROWS) but at most `h`, and no room at all while it draws nothing (measured 0); a chart and a panel with
 * `fit` off keep `h`.
 */
export function shownHeight(p: AnyPanel, view: ShownView): number {
  const measured = view.measured.get(p.id);
  if (view.folded.has(p.id)) return Math.min(p.h, Math.max(FIT_MIN_ROWS, measured ?? FOLDED_FALLBACK_ROWS));
  if (view.naturalCharts && !view.editing && isChart(p) && measured !== undefined) return Math.max(FIT_MIN_ROWS, measured); // not capped: the card grows with its content
  if (view.wholeDeployments && !view.editing && kindOf(p) === "deployments" && measured) return Math.max(FIT_MIN_ROWS, measured);
  if (view.editing || !panelFit(p) || measured === undefined) return p.h;
  if (measured === 0) return 0; // it draws nothing: no room, and the blocks below move up
  return Math.min(p.h, Math.max(FIT_MIN_ROWS, measured));
}

/**
 * Take over the positions the grid library reports after a drag, a resize, an add, a remove or its own compaction: every panel
 * the grid knows, not only the one the user touched. Values are clamped into the bounds the server enforces and the panel kind's
 * minimum size; panels the grid does not know keep their place; the SAME object is returned when nothing moved (the grid reports
 * its layout on every render, which must not loop). A `folded` panel is drawn only as a header: its stored size is kept, only
 * its place is taken. (While editing every other panel is drawn at its stored height, so the height the grid reports is the set one.)
 */
export function applyPositions<P extends AnyPanel>(spec: LayoutSpec<P>, items: readonly GridItem[], folded: ReadonlySet<string> = new Set()): LayoutSpec<P> {
  const byId = new Map(items.map((it) => [it.i, it]));
  let changed = false;
  const panels = spec.panels.map((p): P => {
    const it = byId.get(p.id);
    if (!it) return p;
    const meta = KIND_META[kindOf(p)];
    const shrunk = folded.has(p.id);
    const w = clamp(it.w, Math.max(MIN_W, meta.minW), GRID_COLS);
    const h = shrunk ? p.h : clamp(it.h, Math.max(MIN_H, meta.minH), MAX_H);
    const x = clamp(it.x, 0, GRID_COLS - w);
    const y = clamp(it.y, 0, MAX_ROWS - h);
    if (x === p.x && y === p.y && w === p.w && h === p.h) return p;
    changed = true;
    return { ...p, x, y, w, h } as P;
  });
  return changed ? { ...spec, panels } : spec;
}

/** An item as the grid library gets it. */
export type GridInput = GridItem & { minW: number; minH: number; maxH: number };

/**
 * The grid library's items for a layout, at the heights they are DRAWN with (`shownHeight`). While editing a block can be
 * resized between its kind's minimum and the maximum; outside editing (and for a folded block) the size is fixed.
 */
export function toGridItems(spec: LayoutSpec, view: ShownView): GridInput[] {
  return spec.panels.map((p) => {
    const meta = KIND_META[kindOf(p)];
    const h = shownHeight(p, view);
    const free = view.editing && !view.folded.has(p.id);
    return {
      i: p.id,
      x: p.x,
      y: p.y,
      w: p.w,
      h,
      minW: Math.max(MIN_W, meta.minW),
      minH: free ? Math.max(MIN_H, meta.minH) : h,
      maxH: free ? MAX_H : h,
    };
  });
}

/** One column, in the order of the layout (top to bottom, then left to right): what a narrow window shows. */
export function stackedItems(items: readonly GridInput[]): GridInput[] {
  const sorted = [...items].sort((a, b) => a.y - b.y || a.x - b.x || a.i.localeCompare(b.i));
  let y = 0;
  return sorted.map((it) => {
    const out = { ...it, x: 0, y, w: 1, minW: 1 };
    y += it.h;
    return out;
  });
}

/** Turn a panel's `fit` on or off (an info panel only); the same object when nothing changes. */
export function setFit<P extends AnyPanel>(spec: LayoutSpec<P>, id: string, on: boolean): LayoutSpec<P> {
  let changed = false;
  const panels = spec.panels.map((p): P => {
    if (p.id !== id || isChart(p) || p.kind === INDICATORS_KIND || (p.fit !== false) === on) return p;
    changed = true;
    return { ...p, fit: on };
  });
  return changed ? { ...spec, panels } : spec;
}

/** Turn "close vertical gaps automatically" on or off for the layout; the same object when nothing changes. */
export function setCompact<P extends AnyPanel>(spec: LayoutSpec<P>, on: boolean): LayoutSpec<P> {
  if ((spec.compact !== false) === on) return spec;
  return { ...spec, compact: on };
}

/**
 * A version 1 or 2 layout as version 3, exactly: x and w times 2, y and h times 3. A block's visible height was 28h + 14(h-1) =
 * 42h - 14 px and is now 14(3h) - 14, its offsets and widths the same way, so a saved layout opens pixel for pixel as it was. Info
 * panels get `fit` (their stored height becomes the maximum), `compact` is on. A version 3 layout is returned as it is.
 */
export function migrateToV3<P extends AnyPanel>(spec: LayoutSpec<P>): LayoutSpec<P> {
  if (spec.version === GRID_VERSION) return spec;
  const panels = spec.panels.map((p): P => {
    const box = { x: p.x * MIGRATE_X, y: p.y * MIGRATE_Y, w: p.w * MIGRATE_X, h: p.h * MIGRATE_Y };
    return (isChart(p) || p.kind === INDICATORS_KIND ? { ...p, ...box } : { ...p, ...box, fit: true }) as P;
  });
  return { version: GRID_VERSION, compact: true, panels };
}

/**
 * Canonical form: always a version 3 document (an older one is converted), panels ordered by row, column, id, a fixed key order
 * with `fit` and `compact` written out. This is what is sent to the server and compared.
 */
export function canonical(spec: LayoutSpec): LayoutSpec {
  const v3 = migrateToV3(spec);
  const panels = [...v3.panels]
    .sort((a, b) => a.y - b.y || a.x - b.x || a.id.localeCompare(b.id))
    .map((p): AnyPanel => {
      if (!isChart(p) && p.kind === INDICATORS_KIND) return { id: p.id, kind: p.kind, x: p.x, y: p.y, w: p.w, h: p.h };
      if (!isChart(p)) return { id: p.id, kind: p.kind, x: p.x, y: p.y, w: p.w, h: p.h, fit: p.fit !== false };
      return { id: p.id, kind: "chart", instrument_id: p.instrument_id, interval: p.interval, chart: p.chart, volume: p.volume, x: p.x, y: p.y, w: p.w, h: p.h };
    });
  return { version: GRID_VERSION, compact: v3.compact !== false, panels };
}

export function serialize(spec: LayoutSpec): string {
  return JSON.stringify(canonical(spec));
}

/** True when two layouts have the same panels in the same places with the same configuration. */
export function sameSpec(a: LayoutSpec, b: LayoutSpec): boolean {
  return serialize(a) === serialize(b);
}

// ---- the info panels in the default arrangement (today's page) ---------------------------------------

/** Rows of the default arrangement, in the order of today's page: a row is the kinds that share it. */
const DEFAULT_ROWS: InfoKind[][] = [["deployments"], ["pnl"], ["equity"], ["decision"], ["balances", "positions"], ["history"], ["orders"], ["events"], ["ledger"], ["sessions"]];

/**
 * `spec` (a version 3 layout) plus the info panels it lacks, under its panels in the order of today's page (Patch 5.4). Returns the
 * panels that did not fit (the layout is full or the grid is) as `left`; with `unlimited` nothing is left out (the default view,
 * which is never sent to the server). `spec` is not changed.
 */
export function withInfoPanels(spec: LayoutSpec, unlimited = false): { spec: LayoutSpec; left: InfoKind[] } {
  const have = infoKindsIn(spec);
  const panels: AnyPanel[] = [...spec.panels];
  const used = new Set(panels.map((p) => p.id));
  const left: InfoKind[] = [];
  let y = bottomOf(spec);
  for (const row of DEFAULT_ROWS) {
    const todo = row.filter((k) => !have.has(k));
    if (todo.length === 0) continue;
    const rowH = Math.max(...todo.map((k) => KIND_META[k].h));
    let x = 0;
    for (const kind of todo) {
      const meta = KIND_META[kind];
      if (!unlimited && (panels.length >= MAX_PANELS || y + meta.h > MAX_ROWS)) {
        left.push(kind);
        continue;
      }
      let id: string = kind;
      for (let n = 1; used.has(id); n++) id = `${kind}${n}`;
      used.add(id);
      panels.push({ id, kind, x, y, w: meta.w, h: meta.h, fit: true });
      x += meta.w;
    }
    y += rowH;
  }
  return { spec: { ...spec, version: GRID_VERSION, panels }, left };
}

/** The info panels added after Patch 5.4 (a version 2 layout saved before them does not hold them). */
export const LATE_INFO_KINDS: readonly InfoKind[] = ["history", "ledger"];

/** The late panels `spec` does not hold and the user has not hidden for it (`hidden`: kinds). */
export function missingLateKinds(spec: LayoutSpec, hidden: ReadonlySet<string> = new Set()): InfoKind[] {
  const have = infoKindsIn(spec);
  return LATE_INFO_KINDS.filter((k) => !have.has(k) && !hidden.has(k));
}

/**
 * The layout as the Monitor draws it when it is opened, always as version 3: a version 1 (4.1, charts only) layout is converted
 * and gets the info panels appended; a version 2 layout is converted and shown exactly as saved (a panel the user removed stays
 * removed); a version 3 layout is as saved.
 */
export function openSpec(spec: LayoutSpec): { spec: LayoutSpec; left: InfoKind[] } {
  if (spec.version === GRID_VERSION) return { spec, left: [] };
  const v3 = migrateToV3(spec);
  return spec.version === KINDS_VERSION ? { spec: v3, left: [] } : withInfoPanels(v3);
}

/** The default layout with every panel, as far as a layout holds them: the chart cards of the known instruments and all info panels. */
export function fullDefaultLayout(instrumentIds: readonly string[]): { spec: LayoutSpec; left: InfoKind[]; charts: number } {
  const room = MAX_PANELS - INFO_KINDS.length;
  const charts = defaultLayout(instrumentIds, room);
  const { spec, left } = withInfoPanels(charts);
  return { spec, left, charts: charts.panels.length };
}

/** What the Monitor draws when no layout is chosen: a chart card for EVERY known instrument (two per row), then every info panel. */
export function defaultViewSpec(instrumentIds: readonly string[]): LayoutSpec {
  return withInfoPanels(defaultLayout(instrumentIds, Infinity), true).spec;
}
