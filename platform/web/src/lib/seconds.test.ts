import assert from "node:assert/strict";
import { test } from "node:test";
import { describeDuration, isBacktestSeries, isSecondInterval, liveWarmup, secondRecordingProblem, secondsOf } from "./seconds.ts";
import { mapDeployError } from "./settings.ts";
import type { MarketDataDoc } from "./types.ts";

test("isBacktestSeries: EXTERNAL series and the recorded 5/10/15/30-second candles only", () => {
  assert.equal(isBacktestSeries({ aggregation_source: "EXTERNAL", interval: "1-MINUTE" }), true);
  for (const i of ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"]) assert.equal(isBacktestSeries({ aggregation_source: "INTERNAL", interval: i }), true, i);
  for (const i of ["1-SECOND", "7-SECOND", "1-MINUTE", "60-SECOND"]) assert.equal(isBacktestSeries({ aggregation_source: "INTERNAL", interval: i }), false, i);
});

test("isSecondInterval / secondsOf", () => {
  assert.equal(isSecondInterval("5-SECOND"), true);
  assert.equal(isSecondInterval("1-MINUTE"), false);
  assert.equal(isSecondInterval(null), false);
  assert.equal(secondsOf("15-SECOND"), 15);
  assert.equal(secondsOf("1-HOUR"), null);
});

test("describeDuration matches the API wording", () => {
  assert.equal(describeDuration(45), "45 seconds");
  assert.equal(describeDuration(150), "2.5 minutes");
  assert.equal(describeDuration(120), "2 minutes");
});

test("liveWarmup: warm-up bars x interval, only for second candles", () => {
  const w = liveWarmup("5-SECOND", 30);
  assert.equal(w?.seconds, 155);
  assert.match(w?.text ?? "", /31 bars, no exchange history/);
  assert.match(w?.text ?? "", /about 2\.6 minutes/);
  assert.equal(liveWarmup("30-SECOND", 31)?.seconds, 960);
  assert.equal(liveWarmup("1-MINUTE", 30), null);
  assert.equal(liveWarmup("5-SECOND", 0), null);
  assert.equal(liveWarmup(undefined, 30), null);
});

const doc = (over: Partial<MarketDataDoc> = {}, recording = true): MarketDataDoc =>
  ({
    pending: false,
    intervals: ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"],
    live_interval: "1-SECOND",
    instruments: [{ instrument_id: "BTCUSDT-LINEAR.BYBIT", source: "recorded", intervals: ["10-SECOND"], explicit: true }],
    node: { available: true, recording, second_candles_enabled: recording, applied: true },
    ...over,
  }) as unknown as MarketDataDoc;

test("secondRecordingProblem: disabled interval, recording off, unlisted instrument, minute interval", () => {
  assert.match(secondRecordingProblem(doc(), "BTCUSDT-LINEAR.BYBIT", "5-SECOND") ?? "", /5-SECOND candles are not recorded for BTCUSDT-LINEAR.BYBIT/);
  assert.equal(secondRecordingProblem(doc(), "BTCUSDT-LINEAR.BYBIT", "10-SECOND"), null);
  assert.equal(secondRecordingProblem(doc(), "SOLUSDT-LINEAR.BYBIT", "5-SECOND"), null); // not listed: records once deployed
  assert.match(secondRecordingProblem(doc({}, false), "BTCUSDT-LINEAR.BYBIT", "10-SECOND") ?? "", /Bar recording is switched off on the node.*Settings, Market data/);
  assert.doesNotMatch(secondRecordingProblem(doc({}, false), "BTCUSDT-LINEAR.BYBIT", "10-SECOND") ?? "", /\.env|RECORD_BARS|docker/);
  assert.equal(secondRecordingProblem(doc(), "BTCUSDT-LINEAR.BYBIT", "1-MINUTE"), null);
  assert.equal(secondRecordingProblem(null, "BTCUSDT-LINEAR.BYBIT", "5-SECOND"), null);
});

const rec = (effective: Record<string, boolean>, sources: Record<string, string>) => ({
  recording: { effective: { enabled: true, bar_spec: "1-MINUTE-LAST", second_bars: true, ...effective }, sources: { enabled: "env", bar_spec: "env", second_bars: "env", ...sources } },
});

test("secondRecordingProblem: a saved off value is a problem while the node still records (round 2)", () => {
  const off = secondRecordingProblem(doc(rec({ enabled: false }, { enabled: "settings" }) as never), "BTCUSDT-LINEAR.BYBIT", "10-SECOND") ?? "";
  assert.match(off, /Candle recording is switched off in Settings \(Market data, Recording\).*node next starts.*restart the node/);
  assert.match(secondRecordingProblem(doc(rec({ second_bars: false }, { second_bars: "settings" }) as never), "BTCUSDT-LINEAR.BYBIT", "10-SECOND") ?? "", /switched off in Settings/);
  assert.doesNotMatch(off, /\.env|RECORD_BARS|docker/);
  // minute strategies and a default (not saved) value are not touched
  assert.equal(secondRecordingProblem(doc(rec({ enabled: false }, { enabled: "settings" }) as never), "BTCUSDT-LINEAR.BYBIT", "1-MINUTE"), null);
  assert.equal(secondRecordingProblem(doc(rec({ enabled: false }, {}) as never), "BTCUSDT-LINEAR.BYBIT", "10-SECOND"), null);
  // saved on while the node runs off: the text says it is saved and waits for the next start
  const waiting = secondRecordingProblem(doc({ ...rec({ enabled: true }, { enabled: "settings" }) } as never, false), "BTCUSDT-LINEAR.BYBIT", "10-SECOND") ?? "";
  assert.match(waiting, /switched off on the node\. It is switched on in Settings and applies when the node next starts/);
});

test("mapDeployError keeps the API message of second_candles_not_recorded", () => {
  const info = mapDeployError({ code: "second_candles_not_recorded", message: "5-SECOND candles are not recorded for X", status: 422, payload: {} } as never);
  assert.equal(info?.code, "second_candles_not_recorded");
  assert.equal(info?.message, "5-SECOND candles are not recorded for X");
  assert.equal(info?.settingsLink, true);
});
