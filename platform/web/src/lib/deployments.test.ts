import assert from "node:assert/strict";
import { test } from "node:test";
import {
  againSeed,
  changedInputsText,
  defaultLabel,
  deploymentLabel,
  deploymentPnl,
  deploymentStrategyIds,
  groupByStrategy,
  inputsLine,
  pnlText,
  sameStrategyDeployed,
  shortCoin,
} from "./deployments.ts";
import { labelText, labelTitle, labelsFromDeployments, withDeploymentLabels, type LabelMap } from "./strategy-labels.ts";
import type { Deployment, DeploymentsResponse, InputSpec } from "./types.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SPECS: InputSpec[] = [
  { name: "fast", default: 8, min: 2, max: 50, integer: true },
  { name: "slow", default: 21, min: 3, max: 200, integer: true },
];

function dep(over: Partial<Deployment>): Deployment {
  return {
    id: "d1",
    strategy_id: "s1",
    strategy_version: 3,
    strategy_name: "EMA",
    code_sha256: "x",
    environment: "demo",
    instrument_id: BTC,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: true,
    flatten_only: false,
    places_orders: true,
    state: "active",
    created_at: 1000,
    stopped_at: null,
    stop_reason: null,
    ...over,
  };
}

test("shortCoin drops the product and venue", () => {
  assert.equal(shortCoin(BTC), "BTCUSDT");
  assert.equal(shortCoin("BTCUSDT"), "BTCUSDT");
});

test("defaultLabel mirrors the API: strategy, version, coins, changed inputs", () => {
  assert.equal(defaultLabel("EMA", 3, [BTC], { fast: 5 }, SPECS), "EMA v3 · BTCUSDT · fast=5");
  assert.equal(defaultLabel("EMA", "3", [BTC, ETH], { fast: 8, slow: 30.5 }, SPECS), "EMA v3 · BTCUSDT, ETHUSDT · slow=30.5");
  assert.equal(defaultLabel("EMA", 3, [BTC], { fast: 8, slow: 21 }, SPECS), "EMA v3 · BTCUSDT · default inputs");
  assert.equal(defaultLabel("EMA", 3, [BTC], null, []), "EMA v3 · BTCUSDT");
  assert.equal(defaultLabel("EMA", 3, [], null, undefined), "EMA v3");
  const many = ["A", "B", "C", "D", "E"].map((c) => `${c}USDT-LINEAR.BYBIT`);
  assert.equal(defaultLabel("S", 1, many, null, undefined), "S v1 · AUSDT, BUSDT, CUSDT +2");
  assert.equal(defaultLabel("N".repeat(300), 1, [BTC], null, undefined).length, 120);
});

test("changedInputsText lists at most four differing inputs, sorted, then a count", () => {
  assert.equal(changedInputsText({ fast: 8, slow: 21 }, SPECS), "");
  assert.equal(changedInputsText({ slow: 22, fast: 9 }, SPECS), "fast=9 slow=22");
  assert.equal(changedInputsText({ p1: 1, p2: 2, p3: 3, p4: 4, p5: 5 }, undefined), "p1=1 p2=2 p3=3 p4=4 +1");
  assert.equal(changedInputsText(null, SPECS), "");
});

test("deploymentLabel falls back to the strategy and version; inputsLine reads the values", () => {
  assert.equal(deploymentLabel(dep({ label: "my scalp" })), "my scalp");
  assert.equal(deploymentLabel(dep({})), "EMA v3");
  assert.equal(deploymentLabel(dep({ label: "  " })), "EMA v3");
  assert.equal(inputsLine({ fast: 5, slow: 30.5 }), "fast = 5 · slow = 30.5");
  assert.equal(inputsLine(undefined), "");
});

test("groupByStrategy keeps first-appearance order, and the order inside a group", () => {
  const list = [dep({ id: "a", strategy_id: "s1" }), dep({ id: "b", strategy_id: "s2", strategy_name: "RSI" }), dep({ id: "c", strategy_id: "s1" })];
  const groups = groupByStrategy(list);
  assert.deepEqual(groups.map((g) => [g.strategy_id, g.deployments.map((d) => d.id)]), [["s1", ["a", "c"]], ["s2", ["b"]]]);
  assert.deepEqual(groupByStrategy([]), []);
});

test("per-deployment unrealized P&L only counts positions of its own strategy ids", () => {
  const a = dep({ id: "a", nautilus_strategy_id: "GraphStrategy-AAAAA", instances: [{ instrument_id: BTC, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA" }] });
  const b = dep({ id: "b", instrument_id: ETH, nautilus_strategy_id: "GraphStrategy-BBBBB" });
  const positions = [
    { strategy_id: "GraphStrategy-AAAAA", unrealized_pnl: { amount: "1.5", currency: "USDT" } },
    { strategy_id: "GraphStrategy-AAAAA", unrealized_pnl: { amount: "-0.25", currency: "USDT" } },
    { strategy_id: "GraphStrategy-BBBBB", unrealized_pnl: { amount: "-4", currency: "USDT" } },
    { strategy_id: "GraphStrategy-CCCCC", unrealized_pnl: { amount: "99", currency: "USDT" } },
    { unrealized_pnl: { amount: "7", currency: "USDT" } },
  ];
  assert.deepEqual(deploymentStrategyIds(a), ["GraphStrategy-AAAAA"]);
  assert.equal(pnlText(deploymentPnl(a, positions)), "+1.25 USDT");
  assert.equal(pnlText(deploymentPnl(b, positions)), "-4 USDT");
  assert.equal(pnlText(deploymentPnl(dep({ id: "c", nautilus_strategy_id: "GraphStrategy-ZZZZZ" }), positions)), "flat");
  assert.equal(pnlText(deploymentPnl(a, [{ strategy_id: "GraphStrategy-AAAAA", unrealized_pnl: null }])), "—");
  assert.equal(pnlText(deploymentPnl(a, null)), "flat");
});

test("againSeed copies strategy, version, inputs and limits but never the coin", () => {
  const seed = againSeed(dep({ id: "a", label: "EMA v3 · BTCUSDT · fast=5", inputs: { fast: 5, slow: 21 }, sizing_leverage: 2 }), 42);
  assert.equal(seed.strategy_id, "s1");
  assert.equal(seed.version, 3);
  assert.deepEqual(seed.inputs, { fast: 5, slow: 21 });
  assert.equal(seed.sizing_leverage, 2);
  assert.equal(seed.from_label, "EMA v3 · BTCUSDT · fast=5");
  assert.equal(seed.nonce, 42);
  assert.equal("instrument_id" in seed, false);
  // a copy: editing the seed's inputs never touches the deployment
  const d = dep({ inputs: { fast: 5 } });
  againSeed(d, 1).inputs.fast = 9;
  assert.equal(d.inputs?.fast, 5);
});

test("sameStrategyDeployed counts the active deployments of one strategy version", () => {
  const active = [dep({ id: "a" }), dep({ id: "b" }), dep({ id: "c", strategy_version: 4 }), dep({ id: "d", strategy_id: "s2" })];
  assert.equal(sameStrategyDeployed(active, "s1", 3), 2);
  assert.equal(sameStrategyDeployed(active, "s1", "4"), 1);
  assert.equal(sameStrategyDeployed(active, "s9", 1), 0);
});

test("the Monitor label: the deployment's own name and inputs tell two deployments of one strategy apart", () => {
  const a = dep({ id: "a", label: "EMA v3 · BTCUSDT · fast=5", inputs: { fast: 5 }, nautilus_strategy_id: "GraphStrategy-AAAAA" });
  const b = dep({ id: "b", instrument_id: ETH, label: "EMA v3 · ETHUSDT · fast=12", inputs: { fast: 12 }, nautilus_strategy_id: "GraphStrategy-BBBBB" });
  const res = { engine: "multi", active: [a, b], history: [] } as unknown as DeploymentsResponse;
  const fromPlatform = labelsFromDeployments(res);
  assert.equal(labelText(fromPlatform["GraphStrategy-AAAAA"]), "EMA v3 · BTCUSDT · fast=5");
  assert.equal(labelText(fromPlatform["GraphStrategy-BBBBB"]), "EMA v3 · ETHUSDT · fast=12");
  // the dashboard's label knows name and version only; the platform's deployment adds its name and inputs
  const dash: LabelMap = {
    "GraphStrategy-AAAAA": { name: "EMA", version: 3, deployment_id: "a", source: "node" },
    "GraphStrategy-BBBBB": { name: "EMA", version: 3, deployment_id: "b", source: "node" },
    "GraphStrategy-OLD": { name: "EMA", version: 3, deployment_id: "gone", source: "node" },
  };
  assert.equal(labelText(dash["GraphStrategy-AAAAA"]), "EMA v3");
  const merged = withDeploymentLabels(dash, res);
  assert.equal(labelText(merged["GraphStrategy-AAAAA"]), "EMA v3 · BTCUSDT · fast=5");
  assert.equal(labelText(merged["GraphStrategy-BBBBB"]), "EMA v3 · ETHUSDT · fast=12");
  assert.equal(labelText(merged["GraphStrategy-OLD"]), "EMA v3"); // not an active deployment: unchanged
  assert.match(labelTitle("GraphStrategy-BBBBB", merged["GraphStrategy-BBBBB"]), /inputs fast=12/);
  // an older API without labels changes nothing
  assert.deepEqual(withDeploymentLabels(dash, { engine: "multi", active: [dep({ id: "a" })], history: [] } as unknown as DeploymentsResponse)["GraphStrategy-AAAAA"], { ...dash["GraphStrategy-AAAAA"] });
  assert.equal(withDeploymentLabels(dash, null), dash);
});
