// Patch D55: the note about the dashboard's message bus streams. The dashboard follows a limited number of the node's
// streams. When it cannot follow one, its snapshot says so in `status.streams_note` (absent or null: every wanted stream
// is followed). This file parses that note (every field checked, an unknown shape gives no note, never an error), says in
// plain words what is missing from the Monitor, and tells a chart whether the candles it draws are still fed.

export const STREAM_CLASSES = ["heartbeat", "events", "telemetry", "prices", "candles"] as const;
export type StreamClass = (typeof STREAM_CLASSES)[number];

export interface CandleOff {
  instrument: string;
  interval: string;
}

export interface StreamsNote {
  limit: number;
  followed: number;
  ignored: Record<StreamClass, number>;
  /** the topics of the streams that are not followed, the most important kind first (at most 6) */
  names: string[];
  /** the candle series that are not followed (at most 24 are listed) */
  candlesOff: CandleOff[];
}

const MAX_NAMES = 6;
const MAX_CANDLES = 24;
const MAX_TEXT = 160;

const INTERVAL_LABEL: Record<string, string> = {
  "1-SECOND": "1 s",
  "5-SECOND": "5 s",
  "10-SECOND": "10 s",
  "15-SECOND": "15 s",
  "30-SECOND": "30 s",
  "1-MINUTE": "1 m",
};
const INTERVAL_SECONDS: Record<string, number> = { "1-SECOND": 1, "5-SECOND": 5, "10-SECOND": 10, "15-SECOND": 15, "30-SECOND": 30, "1-MINUTE": 60 };

const count = (x: unknown): number | null => (typeof x === "number" && Number.isInteger(x) && x >= 0 && x <= 10_000_000 ? x : null);
const text = (x: unknown): string | null => (typeof x === "string" && x.length > 0 ? x.slice(0, MAX_TEXT) : null);

/** The note of a status block; null when there is none (nothing is ignored, an older dashboard, or a malformed value). */
export function parseStreamsNote(raw: unknown): StreamsNote | null {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return null;
  const o = raw as Record<string, unknown>;
  const limit = count(o.limit);
  const followed = count(o.followed);
  if (limit === null || followed === null) return null;
  const ignoredRaw = o.ignored;
  if (ignoredRaw === null || typeof ignoredRaw !== "object" || Array.isArray(ignoredRaw)) return null;
  const ignored = {} as Record<StreamClass, number>;
  let total = 0;
  for (const cls of STREAM_CLASSES) {
    const n = count((ignoredRaw as Record<string, unknown>)[cls]) ?? 0;
    ignored[cls] = n;
    total += n;
  }
  if (total === 0) return null;
  const names = Array.isArray(o.names) ? o.names.map(text).filter((s): s is string => s !== null).slice(0, MAX_NAMES) : [];
  const candlesOff: CandleOff[] = [];
  if (Array.isArray(o.candles_off)) {
    for (const item of o.candles_off) {
      if (!Array.isArray(item) || item.length !== 2) continue;
      const instrument = text(item[0]);
      const interval = text(item[1]);
      if (instrument !== null && interval !== null && candlesOff.length < MAX_CANDLES) candlesOff.push({ instrument, interval });
    }
  }
  return { limit, followed, ignored, names, candlesOff };
}

/** `BTCUSDT-LINEAR.BYBIT` + `5-SECOND` as `BTCUSDT 5 s` (the venue and the product are kept when two coins differ only by them). */
export function seriesText(s: CandleOff): string {
  const coin = s.instrument.replace(/\.BYBIT$/, "").replace(/-LINEAR$/, "");
  return `${coin} ${INTERVAL_LABEL[s.interval] ?? s.interval}`;
}

const plural = (n: number, one: string, many: string): string => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

/**
 * The warning the Monitor shows while a stream is not followed: one line for the limit, then one line per kind that
 * is affected, saying what it means for what is shown.
 */
export function streamsWarning(note: StreamsNote): string[] {
  const lines = [`The monitor follows ${note.followed.toLocaleString("en-US")} of the node's streams and has reached its limit. Some data is not live.`];
  const n = note.ignored;
  if (n.heartbeat > 0) lines.push("The node heartbeat is not followed. The node may show as stale when it is not.");
  if (n.events > 0) {
    const named = note.names.filter((s) => s.startsWith("events.")).slice(0, 3);
    lines.push(
      `${plural(n.events, "account, order or position stream is", "account, order and position streams are")} not followed${named.length > 0 ? ` (${named.join(", ")}${n.events > named.length ? ", ..." : ""})` : ""}. Trades of the strategies behind ${n.events === 1 ? "it are" : "them are"} missing from Orders, Position history, P&L per strategy and the Strategy ledger.`,
    );
  }
  if (n.telemetry > 0) lines.push(`${plural(n.telemetry, "strategy decision stream is", "strategy decision streams are")} not followed. The Decision log of ${n.telemetry === 1 ? "that strategy" : "those strategies"} does not update.`);
  if (n.prices > 0) lines.push(`${plural(n.prices, "price stream is", "price streams are")} not followed. Prices, funding and unrealized profit of ${n.prices === 1 ? "that coin" : "those coins"} do not update.`);
  if (n.candles > 0) {
    const listed = note.candlesOff.slice(0, MAX_NAMES).map(seriesText);
    const more = n.candles - listed.length;
    const which = listed.length > 0 ? `: ${listed.join(", ")}${more > 0 ? ` and ${more.toLocaleString("en-US")} more` : ""}` : "";
    lines.push(`${plural(n.candles, "candle stream is", "candle streams are")} not followed. Those charts do not update${which}.`);
  }
  return lines;
}

/**
 * Whether the candles a chart draws are fed. The interval's own stream, the 1-second stream (the forming candle of every
 * longer interval is folded from it) and the 1-minute stream (the same for 3 minutes and longer) all count. Returns the
 * words for the chart's caption, or null when the chart is live (or the note does not list the series).
 */
export function chartFeedOff(note: StreamsNote | null, instrumentId: string, interval: string): string | null {
  if (note === null || note.ignored.candles === 0) return null;
  const seconds = INTERVAL_SECONDS[interval] ?? (/-(MINUTE|HOUR|DAY)$/.test(interval) ? 180 : 60);
  const off = (i: string) => note.candlesOff.some((s) => s.instrument === instrumentId && s.interval === i);
  const needs = [interval, ...(seconds > 1 ? ["1-SECOND"] : []), ...(seconds >= 180 ? ["1-MINUTE"] : [])];
  const missing = needs.find(off);
  if (missing === undefined) return null;
  return `Live feed stopped: the monitor does not follow the ${INTERVAL_LABEL[missing] ?? missing} candles of this coin (stream limit reached).`;
}
