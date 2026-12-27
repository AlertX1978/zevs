// The "forming" candle of the Monitor charts (Patch D22): the newest candle of every interval, built from the live
// readings before the real candle closes. Pure functions, no I/O.
//
//  * 5/10/15/30 s and 1 m: folded from the dashboard's closed 1-second candles of the current period;
//  * 3 m ... 1 d: folded from the 1-minute candles of the current period plus the minute still being built from the
//    1-second candles. If the first minute of the period is missing (no 1-minute history could be loaded) there is no
//    forming candle: a candle whose open is wrong would be worse than none.
//  * 1 s has no finer reading, so it has no forming candle.
//
// The forming candle is replaced by the real one: it exists only while no closed candle of its period is known
// (`lastClosedT`), and `promote` tells the chart when a period has ended without a streamed closed candle (3 m ... 1 d).

import type { Candle } from "./candles.ts";

/** the dashboard builds the 1 s series and streams the 1 m one: the two inputs of every forming candle */
export interface FormingBases {
  /** closed 1-second candles, ascending */
  s1: Candle[];
  /** closed 1-minute candles (history seed + live), ascending */
  m1: Candle[];
}

const MINUTE = 60;
/** below this many seconds the forming candle comes from the 1 s series, from it on from the 1 m series */
const MINUTE_BASED_FROM = 180;

/** Open time of the period of `seconds` that contains `t` (UTC epoch grid, like Bybit's klines). */
export function periodStart(t: number, seconds: number): number {
  return Math.floor(t / seconds) * seconds;
}

/** Fold the candles of `list` (ascending) from index `from` on into one candle opening at `start`. */
function fold(list: Candle[], from: number, start: number): Candle {
  const first = list[from];
  let h = first.h;
  let l = first.l;
  let v = 0;
  for (let i = from; i < list.length; i++) {
    const c = list[i];
    if (c.h > h) h = c.h;
    if (c.l < l) l = c.l;
    v += c.v;
  }
  return { t: start, o: first.o, h, l, c: list[list.length - 1].c, v };
}

/** Index of the first candle at or after `start` in an ascending list (list.length when none). */
function firstFrom(list: Candle[], start: number): number {
  let i = list.length;
  while (i > 0 && list[i - 1].t >= start) i--;
  return i;
}

/**
 * The period of `seconds` that the newest candle of `base` belongs to, folded from `base`; null when `base` is empty
 * or a closed candle of that period (or a later one) is already known.
 */
function buildFrom(base: Candle[], seconds: number, lastClosedT: number | null): Candle | null {
  if (base.length === 0) return null;
  const start = periodStart(base[base.length - 1].t, seconds);
  if (lastClosedT !== null && start <= lastClosedT) return null;
  return fold(base, firstFrom(base, start), start);
}

/** Minute candles folded from the 1-second candles at or after `from` (ascending, one per minute that has any). */
function minutesFromSeconds(s1: Candle[], from: number): Candle[] {
  const out: Candle[] = [];
  let i = firstFrom(s1, from);
  while (i < s1.length) {
    const start = periodStart(s1[i].t, MINUTE);
    let j = i;
    while (j < s1.length && s1[j].t < start + MINUTE) j++;
    out.push(fold(s1.slice(i, j), 0, start));
    i = j;
  }
  return out;
}

/** The forming candle of an interval of `seconds`, or null (see the file header). */
export function formingCandle(seconds: number, bases: FormingBases, lastClosedT: number | null): Candle | null {
  if (seconds <= 1) return null;
  if (seconds < MINUTE_BASED_FROM) return buildFrom(bases.s1, seconds, lastClosedT);
  // minute based: the closed minutes of the period, then the minutes after them folded from the 1-second candles
  const { m1, s1 } = bases;
  const newest = Math.max(m1.length ? m1[m1.length - 1].t : -Infinity, s1.length ? s1[s1.length - 1].t : -Infinity);
  if (newest === -Infinity) return null;
  const start = periodStart(newest, seconds);
  if (lastClosedT !== null && start <= lastClosedT) return null;
  const closed = m1.slice(firstFrom(m1, start));
  const next = closed.length ? closed[closed.length - 1].t + MINUTE : start;
  const minutes = [...closed, ...minutesFromSeconds(s1, next)];
  if (minutes.length === 0 || minutes[0].t >= start + MINUTE) return null; // the first minute is unknown: the open would be wrong
  return fold(minutes, 0, start);
}

/** Same candle (all fields), so the chart can skip a redundant redraw. */
export function sameCandle(a: Candle | null, b: Candle | null): boolean {
  if (a === null || b === null) return a === b;
  return a.t === b.t && a.o === b.o && a.h === b.h && a.l === b.l && a.c === b.c && a.v === b.v;
}

/**
 * A period ended: the forming candle `prev` is followed by one of a newer period. For the intervals the dashboard does
 * not stream (3 m ... 1 d) nobody else will close `prev`, so the chart shows it as closed until the real candle is
 * fetched. False for streamed intervals (their real candle arrives over the socket) and when `prev` is already closed.
 */
export function shouldPromote(prev: Candle | null, next: Candle | null, streamed: boolean, lastClosedT: number | null): boolean {
  if (streamed || prev === null || next === null) return false;
  if (next.t <= prev.t) return false;
  return lastClosedT === null || prev.t > lastClosedT;
}

/**
 * How the chart's forming series changes from `prev` to `next`: "update" only when the same period grows (the series
 * replaces its last point); "set" for anything else (a new period, or none), where the series is set to exactly the new
 * candle, so it never holds more than one point and an old hollow candle cannot stay behind the real one.
 * A chart's `update()` with a newer time APPENDS, which is why a new period must not use it.
 */
export function formingSeriesOp(prev: Candle | null, next: Candle | null): "none" | "update" | "set" {
  if (sameCandle(prev, next)) return "none";
  if (prev !== null && next !== null && prev.t === next.t) return "update";
  return "set";
}
