import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_INSTANCES,
  capProblem,
  coinConflicts,
  conflictsFromPayload,
  deploymentCoins,
  describeConflict,
  exposureText,
  instanceCount,
  instanceState,
  overallState,
} from "./multi-instrument.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const dep = (id: string, instrument_id: string, instruments?: string[]) => ({ id, instrument_id, instruments, strategy_name: "EMA", strategy_version: 2 });

test("deploymentCoins: the list of a multi deployment, the single instrument of an old one", () => {
  assert.deepEqual(deploymentCoins({ instrument_id: BTC, instruments: [BTC, ETH] }), [BTC, ETH]);
  assert.deepEqual(deploymentCoins({ instrument_id: BTC }), [BTC]);
  assert.deepEqual(deploymentCoins({ instrument_id: BTC, instruments: [] }), [BTC]);
});

test("coinConflicts lists EVERY requested coin that an active deployment uses, with its holder", () => {
  const active = [dep("aaaaaaaa-1", ETH), dep("bbbbbbbb-2", SOL, [SOL, "XRPUSDT-LINEAR.BYBIT"])];
  const found = coinConflicts([BTC, ETH, "XRPUSDT-LINEAR.BYBIT", SOL], active);
  assert.deepEqual(
    found.map((c) => [c.instrument_id, c.holder_id]),
    [
      [ETH, "aaaaaaaa-1"],
      ["XRPUSDT-LINEAR.BYBIT", "bbbbbbbb-2"],
      [SOL, "bbbbbbbb-2"],
    ],
  );
  assert.equal(describeConflict(found[0]), `${ETH}: deployment aaaaaaaa (EMA v2)`);
  assert.deepEqual(coinConflicts([BTC], active), []);
  // an old deployment without `instruments` still holds its coin
  assert.equal(coinConflicts([ETH], [{ id: "x", instrument_id: ETH, strategy_name: "S", strategy_version: 1 }]).length, 1);
});

test("conflictsFromPayload reads the 409 body, with or without the conflicts list", () => {
  const holder = { id: "cccccccc-3", strategy_name: "RSI", strategy_version: 1 };
  const list = conflictsFromPayload({ conflicts: [{ instrument_id: ETH, holder }, { instrument_id: SOL, holder }] });
  assert.deepEqual(list.map((c) => c.instrument_id), [ETH, SOL]);
  assert.equal(list[0].holder_name, "RSI");
  const single = conflictsFromPayload({ instrument_id: BTC, holder });
  assert.deepEqual(single.map((c) => c.instrument_id), [BTC]);
  assert.deepEqual(conflictsFromPayload({}), []);
  assert.equal(describeConflict({ instrument_id: BTC, holder_id: "", holder_name: null, holder_version: null }), `${BTC}: another deployment`);
});

test("the cap counts instances across deployments", () => {
  const active = [dep("a", BTC, [BTC, ETH, SOL]), dep("b", "XRPUSDT-LINEAR.BYBIT")];
  assert.equal(instanceCount(active), 4);
  assert.equal(capProblem(active, MAX_INSTANCES - 4), null);
  assert.match(capProblem(active, MAX_INSTANCES - 3) ?? "", /4 strategy instances are already active.*at most 20/);
  assert.match(capProblem([dep("a", BTC)], 20) ?? "", /1 strategy instance is already active/);
});

test("exposureText: per-order wording, never an upper limit", () => {
  assert.equal(
    exposureText(3, { per_instance_percent: 20, total_percent: 60, total_notional: 4500, per_instance_notional: 1500 }),
    "3 coins × 20% of equity per order each; 60% of equity per order across all coins (a strategy that adds to a position can go beyond this). About 4,500 USDT notional if every coin enters once.",
  );
  assert.equal(
    exposureText(4, { per_instance_percent: 12.5, total_percent: 50 }),
    "4 coins × 12.5% of equity per order each; 50% of equity per order across all coins (a strategy that adds to a position can go beyond this).",
  );
  assert.equal(
    exposureText(5, null),
    "5 coins × the strategy's size per order each; 5× the size of one coin per order across all coins (a strategy that adds to a position can go beyond this).",
  );
  for (const e of [null, { total_percent: 60, per_instance_percent: 20 }, { max_order_notional: 500, total_max_order_notional: 1000 }]) {
    const text = exposureText(3, e);
    assert.ok(!/up to/i.test(text), text);
    assert.ok(text.includes("can go beyond this"), text);
  }
});

test("exposureText: a fixed quantity differs per coin and an unknown price makes the total unknown", () => {
  const known = exposureText(2, {
    has_fixed_qty: true,
    total_notional: 2030,
    per_instrument: [
      { instrument_id: BTC, notional: 2000, capped_by: null },
      { instrument_id: "DOGEUSDT-LINEAR.BYBIT", notional: 30, capped_by: null },
    ],
  });
  assert.ok(known.includes("same number of coins on every instrument"), known);
  assert.ok(known.includes("BTCUSDT 2,000 USDT, DOGEUSDT 30 USDT"), known);
  assert.ok(known.includes("About 2,030 USDT notional if every coin enters once."), known);
  const unknown = exposureText(2, {
    has_fixed_qty: true,
    total_notional: null,
    per_instrument: [
      { instrument_id: BTC, notional: 2000, capped_by: null },
      { instrument_id: "DOGEUSDT-LINEAR.BYBIT", notional: null, capped_by: null },
    ],
  });
  assert.ok(unknown.includes("The total notional is unknown"), unknown);
  assert.ok(!unknown.includes("About"), unknown);
});

test("instanceState and overallState label running, degraded, paused and refused", () => {
  assert.deepEqual(instanceState("loaded"), { label: "running", kind: "ok" });
  assert.deepEqual(instanceState("error"), { label: "error", kind: "bad" });
  assert.deepEqual(instanceState(null), { label: "waiting", kind: "warn" });
  assert.equal(instanceState("paused_restart").label, "PAUSED");
  const instances = [
    { instrument_id: BTC, slot: "A", nautilus_strategy_id: "G-A", state: "loaded" },
    { instrument_id: ETH, slot: "B", nautilus_strategy_id: "G-B", state: "error" },
    { instrument_id: SOL, slot: "C", nautilus_strategy_id: "G-C", state: "loaded" },
  ];
  assert.deepEqual(overallState({ deployment_state: "degraded", node_state: "degraded", instances }), { label: "degraded 2/3", kind: "warn", degraded: true });
  assert.deepEqual(overallState({ deployment_state: "running" }), { label: "running", kind: "ok", degraded: false });
  assert.equal(overallState({ deployment_state: "error" }).label, "refused");
  // an older API: only node_state
  assert.deepEqual(overallState({ node_state: "loaded" }), { label: "running", kind: "ok", degraded: false });
  assert.equal(overallState({ node_state: "loading" }).label, "starting");
  assert.equal(overallState({}).label, "waiting");
});
