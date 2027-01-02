// Patch D62b: pure logic for the two nodes (a demo node that trades on paper and a mainnet node that trades real money):
// what the API says about each node, whether the mainnet node can take a deployment and why not, which deployments belong
// to which node, which Monitor backend is shown, and the plain-English texts for the refusals of the second node.
// No React, no network. An API without a second node (no `nodes`, no `demo_only`) is treated as one node everywhere.

import type { Deployment, DeploymentsResponse, Environment, NodeId, NodeStatus, SettingsDoc } from "./types.ts";

// ------------------------------------------------------------------ the lists

/** The node a deployment runs on; an API without a second node sends no `node`: that is the demo node. */
export function nodeOf(d: Pick<Deployment, "node">): NodeId {
  return d.node === "mainnet" ? "mainnet" : "demo";
}

/** Every active deployment of both nodes, newest first (`active_all`; an older API: the demo node's own list). */
export function activeAll(res: DeploymentsResponse | null | undefined): Deployment[] {
  if (!res) return [];
  return res.active_all ?? res.active ?? (res.current ? [res.current] : []);
}

/** Every deployment ever, both nodes (`history_all`; an older API: `history`). */
export function historyAll(res: DeploymentsResponse | null | undefined): Deployment[] {
  if (!res) return [];
  return res.history_all ?? res.history ?? [];
}

/** How many deployments of the mainnet node are active. */
export function mainnetActiveCount(res: DeploymentsResponse | null | undefined): number {
  return activeAll(res).filter((d) => nodeOf(d) === "mainnet").length;
}

/**
 * `GET /api/deployments` seen from one node: the same shape as the old single-node answer, so the pages that know that
 * shape (labels, the deployment cards) work per node. The demo view is the answer itself (its top-level fields are the
 * demo node's). The mainnet view is built from `nodes.mainnet`; null when the API has no such node.
 */
export function nodeView(res: DeploymentsResponse | null | undefined, node: NodeId): DeploymentsResponse | null {
  if (!res) return null;
  if (node === "demo") return res;
  const m = res.nodes?.mainnet;
  if (!m || m.configured === false) return null;
  return {
    engine: m.engine ?? "multi",
    current: m.current ?? m.active[0] ?? null,
    active: m.active,
    node: m.node,
    history: m.history,
    migration_note: m.migration_note ?? null,
    mainnet_confirm_phrase_required: res.mainnet_confirm_phrase_required,
  };
}

/** The deployments of one node (an API without `node` on its rows: all of them are the demo node's). */
export function deploymentsOfNode(res: DeploymentsResponse | null | undefined, node: NodeId): Deployment[] {
  return activeAll(res).filter((d) => nodeOf(d) === node);
}

// ------------------------------------------------------------- the node state

export type BlockerCode = "not_started" | "no_keys" | "no_gate" | "demo_not_pinned" | "other_node_trades" | "folder_error";

export interface MainnetBlocker {
  code: BlockerCode;
  /** plain words for the owner */
  text: string;
}

export interface ChecklistItem {
  id: "gate" | "keys" | "demo_recreated" | "started";
  label: string;
  /** null: cannot be told (for example the demo node is not running) */
  done: boolean | null;
  /** shown when it is not done or unknown */
  hint: string;
}

export interface TwoNodeState {
  /** the API has a second node service configured (it may be stopped) */
  twoNodes: boolean;
  /** the mainnet node's part of the list of deployments was read; without it nothing says that it is stopped or idle */
  known: boolean;
  /** the second node publishes a fresh status */
  running: boolean;
  /** the environment the second node trades on: `mainnet`, or `testnet` for a test run */
  environment: "mainnet" | "testnet";
  keysSaved: boolean | null;
  /** Real-money trading is switched on (Settings switch or the old `.env` line; only meaningful for `mainnet`) */
  gateSet: boolean | null;
  /** the demo node runs pinned to Demo (null: not running, cannot be told) */
  demoRecreated: boolean | null;
  /** why the second node cannot take a deployment now (empty = it can) */
  blockers: MainnetBlocker[];
  /** the second node is running and nothing blocks it */
  usable: boolean;
  /** Patch D70: the node is started but has no keys saved or Real-money trading is off: it only reads market data */
  dataOnly: boolean;
  checklist: ChecklistItem[];
  /** how many mainnet deployments are active */
  activeCount: number;
}

const REAL: Environment[] = ["testnet", "mainnet"];

function isReal(e: unknown): e is "mainnet" | "testnet" {
  return typeof e === "string" && (REAL as string[]).includes(e);
}

export const ONE_NODE: TwoNodeState = {
  twoNodes: false,
  known: false,
  running: false,
  environment: "mainnet",
  keysSaved: null,
  gateSet: null,
  demoRecreated: null,
  blockers: [],
  usable: false,
  dataOnly: false,
  checklist: [],
  activeCount: 0,
};

export function twoNodeState(res: DeploymentsResponse | null | undefined, settings: SettingsDoc | null | undefined): TwoNodeState {
  const entry = res?.nodes?.mainnet;
  const twoNodes = entry?.configured === true || settings?.mode?.demo_only === true;
  if (!twoNodes) return ONE_NODE;
  const environment = isReal(entry?.environment) ? entry.environment : "mainnet";
  const status: NodeStatus | undefined = entry?.node;
  const running = status?.available === true;
  const known = !!res && !entry?.error;
  const demo = res?.node;
  const demoUp = demo?.available === true;

  const keyFromNode = status?.key_pairs?.[environment];
  const keyFromSettings = settings?.keys?.[environment]?.set;
  // while the node runs, its own report decides (it may not have loaded new keys yet); the settings only speak when it is not running
  const keyKnown = running && typeof keyFromNode === "boolean" ? keyFromNode : keyFromSettings;
  const keysSaved = typeof keyKnown === "boolean" ? keyKnown : null;

  const gateFromNode = running ? status?.mainnet_confirm_set : undefined;
  const gateSet = typeof gateFromNode === "boolean" ? gateFromNode : (settings?.mainnet_gate?.set ?? null);

  const demoRecreated = demoUp ? demo?.pinned_environment === "demo" : null;

  const modeSelected = settings?.mode?.selected;
  const demoTradesReal = demoUp && demo?.paper !== true && demo?.environment === environment && isReal(demo?.environment);
  const oldRealMode = isReal(modeSelected) && !(demoUp && demo?.pinned_environment === "demo");

  const blockers: MainnetBlocker[] = [];
  if (entry?.error) blockers.push({ code: "folder_error", text: `The mainnet node cannot be used: ${entry.error}` });
  if (!running) blockers.push({ code: "not_started", text: known ? "The mainnet node is not started. It starts with the lab, so it is down or still starting." : "It is not known whether the mainnet node is started." });
  if (keysSaved === false) blockers.push({ code: "no_keys", text: `No ${environment} API keys are saved. Save them in Settings.` });
  if (environment === "mainnet" && gateSet === false) blockers.push({ code: "no_gate", text: "Real-money trading is switched off. Turn it on in Settings." });
  if (demoTradesReal || oldRealMode) blockers.push({ code: "other_node_trades", text: "Another node trades this account. Set the mode to Demo in Settings; the demo node also has to be recreated once." });
  if (demoRecreated === false) blockers.push({ code: "demo_not_pinned", text: "The demo node has to be recreated once before real-money trading. It still runs with its old settings." });

  const checklist: ChecklistItem[] = [];
  if (environment === "mainnet") {
    checklist.push({ id: "gate", label: "Real-money trading is switched on (Settings, Real-money trading)", done: gateSet, hint: "Turn it on in the Real-money trading card. Without it the mainnet node only reads data." });
  }
  checklist.push({ id: "keys", label: `The ${environment} API keys are saved (Settings, API keys)`, done: keysSaved, hint: "Use a key with Read and Trade rights only, never Withdraw." });
  checklist.push({
    id: "demo_recreated",
    label: "The demo node was recreated once, so it runs Demo only",
    done: demoRecreated,
    hint: demoRecreated === null ? (res ? "Not checked: the demo node is not running. A stopped demo node does not block the mainnet node." : "Not checked: the state of the demo node is not known.") : "It still runs with its old settings. Recreating it ends the current paper session, so check the open paper positions first.",
  });
  checklist.push({ id: "started", label: "The mainnet node is started", done: known ? running : null, hint: "It publishes its status a few seconds after it starts." });

  return {
    twoNodes: true,
    known,
    running,
    environment,
    keysSaved,
    gateSet,
    demoRecreated,
    blockers,
    usable: running && blockers.length === 0,
    dataOnly: running && (keysSaved === false || (environment === "mainnet" && gateSet === false)),
    checklist,
    activeCount: mainnetActiveCount(res),
  };
}

// ------------------------------------------------------------ Monitor switch

export const MONITOR_NODE_KEY = "monitor.node";

/** The base path of the Monitor backend of a node (nginx `/monitor/` = the demo node, `/monitor-mainnet/` = the mainnet node). */
export function monitorBase(node: NodeId): string {
  return node === "mainnet" ? "/monitor-mainnet" : "/monitor";
}

export function loadMonitorNode(store: { getItem(k: string): string | null } | null | undefined): NodeId {
  try {
    return store?.getItem(MONITOR_NODE_KEY) === "mainnet" ? "mainnet" : "demo";
  } catch {
    return "demo";
  }
}

export function saveMonitorNode(store: { setItem(k: string, v: string): void } | null | undefined, node: NodeId): void {
  try {
    store?.setItem(MONITOR_NODE_KEY, node);
  } catch {
    /* storage is not available: the choice only lasts for this page */
  }
}

/**
 * The node whose Monitor is shown. The remembered choice is Mainnet only while the mainnet node runs: after a reload the
 * page falls back to Demo when it is not available (never a page of "not started"). A click on Mainnet in this visit is
 * honoured even then: the page says the node is not started.
 */
export function effectiveMonitorNode(choice: NodeId, pickedNow: boolean, twoNodes: boolean, mainnetRunning: boolean): NodeId {
  if (!twoNodes) return "demo";
  if (choice !== "mainnet") return "demo";
  return pickedNow || mainnetRunning ? "mainnet" : "demo";
}

// ------------------------------------------------------------------ stop all

/** The body of "stop all" for ONE node: it can never reach the deployments of the other node. */
export function stopAllBody(node: NodeId, reason = "operator: stop all"): { all: true; node: NodeId; reason: string } {
  return { all: true, node, reason };
}

export function nodeLabel(node: NodeId): string {
  return node === "mainnet" ? "Mainnet (real money)" : "Demo (paper)";
}

export function stopAllLabel(node: NodeId, count: number): string {
  return `Stop all ${node === "mainnet" ? "mainnet" : "demo"} deployments (${count})`;
}

// ---------------------------------------------------------- refusal messages

export interface TwoNodeRefusal {
  code: string;
  message: string;
  settingsLink: boolean;
}

/** Plain-English text for the refusals of the second node; null = not one of them. */
export function twoNodeRefusal(e: { code?: string; message?: string; payload?: Record<string, unknown> }): TwoNodeRefusal | null {
  switch (e.code) {
    case "demo_node_not_pinned":
      return {
        code: e.code,
        message: "The demo node has to be recreated once before the first mainnet deployment: it still runs with its old settings. Nothing was deployed. Try again once it has been recreated.",
        settingsLink: true,
      };
    case "another_node_trades_this_account":
      return {
        code: e.code,
        message: "Another node trades this account. The demo node must be paper only: the mode must be Demo and the demo node recreated once. Nothing was deployed.",
        settingsLink: true,
      };
    case "no_node_for_environment":
      return {
        code: e.code,
        message: "No node runs this environment. Choose Demo (paper) or Mainnet (real money) as the target. Nothing was deployed.",
        settingsLink: false,
      };
    case "node_status_unavailable":
      return {
        code: e.code,
        message: e.payload?.node === "mainnet" ? "The mainnet node is not publishing its status, so it is probably down or still starting. Nothing was deployed. Try again in a few seconds." : "The node is not publishing its status. Wait until it is back and try again. Nothing was deployed.",
        settingsLink: true,
      };
    case "mode_moved_to_mainnet_node":
      return {
        code: e.code,
        message: "The demo node cannot change to testnet or mainnet any more. Real-money trading runs on its own mainnet node: choose Mainnet (real money) as the deploy target once that node runs. Nothing was changed.",
        settingsLink: true,
      };
    case "mainnet_node_unavailable":
      return {
        code: e.code,
        message: "The mainnet node cannot be reached right now, so nothing was done. Try again once it is running.",
        settingsLink: true,
      };
    default:
      return null;
  }
}
