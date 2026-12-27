import assert from "node:assert/strict";
import { test } from "node:test";
import { formingCandle, formingSeriesOp, periodStart, sameCandle, shouldPromote, type FormingBases } from "./candle-forming.ts";
import { CANDLE_INTERVALS, applyLive, mergeCandles, type Candle } from "./candles.ts";

const candle = (t: number, o: number, h: number, l: number, c: number, v = 1): Candle => ({ t, o, h, l, c, v });
/** a second candle: open p, close p + 1, high p + 2, low p - 1, volume 2 */
const sec = (t: number, p: number): Candle => candle(t, p, p + 2, p - 1, p + 1, 2);
const T0 = 1_800_000_000; // a multiple of 1 s ... 4 h (8 h after midnight UTC), not of 1 d
const seconds = (from: number, n: number, price = (i: number) => 100 + i) => Array.from({ length: n }, (_, i) => sec(from + i, price(i)));
const bases = (s1: Candle[] = [], m1: Candle[] = []): FormingBases => ({ s1, m1 });

test("periodStart: the UTC grid of every interval", () => {
  assert.equal(periodStart(T0 + 7, 5), T0 + 5);
  assert.equal(periodStart(T0 + 29, 30), T0);
  assert.equal(periodStart(T0 + 59, 60), T0);
  assert.equal(periodStart(T0 + 3599, 3600), T0);
  assert.equal(periodStart(T0 + 5, 86400), 1_799_971_200); // midnight UTC
  for (const i of CANDLE_INTERVALS) assert.equal(periodStart(T0 + 12_345, i.seconds) % i.seconds, 0, i.id);
});

test("1 s has no forming candle (there is no finer reading)", () => {
  assert.equal(formingCandle(1, bases(seconds(T0, 5)), null), null);
});

test("1 s -> 10 s: open = first reading, high/low running, close = last, volume summed", () => {
  // the 10-second candle opening at T0 + 10 is forming (the one at T0 is closed)
  const s1 = [...seconds(T0, 10), candle(T0 + 10, 100, 105, 99, 102, 1), candle(T0 + 11, 102, 103, 96, 97, 2), candle(T0 + 13, 97, 110, 97, 108, 4)];
  const f = formingCandle(10, bases(s1), T0);
  assert.deepEqual(f, { t: T0 + 10, o: 100, h: 110, l: 96, c: 108, v: 7 });
  // it grows with the next reading of the same period
  const grown = formingCandle(10, bases([...s1, candle(T0 + 14, 108, 109, 90, 91, 1)]), T0);
  assert.deepEqual(grown, { t: T0 + 10, o: 100, h: 110, l: 90, c: 91, v: 8 });
  // the other second sizes fold the same readings into their own periods
  assert.equal(formingCandle(5, bases(s1), T0 + 5)?.t, T0 + 10);
  assert.equal(formingCandle(15, bases(s1), null)?.t, T0);
  assert.equal(formingCandle(30, bases(s1), null)?.t, T0);
  assert.equal(formingCandle(60, bases(s1), null)?.t, T0);
});

test("a period that already has its closed candle has no forming candle; the next period starts at once", () => {
  const s1 = seconds(T0, 14); // T0 ... T0 + 13
  assert.equal(formingCandle(10, bases(s1), T0 + 10), null, "the real 10 s candle at T0 + 10 is there");
  assert.equal(formingCandle(10, bases(s1), T0 + 20), null, "a later closed candle: nothing older is forming");
  const next = formingCandle(10, bases([...s1, sec(T0 + 20, 150)]), T0 + 10);
  assert.deepEqual(next, { t: T0 + 20, o: 150, h: 152, l: 149, c: 151, v: 2 });
  assert.equal(formingCandle(10, bases([]), null), null, "no readings: no candle");
});

test("1 m -> 5 m: the closed minutes of the period plus the minute being built from seconds", () => {
  const m1 = [candle(T0, 100, 104, 99, 103, 10), candle(T0 + 60, 103, 108, 102, 106, 20), candle(T0 + 120, 106, 107, 95, 96, 30)];
  // the minute at T0 + 180 is in progress: two 1-second readings
  const s1 = [candle(T0 + 180, 96, 100, 94, 99, 1), candle(T0 + 181, 99, 112, 98, 111, 2)];
  const f = formingCandle(300, bases(s1, m1), T0 - 300); // the 5 m candle at T0 - 300 is closed
  assert.deepEqual(f, { t: T0, o: 100, h: 112, l: 94, c: 111, v: 63 });
  // without any 1-second reading the closed minutes alone form it
  assert.deepEqual(formingCandle(300, bases([], m1), null), { t: T0, o: 100, h: 108, l: 95, c: 96, v: 60 });
  // 3 m: the first three minutes are one period, the in-progress minute opens the next one
  assert.deepEqual(formingCandle(180, bases(s1, m1), null), { t: T0 + 180, o: 96, h: 112, l: 94, c: 111, v: 3 });
});

test("1 m -> 1 h: folds up to sixty minutes; the minutes the stream has not delivered yet come from the seconds", () => {
  const m1 = Array.from({ length: 30 }, (_, i) => candle(T0 + i * 60, 100 + i, 100 + i + 1, 100 + i - 1, 100 + i + 0.5, 1));
  // minute 30 (T0 + 1800) is over but its 1 m candle has not arrived: seconds only; minute 31 is in progress
  const s1 = [candle(T0 + 1800, 130, 150, 129, 140, 5), candle(T0 + 1830, 140, 141, 120, 125, 5), candle(T0 + 1860, 125, 126, 124, 126, 1)];
  const f = formingCandle(3600, bases(s1, m1), T0 - 3600);
  assert.deepEqual(f, { t: T0, o: 100, h: 150, l: 99, c: 126, v: 41 });
  assert.equal(f?.t, periodStart(T0 + 1860, 3600));
});

test("1 m -> 4 h and 1 d: the period opens on the UTC grid; an unknown first minute means no candle (a wrong open is worse)", () => {
  const day = 1_799_971_200; // midnight UTC
  const m1 = Array.from({ length: 600 }, (_, i) => candle(day + 3 * 3600 + i * 60, 100, 101, 99, 100, 1)); // 03:00 ... 12:59 UTC
  const f4 = formingCandle(14400, bases([], m1), null); // the newest 4 h period is 12:00 ...
  assert.equal(f4?.t, day + 12 * 3600);
  assert.equal(formingCandle(14400, bases([], m1.slice(0, 300)), null)?.t, day + 4 * 3600, "03:00 ... 07:59: the 04:00 period is forming");
  assert.equal(formingCandle(86400, bases([], m1), null), null, "the day opened at 00:00 but the first known minute is 03:00");
  const full = [...Array.from({ length: 180 }, (_, i) => candle(day + i * 60, 90, 91, 89, 90, 1)), ...m1];
  const d = formingCandle(86400, bases([], full), null);
  assert.deepEqual(d && { t: d.t, o: d.o, h: d.h, l: d.l }, { t: day, o: 90, h: 101, l: 89 });
  assert.equal(d?.v, 780);
});

test("a base with a closed candle of its period gives nothing (the real candle replaced it)", () => {
  const m1 = [candle(T0, 1, 2, 1, 2), candle(T0 + 60, 2, 3, 2, 3)];
  assert.equal(formingCandle(300, bases([], m1), T0), null);
  assert.ok(formingCandle(300, bases([], m1), T0 - 300));
});

test("the closed candle replaces the forming one: one candle per open time", () => {
  const closed = [candle(T0, 100, 110, 90, 105, 9)];
  const forming = formingCandle(10, bases(seconds(T0, 5)), null);
  assert.ok(forming && forming.t === T0);
  // the real candle arrives with the same open time: it wins the merge and there is no forming candle any more
  assert.deepEqual(mergeCandles(1500, [forming], closed), closed);
  assert.equal(formingCandle(10, bases(seconds(T0, 5)), T0), null);
  // in a chart's data: the same open time replaces, the next one appends
  const data = [candle(T0 - 10, 1, 1, 1, 1)];
  applyLive(data, closed, 1500, 500);
  applyLive(data, [candle(T0, 100, 120, 90, 118, 11)], 1500, 500);
  assert.deepEqual(data.map((c) => [c.t, c.c]), [[T0 - 10, 1], [T0, 118]]);
});

test("shouldPromote: only a finished period of a size nobody streams", () => {
  const a = candle(T0, 1, 2, 1, 2);
  const b = candle(T0 + 300, 2, 3, 2, 3);
  assert.equal(shouldPromote(a, b, false, null), true, "5 m: the period ended, nobody streams it");
  assert.equal(shouldPromote(a, b, false, T0 - 300), true);
  assert.equal(shouldPromote(a, b, true, null), false, "1 m ... 30 s: the real candle arrives over the socket");
  assert.equal(shouldPromote(a, a, false, null), false, "same period");
  assert.equal(shouldPromote(b, a, false, null), false, "never backwards");
  assert.equal(shouldPromote(a, null, false, null), false);
  assert.equal(shouldPromote(null, b, false, null), false);
  assert.equal(shouldPromote(a, b, false, T0), false, "it is already closed");
});

test("sameCandle compares every field", () => {
  const a = candle(1, 2, 3, 1, 2, 5);
  assert.ok(sameCandle(a, { ...a }));
  assert.ok(sameCandle(null, null));
  assert.ok(!sameCandle(a, null));
  assert.ok(!sameCandle(null, a));
  for (const k of ["t", "o", "h", "l", "c", "v"] as const) assert.ok(!sameCandle(a, { ...a, [k]: a[k] + 1 }), k);
});

test("formingSeriesOp: update only for the same period, a new period or none sets exactly one point (or none)", () => {
  const a = candle(T0, 1, 2, 1, 2);
  assert.equal(formingSeriesOp(null, a), "set");
  assert.equal(formingSeriesOp(a, { ...a, h: 5 }), "update", "the same period grows");
  assert.equal(formingSeriesOp(a, { ...a }), "none");
  assert.equal(formingSeriesOp(a, candle(T0 + 10, 2, 3, 2, 3)), "set", "a newer time would APPEND: set the one point instead");
  assert.equal(formingSeriesOp(a, null), "set", "none: the series is emptied");
  assert.equal(formingSeriesOp(null, null), "none");
  // simulate the series: no op may leave more than one point
  const points: number[] = [];
  let prev: Candle | null = null;
  for (const next of [candle(T0, 1, 1, 1, 1), candle(T0, 1, 2, 1, 2), candle(T0 + 10, 2, 2, 2, 2), null, candle(T0 + 20, 3, 3, 3, 3), candle(T0 + 30, 4, 4, 4, 4)]) {
    const op = formingSeriesOp(prev, next);
    if (op === "set") points.splice(0, points.length, ...(next ? [next.t] : []));
    else if (op === "update" && next) points[points.length - 1] = next.t;
    assert.ok(points.length <= 1);
    prev = next;
  }
});
