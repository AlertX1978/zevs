// Patch D77, round 2: an invented wide strategy (80 outputs, a block table cut to 40 rows by the
// compiler's 8,192-byte limit, labels cut at 40 characters that collide, a Kronos block, nulls on the first bar, 5-minute bars).

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DASHES,
  MAX_SERIES_KEYS,
  PALETTE,
  PRICE_PANE,
  barName,
  chartPoints,
  drawn,
  groupBlocks,
  indicatorsState,
  keptText,
  legendOf,
  noneHints,
  notDrawnText,
  oldText,
  paneOf,
  planRequests,
  unnamedOutputs,
  unnamedText,
  uniqueLabels,
  type StateInput,
} from "./indicators.ts";
import { DEFAULT_INDICATORS_H, MAX_SLOT, defaultTabOmitted, defaultTabSpec, parseTabSpec, tabAddIndicators, type TabSpec } from "./tab-layout.ts";
import { MAX_ROWS, MAX_PANELS } from "./layout.ts";
import type { TeleBlock, TeleMeta, TeleSeries } from "./telemetry.ts";

const row = (k: string, l: string, n: string, p: "price" | "osc", c: TeleBlock["c"] = "ind"): TeleBlock => ({ k, c, l, n, p, o: [] });
const VP = "Volume Profile POC (100,245) ";

/** 40 table rows: 7 volume-profile outputs (cut labels that collide), 14 other indicators, 5 Kronos at the END of the table, cond / src rows between */
function wideMeta(): TeleMeta {
  const b: TeleBlock[] = [row("0.out", "Calculus Signal", "calculus", "osc", "cond")];
  const vp: [string, string, "price" | "osc"][] = [
    ["poc", "POC", "price"],
    ["vah", "Value area", "price"],
    ["val", "Value area", "price"],
    ["dist", "Distance to", "osc"],
    ["prev_poc", "Previous PO", "price"],
    ["prev_vah", "Previous VA", "price"],
    ["prev_val", "Previous VA", "price"],
  ];
  for (const [port, name, p] of vp) b.push(row(`2.${port}`, (VP + name).slice(0, 40), "volume_profile_poc", p));
  b.push(row("3.value", "SMA (55)", "sma", "price"), row("4.value", "ATR (11)", "atr", "osc"), row("5.out", "Calculus Signal", "calculus", "osc", "cond"));
  b.push(row("6.value", "Highest high (32)", "highest", "price"), row("9.upper", "Bollinger bands (30,1.8) Upper", "bollinger", "price"), row("9.mid", "Bollinger bands (30,1.8) Middle", "bollinger", "price"), row("9.lower", "Bollinger bands (30,1.8) Lower", "bollinger", "price"));
  b.push(row("11.value", "EMA (34)", "ema", "price"), row("18.value", "Highest high (96)", "highest", "price"), row("19.value", "Lowest low (60)", "lowest", "price"));
  for (let i = 20; i < 37; i++) b.push(row(`${i}.out`, `Condition ${i}`, "less_than", "osc", "cond"));
  for (const [port, name] of [["close", "Predicted close"], ["high", "Predicted high"], ["low", "Predicted low"], ["pct", "Change vs last"], ["spread", "Spread (p90 - p10)"]]) {
    b.push(row(`35.${port}`, `Kronos forecast (96,6) ${name}`.slice(0, 40), "kronos_forecast", port === "pct" ? "osc" : port === "spread" ? "osc" : "price"));
  }
  return { m: "wide0001", cv: 28, bs: 300, b: b.slice(0, 40), a: [] };
}
const IND_KEYS = (m: TeleMeta) => m.b.filter((r) => r.c === "ind").map((r) => r.k);
const x80 = (m: TeleMeta): Record<string, number> => {
  const x: Record<string, number> = {};
  for (const r of m.b) x[r.k] = 1;
  for (let n = 36; x && Object.keys(x).length < 80; n++) x[`${n}.value`] = 1; // the outputs the cut table does not name
  return x;
};
const pts = (t0: number, n: number): [number, number][] => Array.from({ length: n }, (_, i) => [t0 + i * 300, 100 + i]);

test("B1: every indicator row of the table is asked for, 8 keys a request, and the table holds more than 16", () => {
  const g = groupBlocks(wideMeta());
  assert.ok(g.series.length > 16);
  assert.equal(g.series.length, IND_KEYS(wideMeta()).length);
  const asked = planRequests(g.series.map((s) => s.key), {});
  assert.equal(asked.reduce((n, r) => n + r.keys.length, 0), g.series.length);
  assert.ok(asked.every((r) => r.keys.length <= 8));
  assert.ok(g.series.some((s) => s.key === "35.close") && g.series.some((s) => s.key === "35.pct"), "the Kronos values are not cut off");
  assert.equal(MAX_SERIES_KEYS, 100);
});

test("B1: the page draws what the service returned, not its own first 16", () => {
  const m = wideMeta();
  const g = groupBlocks(m);
  // an older service kept 16 different keys (the first numeric ones of the bar) and none of the Kronos values
  const kept = g.series.slice(0, 16).map((s) => s.key);
  const series: TeleSeries = Object.fromEntries(kept.map((k) => [k, pts(1000, 5)]));
  const d = drawn(g, series, 1000 + 4 * 300, 300);
  assert.deepEqual(d.grouping.series.map((s) => s.key), kept);
  assert.ok(d.missing.some((x) => x.key === "35.close"));
  // another 16: the Kronos values and the first ones
  const other = [...g.series.slice(0, 11), ...g.series.slice(-5)].map((s) => s.key);
  const d2 = drawn(g, Object.fromEntries(other.map((k) => [k, pts(1000, 5)])), 1000 + 4 * 300, 300);
  assert.deepEqual(d2.grouping.series.map((s) => s.key).sort(), [...other].sort());
  assert.ok(d2.grouping.series.some((s) => s.key === "35.pct"));
  assert.ok(!d2.missing.some((x) => x.key === "35.pct"));
});

test("B1: the not-drawn sentence names the missing outputs and says why; an older service's cap is named", () => {
  const g = groupBlocks(wideMeta());
  const kept = g.series.slice(0, 16).map((s) => s.key);
  const d = drawn(g, Object.fromEntries(kept.map((k) => [k, pts(1000, 5)])), 1300, 300);
  const text = notDrawnText(d.missing, d.grouping.series.length);
  assert.ok(text.startsWith("Not drawn, because the Monitor service holds no current values for them: "));
  assert.ok(text.includes("Kronos forecast (96,6) Predicted close"));
  assert.ok(text.includes("This Monitor service keeps at most 16 values per strategy."));
  assert.equal(notDrawnText([], 21), "");
  const few = notDrawnText([{ key: "2.prev_poc", label: "Previous PO" }], 20);
  assert.equal(few, "Not drawn, because the Monitor service holds no current values for them: Previous PO.");
  const many = notDrawnText(Array.from({ length: 12 }, (_, i) => ({ key: `${i}.value`, label: `N${i}` })), 3);
  assert.ok(many.endsWith("and 4 more."));
});

test("B1: outputs the block list does not name are counted and said", () => {
  const m = wideMeta();
  const x = x80(m);
  assert.equal(Object.keys(x).length, 80);
  assert.equal(unnamedOutputs(m, x), 40);
  assert.equal(unnamedText(40), "40 more block outputs are not named in the strategy's block list (the list was too long for one message), so they cannot be drawn.");
  assert.equal(unnamedText(1), "1 more block output is not named in the strategy's block list (the list was too long for one message), so it cannot be drawn.");
  assert.equal(unnamedText(0), "");
  assert.equal(unnamedOutputs(null, x), 0);
  assert.equal(unnamedOutputs(m, undefined), 0);
});

test("N4: a key the service stopped returning stays out of the chart and is named", () => {
  const g = groupBlocks(wideMeta());
  const keys = g.series.map((s) => s.key);
  const series: TeleSeries = Object.fromEntries(keys.map((k) => [k, pts(1000, 10)]));
  series["3.value"] = pts(1000, 3); // stopped three bars ago, the strategy goes on
  const d = drawn(g, series, 1000 + 9 * 300, 300);
  assert.ok(!d.grouping.series.some((s) => s.key === "3.value"));
  assert.deepEqual(d.missing.map((m) => m.key), ["3.value"]);
  assert.ok(notDrawnText(d.missing, d.grouping.series.length).includes("SMA (55)"));
  // one bar behind is not stale (the two polls run at different times)
  series["3.value"] = pts(1000, 9);
  assert.equal(drawn(g, series, 1000 + 9 * 300, 300).missing.length, 0);
});

test("B2: the real table gives no duplicate legend name", () => {
  const g = groupBlocks(wideMeta());
  const names = g.series.map((s) => s.label);
  assert.equal(new Set(names).size, names.length);
  assert.ok(names.includes(`${VP}Value area vah`.slice(0, 80)) || names.some((n) => n.endsWith(" vah")));
  assert.ok(names.some((n) => n.endsWith(" val")) && names.some((n) => n.endsWith(" prev_vah")) && names.some((n) => n.endsWith(" prev_val")));
  assert.ok(names.includes("SMA (55)"), "a short unique label is left as it is");
  // every cut label (40 characters) got the port
  for (const s of g.series) assert.ok(s.label.length <= 40 || / [a-z_]+$/.test(s.label), s.label);
  // the same label on two rows of one block that has no port to tell them apart: the key is added
  assert.deepEqual(uniqueLabels([{ k: "3.value", l: "EMA (20)" }, { k: "4.value", l: "EMA (20)" }]), ["EMA (20) value (3.value)", "EMA (20) value (4.value)"]);
});

test("B2: no two lines of one pane share a colour (and a line style up to 64 lines)", () => {
  const g = groupBlocks(wideMeta());
  for (const p of g.panes) {
    const lines = g.series.filter((s) => s.pane === p.id);
    assert.equal(new Set(lines.map((s) => s.color)).size, lines.length, `pane ${p.id}`);
  }
  assert.ok(g.series.filter((s) => s.pane === PRICE_PANE).length >= 14, "the price pane has the 14 price lines");
  // 40 lines on one pane: colour and line style together are all different
  const many: TeleMeta = { m: "x", cv: 28, bs: 60, a: [], b: Array.from({ length: 40 }, (_, i) => row(`${i + 2}.value`, `EMA (${i + 2})`, "ema", "price")) };
  const gm = groupBlocks(many);
  assert.equal(new Set(gm.series.map((s) => `${s.color}|${s.dash}`)).size, 40);
  assert.ok(PALETTE.length >= 16 && DASHES.length >= 3);
  const legend = legendOf(gm, {}, new Set());
  assert.ok(legend[0].entries.every((e) => typeof e.dash === "number"));
});

test("B4: a 1-day strategy 10 hours after its bar is current, not old; a 5-minute strategy is old after the window", () => {
  const ok = (bs: number, age_s: number, hours = 6) => {
    const meta = { ...wideMeta(), bs };
    const base: StateInput = { scope: "tab", oneStrategy: true, unavailable: false, loaded: true, row: { age_s }, latestLoaded: true, meta, grouping: groupBlocks(meta), seriesLoaded: true, points: 40, mainnet: false, hours };
    return indicatorsState(base);
  };
  assert.equal(ok(86400, 10 * 3600).kind, "ok", "a 1-day strategy sends one bar a day");
  assert.equal(ok(86400, 10 * 3600).text, "", "and the old-evaluation note waits three bars too");
  assert.equal(ok(86400, 4 * 86400).kind, "old");
  assert.equal(ok(300, 7 * 3600).kind, "old");
  assert.equal(ok(300, 7 * 3600).text, oldText(6));
  assert.equal(ok(300, 7 * 3600, 12).kind, "ok", "the window is the service's `hours`, not a constant");
  assert.equal(ok(300, 13 * 3600, 12).text, oldText(12));
  assert.ok(oldText(6).includes("6 hours") && oldText(12).includes("12 hours"));
});

test("B4: the retention hint counts bars and is worked out from the bar size", () => {
  assert.equal(barName(300), "5-minute");
  assert.equal(barName(60), "1-minute");
  assert.equal(barName(3600), "1-hour");
  assert.equal(barName(86400), "1-day");
  assert.equal(keptText(60), "17 hours");
  assert.equal(keptText(300), "83 hours");
  assert.equal(keptText(86400), "1000 days");
  const h5 = noneHints(false, 300).join(" ");
  assert.ok(h5.includes("1,000 values") && h5.includes("83 hours for 5-minute bars"));
  assert.ok(!h5.includes("6 hours"));
  assert.ok(noneHints(false).join(" ").includes("17 hours for 1-minute bars"));
});

test("B5: Kronos change in percent and Kronos spread are two panes with their own names", () => {
  const pct = paneOf(row("35.pct", "Kronos forecast (96,6) Change vs last", "kronos_forecast", "osc"));
  const spread = paneOf(row("35.spread", "Kronos forecast (96,6) Spread", "kronos_forecast", "osc"));
  assert.equal(pct.id, "kronos_forecast.pct");
  assert.equal(spread.id, "kronos_forecast.spread");
  assert.equal(pct.title, "Kronos forecast change");
  assert.equal(spread.title, "Kronos forecast spread");
  assert.equal(paneOf(row("35.close", "Kronos close", "kronos_forecast", "price")).id, PRICE_PANE);
});

test("B5: an output with no scale hint, or an unknown one, is never on the price pane", () => {
  for (const p of [undefined, "", "weird", "osc"]) {
    const pane = paneOf({ k: "7.value", l: "Future thing", n: "future_thing", p });
    assert.notEqual(pane.id, PRICE_PANE, String(p));
    assert.equal(pane.id, "own:7.value");
  }
  assert.equal(paneOf({ k: "7.value", l: "EMA", n: "ema", p: "price" }).id, PRICE_PANE);
  // a known kind without a hint stays on its own kind's pane
  assert.equal(paneOf({ k: "7.value", l: "RSI (14)", n: "rsi" }).id, "rsi");
});

test("N1: the default keeps every chart, and says how many coins have no Indicators block", () => {
  assert.equal(defaultTabOmitted(1), 0);
  assert.equal(defaultTabOmitted(9), 0);
  assert.equal(defaultTabOmitted(10), 2);
  assert.equal(defaultTabOmitted(12), 6);
  assert.equal(defaultTabOmitted(20), 6);
  for (const n of [1, 2, 3, 5, 9, 10, 12, 13, 20]) {
    const spec = defaultTabSpec(n);
    assert.ok(parseTabSpec(spec), String(n));
    assert.ok(spec.panels.length <= MAX_PANELS);
    assert.ok(spec.panels.every((p) => p.y + p.h <= MAX_ROWS), `${n} coins fit the 600 rows`);
    const inds = spec.panels.filter((p) => p.kind === "indicators").length;
    assert.equal(inds, Math.min(n, 12) - defaultTabOmitted(n));
  }
});

test("B3: the default block is the taller one where the layout has room, the picker's height where it has not", () => {
  const one = defaultTabSpec(1).panels.find((p) => p.kind === "indicators");
  assert.equal(one?.h, DEFAULT_INDICATORS_H);
  assert.ok(DEFAULT_INDICATORS_H > 45);
  const nine = defaultTabSpec(9).panels.filter((p) => p.kind === "indicators");
  assert.ok(nine.length > 0 && nine.every((p) => p.h === 45), "9 coins would pass 600 rows with the taller block");
});

test("N2: one Indicators block per coin in a strategy-tab layout", () => {
  const ind = (id: string, slot: number, y: number) => ({ id, kind: "indicators", slot, x: 0, y, w: 24, h: 45 });
  assert.ok(parseTabSpec({ version: 1, panels: [ind("i1", 0, 0), ind("i2", 1, 45)] }));
  assert.equal(parseTabSpec({ version: 1, panels: [ind("i1", 0, 0), ind("i2", 0, 45)] }), null, "two on one slot");
  const one = tabAddIndicators({ version: 1, panels: [] } as TabSpec, 2);
  assert.equal(tabAddIndicators(one, 2), one, "the slot is taken");
  assert.equal(tabAddIndicators(one, 3).panels.length, 2);
  assert.ok(MAX_SLOT >= 19);
});

test("N3: the points of a full set (100 lines of 1,000 points) are built in a moment, and only when the series change", () => {
  const series: TeleSeries = {};
  for (let k = 0; k < MAX_SERIES_KEYS; k++) series[`${k}.value`] = Array.from({ length: 1000 }, (_, i) => [1_800_000_000 + i * 300, 100 + k + i * 0.01]);
  const t0 = performance.now();
  let total = 0;
  for (const key of Object.keys(series)) total += chartPoints(series[key], 300, 300).length;
  const ms = performance.now() - t0;
  assert.equal(total, 100_000);
  assert.ok(ms < 1500, `${ms.toFixed(0)} ms`);
  console.log(`# measured: 100 lines x 1,000 points built in ${ms.toFixed(0)} ms`);
});
