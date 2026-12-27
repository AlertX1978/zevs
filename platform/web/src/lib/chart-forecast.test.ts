// Unit tests of the pure Kronos ghost-candle logic (Patch 5.4). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  FORECAST_INTERVAL_SECONDS,
  barsBehind,
  canForecast,
  fmtForecastPrice,
  fmtPctSigned,
  ghostFrom,
  modelText,
  nextPollSeconds,
  parseChartForecast,
  paramsText,
  stalenessText,
  strategyForecastRows,
  waitText,
  type ForecastReady,
  type ForecastWait,
} from "./chart-forecast.ts";
import type { TeleBar, TeleMeta } from "./telemetry.ts";

const STEP = 300;
const ANCHOR = 1_800_000_000 - 300; // open time of the last closed 5-minute bar

const answer = (over: Record<string, unknown> = {}) => ({
  state: "ready",
  instrument_id: "BTCUSDT-LINEAR.BYBIT",
  interval: "5-MINUTE",
  interval_seconds: STEP,
  lookback: 256,
  horizon: 4,
  samples: 1,
  seed: 42,
  cached: false,
  server_time: ANCHOR + STEP + 20,
  anchor: { t: ANCHOR, closed_at: ANCHOR + STEP, close: 100 },
  candles: Array.from({ length: 4 }, (_, k) => ({ t: ANCHOR + STEP * (k + 1), o: 100 + k, h: 101 + k, l: 99 + k, c: 100.5 + k, v: 1 })),
  band: null,
  summary: { close: 103.5, high: 104, low: 99, spread: null, base_close: 100, pct: 3.5, high_pct: 4, low_pct: -1 },
  model: { name: "NeoQuasar/Kronos-small", revision: "901c26c13326", tokenizer: "t", kronos_commit: "67b630e67f6a", torch: "2.12.1+cpu", code_version: "5.2a-1" },
  elapsed_ms: 12.5,
  computed_at: ANCHOR + STEP + 5,
  ...over,
});

const ready = (over: Record<string, unknown> = {}): ForecastReady => {
  const f = parseChartForecast(answer(over));
  assert.ok(f && f.state === "ready");
  return f;
};

test("only candle sizes of one minute and up can be forecast", () => {
  for (const id of ["1-MINUTE", "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "4-HOUR", "1-DAY"]) assert.equal(canForecast(id), true, id);
  for (const id of ["1-SECOND", "5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "2-HOUR", ""]) assert.equal(canForecast(id), false, id);
  assert.equal(FORECAST_INTERVAL_SECONDS["1-HOUR"], 3600);
});

test("a ready answer is parsed; anything malformed is refused, never thrown", () => {
  const f = ready();
  assert.equal(f.anchor.t, ANCHOR);
  assert.equal(f.candles.length, 4);
  assert.equal(f.summary.spread, null);
  assert.equal(f.band, null);
  for (const bad of [null, "x", 3, [], {}, { state: "ready" }, answer({ candles: [] }), answer({ candles: [{ t: 1 }] }), answer({ interval_seconds: 0 }), answer({ anchor: null }), answer({ summary: { close: 1 } }), answer({ state: "nope" }), answer({ band: [{ t: 1 }] })]) {
    assert.equal(parseChartForecast(bad), null, JSON.stringify(bad)?.slice(0, 60));
  }
  assert.equal(parseChartForecast(answer({ candles: [{ t: 1, o: NaN, h: 1, l: 1, c: 1, v: 1 }] })), null);
});

test("ghost candles start after the last closed bar and are exactly one bar apart", () => {
  const g = ghostFrom(ready());
  assert.equal(g.anchorT, ANCHOR);
  assert.deepEqual(g.candles.map((c) => c.time), [1, 2, 3, 4].map((k) => ANCHOR + STEP * k));
  assert.ok(g.candles.every((c) => c.time > ANCHOR));
  assert.deepEqual([...new Set(g.candles.slice(1).map((c, i) => c.time - g.candles[i].time))], [STEP]);
  assert.equal(g.band, null);
});

test("times follow the anchor and the bar length even if the answer's own times are off", () => {
  const f = ready({ candles: Array.from({ length: 3 }, (_, k) => ({ t: 5 + k * 17, o: 1, h: 2, l: 0.5, c: 1.5, v: 1 })) });
  assert.deepEqual(ghostFrom(f).candles.map((c) => c.time), [ANCHOR + STEP, ANCHOR + 2 * STEP, ANCHOR + 3 * STEP]);
  const hour = ready({ interval_seconds: 3600, anchor: { t: 3600 * 100, closed_at: 3600 * 101, close: 1 } });
  assert.deepEqual(ghostFrom(hour).candles.map((c) => c.time), [1, 2, 3, 4].map((k) => 3600 * 100 + 3600 * k));
});

test("a ghost never sits on a real closed candle", () => {
  const f = ready();
  // the chart already shows a closed candle at anchor + 2 bars: the first two predicted candles are left out
  const g = ghostFrom(f, ANCHOR + 2 * STEP);
  assert.deepEqual(g.candles.map((c) => c.time), [ANCHOR + 3 * STEP, ANCHOR + 4 * STEP]);
  assert.equal(ghostFrom(f, ANCHOR - 10 * STEP).candles.length, 4);
  assert.equal(ghostFrom(f, ANCHOR + 9 * STEP).candles.length, 0);
});

test("a predicted candle is drawn with a consistent body and wick", () => {
  const f = ready({ candles: [{ t: 1, o: 10, h: 9, l: 11, c: 12, v: 0 }] });
  const [c] = ghostFrom(f).candles;
  assert.equal(c.high, 12);
  assert.equal(c.low, 10);
});

test("the p10 - p90 band follows the same times and is ordered", () => {
  const band = [1, 2, 3, 4].map((k) => ({ t: 0, p10: 99 + k, p50: 100 + k, p90: 98 + k }));
  const g = ghostFrom(ready({ samples: 2, band, summary: { close: 1, high: 1, low: 1, spread: 2, base_close: 1, pct: 0, high_pct: 0, low_pct: 0 } }));
  assert.ok(g.band);
  assert.deepEqual(g.band.lower.map((p) => p.time), g.candles.map((c) => c.time));
  assert.ok(g.band.lower.every((p, i) => p.value <= g.band!.upper[i].value));
});

test("staleness counts the closed bars since the anchor", () => {
  const f = ready();
  assert.equal(barsBehind(f, ANCHOR + STEP + 1), 0);
  assert.equal(barsBehind(f, ANCHOR + 2 * STEP + 1), 1);
  assert.equal(barsBehind(f, ANCHOR + 4 * STEP + 1), 3);
  assert.equal(barsBehind(f, ANCHOR - 1000), 0);
  assert.match(stalenessText(f, ANCHOR + STEP + 1), /^current/);
  assert.match(stalenessText(f, ANCHOR + 2 * STEP + 1), /^1 closed candle behind/);
  assert.match(stalenessText(f, ANCHOR + 4 * STEP + 1), /^3 closed candles behind/);
});

test("a forecast is refreshed once per newly closed bar", () => {
  const f = ready();
  const ok = { kind: "ok" as const, forecast: f };
  // 20 s into the bar after the anchor: next closed bar is 280 s away, plus the grace
  assert.equal(nextPollSeconds(ok, ANCHOR + STEP + 20), 283);
  // the bar has just closed but the forecast is still the old one: ask again soon, not at the bar after
  assert.equal(nextPollSeconds(ok, ANCHOR + 2 * STEP + 1), 5);
  // one second before the close: never less than the minimum wait
  assert.ok(nextPollSeconds(ok, ANCHOR + 2 * STEP - 1) >= 3);
  // a long bar: capped
  const day = ready({ interval_seconds: 86400, anchor: { t: 86400 * 10, closed_at: 86400 * 11, close: 1 } });
  assert.equal(nextPollSeconds({ kind: "ok", forecast: day }, 86400 * 11 + 100), 600);
});

test("waiting states retry at the server's hint, errors back off", () => {
  const busy = parseChartForecast({ state: "busy", interval_seconds: 60, reason: "live_priority", message: "m", retry_after: 5, lookback: 256 }) as ForecastWait;
  assert.equal(busy.state, "busy");
  assert.equal(nextPollSeconds({ kind: "ok", forecast: busy }, 0), 5);
  assert.equal(nextPollSeconds({ kind: "ok", forecast: { ...busy, retry_after: 1 } }, 0), 3);
  assert.equal(nextPollSeconds({ kind: "ok", forecast: { ...busy, retry_after: null } }, 0), 5);
  assert.equal(nextPollSeconds({ kind: "ok", forecast: { ...busy, state: "insufficient_data" } }, 0), 60);
  assert.equal(nextPollSeconds({ kind: "unavailable", message: "" }, 0), 30);
  assert.equal(nextPollSeconds({ kind: "error", message: "" }, 0), 30);
  assert.equal(nextPollSeconds(null, 0), 30);
  assert.match(waitText(busy), /Live strategies come first/);
  assert.match(waitText({ ...busy, reason: "live_priority" }), /deployed Kronos strategy/);
  assert.match(waitText({ ...busy, state: "waiting_for_candles" }), /newest closed candle/);
  assert.match(waitText({ ...busy, state: "insufficient_data", message: "" }), /256 consecutive/);
});

test("panel texts", () => {
  const f = ready();
  assert.equal(paramsText(f), "lookback 256 · horizon 4 · samples 1 · seed 42");
  assert.equal(modelText(f.model), "NeoQuasar/Kronos-small @ 901c26c13326");
  assert.equal(modelText({ ...f.model, name: "", revision: "" }), "unknown model");
  assert.equal(fmtPctSigned(0.3123), "+0.312%");
  assert.equal(fmtPctSigned(-2.5), "-2.50%");
  assert.equal(fmtPctSigned(null), "—");
  assert.equal(fmtForecastPrice(64123.456), "64123.46");
  assert.equal(fmtForecastPrice(0.01234567), "0.012346");
  assert.equal(fmtForecastPrice(null), "—");
});

const META: TeleMeta = {
  m: "x",
  cv: 26,
  bs: 60,
  b: [
    { k: "2.value", c: "src", l: "Price field", n: "price", p: "price", o: [] },
    { k: "5.close", c: "ind", l: "Kronos forecast (128,10) Predicted close", n: "kronos_forecast", p: "price", o: [] },
    { k: "5.high", c: "ind", l: "Kronos forecast (128,10) Predicted high", n: "kronos_forecast", p: "price", o: [] },
    { k: "5.low", c: "ind", l: "Kronos forecast (128,10) Predicted low", n: "kronos_forecast", p: "price", o: [] },
    { k: "5.pct", c: "ind", l: "Kronos forecast (128,10) Change", n: "kronos_forecast", p: "osc", o: [] },
    { k: "5.fresh", c: "cond", l: "Kronos forecast (128,10) Fresh", n: "kronos_forecast", p: "osc", o: [] },
  ],
  a: [],
};
const BAR: TeleBar = { t: 1, c: 100, x: { "5.close": 101.5, "5.high": 102, "5.low": 99.9, "5.pct": 1.5, "5.fresh": true }, g: [], p: null, l: {}, q: [0, 0, 0], tc: 0 };

test("a strategy's own Kronos outputs come from its telemetry, with no value kept as no value", () => {
  const [row, ...rest] = strategyForecastRows(META, BAR);
  assert.equal(rest.length, 0);
  assert.equal(row.index, "5");
  assert.equal(row.label, "Kronos forecast (128,10)");
  assert.deepEqual([row.close, row.high, row.low, row.pct, row.spread, row.fresh], [101.5, 102, 99.9, 1.5, null, true]);
  const stale = strategyForecastRows(META, { ...BAR, x: { "5.fresh": false } })[0];
  assert.deepEqual([stale.close, stale.fresh], [null, false]);
  assert.equal(strategyForecastRows(META, null)[0].fresh, null);
  assert.deepEqual(strategyForecastRows(null, BAR), []);
  assert.deepEqual(strategyForecastRows({ ...META, b: META.b.slice(0, 1) }, BAR), [], "no Kronos block, no rows");
});

test("two Kronos blocks in one strategy give two rows", () => {
  const second = META.b.filter((b) => b.k.startsWith("5.")).map((b) => ({ ...b, k: b.k.replace("5.", "9.") }));
  const rows = strategyForecastRows({ ...META, b: [...META.b, ...second] }, { ...BAR, x: { ...BAR.x, "9.close": 7 } });
  assert.deepEqual(rows.map((r) => r.index), ["5", "9"]);
  assert.equal(rows[1].close, 7);
});
