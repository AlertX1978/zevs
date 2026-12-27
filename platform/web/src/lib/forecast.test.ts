// Unit tests of the pure Kronos forecast logic (Patch 5.3). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  KRONOS_INSPECTOR_NOTE,
  actionableWarnings,
  blockLine,
  ignoredCostLine,
  buildPutBody,
  checkEveryN,
  defaultsDraft,
  describeEngine,
  describeForecaster,
  differsFromDefault,
  draftFromDoc,
  draftProblems,
  everySourceText,
  forecastRefusal,
  forecastingLabel,
  formatDuration,
  intervalLabel,
  isDraftDirty,
  isEndpointMissing,
  isForecastInfo,
  kronosInfoLines,
  kronosMetaText,
  kronosWarnings,
  needsNodeText,
  showTimeframes,
  summaryLines,
  timeframeLine,
  totalLine,
} from "./forecast.ts";
import type { ForecastBlock, ForecastDoc, ForecastInfo } from "./types.ts";

const INTERVALS = ["5-SECOND", "1-MINUTE", "5-MINUTE", "1-HOUR", "1-DAY"];
const DEFAULTS: Record<string, number> = { "5-SECOND": 60, "1-MINUTE": 15, "5-MINUTE": 5, "1-HOUR": 1, "1-DAY": 1 };

const doc = (p: Partial<ForecastDoc> = {}): ForecastDoc => ({
  intervals: INTERVALS,
  every_n: { ...DEFAULTS },
  defaults: { ...DEFAULTS },
  custom: [],
  min: 1,
  max: 1000,
  forecaster: { configured: true, reachable: true, message: "", model: null },
  ...p,
});

const block = (p: Partial<ForecastBlock> = {}): ForecastBlock => ({
  node_id: "kr",
  index: 2,
  lookback: 128,
  horizon: 10,
  samples: 1,
  seed: 42,
  every_n: 15,
  every_source: "settings",
  forecasts: 2880,
  cached: 0,
  missing: 2880,
  seconds_each: 0.38,
  seconds_each_source: "estimated",
  ...p,
});

const info = (p: Partial<ForecastInfo> = {}): ForecastInfo => ({
  blocks: [block()],
  forecasts: 2880,
  cached: 0,
  missing: 2880,
  est_seconds: 1094,
  level: "warn",
  warn_forecasts: 500,
  warn_seconds: 900,
  max_forecasts: 5000,
  max_seconds: 21600,
  forecaster: { reachable: true, message: "" },
  ...p,
});

test("intervalLabel reads the API interval names", () => {
  assert.equal(intervalLabel("5-SECOND"), "5 seconds");
  assert.equal(intervalLabel("1-MINUTE"), "1 minute");
  assert.equal(intervalLabel("15-MINUTE"), "15 minutes");
  assert.equal(intervalLabel("1-HOUR"), "1 hour");
  assert.equal(intervalLabel("12-HOUR"), "12 hours");
  assert.equal(intervalLabel("1-DAY"), "1 day");
  assert.equal(intervalLabel("weird"), "weird");
});

test("checkEveryN accepts whole numbers in range only", () => {
  assert.deepEqual(checkEveryN("15", 1, 1000), { value: 15, message: null });
  assert.deepEqual(checkEveryN(" 1 ", 1, 1000), { value: 1, message: null });
  assert.deepEqual(checkEveryN("1000", 1, 1000), { value: 1000, message: null });
  assert.equal(checkEveryN("", 1, 1000).value, null);
  assert.match(checkEveryN("", 1, 1000).message ?? "", /whole number/);
  assert.equal(checkEveryN("0", 1, 1000).message, "Minimum is 1.");
  assert.equal(checkEveryN("1001", 1, 1000).message, "Maximum is 1000.");
  for (const bad of ["1.5", "-3", "1e2", "abc", "+4", "0x10", "1,5"]) {
    assert.equal(checkEveryN(bad, 1, 1000).value, null, bad);
    assert.match(checkEveryN(bad, 1, 1000).message ?? "", /whole number/, bad);
  }
  assert.equal(checkEveryN("99999999999999999999", 1, 1000).value, null);
});

test("draftFromDoc shows the effective value of every interval; defaultsDraft the built-in ones", () => {
  const d = doc({ every_n: { ...DEFAULTS, "1-MINUTE": 20 }, custom: ["1-MINUTE"] });
  assert.deepEqual(draftFromDoc(d), { "5-SECOND": "60", "1-MINUTE": "20", "5-MINUTE": "5", "1-HOUR": "1", "1-DAY": "1" });
  assert.equal(defaultsDraft(d)["1-MINUTE"], "15");
});

test("draftProblems lists the invalid inputs by interval", () => {
  const d = doc();
  assert.deepEqual(draftProblems(d, draftFromDoc(d)), {});
  const p = draftProblems(d, { ...draftFromDoc(d), "1-MINUTE": "0", "5-MINUTE": "x" });
  assert.deepEqual(Object.keys(p).sort(), ["1-MINUTE", "5-MINUTE"]);
  assert.equal(p["1-MINUTE"], "Minimum is 1.");
});

test("isDraftDirty compares numbers, not text; an invalid input counts as changed", () => {
  const d = doc({ every_n: { ...DEFAULTS, "1-MINUTE": 20 } });
  const same = draftFromDoc(d);
  assert.equal(isDraftDirty(d, same), false);
  assert.equal(isDraftDirty(d, { ...same, "1-MINUTE": "020" }), false);
  assert.equal(isDraftDirty(d, { ...same, "1-MINUTE": "21" }), true);
  assert.equal(isDraftDirty(d, { ...same, "1-MINUTE": "" }), true);
});

test("differsFromDefault marks a valid value other than the default", () => {
  const d = doc();
  assert.equal(differsFromDefault(d, "1-MINUTE", "15"), false);
  assert.equal(differsFromDefault(d, "1-MINUTE", "20"), true);
  assert.equal(differsFromDefault(d, "1-MINUTE", "abc"), false);
});

test("buildPutBody sends the full set of values, null while anything is invalid", () => {
  const d = doc();
  const draft = { ...draftFromDoc(d), "1-MINUTE": "20", "5-MINUTE": "3" };
  assert.deepEqual(buildPutBody(d, draft), { every_n: { "5-SECOND": 60, "1-MINUTE": 20, "5-MINUTE": 3, "1-HOUR": 1, "1-DAY": 1 } });
  assert.equal(buildPutBody(d, { ...draft, "1-HOUR": "0" }), null);
  assert.deepEqual(buildPutBody(d, defaultsDraft(d)), { every_n: DEFAULTS });
});

test("describeForecaster: reachable, not reachable, not configured, unknown", () => {
  assert.deepEqual(describeForecaster({ configured: true, reachable: true, message: "", model: "NeoQuasar/Kronos-small@901c" }), {
    kind: "ok",
    headline: "Forecaster reachable",
    detail: null,
    model: "NeoQuasar/Kronos-small@901c",
  });
  const off = describeForecaster({ configured: true, reachable: false, message: "forecaster not reachable: refused", model: null });
  assert.equal(off.kind, "warn");
  assert.equal(off.headline, "Forecaster not reachable");
  assert.equal(off.detail, "forecaster not reachable: refused");
  const none = describeForecaster({ configured: false, reachable: false, message: "", model: null });
  assert.equal(none.kind, "neutral");
  assert.match(none.detail ?? "", /starts with the lab by itself/);
  assert.doesNotMatch(none.detail ?? "", /docker/);
  assert.equal(describeForecaster(undefined).kind, "neutral");
});

test("describeEngine: the engine sentence with the stored counts, nothing for an older API", () => {
  assert.equal(describeEngine(undefined), null);
  const fast = describeEngine({
    name: "fast",
    label: "fast (version d61-1)",
    text: "Forecast engine: fast (version d61-1)",
    ready: true,
    fingerprint: "abc",
    batch_workers: 6,
    stored_current: 1234,
    stored_other: 48213,
    changed_from: "exact",
  });
  assert.equal(fast?.headline, "Forecast engine: fast (version d61-1)");
  assert.equal(
    fast?.detail,
    "1,234 stored forecasts belong to this engine; 48,213 belong to other engines (kept, not used); the engine changed from exact.",
  );
  const exact = describeEngine({ name: "exact", label: "exact", text: "Forecast engine: exact", ready: true, fingerprint: "", batch_workers: 0, stored_current: 5, stored_other: 0, changed_from: null });
  assert.equal(exact?.detail, "5 stored forecasts belong to this engine.");
  const unknown = describeEngine({ name: null, label: null, text: "Forecast engine: not known yet", ready: false, fingerprint: "", batch_workers: 0, stored_current: 0, stored_other: 0, changed_from: null });
  assert.equal(unknown?.detail, null);
});

test("isEndpointMissing recognises a 404 (an older API)", () => {
  assert.equal(isEndpointMissing({ status: 404 }), true);
  assert.equal(isEndpointMissing({ status: 500 }), false);
  assert.equal(isEndpointMissing(null), false);
  assert.equal(isEndpointMissing(new Error("x")), false);
});

test("formatDuration gives seconds, minutes and hours", () => {
  assert.equal(formatDuration(0.4), "< 1 min");
  assert.equal(formatDuration(42), "42 s");
  assert.equal(formatDuration(60), "1 min");
  assert.equal(formatDuration(1094), "18 min");
  assert.equal(formatDuration(3600), "1 h");
  assert.equal(formatDuration(4320), "1 h 12 min");
  assert.equal(formatDuration(21600), "6 h");
  assert.equal(formatDuration(Number.NaN), "unknown");
  assert.equal(formatDuration(null), "unknown");
  assert.equal(formatDuration(-5), "unknown");
});

test("the pre-flight summary: where N comes from, forecasts, cache, seconds each, total time", () => {
  assert.equal(everySourceText(block()), "15 bars (Settings default)");
  assert.equal(everySourceText(block({ every_n: 4, every_source: "node" })), "4 bars (set on the block)");
  assert.equal(
    blockLine(block()),
    "Block kr: every 15 bars (Settings default); 2,880 forecasts (0 cached, 2,880 to compute); 0.38 s each (estimated)",
  );
  assert.match(blockLine(block({ seconds_each_source: "measured", cached: 880, missing: 2000 })), /880 cached, 2,000 to compute\); 0\.38 s each \(measured\)$/);
  assert.equal(totalLine(info()), "2,880 forecasts in total (0 cached, 2,880 to compute); estimated time 18 min");
  const two = info({ blocks: [block(), block({ node_id: "k2", every_n: 5, every_source: "node", forecasts: 100 })] });
  assert.equal(summaryLines(two).length, 3);
  assert.match(summaryLines(two)[1], /^Block k2: every 5 bars \(set on the block\)/);
});

test("Patch D69: a stored time that was not used is said in one sentence, and only then", () => {
  assert.equal(ignoredCostLine(block()), null);
  assert.equal(ignoredCostLine(block({ seconds_measured_ignored: undefined })), null);
  assert.equal(ignoredCostLine(block({ seconds_measured_ignored: Number.NaN })), null);
  assert.equal(ignoredCostLine(block({ seconds_measured_ignored: -1 })), null);
  assert.equal(
    ignoredCostLine(block({ seconds_measured_ignored: 22 })),
    "Block kr: the saved time of 22.00 s for each forecast looked wrong, so it was not used. The time shown is an estimate.",
  );
  assert.match(ignoredCostLine(block({ seconds_measured_ignored: 452.9 })) ?? "", /saved time of 8 min for each forecast/);
  assert.match(ignoredCostLine(block({ seconds_measured_ignored: 1e-9 })) ?? "", /saved time of less than 0\.01 s for each forecast/);
  assert.match(ignoredCostLine(block({ interval: "1-HOUR", seconds_measured_ignored: 3 })) ?? "", /^Block kr \(1-HOUR\): the saved time of 3\.00 s/);
  const plain = summaryLines(info());
  assert.equal(plain.length, 2);
  assert.ok(!plain.some((l) => l.includes("looked wrong")));
  const withIgnored = summaryLines(info({ blocks: [block({ seconds_measured_ignored: 22 })] }));
  assert.equal(withIgnored.length, 3);
  assert.match(withIgnored[1], /looked wrong/);
  assert.match(withIgnored[2], /forecasts in total/);
});

const MULTI = (): ForecastInfo =>
  info({
    blocks: [block({ forecasts: 2000, missing: 2000 }), block({ node_id: "k1h", slot: 2, interval: "1-HOUR", bar_type: "BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL", forecasts: 880, missing: 880, cached: 0, every_n: 1 })],
    timeframes: [
      { interval: "1-MINUTE", blocks: 1, forecasts: 2000, cached: 0, missing: 2000, skipped: 0 },
      { interval: "1-HOUR", blocks: 1, forecasts: 880, cached: 100, missing: 780, skipped: 0, candles: { interval: "1-HOUR", rows: 12000, source: "catalog", from_base: false, missing: 0 } },
    ],
    forecasts: 2880,
  });

test("Patch D44: a block of an additional timeframe names it, a base block does not", () => {
  assert.match(blockLine(block({ node_id: "k1h", interval: "1-HOUR", slot: 2 })), /^Block k1h \(1-HOUR\): every 15 bars/);
  assert.match(blockLine(block()), /^Block kr: every/);
});

test("Patch D44: the pre-flight lists the forecasts per timeframe, then the total (limits apply to it)", () => {
  const lines = summaryLines(MULTI());
  assert.equal(lines.length, 5);
  assert.match(lines[1], /^Block k1h \(1-HOUR\): /);
  assert.equal(lines[2], "1-MINUTE: 1 block; 2,000 forecasts (0 cached, 2,000 to compute)");
  assert.equal(lines[3], "1-HOUR: 1 block; 880 forecasts (100 cached, 780 to compute); own candles 12,000 (from the catalog)");
  assert.equal(lines[4], totalLine(MULTI()));
  assert.match(lines[4], /^2,880 forecasts in total/);
});

test("Patch D44: timeframeLine shows skipped forecasts, missing candles and every candle source", () => {
  const t = { interval: "4-HOUR", blocks: 2, forecasts: 10, cached: 0, missing: 10, skipped: 3 };
  assert.equal(timeframeLine(t), "4-HOUR: 2 blocks; 10 forecasts (0 cached, 10 to compute); 3 skipped");
  const c = (source: "catalog" | "mixed" | "aggregated" | "none", missing: number) => timeframeLine({ ...t, skipped: 0, candles: { interval: "4-HOUR", rows: 50, source, from_base: source === "aggregated", missing } });
  assert.match(c("mixed", 0), /own candles 50 \(catalog and aggregated\)$/);
  assert.match(c("aggregated", 0), /\(aggregated from the base candles\)$/);
  assert.match(c("none", 7), /\(no candles found, 7 missing\)$/);
});

test("Patch D44: a single base timeframe (or an older API without timeframes) keeps the display unchanged", () => {
  assert.equal(showTimeframes(info()), false);
  assert.equal(showTimeframes(info({ timeframes: [] })), false);
  assert.equal(showTimeframes(info({ timeframes: [{ interval: "1-MINUTE", blocks: 1, forecasts: 2880, cached: 0, missing: 2880, skipped: 0 }] })), false);
  assert.equal(summaryLines(info({ timeframes: [{ interval: "1-MINUTE", blocks: 1, forecasts: 2880, cached: 0, missing: 2880, skipped: 0 }] })).length, 2);
  // one timeframe that is not the base (candles of its own) is still shown
  const only = info({ timeframes: [{ interval: "1-HOUR", blocks: 1, forecasts: 1, cached: 0, missing: 1, skipped: 0, candles: { interval: "1-HOUR", rows: 5, source: "catalog", from_base: false, missing: 0 } }] });
  assert.equal(showTimeframes(only), true);
});

test("the Kronos Inspector note says a block works on any timeframe port", () => {
  assert.match(KRONOS_INSPECTOR_NOTE, /any port/);
  assert.match(KRONOS_INSPECTOR_NOTE, /its own timeframe|that port's own timeframe/);
});

test("Patch D44: the compile info names the timeframe and port of each Kronos block, and the node need", () => {
  assert.deepEqual(kronosInfoLines(undefined), []);
  assert.deepEqual(
    kronosInfoLines([
      { slot: 1, interval: "1-MINUTE", base: true },
      { slot: 2, interval: "1-HOUR", base: false, bar_ns: 3600000000000 },
    ]),
    ["1-MINUTE (bar): forecasts from the base series", "1-HOUR (bar_2): forecasts from the candles of its own timeframe"],
  );
  assert.deepEqual(kronosInfoLines([{}]), ["block 1: forecasts from the base series"]);
  assert.equal(needsNodeText(undefined), null);
  assert.equal(needsNodeText([]), null);
  assert.equal(needsNodeText(["other"]), null);
  assert.match(needsNodeText(["timeframe_blocks"]) ?? "", /restarted into the new image/);
});

test("isForecastInfo guards the shape", () => {
  assert.equal(isForecastInfo(info()), true);
  assert.equal(isForecastInfo({}), false);
  assert.equal(isForecastInfo(null), false);
  assert.equal(isForecastInfo({ blocks: "x", forecasts: 1 }), false);
});

test("forecastRefusal maps exactly the two refusals", () => {
  const tooMany = { status: 422, code: "kronos_too_many_forecasts", message: "Too many; try N=30 or 5-MINUTE", payload: { forecast: info() } };
  const r = forecastRefusal(tooMany);
  assert.equal(r?.kind, "too_many");
  assert.equal(r?.message, "Too many; try N=30 or 5-MINUTE");
  assert.equal(r?.kind === "too_many" ? r.forecast?.forecasts : null, 2880);
  assert.equal(forecastRefusal({ ...tooMany, payload: {} })?.kind === "too_many", true);
  assert.equal(forecastRefusal({ status: 503, code: "forecaster_unavailable", message: "down", payload: {} })?.kind, "unavailable");
  assert.equal(forecastRefusal({ status: 422, code: "forecaster_unavailable", message: "down", payload: {} })?.kind, "unavailable");
  // anything else behaves as before
  assert.equal(forecastRefusal({ status: 500, code: "forecaster_unavailable", message: "x", payload: {} }), null);
  assert.equal(forecastRefusal({ status: 400, code: "kronos_too_many_forecasts", message: "x", payload: {} }), null);
  assert.equal(forecastRefusal({ status: 422, code: "validation_error", message: "x", payload: {} }), null);
  assert.equal(forecastRefusal({ status: 0, code: "network_error", message: "x", payload: {} }), null);
  assert.equal(forecastRefusal(new Error("boom")), null);
  assert.equal(forecastRefusal(null), null);
});

test("forecastRefusal maps the size refusal (Patch D79) to its own kind and keeps the compute one", () => {
  const large = { status: 422, code: "kronos_backtest_too_large", message: "this backtest would carry 12,000 Kronos forecasts", payload: { forecast: info() } };
  const r = forecastRefusal(large);
  assert.equal(r?.kind, "too_large");
  assert.equal(r?.message, "this backtest would carry 12,000 Kronos forecasts");
  assert.equal(r?.kind === "too_large" ? r.forecast?.forecasts : null, 2880);
  // the early refusal has no blocks in its forecast object: the panel shows the message alone
  const early = forecastRefusal({ ...large, payload: { forecast: { forecasts: 12000, max_backtest_forecasts: 9300 } } });
  assert.equal(early?.kind === "too_large" ? early.forecast : "x", null);
  assert.equal(forecastRefusal({ ...large, payload: {} })?.kind, "too_large");
  assert.equal(forecastRefusal({ ...large, status: 400 }), null);
  assert.equal(forecastRefusal({ status: 422, code: "kronos_too_many_forecasts", message: "x", payload: {} })?.kind, "too_many");
});

test("actionableWarnings keeps the Kronos warning and drops the could-not-check notices", () => {
  const w = [{ code: "sizing_unchecked" }, { code: "price_unknown" }, { code: "kronos_many_forecasts" }, { code: "order_too_small" }];
  assert.deepEqual(actionableWarnings(w).map((x) => x.code), ["kronos_many_forecasts", "order_too_small"]);
  assert.deepEqual(actionableWarnings([{ code: "sizing_unchecked" }]), []);
});

test("forecastingLabel is the phase text of a job that computes forecasts", () => {
  assert.equal(forecastingLabel({ phase: "forecasting", progress: 0.374 }), "Computing Kronos forecasts 37 %");
  assert.equal(forecastingLabel({ phase: "forecasting", progress: 0 }), "Computing Kronos forecasts 0 %");
  assert.equal(forecastingLabel({ phase: "forecasting", progress: 1.7 }), "Computing Kronos forecasts 100 %");
  assert.equal(forecastingLabel({ phase: "forecasting", progress: Number.NaN }), "Computing Kronos forecasts 0 %");
  assert.equal(forecastingLabel({ phase: "running", progress: 0.5 }), null);
});

test("kronosMetaText and kronosWarnings", () => {
  assert.equal(kronosMetaText(undefined), null);
  assert.equal(kronosMetaText({ used: true, message: "", forecasts: 2880 }), "Kronos: 2,880 forecasts");
  assert.equal(kronosMetaText({ used: true, message: "", forecasts: 1 }), "Kronos: 1 forecast");
  assert.equal(kronosMetaText({ used: false, message: "forecaster off", forecasts: 0 }), "Kronos: not used (forecaster off)");
  assert.equal(kronosMetaText({ used: false, message: "", forecasts: 0 }), "Kronos: not used");
  const ws = [{ code: "kronos_forecasts_missing" }, { code: "other" }];
  assert.deepEqual(kronosWarnings(ws), [{ code: "kronos_forecasts_missing" }]);
  assert.deepEqual(kronosWarnings(undefined), []);
});

test("the Inspector sentence says the forecaster starts with the lab (no command) and the t / t+1 rule", () => {
  assert.match(KRONOS_INSPECTOR_NOTE, /starts with the lab by itself/);
  assert.doesNotMatch(KRONOS_INSPECTOR_NOTE, /docker|--profile/);
  assert.match(KRONOS_INSPECTOR_NOTE, /bars up to t and is usable from bar t\+1/);
});
