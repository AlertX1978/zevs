"use client";

import Link from "next/link";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ApiError, api } from "@/lib/api";
import { fmtUtc } from "@/lib/format";
import {
  MAINNET_PHRASE,
  MODE_LABEL,
  RESTART_HINT,
  activeMode,
  isMigrationPending,
  isPaperMode,
  isSwitching,
  modeChangeConsequences,
  parseOpenPositions,
  deploymentsThatWillStart,
  phraseMatches,
  type MappedError,
} from "@/lib/settings";
import type { DeploymentsResponse, Environment, MainnetTradingResponse, ModeChangeResponse, SettingsDoc } from "@/lib/types";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { Alert, Badge, EnvBadge, Field, Modal } from "@/components/ui";
import { twoNodeState } from "@/lib/two-nodes";
import { ErrorNote, GateSteps, PasswordInput, SettingsCard, toMapped } from "./common";

const OPTIONS: { id: Environment; blurb: string }[] = [
  { id: "demo", blurb: "Local paper trading: live Bybit market data, simulated fills and a simulated USDT account. No API keys, no exchange orders." },
  { id: "testnet", blurb: "The real Bybit testnet (virtual funds). Uses the testnet API key pair." },
  { id: "mainnet", blurb: "The real Bybit mainnet. REAL FUNDS. Uses the mainnet key pair, needs Real-money trading switched on, your password and a typed phrase." },
];

function runningText(m: SettingsDoc["mode"]): string {
  if (m.running === null) return "unknown (the node is not publishing status)";
  if (m.running === "demo") return m.running_paper ? "Demo (paper)" : "Demo (Bybit demo trading)";
  return MODE_LABEL[m.running];
}

// ------------------------------------------------------------------- dialog

type DeploymentInput = Parameters<typeof modeChangeConsequences>[0]["deployment"];

/** The active deployment as the server sees it (SwitchInfo); the deployments poll is only a fallback. */
function deploymentInput(settings: SettingsDoc, deployments: DeploymentsResponse | null): DeploymentInput {
  const ad = settings.switch?.active_deployment;
  if (settings.switch) {
    return ad ? { name: ad.strategy_name, environment: ad.environment, placesOrders: ad.places_orders, dryRun: ad.dry_run } : null;
  }
  if (!deployments) return "unknown";
  const cur = deployments.current;
  return cur ? { name: `${cur.strategy_name} v${cur.strategy_version}`, environment: cur.environment, placesOrders: cur.places_orders, dryRun: cur.dry_run } : null;
}

function OpenPositionsInfo({ count, ids }: { count: number | null; ids: string[] }) {
  return (
    <Alert kind="bad">
      <b>Open positions: {count === null ? "unknown" : count}.</b>
      {ids.length > 0 && <span className="mono"> ({ids.join(", ")})</span>} Stopping the deployment does not close them: they stay open and UNPROTECTED on the exchange. To close them first, use{" "}
      <Link href="/deploy">Deploy → Stop &amp; flatten</Link>.
    </Alert>
  );
}

function ModeDialog({
  target,
  settings,
  deployments,
  onClose,
  onDone,
}: {
  target: Environment;
  settings: SettingsDoc;
  deployments: DeploymentsResponse | null;
  onClose: () => void;
  onDone: (r: ModeChangeResponse) => void;
}) {
  const formId = useId();
  const pwRef = useRef<HTMLInputElement>(null);
  const [password, setPassword] = useState("");
  const [phrase, setPhrase] = useState("");
  const [understood, setUnderstood] = useState(false);
  const [ack, setAck] = useState(false);
  // set when the server answered 409 open_positions_ack_required although the page did not predict it
  const [serverAck, setServerAck] = useState<{ count: number | null; ids: string[] } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);

  const real = target === "mainnet";
  const m = settings.mode;
  const gate = settings.mainnet_gate;
  const sw = settings.switch;
  const cons = modeChangeConsequences({
    from: activeMode(m),
    to: target,
    deployment: deploymentInput(settings, deployments),
    targetKeysSet: target === "demo" ? null : settings.keys[target].set,
    fromPaper: isPaperMode(m),
    passwordRequired: sw?.password_required ?? false,
    openPositions: sw?.open_positions ?? null,
  });
  const needsAck = cons.needsAck || serverAck !== null;
  const openInfo = serverAck ?? (sw?.open_positions ? { count: sw.open_positions.count, ids: sw.open_positions.ids } : { count: null, ids: [] });
  const gateMissing = real && gate.set === false;
  const ready =
    cons.deploymentKnown &&
    (!cons.needsPassword || password.length > 0) &&
    (!real || (phraseMatches(phrase) && understood && !gateMissing)) &&
    (!needsAck || ack);

  // the Modal focuses itself once on mount; its effect runs before this one, so the first field wins
  useEffect(() => {
    pwRef.current?.focus();
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!ready || busy) return;
    setBusy(true);
    setError(null);
    try {
      const body = {
        mode: target,
        ...(cons.needsPassword ? { password } : {}),
        ...(real ? { confirm_phrase: phrase } : {}),
        ...(needsAck && ack ? { acknowledge_open_positions: true } : {}),
      };
      const r = await api.put<ModeChangeResponse>("/settings/mode", body);
      setPassword("");
      setPhrase("");
      onDone(r);
    } catch (err) {
      const mapped = toMapped(err);
      if (mapped.kind === "ack" && err instanceof ApiError) {
        setServerAck(parseOpenPositions(err.payload) ?? { count: null, ids: [] });
        setAck(false);
      }
      setError(mapped);
      setPassword("");
      setBusy(false);
      if (mapped.kind === "password") pwRef.current?.focus();
    }
  }

  const selectedLabel = m.selected ? MODE_LABEL[m.selected] : m.running ? `${MODE_LABEL[m.running]} (from .env)` : "not chosen";
  return (
    <Modal
      title={real ? "⚠ Switch to MAINNET — REAL FUNDS" : `Switch to ${MODE_LABEL[target]}`}
      danger={real}
      dismissible={!busy}
      onClose={() => !busy && onClose()}
      footer={
        <>
          <button type="button" className="btn" disabled={busy} onClick={onClose}>
            Cancel
          </button>
          <button type="submit" form={formId} className={`btn ${real || needsAck ? "danger" : "primary"}`} disabled={busy || !ready}>
            {busy && <span className="spinner" />}
            {real ? "Switch to MAINNET" : `Switch to ${MODE_LABEL[target]}`}
          </button>
        </>
      }
    >
      <form id={formId} className="col gap-12" onSubmit={submit}>
        <div className="row wrap">
          <Badge big>{selectedLabel}</Badge>
          <span className="dim">→</span>
          <Badge big kind={real ? "bad" : "warn"}>
            {MODE_LABEL[target]}
          </Badge>
        </div>
        <Alert kind={cons.severity}>
          <b>{real ? "This switches the node to real money." : "What happens:"}</b>
          <ul>
            {cons.items.map((it) => (
              <li key={it}>{it}</li>
            ))}
          </ul>
        </Alert>
        {isSwitching(m) && <Alert kind="warn">The node is still applying the previous switch. Wait for it to finish before switching again if you can.</Alert>}
        {needsAck && <OpenPositionsInfo count={openInfo.count} ids={openInfo.ids} />}
        {real && gate.set === false && (
          <Alert kind="bad">
            <b>Real-money trading is off,</b> so the API will refuse this switch. Turn it on in the Real-money trading card first:
            <div style={{ marginTop: 8 }}>
              <GateSteps gate={gate} />
            </div>
          </Alert>
        )}
        {real && gate.set === null && <Alert kind="warn">Whether Real-money trading is on is not known (the node is not publishing status). The API will check it again when you confirm.</Alert>}
        {!real && cons.needsPassword && <Alert kind="info">Your password is required for this switch{sw?.reason ? `: ${sw.reason}` : "."}</Alert>}
        {cons.needsPassword && (
          <PasswordInput value={password} onChange={setPassword} inputRef={pwRef} disabled={busy} error={error?.kind === "password" ? error.message : null} />
        )}
        {real && (
          <>
            <Field label={`Type ${MAINNET_PHRASE}`}>
              <input
                className={`input mono${phrase && !phraseMatches(phrase) ? " invalid" : ""}`}
                autoComplete="off"
                autoCapitalize="off"
                spellCheck={false}
                value={phrase}
                disabled={busy}
                placeholder={MAINNET_PHRASE}
                onChange={(e) => setPhrase(e.target.value)}
              />
            </Field>
            <label className="check">
              <input type="checkbox" checked={understood} disabled={busy} onChange={(e) => setUnderstood(e.target.checked)} />I understand that this uses REAL FUNDS and that open positions are not protected by exchange orders.
            </label>
          </>
        )}
        {needsAck && (
          <label className="check">
            <input type="checkbox" checked={ack} disabled={busy} onChange={(e) => setAck(e.target.checked)} />I accept that these positions stay open and unprotected on the exchange.
          </label>
        )}
        {error && error.kind !== "password" && error.kind !== "ack" && <ErrorNote error={error} gate={gate} />}
      </form>
    </Modal>
  );
}

// -------------------------------------------------------------------- card

function ResultNote({ r, onDismiss }: { r: ModeChangeResponse; onDismiss: () => void }) {
  if (!r.changed) {
    return (
      <Alert kind="info">
        The mode was already {MODE_LABEL[r.mode]}; nothing changed.
        <div>
          <button className="btn sm" onClick={onDismiss}>
            Dismiss
          </button>
        </div>
      </Alert>
    );
  }
  const stopped = r.deployment_stopped;
  const warnings = r.warnings ?? [];
  const caution = warnings.length > 0 || !!stopped?.warning;
  return (
    <Alert kind={caution ? "warn" : "ok"}>
      <div>
        <b>
          {r.previous ? "Mode switched: " + MODE_LABEL[r.previous] + " → " : "Mode chosen: "}
          {MODE_LABEL[r.mode]}.
        </b>{" "}
        {r.note ? r.note.charAt(0).toUpperCase() + r.note.slice(1) : `The node restarts into the new mode (${RESTART_HINT}).`}
      </div>
      {stopped && (
        <div style={{ marginTop: 4 }}>
          Deployment stopped: <b>{stopped.strategy_name ?? stopped.id}</b>
          {stopped.environment ? ` (${stopped.environment})` : ""}.
          {stopped.open_positions && (
            <>
              {" "}
              Open positions: <b>{stopped.open_positions.count === null || stopped.open_positions.count === undefined ? "unknown" : stopped.open_positions.count}</b>.
            </>
          )}
          {stopped.warning && <div>{stopped.warning}</div>}
        </div>
      )}
      {warnings.length > 0 && (
        <ul>
          {warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}
      <div style={{ marginTop: 6 }}>
        <button className="btn sm" onClick={onDismiss}>
          Dismiss
        </button>
      </div>
    </Alert>
  );
}

/**
 * Patch D62b: the second node, as the API reports it. It lists what has to be true before real money can trade and which of
 * those things already are; nothing here starts or stops a node (that is a host action) and nothing here asks for a password.
 */
function MainnetNodeSection({ settings }: { settings: SettingsDoc }) {
  const { deployments } = usePlatformStatus();
  const two = twoNodeState(deployments, settings);
  const entry = deployments?.nodes?.mainnet;
  const known = two.known;
  const unlisted = !!deployments?.unlisted?.some((u) => u.node === "mainnet");
  const mark = (done: boolean | null) => (done === true ? "done" : done === false ? "not done" : "not known");
  return (
    <div className="col gap-12 mainnet-node-section" data-testid="mainnet-node-card" data-running={two.running ? "1" : "0"}>
      <div className="row wrap">
        <h4 style={{ margin: 0 }}>Mainnet node</h4>
        {two.running ? two.dataOnly ? <Badge kind="info">started, data only</Badge> : <Badge kind="bad">running</Badge> : <Badge kind="warn">{known ? "not started" : "not known"}</Badge>}
        <EnvBadge env={two.environment} />
      </div>
      <p className="dim" style={{ margin: 0 }}>
        Real-money trading runs on its own node, next to the Demo node. Both run at the same time: test strategies on Demo and deploy the proven ones to Mainnet from the Deploy page.
      </p>
      <dl className="kv">
        <dt>State</dt>
        <dd data-testid="mainnet-node-state">{two.running ? (two.dataOnly ? "started, data only" : "running") : known ? "not started" : "not known"}</dd>
        <dt>Environment</dt>
        <dd>{two.environment === "mainnet" ? "Mainnet (real money)" : "Testnet (test run)"}</dd>
        <dt>API keys</dt>
        <dd>{two.keysSaved === null ? "not known" : two.keysSaved ? "saved" : "not saved"}</dd>
        {two.environment === "mainnet" && (
          <>
            <dt>Real-money trading</dt>
            <dd data-testid="mainnet-trading-state">{two.gateSet === null ? "not known" : two.gateSet ? "on" : "off"}</dd>
          </>
        )}
        <dt>Demo node</dt>
        <dd>{two.demoRecreated === null ? (deployments ? "not running" : "not known") : two.demoRecreated ? "recreated, runs Demo only" : "still on its old settings"}</dd>
        <dt>Mainnet deployments</dt>
        <dd>{known ? `${two.activeCount} active${unlisted ? ", and a strategy that is not in this list" : ""}` : "not known"}</dd>
      </dl>
      {two.dataOnly && (
        <p className="dim" style={{ margin: 0 }} data-testid="mainnet-data-only">
          The mainnet node is started and reads market data only. It trades real money once mainnet keys are saved and Real-money trading is on.
        </p>
      )}
      {entry?.error && <Alert kind="bad">The mainnet node folder could not be opened: {entry.error}</Alert>}
      <div className="field">
        <span className="lbl">What has to be true before real money can trade</span>
      </div>
      <ul className="col gap-4" style={{ margin: 0, paddingLeft: 0, listStyle: "none" }} data-testid="mainnet-node-checklist">
        {two.checklist.map((c) => (
          <li key={c.id} data-testid={`mainnet-check-${c.id}`} data-done={c.done === null ? "unknown" : c.done ? "1" : "0"}>
            <span aria-hidden="true">{c.done === true ? "✓" : c.done === false ? "✗" : "?"}</span> {c.label} <span className="dim">({mark(c.done)})</span>
            {c.done !== true && <div className="dim" style={{ fontSize: 12, marginLeft: 18 }}>{c.hint}</div>}
          </li>
        ))}
      </ul>
      <p className="dim" style={{ margin: 0, fontSize: 12 }}>
        The first real-money run should be a tiny test. Keys saved here reach the mainnet node, which restarts to load them. A mainnet deployment on the Deploy page is one click, so check its limits before you press the button.
      </p>
    </div>
  );
}

export function ModeCard({ settings }: { settings: SettingsDoc }) {
  const { deployments, refresh, refreshSettings, switchStalled } = usePlatformStatus();
  const toast = useToast();
  const [target, setTarget] = useState<Environment | null>(null);
  const [result, setResult] = useState<ModeChangeResponse | null>(null);
  const m = settings.mode;
  const switching = isSwitching(m);
  const migration = isMigrationPending(m);
  // only Mainnet needs the node's status (it checks the machine gate); Demo and Testnet can always be chosen
  const optionDisabled = (id: Environment) => m.locked || (id === "mainnet" && !m.node_available);
  // Patch D62b: with a second node this node is Demo only: the testnet / mainnet buttons are gone and a card shows the mainnet node
  const demoOnly = m.demo_only === true;

  return (
    <SettingsCard name="mode" title="Mode" attention={migration || (!m.node_available && !m.locked) || (switching && switchStalled) || !!m.notice} className={activeMode(m) === "mainnet" ? "mainnet-card" : ""} actions={m.updated_at ? <span className="dim mono" style={{ fontSize: 11 }}>changed {fmtUtc(m.updated_at)} UTC</span> : undefined}>
      <div className="col gap-12">
        {migration && (
          <Alert kind="warn">
            <b>Choose the mode (one-time migration).</b> There are no saved settings yet. The node currently runs{" "}
            <b>{m.running ? MODE_LABEL[m.running] : "its legacy mode"}</b> from <code className="mono">.env</code> and keeps doing so until you choose below. Choosing works like a normal switch and creates the settings.
          </Alert>
        )}
        <p className="dim" style={{ margin: 0 }}>
          {demoOnly
            ? "This node trades on paper only (Demo). Real-money trading runs on its own mainnet node, shown below."
            : "The mode decides what the trading node connects to. Deployments always follow it; there is no per-deployment environment."}
        </p>

        <div className="mode-grid" role="group" aria-label="Trading mode">
          {OPTIONS.filter((o) => !demoOnly || o.id === "demo").map((o) => {
            const selected = m.selected === o.id;
            const running = m.running === o.id;
            return (
              <button
                key={o.id}
                type="button"
                className={`mode-opt ${o.id}${selected ? " on" : ""}`}
                aria-pressed={selected}
                disabled={optionDisabled(o.id) && !selected}
                onClick={() => {
                  if (!selected) setTarget(o.id);
                }}
              >
                <span className="t">{o.id === "demo" ? "Demo" : MODE_LABEL[o.id]}</span>
                <span className="tags">
                  {selected && <Badge kind={o.id === "mainnet" ? "bad" : "warn"}>selected</Badge>}
                  {running && <Badge kind="ok">node running this</Badge>}
                  {selected && switching && !switchStalled && (
                    <Badge kind="warn">
                      <span className="spinner" /> switching…
                    </Badge>
                  )}
                </span>
                <span className="dim" style={{ fontSize: 12.5 }}>
                  {o.blurb}
                </span>
                {!selected && !optionDisabled(o.id) && <span style={{ fontSize: 12, color: "var(--amber-hi)", fontWeight: 600 }}>Switch to {MODE_LABEL[o.id]}…</span>}
              </button>
            );
          })}
        </div>

        <dl className="kv">
          <dt>Selected</dt>
          <dd>
            <b>{m.selected ? MODE_LABEL[m.selected] : "not chosen yet"}</b>
          </dd>
          <dt>Node is running</dt>
          <dd>
            <b>{runningText(m)}</b>
          </dd>
          <dt>Status</dt>
          <dd>
            {!m.node_available ? (
              <Badge kind="warn">node status unavailable</Badge>
            ) : switching && switchStalled ? (
              <Badge kind="bad">node did not apply the mode after 2 min - check the node</Badge>
            ) : switching ? (
              <Badge kind="warn">
                <span className="spinner" /> switching… node restarting ({RESTART_HINT})
              </Badge>
            ) : migration ? (
              <Badge kind="warn">waiting for your choice</Badge>
            ) : m.applied ? (
              <Badge kind="ok">applied</Badge>
            ) : (
              <Badge kind="warn">not applied: the node does not follow the platform setting</Badge>
            )}
          </dd>
        </dl>

        {m.locked && (
          <Alert kind="info">
            <b>Mode locked.</b> {m.locked_reason ?? "The node takes its mode from .env (BYBIT_ENVIRONMENT), so it cannot be changed here."}
          </Alert>
        )}
        {!m.node_available && !m.locked && !demoOnly && (
          <Alert kind="warn">The trading node is not publishing its status, so Mainnet cannot be selected until it is back (the API never goes to real money blind). Demo and Testnet can still be chosen.</Alert>
        )}
        {switching && switchStalled && (
          <Alert kind="bad">
            <b>The node did not apply the mode after 2 min.</b> Check that the node is running. This page now checks only every few seconds.
          </Alert>
        )}
        {m.notice && (
          <Alert kind="warn">
            <b>Node notice:</b> {m.notice}
          </Alert>
        )}
        {result && <ResultNote r={result} onDismiss={() => setResult(null)} />}
        {demoOnly && <MainnetNodeSection settings={settings} />}
      </div>

      {target && (
        <ModeDialog
          target={target}
          settings={settings}
          deployments={deployments}
          onClose={() => setTarget(null)}
          onDone={(r) => {
            setTarget(null);
            setResult(r);
            toast.success(r.changed ? `Mode switched to ${MODE_LABEL[r.mode]}` : "Mode unchanged");
            refreshSettings();
            refresh();
          }}
        />
      )}
    </SettingsCard>
  );
}

// -------------------------------------------------------------- mainnet gate

export function GateCard({ settings }: { settings: SettingsDoc }) {
  const { refreshSettings, refresh } = usePlatformStatus();
  const toast = useToast();
  const gate = settings.mainnet_gate;
  const sw = gate.switch;
  const on = sw?.on === true;
  const blockers = sw?.blocked_off_by ?? [];
  const willStart = deploymentsThatWillStart(gate);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);

  async function flip(enabled: boolean) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const r = await api.put<MainnetTradingResponse>("/settings/mainnet-trading", { enabled });
      if (!r.changed) toast.success(`Real-money trading was already ${enabled ? "on" : "off"}`);
      else toast.success(enabled ? "Real-money trading is on. The mainnet node picks it up in a moment." : "Real-money trading is off. The mainnet node picks it up in a moment.");
      refreshSettings();
      refresh();
    } catch (e) {
      setError(toMapped(e));
      refreshSettings();
    } finally {
      setBusy(false);
    }
  }

  const badge = !sw ? (
    gate.set === true ? <Badge kind="bad">ON</Badge> : gate.set === false ? <Badge kind="ok">off</Badge> : <Badge>unknown (node unavailable)</Badge>
  ) : sw.pending ? (
    <Badge kind="warn">{on ? "turning on…" : "turning off…"}</Badge>
  ) : gate.set === true ? (
    <Badge kind="bad">ON{gate.source === "env" ? " (old .env line)" : ""}</Badge>
  ) : on ? (
    <Badge kind="warn">{sw.node_running ? "on, the node has not taken it" : "on, node status unknown"}</Badge>
  ) : gate.set === false ? (
    <Badge kind="ok">off</Badge>
  ) : (
    <Badge>off</Badge>
  );

  return (
    <SettingsCard name="gate" title="Real-money trading" attention={gate.set === null && !on} actions={badge}>
      <div className="col gap-12">
        <p style={{ margin: 0 }}>
          The mainnet node trades real money only while this switch is on. Mainnet API keys (saved below, with your password) and both size limits on every deployment are still needed, and the switch places no order by itself.
        </p>
        {sw ? (
          <>
            <div className="row wrap">
              <button
                type="button"
                className={`btn ${on ? "" : "danger"}`}
                data-testid="mainnet-switch"
                data-on={on ? "1" : "0"}
                disabled={busy || !sw.available || (on && blockers.length > 0)}
                onClick={() => flip(!on)}
              >
                {busy && <span className="spinner" />}
                {on ? "Turn off real-money trading" : "Turn on real-money trading"}
              </button>
              <span className="dim" style={{ fontSize: 12 }}>
                One click. The mainnet node picks the change up by itself, usually within a minute.
              </span>
            </div>
            <p className="dim" style={{ margin: 0, fontSize: 12 }} data-testid="mainnet-switch-off-note">
              When it is off, positions or orders that are still on Bybit stay there, and the lab does not show them while it is off.
            </p>
            {willStart.length > 0 && (
              <div data-testid="mainnet-switch-will-start">
                <Alert kind="bad">
                  These order-placing mainnet deployments are still active and start trading as soon as you turn this on: {willStart.map((b) => b.strategy_name ?? b.id).join(", ")}. Stop them first on the Deploy page if you do not want that.
                </Alert>
              </div>
            )}
            {!sw.available && <Alert kind="warn">No mainnet node is configured on this API, so there is nothing to switch.</Alert>}
            {sw.pending && (
              <div data-testid="mainnet-switch-pending"><Alert kind="info">
                The mainnet node has not picked the change up yet. It restarts its trading process for it; this page updates by itself. If this stays for more than a few minutes, the node runs older code and has to be restarted.
              </Alert></div>
            )}
            {on && blockers.length > 0 && (
              <div data-testid="mainnet-switch-blocked"><Alert kind="warn">
                It cannot be turned off while an order-placing mainnet deployment is active: {blockers.map((b) => b.strategy_name ?? b.id).join(", ")}. Stop {blockers.length > 1 ? "them" : "it"} first on the <Link href="/deploy">Deploy page</Link>. Nothing is stopped for you.
              </Alert></div>
            )}
            {gate.set === true && (gate.source === "env" || gate.source === "both") && (
              <div data-testid="mainnet-switch-env"><Alert kind="info">
                The old BYBIT_MAINNET_CONFIRM line in the .env file also opens the gate. You do not need it any more, but turning the switch off does not close the gate while that line is set.
              </Alert></div>
            )}
            {sw.error && <Alert kind="warn">The stored value could not be read, so the switch counts as off: {sw.error}</Alert>}
            {sw.available && !sw.node_running && <Alert kind="info">The mainnet node is not publishing a status right now, so what it is doing is not known.</Alert>}
          </>
        ) : (
          <>
            {gate.set === null && <Alert kind="warn">Whether real-money trading is on is not known because the node is not publishing status.</Alert>}
            <GateSteps gate={gate} />
          </>
        )}
        <ErrorNote error={error} gate={gate} />
      </div>
    </SettingsCard>
  );
}
