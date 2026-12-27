import assert from "node:assert/strict";
import { test } from "node:test";
import {
  CANDLE_INTERVALS,
  DEFAULT_CANDLE_INTERVAL,
  MAX_CANDLES,
  applyLive,
  candlesFrom,
  fromRow,
  fromTuple,
  mergeCandles,
  pricePrecision,
  pushCandle,
  volumeColor,
  type Candle,
} from "./candles.ts";

const c = (t: number, close = 100, open = 100): Candle => ({ t, o: open, h: Math.max(open, close) + 1, l: Math.min(open, close) - 1, c: close, v: 2 });

test("the interval list: 1 s (live only), 5/10/15/30 s, 1 m and the longer native sizes", () => {
  assert.deepEqual(CANDLE_INTERVALS.map((i) => i.id), [
    "1-SECOND", "5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-MINUTE",
    "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "4-HOUR", "1-DAY",
  ]);
  assert.deepEqual(CANDLE_INTERVALS.map((i) => i.label), ["1 s", "5 s", "10 s", "15 s", "30 s", "1 m", "3 m", "5 m", "15 m", "30 m", "1 h", "4 h", "1 d"]);
  assert.deepEqual(CANDLE_INTERVALS.filter((i) => i.liveOnly).map((i) => i.id), ["1-SECOND"]);
  assert.equal(DEFAULT_CANDLE_INTERVAL, "1-SECOND");
  assert.deepEqual(CANDLE_INTERVALS.map((i) => i.seconds), [1, 5, 10, 15, 30, 60, 180, 300, 900, 1800, 3600, 14400, 86400]);
  // where the history comes from: nothing / the recorded catalog candles / the klines endpoint (catalog + Bybit gap fill)
  assert.deepEqual(CANDLE_INTERVALS.filter((i) => i.history === "none").map((i) => i.id), ["1-SECOND"]);
  assert.deepEqual(CANDLE_INTERVALS.filter((i) => i.history === "bars").map((i) => i.id), ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"]);
  assert.equal(CANDLE_INTERVALS.filter((i) => i.history === "klines").length, 8);
  // the dashboard streams the closed candles up to 1 m only
  assert.deepEqual(CANDLE_INTERVALS.filter((i) => !i.streamed).map((i) => i.id), ["3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "4-HOUR", "1-DAY"]);
  // ids are the platform's interval ids (Bybit native sizes) and every length is a multiple of the grid they align to
  for (const i of CANDLE_INTERVALS) assert.ok(i.seconds <= 60 || i.seconds % 60 === 0, i.id);
});

test("fromTuple / fromRow accept good data and reject junk without throwing", () => {
  // a 5-second candle as the dashboard sends it (made-up values)
  assert.deepEqual(fromTuple([1700000005, 1500.5, 1501, 1500.25, 1500.25, 12.5]), { t: 1700000005, o: 1500.5, h: 1501, l: 1500.25, c: 1500.25, v: 12.5 });
  assert.deepEqual(fromRow({ t: 1, o: 2, h: 3, l: 1, c: 2, v: 0 }), { t: 1, o: 2, h: 3, l: 1, c: 2, v: 0 });
  for (const bad of [null, undefined, 5, "x", [], [1, 2, 3], [1, 2, 3, 4, 5, "6"], [1, 2, 3, 4, 5, NaN], [1, 2, 3, 4, 5, null]]) assert.equal(fromTuple(bad), null);
  for (const bad of [null, 5, {}, { t: 1 }, { t: "1", o: 1, h: 1, l: 1, c: 1, v: 1 }, { t: 1, o: Infinity, h: 1, l: 1, c: 1, v: 1 }]) assert.equal(fromRow(bad), null);
});

test("mergeCandles: sorted, unique open times, later lists win, newest max kept", () => {
  const history = [c(10), c(20), c(30)];
  const live = [c(30, 111), c(40), c(50)];
  const merged = mergeCandles(1500, history, live);
  assert.deepEqual(merged.map((x) => x.t), [10, 20, 30, 40, 50]);
  assert.equal(merged[2].c, 111); // the live candle replaced the stored one
  assert.deepEqual(mergeCandles(1500, [c(30), c(10), c(20)]).map((x) => x.t), [10, 20, 30]);
  assert.deepEqual(mergeCandles(2, history, live).map((x) => x.t), [40, 50]);
  assert.deepEqual(mergeCandles(1500), []);
  assert.deepEqual(mergeCandles(1500, [], []), []);
});

test("pushCandle: replace the same open time, append newer, ignore older, stay bounded", () => {
  const list: Candle[] = [];
  assert.equal(pushCandle(list, c(100)), true);
  assert.equal(pushCandle(list, c(105)), true);
  assert.equal(pushCandle(list, c(105, 150)), true); // same open time: in place
  assert.deepEqual(list.map((x) => [x.t, x.c]), [[100, 100], [105, 150]]);
  assert.equal(pushCandle(list, c(95)), false);
  assert.equal(list.length, 2);
  for (let i = 0; i < 40; i++) pushCandle(list, c(200 + i), 10);
  assert.equal(list.length, 10);
  assert.equal(list[0].t, 230);
  assert.equal(list[9].t, 239);
});

test("the live buffer never grows past the cap", () => {
  const list: Candle[] = [];
  for (let i = 0; i < MAX_CANDLES + 700; i++) pushCandle(list, c(i));
  assert.equal(list.length, MAX_CANDLES);
  assert.equal(list[list.length - 1].t, MAX_CANDLES + 699);
});

test("candlesFrom returns the candles not yet applied", () => {
  const list = [c(10), c(20), c(30), c(40)];
  assert.deepEqual(candlesFrom(list, 30).map((x) => x.t), [30, 40]);
  assert.deepEqual(candlesFrom(list, 41), []);
  assert.deepEqual(candlesFrom(list, 0).map((x) => x.t), [10, 20, 30, 40]);
  assert.deepEqual(candlesFrom([], 5), []);
});

test("volume colour follows the candle direction", () => {
  assert.match(volumeColor(c(1, 110, 100)), /46,211,160/);
  assert.match(volumeColor(c(1, 90, 100)), /255,93,115/);
  assert.match(volumeColor(c(1, 100, 100)), /46,211,160/);
});

test("pricePrecision follows the data, capped", () => {
  assert.equal(pricePrecision([]), 0);
  assert.equal(pricePrecision([c(1, 50000.5, 50010.5)]), 1);
  assert.equal(pricePrecision([{ t: 1, o: 1500.55, h: 1501.75, l: 1500.25, c: 1500.45, v: 1 }]), 2);
  assert.equal(pricePrecision([{ t: 1, o: 0.123456789012, h: 1, l: 0, c: 1, v: 1 }]), 8);
  assert.equal(pricePrecision([{ t: 1, o: 1e-7, h: 1, l: 0, c: 1, v: 1 }]), 8);
});

test("applyLive keeps the loaded history when it trims (not only the socket's candles)", () => {
  const data = Array.from({ length: 1500 }, (_, i) => c(i));
  const socket = Array.from({ length: 501 }, (_, i) => c(1500 + i));
  assert.equal(applyLive(data, socket, 1500, 500), true);
  assert.equal(data.length, 1500);
  assert.equal(data[0].t, 501); // the newest 1500 of loaded + fresh, not 501 socket candles
  assert.equal(data[1499].t, 2000);
  const small = [c(1), c(2)];
  assert.equal(applyLive(small, [c(2, 9), c(3)], 1500, 500), false);
  assert.deepEqual(small.map((x) => [x.t, x.c]), [[1, 100], [2, 9], [3, 100]]);
});
