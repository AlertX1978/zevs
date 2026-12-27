// Unit tests of the strategy tabs of the Monitor (Patch D75): titles, the address, the filter that makes a tab show one deployment.

import assert from "node:assert/strict";
import { test } from "node:test";
import { matches } from "./monitor-filter.ts";
import { ALL_TAB, coinAtSlot, coinsText, parseTabQuery, strategyTabFilter, strategyTabs, tabToQuery } from "./strategy-tabs.ts";
import type { Deployment } from "./types.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const dep = (id: string, name: string, version: number, coin = BTC, over: Partial<Deployment> = {}): Deployment => ({ id, strategy_id: `s-${id}`, strategy_name: name, strategy_version: version, instrument_id: coin, state: "active", nautilus_strategy_id: `N-${id}`, ...over }) as Deployment;

test("a tab is named '<strategy name> v<version>'", () => {
  const tabs = strategyTabs([dep("d1", "BTC Trend", 7), dep("d2", "SOL Momentum", 2, SOL)]);
  assert.deepEqual(tabs.map((t) => [t.id, t.title]), [["d1", "BTC Trend v7"], ["d2", "SOL Momentum v2"]]);
});

test("the tabs keep the order of the Deployments panel, stopped deployments included", () => {
  const list = [dep("b", "B", 1), dep("a", "A", 1, ETH, { state: "stopped" }), dep("c", "C", 1)];
  assert.deepEqual(strategyTabs(list).map((t) => t.id), ["b", "a", "c"]);
});

test("two tabs with the same title get the coin added; the others are left alone", () => {
  const tabs = strategyTabs([dep("d1", "EMA", 3, BTC), dep("d2", "EMA", 3, ETH), dep("d3", "Other", 1)]);
  assert.deepEqual(tabs.map((t) => t.title), ["EMA v3 · BTCUSDT", "EMA v3 · ETHUSDT", "Other v1"]);
});

test("a multi-coin deployment names its coins, at most three and a count", () => {
  const four = [BTC, ETH, SOL, "XRPUSDT-LINEAR.BYBIT"];
  assert.equal(coinsText({ instrument_id: BTC, instruments: [BTC, ETH] }), "BTCUSDT, ETHUSDT");
  assert.equal(coinsText({ instrument_id: BTC, instruments: four }), "BTCUSDT, ETHUSDT, SOLUSDT +1");
  assert.equal(coinsText({ instrument_id: BTC }), "BTCUSDT");
});

test("still the same after the coin: the deployment's own name; as a last resort a piece of its id", () => {
  const same = strategyTabs([dep("aaaaaa1", "EMA", 3, BTC, { label: "EMA v3 · BTCUSDT · fast=5" }), dep("bbbbbb2", "EMA", 3, BTC, { label: "EMA v3 · BTCUSDT · fast=9" })]);
  assert.deepEqual(same.map((t) => t.title), ["EMA v3 · BTCUSDT · fast=5", "EMA v3 · BTCUSDT · fast=9"]);
  const twins = strategyTabs([dep("aaaaaa1", "EMA", 3, BTC), dep("bbbbbb2", "EMA", 3, BTC)]);
  assert.equal(new Set(twins.map((t) => t.title)).size, 2, "never two equal titles");
  assert.ok(twins[0].title.startsWith("EMA v3"));
});

test("three tabs: only the clashing ones change, and every title is different", () => {
  const tabs = strategyTabs([dep("1", "EMA", 3, BTC), dep("2", "EMA", 3, ETH), dep("3", "EMA", 4, BTC), dep("4", "RSI", 1, BTC)]);
  assert.deepEqual(tabs.map((t) => t.title), ["EMA v3 · BTCUSDT", "EMA v3 · ETHUSDT", "EMA v4", "RSI v1"]);
});

test("no deployments, a repeated id, and a row without an id", () => {
  assert.deepEqual(strategyTabs([]), []);
  assert.equal(strategyTabs([dep("x", "A", 1), dep("x", "A", 1)]).length, 1);
  assert.equal(strategyTabs([dep("", "A", 1)]).length, 0);
});

test("the address: ?tab=<deployment id>; All has none; other parameters are kept as they are", () => {
  assert.equal(parseTabQuery("?tab=dep-1"), "dep-1");
  assert.equal(parseTabQuery(`?tab=${ALL_TAB}`), null);
  assert.equal(parseTabQuery(""), null);
  assert.equal(parseTabQuery("?tab="), null);
  assert.equal(parseTabQuery(`?tab=${"x".repeat(200)}`), null);
  assert.equal(tabToQuery("dep-1", ""), "?tab=dep-1");
  assert.equal(tabToQuery("dep-1", "?strategy=a,b&coin=X"), "?strategy=a,b&coin=X&tab=dep-1", "commas stay literal");
  assert.equal(tabToQuery("dep-2", "?tab=dep-1&coin=X"), "?coin=X&tab=dep-2");
  assert.equal(tabToQuery(null, "?tab=dep-1&coin=X"), "?coin=X");
  assert.equal(tabToQuery(null, "?tab=dep-1"), "");
  assert.equal(tabToQuery(null, ""), "");
  assert.equal(tabToQuery("a b/c", ""), "?tab=a%20b%2Fc");
  assert.equal(parseTabQuery(tabToQuery("a b/c", "")), "a b/c");
  assert.equal(tabToQuery(null, "?tabs=1&mytab=2"), "?tabs=1&mytab=2", "only the parameter called tab is touched");
});

test("a tab filter selects the deployment and every strategy id it runs, never another deployment", () => {
  const multi = dep("d1", "SOL Momentum", 7, SOL, { instruments: [SOL, ETH], nautilus_strategy_id: "A1", instances: [{ instrument_id: SOL, nautilus_strategy_id: "A1" }, { instrument_id: ETH, nautilus_strategy_id: "A2" }] as Deployment["instances"] });
  const labels = { A1: { name: "S", version: 7, deployment_id: "d1" }, A2: { name: "S", version: 7, deployment_id: "d1" }, B1: { name: "T", version: 1, deployment_id: "d2" } };
  assert.deepEqual(strategyTabFilter(multi).strategies, ["d1", "A1", "A2"], "without labels the ids themselves are what is known");
  const f = strategyTabFilter(multi, [], labels);
  assert.deepEqual(f.strategies, ["d1"], "labelled ids are found through their deployment");
  assert.deepEqual(f.coins, []);
  assert.ok(matches(f, { strategy_id: "A1", instrument_id: SOL }, labels));
  assert.ok(matches(f, { strategy_id: "A2", instrument_id: ETH }, labels));
  assert.ok(!matches(f, { strategy_id: "B1", instrument_id: SOL }, labels), "another deployment's row is not in this tab, even on the same coin");
  assert.ok(!matches(f, { strategy_id: null, instrument_id: SOL }, labels));
  assert.ok(matches(f, { strategy_id: "B1", instrument_id: SOL }, labels, "d1"), "a P&L row names its deployment");
  assert.ok(!matches(f, { strategy_id: "A1", instrument_id: SOL }, labels, "d9"), "a P&L row of a deployment that reused the id is not this tab's");
});

test("a coin choice narrows the tab to the coins of its deployment (a coin it does not have is ignored)", () => {
  const multi = dep("d1", "S", 1, SOL, { instruments: [SOL, ETH] });
  assert.deepEqual(strategyTabFilter(multi, [ETH, BTC]).coins, [ETH]);
  const f = strategyTabFilter(multi, [ETH]);
  assert.ok(matches(f, { strategy_id: "N-d1", instrument_id: ETH }, {}));
  assert.ok(!matches(f, { strategy_id: "N-d1", instrument_id: SOL }, {}));
});

test("a chart slot is the position of a coin in the deployment (0 = the first); beyond the coins there is none", () => {
  const multi = dep("d1", "S", 1, SOL, { instruments: [SOL, ETH] });
  assert.equal(coinAtSlot(multi, 0), SOL);
  assert.equal(coinAtSlot(multi, 1), ETH);
  assert.equal(coinAtSlot(multi, 2), undefined);
  assert.equal(coinAtSlot(dep("d2", "S", 1, BTC), 0), BTC);
  assert.equal(coinAtSlot(dep("d2", "S", 1, BTC), 1), undefined);
});

test("a deployment without a strategy name is named by its label, else 'Deployment <first 6 of the id>'; a missing version leaves it out", () => {
  const odd = (id: string, over: Record<string, unknown>) => ({ id, strategy_id: `s-${id}`, instrument_id: BTC, state: "active", ...over }) as unknown as Deployment;
  const tabs = strategyTabs([odd("abcdef123", { label: "My own name " }), odd("ghijkl456", {}), odd("mn1", { strategy_name: "Solo" })]);
  assert.deepEqual(tabs.map((t) => t.title), ["My own name", "Deployment ghijkl", "Solo"]);
  for (const t of tabs) assert.ok(!/undefined|NaN/.test(t.title), t.title);
});
