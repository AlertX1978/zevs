// Patch D64: the backtest mode helpers (default, the three basis point fields, request fields, texts, phase label).

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  BPS_HINT,
  MAX_REALISTIC_DAYS,
  lastDaysStart,
  periodProblem,
  DEFAULT_FUNDING,
  DEFAULT_LIMIT_FILL,
  DEFAULT_MODE,
  DEFAULT_SLIPPAGE_TEXTS,
  FUNDING_SENTENCE,
  LIMIT_SENTENCE,
  REALISTIC_WARNING_CODES,
  fundingSentence,
  MARK_LABEL_FALLBACK,
  MODE_SENTENCE,
  checkSlippage,
  downloadingLabel,
  isMarkSeries,
  markLabel,
  modeFields,
  modeLabel,
  modeOf,
  realisticLines,
  realisticWarnings,
  resultMode,
  slippageProblem,
  slippageSentence,
} from "./realistic.ts";
import { phaseText, phasesFor } from "./feeds.ts";
import { isBacktestSeries } from "./seconds.ts";

test("the page opens on Realistic with 1, 5 and 0 basis points", () => {
  assert.equal(DEFAULT_MODE, "realistic");
  assert.deepEqual(DEFAULT_SLIPPAGE_TEXTS, { candle_close: "1", stop: "5", target: "0" });
  assert.equal(BPS_HINT, "1 bp = 0.01 %");
  assert.deepEqual(checkSlippage(DEFAULT_SLIPPAGE_TEXTS), { values: { candle_close: 1, stop: 5, target: 0 }, errors: {} });
});

test("each mode has one plain sentence", () => {
  assert.match(MODE_SENTENCE.fast, /^Stop loss and take profit fill at their price/);
  assert.match(MODE_SENTENCE.realistic, /mark price/);
  assert.match(MODE_SENTENCE.realistic, /downloads mark price data the first time/);
  assert.equal(modeLabel("fast"), "Fast");
  assert.equal(modeLabel("realistic"), "Realistic");
});

test("slippage values: 0 to 100, blank and text are mistakes, a target is never negative", () => {
  for (const ok of ["0", "1", "5.5", "100", " 7 ", ".5", "0.0"]) assert.equal(slippageProblem("stop", ok), null, ok);
  for (const bad of ["", "  ", "abc", "1e2", "-1", "101", "100.1", "1,5", "NaN"]) assert.notEqual(slippageProblem("stop", bad), null, bad);
  assert.match(slippageProblem("target", "-1") ?? "", /Target exits cannot be negative/);
  assert.match(slippageProblem("candle_close", "") ?? "", /^Orders at candle close must be a number from 0 to 100/);
  const r = checkSlippage({ candle_close: "1", stop: "250", target: "-2" });
  assert.equal(r.values, null);
  assert.deepEqual(Object.keys(r.errors).sort(), ["stop", "target"]);
});

test("request fields: mode always, slippage_bps for Realistic only", () => {
  assert.deepEqual(modeFields("fast", DEFAULT_SLIPPAGE_TEXTS), { mode: "fast" });
  assert.deepEqual(modeFields("fast", { candle_close: "x", stop: "x", target: "x" }), { mode: "fast" });
  assert.deepEqual(modeFields("realistic", { candle_close: "2", stop: "7.5", target: "0" }), { mode: "realistic", slippage_bps: { candle_close: 2, stop: 7.5, target: 0 } });
  assert.equal(modeFields("realistic", { candle_close: "2", stop: "", target: "0" }), null);
});

test("a job or result without a mode is Fast", () => {
  assert.equal(modeOf({}), "fast");
  assert.equal(modeOf(null), "fast");
  assert.equal(modeOf({ mode: "other" }), "fast");
  assert.equal(modeOf({ mode: "realistic" }), "realistic");
  assert.equal(resultMode({ meta: { mode: "realistic" }, job: { mode: "fast" } }), "realistic");
  assert.equal(resultMode({ meta: {}, job: { mode: "realistic" } }), "realistic");
  assert.equal(resultMode({ meta: {}, job: {} }), "fast");
});

test("the slippage sentence of a result", () => {
  assert.equal(slippageSentence({ candle_close: 1, stop: 5, target: 0 }), "Slippage used: candle close 1 bp, stop 5 bp, target 0 bp");
  assert.equal(slippageSentence(null), null);
  assert.equal(slippageSentence({ candle_close: 1, stop: 5 }), null);
});

test("the Realistic counters become short lines; nothing for Fast or missing figures", () => {
  assert.deepEqual(realisticLines(undefined), []);
  assert.deepEqual(realisticLines({}), []);
  assert.deepEqual(realisticLines({ exits_on_mark: 12, exits_without_level: 1, candle_exits: 3, mark_holes: 2, mark_hole_minutes: 14 }), [
    "12 exits judged on the mark price",
    "1 exit without a known stop or target level",
    "3 exits decided on the candle",
    "2 gaps in the mark price data (14 minutes)",
  ]);
  assert.deepEqual(realisticLines({ exits_on_mark: 1, exits_without_level: 0, candle_exits: 0, mark_holes: 0 }), ["1 exit judged on the mark price"]);
});

test("only the two mark warnings are picked", () => {
  const w = [{ code: "mark_data_holes" }, { code: "kronos_x" }, { code: "exit_level_unknown" }];
  assert.deepEqual(realisticWarnings(w).map((x) => x.code), ["mark_data_holes", "exit_level_unknown"]);
  assert.deepEqual(realisticWarnings(undefined), []);
});

test("downloading_data is the first phase, with its own label", () => {
  assert.deepEqual(phasesFor("downloading_data").slice(0, 3), ["downloading_data", "queued", "starting"]);
  assert.equal(phaseText("downloading_data"), "downloading data");
  assert.equal(downloadingLabel({ phase: "downloading_data", progress: 0.372 }), "Downloading mark price and candle data 37 %");
  assert.equal(downloadingLabel({ phase: "downloading_data", progress: Number.NaN }), "Downloading mark price and candle data 0 %");
  assert.equal(downloadingLabel({ phase: "running", progress: 0.5 }), null);
});

test("a MARK series is recognised, labelled and never a strategy series", () => {
  assert.equal(isMarkSeries({ price_type: "MARK" }), true);
  assert.equal(isMarkSeries({ price_type: "LAST" }), false);
  assert.equal(isMarkSeries({}), false);
  assert.equal(markLabel({ label: "Mark price (x)" }), "Mark price (x)");
  assert.equal(markLabel({}), MARK_LABEL_FALLBACK);
  assert.equal(isBacktestSeries({ aggregation_source: "EXTERNAL", interval: "1-MINUTE", price_type: "MARK" }), false);
  assert.equal(isBacktestSeries({ aggregation_source: "EXTERNAL", interval: "1-MINUTE", price_type: "LAST" }), true);
});

test("a period over 270 days is a problem in Realistic only, and Last 270 days gives one that fits", () => {
  const a = "2025-01-01T00:00:00Z";
  const b = "2026-11-04T00:00:00Z";
  assert.equal(MAX_REALISTIC_DAYS, 270);
  assert.match(String(periodProblem("realistic", a, b)), /holds at most 270 days and this period is 672/);
  assert.equal(periodProblem("fast", a, b), null);
  assert.equal(periodProblem("realistic", "2026-02-07T00:00:00Z", "2026-11-04T00:00:00Z"), null); // exactly 270 days
  assert.match(String(periodProblem("realistic", "2026-02-06T23:59:00Z", "2026-11-04T00:00:00Z")), /this period is 271/);
  assert.equal(periodProblem("realistic", "", b), null);
  const from = lastDaysStart(b, 270, a);
  assert.equal(periodProblem("realistic", from, b), null);
  assert.equal(lastDaysStart(b, 270, "2026-10-01T00:00:00Z"), "2026-10-01T00:00:00.000Z"); // never before the catalog
});

test("the 270-day limit counts an end in the future as now, as the API does", () => {
  const start = new Date(Date.now() - 100 * 86400e3).toISOString();
  const future = new Date(Date.now() + 400 * 86400e3).toISOString();
  assert.equal(periodProblem("realistic", start, future), null); // 100 days to now
  const longAgo = new Date(Date.now() - 400 * 86400e3).toISOString();
  assert.match(String(periodProblem("realistic", longAgo, future)), /holds at most 270 days/);
});

test("the new realistic warnings are shown and the gap exits are counted", () => {
  const codes = ["stop_gap_exits", "realistic_custom_code", "realistic_sub_minute", "guarded_series_holes", "other"];
  assert.deepEqual(realisticWarnings(codes.map((code) => ({ code }))).map((w) => w.code), codes.slice(0, 4));
  assert.ok(realisticLines({ exits_on_mark: 4, gap_exits: 2 }).some((l) => /2 stop exits priced from the mark price after a gap/.test(l)));
});

test("D66: the page opens with funding counted and limit orders that fill only through the price", () => {
  assert.equal(DEFAULT_FUNDING, true);
  assert.equal(DEFAULT_LIMIT_FILL, "through");
  assert.match(FUNDING_SENTENCE.on, /funding/);
  assert.equal(FUNDING_SENTENCE.off, "Funding is not counted.");
  assert.match(LIMIT_SENTENCE.through, /goes past it by one tick/);
  assert.match(LIMIT_SENTENCE.touch, /as soon as a candle touches/);
});

test("D66: the two switches are sent for Realistic only", () => {
  const texts = { candle_close: "1", stop: "5", target: "0" };
  assert.deepEqual(modeFields("realistic", texts, { funding: false, limitFill: "touch" }), {
    mode: "realistic",
    slippage_bps: { candle_close: 1, stop: 5, target: 0 },
    funding: false,
    limit_fill: "touch",
  });
  assert.deepEqual(modeFields("realistic", texts, { funding: true, limitFill: "through" })?.limit_fill, "through");
  // a Fast request carries neither, whatever the switches say
  assert.deepEqual(modeFields("fast", texts, { funding: false, limitFill: "touch" }), { mode: "fast" });
  // a bad slippage value still blocks it
  assert.equal(modeFields("realistic", { ...texts, stop: "" }, { funding: true, limitFill: "through" }), null);
});

test("D66: the funding line says what was counted, never what was only asked for", () => {
  assert.equal(fundingSentence(undefined), null);
  assert.equal(fundingSentence({}), null);
  assert.equal(fundingSentence({ funding: { requested: false, applied: false } }), null);
  assert.equal(
    fundingSentence({ funding: { requested: true, applied: false, reason: "x" } }),
    "Funding was asked for but not counted in this result",
  );
  assert.equal(fundingSentence({ funding: { requested: true, applied: true, payments: 3, total: -12.5 } }), "Funding counted: 3 payments, -12.50 USDT in all");
  assert.equal(fundingSentence({ funding: { requested: true, applied: true, payments: 1, total: 4 } }), "Funding counted: 1 payment, +4.00 USDT in all");
  assert.equal(fundingSentence({ funding: { requested: true, applied: true, payments: 0, total: 0 } }), "Funding counted: 0 payments, 0.00 USDT in all");
});

test("D66: limit orders touched but not filled and priced stop entries are lines of the result", () => {
  const lines = realisticLines({ exits_on_mark: 2, limit_touched_unfilled: 3, stop_entries: 1 });
  assert.ok(lines.includes("3 limit orders touched by the price but not filled"), lines.join("|"));
  assert.ok(lines.includes("1 stop entry priced with the stop slippage"), lines.join("|"));
  assert.deepEqual(realisticLines({ limit_touched_unfilled: 0, stop_entries: 0 }), []);
});

test("D66: the new warnings are Realistic warnings", () => {
  for (const code of ["funding_not_counted", "funding_not_applied", "funding_mark_missing", "limit_touched_unfilled", "backtester_older"]) {
    assert.ok(REALISTIC_WARNING_CODES.includes(code), code);
  }
  const shown = realisticWarnings([
    { code: "backtester_older", message: "a" },
    { code: "other", message: "b" },
  ]);
  assert.deepEqual(shown.map((w) => w.code), ["backtester_older"]);
});

test("D80: refused orders, a position left open after refused closing orders and an account below zero are shown for any result", () => {
  const codes = ["orders_refused", "open_position_close_refused", "equity_below_zero"];
  for (const code of codes) assert.ok(REALISTIC_WARNING_CODES.includes(code), code);
  const shown = realisticWarnings([
    { code: "equity_below_zero", message: "a" },
    { code: "entries_skipped", message: "b" },
    { code: "orders_refused", message: "c" },
    { code: "open_position_close_refused", message: "d" },
  ]);
  assert.deepEqual(shown.map((w) => w.code), ["equity_below_zero", "orders_refused", "open_position_close_refused"]);
  // the older codes are still there
  assert.ok(REALISTIC_WARNING_CODES.includes("mark_data_holes"));
  assert.ok(REALISTIC_WARNING_CODES.includes("backtester_older"));
});
