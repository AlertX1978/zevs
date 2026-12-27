"use client";

import { Alert, Badge } from "@/components/ui";
import { budgetText, deploymentAlerts, orderLimitsText, riskCapLabel, watchdogText } from "@/lib/isolation";
import type { Deployment, IsolationAlert } from "@/lib/types";

/** The bold lead of an alert by kind (Patch D45: `feed` = an other coin's stream is behind or silent). */
const ALERT_LABEL: Record<string, string> = { watchdog: "Slow strategy:", order_budget: "Order budget:", order_limits: "Size limit:", feed: "Other coin:" };

/**
 * Patch 3.3: what keeps one deployment from hurting the others, per instance (one coin = one strategy): its share of the
 * node's order rate, who enforces its per-order notional cap, how long its handlers take on the shared event loop, and
 * the alerts. Shown on the Deploy page and the Monitor's Deployments panel; renders nothing for an older node.
 */
export function IsolationInfo({ dep }: { dep: Deployment }) {
  const instances = (dep.instances ?? []).filter((i) => i.watchdog || i.order_budget || i.risk_cap || i.order_limits);
  if (instances.length === 0) return null;
  const many = (dep.instances?.length ?? 0) > 1;
  return (
    <ul style={{ margin: 0, paddingLeft: 0, listStyle: "none" }} className="col gap-4" data-testid="isolation-info">
      {instances.map((i) => {
        const cap = riskCapLabel(i.risk_cap);
        const w = i.watchdog;
        return (
          <li key={i.instrument_id} className="row wrap" style={{ fontSize: 12, gap: 10 }} data-testid="isolation-instance" data-instrument={i.instrument_id}>
            {many && <span className="mono">{i.instrument_id.split("-")[0]}</span>}
            {i.order_budget ? (
              <span data-testid="isolation-budget" title="Each order-placing deployment gets an equal share of the node's order rate (capped by its own limit). Only NEW orders count: exits are never dropped.">
                Budget: <span className="mono">{budgetText(i.order_budget)}</span>
              </span>
            ) : (
              <span className="dim" data-testid="isolation-budget">Budget: no orders</span>
            )}
            {i.risk_cap && (
              <span data-testid="isolation-riskcap" data-cap={i.risk_cap} title={i.risk_cap_note ?? undefined}>
                Risk cap: <Badge kind={cap.kind}>{cap.label}</Badge>
              </span>
            )}
            {w && (
              <span data-testid="isolation-watchdog" data-alert={w.alert ? "1" : "0"} title="Time spent in this strategy's handlers (on_bar, quotes, timers) on the node's shared event loop, last minute">
                Handlers: <span className="mono">{watchdogText(w)}</span>
              </span>
            )}
            {i.order_limits && (
              <span data-testid="isolation-limits" data-alert={i.order_limits.alert ? "1" : "0"} title="The node refuses an order that is bigger than the limits you set for this deployment.">
                Size limits: <span className="mono">{orderLimitsText(i.order_limits)}</span>
              </span>
            )}
            {w?.paused && <Badge kind="bad">new orders paused by the watchdog</Badge>}
          </li>
        );
      })}
    </ul>
  );
}

/** The alerts of one deployment as warnings (watchdog: slow handlers; budget: dropped orders). */
export function IsolationAlerts({ dep, testid = "isolation-alert", only }: { dep: Deployment; testid?: string; /** show only this kind (the single-deployment engine shows the other-coin alerts only) */ only?: IsolationAlert["kind"] | IsolationAlert["kind"][] }) {
  const kinds = only === undefined ? null : Array.isArray(only) ? only : [only];
  const alerts = deploymentAlerts(dep).filter((a) => !kinds || kinds.includes(a.kind));
  if (alerts.length === 0) return null;
  return (
    <>
      {alerts.map((a) => (
        <Alert key={`${a.kind}-${a.instrument_id}`} kind={a.kind === "kill_incomplete" ? "bad" : "warn"}>
          <span data-testid={testid} data-kind={a.kind} data-instrument={a.instrument_id}>
            {a.kind === "kill_incomplete" ? <b>{a.text}</b> : <><b>{ALERT_LABEL[a.kind] ?? "Alert:"}</b> {a.text}</>}
          </span>
        </Alert>
      ))}
    </>
  );
}
