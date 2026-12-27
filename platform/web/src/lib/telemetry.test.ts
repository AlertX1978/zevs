import assert from "node:assert/strict";
import { test } from "node:test";
import {
  KIND_LABEL,
  LOG_KINDS,
  MAX_MARKERS,
  NO_LOG_FILTER,
  candleTime,
  decide,
  filterLog,
  fmtValue,
  indexBlocks,
  levelLines,
  lineData,
  markersFrom,
  operandText,
  overlayCandidates,
  parseLatest,
  parseLog,
  parseLogEntry,
  parseMeta,
  parseSeries,
  parseSummary,
  type TeleBar,
  type TeleLogEntry,
  type TeleMeta,
} from "./telemetry.ts";

const meta: TeleMeta = {
  m: "abcd1234",
  cv: 25,
  bs: 60,
  b: [
    { k: "2.value", c: "src", l: "Price field", n: "price", p: "price", o: [] },
    { k: "3.value", c: "ind", l: "EMA (10)", n: "ema", p: "price", o: [["input", "2.value"]] },
    { k: "4.value", c: "ind", l: "EMA (30)", n: "ema", p: "price", o: [["input", "2.value"]] },
    { k: "5.value", c: "ind", l: "RSI (14)", n: "rsi", p: "osc", o: [["input", "2.value"]] },
    { k: "6.value", c: "src", l: "Constant", n: "constant", p: "osc", o: [] },
    { k: "7.out", c: "cond", l: "Crosses above", n: "crosses_above", p: "osc", o: [["a", "3.value"], ["b", "4.value"]] },
    { k: "8.out", c: "cond", l: "Less than", n: "less_than", p: "osc", o: [["a", "5.value"], ["b", "6.value"]] },
  ],
  a: [
    { x: 0, n: "market_buy", l: "Market buy", o: [["when", "7.out"]] },
    { x: 1, n: "market_sell", l: "Market sell", o: [["when", "8.out"]] },
  ],
};

const bar = (over: Partial<TeleBar> = {}): TeleBar => ({
  t: 1_800_000_060,
  c: 100,
  x: { "2.value": 100, "3.value": 99.5, "4.value": 100.2, "5.value": 48.2, "6.value": 35, "7.out": false, "8.out": false },
  g: [],
  p: null,
  l: {},
  q: [0, 0, 0],
  tc: 0,
  ...over,
});

const entry = (over: Partial<TeleLogEntry> = {}): TeleLogEntry => ({ ts: 1_800_000_061, bt: 1_800_000_060, kind: "entry", text: "BUY order submitted", detail: "", price: 100, s: "GraphStrategy-ab12", i: "BTCUSDT-LINEAR.BYBIT", n: 1, ...over });

test("parsers accept the dashboard's answers and drop what is wrong", () => {
  const m = parseMeta({ ...meta, b: [...meta.b, { nope: 1 }, "x"], extra: 1 });
  assert.equal(m?.b.length, 7);
  assert.equal(m?.a.length, 2);
  assert.equal(m?.bs, 60);
  assert.equal(parseMeta(null), null);
  assert.equal(parseMeta({ b: "x" }), null);
  const odd = parseMeta({ b: [{ k: "1.value", c: "weird", l: 5 }], a: [{ x: "0" }] });
  assert.equal(odd?.b[0].c, "var");
  assert.equal(odd?.b[0].l, "");
  assert.deepEqual(odd?.a, []);

  const latest = parseLatest({ strategy_id: "S", instrument_id: "BTCUSDT-LINEAR.BYBIT", bars: 3, events: 1, age_s: 2.5, bar: { t: 5, c: 1, x: { "1.value": 2, bad: "x", "2.out": true }, g: [0, "x"], p: ["LONG", "0.01", 99], l: { sl: 98, tr: null, junk: 1 }, q: [0, 0, 0] }, meta, recent: [entry(), { kind: 5 }] });
  assert.ok(latest);
  assert.deepEqual(latest.bar?.x, { "1.value": 2, bad: null, "2.out": true });
  assert.deepEqual(latest.bar?.g, [0]);
  assert.deepEqual(latest.bar?.l, { sl: 98, tr: null });
  assert.equal(latest.recent.length, 1);
  assert.equal(parseLatest({}), null);
  assert.equal(parseLatest("x"), null);

  assert.deepEqual(parseSummary({ strategies: [{ strategy_id: "A", instrument_id: "X", bars: 1, events: 0, age_s: 1, bar: null }, { nope: 1 }] })?.map((r) => r.strategy_id), ["A"]);
  assert.equal(parseSummary({}), null);
  assert.deepEqual(parseSeries({ series: { "3.value": [[1, 2], [3, "x"], [4, 5]], "9.value": "x" } }), { "3.value": [[1, 2], [4, 5]] });
  assert.equal(parseSeries({}), null);
  assert.equal(parseLog({ entries: [entry(), 5, { ts: "x" }] })?.length, 1);
  assert.equal(parseLogEntry({ ts: 1, kind: "skip", s: "S" })?.detail, "");
  assert.equal(parseLog(null), null);
});

test("values read as text", () => {
  assert.equal(fmtValue(null), "no value");
  assert.equal(fmtValue(undefined), "no value");
  assert.equal(fmtValue(true), "true");
  assert.equal(fmtValue(false), "false");
  assert.equal(fmtValue(48.2), "48.2");
  assert.equal(fmtValue(51207.123456), "51207.1");
  assert.equal(fmtValue(0.00001234), "1.234e-5");
  assert.equal(fmtValue(12345678), "1.235e+7");
  assert.equal(fmtValue(0), "0");
});

test("operands of a comparison read like the rule that was tested", () => {
  const idx = indexBlocks(meta);
  const rsi = meta.b.find((b) => b.k === "8.out")!;
  assert.equal(operandText(rsi, idx, bar().x!), "RSI (14) 48.2 < Constant 35");
  const cross = meta.b.find((b) => b.k === "7.out")!;
  assert.equal(operandText(cross, idx, bar().x!), "EMA (10) 99.5 crosses above EMA (30) 100.2");
  const generic = { k: "9.out", c: "cond" as const, l: "Momentum", n: "momentum_up", p: "osc" as const, o: [["value", "5.value"]] as [string, string][] };
  assert.equal(operandText(generic, idx, bar().x!), "value RSI (14) = 48.2");
});

test("the decision says why no order was sent", () => {
  const d = decide(meta, bar(), [])!;
  assert.equal(d.conditions.length, 2);
  assert.deepEqual(d.conditions.map((c) => c.value), [false, false]);
  assert.match(d.headline, /^No order: /);
  assert.match(d.headline, /Market buy: condition false, Crosses above \(EMA \(10\) 99\.5 crosses above EMA \(30\) 100\.2\)/);
  assert.match(d.headline, /Market sell: condition false, Less than \(RSI \(14\) 48\.2 < Constant 35\)/);
  assert.ok(d.actions.every((a) => !a.fired));

  // a signal with an order
  const sent = decide(meta, bar({ g: [0], x: { ...bar().x!, "7.out": true } }), [entry()])!;
  assert.equal(sent.headline, "Order sent: BUY order submitted at 100");
  assert.equal(sent.actions[0].fired, true);
  assert.equal(sent.conditions[0].value, true);

  // a signal that was refused, with the reason and its numbers
  const skip = entry({ kind: "skip", text: "max_position_reached", detail: "max position 0.02, room 0" });
  const blocked = decide(meta, bar({ g: [0] }), [skip])!;
  assert.equal(blocked.headline, "Signal fired, no order: max_position_reached (max position 0.02, room 0)");
  const silent = decide(meta, bar({ g: [0] }), [entry({ kind: "noentry", text: "cooldown" })])!;
  assert.equal(silent.headline, "Signal fired, no order: cooldown");
  const denied = decide(meta, bar({ g: [0] }), [entry({ kind: "denied", text: "order denied", detail: "NOTIONAL_EXCEEDS_MAX" })])!;
  assert.match(denied.headline, /order denied \(NOTIONAL_EXCEEDS_MAX\)/);

  // a signal and nothing else known
  assert.match(decide(meta, bar({ g: [1] }), [])!.headline, /^Signal fired for Market sell; no order recorded/);
  // events of an older bar do not explain this bar
  assert.match(decide(meta, bar({ g: [0] }), [entry({ bt: 5 })])!.headline, /^Signal fired for Market buy/);
  // an exit
  assert.equal(decide(meta, bar(), [entry({ kind: "exit", text: "stop loss" })])!.headline, "Exit: stop loss");
  // no table (meta lost) still reports the values by key
  const bare = decide(null, bar(), [])!;
  assert.equal(bare.conditions.length, 0);
  assert.equal(bare.headline, "Waiting for the strategy's block table (it is re-sent at least every 10 minutes)");
  assert.equal(decide({ ...meta, a: [] }, bar(), [])!.headline, "No action block in this strategy");
  assert.equal(decide(meta, null, []), null);
  assert.equal(decide(meta, { ...bar(), x: undefined }, []), null);
});

test("the indicators that fit the price chart are overlays, the others are listed", () => {
  const c = overlayCandidates(meta, bar());
  assert.deepEqual(c.map((x) => [x.key, x.onPrice]), [["3.value", true], ["4.value", true], ["5.value", false]]);
  assert.notEqual(c[0].color, c[1].color);
  // an indicator hinted "price" whose value is nowhere near the price (EMA of an RSI) is not drawn on the price scale
  const far = overlayCandidates(meta, bar({ x: { ...bar().x!, "3.value": 31 } }));
  assert.equal(far.find((x) => x.key === "3.value")?.onPrice, false);
  assert.deepEqual(overlayCandidates(null, null), []);
});

test("overlay points sit on chart candle times", () => {
  assert.equal(candleTime(1_800_000_060, 60, 60), 1_800_000_000);
  assert.equal(candleTime(1_800_000_360, 60, 300), 1_800_000_300);
  // 1-minute strategy bars on a 5-minute chart: one point per candle (the last bar inside it wins)
  const points: [number, number][] = [1, 2, 3, 4, 5, 6, 7].map((i) => [1_800_000_000 + i * 60, i]);
  const data = lineData(points, 60, 300);
  assert.deepEqual(data.map((d) => d.time), [...new Set(data.map((d) => d.time))]);
  assert.ok(data.every((d, i) => i === 0 || d.time > data[i - 1].time));
  assert.ok(data.every((d) => d.time % 300 === 0));
  assert.equal(data[0].value, 5); // the bar closing at +300 s is the last one of the candle opening at +0
  // a 15-minute strategy on a 1-minute chart: sparse points, never duplicates
  assert.equal(lineData([[1_800_000_900, 1], [1_800_001_800, 2]], 900, 60).length, 2);
  assert.deepEqual(lineData(undefined, 60, 60), []);
});

test("markers: entries by side, exits, signals; capped and sorted", () => {
  const log = [
    entry({ bt: 1_800_000_180, text: "SELL order submitted" }),
    entry({ bt: 1_800_000_060 }),
    entry({ bt: 1_800_000_240, kind: "exit", text: "stop loss" }),
    entry({ bt: 1_800_000_300, kind: "signal", text: "x" }),
    entry({ bt: 1_800_000_320, kind: "skip", text: "x" }),
  ];
  const all = markersFrom(log, 60, 60, { entries: true, exits: true, signals: true });
  assert.deepEqual(all.map((m) => m.time), [1_800_000_000, 1_800_000_120, 1_800_000_180, 1_800_000_240]);
  assert.deepEqual(all.map((m) => m.shape), ["arrowUp", "arrowDown", "square", "circle"]);
  assert.equal(all[0].position, "belowBar");
  assert.equal(all[1].position, "aboveBar");
  assert.equal(all[2].text, "Exit stop loss");
  assert.equal(markersFrom(log, 60, 60, { entries: false, exits: true, signals: false }).length, 1);
  assert.equal(markersFrom(log, 60, 60, { entries: false, exits: false, signals: false }).length, 0);
  const many = Array.from({ length: MAX_MARKERS + 50 }, (_, i) => entry({ bt: 1_800_000_000 + i * 60 }));
  const capped = markersFrom(many, 60, 60, { entries: true, exits: true, signals: true });
  assert.equal(capped.length, MAX_MARKERS);
  assert.equal(capped[capped.length - 1].time, 1_800_000_000 + (MAX_MARKERS + 49) * 60 - 60);
});

test("price lines: stop loss, take profit, an armed trail, break-even; none when flat", () => {
  assert.deepEqual(levelLines(bar()), []);
  assert.deepEqual(levelLines(null), []);
  const open = bar({ p: ["LONG", "0.01", 100], l: { sl: 99, tp: 102, tr: 100.5, ta: true, be: 100.1, ba: false } });
  assert.deepEqual(levelLines(open).map((l) => [l.id, l.price, l.title]), [["sl", 99, "SL"], ["tp", 102, "TP"], ["tr", 100.5, "Trail"]]);
  const idle = bar({ p: ["SHORT", "1", 100], l: { sl: 101, tr: 99, ta: false, be: 100, ba: true } });
  assert.deepEqual(levelLines(idle).map((l) => l.id), ["sl", "be"]);
  assert.ok(levelLines(open).every((l) => l.color.startsWith("#")));
});

test("the log filter: kinds, strategies, text; newest first and limited", () => {
  const log = [
    entry({ n: 1, ts: 10, kind: "entry", s: "A", text: "BUY order submitted" }),
    entry({ n: 2, ts: 20, kind: "skip", s: "A", text: "max_position_reached", detail: "room 0" }),
    entry({ n: 3, ts: 30, kind: "exit", s: "B", text: "stop loss" }),
    entry({ n: 4, ts: 40, kind: "flip", s: "B", text: "Crosses above: false -> true", detail: "a EMA (10) = 101" }),
  ];
  assert.deepEqual(filterLog(log, NO_LOG_FILTER).map((e) => e.n), [4, 3, 2, 1]);
  assert.deepEqual(filterLog(log, { ...NO_LOG_FILTER, kinds: ["skip", "exit"] }).map((e) => e.n), [3, 2]);
  assert.deepEqual(filterLog(log, { ...NO_LOG_FILTER, strategies: ["B"] }).map((e) => e.n), [4, 3]);
  assert.deepEqual(filterLog(log, { ...NO_LOG_FILTER, query: "ROOM" }).map((e) => e.n), [2]);
  assert.deepEqual(filterLog(log, { ...NO_LOG_FILTER, query: "ema (10)" }).map((e) => e.n), [4]);
  assert.deepEqual(filterLog(log, { kinds: ["entry"], strategies: ["B"], query: "" }), []);
  assert.deepEqual(filterLog(log, NO_LOG_FILTER, 2).map((e) => e.n), [4, 3]);
  assert.ok(LOG_KINDS.every((k) => KIND_LABEL[k.id] === k.label));
});
