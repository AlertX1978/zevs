import assert from "node:assert/strict";
import { test } from "node:test";
import { budgetText, canKill, limitsEnforcedText, nodeChecksSize, deploymentAlerts, fmtMs, killInstances, killSummary, orderLimitsText, riskCapLabel, stepLine, watchdogText } from "./isolation.ts";
import type { Deployment, KillResponse, WatchdogStatus } from "./types.ts";

const wd = (over: Partial<WatchdogStatus> = {}): WatchdogStatus => ({ calls: 90, p50_ms: 1.234, p99_ms: 45.67, max_ms: 312.4, alert: null, ...over });

test("fmtMs keeps the digits that matter", () => {
  assert.equal(fmtMs(0.2), "0.2");
  assert.equal(fmtMs(1.234), "1.23");
  assert.equal(fmtMs(12.34), "12.3");
  assert.equal(fmtMs(312.4), "312");
  assert.equal(fmtMs(2500), "2500");
  assert.equal(fmtMs(null), "—");
  assert.equal(fmtMs(NaN), "—");
});

test("watchdogText shows p50 / p99 / max, or that nothing was timed yet", () => {
  assert.equal(watchdogText(wd()), "p50 1.23 · p99 45.7 · max 312 ms");
  assert.equal(watchdogText(wd({ calls: 0 })), "no calls yet");
  assert.equal(watchdogText(null), "—");
});

test("budgetText says whether the rate is the deployment's own limit or its share of the node's", () => {
  assert.equal(budgetText({ rate_per_sec: 10, own_rate_per_sec: 10, share_per_sec: 20, node_rate_per_sec: 20, alert: null }), "10 new orders/s (its own limit)");
  assert.equal(budgetText({ rate_per_sec: 5, own_rate_per_sec: 10, share_per_sec: 5, node_rate_per_sec: 20, alert: null }), "5 new orders/s (its share of the node's 20/s)");
  assert.equal(budgetText({ rate_per_sec: 6.666, own_rate_per_sec: 10, share_per_sec: 6.666, node_rate_per_sec: 20, alert: null }), "6.7 new orders/s (its share of the node's 20/s)");
  assert.equal(budgetText(null), "—");
  assert.equal(budgetText({ rate_per_sec: 3, alert: null }), "3 new orders/s");
});

test("riskCapLabel names each status the node reports", () => {
  assert.deepEqual(riskCapLabel("engine+code"), { label: "engine + code cap", kind: "ok", short: "engine+code" });
  assert.equal(riskCapLabel("code-only").kind, "warn");
  assert.equal(riskCapLabel("engine-cap-lower").kind, "bad");
  assert.deepEqual(riskCapLabel(null), { label: "—", kind: undefined, short: "—" });
  assert.equal(riskCapLabel("something-new").label, "something-new");
});

const base = { state: "active", node_state: "loaded", deployment_state: "running" } as Pick<Deployment, "state" | "node_state" | "deployment_state">;

test("the Kill button needs the multi engine and an active deployment the node still runs", () => {
  assert.equal(canKill(base, true), true);
  assert.equal(canKill(base, false), false);
  assert.equal(canKill({ ...base, state: "stopped" }, true), false);
  assert.equal(canKill({ ...base, node_state: "paused_restart" }, true), true); // a paused one can be killed too
  assert.equal(canKill({ ...base, node_state: "killed" }, true), false);
});

test("alerts come from the API list, else from the instances of an older API", () => {
  const given = [{ kind: "watchdog" as const, instrument_id: "BTCUSDT-LINEAR.BYBIT", text: "BTCUSDT: slow" }];
  assert.deepEqual(deploymentAlerts({ alerts: given, instances: [] }), given);
  assert.deepEqual(deploymentAlerts({ alerts: [], instances: [] }), []);
  const rebuilt = deploymentAlerts({
    instances: [
      { instrument_id: "BTCUSDT-LINEAR.BYBIT", slot: "A", nautilus_strategy_id: "x", watchdog: wd({ alert: "p99 too high" }) },
      { instrument_id: "ETHUSDT-LINEAR.BYBIT", slot: "B", nautilus_strategy_id: "y", order_budget: { rate_per_sec: 1, alert: "4 dropped" } },
    ],
  });
  assert.deepEqual(rebuilt.map((a) => [a.kind, a.instrument_id, a.text]), [
    ["watchdog", "BTCUSDT-LINEAR.BYBIT", "p99 too high"],
    ["order_budget", "ETHUSDT-LINEAR.BYBIT", "4 dropped"],
  ]);
});

test("kill step lines and the summary", () => {
  assert.equal(stepLine({ step: "cancel_orders", ok: true, opened: 2, cancelled: 2, remaining: 0 }), "Open orders cancelled: 2 of 2");
  assert.equal(stepLine({ step: "close_positions", ok: false, opened: 1, closed: 0, remaining: 1 }), "Positions closed: 0 of 1 (1 still open)");
  assert.equal(stepLine({ step: "cleanup_orders", ok: true, cancel_requests: 3 }), "Leftover orders cancelled: 3 cancel request(s)");
  assert.equal(stepLine({ step: "remove_strategy", ok: true }), "Strategy stopped and removed");
  assert.equal(stepLine({ step: "disable_new_orders", ok: true, detail: "entry orders are refused" }), "New orders switched off: entry orders are refused");
  assert.equal(stepLine({ step: "mystery", ok: true }), "mystery");
  assert.equal(killSummary({ orders_cancelled: 2, positions_closed: 1, positions_remaining: 0, orders_remaining: 0 }), "2 orders cancelled · 1 position closed · nothing left open");
  assert.equal(killSummary({ orders_cancelled: 1, positions_closed: 0, positions_remaining: 2, orders_remaining: 1 }), "1 order cancelled · 0 positions closed · 3 left open");
});

test("killInstances reads the steps from the API report or from the node's pending record", () => {
  const steps = [{ step: "remove_strategy", ok: true }];
  const r: KillResponse = {
    state: "done",
    instances: [
      { instrument_id: "BTCUSDT-LINEAR.BYBIT", ok: true, steps, errors: [] },
      { instrument_id: "ETHUSDT-LINEAR.BYBIT", kill: { ok: false, steps, errors: ["boom"] } },
    ],
  };
  assert.deepEqual(killInstances(r).map((i) => [i.instrument_id, i.ok, i.errors]), [
    ["BTCUSDT-LINEAR.BYBIT", true, []],
    ["ETHUSDT-LINEAR.BYBIT", false, ["boom"]],
  ]);
  assert.deepEqual(killInstances({ state: "pending" }), []);
});

test("an incomplete kill is an alert (rebuilt for an older API) and hides the Kill button", () => {
  const inst = { instrument_id: "BTCUSDT-LINEAR.BYBIT", slot: "A", nautilus_strategy_id: "x", kill: { state: "incomplete" as const, alert: "KILL INCOMPLETE: 1 position(s)" } };
  assert.deepEqual(deploymentAlerts({ instances: [inst] }).map((a) => [a.kind, a.text]), [["kill_incomplete", "KILL INCOMPLETE: 1 position(s)"]]);
  assert.equal(deploymentAlerts({ instances: [{ ...inst, kill: { state: "incomplete" } }] })[0].text.startsWith("KILL INCOMPLETE"), true);
  assert.ok(deploymentAlerts({ instances: [{ ...inst, kill: { state: "incomplete" } }] })[0].text.endsWith("close them on Bybit, then Stop this deployment"));
  const dep = { state: "active", node_state: "kill_incomplete", deployment_state: "kill_incomplete" } as Pick<Deployment, "state" | "node_state" | "deployment_state">;
  assert.equal(canKill(dep, true), false);
});

// Patch D63: the node's own size limits
test("orderLimitsText says the limits, who checks them and how many orders were refused", () => {
  const l = { max_order_notional: 100, max_position_qty: 0.02, enforced_by: "node", checked: 9, denied_notional: 2, denied_position: 1, denied_price_unknown: 0 };
  assert.equal(orderLimitsText(l), "order max 100, position max 0.02 (checked by the node, 3 refused)");
  assert.equal(orderLimitsText({ ...l, max_position_qty: null, denied_price_unknown: 2 }), "order max 100, position max not set (checked by the node, 5 refused)");
  assert.equal(orderLimitsText(null), "—");
});

test("the refused count includes every reason (N8)", () => {
  const l = { max_order_notional: 100, max_position_qty: 0.02, denied_notional: 1, denied_position: 1, denied_price_unknown: 1, denied_unreadable: 2, denied_other_instrument: 1, denied_total: 6 };
  assert.equal(orderLimitsText(l), "order max 100, position max 0.02 (checked by the node, 6 refused)");
  assert.equal(orderLimitsText({ ...l, denied_total: undefined }), "order max 100, position max 0.02 (checked by the node, 6 refused)");
});

test("the node's own size check is claimed only when the node says it has one (B3)", () => {
  assert.equal(nodeChecksSize(["timeframe_blocks", "order_limits"]), true);
  assert.equal(nodeChecksSize(["timeframe_blocks", "extra_feeds"]), false);
  assert.equal(nodeChecksSize([]), false);
  assert.equal(nodeChecksSize(undefined), false);
  assert.equal(nodeChecksSize(null), false);
  assert.match(limitsEnforcedText(true), /node itself refuses any order above them/);
  assert.doesNotMatch(limitsEnforcedText(false), /node itself refuses/);
  assert.match(limitsEnforcedText(false), /enforced inside the generated code/);
});

test("an order_limits alert of an instance becomes an alert of an older API's deployment", () => {
  const alerts = deploymentAlerts({
    instances: [{ instrument_id: "ETHUSDT-LINEAR.BYBIT", slot: "B", nautilus_strategy_id: "y", order_limits: { max_order_notional: 1, max_position_qty: null, alert: "3 orders refused" } }],
  });
  assert.deepEqual(alerts.map((a) => [a.kind, a.text]), [["order_limits", "3 orders refused"]]);
});
