"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ApiError, api } from "@/lib/api";
import { seg } from "@/lib/ids";
import { usePoll } from "@/lib/hooks";
import { fmtDateTime, fmtNum, fmtQty, shortHash, timeAgo } from "@/lib/format";
import { fetchMonitorState, type MonPosition } from "@/lib/monitor";
import { deploymentFeedsText, extraFeedsNeedText, feedDeployError, feedGapText, feedStatusDetail, startWaits, feedsModeNote, feedsOf, feedsTooLong, limitsOf, tradedCoinNote } from "@/lib/feeds";
import { MODE_LABEL, NODE_NEEDS_RESTART_CODE, NODE_NEEDS_RESTART_POINTS, isSwitching, mapDeployError, type DeployErrorInfo } from "@/lib/settings";
import { EXCHANGE_LEVERAGE_NOTE, describeEffectiveSize, describeMargin, parseLeverage } from "@/lib/leverage";
import { liveWarmup, secondRecordingProblem } from "@/lib/seconds";
import { collectInputs, initialInputTexts, inputText, keepInputs, resetNotice } from "@/lib/inputs";
import { afterRecompile, compileFailure, compiledNoteText, offersButton, olderCompiler, onRefusal, saveWouldDelete, stopText, type CompiledNote, type Mismatch, type Step, type StopReason } from "@/lib/recompile";
import { engineBadge } from "@/lib/engine-switch";
import { canCompare, compareHref } from "@/lib/comparison";
import { againSeed, defaultLabel, deploymentLabel, deploymentPnl, groupByStrategy, pnlText, promoteSeed, sameStrategyDeployed, shortCoin, type AgainSeed } from "@/lib/deployments";
import { deploymentsOfNode, historyAll, nodeOf, nodeView, stopAllLabel, twoNodeState, type TwoNodeState } from "@/lib/two-nodes";
import { InputParams } from "@/components/InputParams";
import { KillDialog, StopAllDialog, StopDialog, isPaused, resumeDeployment } from "@/components/DeploymentDialogs";
import { IsolationAlerts, IsolationInfo } from "@/components/IsolationInfo";
import { ALWAYS_SHOWN_ALERTS } from "@/lib/isolation";
import { canKill, killSummary, limitsEnforcedText, nodeChecksSize } from "@/lib/isolation";
import { askableCoins, capField, fillableFields, rememberedKey, rememberedNote, rememberedPath, type RememberedLimits } from "@/lib/remembered-limits";
import type {
  AuditEntry,
  Catalog,
  Deployment,
  DeploymentsResponse,
  DeployRequest,
  DeployResponse,
  DeployWarning,
  Environment,
  KillResponse,
  MarketDataDoc,
  NodeId,
  NodeStatus,
  NodesResponse,
  SettingsDoc,
  RiskLimits,
  SizingSummary,
  SizingWarning,
  Strategy,
  StopResponse, UnlistedDeployment,
  Version,
  VersionRow,
} from "@/lib/types";
import { InstrumentPickerDialog } from "@/components/InstrumentPicker";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { SizingWarnings } from "@/components/backtest/SizingNotices";
import { DeployCoverage } from "@/components/backtest/MissingData";
import { shortInterval } from "@/lib/coverage";
import {
  MAX_INSTANCES,
  capProblem,
  coinConflicts,
  conflictsFromPayload,
  deploymentCoins,
  describeConflict,
  exposureText,
  instanceState,
  overallState,
  type CoinConflict,
} from "@/lib/multi-instrument";
import { Alert, Badge, DataTable, EnvBadge, Field, Modal, PageHead, Panel, Spinner, Switch, type Col } from "@/components/ui";

// ------------------------------------------------------------- status card

type LoadState = "loaded" | "degraded" | "paused" | "error" | "waiting" | "restart" | "unavailable" | "none";

/** What the node reports for THIS deployment (the multi engine reports one entry each; the single engine one entry). */
function nodeLoaded(cur: Deployment | null, node: NodeStatus | undefined): LoadState {
  if (!cur) return "none";
  if (!node || node.available === false) return "unavailable";
  if (isPaused(cur)) return "paused";
  if (cur.node_state === "error" || cur.node_state === "kill_incomplete") return "error";
  if (cur.node_state === "degraded") return "degraded";
  if (cur.node_state === "loaded") return "loaded";
  if (cur.node_state === "needs_restart") return "restart";
  if (cur.node_state === "loading") return "waiting";
  const nd = node.deployment;
  if (nd?.state === "error" && (!nd.id || nd.id === cur.id)) return "error";
  if (nd?.id === cur.id && nd.state === "loaded") return "loaded";
  return "waiting";
}

interface CardActions {
  onStop: (d: Deployment) => void;
  onFlatten: (d: Deployment) => void;
  onResume: (d: Deployment) => void;
  /** Patch 3.3 (multi engine): the emergency stop of one deployment */
  onKill?: (d: Deployment) => void;
  /** Patch 3.2 (multi engine): start the wizard from this deployment's settings, for another coin and other inputs */
  onAgain?: (d: Deployment) => void;
  /** Patch D62b: "Deploy to mainnet" (a demo deployment only; the wizard opens prefilled with the target Mainnet) */
  onPromote?: (d: Deployment) => void;
}

function StatusCard({
  data,
  positions,
  unlisted = false,
  paper,
  twoNodes = false,
  onStop,
  onFlatten,
  onResume,
  onKill,
  onAgain,
  onPromote,
}: {
  data: DeploymentsResponse | null;
  paper: boolean;
  /** Patch D62b: the API has a second node: every card says which node it runs on */
  twoNodes?: boolean;
  positions: MonPosition[] | null;
  /** this node runs a strategy that is in no list */
  unlisted?: boolean;
} & CardActions) {
  if (!data) {
    return (
      <Panel title="Current deployment">
        <Spinner label="Loading…" />
      </Panel>
    );
  }
  const list = data.active ?? (data.current ? [data.current] : []);
  const multi = data.engine === "multi";
  const node = data.node;
  const nd = node.deployment;

  if (list.length === 0) {
    return (
      <Panel title={multi ? "Active deployments" : "Current deployment"}>
        <div className="empty-state" style={{ padding: "26px 10px" }}>
          <h3>{unlisted ? "No deployment in the list" : "No strategy deployed"}</h3>
          <p>
            {unlisted ? "The node runs a strategy that is not in this list: see the notice above." : `The node runs data-only (market data${node.mode?.includes("ACCOUNT") ? " + account reconciliation" : ""}). Use the wizard to load a compiled strategy.`}
          </p>
          {nd?.state === "error" && <Alert kind="bad">Node reported: {nd.error}</Alert>}
        </div>
      </Panel>
    );
  }
  return (
    <div className="col gap-12" data-testid="deployment-list">
      {multi && (
        <div className="dim" style={{ fontSize: 12 }}>
          {list.length} active deployment{list.length === 1 ? "" : "s"} · stop, flatten and resume act on one deployment at a time; the node never restarts for them.
        </div>
      )}
      {groupByStrategy(list).map((g) => (
        <div key={g.strategy_id} className="col gap-12" data-testid="strategy-group" data-strategy-id={g.strategy_id} data-count={g.deployments.length}>
          {multi && g.deployments.length > 1 && (
            <div className="dim" style={{ fontSize: 12 }} data-testid="strategy-group-title">
              <b>{g.name}</b>: {g.deployments.length} deployments running at once, each with its own coin(s), inputs and state.
            </div>
          )}
          {g.deployments.map((cur) => (
            <DeploymentCard key={cur.id} cur={cur} data={data} multi={multi} paper={paper} twoNodes={twoNodes} positions={positions} onStop={onStop} onFlatten={onFlatten} onResume={onResume} onKill={onKill} onAgain={onAgain} onPromote={onPromote} />
          ))}
        </div>
      ))}
    </div>
  );
}

function DeploymentCard({
  cur,
  data,
  multi,
  positions,
  paper,
  twoNodes = false,
  onStop,
  onFlatten,
  onResume,
  onKill,
  onAgain,
  onPromote,
}: {
  cur: Deployment;
  data: DeploymentsResponse;
  multi: boolean;
  paper: boolean;
  twoNodes?: boolean;
  positions: MonPosition[] | null;
} & CardActions) {
  const node = data.node;
  const st = nodeLoaded(cur, node);
  const nd = node.deployment;
  // Patch 3.1: a deployment can run one strategy instance per coin
  const coins = deploymentCoins(cur);
  const many = coins.length > 1;
  const mine = positions && multi ? positions.filter((p) => coins.includes(p.instrument_id)) : positions;

  const modeLabel = cur.flatten_only ? "FLATTEN-ONLY" : cur.dry_run ? "DRY-RUN — orders disabled" : cur.places_orders ? "ORDERS ENABLED" : "log-only (no orders)";
  const modeKind = cur.flatten_only ? "warn" : cur.dry_run || !cur.places_orders ? "info" : "bad";
  return (
    <Panel
      title={multi ? (many ? `Deployment · ${coins.length} coins` : `Deployment · ${cur.instrument_id}`) : "Current deployment"}
      className={cur.environment === "mainnet" ? "mainnet-card" : ""}
      actions={
        <span className="row">
          {twoNodes && <Badge kind={nodeOf(cur) === "mainnet" ? "bad" : "info"} big><span data-testid="node-badge" data-node={nodeOf(cur)}>{nodeOf(cur) === "mainnet" ? "Mainnet node" : "Demo node"}</span></Badge>}
          <EnvBadge env={cur.environment} paper={paper} big />
        </span>
      }
    >
      <div className="col gap-12" data-testid="deployment-card" data-deployment-id={cur.id}>
        <div className="row wrap">
          <h3 style={{ fontSize: 20 }}>
            {cur.strategy_name} <span className="mono dim">v{cur.strategy_version}</span>
          </h3>
          <Badge kind={modeKind as "bad" | "warn" | "info"} big>{modeLabel}</Badge>
          {st === "loaded" && <Badge kind="ok" big>● loaded on node</Badge>}
          {st === "degraded" && <Badge kind="warn" big>◐ {overallState(cur).label}: some instances are not running</Badge>}
          {st === "waiting" && (
            <Badge kind="warn" big>
              <span className="spinner" /> {multi ? "waiting for the node to add it" : "waiting for node to load (restart 10–40 s)"}
            </Badge>
          )}
          {st === "restart" && <Badge kind="warn" big>the node restarts once to host it</Badge>}
          {st === "paused" && <Badge kind="bad" big>PAUSED AFTER RESTART</Badge>}
          {st === "error" && cur.node_state !== "kill_incomplete" && <Badge kind="bad" big>node refused it</Badge>}
          {st === "unavailable" && <Badge kind="bad" big>node status unavailable</Badge>}
        </div>

        {st === "paused" && (
          <Alert kind="bad">
            <b>Paused after a node restart.</b> Orders are disabled until you resume this {cur.environment} deployment. Resuming checks the deploy rules again with the stored settings.
            <div style={{ marginTop: 8 }}>
              <button className="btn danger" onClick={() => onResume(cur)}>Resume deployment</button>
            </div>
          </Alert>
        )}
        {st === "error" && cur.node_state === "kill_incomplete" && <Badge kind="bad" big>KILL INCOMPLETE</Badge>}
        {st === "error" && cur.node_state !== "kill_incomplete" && <Alert kind="bad"><b>Activation refused by the node:</b> {cur.node_error ?? nd?.error ?? "unknown error"}</Alert>}
        {st === "restart" && cur.node_error && <Alert kind="warn">{cur.node_error}</Alert>}
        {st === "degraded" && (
          <Alert kind="warn">
            <span data-testid="degraded-note"><b>Some instances did not start:</b> {cur.node_error ?? "see the table below"}. The other instances keep running; stop and flatten act on every instance of this deployment.</span>
          </Alert>
        )}

        {multi ? <IsolationAlerts dep={cur} /> : <IsolationAlerts dep={cur} only={ALWAYS_SHOWN_ALERTS} />}

        <dl className="kv">
          {multi && (
            <>
              <dt>Deployment name</dt>
              <dd data-testid="current-label">{deploymentLabel(cur)}</dd>
            </>
          )}
          <dt>{many ? "Instruments" : "Instrument"}</dt>
          <dd className="mono">{many ? coins.join(", ") : cur.instrument_id}</dd>
          {(cur.feeds ?? []).length > 0 && (
            <>
              <dt title="Coins the strategy reads with Market bars blocks; it never trades them">Other coins</dt>
              <dd data-testid="current-feeds"><span className="mono">{deploymentFeedsText(cur.feeds)}</span> <span className="dim">(read only)</span></dd>
              {startWaits(cur.instances).length > 0 && (
                <>
                  <dt>Starting</dt>
                  <dd data-testid="current-start-wait" role="status">
                    {startWaits(cur.instances).map((t, k) => (
                      <div key={`wait-${k}`}>{t}</div>
                    ))}
                  </dd>
                </>
              )}
              {(cur.instances ?? []).some((i) => i.feeds) && (
                <>
                  <dt title="State of the other coins' bar streams on the node">Other coins&apos; streams</dt>
                  <dd data-testid="current-feed-status">
                    {(cur.instances ?? []).filter((i) => i.feeds).map((i) => (
                      <div key={i.instrument_id} className="row wrap" style={{ gap: 8, fontSize: 12 }} data-testid="current-feed-instance" data-instrument={i.instrument_id} data-state={i.feeds?.state ?? ""}>
                        {many && <span className="mono">{i.instrument_id.split("-")[0]}</span>}
                        <Badge kind={i.feeds?.state === "ok" ? "ok" : "warn"}>{i.feeds?.state === "ok" ? "ok" : "stale"}</Badge>
                        <span className="mono">{feedStatusDetail(i.feeds)}</span>
                        {feedGapText(i.feeds) && (
                          <span data-testid="current-feed-gap" role="status" style={{ color: "var(--short)" }}>
                            {feedGapText(i.feeds)}
                          </span>
                        )}
                      </div>
                    ))}
                  </dd>
                </>
              )}
            </>
          )}
          {multi && !many && cur.nautilus_strategy_id && (
            <>
              <dt>Node strategy id</dt>
              <dd className="mono" data-testid="current-strategy-id">{cur.nautilus_strategy_id}</dd>
            </>
          )}
          <dt>Code hash</dt>
          <dd className="mono">{shortHash(cur.code_sha256, 16)}</dd>
          <dt>Deployed</dt>
          <dd>{fmtDateTime(cur.created_at)} <span className="dim">({timeAgo(cur.created_at)})</span></dd>
          {cur.places_orders && (
            <>
              <dt>Leverage (sizing)</dt>
              <dd className="mono" data-testid="current-leverage">{`${cur.sizing_leverage ?? 1}×`}{paper && cur.environment === "demo" ? " (paper account)" : ""}</dd>
            </>
          )}
          {cur.inputs && Object.keys(cur.inputs).length > 0 && (
            <>
              <dt>Input parameters</dt>
              <dd className="mono" data-testid="current-inputs">{Object.entries(cur.inputs).map(([k, v]) => `$${k} = ${v}`).join(" · ")}</dd>
            </>
          )}
          {multi && positions !== null && (
            <>
              <dt>Unrealized P&amp;L</dt>
              <dd className="mono" data-testid="current-pnl" title="Open positions of this deployment only; realized P&L per deployment comes with roadmap item 4.4">{pnlText(deploymentPnl(cur, positions))}</dd>
            </>
          )}
          <dt>Risk limits</dt>
          <dd className="mono">
            {cur.places_orders
              ? `order notional ≤ ${fmtNum(cur.risk.max_order_notional ?? null, 2)} · position ≤ ${fmtQty(cur.risk.max_position_qty)} · rate ${cur.risk.max_order_submit_rate ?? "10/00:00:01"}`
              : "— (strategy places no orders)"}
          </dd>
          {multi && (cur.instances ?? []).some((i) => i.watchdog || i.order_budget || i.risk_cap || i.order_limits) && (
            <>
              <dt title="Order budget, who enforces the per-order cap, the node's size limits, handler timing on the shared event loop">Isolation</dt>
              <dd data-testid="current-isolation"><IsolationInfo dep={cur} /></dd>
            </>
          )}
          <dt>Node</dt>
          <dd className="mono">
            {(multi ? cur.node_state : nd?.state) ?? "—"} · {node.mode ?? "—"} · supervisor {node.supervisor?.state ?? "—"} (restarts {node.supervisor?.restarts ?? 0})
          </dd>
        </dl>

        {many && cur.instances && cur.instances.length > 0 && (
          <div>
            <div className="field"><span className="lbl">Instances ({cur.instances.length}): one independent strategy per coin, sizing applies to each</span></div>
            <div className="tbl-wrap" data-testid="deployment-instances">
              <table className="tbl">
                <thead><tr><th>Coin</th><th>State</th><th>Node strategy id</th><th>Risk cap</th><th>Position cap</th><th>Position</th><th>Detail</th></tr></thead>
                <tbody>
                  {cur.instances.map((i) => {
                    const state = instanceState(i.state);
                    const pos = (positions ?? []).filter((p) => p.instrument_id === i.instrument_id);
                    return (
                      <tr key={i.instrument_id} data-testid="deployment-instance" data-instrument={i.instrument_id} data-state={i.state ?? ""}>
                        <td className="mono">{i.instrument_id}</td>
                        <td><Badge kind={state.kind}>{state.label}</Badge></td>
                        <td className="mono dim">{i.nautilus_strategy_id}</td>
                        <td className="mono dim">{i.risk_cap ?? "—"}</td>
                        <td className="mono dim" data-testid="instance-position-cap">{cur.risk_by_instrument?.[i.instrument_id]?.max_position_qty ?? "—"}</td>
                        <td className="mono" data-testid="instance-position">{positions === null ? "—" : pos.length === 0 ? "flat" : pos.map((p) => `${p.side ?? ""} ${p.quantity}`.trim()).join(", ")}</td>
                        <td className="dim" style={{ fontSize: 12 }}>{i.error ?? ""}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {cur.places_orders && !cur.dry_run && (
          <Alert kind="warn">
            <b>Stops are not exchange orders.</b> Stop loss / take profit / trailing exit are checks inside the strategy: live they read the Bybit mark price once a second and close with a market order (they do not wait for a bar to close; if no mark price arrives they fall back to the last bar). If the node, the strategy or the connection is down, or the computer is off or asleep, nothing protects an open position.
          </Alert>
        )}

        <div>
          <div className="field"><span className="lbl">Open positions{multi ? (many ? ` on ${coins.length} coins` : ` on ${cur.instrument_id}`) : ""} (live, from the monitor)</span></div>
          {mine === null ? (
            <span className="dim">monitor unavailable</span>
          ) : mine.length === 0 ? (
            <span className="dim">None reported{cur.environment !== "demo" && node.key_pairs && !node.key_pairs[cur.environment] ? " (no API keys for this environment: positions are not reconciled)" : ""}.</span>
          ) : (
            <div className="tbl-wrap">
              <table className="tbl stack">
                <thead><tr><th>Instrument</th><th>Side</th><th className="num">Qty</th><th className="num">Entry</th><th className="num">uPnL</th></tr></thead>
                <tbody>
                  {mine.map((p) => (
                    <tr key={p.position_id}>
                      <td className="mono">{p.instrument_id}</td>
                      <td data-label="Side" className={p.side ? `side-${p.side.toLowerCase()}` : ""}>{p.side}</td>
                      <td data-label="Qty" className="num">{p.quantity}</td>
                      <td data-label="Entry" className="num">{p.avg_px_open ?? "—"}</td>
                      <td data-label="uPnL" className="num">{p.unrealized_pnl ? `${p.unrealized_pnl.amount} ${p.unrealized_pnl.currency}` : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="row wrap" style={{ paddingTop: 4, borderTop: "1px solid var(--line)" }}>
          <button className="btn danger" onClick={() => onStop(cur)}>Stop deployment…</button>
          {cur.places_orders && !cur.dry_run && !cur.flatten_only && (
            <button className="btn danger" onClick={() => onFlatten(cur)}>Stop &amp; flatten…</button>
          )}
          {st === "paused" && <button className="btn danger" onClick={() => onResume(cur)}>Resume</button>}
          {onKill && canKill(cur, multi) && (
            <button className="btn danger" data-testid="kill-deployment" title="Emergency stop of THIS deployment: no new orders, cancel its orders, close its positions with market orders, remove the strategy." onClick={() => onKill(cur)}>Kill deployment…</button>
          )}
          {twoNodes && onPromote && nodeOf(cur) === "demo" && !cur.flatten_only && (
            <button className="btn" data-testid="deploy-to-mainnet" title="Open the wizard with this deployment's strategy version, coins, inputs and limits and the target Mainnet. Nothing is sent until you press Deploy." onClick={() => onPromote(cur)}>Deploy to mainnet…</button>
          )}
          {canCompare(cur) && (
            <Link className="btn" data-testid="compare-with-backtest" href={compareHref(cur.id)} title="Replay this deployment's strategy over the period it ran, in a Realistic backtest, and see where the live trades and the backtest differ. Nothing is traded or changed.">Compare with backtest</Link>
          )}
          {multi && onAgain && !cur.flatten_only && (
            <button className="btn" data-testid="deploy-again" title="Open the wizard with this deployment's strategy, version, inputs and limits; you choose a free coin and change what you like" onClick={() => onAgain(cur)}>Deploy again with other settings…</button>
          )}
          <span className="dim" style={{ fontSize: 11.5 }}>Every stop asks for confirmation first.</span>
        </div>
      </div>
    </Panel>
  );
}

// ------------------------------------------------------------------- wizard

/** Patch 3.1: the coins of a request that another deployment already uses (a coin has ONE deployment). */
function CoinConflictAlert({ conflicts, deployed }: { conflicts: CoinConflict[]; deployed?: boolean }) {
  return (
    <Alert kind="bad">
      <div data-testid="coin-conflict-alert" data-source={deployed ? "server" : "client"}>
        <b>{conflicts.length} coin{conflicts.length === 1 ? " is" : "s are"} already in use.</b> A coin can be used by <b>one</b> deployment only (dry runs included).{" "}
        {deployed ? "Nothing was deployed (all or nothing). Remove these coins, or stop the deployment that holds them." : "Remove them from the list, or stop the deployment that holds them first."}
        <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
          {conflicts.map((c) => <li key={c.instrument_id} className="mono" data-testid="coin-conflict-row">{describeConflict(c)}</li>)}
        </ul>
      </div>
    </Alert>
  );
}

interface WizardState {
  strategyId: string;
  version: string;
  instrument: string;
  /** Patch 3.1 (multi engine): every chosen coin; `instrument` is the first */
  coins: string[];
  dryRun: boolean;
  maxNotional: string;
  maxQty: string;
  /** Patch 3.1: the position cap of each coin (multi), in that coin's own units */
  caps: Record<string, string>;
  submitRate: string;
  /** Patch D4: "Leverage (sizing)" for testnet/mainnet (Demo uses the paper account leverage) */
  leverage: string;
}

/** Testnet and Mainnet: said on the last screen before a deployment. */
const SLEEP_NOTE = "While this computer is off or asleep, nothing protects an open position, and an entry order that already waits on the exchange can still be filled.";

function Wizard({ settings, strategies, catalog, current, active: activeDemo, activeMainnet, two, multi: multiEngine, again, liveFeedLimit, sizeCheck, onDeployed }: { sizeCheck: { demo: boolean; mainnet: boolean }; liveFeedLimit: number; settings: SettingsDoc | null; strategies: Strategy[]; catalog: Catalog | null; current: Deployment | null; active: Deployment[]; activeMainnet: Deployment[]; two: TwoNodeState; multi: boolean; again: AgainSeed | null; onDeployed: (r: DeployResponse) => void }) {
  const toast = useToast();
  // Patch D62b: the deploy target. Always Demo when the wizard opens (never remembered); Mainnet only by a click, or by "Deploy to mainnet" (a prefill)
  const [target, setTarget] = useState<NodeId>("demo");
  const twoMode = two.twoNodes;
  const active = twoMode && target === "mainnet" ? activeMainnet : activeDemo; // a coin is used by one deployment PER NODE
  const multi = multiEngine || (twoMode && target === "mainnet"); // the mainnet node always runs the multi engine
  const [step, setStep] = useState(1);
  const [w, setW] = useState<WizardState>({
    strategyId: "",
    version: "",
    instrument: "",
    coins: [],
    dryRun: true,
    maxNotional: "",
    maxQty: "",
    caps: {},
    submitRate: "10/00:00:01",
    leverage: "1",
  });
  const set = (p: Partial<WizardState>) => setW((c) => ({ ...c, ...p }));
  // Patch 3.1: with the multi engine one deployment can run the strategy on several coins
  const selected = multi && w.coins.length > 0 ? w.coins : w.instrument ? [w.instrument] : [];
  const many = multi && selected.length > 1;
  const setCoins = (ids: string[]) => {
    set({ coins: ids, instrument: ids[0] ?? "" });
    setPreview(null);
  };
  const conflicts: CoinConflict[] = multi ? coinConflicts(selected, active) : [];
  const capIssue = multi ? capProblem(active, selected.length) : null;
  const [serverConflicts, setServerConflicts] = useState<CoinConflict[]>([]);
  const [versions, setVersions] = useState<VersionRow[]>([]);
  const [ver, setVer] = useState<Version | null>(null);
  // Patch 2.1: the strategy's input parameters (declared by the compiled version) and what the user typed
  const [inputTexts, setInputTexts] = useState<Record<string, string>>({});
  // Patch 3.2: the deployment's name (generated until the user edits it) and the running deployment this one was copied from
  const [labelText, setLabelText] = useState("");
  const [labelEdited, setLabelEdited] = useState(false);
  const [reference, setReference] = useState<{ label: string; values: Record<string, number> } | null>(null);
  // Patch D78: the inputs a recompile put back to their defaults (named in a notice); cleared by any pick of the owner
  const [resetNames, setResetNames] = useState<string[]>([]);
  const inputSpecs = ver?.info?.inputs ?? [];
  const inputsNow = collectInputs(inputSpecs, inputTexts);
  const [preview, setPreview] = useState<DeployResponse | null>(null);
  // order-size warnings fetched silently (validate-only) when the Review step opens; non-blocking
  const [sizing, setSizing] = useState<SizingWarning[]>([]);
  // Patch 5.3: other non-blocking notices of the same request (kronos_forecaster_unreachable); never disable Deploy
  const [notices, setNotices] = useState<DeployWarning[]>([]);
  const [sizingSummary, setSizingSummary] = useState<SizingSummary | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [browse, setBrowse] = useState(false);
  // Patch D63: the limits of the last mainnet deployment of this strategy fill the fields the owner has not typed in yet
  const typedFields = useRef<Set<string>>(new Set());
  const rememberedCache = useRef<Map<string, RememberedLimits>>(new Map());
  const [remembered, setRemembered] = useState<{ key: string; rem: RememberedLimits; coins: string[] } | null>(null);
  const [lookupTick, setLookupTick] = useState(0);
  const typed = (name: string) => typedFields.current.add(name);

  // list every strategy: the current draft may not compile while older versions do
  const compiled = strategies;
  const [noCompiled, setNoCompiled] = useState(false);
  const latestSelection = useRef("");
  // Patch D83: counts every pick of the owner, so that the answer of an older selection is never acted on
  const selectionSeq = useRef(0);
  // the click of "Deploy again" / "Deploy to mainnet" whose copy is still being loaded (a new token per click), else null
  const copyPending = useRef<object | null>(null);
  // Patch D83: from the recompile until the repeated Validate is answered nothing can be sent by a button
  const [checking, setChecking] = useState(false);
  const checkSeq = useRef(0);
  // Patch D83: a version of an older compiler is compiled again by the wizard itself. `mismatch`: it stopped and says why;
  // `compiledNote`: what it did. Both go with the next pick.
  const [mismatch, setMismatch] = useState<{ version: number; m: Mismatch; reason: StopReason } | null>(null);
  const [compiledNote, setCompiledNote] = useState<CompiledNote | null>(null);
  const forgetCompile = () => {
    selectionSeq.current += 1;
    copyPending.current = null; // a pick by hand cancels a copy on its way
    setMismatch(null);
    setCompiledNote(null);
  };
  const places = ver?.info?.places_orders ?? false;
  // Patch D45: the other coins the version reads (Market bars blocks): they cannot be traded by the same deployment
  const otherFeeds = feedsOf(ver?.info?.feeds);
  const otherIds = otherFeeds.map((x) => x.instrument_id);
  // Patch 1.1b: second candles have no exchange history (live warm-up) and need the instrument to record them
  const secondInterval = ver?.info?.interval;
  const warm = liveWarmup(secondInterval, ver?.info?.warmup_bars);
  const [marketDoc, setMarketDoc] = useState<MarketDataDoc | null>(null);
  const catalogIds = new Set((catalog?.instruments ?? []).map((i) => i.instrument_id));
  useEffect(() => {
    if (!warm) return;
    let cancelled = false;
    api
      .get<MarketDataDoc>("/settings/market-data")
      .then((d) => !cancelled && setMarketDoc(d))
      .catch(() => !cancelled && setMarketDoc(null)); // unknown: the API still refuses at validate / deploy
    return () => {
      cancelled = true;
    };
  }, [!!warm, w.strategyId, w.version]); // eslint-disable-line react-hooks/exhaustive-deps
  const secondProblem = warm
    ? multi
      ? (selected.map((c) => secondRecordingProblem(marketDoc, c, secondInterval)).find((x) => !!x) ?? null)
      : secondRecordingProblem(marketDoc, w.instrument, secondInterval)
    : null;
  const noCatalog = selected.filter((c) => !catalogIds.has(c));
  // The deployment always follows the ACTIVE mode (Settings); it is only ever read here, never chosen.
  // Patch D62b: with a second node the target decides the environment (Demo = paper node, Mainnet = the second node's environment)
  const mode: Environment | null = twoMode ? (target === "mainnet" ? two.environment : "demo") : settings ? settings.mode.selected : null; // null: migration pending, nothing chosen yet
  const paper = twoMode ? target === "demo" : settings ? mode === "demo" && settings.mode.source !== "env" : false;
  const switching = twoMode ? false : settings ? isSwitching(settings.mode) : false;
  const mainnetBlocked = twoMode && target === "mainnet" && !two.usable;
  const keyStatus = settings && (mode === "testnet" || mode === "mainnet") ? settings.keys[mode] : null;
  const hasKeys = mode === "demo" ? true : !!keyStatus?.set;
  const needKeys = places && !w.dryRun;
  const keyProblem = needKeys && !hasKeys;
  const mainnet = mode === "mainnet";
  const gate = settings?.mainnet_gate ?? null;
  const [deployErr, setDeployErr] = useState<DeployErrorInfo | null>(null);
  const chooseTarget = (t: NodeId) => {
    if (t === target) return;
    setTarget(t);
    setPreview(null);
    setDeployErr(null);
    setServerConflicts([]);
  };

  // Responses of an older selection are ignored (quick strategy/version switching): `latestSelection`
  // always holds "<strategy>:<version>" of the newest choice.
  async function pickStrategy(id: string) {
    latestSelection.current = `${id}:`;
    forgetCompile();
    setReference(null);
    setResetNames([]);
    set({ strategyId: id, version: "" });
    setVer(null);
    setVersions([]);
    setNoCompiled(false);
    setPreview(null);
    if (!id) return;
    try {
      const list = await api.get<{ versions: VersionRow[] }>(`/strategies/${seg(id)}/versions`);
      if (!latestSelection.current.startsWith(`${id}:`)) return;
      const ok = list.versions.filter((v) => v.compile_ok).sort((a, b) => b.version - a.version);
      setVersions(ok);
      setNoCompiled(ok.length === 0);
      if (ok[0]) await pickVersion(id, String(ok[0].version));
    } catch (e) {
      toast.error(e, "Could not load versions");
    }
  }
  async function pickVersion(id: string, v: string): Promise<Version | null> {
    latestSelection.current = `${id}:${v}`;
    forgetCompile();
    setReference(null);
    setResetNames([]);
    set({ strategyId: id, version: v });
    setVer(null);
    setPreview(null);
    try {
      const full = await api.get<Version>(`/strategies/${seg(id)}/versions/${seg(v)}`);
      if (latestSelection.current !== `${id}:${v}`) return null;
      setVer(full);
      setInputTexts(initialInputTexts(full.info?.inputs ?? []));
      set({ instrument: full.info?.instrument_id ?? "", coins: full.info?.instrument_id ? [full.info.instrument_id] : [], strategyId: id, version: v });
      return full;
    } catch (e) {
      toast.error(e, "Could not load the version");
      return null;
    }
  }

  // Patch 3.2: "Deploy again with other settings": the same strategy, version, inputs and limits as a running
  // deployment; the coin is left empty (a coin has one deployment) and the user changes what they like
  useEffect(() => {
    if (!again) return;
    let cancelled = false;
    const key = `${again.strategy_id}:${again.version}`;
    latestSelection.current = key;
    selectionSeq.current += 1; // Patch D83: a pick (see forgetCompile)
    const token = {};
    copyPending.current = token;
    // this click's copy is over, however it ended (a later click has its own token)
    const settled = () => {
      if (copyPending.current === token) copyPending.current = null;
    };
    (async () => {
      try {
        const [list, full] = await Promise.all([
          api.get<{ versions: VersionRow[] }>(`/strategies/${seg(again.strategy_id)}/versions`),
          api.get<Version>(`/strategies/${seg(again.strategy_id)}/versions/${seg(String(again.version))}`),
        ]);
        if (cancelled || latestSelection.current !== key) return settled();
        // Patch D83: the form changes now: what was asked while the copy loaded belongs to the old form
        selectionSeq.current += 1;
        settled();
        setDeployErr(null);
        setVersions(list.versions.filter((v) => v.compile_ok).sort((a, b) => b.version - a.version));
        setNoCompiled(false);
        setVer(full);
        const specs = full.info?.inputs ?? [];
        const texts = initialInputTexts(specs);
        for (const s of specs) if (s.name in again.inputs) texts[s.name] = inputText(again.inputs[s.name]);
        setInputTexts(texts);
        setReference({ label: again.from_label, values: again.inputs });
        setResetNames([]);
        setMismatch(null);
        setCompiledNote(null);
        // Patch D62b: "Deploy to mainnet" copies the coins and their caps too (the same coins run on the other node); "deploy again" keeps the node of the deployment
        const promoted = again.instruments !== undefined && again.instruments.length > 0;
        const caps: Record<string, string> = {};
        for (const [coin, c] of Object.entries(again.risk_by_instrument ?? {})) if (c.max_position_qty > 0) caps[coin] = String(c.max_position_qty);
        setTarget(again.target === "mainnet" ? "mainnet" : "demo");
        typedFields.current = new Set(); // a copied form: nothing in it was typed by the owner
        setLookupTick((t) => t + 1); // look the remembered limits up again for the copied form
        setW({
          strategyId: again.strategy_id,
          version: String(again.version),
          instrument: promoted ? (again.instruments?.[0] ?? "") : "",
          coins: promoted ? [...(again.instruments ?? [])] : [],
          dryRun: again.dry_run,
          maxNotional: again.risk.max_order_notional ? String(again.risk.max_order_notional) : "",
          maxQty: promoted && (again.instruments?.length ?? 0) === 1 && again.risk.max_position_qty ? String(again.risk.max_position_qty) : "", // in the units of the NEW coin: it needs its own cap
          caps: promoted ? caps : {},
          submitRate: again.risk.max_order_submit_rate ?? "10/00:00:01",
          leverage: String(again.sizing_leverage),
        });
        setLabelText("");
        setLabelEdited(false);
        setPreview(null);
        setServerConflicts([]);
        setStep(2);
      } catch (e) {
        settled();
        if (!cancelled) toast.error(e, "Could not copy the deployment");
      }
    })();
    return () => {
      cancelled = true;
      settled();
    };
    // only a new click (nonce) re-applies the seed
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [again?.nonce]);

  const riskProblems: string[] = [];
  const n = Number(w.maxNotional);
  const q = Number(w.maxQty);
  const capOf = (c: string): number | null => {
    const t = (w.caps[c] ?? "").trim();
    const v = Number(t);
    return t && Number.isFinite(v) && v > 0 ? v : null;
  };
  const capsList = selected.map((c) => ({ coin: c, cap: capOf(c) }));
  if (places) {
    if (!(w.maxNotional.trim() && n > 0 && Number.isFinite(n))) riskProblems.push("Max order notional (USDT) is required and must be > 0.");
    if (!many && !(w.maxQty.trim() && q > 0 && Number.isFinite(q))) riskProblems.push("Max position quantity is required and must be > 0.");
    for (const c of many ? selected : []) {
      if (capOf(c) === null) riskProblems.push(`Max position quantity of ${c} is required and must be > 0 (in that coin's own units).`);
    }
    const m = /^(\d+)\/(\d{2}):(\d{2}):(\d{2})$/.exec(w.submitRate);
    if (!m) riskProblems.push("Submit rate must look like 10/00:00:01.");
    else {
      const secs = Number(m[2]) * 3600 + Number(m[3]) * 60 + Number(m[4]);
      if (secs === 0 || Number(m[1]) / secs < 10) riskProblems.push("Submit rate must allow at least 10 orders per second (exits are chunked).");
    }
  }
  // Patch D4: the sizing leverage is only chosen here on testnet/mainnet; Demo uses the Settings leverage
  const lev = parseLeverage(w.leverage);
  const paperLeverage = settings?.paper.leverage ?? 1;
  if (places && !paper && lev.error) riskProblems.push(lev.error);
  if (inputsNow.values === null) riskProblems.push("Fix the input parameters (red fields).");
  const risk: RiskLimits = places ? { max_order_notional: n, max_position_qty: many ? (capOf(selected[0]) ?? 0) : q, max_order_submit_rate: w.submitRate } : {};

  const request = (validateOnly: boolean): DeployRequest => ({
    strategy_id: w.strategyId,
    version: Number(w.version),
    code_sha256: ver?.code_sha256 ?? undefined,
    // sent so that a stale page can never deploy into a mode the user did not see (409 environment_mismatch)
    environment: mode ?? undefined,
    instrument_id: w.instrument,
    ...(many ? { instrument_ids: selected } : {}),
    risk,
    ...(many && places ? { risk_by_instrument: Object.fromEntries(capsList.filter((x) => x.cap !== null).map((x) => [x.coin, { max_position_qty: x.cap as number }])) } : {}),
    dry_run: w.dryRun,
    validate_only: validateOnly,
    ...(places && !paper && lev.value !== null ? { sizing_leverage: lev.value } : {}),
    ...(inputSpecs.length > 0 && inputsNow.values ? { inputs: inputsNow.values } : {}),
    ...(labelEdited && labelText.trim() ? { label: labelText.trim() } : {}),
  });

  // Patch D83: what the wizard holds right now, read after an await (never the values of the click)
  const form = useRef({ strategyId: "", version: "", instrument: "", coins: [] as string[], selected: [] as string[], inputSpecs, inputTexts, reference });
  useEffect(() => {
    form.current = { strategyId: w.strategyId, version: w.version, instrument: w.instrument, coins: w.coins, selected, inputSpecs, inputTexts, reference };
  });
  const clickRunning = useRef(false); // Validate or Deploy is in flight: it meets the refusal itself
  const recompiling = useRef(false);
  const autoTried = useRef(new Set<string>()); // "<strategy>:<version>" the wizard has compiled by itself (or tried to)
  const [validateRound, setValidateRound] = useState(0); // asks for the one repeated validation, with the new state
  const [sizingRound, setSizingRound] = useState(0); // asks for the size check again (the version number may be the same)

  /** Compile the version again and select the result. It never deploys. `step` "button": the owner pressed Recompile. */
  async function recompile(step: Step | "button", m: Mismatch) {
    const start = form.current;
    const sid = start.strategyId;
    const from = Number(start.version);
    const seq = selectionSeq.current;
    // the owner moved on: another pick, a copy on its way into the form, or another version in the form
    const dropped = () =>
      seq !== selectionSeq.current ||
      copyPending.current !== null ||
      form.current.strategyId !== sid ||
      form.current.version !== String(from);
    recompiling.current = true;
    setBusy(true);
    setConfirming(false); // the version under an open confirmation is about to change
    setMismatch(null);
    setCompiledNote(null);
    setDeployErr(null);
    setPreview(null);
    let failure: string | null = null;
    let error: unknown = null;
    let done: { to: number; created?: boolean; rows: VersionRow[]; full: Version } | null = null;
    let answered = false; // the compile itself went through
    let atLimit = false; // saving one more version would delete one: only a person's click does that
    let sent = false; // the compile was asked for
    try {
      if (step !== "button" && m.deployed) {
        const all = await api.get<{ versions: VersionRow[] }>(`/strategies/${seg(sid)}/versions`);
        atLimit = saveWouldDelete(all.versions.map((v) => v.version), [from]);
      }
      if (!atLimit && !dropped()) {
        sent = true;
        if (step !== "button") autoTried.current.add(`${sid}:${from}`);
        const r = await api.post<{ version: number; created?: boolean; ok?: boolean; persisted?: boolean; errors?: { message?: string }[] }>(`/strategies/${seg(sid)}/compile`, {
          version: from,
          as_new_version: true,
        });
        failure = compileFailure(r);
        if (failure === null) {
          answered = true;
          const [list, full] = await Promise.all([
            api.get<{ versions: VersionRow[] }>(`/strategies/${seg(sid)}/versions`),
            api.get<Version>(`/strategies/${seg(sid)}/versions/${seg(String(r.version))}`),
          ]);
          done = { to: r.version, created: r.created, rows: list.versions.filter((v) => v.compile_ok).sort((a, b) => b.version - a.version), full };
        } else error = new Error(failure);
      }
    } catch (e) {
      error = e;
      failure = e instanceof Error ? e.message : String(e);
      if (answered) failure = `the new version could not be loaded (${failure})`;
    }
    recompiling.current = false;
    setBusy(false);
    // Patch D78: what the owner set stays: the "Deploying again from" reference, the coins and every typed input the new version still has
    const now = form.current;
    const kept = done ? keepInputs(start.inputSpecs, now.inputTexts, done.full.info?.inputs ?? []) : null;
    const next = afterRecompile(step, {
      stale: dropped(),
      full: atLimit,
      to: done?.to ?? from,
      failure,
      reset: kept?.reset ?? [],
      coinsBefore: start.selected,
      coinsAfter: now.selected,
    });
    if (next.kind === "ignore") {
      toast.info(sent ? `You picked something else while version ${from} was being compiled again. Nothing was deployed.` : `You picked something else, so version ${from} was not compiled again. Nothing was deployed.`);
      return;
    }
    if (done && kept) {
      autoTried.current.add(`${sid}:${done.to}`);
      latestSelection.current = `${sid}:${done.to}`;
      setVersions(done.rows);
      setNoCompiled(false);
      setVer(done.full);
      setInputTexts(kept.texts);
      setResetNames(kept.reset);
      setReference(now.reference);
      set({ version: String(done.to), instrument: now.instrument, coins: now.coins });
      setServerConflicts([]);
      setSizingRound((n) => n + 1);
    }
    if (step === "button") {
      if (done) toast.success(!m.deployed ? `Version ${done.to} recompiled` : done.created ? `Saved as version ${done.to}` : `Version ${done.to} already holds this compile`);
      else toast.error(error, "Recompile failed");
    }
    if (next.kind === "stop") {
      setMismatch({ version: from, m, reason: next.reason });
      return;
    }
    if (done) setCompiledNote({ strategyId: sid, from, to: done.to, stored: m.stored, current: m.current });
    if (next.repeat === "validate") {
      checkSeq.current = selectionSeq.current;
      setChecking(true);
      setValidateRound((n) => n + 1);
    }
  }

  function stopAgain(m: Mismatch) {
    setConfirming(false);
    setDeployErr(null);
    setCompiledNote(null);
    setMismatch((cur) => cur ?? { version: Number(form.current.version), m, reason: { kind: "again" } });
  }

  const olderOf = (e: unknown) => (e instanceof ApiError ? olderCompiler(e.code, e.payload) : null);

  /** A refused Validate or Deploy. `tried`: this is the repeated step, there is no second automatic recompile. */
  async function refused(e: unknown, title: string, step: Step, tried: boolean, seq: number) {
    const m = olderOf(e);
    const action = onRefusal(m, { stale: seq !== selectionSeq.current, tried });
    if (action === "report") return reportDeployError(e, title);
    if (action === "ignore" && step === "deploy") toast.info("The deploy was refused after you picked something else. Nothing was deployed.");
    if (!m || action === "ignore") return;
    setServerConflicts([]);
    if (action === "recompile") await recompile(step, m);
    else stopAgain(m);
  }

  /** The silent size check of the Review step was refused. */
  function sizingRefused(e: unknown, seq: number) {
    const m = olderOf(e);
    if (!m || clickRunning.current || recompiling.current) return;
    const tried = autoTried.current.has(`${form.current.strategyId}:${form.current.version}`);
    const action = onRefusal(m, { stale: seq !== selectionSeq.current, tried });
    if (action === "recompile") void recompile("sizing", m);
    else if (action === "stop") stopAgain(m);
  }

  function reportDeployError(e: unknown, title: string) {
    setServerConflicts([]);
    if (e instanceof ApiError && e.code === "instrument_in_use") {
      const found = conflictsFromPayload(e.payload);
      setServerConflicts(found);
      setConfirming(false); // the alert is on the Review step
      setMismatch(null);
      setDeployErr(null);
      toast.info(`${found.length || "Some"} coin${found.length === 1 ? " is" : "s are"} already in use: nothing was deployed.`);
      return;
    }
    const feedText = e instanceof ApiError ? feedDeployError(e.code, e.message, e.payload) : null;
    if (e instanceof ApiError && feedText) {
      setMismatch(null);
      setConfirming(false); // the block is on the Review step
      setDeployErr({ code: e.code, message: feedText, settingsLink: false });
      toast.info(feedText);
      return;
    }
    const problems = e instanceof ApiError && Array.isArray(e.payload.problems) ? (e.payload.problems as { message?: string }[]) : null;
    const multiCodes = ["multi_instrument_needs_multi_engine", "too_many_deployments", "duplicate_instrument", "position_cap_required", "slot_collision"];
    const special: DeployErrorInfo | null =
      e instanceof ApiError && problems && problems.length > 0
        ? { code: e.code, message: `No coin was deployed. ${problems.map((x) => x.message ?? "").filter(Boolean).join(" · ")}`, settingsLink: false }
        : e instanceof ApiError && multiCodes.includes(e.code)
          ? { code: e.code, message: e.message, settingsLink: false }
          : e instanceof ApiError
            ? mapDeployError(e)
            : null;
    setMismatch(null);
    setDeployErr(special);
    if (special?.code === NODE_NEEDS_RESTART_CODE) setConfirming(false); // the block is on the Review step: show it, not the confirmation dialog
    if (special) toast.info(special.message);
    else toast.error(e, title);
  }

  async function validate(repeated = false) {
    const seq = selectionSeq.current;
    clickRunning.current = true;
    setBusy(true);
    setDeployErr(null);
    setServerConflicts([]);
    setMismatch(null);
    try {
      const r = await api.post<DeployResponse>("/deployments", request(true));
      if (seq === selectionSeq.current) setPreview(r);
    } catch (e) {
      setPreview(null);
      await refused(e, "Validation failed", "validate", repeated, seq);
    } finally {
      clickRunning.current = false;
      setBusy(false);
      if (repeated) setChecking(false);
    }
  }
  // Patch D83: runs after the recompiled version is in the wizard, so the request is what the screen shows
  useEffect(() => {
    if (validateRound === 0) return;
    const t = setTimeout(() => {
      if (checkSeq.current !== selectionSeq.current) setChecking(false); // the owner picked something else meanwhile
      else void validate(true);
    }, 0);
    return () => clearTimeout(t);
    // one run per round
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [validateRound]);

  async function deploy() {
    const seq = selectionSeq.current;
    clickRunning.current = true;
    setBusy(true);
    setDeployErr(null);
    setServerConflicts([]);
    setMismatch(null);
    try {
      const r = await api.post<DeployResponse>("/deployments", request(false));
      toast.success(`Version ${w.version}: ${r.note ?? "Deployment published"}`);
      setCompiledNote(null);
      setConfirming(false);
      setPreview(null);
      setRemembered(null);
      rememberedCache.current.clear(); // this deployment is now the last one: ask again next time
      setStep(1);
      setTarget("demo"); // the next deployment starts on Demo again
      onDeployed(r);
    } catch (e) {
      await refused(e, "Deploy rejected", "deploy", false, seq);
    } finally {
      clickRunning.current = false;
      setBusy(false);
    }
  }

  // Review step: ask the (write-nothing) validate endpoint for order-size warnings. Failures are ignored
  // here - the explicit "Validate" / "Deploy" buttons report the real errors.
  const reviewing = step === 4 && places && mode !== null && !keyProblem && !switching && !mainnetBlocked;
  useEffect(() => {
    if (!reviewing || checking) return; // Patch D83: after a recompile the repeated Validate goes first
    let cancelled = false;
    const seq = selectionSeq.current;
    api
      .post<{ sizing_warnings: SizingWarning[]; sizing_summary?: SizingSummary | null; warnings?: DeployWarning[] }>("/deployments/sizing", request(true))
      .then((r) => {
        if (cancelled) return;
        setSizing(r.sizing_warnings ?? []);
        setNotices(r.warnings ?? []);
        setSizingSummary(r.sizing_summary ?? null);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setSizing([]);
        setNotices([]);
        setSizingSummary(null);
        sizingRefused(e, seq);
      });
    return () => {
      cancelled = true;
    };
    // `request` only reads the wizard fields listed here
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reviewing, target, w.strategyId, w.version, w.instrument, selected.join(","), w.dryRun, w.maxNotional, w.maxQty, w.submitRate, w.leverage, sizingRound, checking]);
  // Patch D63: on Mainnet (and only there) the last mainnet limits of this strategy and coins are asked once per strategy and coin
  // set. They fill only the fields the owner has not typed in, and the note beside the fields says so. A failed lookup is ignored.
  const askCoins = askableCoins(selected) ? selected : [];
  const rememberedFor = mainnet && places && w.strategyId && askCoins.length > 0 ? rememberedKey(w.strategyId, askCoins) : "";
  useEffect(() => {
    if (!rememberedFor) return;
    let cancelled = false;
    const apply = (rem: RememberedLimits) => {
      if (cancelled || !rem.found) return;
      const { patch, filled } = fillableFields(rem, askCoins, typedFields.current);
      if (filled.length > 0) {
        setW((c) => ({ ...c, ...patch, caps: { ...c.caps, ...patch.caps } }));
        setPreview(null);
        setRemembered({ key: rememberedFor, rem, coins: askCoins });
      }
    };
    const known = rememberedCache.current.get(rememberedFor);
    (known
      ? Promise.resolve(known)
      : api.get<RememberedLimits>(rememberedPath(w.strategyId, askCoins)).then((r) => {
          rememberedCache.current.set(rememberedFor, r);
          return r;
        })
    )
      .then(apply)
      .catch(() => {
        rememberedCache.current.set(rememberedFor, { found: false }); // ignored: the fields stay as they are
      });
    return () => {
      cancelled = true;
    };
    // one answer per strategy and coin set
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rememberedFor, lookupTick]);
  const summaryShown = preview?.sizing_summary ?? (reviewing ? sizingSummary : null);
  const sizingShown = preview?.sizing_warnings ?? (reviewing ? sizing : []);
  const noticesShown = preview?.warnings ?? (reviewing ? notices : []);

  const strategyName = strategies.find((s) => s.id === w.strategyId)?.name ?? "";
  const autoLabel = ver && strategyName ? defaultLabel(strategyName, w.version, selected, inputSpecs.length > 0 ? inputsNow.values : null, inputSpecs) : "";
  const sameStrategyCount = multi && w.strategyId ? sameStrategyDeployed(active, w.strategyId, w.version) : 0;
  const locked = busy || checking;
  const canNext1 = !!w.strategyId && !!w.version && !!ver;
  const canNext2 = !!settings && mode !== null && !!w.instrument && !keyProblem && !switching && !secondProblem && conflicts.length === 0 && !capIssue && !mainnetBlocked;
  const canNext3 = riskProblems.length === 0;
  const modeText = !places ? "log-only (places no orders)" : w.dryRun ? "DRY-RUN: strategy logs what it would do, orders disabled" : "ORDERS ENABLED";

  return (
    <Panel title="Deploy wizard" className={mainnet ? "mainnet-card" : ""}>
      <div className="steps">
        {["Strategy", "Target", "Risk limits", "Review"].map((s, i) => (
          <div key={s} className={`step ${step === i + 1 ? "on" : step > i + 1 ? "done" : ""}`}>
            <span className="n">{step > i + 1 ? "✓" : i + 1}</span>
            {s}
          </div>
        ))}
      </div>

      {!multi && !twoMode && current && <Alert kind="warn">A deployment is already active. A new one <b>supersedes</b> it (the node restarts).</Alert>}
      {multi && active.length > 0 && (
        <Alert kind="info">
          <span data-testid="coins-in-use">{active.length} deployment{active.length === 1 ? " is" : "s are"} active. A coin can be used by <b>one</b> deployment only (dry runs included): a new deployment is added next to them without restarting the node, but a coin that is already in use is refused. In use: <span className="mono">{active.flatMap((d) => deploymentCoins(d)).join(", ")}</span>.</span>
        </Alert>
      )}

      {multi && again && reference && (
        <Alert kind="info">
          <span data-testid="again-note">
            {again.instruments !== undefined && again.instruments.length > 0 && target === "mainnet" ? (
              <span data-testid="promote-note"><b>Deploying to mainnet from {reference.label}.</b> Strategy version, coins, inputs and limits are copied and the target is Mainnet (real money). Check them, then press Deploy. Nothing has been sent yet.</span>
            ) : (
              <><b>Deploying again from {reference.label}.</b> Strategy, version, inputs and limits are copied; choose a coin that no deployment uses and change the inputs you want. The new deployment runs next to it with its own state.</>
            )}
          </span>
        </Alert>
      )}

      {step === 1 && (
        <div className="col gap-12 mt-12">
          <div className="grid c2" style={{ gridTemplateColumns: "1fr 120px" }}>
            <Field label="Strategy (compiled only)">
              <select className="select" value={w.strategyId} onChange={(e) => pickStrategy(e.target.value)}>
                <option value="">— choose —</option>
                {compiled.map((s) => <option key={s.id} value={s.id}>{s.name}{s.compile_ok ? "" : " (current draft has errors)"}</option>)}
              </select>
            </Field>
            <Field label="Version">
              <select className="select" value={w.version} onChange={(e) => pickVersion(w.strategyId, e.target.value)}>
                {versions.map((v) => <option key={v.version} value={v.version}>v{v.version}</option>)}
              </select>
            </Field>
          </div>
          {compiled.length === 0 && <Alert kind="warn">No strategy yet. Build and compile one in the Builder first.</Alert>}
          {noCompiled && <Alert kind="warn">This strategy has no compiled version. Open it in the Builder, fix the errors and compile it.</Alert>}
          {ver && (
            <dl className="kv">
              <dt>Market</dt><dd className="mono">{ver.info?.instrument_id} · {ver.info?.interval}</dd>
              {otherFeeds.length > 0 && (
                <>
                  <dt>Other coins</dt>
                  <dd data-testid="wizard-feeds">
                    <span className="mono">{deploymentFeedsText(otherFeeds)}</span> <span className="dim">(read only, never traded)</span>
                    {extraFeedsNeedText(ver.info?.needs_node) && <div className="dim" style={{ fontSize: 12 }} data-testid="wizard-feeds-need">{extraFeedsNeedText(ver.info?.needs_node)}</div>}
                  </dd>
                </>
              )}
              <dt>Orders</dt><dd>{places ? <Badge kind="warn">places orders ({ver.info?.order_action_nodes?.join(", ")})</Badge> : <Badge>log-only</Badge>}</dd>
              <dt>Warm-up</dt>
              <dd className="mono" data-testid="warmup-line">{warm ? warm.text : `${ver.info?.warmup_bars} bars`}</dd>
              {ver.info?.warmup_bars_other !== undefined && (
                <>
                  <dt>Volume blocks</dt>
                  <dd data-testid="volume-prewarm-line">
                    Pre-warmed from klines at start (Data catalog, Bybit for the recent part; second candles use 1-minute klines; not on testnet), so the other blocks need only {ver.info.warmup_bars_other} bars of history.
                    {" "}If no klines are reachable the full {ver.info.warmup_bars}-bar history is loaded instead (slower start).
                  </dd>
                </>
              )}
              {ver.info?.native_warmup?.enabled && ver.info.native_warmup.slots.length > 0 && (
                <>
                  <dt>Longer timeframes</dt>
                  <dd data-testid="native-warmup-line">
                    Start from their own klines (Data catalog, Bybit for the recent part; not on testnet): {ver.info.native_warmup.slots.map((x) => `${shortInterval(x.interval)} × ${x.bars}`).join(", ")},
                    {" "}instead of the {ver.info.warmup_bars}-bar aggregated history. If they cannot be fetched the longer history is loaded instead.
                  </dd>
                </>
              )}
              <dt>Code hash</dt><dd className="mono" style={{ fontSize: 11 }}>{ver.code_sha256}</dd>
            </dl>
          )}
          <div className="row"><div className="sp" /><button className="btn primary" disabled={!canNext1} onClick={() => setStep(2)}>Next →</button></div>
        </div>
      )}

      {step === 2 && (
        <div className="col gap-12 mt-12">
          <div className="field"><span className="lbl">{twoMode ? "Deploy target" : "Environment (active mode)"}</span></div>
          {twoMode && (
            <div className="col gap-12" data-testid="deploy-target">
              <div className="mode-grid" role="radiogroup" aria-label="Deploy target">
                <button type="button" role="radio" aria-checked={target === "demo"} className={`mode-opt demo${target === "demo" ? " on" : ""}`} data-testid="target-demo" onClick={() => chooseTarget("demo")}>
                  <span className="t">Demo (paper)</span>
                  <span className="dim" style={{ fontSize: 12.5 }}>Simulated fills on the local paper account. No keys needed, no order reaches an exchange.</span>
                </button>
                <button type="button" role="radio" aria-checked={target === "mainnet"} className={`mode-opt mainnet${target === "mainnet" ? " on" : ""}`} disabled={!two.usable && target !== "mainnet"} data-testid="target-mainnet" title={two.usable ? undefined : two.blockers.map((b) => b.text).join(" ")} onClick={() => chooseTarget("mainnet")}>
                  <span className="t" style={{ color: "var(--short)" }}>{two.environment === "mainnet" ? "Mainnet (real money)" : "Testnet node (test run)"}</span>
                  <span className="dim" style={{ fontSize: 12.5 }}>{two.environment === "mainnet" ? "The mainnet node trades real money on the exchange account." : "The second node runs on the Bybit testnet (virtual funds)."}</span>
                  {!two.usable && <span style={{ fontSize: 12, color: "var(--amber-hi)", fontWeight: 600 }} data-testid="target-mainnet-reason">{two.blockers[0]?.text ?? "Not available."}</span>}
                </button>
              </div>
              {target === "mainnet" && two.blockers.length > 0 && (
                <Alert kind="bad">
                  <div data-testid="mainnet-blockers">
                    <b>The mainnet node cannot take a deployment yet:</b>
                    <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                      {two.blockers.map((b) => <li key={b.code} data-code={b.code}>{b.text}</li>)}
                    </ul>
                    <div style={{ marginTop: 6 }}><Link href="/settings">See the steps in Settings →</Link></div>
                  </div>
                </Alert>
              )}
            </div>
          )}
          {twoMode ? null : !settings ? (
            <Spinner label="Loading the active mode…" />
          ) : (
            <div className={`env-card ${mode} on`} style={{ cursor: "default" }}>
              <span className="row wrap">
                <span className="t" style={mode === "mainnet" ? { color: "var(--short)" } : undefined}>{paper ? "Demo · paper" : mode ? MODE_LABEL[mode] : "not chosen"}</span>
                <EnvBadge env={mode} paper={paper} />
                <span className="sp" />
                <Link href="/settings">change in Settings →</Link>
              </span>
              {mode === "demo" ? (
                <span className="dim" style={{ fontSize: 12 }}>No keys needed - simulated fills on the local paper account. No order is sent to any exchange.</span>
              ) : (
                <span className="row wrap">
                  <span className="dim" style={{ fontSize: 12 }}>API keys:</span>
                  {keyStatus?.set ? (
                    <Badge kind="ok">{keyStatus.source === "env" ? "set (fallback pair from .env)" : `set · …${keyStatus.last4 ?? "????"}`}</Badge>
                  ) : (
                    <Badge kind="bad">not set</Badge>
                  )}
                </span>
              )}
            </div>
          )}
          {!twoMode && settings && mode === null && <Alert kind="warn"><b>No mode has been chosen yet.</b> <Link href="/settings">Choose the mode in Settings</Link> (one-time migration) before deploying.</Alert>}
          {switching && settings && mode && <Alert kind="warn">The node is still switching to {MODE_LABEL[mode]} (running {settings.mode.running ? MODE_LABEL[settings.mode.running] : "?"}). Deploy after it has restarted.</Alert>}
          {mode && mode !== "demo" && !hasKeys && !mainnetBlocked && (
            <p className="dim" style={{ margin: 0, fontSize: 12 }}>Without keys only dry-run and log-only deployments work. <Link href="/settings">Add the {MODE_LABEL[mode]} API keys in Settings</Link>.</p>
          )}
          {mainnet && (
            <Alert kind="bad">
              <b>MAINNET trades real money.</b> It needs Real-money trading switched on in <Link href="/settings">Settings</Link>, saved mainnet API keys and both size limits.
              {gate?.set === true ? " Real-money trading is on." : gate?.set === false ? " Real-money trading is OFF, so the API will refuse a mainnet deployment. Turn it on in Settings, Real-money trading." : " Whether it is on is not known (node unavailable)."}
            </Alert>
          )}
          {multi ? (
            <div className="col gap-12">
              <div className="field">
                <span className="lbl">Instruments (one independent strategy instance per coin)</span>
                <span className="dim" style={{ fontSize: 12 }}>
                  Order-enabled deployments are limited to LINEAR instruments{mode === "demo" ? " quoted in USDT (the paper account currency)" : ""}. A coin can be used by one deployment only; at most {MAX_INSTANCES} instances run in total.
                </span>
              </div>
              <div className="row wrap" style={{ gap: 6 }} data-testid="coin-chips">
                {selected.length === 0 && <span className="dim">no coin chosen</span>}
                {selected.map((c) => {
                  const taken = conflicts.some((x) => x.instrument_id === c);
                  return (
                    <span key={c} className={`badge ${taken ? "bad" : ""}`} data-testid="coin-chip" data-coin={c}>
                      {c}{taken ? " · in use" : ""}
                      <button type="button" className="btn sm" style={{ marginLeft: 6 }} aria-label={`Remove ${c}`} onClick={() => setCoins(selected.filter((x) => x !== c))}>×</button>
                    </span>
                  );
                })}
              </div>
              <div className="row wrap" style={{ gap: 8 }}>
                <button type="button" className="btn sm" onClick={() => setBrowse(true)}>Choose coins…</button>
                <span className="dim" data-testid="coin-count" style={{ fontSize: 12 }}>{selected.length} of {MAX_INSTANCES} coins</span>
              </div>
              {conflicts.length > 0 && <CoinConflictAlert conflicts={conflicts} />}
              {capIssue && <Alert kind="bad"><span data-testid="cap-problem">{capIssue}</span></Alert>}
            </div>
          ) : (
            <Field label="Instrument" hint={`Order-enabled deployments are limited to LINEAR instruments${mode === "demo" ? " quoted in USDT (the paper account currency)" : ""}.`}>
              <input className="input mono" list="dep-instruments" value={w.instrument} onChange={(e) => { set({ instrument: e.target.value.trim().toUpperCase() }); setPreview(null); }} />
              <datalist id="dep-instruments">{(catalog?.instruments ?? []).map((i) => <option key={i.instrument_id} value={i.instrument_id} />)}</datalist>
            </Field>
          )}
          {tradedCoinNote(otherIds) && (
            <div className="dim" style={{ fontSize: 12 }} data-testid="traded-coin-note">{tradedCoinNote(otherIds)}</div>
          )}
          {feedsModeNote(otherIds.length > 0, mode, paper) && (
            <Alert kind="warn">
              <span data-testid="feeds-mode-note">{feedsModeNote(otherIds.length > 0, mode, paper)}</span>
            </Alert>
          )}
          {feedsTooLong(ver?.info?.feeds, liveFeedLimit).length > 0 && (
            <Alert kind="warn">
              <span data-testid="feeds-history-note">
                The live node prepares at most {liveFeedLimit.toLocaleString("en-US")} bars of history per other coin before a start; {feedsTooLong(ver?.info?.feeds, liveFeedLimit).map((c) => `${c.instrument_id.split("-")[0]} needs ${c.bars.toLocaleString("en-US")} ${c.interval} bars`).join("; ")}. This strategy can be backtested but not deployed: use shorter lookbacks or longer timeframes on that Market bars block.
              </span>
            </Alert>
          )}
          {selected.some((c) => otherIds.includes(c)) && (
            <Alert kind="warn">
              <span data-testid="traded-is-other-coin">
                <b>{selected.filter((c) => otherIds.includes(c)).join(", ")}</b> {selected.filter((c) => otherIds.includes(c)).length > 1 ? "are" : "is"} one of this strategy&apos;s other coins: the deployment would be refused. Pick other coins to trade.
              </span>
            </Alert>
          )}
          <div className="row wrap" style={{ gap: 8 }}>
            {!multi && <button type="button" className="btn sm" onClick={() => setBrowse(true)}>Browse instruments…</button>}
            {catalog && noCatalog.length > 0 && (
              <span className="dim" data-testid="no-catalog-note" style={{ fontSize: 12 }}>
                <b>{noCatalog.join(", ")}</b> {noCatalog.length > 1 ? "have" : "has"} no data in the catalog yet: Run backtest on the Backtest page downloads it first. Until then the pre-run checks use the synced Bybit limits.
              </span>
            )}
          </div>
          {browse && multi && (
            <InstrumentPickerDialog
              title="Choose the coins"
              mode="multi"
              max={MAX_INSTANCES}
              allowCustom
              value={selected}
              onChange={(ids) => setCoins(ids)}
              onClose={() => setBrowse(false)}
              flag={(r) => {
                const taken = coinConflicts([r.instrument_id], active)[0];
                return (
                  <>
                    {taken && <span className="badge bad" style={{ marginLeft: 6 }} data-testid="picker-in-use" title={describeConflict(taken)}>in use · {taken.holder_id.slice(0, 8)}</span>}
                    {catalogIds.has(r.instrument_id) ? null : <span className="badge warn" style={{ marginLeft: 6 }} title="No bars of this instrument in the data catalog">no catalog data</span>}
                  </>
                );
              }}
            />
          )}
          {browse && !multi && (
            <InstrumentPickerDialog
              title="Choose the instrument"
              mode="single"
              allowCustom
              value={w.instrument ? [w.instrument] : []}
              onChange={(ids) => { if (ids[0]) { set({ instrument: ids[0] }); setPreview(null); } }}
              onClose={() => setBrowse(false)}
              flag={(r) => (catalogIds.has(r.instrument_id) ? null : <span className="badge warn" style={{ marginLeft: 6 }} title="No bars of this instrument in the data catalog">no catalog data</span>)}
            />
          )}
          {places ? (
            <Switch checked={w.dryRun} onChange={(v) => { set({ dryRun: v }); setPreview(null); }} label={<span><b>Dry-run</b> — load the strategy with orders disabled (it logs what it would do)</span>} />
          ) : (
            <p className="dim" style={{ margin: 0 }}>This strategy places no orders, so dry-run does not apply.</p>
          )}
          {keyProblem && mode && <Alert kind="bad">This strategy places orders but there is no API key pair for <b>{MODE_LABEL[mode]}</b>. Enable dry-run, or <Link href="/settings">add the keys in Settings</Link>.</Alert>}
          {warm && (
            <Alert kind="info">
              <span data-testid="second-warmup-note"><b>{secondInterval} candles.</b> {warm.text}. No orders are placed until the indicators are ready. Candles use the time trades are received and the instrument must record them (Settings → Market data).</span>
            </Alert>
          )}
          {secondProblem && (
            <Alert kind="bad">
              <span data-testid="second-recording-problem">{secondProblem}</span>
              <div style={{ marginTop: 6 }}><Link href="/settings">Open Settings →</Link></div>
            </Alert>
          )}
          <div className="row"><button className="btn" onClick={() => { setStep(1); setTarget("demo"); }}>← Back</button><div className="sp" /><button className="btn primary" disabled={!canNext2} onClick={() => setStep(3)}>Next →</button></div>
        </div>
      )}

      {step === 3 && (
        <div className="col gap-12 mt-12">
          {resetNames.length > 0 && (
            <Alert kind="info">
              <span data-testid="inputs-reset-notice">{resetNotice(resetNames)}</span>
            </Alert>
          )}
          <InputParams
            specs={inputSpecs}
            texts={inputTexts}
            what="deployment"
            reference={reference}
            onChange={(name, text) => {
              setInputTexts((cur) => ({ ...cur, [name]: text }));
              setPreview(null);
            }}
          />
          {places ? (
            <>
              <Alert kind="info">This strategy places orders, so limits are <b>required</b> — even for a dry-run. {limitsEnforcedText(twoMode && target === "mainnet" ? sizeCheck.mainnet : sizeCheck.demo)}</Alert>
              {mainnet && remembered && remembered.key === rememberedFor && (
                <Alert kind="info">
                  <span data-testid="remembered-note">{rememberedNote(remembered.rem, remembered.coins)}</span>
                </Alert>
              )}
              <div className="grid c2">
                <Field label="Max order notional (USDT)"><input className="input mono" inputMode="decimal" value={w.maxNotional} onChange={(e) => { typed("maxNotional"); set({ maxNotional: e.target.value }); setPreview(null); }} placeholder="e.g. 500" /></Field>
                {many ? (
                  <div className="field" data-testid="position-caps">
                    <span className="lbl">Max position quantity per coin (each in that coin&apos;s own units)</span>
                    <span className="dim" style={{ fontSize: 12 }}>0.02 suits BTC, 5000 suits DOGE: one number cannot suit both, so every coin needs its own.</span>
                    {selected.map((c) => (
                      <div key={c} className="row" style={{ gap: 8, marginTop: 4 }}>
                        <span className="mono" style={{ minWidth: 190 }}>{c}</span>
                        <input className="input mono" inputMode="decimal" data-testid={`position-cap-${c}`} aria-label={`Max position quantity of ${c}`} value={w.caps[c] ?? ""} onChange={(e) => { typed(capField(c)); set({ caps: { ...w.caps, [c]: e.target.value } }); setPreview(null); }} placeholder="e.g. 0.02" />
                      </div>
                    ))}
                  </div>
                ) : (
                  <Field label="Max position quantity (base units)"><input className="input mono" inputMode="decimal" value={w.maxQty} onChange={(e) => { typed("maxQty"); set({ maxQty: e.target.value }); setPreview(null); }} placeholder="e.g. 0.02" /></Field>
                )}
                <Field label="Max order submit rate" hint="N/HH:MM:SS, at least 10 per second"><input className="input mono" value={w.submitRate} onChange={(e) => { set({ submitRate: e.target.value }); setPreview(null); }} /></Field>
                {paper ? (
                  <Field label="Leverage (sizing)" hint="Demo (paper) uses the paper account leverage from Settings">
                    <input className="input mono" data-testid="sizing-leverage" value={`${paperLeverage}×`} readOnly disabled />
                  </Field>
                ) : (
                  <Field label="Leverage (sizing)" hint="multiplies “% of equity” sizing; default 1×. Bybit's own leverage for the symbol is NOT changed.">
                    <input className="input mono" data-testid="sizing-leverage" inputMode="decimal" value={w.leverage} onChange={(e) => { typed("leverage"); set({ leverage: e.target.value }); setPreview(null); }} placeholder="1" />
                  </Field>
                )}
              </div>
              {riskProblems.length > 0 && <ul className="dim" style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>{riskProblems.map((p) => <li key={p}>{p}</li>)}</ul>}
            </>
          ) : (
            <Alert kind="ok">No limits needed: this graph has no order actions.</Alert>
          )}
          <div className="row"><button className="btn" onClick={() => setStep(2)}>← Back</button><div className="sp" /><button className="btn primary" disabled={!canNext3} onClick={() => setStep(4)}>Review →</button></div>
        </div>
      )}

      {step === 4 && ver && (
        <div className="col gap-12 mt-12">
          {multi && (
            <Field label="Deployment name" hint="Tells this deployment apart from others of the same strategy on the Deploy page and the Monitor. Generated from the strategy, version, coins and changed inputs; edit it if you like.">
              <div className="row" style={{ gap: 8 }}>
                <input
                  className="input"
                  style={{ flex: 1 }}
                  data-testid="deployment-label-input"
                  maxLength={120}
                  value={labelEdited ? labelText : autoLabel}
                  onChange={(e) => {
                    setLabelText(e.target.value);
                    setLabelEdited(true);
                    setPreview(null);
                  }}
                />
                {labelEdited && <button type="button" className="btn sm" data-testid="deployment-label-reset" onClick={() => { setLabelEdited(false); setLabelText(""); }}>Use generated</button>}
              </div>
            </Field>
          )}
          {multi && sameStrategyCount > 0 && (
            <Alert kind="info">
              <span data-testid="same-strategy-note">
                {sameStrategyCount} deployment{sameStrategyCount === 1 ? "" : "s"} of this strategy version {sameStrategyCount === 1 ? "is" : "are"} already running. This one is added next to {sameStrategyCount === 1 ? "it" : "them"}: own coin(s), own inputs, own state, no restart.
              </span>
            </Alert>
          )}
          <dl className="kv">
            <dt>Strategy</dt><dd><b>{strategies.find((s) => s.id === w.strategyId)?.name}</b> v{w.version}</dd>
            {multi && <><dt>Name</dt><dd data-testid="review-label">{labelEdited && labelText.trim() ? labelText.trim() : autoLabel}</dd></>}
            <dt>Environment</dt><dd><EnvBadge env={mode} paper={paper} /> <span className="dim" style={{ fontSize: 11.5 }}>({twoMode ? "deploy target" : "active mode"})</span></dd>
            <dt>{many ? "Instruments" : "Instrument"}</dt><dd className="mono" data-testid="review-instruments">{many ? selected.join(", ") : w.instrument}</dd>
            {otherFeeds.length > 0 && <><dt>Other coins</dt><dd className="mono" data-testid="review-feeds">{deploymentFeedsText(otherFeeds)} <span className="dim">(read only)</span></dd></>}
            {many && <><dt>Instances</dt><dd data-testid="review-instance-count">{selected.length} (one independent strategy instance per coin)</dd></>}
            {warm && <><dt>Warm-up</dt><dd className="mono" data-testid="review-warmup">{warm.text}</dd></>}
            <dt>Mode</dt><dd><Badge wrap kind={places && !w.dryRun ? "bad" : "info"}>{modeText}</Badge></dd>
            {many && places && (
              <><dt>Position cap per coin</dt><dd className="mono" data-testid="review-position-caps">{capsList.map((x) => `${x.coin}: ${x.cap ?? "?"}`).join(" · ")}</dd></>
            )}
            <dt>Limits</dt><dd className="mono">{places ? `notional ≤ ${w.maxNotional} · ${many ? "position per coin: see below" : `position ≤ ${w.maxQty}`} · ${w.submitRate}` : "—"}</dd>
            {inputSpecs.length > 0 && inputsNow.values && (
              <><dt>Input parameters</dt><dd className="mono" data-testid="review-inputs">{inputSpecs.map((s) => `$${s.name} = ${inputsNow.values?.[s.name]}`).join(" · ")}</dd></>
            )}
            {places && <><dt>Leverage (sizing)</dt><dd className="mono" data-testid="review-leverage">{paper ? `${paperLeverage}× (paper account, Settings)` : `${lev.value ?? "?"}×`}</dd></>}
            <dt>Code hash</dt><dd className="mono" style={{ fontSize: 11 }}>{shortHash(ver.code_sha256, 24)}…</dd>
          </dl>
          <div className="row wrap">
            <button className="btn" onClick={() => setStep(3)}>← Back</button>
            <button className="btn" disabled={locked} onClick={() => validate()}>{busy && <span className="spinner" />}Validate (deploys nothing)</button>
            <div className="sp" />
            {mainnet ? (
              <button className="btn danger" data-testid="deploy-mainnet" disabled={locked || riskProblems.length > 0 || keyProblem || !settings || mode === null || switching || mainnetBlocked} onClick={deploy}>
                {busy && <span className="spinner" />}
                Deploy to MAINNET (real money)
              </button>
            ) : (
              <button className={`btn ${places && !w.dryRun ? "danger" : "primary"}`} disabled={locked || riskProblems.length > 0 || keyProblem || !settings || mode === null || switching || mainnetBlocked} onClick={() => setConfirming(true)}>
                Deploy…
              </button>
            )}
          </div>
          <SizingWarnings warnings={sizingShown} />
          {mainnet && places && summaryShown && summaryShown.sizes.length > 0 && (
            <Alert kind={summaryShown.leverage > 1 ? "bad" : "info"}>
              <div data-testid="review-sizing">
                <b>Effective position size</b>
                <ul style={{ margin: "4px 0", paddingLeft: 18 }}>
                  {describeEffectiveSize(summaryShown).map((t, i) => (
                    <li key={i}>
                      {t}
                      <div className="dim" style={{ fontSize: 11.5 }}>{describeMargin(summaryShown, i)}</div>
                    </li>
                  ))}
                </ul>
                Max order notional and max position still cap every order.
              </div>
            </Alert>
          )}
          {mainnet && places && <Alert kind="warn"><span data-testid="review-exchange-note">{EXCHANGE_LEVERAGE_NOTE}</span></Alert>}
          {/* a Mainnet deployment is one click from here: there is no window after this step */}
          {mainnet && places && <Alert kind="warn"><span data-testid="review-sleep-note">{SLEEP_NOTE}</span></Alert>}
          {noticesShown.length > 0 && (
            <Alert kind="warn">
              <div data-testid="deploy-notices">
                <b>Notice</b> (does not stop the deployment)
                <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
                  {noticesShown.map((n, i) => (
                    <li key={`${n.code}-${i}`} data-code={n.code}>
                      {n.message}
                    </li>
                  ))}
                </ul>
              </div>
            </Alert>
          )}
          {many && places && (
            <Alert kind="warn">
              <span data-testid="multi-exposure-warning">
                <b>Exposure adds up across coins.</b> {exposureText(selected.length, summaryShown?.exposure)}{w.dryRun ? " (A dry-run places no orders.)" : ""}
              </span>
            </Alert>
          )}
          {serverConflicts.length > 0 && <CoinConflictAlert conflicts={serverConflicts} deployed />}
          {ver.info?.native_warmup?.enabled && ver.info.native_warmup.slots.length > 0 && w.strategyId && w.version && (
            <DeployCoverage key={`${w.strategyId}-${w.version}`} strategyId={w.strategyId} version={Number(w.version)} />
          )}
          {compiledNote && compiledNote.strategyId === w.strategyId && String(compiledNote.to) === w.version && (
            <Alert kind="info">
              <span data-testid="compiled-note" role="status">{compiledNoteText(compiledNote)}</span>
            </Alert>
          )}
          {mismatch && (
            <Alert kind="warn">
              <span data-testid="compile-stopped" role="status">{stopText(mismatch.version, mismatch.m, mismatch.reason)}</span>
              {offersButton(mismatch.reason) && (
                <div style={{ marginTop: 6 }}>
                  <button className="btn sm" disabled={locked} onClick={() => void recompile("button", mismatch.m)}>{mismatch.m.deployed ? "Recompile as a new version" : "Recompile"}</button>
                </div>
              )}
            </Alert>
          )}
          {deployErr && deployErr.code === NODE_NEEDS_RESTART_CODE && (
            <div data-testid="node-needs-restart">
              <Alert kind="warn">
                <b>The running node has to be restarted before this strategy can be deployed</b>
                <div style={{ marginTop: 4 }} data-testid="node-needs-restart-message">{deployErr.message}</div>
                <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
                  {NODE_NEEDS_RESTART_POINTS.map((p) => <li key={p}>{p}</li>)}
                </ul>
              </Alert>
            </div>
          )}
          {deployErr && deployErr.code !== NODE_NEEDS_RESTART_CODE && (
            <div data-testid={deployErr.code === "slot_collision" ? "slot-collision-alert" : deployErr.code === "position_cap_required" ? "position-cap-error" : undefined}>
            <Alert kind="bad">
              <code className="mono" style={{ fontSize: 11 }}>{deployErr.code}</code>
              <div>{deployErr.message}</div>
              {deployErr.settingsLink && <div style={{ marginTop: 6 }}><Link href="/settings">Open Settings →</Link></div>}
            </Alert>
            </div>
          )}
          {preview && (
            <Alert kind="ok">
              <b>Validated</b> against the node status and key gates. Orders {preview.orders_enabled ? "ENABLED" : "disabled"}. Nothing was deployed.
              {preview.manifest_preview && (
                <details style={{ marginTop: 6 }}>
                  <summary style={{ cursor: "pointer" }}>Manifest preview</summary>
                  <pre className="mono" style={{ fontSize: 11, maxHeight: 220, overflow: "auto", margin: "6px 0 0" }}>{JSON.stringify(preview.manifest_preview, null, 2)}</pre>
                </details>
              )}
            </Alert>
          )}
        </div>
      )}

      {confirming && ver && (
        <Modal
          title="Confirm deployment"
          danger={places && !w.dryRun}
          onClose={() => !busy && setConfirming(false)}
          dismissible={!busy}
          footer={
            <>
              <button className="btn" disabled={busy} onClick={() => setConfirming(false)}>Cancel</button>
              <button className="btn primary" disabled={locked} onClick={deploy}>
                {busy && <span className="spinner" />}
                {places && !w.dryRun ? "Deploy and enable orders" : "Deploy"}
              </button>
            </>
          }
        >
          <div className="col gap-12">
            <dl className="kv">
              <dt>Strategy</dt><dd><b>{strategies.find((s) => s.id === w.strategyId)?.name}</b> v{w.version}</dd>
              {multi && <><dt>Name</dt><dd data-testid="confirm-label">{labelEdited && labelText.trim() ? labelText.trim() : autoLabel}</dd></>}
              <dt>Environment</dt><dd><EnvBadge env={mode} paper={paper} big /></dd>
              <dt>{many ? "Instruments" : "Instrument"}</dt><dd className="mono">{many ? selected.join(", ") : w.instrument}</dd>
              <dt>Mode</dt><dd>{modeText}</dd>
              {inputSpecs.length > 0 && inputsNow.values && (
                <><dt>Input parameters</dt><dd className="mono" data-testid="confirm-inputs">{inputSpecs.map((s) => `$${s.name} = ${inputsNow.values?.[s.name]}`).join(" · ")}</dd></>
              )}
              {places && (
                <>
                  <dt>Max order notional</dt><dd className="mono">{w.maxNotional} USDT</dd>
                  {many ? (
                    <><dt>Max position qty per coin</dt><dd className="mono" data-testid="confirm-position-caps">{capsList.map((x) => `${x.coin}: ${x.cap ?? "?"}`).join(" · ")}</dd></>
                  ) : (
                    <><dt>Max position qty</dt><dd className="mono">{w.maxQty}</dd></>
                  )}
                  <dt>Submit rate</dt><dd className="mono">{w.submitRate}</dd>
                  <dt>Leverage (sizing)</dt><dd className="mono" data-testid="confirm-leverage">{paper ? `${paperLeverage}× (paper account)` : `${lev.value ?? "?"}×`}</dd>
                </>
              )}
            </dl>
            {many && places && (
              <Alert kind={mainnet ? "bad" : "warn"}>
                <span data-testid="multi-exposure-warning-confirm">
                  <b>{selected.length} strategy instances will run.</b> {exposureText(selected.length, summaryShown?.exposure)}
                </span>
              </Alert>
            )}
            {places && summaryShown && summaryShown.sizes.length > 0 && (
              <Alert kind={mainnet && summaryShown.leverage > 1 ? "bad" : "info"}>
                <div data-testid="confirm-sizing">
                  <b>Effective position size</b>
                  <ul style={{ margin: "4px 0", paddingLeft: 18 }}>
                    {describeEffectiveSize(summaryShown).map((t, i) => (
                      <li key={i}>
                        {t}
                        <div className="dim" style={{ fontSize: 11.5 }}>{describeMargin(summaryShown, i)}</div>
                      </li>
                    ))}
                  </ul>
                  Max order notional and max position still cap every order.
                </div>
              </Alert>
            )}
            {places && !paper && <Alert kind="warn"><span data-testid="confirm-exchange-note">{EXCHANGE_LEVERAGE_NOTE}</span></Alert>}
            <Alert kind="warn">The node restarts to load the strategy (about 10–40 s). Stop loss / take profit are checks inside the strategy, not exchange orders.{paper ? "" : ` ${SLEEP_NOTE}`}</Alert>
          </div>
        </Modal>
      )}
    </Panel>
  );
}

// --------------------------------------------------------------- audit & history

const ACTION_KIND: Record<string, "ok" | "bad" | "warn" | "info" | undefined> = {
  deploy: "warn",
  stop: "bad",
  deploy_rejected: "bad",
  login_failed: "bad",
  login: "info",
};

function summarize(d: Record<string, unknown>): string {
  const keep = ["environment", "strategy_name", "strategy_version", "dry_run", "orders_enabled", "flatten", "reason", "error", "message", "symbols", "deployment_id", "code"];
  const parts: string[] = [];
  for (const k of keep) if (d[k] !== undefined && d[k] !== null) parts.push(`${k}=${typeof d[k] === "object" ? JSON.stringify(d[k]) : String(d[k])}`);
  return parts.join(" · ") || JSON.stringify(d).slice(0, 160);
}

function AuditPanel() {
  const { data } = usePoll<{ entries: AuditEntry[] }>((signal) => api.get("/audit?limit=200", { signal }), 10000);
  const [filter, setFilter] = useState("");
  const entries = data?.entries ?? [];
  const actions = [...new Set(entries.map((e) => e.action))].sort();
  const rows = filter ? entries.filter((e) => e.action === filter) : entries;
  const cols: Col<AuditEntry>[] = [
    { key: "ts", label: "Time", sort: (r) => r.ts, render: (r) => <span className="mono">{fmtDateTime(r.ts)}</span> },
    { key: "a", label: "Action", sort: (r) => r.action, render: (r) => <Badge kind={ACTION_KIND[r.action]}>{r.action}</Badge> },
    { key: "who", label: "Actor", render: (r) => <span className="dim">{r.actor}</span> },
    { key: "d", label: "Detail", className: () => "wrap", render: (r) => <span className="mono dim" style={{ fontSize: 11.5, wordBreak: "break-word" }}>{summarize(r.detail)}</span> },
  ];
  return (
    <Panel
      title="Audit log"
      flush
      actions={
        <select className="select" style={{ width: 170, height: 26 }} value={filter} onChange={(e) => setFilter(e.target.value)} aria-label="Filter by action">
          <option value="">all actions</option>
          {actions.map((a) => <option key={a}>{a}</option>)}
        </select>
      }
    >
      <DataTable rows={rows} cols={cols} rowKey={(r) => String(r.id)} initialSort={{ key: "ts", dir: "desc" }} maxHeight={360} empty="No audit entries." />
    </Panel>
  );
}

function HistoryPanel({ history, twoNodes = false, onPromote, unread = null }: { history: Deployment[]; twoNodes?: boolean; onPromote?: (d: Deployment) => void; unread?: string | null }) {
  const cols: Col<Deployment>[] = [
    { key: "t", label: "Deployed", sort: (r) => r.created_at, render: (r) => <span className="mono">{fmtDateTime(r.created_at)}</span> },
    { key: "s", label: "Strategy", render: (r) => <span>{r.strategy_name} <span className="mono dim">v{r.strategy_version}</span></span> },
    ...(twoNodes ? [{ key: "n", label: "Node", sort: (r: Deployment) => nodeOf(r), render: (r: Deployment) => <Badge kind={nodeOf(r) === "mainnet" ? "bad" : "info"}><span data-testid="history-node" data-node={nodeOf(r)}>{nodeOf(r) === "mainnet" ? "Mainnet" : "Demo"}</span></Badge> }] : []),
    { key: "e", label: "Env", render: (r) => <EnvBadge env={r.environment} /> },
    { key: "i", label: "Instrument", render: (r) => <span className="mono">{deploymentCoins(r).length > 1 ? `${r.instrument_id} +${deploymentCoins(r).length - 1}` : r.instrument_id}</span> },
    { key: "m", label: "Mode", render: (r) => (r.flatten_only ? "flatten-only" : r.dry_run ? "dry-run" : r.places_orders ? "orders" : "log-only") },
    { key: "st", label: "State", render: (r) => <Badge kind={r.state === "active" ? "ok" : undefined}>{r.state}</Badge> },
    { key: "r", label: "Stopped", render: (r) => <span className="dim">{r.stopped_at ? `${fmtDateTime(r.stopped_at)}${r.stop_reason ? ` · ${r.stop_reason}` : ""}` : ""}</span> },
    { key: "cmp", label: "", render: (r: Deployment) => (canCompare(r) ? <Link className="btn sm" data-testid="history-compare" href={compareHref(r.id)}>Compare with backtest</Link> : null) },
    ...(twoNodes && onPromote ? [{ key: "p", label: "", render: (r: Deployment) => (nodeOf(r) === "demo" && !r.flatten_only ? <button className="btn sm" data-testid="history-to-mainnet" onClick={() => onPromote(r)}>Deploy to mainnet…</button> : null) }] : []),
  ];
  return (
    <Panel title="Deployment history" flush>
      <DataTable rows={history} cols={cols} rowKey={(r) => r.id} initialSort={{ key: "t", dir: "desc" }} maxHeight={300} empty={unread ?? "No deployments yet."} />
    </Panel>
  );
}

/** The node panel (mode, keys, gate, supervisor) of one node's status. */
function NodePanel({ node, title = "Node", nodeId }: { node: NodeStatus; title?: string; nodeId?: NodeId }) {
  // Patch D62b: the demo node of a two-node API holds no exchange keys and no gate: its panel does not show them
  const keys = nodeId !== "demo";
  return (
    <Panel title={title}>
      <dl className="kv" data-testid={nodeId ? `node-panel-${nodeId}` : undefined}>
        <dt>Mode</dt><dd className="mono">{node.mode ?? "—"} · env {node.environment ?? "—"} · <Link href="/settings">Settings</Link></dd>
        {keys && (
          <>
            <dt>API keys</dt>
            <dd className="row wrap">
              {(["testnet", "mainnet"] as const).map((e) => (
                <Badge key={e} kind={node.key_pairs?.[e] ? "ok" : undefined}>{e}: {node.key_pairs?.[e] ? "keys" : "none"}</Badge>
              ))}
              <span className="dim" style={{ fontSize: 11.5 }}>(Demo needs none)</span>
            </dd>
            <dt>Real-money trading</dt><dd>{node.mainnet_confirm_set ? <Badge kind="warn">on{node.mainnet_gate_source === "env" ? " (old .env line)" : node.mainnet_gate_source === "both" ? " (switch and old .env line)" : node.mainnet_gate_source === "switch" ? " (Settings switch)" : ""}</Badge> : <Badge kind="ok">off (data only)</Badge>}</dd>
          </>
        )}
        <dt>Supervisor</dt>
        <dd className="mono">{node.supervisor?.state ?? "—"} · pid {node.supervisor?.child_pid ?? "—"} · restarts {node.supervisor?.restarts ?? 0}{node.supervisor?.last_restart_reason ? ` · ${node.supervisor.last_restart_reason}` : ""}</dd>
      </dl>
    </Panel>
  );
}

// -------------------------------------------------------------------- page

export default function DeployPage() {
  const toast = useToast();
  const { refresh, refreshSettings, settings } = usePlatformStatus();
  const dep = usePoll<DeploymentsResponse>((signal) => api.get("/deployments", { signal }), 2500);
  const strategies = usePoll<{ strategies: Strategy[] }>((signal) => api.get("/strategies", { signal }), null);
  const cat = usePoll<Catalog>((signal) => api.get("/data/catalog", { signal }), null);
  // Patch D45d: the live history limit comes from the API (the note before the user tries); the API's refusal is the authority
  const nodesDoc = usePoll<NodesResponse>((signal) => api.get("/nodes", { signal }), null);
  const mon = usePoll<MonPosition[] | null>(
    async (signal) => {
      try {
        return (await fetchMonitorState(signal)).positions;
      } catch (e) {
        if ((e as Error).name === "AbortError") throw e;
        return null;
      }
    },
    5000,
  );
  // Patch D62b: the second node (state, the mainnet node's positions, which node a "stop all" is about)
  const two = twoNodeState(dep.data, settings);
  const monMainnet = usePoll<MonPosition[] | null>(
    async (signal) => {
      try {
        return (await fetchMonitorState(signal, "mainnet")).positions;
      } catch (e) {
        if ((e as Error).name === "AbortError") throw e;
        return null;
      }
    },
    5000,
    "mainnet",
    two.running, // nothing is asked of a backend that is not started
  );
  const [stopAll, setStopAll] = useState<NodeId | null>(null);
  const [dialog, setDialog] = useState<{ kind: "stop" | "flatten" | "kill"; dep: Deployment } | null>(null);
  const [lastStop, setLastStop] = useState<StopResponse | null>(null);
  const [lastKill, setLastKill] = useState<{ dep: Deployment; report: KillResponse } | null>(null);
  const [again, setAgain] = useState<AgainSeed | null>(null);

  useEffect(() => {
    if (dep.error) toast.error(dep.error, "Deployments");
  }, [dep.error, toast]);

  const afterChange = () => {
    dep.reload();
    refresh();
    refreshSettings();
  };
  const cur = dep.data?.current ?? null;
  const active = dep.data?.active ?? (cur ? [cur] : []);
  const activeMainnet = deploymentsOfNode(dep.data, "mainnet");
  const multi = dep.data?.engine === "multi";
  const stopUnlisted = async (u: UnlistedDeployment) => {
    try {
      setLastStop(await api.post<StopResponse>(`/deployments/${seg(u.id)}/stop`, { node: u.node }));
      afterChange();
    } catch (e) {
      toast.error(e, "Stop failed");
    }
  };
  const promote = (d: Deployment) => setAgain(promoteSeed(d, Date.now()));
  const again2 = (d: Deployment) => setAgain({ ...againSeed(d, Date.now()), ...(nodeOf(d) === "mainnet" ? { target: "mainnet" as const } : {}) });
  const cardActions = {
    onStop: (d: Deployment) => setDialog({ kind: "stop", dep: d }),
    onFlatten: (d: Deployment) => setDialog({ kind: "flatten", dep: d }),
    onResume: (d: Deployment) => void resumeDeployment(toast, d, multi || nodeOf(d) === "mainnet").then((ok) => ok && afterChange()),
    onKill: (d: Deployment) => setDialog({ kind: "kill", dep: d }),
    onAgain: again2,
    onPromote: promote,
  };
  const paperNow = settings ? settings.mode.running === "demo" && settings.mode.running_paper : false;
  const demoView = dep.data;
  const mainnetView = nodeView(dep.data, "mainnet");
  const showMainnetSection = two.twoNodes && (two.running || activeMainnet.length > 0);
  const engineBadgeInfo = engineBadge(dep.data?.engine, settings?.engine);
  const runsUnlisted = (node: NodeId) => !!dep.data?.unlisted?.some((u) => (u.node ?? "demo") === node);

  return (
    <div className="page">
      <PageHead page="/deploy" title="Deploy" sub={two.twoNodes ? "Load a compiled strategy onto a trading node: the Demo node (paper) or the Mainnet node (real money). Dry-run in Demo (paper) first. A Mainnet deployment is one click on the Review step, so check the limits there." : "Load a compiled strategy onto the trading node, in the mode set under Settings. Dry-run in Demo (paper) first. A deployment in a real-money mode is one click on the Review step, so check the limits there."}>
        {dep.data && !dep.data.node.available && <Badge kind="bad" big>{two.twoNodes ? "demo node status unavailable — Demo deploys are disabled" : "node status unavailable — deploys are disabled"}</Badge>}
        {engineBadgeInfo && (
          <span data-testid="engine-badge" title="The deployment engine; switch it under Settings → Deployment engine">
            <Badge kind={engineBadgeInfo.kind} big>{engineBadgeInfo.label}</Badge>
          </span>
        )}
      </PageHead>

      {dep.data?.migration_note && (
        <div style={{ marginBottom: 14 }}>
          <Alert kind="warn"><span data-testid="migration-note"><b>Deployment engine:</b> {dep.data.migration_note}</span></Alert>
        </div>
      )}

      {dep.data?.unlisted?.map((u) => (
        <div key={`${u.node}:${u.id}`} style={{ marginBottom: 14 }}>
          <Alert kind="bad">
            <span data-testid="unlisted-deployment">
              The trading node runs a strategy that is not in this list: <span className="mono">{u.id}</span>, {u.instrument_ids.map(shortCoin).join(", ")}.
            </span>{" "}
            <button className="btn sm danger" onClick={() => void stopUnlisted(u)}>Stop</button>
          </Alert>
        </div>
      ))}

      {lastStop && (
        <div className="col" style={{ marginBottom: 14 }}>
          <Alert kind={lastStop.warning || lastStop.engine_warnings?.length ? "warn" : "ok"}>
            <b>{lastStop.flattening ? "Flatten-only deployment published." : lastStop.all ? "Deployments stopped." : multi ? "Deployment stopped." : "Stop published."}</b> {lastStop.note}
            {lastStop.open_positions && (
              <div>
                Open positions: <b>{lastStop.open_positions.count === null ? "unknown (Redis cache index unavailable)" : lastStop.open_positions.count}</b>
                {lastStop.open_positions.ids?.length ? <span className="mono"> ({lastStop.open_positions.ids.join(", ")})</span> : null}
                {lastStop.open_positions.source && <span className="dim"> — {lastStop.open_positions.source}</span>}
              </div>
            )}
            {lastStop.warning && <div style={{ marginTop: 4 }}>{lastStop.warning}</div>}
            {lastStop.engine_warnings?.map((w) => <div key={w} style={{ marginTop: 4 }} data-testid="engine-warning">{w}</div>)}
            <button className="btn sm" style={{ marginTop: 6 }} onClick={() => setLastStop(null)}>Dismiss</button>
          </Alert>
        </div>
      )}

      {lastKill && (
        <div className="col" style={{ marginBottom: 14 }}>
          <Alert kind={lastKill.report.ok ? "ok" : "bad"}>
            <span data-testid="last-kill">
              <b>Killed {deploymentLabel(lastKill.dep)}:</b> {killSummary(lastKill.report)}
              {(lastKill.report.errors ?? []).map((e) => <div key={e}>{e}</div>)}
            </span>
            <button className="btn sm" style={{ marginTop: 6 }} onClick={() => setLastKill(null)}>Dismiss</button>
          </Alert>
        </div>
      )}

      <div className="grid c2" style={{ gridTemplateColumns: "minmax(0, 1.05fr) minmax(0, 1fr)", alignItems: "start" }}>
        <div className="col gap-12">
          {!two.twoNodes ? (
            <>
              <StatusCard data={dep.data} paper={paperNow} positions={mon.data ?? null} unlisted={runsUnlisted("demo")} {...cardActions} />
              {dep.data && <NodePanel node={dep.data.node} />}
            </>
          ) : (
            <>
              <section className="col gap-12" data-testid="node-section-demo" aria-label="Demo node">
                <div className="row wrap">
                  <h3 style={{ fontSize: 16 }}>Demo node (paper)</h3>
                  <EnvBadge env="demo" paper />
                  <div className="sp" />
                  {active.length > 0 && <button className="btn sm danger" data-testid="stop-all-demo" onClick={() => setStopAll("demo")}>{stopAllLabel("demo", active.length)}…</button>}
                </div>
                <StatusCard data={demoView} paper={paperNow} twoNodes positions={mon.data ?? null} unlisted={runsUnlisted("demo")} {...cardActions} />
                {dep.data && <NodePanel node={dep.data.node} title="Demo node" nodeId="demo" />}
              </section>
              <section className="col gap-12" data-testid="node-section-mainnet" aria-label="Mainnet node">
                <div className="row wrap">
                  <h3 style={{ fontSize: 16, color: "var(--short)" }}>Mainnet node (real money)</h3>
                  <EnvBadge env={two.environment} />
                  <div className="sp" />
                  {activeMainnet.length > 0 && <button className="btn sm danger" data-testid="stop-all-mainnet" onClick={() => setStopAll("mainnet")}>{stopAllLabel("mainnet", activeMainnet.length)}…</button>}
                </div>
                {showMainnetSection ? (
                  <>
                    {two.running && two.dataOnly && (
                      <Alert kind="info">
                        <span data-testid="mainnet-data-only">
                          <b>The mainnet node is started and reads market data only.</b> {two.blockers.map((b) => b.text).join(" ")} <Link href="/settings">Open Settings</Link>.
                        </span>
                      </Alert>
                    )}
                    <StatusCard data={mainnetView} paper={false} twoNodes positions={two.running ? (monMainnet.data ?? null) : null} unlisted={runsUnlisted("mainnet")} {...cardActions} />
                    {mainnetView && <NodePanel node={mainnetView.node} title="Mainnet node" nodeId="mainnet" />}
                  </>
                ) : (
                  <Panel title="Mainnet node">
                    <div className="dim" data-testid="mainnet-not-started">
                      {two.known
                        ? "The mainnet node is not started, so nothing runs with real money. It starts with the lab, so it is down or still starting."
                        : dep.data || dep.error
                          ? "The list of mainnet deployments could not be read, so this page does not know what runs with real money."
                          : "Loading the deployments…"}{" "}
                      {two.blockers.filter((b) => b.code !== "not_started").map((b) => b.text).join(" ")} <Link href="/settings">Open Settings</Link>.
                    </div>
                  </Panel>
                )}
              </section>
            </>
          )}
        </div>
        <Wizard
          settings={settings}
          strategies={strategies.data?.strategies ?? []}
          catalog={cat.data}
          current={cur}
          active={active}
          activeMainnet={activeMainnet}
          two={two}
          multi={multi}
          again={again}
          liveFeedLimit={limitsOf(nodesDoc.data).liveFeedHistoryLimit}
          sizeCheck={{ demo: nodeChecksSize(dep.data?.node?.capabilities), mainnet: nodeChecksSize(dep.data?.nodes?.mainnet?.node?.capabilities) }}
          onDeployed={() => afterChange()}
        />
      </div>

      <div className="grid c2 mt-16" style={{ gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr)", alignItems: "start" }}>
        <HistoryPanel history={two.twoNodes ? historyAll(dep.data) : (dep.data?.history ?? [])} twoNodes={two.twoNodes} onPromote={promote} unread={dep.data && (!two.twoNodes || two.known) ? null : dep.data || dep.error ? "The list of deployments could not be read." : "Loading the deployments…"} />
        <AuditPanel />
      </div>

      {stopAll && (
        <StopAllDialog
          node={stopAll}
          count={stopAll === "mainnet" ? activeMainnet.length : active.length}
          onClose={() => setStopAll(null)}
          onDone={(r) => {
            setStopAll(null);
            setLastStop(r);
            afterChange();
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
            setLastKill({ dep, report });
            afterChange();
          }}
        />
      )}
      {dialog && dialog.kind !== "kill" && (
        <StopDialog
          cur={dialog.dep}
          flatten={dialog.kind === "flatten"}
          multi={multi || nodeOf(dialog.dep) === "mainnet"}
          onClose={() => setDialog(null)}
          onDone={(r) => {
            setDialog(null);
            setLastStop(r);
            afterChange();
          }}
        />
      )}
    </div>
  );
}
