// Patch 3.3: pure helpers for the isolation numbers of several deployments (multi engine): the order budget, the
// risk-cap status, the handler watchdog, the alerts and the kill report. The panels only format what these return.

import type { Deployment, IsolationAlert, KillInstanceReport, KillResponse, KillStep, OrderBudgetStatus, OrderLimitsStatus, WatchdogStatus } from "./types.ts";

/** `0.2` -> "0.2", `12.34` -> "12.3", `1500` -> "1500", `null` -> "—". */
export function fmtMs(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  if (v >= 100) return String(Math.round(v));
  if (v >= 10) return v.toFixed(1);
  return v.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}

/** "p50 1.2 · p99 4.5 · max 12 ms" (the last minute of handler calls); "no calls yet" before any. */
export function watchdogText(w: WatchdogStatus | null | undefined): string {
  if (!w) return "—";
  if (!w.calls) return "no calls yet";
  return `p50 ${fmtMs(w.p50_ms)} · p99 ${fmtMs(w.p99_ms)} · max ${fmtMs(w.max_ms)} ms`;
}

/** "5 new orders/s" and, when the node rate is shared, where the number comes from. */
export function budgetText(b: OrderBudgetStatus | null | undefined): string {
  if (!b) return "—";
  const rate = Number.isInteger(b.rate_per_sec) ? String(b.rate_per_sec) : b.rate_per_sec.toFixed(1);
  const share = b.share_per_sec;
  const own = b.own_rate_per_sec;
  const bounded = share !== undefined && own !== undefined && share < own;
  const where = bounded ? ` (its share of the node's ${b.node_rate_per_sec ?? "?"}/s)` : own !== undefined ? " (its own limit)" : "";
  return `${rate} new orders/s${where}`;
}

/** Patch D63: "order max 100, position max 0.02 (checked by the node, 3 refused)". */
export function orderLimitsText(l: OrderLimitsStatus | null | undefined): string {
  if (!l) return "—";
  const num = (v: number | null | undefined) => (v === null || v === undefined || !Number.isFinite(v) ? "not set" : String(v));
  const refused =
    l.denied_total ??
    (l.denied_notional ?? 0) + (l.denied_position ?? 0) + (l.denied_price_unknown ?? 0) + (l.denied_unreadable ?? 0) + (l.denied_other_instrument ?? 0);
  const who = l.enforced_by === "node" || l.enforced_by === undefined ? "checked by the node" : `checked by ${l.enforced_by}`;
  return `order max ${num(l.max_order_notional)}, position max ${num(l.max_position_qty)} (${who}, ${refused} refused)`;
}

/** Patch D63: whether a node says (in its status `capabilities`) that it checks the size limits of every deployment itself. */
export function nodeChecksSize(capabilities: string[] | null | undefined): boolean {
  return Array.isArray(capabilities) && capabilities.includes("order_limits");
}

/** The sentence of the limits step: only claims the node's own check when the target node says it has one. */
export function limitsEnforcedText(checksSize: boolean): string {
  return checksSize
    ? "The node itself refuses any order above them, and the generated code checks them too."
    : "They are enforced inside the generated code; order notional and submit rate also by the node's risk engine.";
}

export type CapKind = "ok" | "warn" | "bad";

/** The risk-cap status the node reports: who enforces the per-order notional limit of this coin. */
export function riskCapLabel(code: string | null | undefined): { label: string; kind: CapKind | undefined; short: string } {
  switch (code) {
    case "engine+code":
      return { label: "engine + code cap", kind: "ok", short: "engine+code" };
    case "code-only":
      return { label: "code cap only", kind: "warn", short: "code-only" };
    case "engine-cap-lower":
      return { label: "engine cap LOWER", kind: "bad", short: "engine-cap-lower" };
    default:
      return { label: code ?? "—", kind: undefined, short: code ?? "—" };
  }
}

/** The alert kinds shown on either engine (a stalled other coin). */
export const ALWAYS_SHOWN_ALERTS: IsolationAlert["kind"][] = ["feed"];

/** The alerts of a deployment: the API's list, or (an older API) rebuilt from its instances. */
export function deploymentAlerts(d: Pick<Deployment, "alerts" | "instances">): IsolationAlert[] {
  if (d.alerts) return d.alerts;
  const out: IsolationAlert[] = [];
  for (const i of d.instances ?? []) {
    if (i.watchdog?.alert) out.push({ kind: "watchdog", instrument_id: i.instrument_id, text: i.watchdog.alert });
    if (i.order_budget?.alert) out.push({ kind: "order_budget", instrument_id: i.instrument_id, text: i.order_budget.alert });
    if (i.order_limits?.alert) out.push({ kind: "order_limits", instrument_id: i.instrument_id, text: i.order_limits.alert });
    if (i.feeds?.alert) out.push({ kind: "feed", instrument_id: i.instrument_id, text: i.feeds.alert });
    if (i.kill?.state === "incomplete") out.push({ kind: "kill_incomplete", instrument_id: i.instrument_id, text: i.kill.alert ?? "KILL INCOMPLETE: positions are still open: close them on Bybit, then Stop this deployment" });
  }
  return out;
}

/** Whether the Kill button is offered: the multi engine only, for an active deployment the node still runs. */
export function canKill(d: Pick<Deployment, "state" | "node_state" | "deployment_state">, multi: boolean): boolean {
  if (!multi || d.state !== "active") return false;
  const done = ["killed", "kill_incomplete"]; // already killed, or the kill is still working on it (Stop is the way out)
  return !done.includes(d.node_state ?? "") && !done.includes(d.deployment_state ?? "");
}

const STEP_LABEL: Record<string, string> = {
  disable_new_orders: "New orders switched off",
  start_exit: "Exit started",
  cancel_orders: "Open orders cancelled",
  close_positions: "Positions closed",
  remove_strategy: "Strategy stopped and removed",
  cleanup_orders: "Leftover orders cancelled",
  note: "Note",
};

/** One line per step of a kill report: "Open orders cancelled: 2 of 2". */
export function stepLine(s: KillStep): string {
  const label = STEP_LABEL[s.step] ?? s.step;
  if (s.step === "cancel_orders") return `${label}: ${s.cancelled ?? 0} of ${s.opened ?? 0}${s.remaining ? ` (${s.remaining} still open)` : ""}`;
  if (s.step === "close_positions") return `${label}: ${s.closed ?? 0} of ${s.opened ?? 0}${s.remaining ? ` (${s.remaining} still open)` : ""}`;
  if (s.step === "cleanup_orders") return `${label}: ${s.cancel_requests ?? 0} cancel request(s)`;
  return s.detail ? `${label}: ${s.detail}` : label;
}

/** "2 orders cancelled · 1 position closed · 0 positions left" */
export function killSummary(r: Pick<KillResponse, "orders_cancelled" | "positions_closed" | "positions_remaining" | "orders_remaining">): string {
  const orders = r.orders_cancelled ?? 0;
  const closed = r.positions_closed ?? 0;
  const left = (r.positions_remaining ?? 0) + (r.orders_remaining ?? 0);
  return `${orders} order${orders === 1 ? "" : "s"} cancelled · ${closed} position${closed === 1 ? "" : "s"} closed · ${left === 0 ? "nothing left open" : `${left} left open`}`;
}

/** The per-instance reports of a KillResponse as a flat list (the single-instance case included). */
export function killInstances(r: KillResponse): { instrument_id: string; ok: boolean; steps: KillStep[]; errors: string[] }[] {
  return (r.instances ?? []).map((i) => {
    const k: KillInstanceReport | null | undefined = i.kill;
    return {
      instrument_id: i.instrument_id,
      ok: i.ok ?? k?.ok ?? false,
      steps: i.steps ?? k?.steps ?? [],
      errors: i.errors ?? k?.errors ?? [],
    };
  });
}
