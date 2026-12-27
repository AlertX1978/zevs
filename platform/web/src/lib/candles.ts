// Candles of the Monitor charts (Patch 1.1c): the interval list, the wire format and the pure merge logic.
// Wire format of the dashboard (live) is [open time s, open, high, low, close, volume]; platform-api history
// (GET /api/data/bars, GET /api/candles/history) uses {t, o, h, l, c, v}. `t` is always the candle OPEN time in UNIX seconds.

export interface Candle {
  t: number;
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
}

export type CandleTuple = [number, number, number, number, number, number];

export interface CandleInterval {
  id: string;
  label: string;
  seconds: number;
  /** live only: never stored, so there is no catalog history for it */
  liveOnly: boolean;
  /**
   * where the stored history comes from: "bars" = the recorded catalog candles (GET /api/data/bars, seconds),
   * "klines" = GET /api/candles/history (catalog first, gaps filled from Bybit's public klines), "none" = live only
   */
  history: "none" | "bars" | "klines";
  /** the dashboard streams the CLOSED candles of this interval; false: they only come from history (and the forming candle is promoted) */
  streamed: boolean;
}

export const CANDLE_INTERVALS: CandleInterval[] = [
  { id: "1-SECOND", label: "1 s", seconds: 1, liveOnly: true, history: "none", streamed: true },
  { id: "5-SECOND", label: "5 s", seconds: 5, liveOnly: false, history: "bars", streamed: true },
  { id: "10-SECOND", label: "10 s", seconds: 10, liveOnly: false, history: "bars", streamed: true },
  { id: "15-SECOND", label: "15 s", seconds: 15, liveOnly: false, history: "bars", streamed: true },
  { id: "30-SECOND", label: "30 s", seconds: 30, liveOnly: false, history: "bars", streamed: true },
  { id: "1-MINUTE", label: "1 m", seconds: 60, liveOnly: false, history: "klines", streamed: true },
  // Patch D22: native Bybit sizes, history from the klines endpoint, the newest candle is built from the live 1 m / 1 s candles
  { id: "3-MINUTE", label: "3 m", seconds: 180, liveOnly: false, history: "klines", streamed: false },
  { id: "5-MINUTE", label: "5 m", seconds: 300, liveOnly: false, history: "klines", streamed: false },
  { id: "15-MINUTE", label: "15 m", seconds: 900, liveOnly: false, history: "klines", streamed: false },
  { id: "30-MINUTE", label: "30 m", seconds: 1800, liveOnly: false, history: "klines", streamed: false },
  { id: "1-HOUR", label: "1 h", seconds: 3600, liveOnly: false, history: "klines", streamed: false },
  { id: "4-HOUR", label: "4 h", seconds: 14400, liveOnly: false, history: "klines", streamed: false },
  { id: "1-DAY", label: "1 d", seconds: 86400, liveOnly: false, history: "klines", streamed: false },
];

export const DEFAULT_CANDLE_INTERVAL = "1-SECOND";

/** the same cap as the API per load and the dashboard per buffer: memory in the browser stays bounded */
export const MAX_CANDLES = 1500;

const finite = (x: unknown): x is number => typeof x === "number" && Number.isFinite(x);

/** A dashboard tuple as a candle; null when it is malformed (never throws). */
export function fromTuple(x: unknown): Candle | null {
  if (!Array.isArray(x) || x.length < 6) return null;
  const [t, o, h, l, c, v] = x;
  if (![t, o, h, l, c, v].every(finite)) return null;
  return { t, o, h, l, c, v };
}

/** A history row ({t,o,h,l,c,v}) as a candle; null when malformed. */
export function fromRow(x: unknown): Candle | null {
  if (!x || typeof x !== "object") return null;
  const r = x as Record<string, unknown>;
  const { t, o, h, l, c, v } = r;
  if (![t, o, h, l, c, v].every(finite)) return null;
  return { t: t as number, o: o as number, h: h as number, l: l as number, c: c as number, v: v as number };
}

/**
 * Merge candle lists into one ascending list with unique open times. Later lists win a clash (the
 * live candle replaces the stored one of the same open time); only the newest `max` are kept.
 */
export function mergeCandles(max: number, ...lists: Candle[][]): Candle[] {
  const byTime = new Map<number, Candle>();
  for (const list of lists) for (const c of list) byTime.set(c.t, c);
  const out = [...byTime.values()].sort((a, b) => a.t - b.t);
  return out.length > max ? out.slice(out.length - max) : out;
}

/**
 * Apply one live candle to an ascending list in place: the same open time replaces, a newer one is
 * appended, an older one is ignored. Returns whether the list changed. Bounded to `max` entries.
 */
export function pushCandle(list: Candle[], c: Candle, max = MAX_CANDLES): boolean {
  const last = list.length ? list[list.length - 1] : null;
  if (last && c.t < last.t) return false;
  if (last && c.t === last.t) list[list.length - 1] = c;
  else list.push(c);
  if (list.length > max) list.splice(0, list.length - max);
  return true;
}

/** Candles newer than (or equal to) `fromT`: what a chart still has to apply after its last update. */
export function candlesFrom(list: Candle[], fromT: number): Candle[] {
  let i = list.length;
  while (i > 0 && list[i - 1].t >= fromT) i--;
  return list.slice(i);
}

/** Candlestick volume bar colour, same palette as the backtest chart. */
export function volumeColor(c: Candle): string {
  return c.c >= c.o ? "rgba(46,211,160,0.28)" : "rgba(255,93,115,0.28)";
}

/** Decimals needed to show the prices of a series (from the data itself, at most 8). */
export function pricePrecision(list: Candle[]): number {
  let p = 0;
  for (const c of list.slice(-200)) {
    for (const x of [c.o, c.h, c.l, c.c]) {
      const s = String(x);
      if (s.includes("e")) return 8;
      const dot = s.indexOf(".");
      if (dot >= 0) p = Math.max(p, s.length - dot - 1);
    }
  }
  return Math.min(p, 8);
}

/**
 * Apply fresh live candles to the chart's data in place (same open time replaces, newer appends, older is
 * ignored) and, once it exceeds `max + slack`, keep only the newest `max`. Returns whether it trimmed.
 * The data holds the loaded history too, so trimming never drops it in favour of the socket's candles alone.
 */
export function applyLive(data: Candle[], fresh: Candle[], max: number, slack: number): boolean {
  for (const c of fresh) pushCandle(data, c, Number.MAX_SAFE_INTEGER);
  if (data.length > max + slack) {
    data.splice(0, data.length - max);
    return true;
  }
  return false;
}
