// Patch D62b: the two nodes (a demo node and a mainnet node): the state of the second node from what the API says, the
// per-node lists, the Monitor switch, "stop all" of one node, the refusal texts, and that every Monitor fetcher asks the
// backend of the node it was given (and the demo one by default).

import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { promoteSeed, againSeed } from "./deployments.ts";
import { fetchEarlier, fetchEarlierTotals } from "./earlier.ts";
import { fetchLive } from "./candle-fetch.ts";
import { fetchEquity } from "./equity.ts";
import { fetchLedger, fetchRun } from "./ledger.ts";
import { fetchMonitorState } from "./monitor.ts";
import { fetchSessionDetail, fetchSessions } from "./paper-sessions.ts";
import { fetchHistoryPage } from "./position-history.ts";
import { mapDeployError, mapSettingsError, type ErrorLike } from "./settings.ts";
import { fetchPnlSeries, fetchPnlTable } from "./strategy-pnl.ts";
import { fetchLatest, fetchLog, fetchSeries, fetchSummary } from "./telemetry.ts";
import {
  activeAll,
  deploymentsOfNode,
  effectiveMonitorNode,
  historyAll,
  loadMonitorNode,
  mainnetActiveCount,
  monitorBase,
  nodeOf,
  nodeView,
  saveMonitorNode,
  stopAllBody,
  stopAllLabel,
  twoNodeRefusal,
  twoNodeState,
  ONE_NODE,
} from "./two-nodes.ts";
import type { Deployment, DeploymentsResponse, NodeDeployments, NodeStatus, SettingsDoc } from "./types.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";

function dep(over: Partial<Deployment>): Deployment {
  return {
    id: "d1",
    strategy_id: "s1",
    strategy_version: 3,
    strategy_name: "EMA cross",
    code_sha256: "abc",
    environment: "demo",
    instrument_id: BTC,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: false,
    flatten_only: false,
    places_orders: true,
    state: "active",
    created_at: 100,
    stopped_at: null,
    stop_reason: null,
    ...over,
  };
}

const demoStatus = (over: Partial<NodeStatus> = {}): NodeStatus => ({ available: true, environment: "demo", paper: true, pinned_environment: "demo", ...over });
const mainnetStatus = (over: Partial<NodeStatus> = {}): NodeStatus => ({ available: true, environment: "mainnet", mainnet_confirm_set: true, key_pairs: { demo: false, testnet: false, mainnet: true }, ...over });

function mainnetNode(over: Partial<NodeDeployments> = {}): NodeDeployments {
  return { configured: true, engine: "multi", environment: "mainnet", current: null, active: [], node: mainnetStatus(), history: [], ...over };
}

function response(over: Partial<DeploymentsResponse> = {}, mainnet: NodeDeployments | null = mainnetNode()): DeploymentsResponse {
  const active = over.active ?? [];
  return {
    engine: "multi",
    current: active[0] ?? null,
    active,
    node: demoStatus(),
    history: [],
    mainnet_confirm_phrase_required: true,
    ...(mainnet ? { nodes: { demo: { current: null, active, node: demoStatus(), history: [] }, mainnet } } : {}),
    ...over,
  };
}

const settings = (over: Partial<SettingsDoc["mode"]> = {}, keys = { testnet: false, mainnet: true }): SettingsDoc =>
  ({
    mode: { selected: "demo", running: "demo", running_paper: true, applied: true, source: "platform", locked: false, locked_reason: null, node_available: true, demo_only: true, ...over },
    mainnet_gate: { set: true, variable: "BYBIT_MAINNET_CONFIRM", required_value: "x", steps: [], phrase_required: "x" },
    keys: { testnet: { set: keys.testnet }, mainnet: { set: keys.mainnet } },
  }) as unknown as SettingsDoc;

// ------------------------------------------------------------------ one node

test("an API without a second node is one node: nothing about it changes", () => {
  const old: DeploymentsResponse = { current: null, node: demoStatus(), history: [], mainnet_confirm_phrase_required: true };
  assert.equal(twoNodeState(old, null), ONE_NODE);
  assert.equal(twoNodeState(null, null).twoNodes, false);
  assert.equal(twoNodeState(old, settings({ demo_only: false })).twoNodes, false);
  assert.equal(twoNodeState(response({}, mainnetNode({ configured: false })), settings({ demo_only: false })).twoNodes, false);
  assert.equal(nodeView(old, "mainnet"), null, "no second node: no mainnet view");
  assert.equal(nodeView(old, "demo"), old);
  assert.deepEqual(activeAll(old), []);
  assert.deepEqual(historyAll(old), []);
});

test("rows without a node field are demo rows", () => {
  assert.equal(nodeOf(dep({})), "demo");
  assert.equal(nodeOf(dep({ node: "demo" })), "demo");
  assert.equal(nodeOf(dep({ node: "mainnet" })), "mainnet");
  const res: DeploymentsResponse = { current: dep({}), active: [dep({ id: "a" })], node: demoStatus(), history: [dep({ id: "h" })], mainnet_confirm_phrase_required: true };
  assert.deepEqual(activeAll(res).map((d) => d.id), ["a"]);
  assert.deepEqual(historyAll(res).map((d) => d.id), ["h"]);
  const onlyCurrent: DeploymentsResponse = { current: dep({ id: "c" }), node: demoStatus(), history: [], mainnet_confirm_phrase_required: true };
  assert.deepEqual(activeAll(onlyCurrent).map((d) => d.id), ["c"]);
});

// ------------------------------------------------------------------ per-node lists

test("the lists of both nodes are told apart and the mainnet view has the old shape", () => {
  const d1 = dep({ id: "demo-1" });
  const m1 = dep({ id: "main-1", node: "mainnet", environment: "mainnet", created_at: 200 });
  const res = response({ active: [d1], active_all: [m1, d1], history_all: [m1, d1] }, mainnetNode({ active: [m1], current: m1, history: [dep({ id: "main-old", node: "mainnet" })] }));
  assert.deepEqual(activeAll(res).map((d) => d.id), ["main-1", "demo-1"]);
  assert.deepEqual(deploymentsOfNode(res, "mainnet").map((d) => d.id), ["main-1"]);
  assert.deepEqual(deploymentsOfNode(res, "demo").map((d) => d.id), ["demo-1"]);
  assert.equal(mainnetActiveCount(res), 1);
  const view = nodeView(res, "mainnet");
  assert.deepEqual(view?.active?.map((d) => d.id), ["main-1"]);
  assert.equal(view?.current?.id, "main-1");
  assert.equal(view?.engine, "multi");
  assert.equal(view?.node.environment, "mainnet");
  assert.deepEqual(view?.history.map((d) => d.id), ["main-old"]);
  // the demo view is the answer itself: its top-level fields are the demo node's, the mainnet row never leaks into it
  assert.equal(nodeView(res, "demo"), res);
  assert.deepEqual(res.active?.map((d) => d.id), ["demo-1"]);
});

// ------------------------------------------------------------------ the state of the second node

test("not started: the mainnet node is not usable and says so", () => {
  const res = response({}, mainnetNode({ node: { available: false, reason: "no status published" } }));
  const s = twoNodeState(res, settings());
  assert.equal(s.twoNodes, true);
  assert.equal(s.running, false);
  assert.equal(s.usable, false);
  assert.deepEqual(s.blockers.map((b) => b.code), ["not_started"]);
  assert.match(s.blockers[0].text, /not started/);
  assert.equal(s.checklist.find((c) => c.id === "started")?.done, false);
});

test("started and complete: usable", () => {
  const s = twoNodeState(response(), settings());
  assert.equal(s.usable, true);
  assert.deepEqual(s.blockers, []);
  assert.equal(s.environment, "mainnet");
  assert.ok(s.checklist.every((c) => c.done === true));
});

test("each missing condition is its own plain reason", () => {
  const noKeys = twoNodeState(response({}, mainnetNode({ node: mainnetStatus({ key_pairs: { demo: false, testnet: false, mainnet: false } }) })), settings({}, { testnet: false, mainnet: false }));
  assert.deepEqual(noKeys.blockers.map((b) => b.code), ["no_keys"]);
  assert.match(noKeys.blockers[0].text, /mainnet API keys are saved|No mainnet API keys/i);
  assert.equal(noKeys.running, true);
  assert.equal(noKeys.usable, false, "running is not enough: a missing key blocks it");
  const noGate = twoNodeState(response({}, mainnetNode({ node: mainnetStatus({ mainnet_confirm_set: false }) })), settings());
  assert.deepEqual(noGate.blockers.map((b) => b.code), ["no_gate"]);
  assert.equal(noGate.usable, false);
  assert.match(noGate.blockers[0].text, /Real-money trading is switched off/);
  const notPinned = twoNodeState(response({ node: demoStatus({ pinned_environment: null }) }), settings());
  assert.deepEqual(notPinned.blockers.map((b) => b.code), ["demo_not_pinned"]);
  assert.equal(notPinned.usable, false);
  assert.equal(notPinned.demoRecreated, false);
  const folder = twoNodeState(response({}, mainnetNode({ error: "disk full" })), settings());
  assert.equal(folder.blockers[0].code, "folder_error");
  assert.match(folder.blockers[0].text, /disk full/);
});

test("a stopped demo node never blocks the mainnet node", () => {
  const s = twoNodeState(response({ node: { available: false } }), settings());
  assert.equal(s.demoRecreated, null);
  assert.equal(s.usable, true);
  assert.equal(s.checklist.find((c) => c.id === "demo_recreated")?.done, null);
});

test("another node trading this account blocks it", () => {
  const demoReal = twoNodeState(response({ node: demoStatus({ environment: "mainnet", paper: false }) }), settings());
  assert.ok(demoReal.blockers.some((b) => b.code === "other_node_trades"));
  const oldMode = twoNodeState(response({ node: demoStatus({ pinned_environment: null }) }), settings({ selected: "mainnet" }));
  assert.ok(oldMode.blockers.some((b) => b.code === "other_node_trades"));
  assert.ok(oldMode.blockers.some((b) => b.code === "demo_not_pinned"));
});

test("a testnet run of the second node needs no .env line and asks for the testnet keys", () => {
  const res = response({}, mainnetNode({ environment: "testnet", node: mainnetStatus({ environment: "testnet", mainnet_confirm_set: false, key_pairs: { demo: false, testnet: true, mainnet: false } }) }));
  const s = twoNodeState(res, settings({}, { testnet: true, mainnet: false }));
  assert.equal(s.environment, "testnet");
  assert.equal(s.usable, true);
  assert.equal(s.checklist.some((c) => c.id === "gate"), false);
});

test("the demo node down while the mainnet node runs: the mainnet node stays usable", () => {
  const res = response({ node: { available: false } });
  assert.equal(twoNodeState(res, settings()).usable, true);
});

test("demo_only before the first deployments answer: two nodes, nothing usable yet", () => {
  const s = twoNodeState(null, settings());
  assert.equal(s.twoNodes, true);
  assert.equal(s.running, false);
  assert.equal(s.usable, false);
});

test("the keys count as saved when the node or the settings say so", () => {
  const node = mainnetNode({ node: mainnetStatus({ key_pairs: { demo: false, testnet: false, mainnet: true } }) });
  assert.equal(twoNodeState(response({}, node), settings({}, { testnet: false, mainnet: false })).keysSaved, true);
  const unknown = twoNodeState(response({}, mainnetNode({ node: { available: false } })), { ...settings(), keys: undefined } as unknown as SettingsDoc);
  assert.equal(unknown.keysSaved, null);
});

// ------------------------------------------------------------------ the Monitor switch

test("each node has its own Monitor backend path", () => {
  assert.equal(monitorBase("demo"), "/monitor");
  assert.equal(monitorBase("mainnet"), "/monitor-mainnet");
});

test("Mainnet is shown after a reload only while the mainnet node runs; a click is honoured even when it is not started", () => {
  assert.equal(effectiveMonitorNode("mainnet", false, true, true), "mainnet");
  assert.equal(effectiveMonitorNode("mainnet", false, true, false), "demo", "remembered Mainnet, node not started: Demo");
  assert.equal(effectiveMonitorNode("mainnet", true, true, false), "mainnet", "clicked now: the page says the node is not started");
  assert.equal(effectiveMonitorNode("demo", false, true, true), "demo");
  assert.equal(effectiveMonitorNode("mainnet", true, false, true), "demo", "an API without a second node: always Demo");
});

test("the remembered choice survives storage that fails", () => {
  const mem = new Map<string, string>();
  const store = { getItem: (k: string) => mem.get(k) ?? null, setItem: (k: string, v: string) => void mem.set(k, v) };
  assert.equal(loadMonitorNode(store), "demo");
  saveMonitorNode(store, "mainnet");
  assert.equal(loadMonitorNode(store), "mainnet");
  saveMonitorNode(store, "demo");
  assert.equal(loadMonitorNode(store), "demo");
  mem.set("monitor.node", "garbage");
  assert.equal(loadMonitorNode(store), "demo");
  const broken = {
    getItem: () => {
      throw new Error("denied");
    },
    setItem: () => {
      throw new Error("denied");
    },
  };
  assert.equal(loadMonitorNode(broken), "demo");
  assert.doesNotThrow(() => saveMonitorNode(broken, "mainnet"));
  assert.equal(loadMonitorNode(null), "demo");
});

// ------------------------------------------------------------------ stop all

test("stop all names its node, so the other node's deployments can never be reached by accident", () => {
  assert.deepEqual(stopAllBody("mainnet"), { all: true, node: "mainnet", reason: "operator: stop all" });
  assert.deepEqual(stopAllBody("demo"), { all: true, node: "demo", reason: "operator: stop all" });
  assert.equal(stopAllLabel("mainnet", 2), "Stop all mainnet deployments (2)");
  assert.equal(stopAllLabel("demo", 1), "Stop all demo deployments (1)");
});

// ------------------------------------------------------------------ refusals

function err(code: string, payload: Record<string, unknown> = {}, message = ""): ErrorLike {
  return { status: 409, code, message, retryAfter: null, payload };
}

test("every refusal of the second node has a plain text and says what to do next", () => {
  for (const code of ["demo_node_not_pinned", "another_node_trades_this_account", "no_node_for_environment", "node_status_unavailable", "mode_moved_to_mainnet_node", "mainnet_node_unavailable"]) {
    const r = twoNodeRefusal(err(code, { node: "mainnet" }));
    assert.ok(r, code);
    assert.equal(r.code, code);
    assert.ok(r.message.length > 40, code);
    assert.doesNotMatch(r.message, /docker|compose|--|up -d/i, "the owner does not run host commands");
    assert.doesNotMatch(r.message, /(Recreate it|Start it|start the mainnet node|recreate the demo node and)/, "no instruction to do a host action");
    const mapped = mapDeployError(err(code, { node: "mainnet" }));
    assert.equal(mapped?.code, code, `${code} is mapped for the wizard`);
  }
  assert.match(twoNodeRefusal(err("node_status_unavailable", { node: "mainnet" }))?.message ?? "", /mainnet node/);
  assert.doesNotMatch(twoNodeRefusal(err("node_status_unavailable", { node: "demo" }))?.message ?? "", /mainnet node/);
  assert.equal(twoNodeRefusal(err("something_else")), null);
  assert.equal(mapDeployError(err("something_else")), null, "other codes are still not mapped");
  assert.match(mapSettingsError(err("mode_moved_to_mainnet_node")).message, /mainnet node/);
});

// ------------------------------------------------------------------ promote

test("no blocker, hint or refusal text tells the owner to type or run a command", () => {
  const res = response({ node: demoStatus({ pinned_environment: null, environment: "mainnet", paper: false }) }, mainnetNode({ node: { available: false }, error: "folder" }));
  const s = twoNodeState(res, settings({ selected: "mainnet" }, { testnet: false, mainnet: false }));
  const all = [...s.blockers.map((b) => b.text), ...s.checklist.flatMap((c) => [c.label, c.hint])];
  assert.ok(all.length > 6);
  for (const t of all) assert.doesNotMatch(t, /docker|compose|--no-deps|up -d|\$ /i, t);
  assert.match(s.blockers.find((b) => b.code === "other_node_trades")?.text ?? "", /Set the mode to Demo in Settings; the demo node also has to be recreated once\./);
});

test("the refusals of a RESUME and of a stop are mapped like those of a deploy (the API's own text names a host command)", () => {
  const raw = "Recreate the demo node once (docker compose up -d --no-deps node) before the first mainnet deployment.";
  for (const code of ["demo_node_not_pinned", "another_node_trades_this_account", "mainnet_node_unavailable"]) {
    const r = twoNodeRefusal(err(code, {}, raw));
    assert.ok(r, code);
    assert.doesNotMatch(r.message, /docker|compose/i);
  }
  assert.match(twoNodeRefusal(err("mainnet_node_unavailable"))?.message ?? "", /mainnet node cannot be reached/);
});

test("while the mainnet node runs its own report of the keys decides; the settings only speak when it is not running", () => {
  const running = (nodeKeys: boolean) => response({}, mainnetNode({ node: mainnetStatus({ key_pairs: { demo: false, testnet: false, mainnet: nodeKeys } }) }));
  // saved in the settings, not loaded by the running node yet: not usable (the API would refuse with no_api_keys)
  const notLoaded = twoNodeState(running(false), settings({}, { testnet: false, mainnet: true }));
  assert.equal(notLoaded.keysSaved, false);
  assert.equal(notLoaded.usable, false);
  // the node has them even though the settings say no (a key pair of the .env file): trusted
  assert.equal(twoNodeState(running(true), settings({}, { testnet: false, mainnet: false })).keysSaved, true);
  // not running: the settings decide
  const stopped = response({}, mainnetNode({ node: { available: false } }));
  assert.equal(twoNodeState(stopped, settings({}, { testnet: false, mainnet: true })).keysSaved, true);
  assert.equal(twoNodeState(stopped, settings({}, { testnet: false, mainnet: false })).keysSaved, false);
});

test("Deploy to mainnet prefills the same version, coins, inputs and caps with the target Mainnet", () => {
  const d = dep({ instruments: [BTC, ETH], instrument_id: BTC, inputs: { fast: 5 }, risk_by_instrument: { [BTC]: { max_position_qty: 0.02 }, [ETH]: { max_position_qty: 0.5 } }, sizing_leverage: 7, dry_run: false });
  const seed = promoteSeed(d, 42);
  assert.equal(seed.target, "mainnet");
  assert.equal(seed.strategy_id, "s1");
  assert.equal(seed.version, 3);
  assert.deepEqual(seed.instruments, [BTC, ETH]);
  assert.deepEqual(seed.inputs, { fast: 5 });
  assert.deepEqual(seed.risk_by_instrument, { [BTC]: { max_position_qty: 0.02 }, [ETH]: { max_position_qty: 0.5 } });
  assert.equal(seed.risk.max_order_notional, 500);
  assert.equal(seed.sizing_leverage, 1, "the paper leverage means nothing on the exchange");
  assert.equal(seed.nonce, 42);
  // a one-coin deployment without `instruments` (an older row) still carries its coin
  assert.deepEqual(promoteSeed(dep({}), 1).instruments, [BTC]);
  // "deploy again" is unchanged: no target, no coins
  const again = againSeed(d, 1);
  assert.equal(again.target, undefined);
  assert.equal(again.instruments, undefined);
});

// ------------------------------------------------------------------ the Monitor fetchers

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

function recordFetch(): string[] {
  const urls: string[] = [];
  globalThis.fetch = (async (url: string) => {
    urls.push(String(url));
    return new Response("{}", { status: 404 });
  }) as typeof fetch;
  return urls;
}

async function quietly(p: Promise<unknown>) {
  await p.catch(() => undefined);
}

test("every Monitor fetcher asks the backend of its node and the demo backend by default", async () => {
  for (const [node, base] of [
    [undefined, "/monitor"],
    ["demo", "/monitor"],
    ["mainnet", "/monitor-mainnet"],
  ] as const) {
    const urls = recordFetch();
    await quietly(fetchMonitorState(undefined, node));
    await quietly(fetchLive(BTC, "1-MINUTE", undefined, node));
    await quietly(fetchEquity(undefined, node));
    await quietly(fetchPnlTable(undefined, node));
    await quietly(fetchPnlSeries(["a"], undefined, node));
    await quietly(fetchHistoryPage(10, 0, undefined, node));
    await quietly(fetchSessions(undefined, node));
    await quietly(fetchSessionDetail("1700000000-abc", undefined, node));
    await quietly(fetchEarlier("positions", null, undefined, node));
    await quietly(fetchEarlierTotals(undefined, node));
    await quietly(fetchLedger({ limit: 10, offset: 0 }, undefined, node));
    await quietly(fetchRun("1700000000-abc", "r1", undefined, node));
    await quietly(fetchSummary(undefined, node));
    await quietly(fetchLatest("s", undefined, node));
    await quietly(fetchLog({ limit: 1 }, undefined, node));
    await quietly(fetchSeries("s", ["k"], undefined, node));
    assert.equal(urls.length, 16, "every fetcher made its request");
    for (const u of urls) {
      assert.ok(u.startsWith(`${base}/api/`), `${u} starts with ${base}/api/`);
      if (base === "/monitor") assert.ok(!u.startsWith("/monitor-mainnet"), u);
    }
  }
});
