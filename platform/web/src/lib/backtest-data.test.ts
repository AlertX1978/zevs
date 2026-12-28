import assert from "node:assert/strict";
import { test } from "node:test";
import { aboutDuration, bybitHasNothing, defaultRange, downloadCancelledText, completeStart, downloadFailedText, holesText, keptText, stillLacking, tooManyCandles, tooMuchMissing } from "./backtest-data.ts";
import type { CoverageReport, CoverageSeries, JobState } from "./coverage.ts";

const now = Date.parse("2026-12-28T12:00:30Z");

const series = (over: Partial<CoverageSeries>): CoverageSeries => ({
  role: "base",
  slot: 1,
  interval: "1-MINUTE",
  bar_type: "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
  symbol: "BTCUSDT",
  start: "2026-11-28T00:00:00Z",
  end: "2026-12-28T00:00:00Z",
  expected_bars: 100,
  existing_bars: 0,
  missing_bars: 100,
  missing: [],
  ...over,
});

const report = (...rows: CoverageSeries[]): CoverageReport => ({
  purpose: "backtest",
  instrument_id: "BTCUSDT-LINEAR.BYBIT",
  applicable: true,
  native_warmup: false,
  series: rows,
  missing_total_bars: rows.reduce((a, s) => a + s.missing_bars, 0),
  missing_series: rows.length,
  estimated_requests: 1,
  auto_download: true,
  auto_download_max_klines: 600000,
  complete: false,
});

test("the form starts with what is stored, otherwise with the last 30 days", () => {
  const stored = { start: "2026-01-01T00:00:00Z", end: "2026-02-01T00:00:00Z" };
  assert.deepEqual(defaultRange(stored, null, now), stored);
  assert.deepEqual(defaultRange(undefined, null, now), { start: "2026-11-28T12:00:00Z", end: "2026-12-28T12:00:00Z" });
});

test("a coin listed later than the last 30 days starts at its listing", () => {
  assert.equal(defaultRange(undefined, Date.parse("2026-12-20T07:00:00Z"), now).start, "2026-12-20T07:00:00Z");
  assert.equal(defaultRange(undefined, Date.parse("2020-03-25T00:00:00Z"), now).start, "2026-11-28T12:00:00Z");
});

test("how long, in words", () => {
  assert.equal(aboutDuration(4), "about 10 seconds");
  assert.equal(aboutDuration(312), "about 5 minutes");
});

test("a failed and a cancelled download name what is missing and what to do, in one sentence", () => {
  const r = report(series({}), series({ role: "native", interval: "1-HOUR" }));
  const failed = downloadFailedText(r, "Bybit returned HTTP 500");
  assert.match(failed, /^No backtest was started, because 1-minute candles of BTCUSDT from 2026-11-28 to 2026-12-28 \(and 1 more\) could not be downloaded/);
  assert.match(failed, /What was downloaded is kept; check the internet connection and press Run backtest again\.$/);
  assert.doesNotMatch(downloadFailedText(r, "Bybit error 10001: refused"), /internet/);
  assert.match(downloadCancelledText(r, true), /cancelled in another window/);
  assert.match(downloadCancelledText(r), /you cancelled the download.*What was downloaded is kept; press Run backtest to download the rest\.$/);
});

const job = (state: string, result: { existing_bars: number; bars_fetched: number; still_missing_bars: number } | null): JobState => ({
  id: "j",
  state,
  progress: 1,
  message: state,
  results: result ? { BTCUSDT: result } : undefined,
});

test("only the series whose download did not finish are named as missing", () => {
  const r = report(series({}), series({ role: "native", interval: "1-HOUR" }));
  assert.deepEqual(stillLacking(r, [job("completed", null), job("failed", null)]).series.map((s) => s.interval), ["1-HOUR"]);
  assert.equal(stillLacking(r, undefined).series.length, 2);
});


test("what Bybit does not have is named; a period without any candle is no test", () => {
  const some = job("completed", { existing_bars: 0, bars_fetched: 90, still_missing_bars: 10 });
  const none = job("completed", { existing_bars: 0, bars_fetched: 0, still_missing_bars: 100 });
  assert.equal(bybitHasNothing(report(series({})), [some]), false);
  assert.equal(bybitHasNothing(report(series({})), [none]), true);
  assert.equal(bybitHasNothing(report(series({ role: "mark" })), [none]), false);
});

test("more than 2 % missing: from when the candles are complete, and the sentence about the holes", () => {
  const gap = { start: "2026-12-01T00:00:00Z", end: "2026-12-03T00:00:00Z", bars: 2880 };
  const s = series({ expected_bars: 43_200, existing_bars: 40_320, missing_bars: 2880, missing: [gap], complete_from: gap.end, longest_hole: 2880 });
  assert.equal(tooMuchMissing(report(s)).length, 1);
  assert.equal(completeStart(report(s), "2026-11-28T00:00:00Z", "2026-12-28T00:00:00Z"), "2026-12-03T00:00:00Z");
  assert.equal(completeStart(report(s), "2026-11-28T00:00:00Z", "2026-12-02T00:00:00Z"), null);
  assert.equal(holesText(report(s)), "2,880 of 43,200 1-minute candles of BTCUSDT are missing, the longest hole is 2,880. The test uses what there is.");
  // exactly 2 % runs, and the newest candles of the period are no hole
  assert.equal(tooMuchMissing(report({ ...s, missing_bars: 864 })).length, 0);
  const tail = { start: "2026-12-27T23:45:00Z", end: s.end, bars: 15 };
  assert.equal(tooMuchMissing(report({ ...s, expected_bars: 100, missing_bars: 15, missing: [tail] })).length, 0);
  assert.equal(tooMuchMissing(report({ ...s, delisted: true })).length, 0);
});

test("a period longer than a backtest holds is said before anything is downloaded", () => {
  assert.equal(tooManyCandles("1-MINUTE", "2025-01-01T00:00:00Z", "2026-01-01T00:00:00Z"), null);
  assert.match(tooManyCandles("1-MINUTE", "2020-06-01T00:00:00Z", "2025-10-01T00:00:00Z") ?? "", /at most 1,500,000 candles/);
});

test("a full disk that left the series empty promises nothing about what is kept", () => {
  const report = { series: [], missing_total_bars: 5 } as unknown as CoverageReport;
  const needs = "Your candles are safe, but Zevs needs free space to put them back. Free some space, then restart Zevs.";
  assert.equal(downloadFailedText(report, needs), `No backtest was started. ${needs}`);
  assert.equal(keptText(needs), "");
  const full = "the disk is full: 0.20 GB are needed and 0.01 GB are free. Free some space and start again; what was downloaded is kept";
  assert.equal(downloadFailedText(report, full).match(/kept/g)?.length, 1);
  assert.equal(keptText(full), " Press Run backtest to download the rest.");
});

test("a cancel that came when everything was stored says so", () => {
  const report = { series: [], missing_total_bars: 0 } as unknown as CoverageReport;
  assert.equal(downloadCancelledText(report, false, true), "No backtest was started, because you cancelled. All candles are stored; press Run backtest.");
  assert.doesNotMatch(downloadCancelledText(report), /All candles are stored/);  // only what a check said
});
