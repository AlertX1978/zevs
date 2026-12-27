"use client";

import { useState } from "react";
import { ApiError, api } from "@/lib/api";
import { seg } from "@/lib/ids";
import { deploymentCoins } from "@/lib/multi-instrument";
import { useToast } from "@/components/Providers";
import { Alert, ConfirmDialog, EnvBadge, Modal } from "@/components/ui";
import { killInstances, killSummary, stepLine } from "@/lib/isolation";
import { nodeLabel, stopAllBody, twoNodeRefusal } from "@/lib/two-nodes";
import type { Deployment, KillResponse, NodeId, StopResponse } from "@/lib/types";

/** Patch D62b: the refusals of the second node are shown in plain words (the API's own text may name a host command). */
function shown(e: unknown): unknown {
  const r = e instanceof ApiError ? twoNodeRefusal(e) : null;
  return r ? new Error(r.message.replace("Nothing was deployed.", "Nothing was changed.")) : e;
}

/**
 * Stop (or stop & flatten) ONE deployment by id. The per-id endpoint works for both engines: the multi
 * engine removes just that strategy without restarting the node, the single engine ignores the id and
 * stops its only deployment.
 */
export function StopDialog({ cur, flatten, multi, onClose, onDone }: { cur: Deployment; flatten: boolean; multi: boolean; onClose: () => void; onDone: (r: StopResponse) => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const coins = deploymentCoins(cur); // Patch 3.1: stop / flatten act on every instance of the deployment
  const many = coins.length > 1;
  async function go() {
    setBusy(true);
    try {
      const r = await api.post<StopResponse>(`/deployments/${seg(cur.id)}/stop`, {
        reason: flatten ? "operator: stop & flatten" : "operator: stop",
        flatten,
      });
      toast.success(flatten ? "Flatten-only deployment published" : multi ? "Deployment stopped" : "Stop manifest published");
      onDone(r);
    } catch (e) {
      toast.error(shown(e), flatten ? "Flatten failed" : "Stop failed");
      setBusy(false);
    }
  }
  return (
    <ConfirmDialog
      title={flatten ? "Stop & flatten" : "Stop deployment"}
      danger
      confirmLabel={flatten ? "Flatten positions now" : "Stop strategy"}
      busy={busy}
      onClose={onClose}
      onConfirm={go}
    >
      <div className="col gap-12">
        <div className="row">
          <EnvBadge env={cur.environment} />
          <strong>{cur.strategy_name} v{cur.strategy_version}</strong>
          <span className="mono dim">{many ? `${coins.length} coins: ${coins.join(", ")}` : cur.instrument_id}</span>
        </div>
        {flatten ? (
          <Alert kind="warn">
            The strategy is redeployed in <b>flatten-only mode</b>: it closes open positions with chunked reduce-only market orders and enters nothing.
            {cur.environment === "mainnet" ? " On MAINNET this places REAL orders." : ""} Call Stop again once the account is flat.
            {many ? <> <b data-testid="all-instances-note">All {coins.length} instances</b> of this deployment are redeployed flatten-only.</> : null}
            {multi ? " The node swaps this one strategy without restarting; the other deployments keep running." : ""}
          </Alert>
        ) : multi ? (
          <Alert kind="warn">
            The node removes <b>this strategy only</b>{many ? <> (<b data-testid="all-instances-note">all {coins.length} instances</b> of this deployment)</> : null} (no node restart; the other deployments keep running). It will <b>not</b> close positions: any open position on {many ? "these coins" : cur.instrument_id} stays open and unprotected.
          </Alert>
        ) : (
          <Alert kind="warn">
            The node restarts <b>without</b> the strategy (data/account only). It will <b>not</b> close positions: any open position stays open and unprotected.
          </Alert>
        )}
      </div>
    </ConfirmDialog>
  );
}

/**
 * Patch D62b: stop EVERY deployment of ONE node. The body always names the node, so the other node's deployments are never
 * touched; the dialog says which node it is. It never closes positions (that is "Stop & flatten" of one deployment).
 */
export function StopAllDialog({ node, count, onClose, onDone }: { node: NodeId; count: number; onClose: () => void; onDone: (r: StopResponse) => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const mainnet = node === "mainnet";
  async function go() {
    setBusy(true);
    try {
      const r = await api.post<StopResponse>("/deployments/stop", stopAllBody(node));
      toast.success(`${nodeLabel(node)}: ${r.count ?? count} deployment${(r.count ?? count) === 1 ? "" : "s"} stopped`);
      onDone(r);
    } catch (e) {
      toast.error(shown(e), "Stop all failed");
      setBusy(false);
    }
  }
  return (
    <ConfirmDialog title={`Stop all ${mainnet ? "mainnet" : "demo"} deployments`} danger confirmLabel={`Stop all ${mainnet ? "mainnet" : "demo"} deployments`} busy={busy} onClose={onClose} onConfirm={go}>
      <div className="col gap-12" data-testid="stop-all-dialog" data-node={node}>
        <div className="row">
          <EnvBadge env={mainnet ? "mainnet" : "demo"} paper={!mainnet} />
          <strong>{nodeLabel(node)}</strong>
          <span className="dim">{count} deployment{count === 1 ? "" : "s"}</span>
        </div>
        <Alert kind="warn">
          This stops every deployment of the <b>{mainnet ? "mainnet" : "demo"} node</b> only. The {mainnet ? "demo" : "mainnet"} node keeps running. It does <b>not</b> close positions: any open position stays open{mainnet ? " on the exchange, unprotected" : ""}. To close them, use Stop &amp; flatten on each deployment first.
        </Alert>
      </div>
    </ConfirmDialog>
  );
}

/**
 * Patch D63: resume ONE deployment that an older node paused after a restart. One click, nothing typed and no dialog: the
 * request carries no phrase. Returns true when the API took it.
 */
export async function resumeDeployment(toast: ReturnType<typeof useToast>, cur: Deployment, multi: boolean): Promise<boolean> {
  try {
    await api.post(`/deployments/${seg(cur.id)}/resume`, {});
    toast.success(multi ? "Resume published — the node arms this strategy without restarting" : "Resume published — the node arms the strategy after restarting");
    return true;
  } catch (e) {
    toast.error(shown(e), "Resume failed");
    return false;
  }
}

/** Whether a deployment waits for an individual resume (an older node paused it after a restart). */
export function isPaused(d: Deployment): boolean {
  return !!d.paused_restart || d.node_state === "paused_restart";
}

/**
 * Patch 3.3: the KILL switch of ONE deployment (multi engine). The emergency path: it switches the deployment's new orders
 * off, cancels its open orders, closes its positions with reduce-only market orders and stops and removes the strategy; the
 * other deployments keep running. It only reduces risk, so it asks for nothing more, on mainnet either. Different
 * from "Stop" (leaves positions and orders to the strategy's own on_stop) and from "Stop & flatten" (a flatten-only strategy
 * closes the positions at its own pace and stays until stopped). The dialog shows the node's report step by step.
 */
export function KillDialog({ cur, onClose, onDone }: { cur: Deployment; onClose: () => void; onDone: (r: KillResponse) => void }) {
  const toast = useToast();
  const [phase, setPhase] = useState<"confirm" | "running" | "done">("confirm");
  const [report, setReport] = useState<KillResponse | null>(null);
  const coins = deploymentCoins(cur);
  const many = coins.length > 1;
  async function go() {
    setPhase("running");
    try {
      let r = await api.post<KillResponse>(`/deployments/${seg(cur.id)}/kill`, { reason: "operator: kill switch" });
      // 202: the node is still working. Ask again for a while; the API finalises the kill by itself either way.
      for (let i = 0; r.state === "pending" && i < 40; i++) {
        await new Promise((resolve) => setTimeout(resolve, 1500));
        r = await api.get<KillResponse>(`/deployments/${seg(cur.id)}/kill`);
      }
      setReport(r);
      setPhase("done");
    } catch (e) {
      toast.error(shown(e), "Kill failed");
      setPhase("confirm");
    }
  }
  if (phase === "done" && report) {
    const instances = killInstances(report);
    const finished = report.state === "done" || report.state === "incomplete";
    return (
      <Modal
        title={report.state === "incomplete" ? "Kill INCOMPLETE — positions are still open" : finished ? (report.ok ? "Deployment killed" : "Deployment killed — check the errors") : "Kill still running"}
        danger={!report.ok}
        onClose={() => onDone(report)}
        footer={<button className="btn primary" data-testid="kill-close" onClick={() => onDone(report)}>Close</button>}
      >
        <div className="col gap-12" data-testid="kill-report" data-state={report.state} data-ok={report.ok ? "1" : "0"}>
          <div className="row">
            <EnvBadge env={cur.environment} />
            <strong>{cur.strategy_name} v{cur.strategy_version}</strong>
            <span className="mono dim">{many ? `${coins.length} coins` : cur.instrument_id}</span>
          </div>
          {report.state === "incomplete" && (
            <Alert kind="bad"><span data-testid="kill-incomplete">The strategy was NOT removed: it stays registered with new orders refused and keeps trying to close what is open. The deployment stays on the list with a KILL INCOMPLETE warning; use Stop to end it (the positions then stay open: close them on Bybit).</span></Alert>
          )}
          {finished ? (
            <Alert kind={report.ok ? "ok" : "bad"}>
              <span data-testid="kill-summary">{killSummary(report)}</span>
            </Alert>
          ) : (
            <Alert kind="warn">The node has not finished yet. The deployment stays on the list until it reports; open this deployment again to see the result.</Alert>
          )}
          {(report.errors ?? []).map((e) => (
            <Alert key={e} kind="bad"><span data-testid="kill-error">{e}</span></Alert>
          ))}
          {instances.map((i) => (
            <div key={i.instrument_id} data-testid="kill-instance" data-instrument={i.instrument_id}>
              {many && <div className="mono" style={{ marginBottom: 2 }}>{i.instrument_id} {i.ok ? "✓" : "✗"}</div>}
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {i.steps.map((s, n) => (
                  <li key={`${s.step}-${n}`} data-testid="kill-step" data-step={s.step} data-ok={s.ok ? "1" : "0"}>{s.ok ? "✓" : "✗"} {stepLine(s)}</li>
                ))}
              </ul>
            </div>
          ))}
          <p className="dim" style={{ margin: 0, fontSize: 12 }}>Check the account on Bybit if anything is reported as still open: this report is what the node saw, not what the exchange confirmed.</p>
        </div>
      </Modal>
    );
  }
  return (
    <ConfirmDialog
      title="Kill deployment (emergency stop)"
      danger
      confirmLabel="Kill now"
      busy={phase === "running"}
      onClose={onClose}
      onConfirm={go}
    >
      <div className="col gap-12" data-testid="kill-dialog">
        <div className="row">
          <EnvBadge env={cur.environment} />
          <strong>{cur.strategy_name} v{cur.strategy_version}</strong>
          <span className="mono dim">{many ? `${coins.length} coins: ${coins.join(", ")}` : cur.instrument_id}</span>
        </div>
        <Alert kind="bad">
          <b>This acts at once.</b> The node (1) stops this deployment&apos;s <b>new orders</b>, (2) <b>cancels its open orders</b>, (3) <b>closes its positions</b> with reduce-only <b>market orders</b>, then (4) stops and removes the strategy.
          {many ? <> This applies to <b data-testid="all-instances-note">all {coins.length} instances</b> of the deployment.</> : null} The other deployments keep running.
        </Alert>
        <ul style={{ margin: 0, paddingLeft: 18, fontSize: 13 }} className="dim">
          <li>Market orders fill at whatever price the book offers: on a thin coin the loss can be large.</li>
          <li>It is not &quot;Stop&quot; (a stop leaves positions open) and not &quot;Stop &amp; flatten&quot; (that closes at the strategy&apos;s own pace and keeps it deployed).</li>
          <li>It takes effect at once and asks for nothing more: it only reduces risk.</li>
        </ul>
      </div>
    </ConfirmDialog>
  );
}
