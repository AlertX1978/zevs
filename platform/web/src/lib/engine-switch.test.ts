import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ENGINE_CONFIRM_WORD,
  confirmWordMatches,
  engineBadge,
  engineBlockers,
  engineConsequences,
  engineDialogReady,
  engineErrorTitle,
  engineProgress,
  isEngineSwitching,
  sourceText,
  strategyIdText,
} from "./engine-switch.ts";
import type { EngineDeploymentRef, EngineInfo } from "./types.ts";

function dep(over: Partial<EngineDeploymentRef> = {}): EngineDeploymentRef {
  return { id: "d1", label: null, strategy_name: "EMA", environment: "demo", places_orders: true, dry_run: false, instrument_count: 1, ...over };
}

function info(over: Partial<EngineInfo> = {}): EngineInfo {
  return {
    selected: "single",
    source: "settings",
    env_default: "multi",
    locked: false,
    running: "single",
    node_state: "running",
    phase: "applied",
    node_available: true,
    target: "multi",
    meanings: { single: "one at a time", multi: "several" },
    blockers: { open_positions: { count: 0, ids: [] }, open_orders: 0, active_deployments: [] },
    problems: [],
    can_switch: true,
    password_required: false,
    confirm_word: null,
    note: null,
    ...over,
  };
}

test("the strategy id text of each engine", () => {
  assert.equal(strategyIdText("single"), "GraphStrategy-001");
  assert.equal(strategyIdText("multi"), "GraphStrategy-<slot>");
});

test("the confirm word is exact, and not asked for when the server asks for none", () => {
  assert.equal(confirmWordMatches("anything", null), true);
  assert.equal(confirmWordMatches("SWITCH", ENGINE_CONFIRM_WORD), true);
  for (const bad of ["", "switch", "SWITCH ", " SWITCH", "SWITCHX"]) assert.equal(confirmWordMatches(bad, ENGINE_CONFIRM_WORD), false, bad);
});

test("a switch in progress is only reported while the node publishes status", () => {
  assert.equal(isEngineSwitching(undefined), false);
  assert.equal(isEngineSwitching(info()), false);
  assert.equal(isEngineSwitching(info({ phase: "switching", running: "single", selected: "multi" })), true);
  assert.equal(isEngineSwitching(info({ phase: "switching", node_available: false })), false);
});

test("progress: applied, switching, stalled after the timeout, node problems", () => {
  assert.equal(engineProgress(info(), false), "applied");
  assert.equal(engineProgress(info({ phase: "switching" }), false), "switching");
  assert.equal(engineProgress(info({ phase: "switching" }), true), "stalled");
  assert.equal(engineProgress(info({ phase: "node_unavailable" }), true), "node_unavailable");
  assert.equal(engineProgress(info({ phase: "node_error" }), false), "node_error");
});

test("where the engine comes from is spelled out, including the .env default", () => {
  assert.match(sourceText(info({ source: "settings" })), /chosen here.*DEPLOYMENT_ENGINE=multi.*not used/);
  assert.match(sourceText(info({ source: "env" })), /the \.env default \(DEPLOYMENT_ENGINE=multi\)/);
  assert.match(sourceText(info({ source: "env_locked" })), /DEPLOYMENT_ENGINE_FROM_ENV=true.*always wins/);
});

test("blockers: a flat account with no deployments blocks nothing", () => {
  const b = engineBlockers(info());
  assert.deepEqual(
    b.map((x) => [x.id, x.ok]),
    [
      ["positions", true],
      ["orders", true],
      ["deployments", true],
    ],
  );
});

test("blockers: open positions and orders block, unknown counts block", () => {
  const open = engineBlockers(info({ blockers: { open_positions: { count: 2, ids: ["BTC LONG", "ETH SHORT"] }, open_orders: 3, active_deployments: [] } }));
  assert.equal(open[0].ok, false);
  assert.match(open[0].detail, /2 \(BTC LONG, ETH SHORT\)/);
  assert.deepEqual([open[1].ok, open[1].detail], [false, "3"]);
  const unknown = engineBlockers(info({ blockers: { open_positions: { count: null, ids: [] }, open_orders: null, active_deployments: [] } }));
  assert.equal(unknown[0].ok, false);
  assert.equal(unknown[1].ok, false);
  assert.match(unknown[1].detail, /unknown/);
});

test("blockers: going to the single engine allows one deployment, not two and not several coins", () => {
  const toSingle = (deps: EngineDeploymentRef[]) =>
    engineBlockers(info({ selected: "multi", target: "single", blockers: { open_positions: { count: 0, ids: [] }, open_orders: 0, active_deployments: deps } }));
  assert.equal(toSingle([dep()]).find((x) => x.id === "deployments")?.ok, true);
  const two = toSingle([dep(), dep({ id: "d2" })]).find((x) => x.id === "deployments");
  assert.equal(two?.ok, false);
  assert.match(two?.detail ?? "", /2 .*stop the others/);
  const coins = toSingle([dep({ instrument_count: 3, label: "SOL+XRP" })]);
  assert.equal(coins.find((x) => x.id === "multi_coin")?.ok, false);
  assert.match(coins.find((x) => x.id === "multi_coin")?.detail ?? "", /SOL\+XRP/);
  // going to multi never limits the deployments
  assert.equal(engineBlockers(info({ blockers: { open_positions: { count: 0, ids: [] }, open_orders: 0, active_deployments: [dep(), dep({ id: "d2" })] } })).every((x) => x.ok), true);
});

test("consequences name the strategy-id change and the node restart", () => {
  const toMulti = engineConsequences(info()).join("\n");
  assert.match(toMulti, /GraphStrategy-001 becomes GraphStrategy-<slot>/);
  assert.match(toMulti, /restarts/);
  assert.match(toMulti, /several deployments can run at once/);
  const toSingle = engineConsequences(info({ selected: "multi", target: "single" })).join("\n");
  assert.match(toSingle, /GraphStrategy-<slot> becomes GraphStrategy-001/);
  assert.match(toSingle, /active\.json/);
  assert.doesNotMatch(toMulti, /PAUSED/);
});

test("a mainnet order-placing deployment is announced as paused after the restart", () => {
  const text = engineConsequences(info({ blockers: { open_positions: { count: 0, ids: [] }, open_orders: 0, active_deployments: [dep({ environment: "mainnet" })] } })).join("\n");
  assert.match(text, /mainnet deployment comes back PAUSED/);
  const dry = engineConsequences(info({ blockers: { open_positions: { count: 0, ids: [] }, open_orders: 0, active_deployments: [dep({ environment: "mainnet", dry_run: true })] } })).join("\n");
  assert.doesNotMatch(dry, /PAUSED/);
});

test("the confirm button needs the acknowledgement, a possible switch, and on mainnet the password and the word", () => {
  const base = { password: "", word: "", understood: true };
  assert.equal(engineDialogReady({ ...base, info: info() }), true);
  assert.equal(engineDialogReady({ ...base, info: info(), understood: false }), false);
  assert.equal(engineDialogReady({ ...base, info: info({ can_switch: false }) }), false);
  const mainnet = info({ password_required: true, confirm_word: "SWITCH" });
  assert.equal(engineDialogReady({ ...base, info: mainnet }), false);
  assert.equal(engineDialogReady({ ...base, info: mainnet, password: "pw" }), false);
  assert.equal(engineDialogReady({ ...base, info: mainnet, password: "pw", word: "switch" }), false);
  assert.equal(engineDialogReady({ ...base, info: mainnet, password: "pw", word: "SWITCH" }), true);
  assert.equal(engineDialogReady({ ...base, info: mainnet, password: "", word: "SWITCH" }), false);
});

test("refusal codes have a short title; unknown codes have none", () => {
  for (const c of ["engine_switch_not_flat", "engine_switch_too_many_deployments", "engine_switch_multi_instrument", "engine_switch_in_progress", "engine_switch_confirmation_required", "engine_locked_by_env", "engine_switch_manifest_unusable"]) {
    assert.ok(engineErrorTitle(c), c);
  }
  assert.match(engineErrorTitle("engine_switch_confirmation_required") ?? "", /word was not accepted/);
  assert.equal(engineErrorTitle("nope"), null);
});

test("the Deploy badge shows the engine in force and a switch in progress", () => {
  assert.equal(engineBadge(undefined, undefined), null);
  assert.deepEqual(engineBadge("multi", undefined), { label: "engine: multi", kind: "ok" });
  assert.deepEqual(engineBadge("single", info()), { label: "engine: single", kind: undefined });
  assert.deepEqual(engineBadge("single", info({ selected: "multi", phase: "switching" })), { label: "engine: multi · switching…", kind: "warn" });
  assert.deepEqual(engineBadge("multi", info({ selected: "multi", phase: "node_error" })), { label: "engine: multi · node error", kind: "bad" });
});
