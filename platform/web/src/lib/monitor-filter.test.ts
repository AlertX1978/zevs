import assert from "node:assert/strict";
import { test } from "node:test";
import type { LabelMap } from "./strategy-labels.ts";
import {
  FILTER_STORAGE_KEY,
  NO_FILTER,
  PINNED_STORAGE_KEY,
  chartVisible,
  cleanFilter,
  coinOptions,
  filterToQuery,
  isFiltering,
  loadPinned,
  loadStoredFilter,
  matches,
  matchesCoin,
  matchesDeployment,
  matchesStrategy,
  parseFilterQuery,
  saveFilter,
  savePinned,
  strategyKey,
  strategyOptions,
  summaryText,
  toggle,
  type KeyValueStore,
} from "./monitor-filter.ts";

const LABELS: LabelMap = {
  "GraphStrategy-a1": { name: "SOL Momentum", version: 7, deployment_id: "dep1" },
  "GraphStrategy-a2": { name: "SOL Momentum", version: 7, deployment_id: "dep1" },
  "GraphStrategy-b1": { name: "BTC Trend", version: 2, deployment_id: "dep2", deployment_label: "BTC Trend v2 · fast=5" },
};
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";

function memory(): KeyValueStore & { data: Map<string, string> } {
  const data = new Map<string, string>();
  return { data, getItem: (k) => data.get(k) ?? null, setItem: (k, v) => void data.set(k, v) };
}

test("the default filter is All and filters nothing", () => {
  assert.equal(isFiltering(NO_FILTER), false);
  assert.equal(matches(NO_FILTER, { strategy_id: null, instrument_id: null }, LABELS), true);
  assert.equal(chartVisible(NO_FILTER, [], BTC), true);
});

test("a strategy filter selects deployments: every instance of a deployment passes, other ids and rows without an id do not", () => {
  const f = { strategies: ["dep1"], coins: [] };
  assert.equal(matchesStrategy(f, "GraphStrategy-a1", LABELS), true);
  assert.equal(matchesStrategy(f, "GraphStrategy-a2", LABELS), true);
  assert.equal(matchesStrategy(f, "GraphStrategy-b1", LABELS), false);
  assert.equal(matchesStrategy(f, null, LABELS), false);
  assert.equal(strategyKey("GraphStrategy-b1", LABELS), "dep2");
  // an id without a label is its own deployment key
  assert.equal(matchesStrategy({ strategies: ["GraphStrategy-zz"], coins: [] }, "GraphStrategy-zz", LABELS), true);
  // the row's own deployment id counts when the labels do not know the id
  assert.equal(matchesStrategy(f, "GraphStrategy-new", LABELS, "dep1"), true);
  // the single engine's label names any GraphStrategy-NNN
  assert.equal(matchesStrategy({ strategies: ["depS"], coins: [] }, "GraphStrategy-000", { "GraphStrategy-001": { name: "EMA", version: 3, deployment_id: "depS" } }), true);
});

test("a P&L row is matched by the deployment it was recorded under, not by the id's current label", () => {
  const f = { strategies: ["dep-A"], coins: [] };
  const labels: LabelMap = { "GraphStrategy-001": { name: "SOL", version: 2, deployment_id: "dep-B" } };
  assert.equal(matchesStrategy(f, "GraphStrategy-001", labels, "dep-A"), true);
  assert.equal(matchesStrategy(f, "GraphStrategy-001", labels, "dep-B"), false);
  assert.equal(matchesStrategy(f, "GraphStrategy-001", labels), false); // a live row: the label says dep-B
  const opts = strategyOptions(["GraphStrategy-001"], labels, [], [{ value: "dep-A", label: "BTC Breakout v1", title: "" }]);
  assert.deepEqual(opts.map((o) => o.value).sort(), ["dep-A", "dep-B"]);
});

test("a coin filter selects instruments; both filters must agree for a row", () => {
  const f = { strategies: ["dep1"], coins: [BTC] };
  assert.equal(matchesCoin(f, BTC), true);
  assert.equal(matchesCoin(f, ETH), false);
  assert.equal(matchesCoin(f, null), false);
  assert.equal(matches(f, { strategy_id: "GraphStrategy-a1", instrument_id: BTC }, LABELS), true);
  assert.equal(matches(f, { strategy_id: "GraphStrategy-a1", instrument_id: ETH }, LABELS), false);
  assert.equal(matches(f, { strategy_id: "GraphStrategy-b1", instrument_id: BTC }, LABELS), false);
});

test("charts: the selected coins and the pinned ones are visible", () => {
  const f = { strategies: [], coins: [BTC] };
  assert.equal(chartVisible(f, [], BTC), true);
  assert.equal(chartVisible(f, [], ETH), false);
  assert.equal(chartVisible(f, [ETH], ETH), true);
  assert.equal(chartVisible({ strategies: ["dep1"], coins: [] }, [], ETH), true); // only the coin filter hides charts
});

test("deployments pass by id or strategy ids and by coins", () => {
  const d = { id: "dep1", nautilus_strategy_id: "GraphStrategy-a1", instrument_id: ETH, instruments: [ETH, BTC], instances: [{ nautilus_strategy_id: "GraphStrategy-a1" }, { nautilus_strategy_id: "GraphStrategy-a2" }] };
  assert.equal(matchesDeployment(NO_FILTER, d, LABELS), true);
  assert.equal(matchesDeployment({ strategies: ["dep1"], coins: [] }, d, LABELS), true);
  assert.equal(matchesDeployment({ strategies: ["dep2"], coins: [] }, d, LABELS), false);
  assert.equal(matchesDeployment({ strategies: [], coins: [BTC] }, d, LABELS), true);
  assert.equal(matchesDeployment({ strategies: [], coins: ["SOLUSDT-LINEAR.BYBIT"] }, d, LABELS), false);
  assert.equal(matchesDeployment({ strategies: ["dep1"], coins: [BTC] }, { id: "dep1", instrument_id: ETH }, LABELS), false);
});

test("the URL query carries the filter and keeps other parameters", () => {
  assert.equal(parseFilterQuery(""), null);
  assert.equal(parseFilterQuery("?x=1"), null);
  assert.deepEqual(parseFilterQuery("?strategy=dep1,dep2&coin=BTCUSDT-LINEAR.BYBIT"), { strategies: ["dep1", "dep2"], coins: [BTC] });
  assert.deepEqual(parseFilterQuery("?strategy=a&strategy=b"), { strategies: ["a", "b"], coins: [] });
  assert.deepEqual(parseFilterQuery("?strategy="), { strategies: [], coins: [] }); // named but empty = All (and wins over storage)
  assert.equal(filterToQuery(NO_FILTER), "");
  assert.equal(filterToQuery({ strategies: ["dep1", "dep:2"], coins: [BTC] }), "?strategy=dep1,dep%3A2&coin=BTCUSDT-LINEAR.BYBIT");
  assert.equal(filterToQuery({ strategies: ["dep1"], coins: [] }, "?x=1&strategy=old&coin=old"), "?x=1&strategy=dep1");
  assert.equal(filterToQuery(NO_FILTER, "?x=1&strategy=old"), "?x=1");
  // round trip
  const f = { strategies: ["dep1", "dep:2"], coins: [BTC, ETH] };
  assert.deepEqual(parseFilterQuery(filterToQuery(f)), f);
});

test("the filter and the pinned coins are stored per browser; bad data gives All", () => {
  const store = memory();
  assert.equal(loadStoredFilter(store), null);
  saveFilter(store, { strategies: ["dep1"], coins: [BTC] });
  assert.deepEqual(loadStoredFilter(store), { strategies: ["dep1"], coins: [BTC] });
  assert.deepEqual(loadStoredFilter(null), null);
  store.data.set(FILTER_STORAGE_KEY, "{not json");
  assert.equal(loadStoredFilter(store), null);
  store.data.set(FILTER_STORAGE_KEY, JSON.stringify({ strategies: ["ok", 5, "", "x".repeat(500)], coins: "nope" }));
  assert.deepEqual(loadStoredFilter(store), { strategies: ["ok"], coins: [] });
  savePinned(store, [BTC]);
  assert.deepEqual(loadPinned(store), [BTC]);
  store.data.set(PINNED_STORAGE_KEY, "[1,2]");
  assert.deepEqual(loadPinned(store), []);
  assert.deepEqual(loadPinned(null), []);
  // a storage that throws (blocked site data) does not break anything
  const broken: KeyValueStore = { getItem: () => { throw new Error("blocked"); }, setItem: () => { throw new Error("blocked"); } };
  assert.equal(loadStoredFilter(broken), null);
  saveFilter(broken, NO_FILTER);
  assert.deepEqual(loadPinned(broken), []);
  assert.deepEqual(cleanFilter(null), NO_FILTER);
  assert.equal(cleanFilter({ strategies: Array.from({ length: 80 }, (_, i) => `s${i}`) }).strategies.length, 50);
});

test("toggle adds and removes in order", () => {
  assert.deepEqual(toggle([], "a"), ["a"]);
  assert.deepEqual(toggle(["a", "b"], "a"), ["b"]);
  assert.deepEqual(toggle(["a"], "b"), ["a", "b"]);
});

test("the strategy options are the deployments, named by the D20 / 3.2 labels; a selected one that is gone is kept", () => {
  const opts = strategyOptions(["GraphStrategy-a1", "GraphStrategy-a2", "GraphStrategy-b1", "GraphStrategy-raw"], LABELS, ["depGone"]);
  assert.deepEqual(opts.map((o) => [o.value, o.label]), [
    ["dep2", "BTC Trend v2 · fast=5"],
    ["depGone", "depGone"],
    ["GraphStrategy-raw", "GraphStrategy-raw"],
    ["dep1", "SOL Momentum v7"],
  ].sort((a, b) => a[1].localeCompare(b[1]) || a[0].localeCompare(b[0])));
  const dep1 = opts.find((o) => o.value === "dep1");
  assert.match(dep1?.title ?? "", /GraphStrategy-a1, GraphStrategy-a2/);
  assert.equal(opts.find((o) => o.value === "depGone")?.missing, true);
});

test("the coin options name symbol and product; the summary says All / the name / the count", () => {
  const opts = coinOptions([ETH, BTC, ETH], ["SOLUSDT-LINEAR.BYBIT"]);
  assert.deepEqual(opts.map((o) => o.label), ["BTCUSDT LINEAR", "ETHUSDT LINEAR", "SOLUSDT"]);
  assert.equal(opts[2].missing, true);
  assert.equal(summaryText([], opts), "All");
  assert.equal(summaryText([BTC], opts), "BTCUSDT LINEAR");
  assert.equal(summaryText([BTC, ETH], opts), "2 selected");
  assert.equal(summaryText(["unknown"], opts), "unknown");
});
