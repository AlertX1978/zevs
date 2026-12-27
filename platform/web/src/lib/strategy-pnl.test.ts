import assert from "node:assert/strict";
import { test } from "node:test";
import type { LabelMap } from "./strategy-labels.ts";
import {
  curveIds,
  deploymentKey,
  fmtWinRate,
  groupCurves,
  groupRows,
  mergeCurve,
  moneyText,
  moneyTone,
  parseCurve,
  parseRows,
  parseSeriesResponse,
  parseSessionPnl,
  parseSessionPnlSeries,
  parseTable,
  sumCurves,
  sumTotals,
  type PnlRow,
} from "./strategy-pnl.ts";

const money = (realized: string, unrealized: string, fees = "0") => ({ USDT: { realized, unrealized, total: String(Number(realized) + Number(unrealized)), fees } });

const rawRow = (id: string, over: Record<string, unknown> = {}) => ({
  strategy_id: id,
  deployment_id: null,
  name: null,
  version: null,
  instrument_id: null,
  open_positions: 0,
  unpriced_positions: 0,
  fills: 2,
  trades: 2,
  wins: 1,
  losses: 1,
  win_rate: 0.5,
  currencies: money("6", "0"),
  ...over,
});

const LABELS: LabelMap = {
  "GraphStrategy-a1": { name: "SOL Momentum", version: 7, deployment_id: "dep1", instrument_id: "SOLUSDT-LINEAR.BYBIT" },
  "GraphStrategy-a2": { name: "SOL Momentum", version: 7, deployment_id: "dep1", instrument_id: "ETHUSDT-LINEAR.BYBIT" },
  "GraphStrategy-b1": { name: "BTC Trend", version: 2, deployment_id: "dep2", deployment_label: "BTC Trend v2 · BTCUSDT · fast=5" },
};

test("parseRows keeps usable rows with numbers and drops the rest", () => {
  const rows = parseRows([rawRow("GraphStrategy-a1", { deployment_id: "dep1", name: "SOL Momentum", version: 7 }), { strategy_id: "" }, "junk", { nope: 1 }]);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].currencies.USDT.realized, 6);
  assert.equal(rows[0].currencies.USDT.total, 6);
  assert.equal(rows[0].deployment_id, "dep1");
  assert.equal(rows[0].win_rate, 0.5);
  // a missing win rate is computed from the counters, an unknown amount is 0
  const [r] = parseRows([rawRow("x", { win_rate: undefined, trades: 4, wins: 3, currencies: { USDT: { realized: "oops", unrealized: "1" } } })]);
  assert.equal(r.win_rate, 0.75);
  assert.equal(r.currencies.USDT.realized, 0);
  assert.equal(r.currencies.USDT.total, 1);
});

test("parseTable needs a generation and rows; an unknown shape is null", () => {
  assert.equal(parseTable(null), null);
  assert.equal(parseTable({ strategies: [] }), null);
  assert.equal(parseTable({ generation: 1 }), null);
  const t = parseTable({ generation: 3, paper: true, scope: "session", since: 5, currency: "USDT", strategies: [rawRow("a")], series: ["a", 7], truncated: false, server_time: 9 });
  assert.ok(t);
  assert.equal(t.generation, 3);
  assert.deepEqual(t.series, ["a"]);
  assert.equal(t.serverTime, 9);
  assert.equal(parseTable({ generation: 1, strategies: [] })?.scope, "since_monitor_start");
});

test("sumTotals adds money per currency and recomputes the win rate", () => {
  const rows = parseRows([
    rawRow("a", { currencies: money("10", "5", "1"), trades: 1, wins: 1, losses: 0, fills: 2 }),
    rawRow("b", { currencies: { USDT: { realized: "-4", unrealized: "0", total: "-4", fees: "2" }, USDC: { realized: "1", unrealized: "1", total: "2", fees: "0" } }, trades: 3, wins: 1, losses: 2, fills: 6 }),
  ]);
  const t = sumTotals(rows);
  assert.equal(t.currencies.USDT.realized, 6);
  assert.equal(t.currencies.USDT.unrealized, 5);
  assert.equal(t.currencies.USDT.total, 11);
  assert.equal(t.currencies.USDT.fees, 3);
  assert.equal(t.currencies.USDC.total, 2);
  assert.equal(t.trades, 4);
  assert.equal(t.win_rate, 0.5);
  assert.equal(t.fills, 8);
  assert.equal(sumTotals([]).win_rate, null);
});

test("instances roll up to their deployment (labels first, then the row's own id, then the id)", () => {
  assert.equal(deploymentKey("GraphStrategy-a1", LABELS), "dep1");
  assert.equal(deploymentKey("GraphStrategy-zz", LABELS, { deployment_id: "depX" }), "depX");
  assert.equal(deploymentKey("GraphStrategy-zz", LABELS), "GraphStrategy-zz");
  // the single engine's label names any GraphStrategy-NNN
  const single: LabelMap = { "GraphStrategy-001": { name: "EMA", version: 3, deployment_id: "depS" } };
  assert.equal(deploymentKey("GraphStrategy-000", single), "depS");
});

test("groupRows: one group per deployment with the sum of its instances, named like the labels", () => {
  const rows = parseRows([
    rawRow("GraphStrategy-a1", { currencies: money("10", "0"), trades: 1, wins: 1, losses: 0 }),
    rawRow("GraphStrategy-a2", { currencies: money("-4", "2"), trades: 1, wins: 0, losses: 1 }),
    rawRow("GraphStrategy-b1", { currencies: money("7", "0"), trades: 1, wins: 1, losses: 0 }),
    rawRow("GraphStrategy-orphan", { name: "Gone", version: 1 }),
  ]);
  const groups = groupRows(rows, LABELS);
  assert.deepEqual(groups.map((g) => g.key), ["dep1", "dep2", "GraphStrategy-orphan"]);
  assert.equal(groups[0].label, "SOL Momentum v7");
  assert.equal(groups[0].rows.length, 2);
  assert.equal(groups[0].currencies.USDT.realized, 6);
  assert.equal(groups[0].currencies.USDT.unrealized, 2);
  assert.equal(groups[0].win_rate, 0.5);
  assert.equal(groups[1].label, "BTC Trend v2 · BTCUSDT · fast=5"); // the 3.2 deployment name
  assert.equal(groups[2].label, "Gone v1"); // no label: the row's own name
});

test("a filter restricts the rows before they are grouped and summed (combined follows it)", () => {
  const rows = parseRows([rawRow("GraphStrategy-a1", { currencies: money("10", "0") }), rawRow("GraphStrategy-a2", { currencies: money("-4", "0") })]);
  const only = groupRows(rows.slice(0, 1), LABELS);
  assert.equal(only.length, 1);
  assert.equal(sumTotals(only).currencies.USDT.realized, 10);
});

test("a strategy id reused by another deployment is two rows, each under the name of the deployment that earned it", () => {
  const rows = parseRows([
    rawRow("GraphStrategy-001", { key: "GraphStrategy-001@dep-A", deployment_id: "dep-A", name: "BTC Breakout", version: 1, currencies: money("50", "0") }),
    rawRow("GraphStrategy-001", { key: "GraphStrategy-001@dep-B", deployment_id: "dep-B", name: "SOL Momentum", version: 2, currencies: money("-10", "0") }),
  ]);
  assert.deepEqual(rows.map((r) => r.key), ["GraphStrategy-001@dep-A", "GraphStrategy-001@dep-B"]);
  // the label of the id names only the CURRENT deployment
  const labels: LabelMap = { "GraphStrategy-001": { name: "SOL Momentum", version: 2, deployment_id: "dep-B" } };
  const groups = groupRows(rows, labels);
  assert.deepEqual(groups.map((g) => [g.key, g.label]), [["dep-A", "BTC Breakout v1"], ["dep-B", "SOL Momentum v2"]]);
  assert.equal(groups[0].currencies.USDT.realized, 50);
  assert.equal(groups[1].currencies.USDT.realized, -10);
  // curves are looked up by the segment key
  const series = { "GraphStrategy-001@dep-A": [[1, 0], [2, 50]] as [number, number][], "GraphStrategy-001@dep-B": [[1, 0], [2, -10]] as [number, number][] };
  assert.deepEqual(groupCurves(groups, series).map((c) => [c.key, c.points[1][1]]), [["dep-A", 50], ["dep-B", -10]]);
  assert.deepEqual(curveIds(groups, Object.keys(series)), Object.keys(series));
  // an older dashboard sends no key: the strategy id is the key
  assert.equal(parseRows([rawRow("GraphStrategy-q")])[0].key, "GraphStrategy-q");
});

test("money text and tone", () => {
  const t = sumTotals(parseRows([rawRow("a", { currencies: { USDT: { realized: "12.5", unrealized: "-3", total: "9.5", fees: "0.1234" } } })]));
  assert.equal(moneyText(t, "realized"), "+12.50 USDT");
  assert.equal(moneyText(t, "unrealized"), "-3.00 USDT");
  assert.equal(moneyText(t, "fees", 4), "0.1234 USDT");
  assert.equal(moneyText(sumTotals([]), "total"), "—");
  assert.equal(moneyTone(t, "realized"), "pos");
  assert.equal(moneyTone(t, "unrealized"), "neg");
  assert.equal(moneyTone(sumTotals([]), "total"), "");
  assert.equal(fmtWinRate(0.5), "50.0%");
  assert.equal(fmtWinRate(null), "—");
});

test("parseCurve keeps valid, strictly increasing points; mergeCurve merges by time and caps", () => {
  assert.deepEqual(parseCurve([[1, 0], [2, 5], [2, 6], [1.5, 9], ["x", 1], [3, "y"], [4, -1]]), [[1, 0], [2, 5], [4, -1]]);
  assert.deepEqual(parseCurve("nope"), []);
  assert.deepEqual(mergeCurve([[1, 0], [2, 1]], [[2, 9], [3, 4]]), [[1, 0], [2, 9], [3, 4]]);
  const long = Array.from({ length: 50 }, (_, i): [number, number] => [i, i]);
  assert.equal(mergeCurve(long, [[100, 1]], 10).length, 10);
  assert.equal(mergeCurve(long, [[100, 1]], 10)[9][0], 100);
});

test("sumCurves adds curves on the union of their times, carrying the last value forward", () => {
  assert.deepEqual(sumCurves([]), []);
  const a: [number, number][] = [[1, 0], [3, 10]];
  assert.deepEqual(sumCurves([a]), a);
  assert.deepEqual(sumCurves([a, [[2, 0], [4, -4]]]), [[1, 0], [2, 0], [3, 10], [4, 6]]);
});

test("groupCurves: one curve per deployment, instances summed; groups without points are left out", () => {
  const rows = parseRows([rawRow("GraphStrategy-a1"), rawRow("GraphStrategy-a2"), rawRow("GraphStrategy-b1")]);
  const groups = groupRows(rows, LABELS);
  const series = { "GraphStrategy-a1": [[1, 0], [3, 10]] as [number, number][], "GraphStrategy-a2": [[1, 0], [3, 5]] as [number, number][] };
  const curves = groupCurves(groups, series);
  assert.deepEqual(curves.map((c) => c.key), ["dep1"]);
  assert.deepEqual(curves[0].points, [[1, 0], [3, 15]]);
  assert.equal(curves[0].label, "SOL Momentum v7");
  assert.deepEqual(curveIds(groups, ["GraphStrategy-a2", "GraphStrategy-b1"]), ["GraphStrategy-a2", "GraphStrategy-b1"]);
  assert.equal(curveIds(groups, ["GraphStrategy-a1", "GraphStrategy-a2", "GraphStrategy-b1"], 2).length, 2);
});

test("the series response and the stored session summaries parse defensively", () => {
  const r = parseSeriesResponse({ generation: 2, currency: "USDT", series: { a: [[1, 0], [2, 1]], b: "bad" }, unknown: ["z", 3] });
  assert.equal(r.generation, 2);
  assert.deepEqual(r.series.a, [[1, 0], [2, 1]]);
  assert.deepEqual(r.series.b, []);
  assert.deepEqual(r.unknown, ["z"]);
  assert.equal(parseSeriesResponse(null).currency, null);
  assert.equal(parseSessionPnl(null), null);
  assert.equal(parseSessionPnl({ strategies: [] }), null);
  const s = parseSessionPnl({ strategies: [rawRow("a")], combined: rawRow("c", { fills: 9 }), unrealized_is: "settled_at_restart" });
  assert.equal(s?.strategies.length, 1);
  assert.equal(s?.combined.fills, 9);
  assert.equal(parseSessionPnlSeries({ currency: "USDT", series: { a: [[1, 0], [2, 3]], b: [[1, 0]] } })?.series.b, undefined); // one point is no curve
  assert.deepEqual(Object.keys(parseSessionPnlSeries({ currency: "USDT", series: { a: [[1, 0], [2, 3]] } })?.series ?? {}), ["a"]);
  assert.equal(parseSessionPnlSeries({ series: {} }), null);
  assert.equal(parseSessionPnlSeries("x"), null);
});

test("a PnlRow keeps its dashboard-side deployment id", () => {
  const rows: PnlRow[] = parseRows([rawRow("GraphStrategy-q", { deployment_id: "depQ" })]);
  assert.equal(groupRows(rows, {})[0].key, "depQ");
});
