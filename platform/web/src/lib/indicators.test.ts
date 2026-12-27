// Patch D77: the pure part of the Indicators block: which pane a value goes on, the series built from telemetry rows, the requests
// that keep them up to date, the legend, and what the block says when there is nothing to draw.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_POINTS,
  MAX_SERIES_KEYS,
  PRICE_PANE,
  TEXT,
  chartPoints,
  cleanPoints,
  defaultInterval,
  groupBlocks,
  indicatorsState,
  lastTimes,
  legendOf,
  mergeSeries,
  minChartHeight,
  noneHints,
  oldText,
  paneOf,
  planRequests,
  precisionFor,
  subPanes,
  type StateInput,
} from "./indicators.ts";
import { parseMeta, type TeleBlock, type TeleMeta } from "./telemetry.ts";

const block = (k: string, l: string, n: string, p: "price" | "osc", c: TeleBlock["c"] = "ind"): TeleBlock => ({ k, c, l, n, p, o: [] });
const metaOf = (...b: TeleBlock[]): TeleMeta => ({ m: "abc", cv: 28, bs: 60, b, a: [] });

const EMA = block("2.value", "EMA (20)", "ema", "price");
const SMA = block("3.value", "SMA (50)", "sma", "price");
const BB_UP = block("4.upper", "Bollinger bands (20,2) Upper", "bollinger", "price");
const RSI = block("5.value", "RSI (14)", "rsi", "osc");
const RSI7 = block("6.value", "RSI (7)", "rsi", "osc");
const MACD = block("7.macd", "MACD (12,26) MACD line", "macd", "osc");
const MACD_SIG = block("7.signal", "MACD (12,26) Signal", "macd", "osc");
const ADX = block("8.adx", "ADX (14) ADX", "adx", "osc");
const KR_PCT = block("9.pct", "Kronos forecast Change", "kronos_forecast", "osc");
const KR_SPREAD = block("9.spread", "Kronos forecast Spread", "kronos_forecast", "osc");
const KR_CLOSE = block("9.close", "Kronos forecast Close", "kronos_forecast", "price");
const MYSTERY = block("10.value", "Future indicator (3)", "future_thing", "osc");
const MYSTERY2 = block("11.value", "Another one", "another_thing", "osc");
const COND = block("12.out", "RSI below 30", "less_than", "osc", "cond");
const SRC = block("1.value", "Close", "price", "price", "src");

test("a value in the price's own unit (the block table says so) goes on the price pane", () => {
  for (const b of [EMA, SMA, BB_UP, KR_CLOSE]) assert.equal(paneOf(b).id, PRICE_PANE, b.l);
});

test("a known own-scale kind goes on the pane of its kind, shared by every value of that kind", () => {
  assert.equal(paneOf(RSI).id, paneOf(RSI7).id);
  assert.equal(paneOf(MACD).id, paneOf(MACD_SIG).id);
  assert.notEqual(paneOf(RSI).id, paneOf(MACD).id);
  assert.notEqual(paneOf(RSI).id, PRICE_PANE);
  assert.equal(paneOf(ADX).id, "adx");
  assert.notEqual(paneOf(ADX).id, paneOf(RSI).id, "RSI and ADX are both 0 to 100 but are two kinds: two panes");
  assert.deepEqual(paneOf(RSI).refs, [30, 70]);
  assert.deepEqual(paneOf(MACD).refs, []);
  // the Kronos change in percent and its spread are not the same unit: two panes
  assert.notEqual(paneOf(KR_PCT).id, paneOf(KR_SPREAD).id);
});

test("a value of a kind this page does not know gets a pane of its own and is never drawn on the price pane", () => {
  const a = paneOf(MYSTERY);
  const b = paneOf(MYSTERY2);
  assert.notEqual(a.id, PRICE_PANE);
  assert.notEqual(a.id, b.id);
  assert.equal(a.title, "Future indicator (3)");
  assert.deepEqual(a.refs, []);
  // the size of the number is not looked at: an own-scale value stays off the price pane whatever it is
  const g = groupBlocks(metaOf(MYSTERY));
  assert.deepEqual(g.series.map((s) => s.pane), [a.id]);
  assert.equal(g.series[0].pane === PRICE_PANE, false);
});

test("grouping a block table: the price pane first, one pane per scale group in order of appearance, only indicator outputs", () => {
  const g = groupBlocks(metaOf(SRC, EMA, RSI, COND, MACD, SMA, RSI7, MACD_SIG, MYSTERY));
  assert.deepEqual(g.panes.map((p) => p.id), [PRICE_PANE, "rsi", "macd", "own:10.value"]);
  assert.deepEqual(g.series.map((s) => [s.key, s.pane]), [["2.value", PRICE_PANE], ["5.value", "rsi"], ["7.macd", "macd"], ["3.value", PRICE_PANE], ["6.value", "rsi"], ["7.signal", "macd"], ["10.value", "own:10.value"]]);
  assert.equal(g.series.find((s) => s.key === "12.out"), undefined, "a condition has no series");
  assert.equal(g.series.find((s) => s.key === "1.value"), undefined, "a price field has no series");
  assert.deepEqual(subPanes(g).map((p) => p.id), ["rsi", "macd", "own:10.value"]);
  for (const p of g.panes) assert.equal(new Set(g.series.filter((s) => s.pane === p.id).map((s) => s.color)).size, g.series.filter((s) => s.pane === p.id).length, "each value of a pane has its own colour");
  assert.deepEqual(g.series.map((s) => s.label), ["EMA (20)", "RSI (14)", "MACD (12,26) MACD line", "SMA (50)", "RSI (7)", "MACD (12,26) Signal", "Future indicator (3)"], "the names as the Builder shows them");
});

test("with no block table, or no indicator block, there is a price pane and no series", () => {
  assert.deepEqual(groupBlocks(null).series, []);
  assert.deepEqual(groupBlocks(null).panes.map((p) => p.id), [PRICE_PANE]);
  assert.deepEqual(groupBlocks(metaOf(COND, SRC)).series, []);
});

test("at most 100 values are charted (every row a table can name; the Monitor service keeps no more) and a repeated key is taken once", () => {
  const many = Array.from({ length: 120 }, (_, n) => block(`${n + 2}.value`, `EMA (${n + 2})`, "ema", "price"));
  assert.equal(groupBlocks(metaOf(...many)).series.length, MAX_SERIES_KEYS);
  assert.equal(groupBlocks(metaOf(EMA, EMA)).series.length, 1);
});

test("a block table as the Monitor service sends it is read, an unknown scale hint is 'own scale'", () => {
  const meta = parseMeta({ m: "x", cv: 28, bs: 60, b: [{ k: "2.value", c: "ind", l: "EMA (20)", n: "ema", p: "price", o: [] }, { k: "3.value", c: "ind", l: "Odd", n: "odd", p: "weird", o: [] }], a: [] });
  assert.deepEqual(groupBlocks(meta).series.map((s) => s.pane), [PRICE_PANE, "own:3.value"]);
});

// ---- rows -> series ----------------------------------------------------------------------------------------

test("points: rows out of order are sorted, a time twice keeps the last value, non-numbers and NaN are dropped", () => {
  const rows = [[120, 2], [60, 1], [180, 3], [120, 2.5], [240, "x"], [300, null], ["300", 5], [360, Number.NaN], [420, Infinity], [480, undefined], "junk", [], [540], null, [600, 6]];
  assert.deepEqual(cleanPoints(rows), [[60, 1], [120, 2.5], [180, 3], [600, 6]]);
  assert.deepEqual(cleanPoints(null), []);
  assert.deepEqual(cleanPoints("abc"), []);
  assert.deepEqual(cleanPoints({}), []);
});

test("the chart points sit on the open time of the chart candle that holds the bar, one per candle", () => {
  // bars of 1 minute closing at 120, 180, ... on a 5 minute chart: 120, 180, 240 close inside the candle that opened at 0; 300 closes the candle of 0 too
  const pts: [number, number][] = [[120, 1], [180, 2], [240, 3], [300, 4], [360, 5]];
  assert.deepEqual(chartPoints(pts, 60, 300), [{ time: 0, value: 4 }, { time: 300, value: 5 }]);
  assert.deepEqual(chartPoints(pts, 60, 60), [{ time: 60, value: 1 }, { time: 120, value: 2 }, { time: 180, value: 3 }, { time: 240, value: 4 }, { time: 300, value: 5 }]);
  assert.deepEqual(chartPoints([[180, 2], [120, 1], [120, 9]], 60, 60), [{ time: 60, value: 9 }, { time: 120, value: 2 }], "out of order and a repeated time");
  assert.deepEqual(chartPoints(undefined, 60, 60), []);
});

test("a value that appears later has only its later points, and a key with no point has none", () => {
  const first = chartPoints([[600, 7], [660, 8]], 60, 60);
  assert.deepEqual(first, [{ time: 540, value: 7 }, { time: 600, value: 8 }]);
  assert.deepEqual(chartPoints([], 60, 60), []);
});

test("requests: a key with no point yet is asked in full, a known key only for what is new, at most 8 keys each", () => {
  const keys = Array.from({ length: 10 }, (_, n) => `${n + 2}.value`);
  assert.deepEqual(planRequests(keys, {}), [{ keys: keys.slice(0, 8) }, { keys: keys.slice(8) }]);
  const last: Record<string, number> = Object.fromEntries(keys.map((k, n) => [k, 1000 + n]));
  assert.deepEqual(planRequests(keys, last), [{ keys: keys.slice(0, 8), since: 1000 }, { keys: keys.slice(8), since: 1008 }]);
  // a value that appears later: the new key is fetched in full, the others from where they are
  const mixed = planRequests(["2.value", "3.value"], { "2.value": 500 });
  assert.deepEqual(mixed, [{ keys: ["3.value"] }, { keys: ["2.value"], since: 500 }]);
  assert.deepEqual(planRequests([], {}), []);
  assert.deepEqual(planRequests(["2.value", "2.value"], {}), [{ keys: ["2.value"] }], "a key twice is asked once");
  assert.equal(planRequests(Array.from({ length: 40 }, (_, n) => `${n}.value`), {}).reduce((n, r) => n + r.keys.length, 0), 40, "every key of the table is asked for (the cap is 100)");
});

test("merging: new points are added in time order, a repeated time keeps the new value, the same object comes back when nothing is new", () => {
  const have = { "2.value": [[60, 1], [120, 2]] as [number, number][] };
  const same = mergeSeries(have, { "2.value": [[60, 1], [120, 2]] });
  assert.equal(same, have);
  assert.equal(mergeSeries(have, {}), have);
  const more = mergeSeries(have, { "2.value": [[120, 2.5], [180, 3]], "3.value": [[180, 9]] });
  assert.deepEqual(more, { "2.value": [[60, 1], [120, 2.5], [180, 3]], "3.value": [[180, 9]] });
  assert.deepEqual(have, { "2.value": [[60, 1], [120, 2]] }, "the held series is not changed");
  assert.deepEqual(mergeSeries(have, { "2.value": [[30, 0], [20, "x" as unknown as number]] })["2.value"], [[30, 0], [60, 1], [120, 2]], "late and bad rows");
  const big = mergeSeries({}, { k: Array.from({ length: MAX_POINTS + 50 }, (_, n) => [n, n] as [number, number]) });
  assert.equal(big.k.length, MAX_POINTS);
  assert.equal(big.k[0][0], 50, "the oldest are dropped");
  assert.deepEqual(lastTimes({ a: [[1, 1], [5, 2]], b: [] }), { a: 5 });
});

test("the default timeframe is the strategy's own bar size when the chart has it", () => {
  assert.equal(defaultInterval(60), "1-MINUTE");
  assert.equal(defaultInterval(300), "5-MINUTE");
  assert.equal(defaultInterval(3600), "1-HOUR");
  assert.equal(defaultInterval(86400), "1-DAY");
  assert.equal(defaultInterval(120), "1-MINUTE", "no 2 minute chart: the largest size below it");
  assert.equal(defaultInterval(7200), "1-HOUR");
  assert.equal(defaultInterval(1), "1-MINUTE", "the 1 second chart is live only");
  assert.equal(defaultInterval(null), "1-MINUTE");
  assert.equal(defaultInterval(undefined), "1-MINUTE");
  assert.equal(defaultInterval(Number.NaN), "1-MINUTE");
});

test("the legend: a pane per group with the value names and the last value; hidden entries are marked; a value with no point says so", () => {
  const g = groupBlocks(metaOf(EMA, RSI, MACD));
  const series = { "2.value": [[60, 101.123456789], [120, 102.5]] as [number, number][], "5.value": [[60, 48.2]] as [number, number][] };
  const legend = legendOf(g, series, new Set(["5.value"]));
  assert.deepEqual(legend.map((p) => [p.id, p.title]), [[PRICE_PANE, "Price"], ["rsi", "RSI"], ["macd", "MACD"]]);
  assert.deepEqual(legend[0].entries, [{ key: "2.value", label: "EMA (20)", color: g.series[0].color, dash: 0, last: "102.5", hidden: false }]);
  assert.deepEqual(legend[1].entries.map((e) => [e.label, e.last, e.hidden]), [["RSI (14)", "48.2", true]]);
  assert.deepEqual(legend[2].entries.map((e) => [e.label, e.last]), [["MACD (12,26) MACD line", "no value yet"]]);
  // the price pane is listed even when it has no value of its own
  assert.deepEqual(legendOf(groupBlocks(metaOf(RSI)), {}, new Set()).map((p) => p.id), [PRICE_PANE, "rsi"]);
});

test("the number format keeps the digits a small value needs", () => {
  assert.equal(precisionFor([30000.5, 29000]), 2);
  assert.equal(precisionFor([48.2, 51]), 3);
  assert.equal(precisionFor([1.5]), 4);
  assert.equal(precisionFor([0.0042]), 5, "never more than 5 digits");
  assert.equal(precisionFor([]), 2);
  assert.equal(precisionFor([Number.NaN]), 2);
  assert.ok(minChartHeight(3) > minChartHeight(0));
});

// ---- what the block says --------------------------------------------------------------------------------------

const GOOD: StateInput = {
  scope: "tab",
  oneStrategy: true,
  unavailable: false,
  loaded: true,
  row: { age_s: 12 },
  latestLoaded: true,
  meta: metaOf(EMA, RSI),
  grouping: groupBlocks(metaOf(EMA, RSI)),
  seriesLoaded: true,
  points: 40,
  mainnet: false,
};
const state = (over: Partial<StateInput>) => indicatorsState({ ...GOOD, ...over });

test("the block draws when there is something to draw", () => {
  const s = state({});
  assert.equal(s.kind, "ok");
  assert.equal(s.text, "");
});

test("the All tab with no single strategy asks to pick one (it never draws several)", () => {
  const s = state({ scope: "all", oneStrategy: false });
  assert.equal(s.kind, "pick");
  assert.equal(s.text, TEXT.pick);
  assert.equal(state({ scope: "all", oneStrategy: false, row: null, unavailable: true }).kind, "pick", "the pick comes first");
  assert.equal(state({ scope: "all", oneStrategy: true }).kind, "ok", "one strategy is chosen");
});

test("each empty state: its own sentence, and the reasons only where a reason is likely", () => {
  assert.equal(state({ unavailable: true }).kind, "unavailable");
  assert.equal(state({ loaded: false }).kind, "loading");
  const none = state({ row: null });
  assert.equal(none.kind, "none");
  assert.equal(none.text, TEXT.none);
  assert.equal(none.hints.length, 3);
  assert.ok(none.hints[0].includes("version 25"));
  assert.ok(none.hints.some((h) => h.includes("1,000 values") && h.includes("17 hours") && h.includes("restart")));
  assert.ok(none.hints.some((h) => h.includes("first bar")));
  assert.ok(!none.hints.some((h) => h.includes("Mainnet")), "the Mainnet reason only on the Mainnet node");
  const main = state({ row: null, mainnet: true });
  assert.ok(main.hints.some((h) => h === "Telemetry is off by default on the Mainnet node."));
  assert.deepEqual(main.hints, noneHints(true));
  assert.equal(state({ latestLoaded: false }).kind, "loading");
  const noTable = state({ meta: null });
  assert.equal(noTable.kind, "no-table");
  assert.equal(noTable.text, TEXT.noTable);
  const noInd = state({ meta: metaOf(COND, SRC), grouping: groupBlocks(metaOf(COND, SRC)) });
  assert.equal(noInd.kind, "no-indicators");
  assert.equal(noInd.text, TEXT.noIndicators);
  assert.equal(state({ seriesLoaded: false }).kind, "loading");
  const noValues = state({ points: 0 });
  assert.equal(noValues.kind, "no-values");
  assert.equal(noValues.text, TEXT.noValues);
  const old = state({ row: { age_s: 6 * 3600 + 1 } });
  assert.equal(old.kind, "old");
  assert.equal(old.text, oldText(6));
  for (const s of [none, noTable, noInd, noValues, old]) {
    assert.ok(!/\.env|docker|compose/i.test([s.text, ...s.hints].join(" ")), "no instruction to edit a file or type a command");
    assert.ok(s.text.endsWith("."), "one plain sentence");
  }
});

test("the order of the checks: no telemetry beats an old row, no table beats no indicators, no indicators beat no values", () => {
  assert.equal(state({ row: null, meta: null, points: 0 }).kind, "none");
  assert.equal(state({ meta: null, points: 0, grouping: groupBlocks(null) }).kind, "no-table");
  assert.equal(state({ meta: metaOf(COND), grouping: groupBlocks(metaOf(COND)), points: 0 }).kind, "no-indicators");
  assert.equal(state({ points: 0, row: { age_s: 6 * 3600 + 5 } }).kind, "old", "data older than the window is told as such");
  assert.equal(state({ row: { age_s: null } }).kind, "ok", "a row with no age counts as current");
});

test("a note appears under the chart when the last evaluation is old, not at once", () => {
  assert.equal(state({ row: { age_s: 100 } }).text, "");
  assert.equal(state({ row: { age_s: 299 } }).text, "");
  assert.equal(state({ row: { age_s: 600 } }).text, "The last evaluation was 10 minutes ago.");
  const hourly = { ...metaOf(EMA), bs: 3600 };
  assert.equal(state({ meta: hourly, row: { age_s: 3000 } }).text, "", "an hourly strategy is not late after 50 minutes");
});
