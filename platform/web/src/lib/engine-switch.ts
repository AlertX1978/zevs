// Patch D25: pure logic of the "Deployment engine" card (Settings) and its badge (Deploy): what each
// engine means, the blockers of a switch, what the confirm dialog says and needs, and the progress
// of a switch. No React, no network: `npm test` covers it directly.

import type { EngineDeploymentRef, EngineId, EngineInfo, Environment } from "./types";

/** Typed to switch the engine while the mode is mainnet (exact, case-sensitive, no trimming). */
export const ENGINE_CONFIRM_WORD = "SWITCH";

export const ENGINE_LABEL: Record<EngineId, string> = { single: "Single", multi: "Multi" };

export function confirmWordMatches(input: string, word: string | null): boolean {
  return word === null || input === word;
}

/** The strategy id a deployment runs under: positional with the single engine, per slot with multi. */
export function strategyIdText(engine: EngineId): string {
  return engine === "single" ? "GraphStrategy-001" : "GraphStrategy-<slot>";
}

/** The node reports a different engine than the selected one (or is still restarting into it). */
export function isEngineSwitching(e: EngineInfo | undefined | null): boolean {
  return !!e && e.node_available && e.phase === "switching";
}

export type EngineProgress = "applied" | "switching" | "stalled" | "node_unavailable" | "node_error";

/** `stalled` = a switch the node has not applied after the shared timeout (the caller knows that). */
export function engineProgress(e: EngineInfo, stalled: boolean): EngineProgress {
  if (e.phase === "switching") return stalled ? "stalled" : "switching";
  return e.phase;
}

export function sourceText(e: EngineInfo): string {
  switch (e.source) {
    case "settings":
      return `chosen here (the .env default, DEPLOYMENT_ENGINE=${e.env_default}, is not used)`;
    case "env":
      return `the .env default (DEPLOYMENT_ENGINE=${e.env_default}); nothing is saved in Settings yet`;
    case "env_locked":
      return `locked by DEPLOYMENT_ENGINE_FROM_ENV=true: the value in .env (${e.env_default}) always wins`;
  }
}

export interface Blocker {
  id: "positions" | "orders" | "deployments" | "multi_coin";
  label: string;
  /** true = this does not block the switch */
  ok: boolean;
  detail: string;
}

/** The checks behind "can I switch now": open positions, open orders, active deployments. */
export function engineBlockers(e: EngineInfo): Blocker[] {
  const { open_positions: pos, open_orders: orders, active_deployments: deps } = e.blockers;
  const out: Blocker[] = [];
  out.push(
    pos.count === null
      ? { id: "positions", label: "Open positions", ok: false, detail: "unknown (the node does not report them)" }
      : { id: "positions", label: "Open positions", ok: pos.count === 0, detail: pos.count === 0 ? "none" : `${pos.count}${pos.ids.length ? ` (${pos.ids.join(", ")})` : ""}` },
  );
  out.push(
    orders === null
      ? { id: "orders", label: "Open orders", ok: false, detail: "unknown (the node does not report them)" }
      : { id: "orders", label: "Open orders", ok: orders === 0, detail: orders === 0 ? "none" : String(orders) },
  );
  const toSingle = e.target === "single";
  out.push({
    id: "deployments",
    label: "Active deployments",
    ok: !toSingle || deps.length <= 1,
    detail: deps.length === 0 ? "none" : toSingle && deps.length > 1 ? `${deps.length} (the single engine runs one: stop the others first)` : String(deps.length),
  });
  const multiCoin = deps.filter((d) => d.instrument_count > 1);
  if (toSingle && multiCoin.length > 0) {
    out.push({
      id: "multi_coin",
      label: "Several coins in one deployment",
      ok: false,
      detail: `${multiCoin.map(depName).join(", ")}: the single engine runs one coin per deployment`,
    });
  }
  return out;
}

export function depName(d: EngineDeploymentRef): string {
  return d.label || d.strategy_name;
}

export function isRealMoney(env: Environment): boolean {
  return env === "mainnet";
}

/** Bullet points of the confirm dialog: what the switch does. */
export function engineConsequences(e: EngineInfo): string[] {
  const to = e.target;
  const deps = e.blockers.active_deployments;
  const items: string[] = [
    `The strategy id changes: ${strategyIdText(e.selected)} becomes ${strategyIdText(to)}. A position or order opened under the old id would be orphaned, so the account must be flat (it is checked again when you confirm).`,
    "The trading node restarts (about 10–40 s). Market-data recording pauses meanwhile and the Demo paper account carries over.",
  ];
  if (to === "multi") {
    items.push("The active deployment, if any, is moved into the multi engine's folder unchanged; after this, several deployments can run at once.");
  } else {
    items.push("Only one deployment can exist on the single engine; the active one (if any) is moved back to active.json unchanged. From now on every deploy or stop restarts the node.");
  }
  if (deps.some((d) => d.environment === "mainnet" && d.places_orders && !d.dry_run)) {
    items.push("A mainnet deployment comes back PAUSED after the restart, as after any restart: resume it on the Deploy page.");
  }
  items.push("The change is audited. Until the node reports the new engine, new deployments are refused.");
  return items;
}

export interface EngineDialogInput {
  info: EngineInfo;
  password: string;
  word: string;
  understood: boolean;
}

/** Whether the confirm button is enabled (the server checks everything again). */
export function engineDialogReady(i: EngineDialogInput): boolean {
  if (!i.info.can_switch || !i.understood) return false;
  if (i.info.password_required && i.password.length === 0) return false;
  return confirmWordMatches(i.word, i.info.confirm_word);
}

/** A short line for the refusal codes of PUT /api/settings/engine (the server message is the detail). */
export function engineErrorTitle(code: string): string | null {
  switch (code) {
    case "engine_switch_not_flat":
      return "The account is not flat.";
    case "engine_switch_too_many_deployments":
      return "Too many active deployments for the single engine.";
    case "engine_switch_multi_instrument":
      return "A deployment runs several coins.";
    case "engine_switch_in_progress":
      return "The node has not applied the previous switch yet.";
    case "engine_switch_confirmation_required":
      return "The word was not accepted.";
    case "engine_locked_by_env":
      return "The engine is locked by .env.";
    case "engine_switch_manifest_unusable":
      return "The deployment's manifest file could not be moved.";
    default:
      return null;
  }
}

export interface EngineBadgeInfo {
  label: string;
  kind: "ok" | "warn" | "bad" | undefined;
}

/** The badge on the Deploy page: the engine in force, and a switch in progress. */
export function engineBadge(engine: EngineId | undefined, info: EngineInfo | undefined | null): EngineBadgeInfo | null {
  const shown = info?.selected ?? engine;
  if (!shown) return null;
  if (info?.phase === "switching") return { label: `engine: ${shown} · switching…`, kind: "warn" };
  if (info?.phase === "node_error") return { label: `engine: ${shown} · node error`, kind: "bad" };
  return { label: `engine: ${shown}`, kind: shown === "multi" ? "ok" : undefined };
}
