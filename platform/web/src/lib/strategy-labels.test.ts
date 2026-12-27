import assert from "node:assert/strict";
import { test } from "node:test";
import { historyLabels, labelText, resolveLabel, labelTitle, labelsFromDeployments, mergeLabels, parseLabels, sessionLabels } from "./strategy-labels.ts";
import type { Deployment, DeploymentsResponse } from "./types.ts";

function dep(over: Partial<Deployment>): Deployment {
  return {
    id: "d1",
    strategy_id: "s1",
    strategy_version: 7,
    strategy_name: "SOL Momentum",
    code_sha256: "x",
    environment: "demo",
    instrument_id: "SOLUSDT-LINEAR.BYBIT",
    risk: {},
    dry_run: false,
    flatten_only: false,
    places_orders: true,
    state: "active",
    created_at: 1000,
    stopped_at: null,
    stop_reason: null,
    ...over,
  };
}

function res(over: Partial<DeploymentsResponse>): DeploymentsResponse {
  return { engine: "multi", current: null, active: [], node: { available: true }, history: [], mainnet_confirm_phrase_required: true, ...over };
}

test("the dashboard's labels are parsed and odd shapes dropped", () => {
  const labels = parseLabels({ "GraphStrategy-001": { name: "SOL Momentum", version: 7, deployment_id: "d1" }, bad: { name: "" }, worse: 3, "GraphStrategy-002": { name: "No version" } });
  assert.deepEqual(Object.keys(labels), ["GraphStrategy-001", "GraphStrategy-002"]);
  assert.equal(labels["GraphStrategy-001"].source, "node");
  assert.equal(labels["GraphStrategy-002"].version, null);
  assert.deepEqual(parseLabels(undefined), {});
  assert.deepEqual(parseLabels([1]), {});
  assert.equal(parseLabels({ a: { name: "J", version: 1 } }, "journal").a.source, "journal");
});

test("label text is the name and version; the hover text keeps the raw id", () => {
  assert.equal(labelText({ name: "SOL Momentum", version: 7 }), "SOL Momentum v7");
  assert.equal(labelText({ name: "SOL Momentum", version: null }), "SOL Momentum");
  assert.equal(labelTitle("GraphStrategy-001", undefined), "GraphStrategy-001");
  assert.match(labelTitle("GraphStrategy-001", { name: "A", version: 1, deployment_id: "d1", source: "node" }), /^GraphStrategy-001 · deployment d1$/);
  assert.match(labelTitle("GraphStrategy-001", { name: "A", version: 1, source: "history" }), /approximate/);
});

test("the first map that knows an id wins", () => {
  const merged = mergeLabels({ a: { name: "A", version: 1 } }, null, { a: { name: "Other", version: 2 }, b: { name: "B", version: 3 } });
  assert.equal(merged.a.name, "A");
  assert.equal(merged.b.name, "B");
});

test("active multi deployments are labelled through their instances' strategy ids", () => {
  const labels = labelsFromDeployments(
    res({
      active: [
        dep({ id: "d2", strategy_name: "BTC Breakout", strategy_version: 3, nautilus_strategy_id: "GraphStrategy-aaaaa", instances: [{ instrument_id: "BTCUSDT-LINEAR.BYBIT", slot: "aaaaa", nautilus_strategy_id: "GraphStrategy-aaaaa" }, { instrument_id: "ETHUSDT-LINEAR.BYBIT", slot: "bbbbb", nautilus_strategy_id: "GraphStrategy-bbbbb" }] }),
      ],
    }),
  );
  assert.equal(labelText(labels["GraphStrategy-aaaaa"]), "BTC Breakout v3");
  assert.equal(labelText(labels["GraphStrategy-bbbbb"]), "BTC Breakout v3");
  assert.equal(labels["GraphStrategy-bbbbb"].deployment_id, "d2");
});

test("the single engine runs its deployment under the positional strategy id", () => {
  const labels = labelsFromDeployments(res({ engine: "single", active: undefined, current: dep({ strategy_name: "SOL Momentum", strategy_version: 7 }) }));
  assert.equal(labelText(labels["GraphStrategy-001"]), "SOL Momentum v7");
  assert.deepEqual(labelsFromDeployments(null), {});
});

test("an older session gets the deployment that ran under its strategy id during its time range", () => {
  const history = [
    dep({ id: "new", strategy_name: "SOL Momentum", strategy_version: 8, nautilus_strategy_id: "GraphStrategy-sol01", created_at: 5000, stopped_at: null }),
    dep({ id: "mid", strategy_name: "SOL Momentum", strategy_version: 7, nautilus_strategy_id: "GraphStrategy-sol01", created_at: 2000, stopped_at: 4000, state: "stopped" }),
    dep({ id: "old", strategy_name: "SOL Momentum", strategy_version: 6, nautilus_strategy_id: "GraphStrategy-sol01", created_at: 500, stopped_at: 1500, state: "stopped" }),
    dep({ id: "other", strategy_name: "ETH Fade", strategy_version: 1, nautilus_strategy_id: "GraphStrategy-eth01", created_at: 2000, stopped_at: null }),
  ];
  const r = res({ history });
  const found = historyLabels(["GraphStrategy-sol01", "GraphStrategy-unknown"], { started_at: 2500, ended_at: 3500 }, r);
  assert.equal(labelText(found["GraphStrategy-sol01"]), "SOL Momentum v7"); // running during the session; v8 started later
  assert.equal(found["GraphStrategy-sol01"].source, "history");
  assert.equal("GraphStrategy-unknown" in found, false); // nothing matches: the raw id stays
  assert.equal(labelText(historyLabels(["GraphStrategy-sol01"], { started_at: 600, ended_at: 900 }, r)["GraphStrategy-sol01"]), "SOL Momentum v6");
  assert.deepEqual(historyLabels([], { started_at: 0, ended_at: 1 }, r), {});
  assert.deepEqual(historyLabels(["GraphStrategy-sol01"], { started_at: 0, ended_at: 1 }, null), {});
});

test("single engine sessions are matched by time only, and the newest candidate wins", () => {
  const r = res({ engine: "single", active: undefined, current: null, history: [dep({ id: "b", strategy_name: "B", strategy_version: 2, created_at: 3000 }), dep({ id: "a", strategy_name: "A", strategy_version: 1, created_at: 1000, stopped_at: 2900, state: "stopped" })] });
  assert.equal(labelText(historyLabels(["GraphStrategy-001"], { started_at: 1100, ended_at: 2000 }, r)["GraphStrategy-001"]), "A v1");
  assert.equal(labelText(historyLabels(["GraphStrategy-001"], { started_at: 3100, ended_at: null }, r)["GraphStrategy-001"]), "B v2");
});

test("the recorded labels of a session beat the history", () => {
  const r = res({ history: [dep({ strategy_name: "Renamed", strategy_version: 9, nautilus_strategy_id: "GraphStrategy-sol01", created_at: 100 })] });
  const own = { "GraphStrategy-sol01": { name: "SOL Momentum", version: 7, source: "journal" as const } };
  const labels = sessionLabels({ strategies: ["GraphStrategy-sol01", "GraphStrategy-eth01"], started_at: 200, ended_at: 300, strategy_labels: own }, r);
  assert.equal(labelText(labels["GraphStrategy-sol01"]), "SOL Momentum v7");
  assert.equal("GraphStrategy-eth01" in labels, false);
  const old = sessionLabels({ strategies: ["GraphStrategy-sol01"], started_at: 200, ended_at: 300 }, r);
  assert.equal(labelText(old["GraphStrategy-sol01"]), "Renamed v9");
});

test("the single engine's label also names GraphStrategy-000 and any other three-digit id", () => {
  const labels = { "GraphStrategy-001": { name: "SOL Momentum", version: 7 }, "GraphStrategy-abcde": { name: "Slot", version: 1 } };
  assert.equal(resolveLabel("GraphStrategy-000", labels)?.name, "SOL Momentum");
  assert.equal(resolveLabel("GraphStrategy-001", labels)?.name, "SOL Momentum");
  assert.equal(resolveLabel("GraphStrategy-abcde", labels)?.name, "Slot");
  assert.equal(resolveLabel("Other-001", labels), undefined);
  assert.equal(resolveLabel("GraphStrategy-000", {}), undefined);
});
