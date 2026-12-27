// Patch D20: the real name and version of a Nautilus strategy id ("GraphStrategy-001" -> "SOL Momentum v7").
//
// Sources, best first:
//   1. the dashboard (`snapshot.strategies`): the node status lists, for every running deployment, its strategy id,
//      name and version; the dashboard also files them into each paper session when it records it, so they survive
//      restarts and a later rename or deletion of the strategy (`PaperSession.strategy_labels`);
//   2. the platform's active deployments (the same data the Deployments panel shows);
//   3. for paper sessions recorded before this patch only: the platform's deployment history, matched by strategy id
//      and time range. That is a best effort (the API keeps the newest 20 deployments), so it is labelled as such.
// Without any of them the raw id is shown.

import type { Deployment, DeploymentsResponse } from "./types.ts";

export interface StrategyLabel {
  name: string;
  version: number | null;
  deployment_id?: string;
  instrument_id?: string;
  /** Patch 3.2: the deployment's own name ("EMA v3 · BTCUSDT · fast=5"), told apart from a twin of the same strategy */
  deployment_label?: string;
  /** Patch 3.2: the input values the deployment runs with (hover) */
  inputs?: Record<string, number>;
  /** where the label was found; "history" is approximate */
  source?: "node" | "journal" | "deployments" | "history";
}

export type LabelMap = Record<string, StrategyLabel>;

/** The Nautilus strategy id the single engine runs its one deployment under. */
export const SINGLE_ENGINE_STRATEGY_ID = "GraphStrategy-001";
/** The single engine may run its strategy as -000 or -001 (the node numbers it by registration order). */
const SINGLE_ENGINE_ID_RE = /^GraphStrategy-\d{3}$/;

/** The label of an id; an id of the form GraphStrategy-NNN falls back to the single engine's label. */
export function resolveLabel(id: string, labels: LabelMap): StrategyLabel | undefined {
  return labels[id] ?? (SINGLE_ENGINE_ID_RE.test(id) ? labels[SINGLE_ENGINE_STRATEGY_ID] : undefined);
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** Labels as the dashboard sends them (unknown shapes give fewer labels, never an error). */
export function parseLabels(v: unknown, source: StrategyLabel["source"] = "node"): LabelMap {
  const out: LabelMap = {};
  if (!isObj(v)) return out;
  for (const [id, raw] of Object.entries(v)) {
    if (!isObj(raw) || typeof raw.name !== "string" || !raw.name.trim()) continue;
    out[id] = {
      name: raw.name,
      version: typeof raw.version === "number" && Number.isFinite(raw.version) ? raw.version : null,
      deployment_id: typeof raw.deployment_id === "string" ? raw.deployment_id : undefined,
      instrument_id: typeof raw.instrument_id === "string" ? raw.instrument_id : undefined,
      source,
    };
  }
  return out;
}

/** "SOL Momentum v7" (just the name when the version is unknown). */
export function labelText(label: StrategyLabel): string {
  if (label.deployment_label) return label.deployment_label; // Patch 3.2: tells two deployments of one strategy apart
  return label.version === null ? label.name : `${label.name} v${label.version}`;
}

/** The hover text: the raw id, and how the label was found when it is only approximate. */
export function labelTitle(id: string, label: StrategyLabel | undefined): string {
  if (!label) return id;
  const how = label.source === "history" ? " (matched from the deployment history: approximate)" : "";
  const inputs = label.inputs && Object.keys(label.inputs).length > 0 ? ` · inputs ${Object.entries(label.inputs).map(([k, v]) => `${k}=${v}`).join(" ")}` : "";
  return `${id}${label.deployment_id ? ` · deployment ${label.deployment_id}` : ""}${inputs}${how}`;
}

/** Merge label maps; the first map that knows an id wins. */
export function mergeLabels(...maps: (LabelMap | null | undefined)[]): LabelMap {
  const out: LabelMap = {};
  for (const m of maps) for (const [id, l] of Object.entries(m ?? {})) if (!(id in out)) out[id] = l;
  return out;
}

function fromDeployment(d: Deployment, source: StrategyLabel["source"]): StrategyLabel {
  return {
    name: d.strategy_name,
    version: typeof d.strategy_version === "number" ? d.strategy_version : null,
    deployment_id: d.id,
    instrument_id: d.instrument_id,
    ...(d.label ? { deployment_label: d.label } : {}),
    ...(d.inputs && Object.keys(d.inputs).length > 0 ? { inputs: d.inputs } : {}),
    source,
  };
}

/** The strategy ids a deployment row runs under (multi engine: one per instance; single engine: the positional one). */
function idsOf(d: Deployment, multi: boolean): string[] {
  if (!multi) return [SINGLE_ENGINE_STRATEGY_ID];
  const ids = new Set<string>();
  if (d.nautilus_strategy_id) ids.add(d.nautilus_strategy_id);
  for (const i of d.instances ?? []) if (i.nautilus_strategy_id) ids.add(i.nautilus_strategy_id);
  return [...ids];
}

/** Labels of the platform's ACTIVE deployments (the fallback while the dashboard sends none). */
export function labelsFromDeployments(res: DeploymentsResponse | null | undefined): LabelMap {
  const out: LabelMap = {};
  if (!res) return out;
  const multi = res.engine === "multi";
  const rows = res.active ?? (res.current ? [res.current] : []);
  for (const d of [...rows].reverse()) {
    // oldest first, so the newest deployment wins a shared id
    if (!d.strategy_name) continue;
    for (const id of idsOf(d, multi)) out[id] = fromDeployment(d, "deployments");
  }
  return out;
}

/**
 * Best-effort labels for a paper session recorded without any (before this patch): for each strategy id the newest
 * deployment of the platform's history that could have run under it and was running at some point of the session.
 */
export function historyLabels(ids: string[], window: { started_at: number; ended_at: number | null }, res: DeploymentsResponse | null | undefined): LabelMap {
  const out: LabelMap = {};
  if (!res || ids.length === 0) return out;
  const multi = res.engine === "multi";
  const seen = new Set<string>();
  const rows: Deployment[] = [];
  for (const d of [...(res.active ?? (res.current ? [res.current] : [])), ...(res.history ?? [])]) {
    if (!seen.has(d.id)) {
      seen.add(d.id);
      rows.push(d);
    }
  }
  const end = window.ended_at ?? Number.POSITIVE_INFINITY;
  const overlapping = rows.filter((d) => d.strategy_name && d.created_at <= end && (d.stopped_at === null || d.stopped_at === undefined || d.stopped_at >= window.started_at));
  for (const id of ids) {
    const matches = overlapping.filter((d) => idsOf(d, multi).includes(id) || (!multi && SINGLE_ENGINE_ID_RE.test(id)));
    if (matches.length === 0) continue;
    const newest = matches.reduce((a, b) => (b.created_at > a.created_at ? b : a));
    out[id] = fromDeployment(newest, "history");
  }
  return out;
}

/**
 * Patch 3.2: the dashboard's labels know the strategy name and version only; when the platform lists the deployment
 * behind a label (same deployment id) the label gains the deployment's own name and its input values, so two
 * deployments of one strategy read differently in the Monitor tables.
 */
export function withDeploymentLabels(labels: LabelMap, res: DeploymentsResponse | null | undefined): LabelMap {
  const rows = res?.active ?? (res?.current ? [res.current] : []);
  if (!res || rows.length === 0) return labels;
  const byId = new Map(rows.map((d) => [d.id, d]));
  const out: LabelMap = {};
  for (const [id, l] of Object.entries(labels)) {
    const d = l.deployment_id ? byId.get(l.deployment_id) : undefined;
    out[id] = d ? { ...l, ...(d.label ? { deployment_label: d.label } : {}), ...(d.inputs && Object.keys(d.inputs).length > 0 ? { inputs: d.inputs } : {}) } : l;
  }
  return out;
}

/** The labels to show for one earlier session: its own recorded ones, then the history for ids still unlabelled. */
export function sessionLabels(session: { strategies: string[]; started_at: number; ended_at: number | null; strategy_labels?: LabelMap }, res: DeploymentsResponse | null | undefined): LabelMap {
  const own = session.strategy_labels ?? {};
  const missing = session.strategies.filter((id) => !(id in own));
  return mergeLabels(own, historyLabels(missing, session, res));
}
