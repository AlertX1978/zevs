"use client";

import Link from "next/link";
import { useState } from "react";
import { KillDialog, StopAllDialog, StopDialog, isPaused, resumeDeployment } from "@/components/DeploymentDialogs";
import { IsolationAlerts, IsolationInfo } from "@/components/IsolationInfo";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { Alert, Badge, EnvBadge, Panel } from "@/components/ui";
import { deploymentLabel, deploymentPnl, groupByStrategy, inputsLine, pnlText } from "@/lib/deployments";
import type { MonPosition } from "@/lib/monitor";
import { ALWAYS_SHOWN_ALERTS, canKill, killSummary } from "@/lib/isolation";
import { canCompare, compareHref } from "@/lib/comparison";
import { deploymentCoins, instanceState, overallState } from "@/lib/multi-instrument";
import { deploymentFeedsText, feedGapText, startWaits } from "@/lib/feeds";
import type { PanelScope } from "@/lib/monitor-filter";
import { nodeView, stopAllLabel, twoNodeState } from "@/lib/two-nodes";
import type { Deployment, KillResponse, NodeId, StopResponse } from "@/lib/types";

function modeOf(d: Deployment): { label: string; kind: "bad" | "warn" | "info" } {
  if (d.flatten_only) return { label: "flatten-only", kind: "warn" };
  if (d.dry_run) return { label: "dry-run", kind: "info" };
  if (!d.places_orders) return { label: "log-only", kind: "info" };
  return { label: "orders", kind: "bad" };
}

function stateOf(d: Deployment): { label: string; kind?: "ok" | "bad" | "warn" } {
  if (isPaused(d)) return { label: "PAUSED", kind: "bad" };
  if ((d.deployment_state ?? d.node_state) === "degraded") return { label: overallState(d).label, kind: "warn" }; // Patch 3.1
  switch (d.node_state) {
    case "loaded":
      return { label: "running", kind: "ok" };
    case "error":
      return { label: "refused", kind: "bad" };
    case "needs_restart":
      return { label: "node restarts once", kind: "warn" };
    case "kill_incomplete":
      return { label: "KILL INCOMPLETE", kind: "bad" }; // Patch 3.3: positions are still open; Stop ends it
    case "loading":
      return { label: "starting", kind: "warn" };
    default:
      return { label: d.node_state ?? "waiting", kind: "warn" };
  }
}

/**
 * The Monitor's list of active deployments (Patch 3.0) with the per-deployment actions. Everything
 * else on the Monitor stays read-only; stop and flatten open the same confirmation dialogs as the Deploy page (no typed text),
 * resume is one click. Patch 3.3 adds the isolation numbers of each deployment (order budget, risk-cap
 * status, handler timing, alerts) and the Kill button: the emergency stop of one deployment.
 * Patch 4.4: `visible` is the Monitor's strategy / coin filter, and `realizedOf` the realized P&L of a deployment (from the
 * per-strategy P&L table; null = unknown, which shows "—").
 */
export function DeploymentsPanel({ node = "demo", positions = null, visible, realizedOf, showEmpty = false, scope = "account" }: { node?: NodeId; positions?: MonPosition[] | null; visible?: (d: Deployment) => boolean; realizedOf?: (d: Deployment) => string | null; showEmpty?: boolean; scope?: PanelScope }) {
  const { deployments: everything, settings, refresh, ready } = usePlatformStatus();
  const toast = useToast();
  // Patch D62b: this panel shows the deployments of the node whose Monitor is open
  const deployments = nodeView(everything, node);
  const twoNodes = twoNodeState(everything, settings).twoNodes;
  const [stopAll, setStopAll] = useState(false);
  const [dialog, setDialog] = useState<{ kind: "stop" | "flatten" | "kill"; dep: Deployment } | null>(null);
  const [last, setLast] = useState<StopResponse | null>(null);
  const [killed, setKilled] = useState<{ dep: Deployment; report: KillResponse } | null>(null);
  const all = deployments?.active ?? (deployments?.current ? [deployments.current] : []);
  const list = visible ? all.filter(visible) : all;
  const multi = deployments?.engine === "multi";
  // Patch 3.2: the deployments of one strategy sit together (the same strategy can run several times with other inputs)
  const groups = groupByStrategy(list);
  const note = deployments?.migration_note;
  const warnings = last?.engine_warnings ?? [];
  // what this node runs that is in no list: then the panel never says that nothing runs
  const unlisted = (everything?.unlisted ?? []).filter((u) => (u.node ?? "demo") === node).length;
  // without the list nothing is known about what runs, so the panel does not say that nothing does
  if (!everything) {
    return showEmpty ? (
      <Panel title="Deployments" flush collapsible="deployments">
        <div className="empty" data-testid="monitor-deployments-unknown">{ready ? "The list of deployments could not be read, so this page does not know what runs." : "Loading the deployments…"}</div>
      </Panel>
    ) : null;
  }
  if (!deployments || (all.length === 0 && unlisted === 0 && !note && warnings.length === 0 && !dialog && !killed)) {
    // Patch 5.4: a Deployments panel that is part of a layout says so instead of vanishing
    return showEmpty ? (
      <Panel title="Deployments (0)" flush collapsible="deployments">
        <div className="empty" data-testid="monitor-deployments-empty">No deployment is running. Start one from the Deploy page.</div>
      </Panel>
    ) : null;
  }
  // Patch D45: an other coin's stalled stream is an alert on either engine; the multi engine's other alerts stay multi only
  const hasFeedAlert = (d: Deployment) => (d.alerts ?? []).some((a) => ALWAYS_SHOWN_ALERTS.includes(a.kind)) || (d.instances ?? []).some((i) => i.feeds?.alert);
  const alerting = list.filter((d) => (multi ? (d.alerts?.length ?? 0) > 0 || (d.instances ?? []).some((i) => i.watchdog?.alert || i.order_budget?.alert || i.order_limits?.alert || i.kill?.state === "incomplete") : false) || hasFeedAlert(d));
  return (
    <>
      {note && (
        <Alert kind="warn"><span data-testid="monitor-migration-note"><b>Deployment engine:</b> {note}</span></Alert>
      )}
      {warnings.map((w) => (
        <Alert key={w} kind="warn"><span data-testid="monitor-engine-warning">{w}</span></Alert>
      ))}
      {alerting.map((d) => (
        <div key={`alerts-${d.id}`} data-testid="monitor-isolation-alerts" data-deployment-id={d.id}>
          <IsolationAlerts dep={d} testid="monitor-isolation-alert" only={multi ? undefined : ALWAYS_SHOWN_ALERTS} />
        </div>
      ))}
      {killed && (
        <Alert kind={killed.report.ok ? "ok" : "bad"}>
          <span data-testid="monitor-last-kill">
            <b>Killed {deploymentLabel(killed.dep)}:</b> {killSummary(killed.report)}
            {(killed.report.errors ?? []).map((e) => <div key={e}>{e}</div>)}
          </span>
          <button className="btn sm" style={{ marginLeft: 8 }} onClick={() => setKilled(null)}>Dismiss</button>
        </Alert>
      )}
      {all.length === 0 && unlisted > 0 && (
        <Panel title="Deployments (0)" flush collapsible="deployments">
          <div className="empty" data-testid="monitor-deployments-empty">The node runs a strategy that is not in this list. Open the <Link href="/deploy">Deploy page</Link> to see it and stop it.</div>
        </Panel>
      )}
      {all.length > 0 && (
      <Panel title={scope === "strategy" ? `Deployments (${list.length})` : list.length === all.length ? `Deployments (${list.length})` : `Deployments (${list.length} of ${all.length}, filtered)`} flush collapsible="deployments">
        <div data-testid="monitor-deployments">
        <div className="tbl-wrap has-acts">
          <table className="tbl stack">
            <thead>
              <tr>
                <th>Instrument</th>
                <th>Deployment</th>
                <th>Inputs</th>
                <th>Env</th>
                <th>Mode</th>
                <th>Node</th>
                {multi && <th>Node strategy id</th>}
                {multi && <th className="num" title="Realized P&L of the closed positions of this deployment in the current session (from the per-strategy P&L table below)">Realized</th>}
                {multi && <th className="num" title="Unrealized P&L of the open positions of this deployment">uPnL</th>}
                <th className="acts" />
              </tr>
            </thead>
            <tbody>
              {groups.flatMap((g) => [
                multi ? (
                  <tr key={`g-${g.strategy_id}`} data-testid="monitor-strategy-group" data-strategy-id={g.strategy_id}>
                    <td colSpan={10} className="dim" style={{ fontSize: 11.5, textTransform: "uppercase", letterSpacing: ".04em" }}>
                      {g.name} · {g.deployments.length} deployment{g.deployments.length === 1 ? "" : "s"}
                    </td>
                  </tr>
                ) : null,
                ...g.deployments.map((d) => {
                const mode = modeOf(d);
                const state = stateOf(d);
                const coins = deploymentCoins(d);
                return [
                  <tr key={d.id} data-testid="monitor-deployment" data-deployment-id={d.id}>
                    <td className="mono">
                      {coins.length > 1 ? <span data-testid="monitor-coin-count">{coins.length} coins</span> : d.instrument_id}
                      {/* the row says here too what it is (two nodes: demo or real money), whether it sends orders and whether it runs:
                          the Env, Mode and Node columns can be under the sticky buttons */}
                      <div className="dep-node">
                        {twoNodes && <span data-testid="monitor-deployment-node"><EnvBadge env={d.environment} /></span>}
                        <span data-testid="monitor-deployment-mode"><Badge kind={mode.kind}>{mode.label}</Badge></span>
                        <span data-testid="monitor-deployment-state" title={d.node_error ?? undefined}><Badge kind={state.kind}>{state.label}</Badge></span>
                      </div>
                      {deploymentFeedsText(d.feeds) && (
                        <div className="dim" style={{ fontSize: 11 }} data-testid="monitor-feeds" title="Other coins the strategy reads (not traded)">
                          + {deploymentFeedsText(d.feeds)}
                        </div>
                      )}
                      {startWaits(d.instances).map((t, k) => (
                        <div key={`wait-${k}`} className="dim" style={{ fontSize: 11 }} data-testid="monitor-start-wait" role="status">
                          {t}
                        </div>
                      ))}
                      {(d.instances ?? []).filter((i) => feedGapText(i.feeds)).map((i) => (
                        <div key={i.instrument_id} className="dim" style={{ fontSize: 11, color: "var(--short)" }} data-testid="monitor-feed-gap" role="status" title="Bars of the other coins missing from the history this strategy started with">
                          {feedGapText(i.feeds)}
                        </div>
                      ))}
                      {coins.length > 1 && d.instances && d.instances.length > 0 && (
                        <ul style={{ margin: "4px 0 0", paddingLeft: 0, listStyle: "none" }} data-testid="monitor-instances">
                          {d.instances.map((i) => {
                            const st = instanceState(i.state);
                            return (
                              <li key={i.instrument_id} data-testid="monitor-instance" data-instrument={i.instrument_id} data-state={i.state ?? ""} title={i.error ?? undefined}>
                                {i.instrument_id} <Badge kind={st.kind}>{st.label}</Badge>
                                {multi && <span className="dim"> {i.nautilus_strategy_id}</span>}
                              </li>
                            );
                          })}
                        </ul>
                      )}
                    </td>
                    <td>
                      <span data-testid="monitor-deployment-label" title={`${d.strategy_name} v${d.strategy_version} · deployment ${d.id}`}>{deploymentLabel(d)}</span>
                    </td>
                    <td data-label="Inputs" className="mono dim" data-testid="monitor-deployment-inputs" title={inputsLine(d.inputs)}>{d.inputs && Object.keys(d.inputs).length > 0 ? inputsLine(d.inputs) : "—"}</td>
                    <td data-label="Env"><EnvBadge env={d.environment} /></td>
                    <td data-label="Mode"><Badge kind={mode.kind}>{mode.label}</Badge></td>
                    <td data-label="Node" title={d.node_error ?? undefined}><Badge kind={state.kind}>{state.label}</Badge></td>
                    {multi && <td data-label="Node strategy id" className="mono dim">{coins.length > 1 ? `${coins.length} strategy ids` : (d.nautilus_strategy_id ?? "—")}</td>}
                    {multi && <td data-label="Realized" className="num mono" data-testid="monitor-deployment-realized">{realizedOf ? (realizedOf(d) ?? "—") : "—"}</td>}
                    {multi && <td data-label="uPnL" className="num mono" data-testid="monitor-deployment-pnl">{positions === null ? "—" : pnlText(deploymentPnl(d, positions))}</td>}
                    <td className="acts">
                      <span className="row gap-4">
                        {isPaused(d) && <button className="btn sm danger" onClick={() => void resumeDeployment(toast, d, multi).then((ok) => ok && refresh())}>Resume</button>}
                        <button className="btn sm danger" onClick={() => setDialog({ kind: "stop", dep: d })}>Stop…</button>
                        {d.places_orders && !d.dry_run && !d.flatten_only && (
                          <button className="btn sm danger" onClick={() => setDialog({ kind: "flatten", dep: d })}>Stop &amp; flatten…</button>
                        )}
                        {canCompare(d) && (
                          <Link className="btn sm" data-testid="monitor-compare" href={compareHref(d.id)} title="Replay this deployment in a Realistic backtest and compare its trades with the live ones">Compare with backtest</Link>
                        )}
                        {canKill(d, multi) && (
                          <button className="btn sm danger" data-testid="monitor-kill" title="Emergency stop of THIS deployment: no new orders, cancel its orders, close its positions with market orders, remove the strategy." onClick={() => setDialog({ kind: "kill", dep: d })}>Kill…</button>
                        )}
                      </span>
                    </td>
                  </tr>,
                  multi && (d.instances ?? []).some((i) => i.watchdog || i.order_budget || i.risk_cap || i.order_limits) ? (
                    <tr key={`${d.id}-iso`} data-testid="monitor-deployment-isolation" data-deployment-id={d.id}>
                      <td colSpan={10} style={{ paddingTop: 0 }}><IsolationInfo dep={d} /></td>
                    </tr>
                  ) : null,
                ];
              }),
              ])}
            </tbody>
          </table>
        </div>
        {list.length === 0 && <div className="empty" data-testid="monitor-deployments-none">No deployment matches the filter.</div>}
        {twoNodes && all.length > 0 && scope === "account" && (
          <div className="row" style={{ padding: "6px 14px" }}>
            <button className="btn sm danger" data-testid="monitor-stop-all" data-node={node} onClick={() => setStopAll(true)}>{stopAllLabel(node, all.length)}…</button>
          </div>
        )}
        <div className="dim" style={{ padding: "6px 14px", fontSize: 11.5 }}>
          {last ? <>{last.flattening ? "Flatten-only deployment published." : "Stopped."} </> : null}
          Deploying and the full details are on the <Link href="/deploy">Deploy page</Link>.
        </div>
        </div>
      </Panel>
      )}
      {stopAll && (
        <StopAllDialog
          node={node}
          count={all.length}
          onClose={() => setStopAll(false)}
          onDone={(r) => {
            setStopAll(false);
            setLast(r);
            refresh();
          }}
        />
      )}
      {dialog?.kind === "kill" && (
        <KillDialog
          cur={dialog.dep}
          onClose={() => setDialog(null)}
          onDone={(report) => {
            const dep = dialog.dep;
            setDialog(null);
            setKilled({ dep, report });
            refresh();
          }}
        />
      )}
      {dialog && dialog.kind !== "kill" && (
        <StopDialog
          cur={dialog.dep}
          flatten={dialog.kind === "flatten"}
          multi={multi}
          onClose={() => setDialog(null)}
          onDone={(r) => {
            setDialog(null);
            setLast(r);
            refresh();
          }}
        />
      )}
    </>
  );
}
