// Patch D70: the "Real-money trading" switch in Settings replaces the hand-typed `.env` line. What the page says about the
// second node follows the switch (checklist, blockers, "started, data only"), and no text of that flow tells the owner to edit
// a file or run a command any more.

import assert from "node:assert/strict";
import { test } from "node:test";
import { deploymentsThatWillStart, mapSettingsError, type ErrorLike } from "./settings.ts";
import { twoNodeRefusal, twoNodeState } from "./two-nodes.ts";
import type { DeploymentsResponse, NodeDeployments, NodeStatus, SettingsDoc } from "./types.ts";

const demoStatus = (over: Partial<NodeStatus> = {}): NodeStatus => ({ available: true, environment: "demo", paper: true, pinned_environment: "demo", ...over });
const mainnetStatus = (over: Partial<NodeStatus> = {}): NodeStatus => ({ available: true, environment: "mainnet", mainnet_confirm_set: true, key_pairs: { demo: false, testnet: false, mainnet: true }, ...over });

function response(node: Partial<NodeDeployments> = {}): DeploymentsResponse {
  const mainnet: NodeDeployments = { configured: true, engine: "multi", environment: "mainnet", current: null, active: [], node: mainnetStatus(), history: [], ...node };
  return {
    engine: "multi",
    current: null,
    active: [],
    node: demoStatus(),
    history: [],
    mainnet_confirm_phrase_required: false,
    nodes: { demo: { current: null, active: [], node: demoStatus(), history: [] }, mainnet },
  };
}

const settings = (keys = { testnet: false, mainnet: true }): SettingsDoc =>
  ({
    mode: { selected: "demo", running: "demo", running_paper: true, applied: true, source: "platform", locked: false, locked_reason: null, node_available: true, demo_only: true },
    mainnet_gate: { set: true, variable: "BYBIT_MAINNET_CONFIRM", required_value: "x", steps: [], phrase_required: "x" },
    keys: { testnet: { set: keys.testnet }, mainnet: { set: keys.mainnet } },
  }) as unknown as SettingsDoc;

const err = (code: string, over: Partial<ErrorLike> = {}): ErrorLike => ({ code, message: "", status: 409, payload: {}, ...over }) as ErrorLike;

const FORBIDDEN = [/BYBIT_MAINNET_CONFIRM/, /\.env/i, /docker/i, /compose/i, /--profile/, /text editor/i, /recreate/i];

function allTexts(res: DeploymentsResponse, doc: SettingsDoc): string[] {
  const s = twoNodeState(res, doc);
  return [...s.blockers.map((b) => b.text), ...s.checklist.flatMap((c) => [c.label, c.hint])];
}

test("a started node with the switch off is data only, and says so", () => {
  const s = twoNodeState(response({ node: mainnetStatus({ mainnet_confirm_set: false }) }), settings());
  assert.equal(s.running, true);
  assert.equal(s.dataOnly, true);
  assert.equal(s.gateSet, false);
  assert.equal(s.usable, false);
  assert.deepEqual(s.blockers.map((b) => b.code), ["no_gate"]);
  assert.match(s.blockers[0].text, /Real-money trading is switched off/);
  assert.match(s.blockers[0].text, /Settings/);
  const gate = s.checklist.find((c) => c.id === "gate");
  assert.equal(gate?.done, false);
  assert.match(gate?.label ?? "", /Real-money trading is switched on/);
  assert.match(gate?.hint ?? "", /Without it the mainnet node only reads data/);
});

test("a started node without saved keys is data only too", () => {
  const s = twoNodeState(response({ node: mainnetStatus({ key_pairs: { demo: false, testnet: false, mainnet: false } }) }), settings({ testnet: false, mainnet: false }));
  assert.equal(s.running, true);
  assert.equal(s.dataOnly, true);
  assert.deepEqual(s.blockers.map((b) => b.code), ["no_keys"]);
});

test("a started node with keys and the switch on trades: not data only, usable", () => {
  const s = twoNodeState(response(), settings());
  assert.equal(s.dataOnly, false);
  assert.equal(s.usable, true);
  assert.deepEqual(s.blockers, []);
});

test("a node that is not running is not 'data only': it is not started", () => {
  const s = twoNodeState(response({ node: { available: false } }), settings());
  assert.equal(s.running, false);
  assert.equal(s.dataOnly, false);
  assert.deepEqual(s.blockers.map((b) => b.code), ["not_started"]);
  assert.match(s.blockers[0].text, /starts with the lab/);
});

test("the switch is read from the node first, from the settings while the node is down", () => {
  // the node says closed although Settings says set: the node is what trades
  const s = twoNodeState(response({ node: mainnetStatus({ mainnet_confirm_set: false }) }), settings());
  assert.equal(s.gateSet, false);
  // the node is down: the settings answer (the switch is stored there)
  const down = twoNodeState(response({ node: { available: false } }), settings());
  assert.equal(down.gateSet, true);
});

test("a testnet run of the second node never asks for the switch", () => {
  const res = response({ environment: "testnet", node: mainnetStatus({ environment: "testnet", mainnet_confirm_set: false, key_pairs: { demo: false, testnet: true, mainnet: false } }) });
  const s = twoNodeState(res, settings({ testnet: true, mainnet: false }));
  assert.equal(s.dataOnly, false);
  assert.equal(s.checklist.some((c) => c.id === "gate"), false);
  assert.equal(s.blockers.some((b) => b.code === "no_gate"), false);
});

test("no text of the checklist and the blockers tells the owner to edit a file or run a command", () => {
  const worlds: [DeploymentsResponse, SettingsDoc][] = [
    [response({ node: mainnetStatus({ mainnet_confirm_set: false }) }), settings()],
    [response({ node: { available: false } }), settings()],
    [response({ node: mainnetStatus({ key_pairs: { demo: false, testnet: false, mainnet: false } }) }), settings({ testnet: false, mainnet: false })],
    [response(), settings()],
    [{ ...response(), node: demoStatus({ pinned_environment: null }) }, settings()],
  ];
  for (const [res, doc] of worlds) {
    for (const text of allTexts(res, doc)) {
      for (const bad of FORBIDDEN) {
        // the demo node's own recreate hint is the one place that is about the demo node, not about real money
        if (/demo node/i.test(text) && bad.source === "recreate") continue;
        assert.doesNotMatch(text, bad, text);
      }
    }
  }
});

test("the settings error of a closed gate points to the switch, never to a file", () => {
  const gate = mapSettingsError(err("mainnet_env_gate"));
  assert.equal(gate.kind, "gate");
  assert.match(gate.message, /Real-money trading is off/);
  assert.match(gate.message, /Real-money trading card/);
  for (const bad of FORBIDDEN) assert.doesNotMatch(gate.message, bad);
});

test("turning the switch off while an order-placing deployment is active: the API's own text, with a link to Deploy", () => {
  const text = "Real-money trading cannot be turned off while an order-placing mainnet deployment is active (EMA). Stop it first. Nothing was changed.";
  const m = mapSettingsError(err("mainnet_trading_deployments_active", { message: text }));
  assert.equal(m.kind, "deployment_active");
  assert.equal(m.message, text);
  const empty = mapSettingsError(err("mainnet_trading_deployments_active"));
  assert.match(empty.message, /Stop it first/);
});

test("the other refusals of the switch are plain", () => {
  assert.match(mapSettingsError(err("mainnet_node_unavailable")).message, /not configured/);
  assert.match(mapSettingsError(err("mainnet_settings_unwritable", { status: 500 })).message, /Nothing was changed/);
});

test("the refusal of a blind deploy no longer says 'not started' as if someone had to start it", () => {
  const text = twoNodeRefusal({ code: "node_status_unavailable", payload: { node: "mainnet" } })?.message ?? "";
  assert.match(text, /mainnet node is not publishing its status/);
  assert.match(text, /down or still starting/);
  for (const bad of FORBIDDEN) assert.doesNotMatch(text, bad);
});

test("deployments that start when the switch is turned on are named only while it is off", () => {
  const blocked = [{ id: "d1", strategy_name: "EMA inputs" }, { id: "d2", strategy_name: null }];
  const sw = (on: boolean) => ({ switch: { on, blocked_off_by: blocked } });
  assert.deepEqual(deploymentsThatWillStart(sw(false)), blocked);
  assert.deepEqual(deploymentsThatWillStart(sw(true)), [], "while it is on they are already trading: the blockers note speaks");
  assert.deepEqual(deploymentsThatWillStart({ switch: { on: false } }), []);
  assert.deepEqual(deploymentsThatWillStart({}), []);
  assert.deepEqual(deploymentsThatWillStart(null), []);
});
