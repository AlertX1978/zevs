// Patch 3.1: pure helpers for deployments of one strategy on several coins (multi engine): which coins a
// deployment uses, which requested coins are already taken, what N instances add up to, and how the
// overall / per-instance node states are labelled.

import type { Deployment, ExposureSummary } from "./types.ts";

/** The most strategy instances the node runs in total (all deployments together). */
export const MAX_INSTANCES = 20;

type CoinsOf = Pick<Deployment, "instrument_id" | "instruments">;

/** Every coin of a deployment; an older response (or a single-coin deployment) has just `instrument_id`. */
export function deploymentCoins(d: CoinsOf): string[] {
  return d.instruments && d.instruments.length > 0 ? d.instruments : [d.instrument_id];
}

/** How many strategy instances the active deployments use. */
export function instanceCount(active: CoinsOf[]): number {
  return active.reduce((n, d) => n + deploymentCoins(d).length, 0);
}

export interface CoinConflict {
  instrument_id: string;
  holder_id: string;
  holder_name: string | null;
  holder_version: number | null;
}

type Holder = Pick<Deployment, "id" | "instrument_id" | "instruments" | "strategy_name" | "strategy_version">;

/** The requested coins that an active deployment already uses (a coin has ONE deployment, dry runs included). */
export function coinConflicts(coins: string[], active: Holder[]): CoinConflict[] {
  const out: CoinConflict[] = [];
  for (const coin of coins) {
    const holder = active.find((d) => deploymentCoins(d).includes(coin));
    if (holder) out.push({ instrument_id: coin, holder_id: holder.id, holder_name: holder.strategy_name ?? null, holder_version: holder.strategy_version ?? null });
  }
  return out;
}

/** The 409 `instrument_in_use` payload of the API (`conflicts: [{instrument_id, holder}]`) as conflicts. */
export function conflictsFromPayload(payload: Record<string, unknown>): CoinConflict[] {
  const list = Array.isArray(payload.conflicts) ? payload.conflicts : payload.instrument_id && payload.holder ? [{ instrument_id: payload.instrument_id, holder: payload.holder }] : [];
  const out: CoinConflict[] = [];
  for (const c of list as { instrument_id?: unknown; holder?: Partial<Deployment> | null }[]) {
    if (typeof c?.instrument_id !== "string") continue;
    out.push({
      instrument_id: c.instrument_id,
      holder_id: typeof c.holder?.id === "string" ? c.holder.id : "",
      holder_name: typeof c.holder?.strategy_name === "string" ? c.holder.strategy_name : null,
      holder_version: typeof c.holder?.strategy_version === "number" ? c.holder.strategy_version : null,
    });
  }
  return out;
}

/** `ETHUSDT-LINEAR.BYBIT: deployment aaaaaaaa (EMA v1)` */
export function describeConflict(c: CoinConflict): string {
  const who = c.holder_id ? `deployment ${c.holder_id.slice(0, 8)}` : "another deployment";
  const what = c.holder_name ? ` (${c.holder_name}${c.holder_version !== null ? ` v${c.holder_version}` : ""})` : "";
  return `${c.instrument_id}: ${who}${what}`;
}

/** Why the cap of instances is exceeded, or null. */
export function capProblem(active: CoinsOf[], requested: number): string | null {
  const used = instanceCount(active);
  if (used + requested <= MAX_INSTANCES) return null;
  return `${used} strategy instance${used === 1 ? " is" : "s are"} already active and this request adds ${requested}; the node runs at most ${MAX_INSTANCES} in total. Stop a deployment first.`;
}

function pct(v: number): string {
  return `${Number(v.toFixed(2))}%`;
}

function money(v: number): string {
  return v.toLocaleString("en-US", { maximumFractionDigits: 0 });
}

/**
 * "N coins × <size each> per order; <total> per order across all coins". Sizing (% of equity × leverage)
 * applies to EACH instance, so N coins add up N times. The percent figures are PER ORDER: a strategy
 * that adds to a position can go beyond them, so the text never calls them an upper limit. A
 * fixed-quantity size is the same number of coins on every instrument, so its notional differs per coin.
 * Uses the API's figures when it has them, a generic sentence otherwise.
 */
export function exposureText(count: number, exposure?: Partial<ExposureSummary> | null): string {
  const e = exposure ?? {};
  const each = e.per_instance_percent != null ? `${pct(e.per_instance_percent)} of equity per order` : "the strategy's size per order";
  const total =
    e.total_percent != null ? `${pct(e.total_percent)} of equity per order across all coins` : `${count}× the size of one coin per order across all coins`;
  const parts = [`${count} coins × ${each} each; ${total} (a strategy that adds to a position can go beyond this).`];
  const known = (e.per_instrument ?? []).filter((p) => p.notional != null);
  if (e.has_fixed_qty) {
    parts.push(
      "A fixed quantity is the same number of coins on every instrument, so its notional differs per coin" +
        (known.length > 0 ? `: ${known.map((p) => `${p.instrument_id.split("-")[0]} ${money(p.notional as number)} USDT`).join(", ")}` : "") +
        ".",
    );
  }
  if (e.total_notional != null) parts.push(`About ${money(e.total_notional)} USDT notional if every coin enters once.`);
  else if (e.has_fixed_qty || (e.per_instrument ?? []).length > 0) parts.push("The total notional is unknown (a price is missing).");
  if (e.total_max_order_notional != null) {
    parts.push(`Each order is capped at ${money(e.max_order_notional ?? 0)} USDT (${money(e.total_max_order_notional)} USDT if every coin orders at once).`);
  }
  return parts.join(" ");
}

export type StateKind = "ok" | "bad" | "warn" | "info" | undefined;

/** A node state of one instance (or of a single-coin deployment) as a badge. */
export function instanceState(state: string | null | undefined): { label: string; kind: StateKind } {
  switch (state) {
    case "loaded":
      return { label: "running", kind: "ok" };
    case "error":
      return { label: "error", kind: "bad" };
    case "paused_restart":
      return { label: "PAUSED", kind: "bad" };
    case "needs_restart":
      return { label: "node restarts once", kind: "warn" };
    case "loading":
      return { label: "starting", kind: "warn" };
    case null:
    case undefined:
      return { label: "waiting", kind: "warn" };
    default:
      return { label: state, kind: "warn" };
  }
}

/** The overall state of a deployment: `deployment_state` of the API, else derived from `node_state`. */
export function overallState(d: Pick<Deployment, "deployment_state" | "node_state" | "instances">): { label: string; kind: StateKind; degraded: boolean } {
  const s = d.deployment_state ?? (d.node_state === "loaded" ? "running" : d.node_state);
  if (s === "degraded") {
    const total = d.instances?.length ?? 0;
    const up = d.instances?.filter((i) => i.state === "loaded").length ?? 0;
    return { label: total ? `degraded ${up}/${total}` : "degraded", kind: "warn", degraded: true };
  }
  if (s === "running") return { label: "running", kind: "ok", degraded: false };
  if (s === "error") return { label: "refused", kind: "bad", degraded: false };
  const base = instanceState(s);
  return { ...base, degraded: false };
}
