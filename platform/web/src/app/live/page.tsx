"use client";

import Link from "next/link";
import { useCallback, useEffect, useId, useMemo, useState, type ReactNode } from "react";
import { useNow } from "@/lib/hooks";
import { useMonitor, type MonInstrument, type MonitorState, type MonOrder } from "@/lib/monitor";
import { fmtAge, fmtDuration, fmtLocalTime, splitInstrument } from "@/lib/format";
import { activeMode, isPaperMode } from "@/lib/settings";
import { usePlatformStatus } from "@/components/Providers";
import { DeploymentsPanel } from "@/components/DeploymentsPanel";
import { Alert, Badge, EnvBadge, PageHead, Panel, Spinner } from "@/components/ui";
import { MonitorNodeContext } from "@/lib/monitor-node";
import { effectiveMonitorNode, loadMonitorNode, nodeView, saveMonitorNode, twoNodeState } from "@/lib/two-nodes";
import { LiveChart } from "@/components/charts";
import { CandleChart } from "@/components/CandleChart";
import { DecisionPanel } from "@/components/DecisionPanel";
import { IndicatorsBlock } from "@/components/IndicatorsBlock";
import { ForecastPanel } from "@/components/ForecastPanel";
import { useChartForecast } from "@/lib/chart-forecast-hooks";
import { canForecast, ghostFrom } from "@/lib/chart-forecast";
import { useCardOverlay } from "@/components/TelemetryOverlay";
import { useTelemetrySummary } from "@/lib/telemetry-hooks";
import type { TeleSummary } from "@/lib/telemetry";
import { PaperSessions } from "@/components/PaperSessions";
import { PositionHistory } from "@/components/PositionHistory";
import { OrdersEarlier } from "@/components/EarlierSessions";
import { NewSessionNote } from "@/components/NewSessionNote";
import { StrategyLedger } from "@/components/StrategyLedger";
import { EquityPanel } from "@/components/EquityPanel";
import { StrategyName } from "@/components/StrategyName";
import { StrategyPnlPanel } from "@/components/StrategyPnlPanel";
import { MonitorFilterBar, useMonitorFilter } from "@/components/MonitorFilterBar";
import { KpiCards } from "@/components/KpiCards";
import { StrategyTabBar } from "@/components/StrategyTabBar";
import { StrategyFiguresLine } from "@/components/StrategyFigures";
import { StrategyGrid, type TabDraft } from "@/components/StrategyGrid";
import { strategyFigures } from "@/lib/kpi";
import { strategyTabFilter, strategyTabs } from "@/lib/strategy-tabs";
import { setTabParam, useTabParam } from "@/lib/tab-param";
import { labelsFromDeployments, mergeLabels, resolveLabel, withDeploymentLabels, type LabelMap } from "@/lib/strategy-labels";
import { NO_FILTER, chartVisible, coinOptions, isFiltering, matches, matchesDeployment, strategyOptions, type MonitorFilter, type PanelScope } from "@/lib/monitor-filter";
import { curveIds, groupCurves, groupRows, moneyText, sumTotals, type PnlRow } from "@/lib/strategy-pnl";
import { deploymentCoins } from "@/lib/multi-instrument";
import { deploymentStrategyIds } from "@/lib/deployments";
import type { Deployment, NodeId } from "@/lib/types";
import { MonitorGrid, type PanelControls } from "@/components/MonitorGrid";
import { CANDLE_INTERVALS, type Candle } from "@/lib/candles";
import { isChart, type AnyPanel, type InfoKind, type LayoutSpec, type PanelSpec } from "@/lib/layout";
import { chartFeedOff, parseStreamsNote, streamsWarning, type StreamsNote } from "@/lib/streams-note";
import { parseMonitorNote } from "@/lib/monitor-note";

const STALE_NODE_S = 10;
const STALE_CARD_S = 10;
const MAX_CURVE_GROUPS = 8; // deployments drawn in the strategy P&L chart at once (select strategies to choose which)
const CLOSED = new Set(["DENIED", "REJECTED", "CANCELED", "EXPIRED", "FILLED"]);
const NO_COINS: string[] = [];

function group(s: string): string {
  return s.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}
function fmt(v: string | number | null | undefined): string {
  if (v === null || v === undefined || v === "") return "—";
  const m = /^(-?)(\d+)(\.\d+)?$/.exec(String(v));
  return m ? m[1] + group(m[2]) + (m[3] ?? "") : String(v);
}
function fmtRate(r: string | undefined): string {
  const n = Number(r);
  return Number.isFinite(n) ? `${(n * 100).toFixed(4)}%` : "—";
}
const sideCls = (s?: string | null) => (s ? `side-${s.toLowerCase()}` : "");

function InstrumentCard({ panel, controls, view, points, candles, rev, epoch, nowMs, statusAtMs, wsOpen, canPin, pinned, onPin, teleStrategies, labels, streamsNote }: { panel: PanelSpec; controls: PanelControls; view: MonInstrument; points: [number, number][]; candles: Map<string, Candle[]> | undefined; rev: number; epoch: number; nowMs: number; statusAtMs: number; wsOpen: boolean; canPin: boolean; pinned: boolean; onPin: () => void; teleStrategies: TeleSummary[]; labels: LabelMap; streamsNote: StreamsNote | null }) {
  // the panel's saved chart type and interval are the starting point; the quick switches below change the view only
  const [chart, setChart] = useState(panel.chart);
  const [candleInterval, setCandleInterval] = useState(panel.interval);
  const [seen, setSeen] = useState({ chart: panel.chart, interval: panel.interval });
  if (seen.chart !== panel.chart || seen.interval !== panel.interval) {
    setSeen({ chart: panel.chart, interval: panel.interval });
    setChart(panel.chart);
    setCandleInterval(panel.interval);
  }
  const [configOpen, setConfigOpen] = useState(false);
  const bodyId = useId();
  // Patch 5.4: Kronos ghost candles + forecast panel, off by default, only for candle sizes of 1 minute and up
  const [forecastOn, setForecastOn] = useState(false);
  const forecastable = chart === "candles" && canForecast(candleInterval);
  const forecast = useChartForecast(view.instrument_id, candleInterval, forecastOn && forecastable);
  // the last ready forecast stays drawn while a newer one is busy / not stored yet; a ghost candle never sits on a real closed candle
  const candleSeconds = CANDLE_INTERVALS.find((i) => i.id === candleInterval)?.seconds ?? 60;
  const newestClosedT = (Math.floor(Math.floor(nowMs / 1000) / candleSeconds) - 1) * candleSeconds;
  const ghost = useMemo(() => (forecast.lastReady ? ghostFrom(forecast.lastReady, newestClosedT) : null), [forecast.lastReady, newestClosedT]);
  // Patch 4.2: the strategies of this coin that send telemetry (and pass the filter) can be drawn over the candles
  const ov = useCardOverlay(teleStrategies, CANDLE_INTERVALS.find((i) => i.id === candleInterval)?.seconds ?? 60, labels, chart === "candles");
  const [symbol, product] = splitInstrument(view.instrument_id);
  const mid = view.mid !== undefined && view.mid !== null ? Number(view.mid) : null;
  const [track, setTrack] = useState<{ mid: number | null; dir: "" | "up" | "down" }>({ mid, dir: "" });
  if (mid !== track.mid) {
    setTrack({ mid, dir: mid !== null && track.mid !== null ? (mid > track.mid ? "up" : "down") : track.dir });
  }
  const dir = track.dir;
  const age = view.age_s === null || view.age_s === undefined ? null : view.age_s + Math.max(0, nowMs - statusAtMs) / 1000;
  const stale = age === null || age > STALE_CARD_S || !wsOpen;
  const left = view.funding?.next_funding_ts ? view.funding.next_funding_ts - nowMs / 1000 : null;
  return (
    <article className={`inst-card ${stale ? "stale" : ""} ${controls.editing ? "editing" : ""} ${controls.collapsed ? "is-collapsed" : ""} ${controls.fill ? "" : "is-natural"}`} data-testid="monitor-panel" data-instrument={view.instrument_id}>
      <div className={`row ${controls.editing ? "panel-drag" : ""}`} data-testid="panel-head">
        {controls.editing && <span className="grip" aria-hidden="true">⠿</span>}
        <button type="button" className="panel-toggle no-drag" aria-expanded={!controls.collapsed} aria-controls={bodyId} aria-label={`${controls.collapsed ? "Expand" : "Collapse"} the ${symbol} chart`} data-testid="panel-toggle" data-panel={controls.collapseName} onClick={controls.onToggleCollapse}>
          <span aria-hidden="true">{controls.collapsed ? "▸" : "▾"}</span>
        </button>
        <h3 className={controls.editing ? undefined : "panel-title-toggle no-drag"} style={{ fontSize: 17 }} data-testid="panel-title" onClick={controls.editing ? undefined : controls.onToggleCollapse}>{symbol}</h3>
        <Badge>{product}</Badge>
        {controls.collapsed && <span className="mono dim" style={{ fontSize: 12 }} data-testid="panel-summary">{fmt(view.mid)}</span>}
        <div className="sp" />
        <span className="dim mono" style={{ fontSize: 11.5 }}>{age === null ? "no data" : fmtAge(age)}</span>
        {canPin && !controls.editing && (
          <button className={`btn sm no-drag ${pinned ? "primary" : "ghost"}`} aria-pressed={pinned} aria-label={`${pinned ? "Unpin" : "Pin"} ${symbol}`} title="A pinned chart stays visible whatever the coin filter says" data-testid="pin-chart" onClick={onPin}>{pinned ? "Pinned" : "Pin"}</button>
        )}
        {controls.editing && (
          <>
            <button className={`btn sm no-drag ${configOpen ? "primary" : ""}`} aria-pressed={configOpen} aria-label={`Configure ${symbol}`} onClick={() => setConfigOpen((v) => !v)}>Configure</button>
            <button className="btn sm danger no-drag" aria-label={`Remove ${symbol}`} onClick={controls.onRemove}>Remove</button>
          </>
        )}
      </div>
      <div id={bodyId} className="inst-body" hidden={controls.collapsed}>
      {controls.editing && configOpen && (
        <div className="mon-cfg no-drag" role="group" aria-label={`Configure ${symbol}`}>
          <select className="select" aria-label="Instrument" value={panel.instrument_id} onChange={(e) => controls.onConfigure({ instrument_id: e.target.value })}>
            {controls.instrumentOptions.map((i) => <option key={i} value={i}>{i}</option>)}
          </select>
          <select className="select" aria-label="Interval" value={panel.interval} onChange={(e) => controls.onConfigure({ interval: e.target.value })}>
            {CANDLE_INTERVALS.map((i) => <option key={i.id} value={i.id}>{i.label}{i.liveOnly ? " (live)" : ""}</option>)}
          </select>
          <select className="select" aria-label="Saved chart type" value={panel.chart} onChange={(e) => controls.onConfigure({ chart: e.target.value === "line" ? "line" : "candles" })}>
            <option value="candles">Candles</option>
            <option value="line">Line</option>
          </select>
          <label className="check" style={{ fontSize: 12 }}>
            <input type="checkbox" checked={panel.volume} disabled={panel.chart === "line"} onChange={(e) => controls.onConfigure({ volume: e.target.checked })} />
            Volume
          </label>
        </div>
      )}
      <div className="row wrap" style={{ alignItems: "baseline", marginTop: 6, gap: 18 }}>
        <div className={`mid ${dir}`}>{fmt(view.mid)}</div>
        <div className="mono dim" style={{ fontSize: 12 }}>
          bid <span style={{ color: "var(--long)" }}>{fmt(view.quote?.bid)}</span> · ask <span style={{ color: "var(--short)" }}>{fmt(view.quote?.ask)}</span>
          <br />
          spread {view.spread ?? "—"}
          {view.spread_bps !== null && view.spread_bps !== undefined ? ` (${view.spread_bps} bps)` : ""}
        </div>
      </div>
      <div className="grid c4" style={{ gap: 8, margin: "10px 0 8px" }}>
        {[
          ["Last trade", view.trade ? `${fmt(view.trade.price)} × ${view.trade.size ?? "?"} ${view.trade.side ?? ""}` : "—"],
          ["Mark", fmt(view.mark?.value)],
          ["Index", fmt(view.index?.value)],
          ["Funding", view.funding ? `${fmtRate(view.funding.rate)}${view.funding.interval_min ? ` / ${view.funding.interval_min / 60}h` : ""}${left !== null ? ` · ${left > 0 ? "in " + fmtDuration(left) : "due"}` : ""}` : "—"],
        ].map(([k, v]) => (
          <div key={k}>
            <div className="dim" style={{ fontSize: 10, letterSpacing: "0.1em", textTransform: "uppercase", fontWeight: 600 }}>{k}</div>
            <div className="mono" style={{ fontSize: 12 }}>{v}</div>
          </div>
        ))}
      </div>
      <div className="row wrap" style={{ gap: 8, marginBottom: 6 }}>
        <div className="seg sm" role="group" aria-label="Chart type">
          <button className={chart === "candles" ? "on" : ""} aria-pressed={chart === "candles"} onClick={() => setChart("candles")}>Candles</button>
          <button className={chart === "line" ? "on" : ""} aria-pressed={chart === "line"} onClick={() => setChart("line")}>Line</button>
        </div>
        {chart === "candles" && (
          <select className="select no-drag candle-interval" aria-label="Candle interval" data-testid="candle-interval" value={candleInterval} onChange={(e) => setCandleInterval(e.target.value)}>
            {CANDLE_INTERVALS.map((i) => <option key={i.id} value={i.id}>{i.label}{i.liveOnly ? " (live)" : ""}</option>)}
          </select>
        )}
      </div>
      {forecastable && (
        <div className="row wrap" style={{ gap: 8, marginBottom: 6 }}>
          <button className={`btn sm no-drag ${forecastOn ? "primary" : "ghost"}`} aria-pressed={forecastOn} data-testid="forecast-toggle" title="Draw the Kronos model's predicted candles after the last closed candle, with a panel of the numbers (closed candles only; needs the forecaster service)" onClick={() => setForecastOn((v) => !v)}>
            Forecast
          </button>
        </div>
      )}
      {chart === "candles" && ov.toolbar}
      {chart === "candles" ? (
        <CandleChart instrumentId={view.instrument_id} interval={candleInterval} live={candles} rev={rev} epoch={epoch} height={210} fill={controls.fill} volume={panel.volume} overlay={ov.overlay} ghost={forecastOn && forecastable ? ghost : null} feedOff={chartFeedOff(streamsNote, view.instrument_id, candleInterval)} />
      ) : (
        <LiveChart points={points} rev={rev} resetKey={`${view.instrument_id}:${epoch}`} height={170} fill={controls.fill} />
      )}
      {chart === "candles" && ov.legend}
      {forecastOn && forecastable && (
        <ForecastPanel state={forecast} nowS={Math.floor(nowMs / 1000)} symbol={symbol} intervalLabel={CANDLE_INTERVALS.find((i) => i.id === candleInterval)?.label ?? candleInterval} strategies={teleStrategies} labels={labels} />
      )}
      </div>
    </article>
  );
}

function Table({ head, children, empty }: { head: { l: string; num?: boolean }[]; children: React.ReactNode[]; empty: React.ReactNode }) {
  if (children.length === 0) return <div className="empty">{empty}</div>;
  return (
    <div className="tbl-wrap">
      <table className="tbl">
        <thead>
          <tr>{head.map((h) => <th key={h.l} className={h.num ? "num" : ""}>{h.l}</th>)}</tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

type TableKind = "balances" | "positions" | "orders" | "events";

/** The four tables under the charts. `only` draws one of them (a panel of a layout, Patch 5.4); without it all four, as the page always had them. */
function Panels({ s, labels, filter, only, between, scope = "account" }: { s: MonitorState; labels: LabelMap; filter: MonitorFilter; only?: TableKind; between?: React.ReactNode; scope?: PanelScope }) {
  const status = s.status;
  const { settings } = usePlatformStatus();
  // the monitor status is authoritative; before its first snapshot fall back to the platform's active mode
  // Patch D62b: before the first snapshot of the MAINNET backend the fallback is its own environment (real money), never the demo node's mode
  const mainnetNode = s.node === "mainnet";
  const env = status?.environment ?? (mainnetNode ? "mainnet" : settings ? activeMode(settings.mode) : null) ?? "demo";
  const paper = status ? !!status.paper : mainnetNode ? false : settings ? isPaperMode(settings.mode) : false;
  const accounts = [...s.accounts.values()];
  // Patch 4.4: the strategy / coin filter restricts positions, orders and events (balances are the account's, not filtered)
  const positions = [...s.positions.values()].filter((p) => matches(filter, p, labels)).sort((a, b) => a.position_id.localeCompare(b.position_id));
  const orders: MonOrder[] = [...s.orders.values()].filter((o) => matches(filter, o, labels)).sort((a, b) => Number(CLOSED.has(a.status)) - Number(CLOSED.has(b.status)) || b.updated - a.updated).slice(0, 50);
  const events = s.events.filter((e) => matches(filter, e, labels)).slice(-60).reverse();
  const filtering = isFiltering(filter);
  const connected = accounts.length > 0;
  // before the first snapshot nothing is known: no count of zero, and nothing about the mode of the node
  const heard = !!s.status;
  const unheard = (what: string) => `Nothing has arrived from the monitor service, so ${what} are not known.`;
  const show = (k: TableKind) => !only || only === k;
  return (
    <>
      <div className={only ? undefined : "grid c2"} style={only ? undefined : { alignItems: "start" }}>
        {show("balances") && (
        <Panel title={paper ? "Simulated account (paper)" : "Balances"} flush collapsible="balances" summary={heard ? `${accounts.length} account${accounts.length === 1 ? "" : "s"}` : "not known"}>
          {accounts.length === 0 ? (
            <div className="empty">
              {!heard ? (
                unheard("balances")
              ) : paper ? (
                <>No simulated account reported yet. The Demo paper account appears a few seconds after the node has started; if it does not, check the node status in <Link href="/settings">Settings</Link>.</>
              ) : env === "demo" ? (
                <>Data-only mode: this node takes its Demo keys from <code className="mono">.env</code> (the mode is locked there; see <Link href="/settings">Settings</Link>).</>
              ) : (
                <>Data-only mode: add the {env} API keys in <Link href="/settings">Settings → API keys</Link> to see account data (the node restarts to load them).</>
              )}
            </div>
          ) : (
            accounts.map((a) => (
              <div key={a.account_id}>
                <div style={{ padding: "10px 14px" }}><b>{a.account_id}</b> <span className="dim">{[a.account_type, a.source && `source: ${a.source}`, a.updated && `updated ${fmtLocalTime(a.updated)}`].filter(Boolean).join(" · ")}</span></div>
                <Table head={[{ l: "Currency" }, { l: "Total", num: true }, { l: "Locked", num: true }, { l: "Free", num: true }]} empty="No balances reported.">
                  {a.balances.map((b) => (
                    <tr key={b.currency}><td>{b.currency}</td><td className="num">{fmt(b.total)}</td><td className="num">{fmt(b.locked)}</td><td className="num">{fmt(b.free)}</td></tr>
                  ))}
                </Table>
              </div>
            ))
          )}
        </Panel>
        )}
        {show("positions") && (
        <Panel title="Positions" flush collapsible="positions" summary={heard ? `${positions.length} open` : "not known"}>
          <Table head={[{ l: "Instrument" }, { l: "Side" }, { l: "Qty", num: true }, { l: "Avg entry", num: true }, { l: "uPnL", num: true }, { l: "Strategy" }]} empty={!heard ? unheard("positions") : filtering && s.positions.size > 0 ? "No open position matches the filter." : connected ? (paper ? "No open paper positions." : "No open positions.") : <>No account connected (data-only mode): positions are not reconciled. Add API keys in <Link href="/settings">Settings</Link>.</>}>
            {positions.map((p) => {
              const u = p.unrealized_pnl;
              const n = u ? Number(u.amount) : 0;
              return (
                <tr key={p.position_id}>
                  <td className="mono">{p.instrument_id}</td>
                  <td className={sideCls(p.side)}>{p.side ?? "—"}</td>
                  <td className="num">{fmt(p.quantity)}</td>
                  <td className="num">{fmt(p.avg_px_open)}</td>
                  <td className={`num ${n > 0 ? "pos" : n < 0 ? "neg" : ""}`}>{u ? `${fmt(u.amount)} ${u.currency}${u.source === "event" ? " *" : ""}` : "—"}</td>
                  <td className="dim"><StrategyName id={p.strategy_id} labels={labels} /></td>
                </tr>
              );
            })}
          </Table>
        </Panel>
        )}
      </div>
      {!only && between}
      {show("orders") && (
      <Panel title="Orders" flush collapsible="orders" summary={heard ? `${orders.length} order${orders.length === 1 ? "" : "s"}` : "not known"}>
        <OrdersEarlier paper={paper && !!status} session={s.paperSession} filter={filter} empty={s.orders.size === 0} scope={scope}>
        <Table
          head={[{ l: "Updated" }, { l: "Instrument" }, { l: "Strategy" }, { l: "Side" }, { l: "Type" }, { l: "Qty", num: true }, { l: "Filled", num: true }, { l: "Price", num: true }, { l: "Avg fill", num: true }, { l: "Status" }, { l: "Reason" }]}
          empty={!heard ? unheard("orders") : filtering && s.orders.size > 0 ? "No order matches the filter." : connected ? "No orders. Orders appear only while a deployed strategy places them." : <>No account connected (data-only mode) — no orders to show. Add API keys in <Link href="/settings">Settings</Link>.</>}
        >
          {orders.map((o) => (
            <tr key={o.client_order_id}>
              <td className="mono">{fmtLocalTime(o.updated)}</td>
              <td className="mono">{o.instrument_id ?? "—"}</td>
              <td className="dim"><StrategyName id={o.strategy_id} labels={labels} /></td>
              <td className={sideCls(o.side)}>{o.side ?? "—"}</td>
              <td>{o.order_type ?? "—"}</td>
              <td className="num">{fmt(o.quantity)}</td>
              <td className="num">{fmt(o.filled_qty)}</td>
              <td className="num">{fmt(o.price ?? o.trigger_price)}</td>
              <td className="num">{o.avg_px ? fmt(o.avg_px) : "—"}</td>
              <td><Badge kind={o.status === "FILLED" ? "ok" : CLOSED.has(o.status) ? undefined : "warn"}>{o.status}</Badge></td>
              <td className="dim">{o.reason ?? ""}</td>
            </tr>
          ))}
        </Table>
        </OrdersEarlier>
      </Panel>
      )}
      {show("events") && (
      <Panel title="Events" flush collapsible="events" summary={heard ? `${events.length} event${events.length === 1 ? "" : "s"}` : "not known"}>
        {paper && <NewSessionNote session={s.paperSession} empty={s.events.length === 0} />}
        <Table head={[{ l: "Time" }, { l: "Kind" }, { l: "Event" }, { l: "Instrument" }, { l: "Strategy" }, { l: "Side" }, { l: "Qty", num: true }, { l: "Price", num: true }, { l: "Status" }, { l: "Detail" }]} empty={!heard ? unheard("events") : filtering && s.events.length > 0 ? "No event matches the filter." : "No order, fill or position events yet. They appear when the node's account reports activity."}>
          {events.map((e, i) => (
            <tr key={`${e.ts}-${i}`}>
              <td className="mono">{fmtLocalTime(e.ts)}</td>
              <td>{e.kind}</td>
              <td>{e.event}</td>
              <td className="mono">{e.instrument_id ?? "—"}</td>
              <td className="dim"><StrategyName id={e.strategy_id} labels={labels} /></td>
              <td className={sideCls(e.side)}>{e.side ?? "—"}</td>
              <td className="num">{fmt(e.quantity)}</td>
              <td className="num">{fmt(e.price)}</td>
              <td>{e.status ?? ""}</td>
              <td className="dim">{e.detail ?? ""}</td>
            </tr>
          ))}
        </Table>
      </Panel>
      )}
    </>
  );
}

/** The browser storage, or null when it is blocked (reading `localStorage` can throw): the choice is then not remembered. */
function safeStorage(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

/** Patch D62b: the Demo / Mainnet switch of the Monitor (only when the API has a second node). */
function NodeSwitch({ node, mainnetRunning, known, onPick }: { node: NodeId; mainnetRunning: boolean; known: boolean; onPick: (n: NodeId) => void }) {
  return (
    <div className="seg" role="group" aria-label="Monitor node" data-testid="monitor-node-switch">
      <button type="button" className={node === "demo" ? "on" : ""} aria-pressed={node === "demo"} data-testid="monitor-node-demo" onClick={() => onPick("demo")}>
        Demo (paper)
      </button>
      <button type="button" className={node === "mainnet" ? "on" : ""} aria-pressed={node === "mainnet"} data-testid="monitor-node-mainnet" title={mainnetRunning ? "The mainnet node is running (it trades real money only when Real-money trading is on)" : known ? "The mainnet node is not started" : "It is not known whether the mainnet node is started"} onClick={() => onPick("mainnet")}>
        Mainnet (real money)
      </button>
    </div>
  );
}

export default function LivePage() {
  const { settings, deployments, ready } = usePlatformStatus();
  const two = useMemo(() => twoNodeState(deployments, settings), [deployments, settings]);
  // the remembered choice (this browser); Mainnet is only restored while the mainnet node runs
  const [choice, setChoice] = useState<{ node: NodeId; picked: boolean }>(() => ({ node: loadMonitorNode(safeStorage()), picked: false }));
  // Mainnet stays shown while the node runs OR real-money deployments are active on it (a stale status must not hide them)
  const mainnetShowable = two.running || two.activeCount > 0;
  const node = effectiveMonitorNode(choice.node, choice.picked, two.twoNodes, mainnetShowable);
  const pick = (n: NodeId) => {
    setChoice({ node: n, picked: true });
    saveMonitorNode(safeStorage(), n);
    setTabParam(null); // a strategy tab belongs to the node it was opened on (Patch D75): the other node starts on "All"
  };
  const switcher = two.twoNodes ? <NodeSwitch node={node} mainnetRunning={two.running} known={two.known} onPick={pick} /> : null;
  // Mainnet remembered: nothing is mounted (no demo socket opened and thrown away) until the node state is known
  // (until the first answer of the deployments, successful or not; the switch is on the page, so a click ends the wait)
  if (choice.node === "mainnet" && !choice.picked && !ready) {
    return (
      <div className="page">
        <PageHead page="/live" title="Monitor" sub="Read-only view of the node: prices, balances, positions, orders and events straight from the message bus. It can never trade.">
          <div className="row wrap">
            <NodeSwitch node="mainnet" mainnetRunning={two.running} known={two.known} onPick={pick} />
          </div>
        </PageHead>
        <Spinner label="Loading…" />
      </div>
    );
  }
  if (node === "mainnet" && !mainnetShowable) {
    // nothing is asked of a backend that is not there: no request, no socket, no error noise
    return (
      <div className="page">
        <PageHead page="/live" title="Monitor" sub="Read-only view of the mainnet node: prices, balances, positions, orders and events. It can never trade.">
          <div className="row wrap">
            {switcher}
            <EnvBadge env={two.environment} big />
          </div>
        </PageHead>
        <Alert kind="info">
          <span data-testid="mainnet-not-started">
            {two.known ? (
              <><b>The mainnet node is not started.</b> There is nothing to show until it runs. It starts with the lab, so it is down or still starting.</>
            ) : deployments || ready ? (
              <b>The list of mainnet deployments could not be read, so this page does not know what runs with real money.</b>
            ) : (
              "Loading the deployments…"
            )}{" "}
            {two.blockers.filter((b) => b.code !== "not_started").map((b) => b.text).join(" ")}{" "}
            <Link href="/settings">Open Settings</Link>.
          </span>
        </Alert>
      </div>
    );
  }
  return (
    <MonitorNodeContext.Provider value={node}>
      <LiveBody key={node} node={node} switcher={switcher} clearFilter={choice.picked} stale={node === "mainnet" && !two.running ? two.activeCount : 0} />
    </MonitorNodeContext.Provider>
  );
}

function LiveBody({ node, switcher, clearFilter, stale: staleMainnet }: { node: NodeId; switcher: ReactNode; clearFilter: boolean; stale: number }) {
  const s = useMonitor(node);
  const now = useNow(1000);
  const status = s.status;
  const { settings, deployments: allDeployments, ready } = usePlatformStatus();
  // Patch D62b: the deployments of THIS node (the demo node's own fields, or `nodes.mainnet` seen in the same shape)
  const deployments = useMemo(() => nodeView(allDeployments, node), [allDeployments, node]);
  // Patch D75: one tab per deployment of this node, in the order of the Deployments panel (loaded-but-stopped ones included)
  const nothingRuns = !!deployments && !deployments.current && !deployments.active?.length && !allDeployments?.unlisted?.some((u) => (u.node ?? "demo") === node);
  const tabs = useMemo(() => strategyTabs(deployments?.active ?? (deployments?.current ? [deployments.current] : [])), [deployments]);
  const tabParam = useTabParam();
  const tabDep = useMemo(() => (tabParam ? (tabs.find((t) => t.id === tabParam)?.deployment ?? null) : null), [tabs, tabParam]);
  const tabPending = tabParam !== null && tabDep === null && !ready; // the deployments have not been read yet
  const tabGone = tabParam !== null && tabDep === null && ready && deployments !== null; // a strategy tab that this node does not have (any more)
  const [coinPick, setCoinPick] = useState<{ dep: string | null; coins: string[] }>({ dep: null, coins: [] });
  const tabCoins = tabDep && coinPick.dep === tabDep.id ? coinPick.coins : NO_COINS;
  // unsaved layout edits (and Edit layout) of the All tab and of each strategy tab: kept while another tab is shown, lost on a reload
  const [allDraft, setAllDraft] = useState<{ working: LayoutSpec | null; editing: boolean }>({ working: null, editing: false });
  const [tabDrafts, setTabDrafts] = useState<Record<string, TabDraft>>({});
  const tabDepId = tabDep?.id ?? null;
  const onTabDraft = useCallback(
    (d: TabDraft) => {
      if (tabDepId) setTabDrafts((p) => (p[tabDepId]?.working === d.working && p[tabDepId]?.editing === d.editing ? p : { ...p, [tabDepId]: d }));
    },
    [tabDepId],
  );
  const [allChoice, setAllChoice] = useState<string | null | undefined>(undefined); // the layout chosen on the All tab is still chosen after a visit to a strategy tab
  // Patch D20: strategy id -> real name and version; the node status (via the dashboard) first, then the platform's active deployments
  const labels = useMemo(() => withDeploymentLabels(mergeLabels(s.strategies, labelsFromDeployments(deployments)), deployments), [s.strategies, deployments]);
  // Patch 4.4: the strategy / coin filter (URL query + localStorage), its options, the filtered P&L rows and the curves to draw
  const { filter: storedFilter, setFilter, pinned, togglePin } = useMonitorFilter();
  // Patch D75: a strategy tab shows its one deployment: the filter is fixed to it and held in memory only (the stored filter of the All tab is never touched)
  const filter = useMemo(() => (tabDep ? strategyTabFilter(tabDep, tabCoins, labels) : storedFilter), [tabDep, tabCoins, storedFilter, labels]);
  // Patch D62b: the strategy / coin filter names strategies of one node; a switch the user made starts the other node unfiltered
  useEffect(() => {
    if (clearFilter) setFilter(NO_FILTER);
    // once, when this node's Monitor opens
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const { wantSeries } = s;
  const pnlRows = useMemo(() => s.pnl.table?.strategies ?? [], [s.pnl.table]);
  const rowCoin = (r: PnlRow) => r.instrument_id ?? resolveLabel(r.strategy_id, labels)?.instrument_id ?? null;
  const strategyOpts = useMemo(() => {
    const ids = new Set<string>(Object.keys(labels));
    for (const p of s.positions.values()) if (p.strategy_id) ids.add(p.strategy_id);
    for (const o of s.orders.values()) if (o.strategy_id) ids.add(o.strategy_id);
    for (const e of s.events) if (e.strategy_id) ids.add(e.strategy_id);
    for (const r of pnlRows) ids.add(r.strategy_id);
    for (const r of s.history.rows) if (r.strategy_id) ids.add(r.strategy_id);
    const extra = groupRows(pnlRows, labels).map((g) => ({ value: g.key, label: g.label, title: g.title }));
    return strategyOptions(ids, labels, storedFilter.strategies, extra);
  }, [labels, s.positions, s.orders, s.events, s.history.rows, pnlRows, storedFilter.strategies]);
  const coinOpts = useMemo(() => {
    const coins = new Set<string>(s.instruments.keys());
    for (const p of s.positions.values()) coins.add(p.instrument_id);
    for (const h of s.history.rows) if (h.instrument_id) coins.add(h.instrument_id);
    for (const r of pnlRows) {
      const c = r.instrument_id ?? resolveLabel(r.strategy_id, labels)?.instrument_id;
      if (c) coins.add(c);
    }
    for (const d of deployments?.active ?? []) for (const c of deploymentCoins(d)) coins.add(c);
    return coinOptions(coins, storedFilter.coins);
  }, [s.instruments, s.positions, s.history.rows, pnlRows, labels, deployments, storedFilter.coins]);
  // a strategy tab offers the coins of its deployment only
  const tabCoinOpts = useMemo(() => (tabDep ? coinOptions(deploymentCoins(tabDep), tabCoins) : []), [tabDep, tabCoins]);
  const figures = useMemo(() => (tabDep ? strategyFigures(tabDep, s.pnl.table) : null), [tabDep, s.pnl.table]);
  const filtered = isFiltering(filter);
  // Patch 4.2 + 4.3: strategy telemetry. The strategies that send it, restricted by the strategy / coin filter; and the
  // running strategies that pass the filter but send nothing (compiled before v25, or telemetry switched off)
  const tele = useTelemetrySummary();
  const teleRows = useMemo(() => (tele.rows ?? []).filter((r) => matches(filter, { strategy_id: r.strategy_id, instrument_id: r.instrument_id }, labels)), [tele.rows, filter, labels]);
  const teleMissing = useMemo(() => {
    if (!tele.rows) return [];
    const sending = new Set(tele.rows.map((r) => r.strategy_id));
    return Object.keys(labels).filter((id) => !sending.has(id) && matches(filter, { strategy_id: id, instrument_id: labels[id].instrument_id }, labels));
  }, [tele.rows, labels, filter]);
  const groups = useMemo(
    () => groupRows(pnlRows.filter((r) => matches(filter, { strategy_id: r.strategy_id, instrument_id: rowCoin(r) }, labels, r.deployment_id)), labels),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [pnlRows, filter, labels],
  );
  const combined = useMemo(() => sumTotals(groups), [groups]);
  const withCurve = s.pnl.table?.series;
  const curveGroups = useMemo(() => groups.filter((g) => g.rows.some((r) => withCurve?.includes(r.strategy_id))).slice(0, MAX_CURVE_GROUPS), [groups, withCurve]);
  const wantedIds = useMemo(() => curveIds(curveGroups, withCurve ?? []), [curveGroups, withCurve]);
  const wantedKey = wantedIds.join("|");
  useEffect(() => {
    wantSeries(wantedKey ? wantedKey.split("|") : []);
  }, [wantSeries, wantedKey]);
  const curves = useMemo(() => groupCurves(curveGroups, s.pnl.series), [curveGroups, s.pnl.series]);
  const realizedOf = (d: Deployment): string | null => {
    if (!s.pnl.table) return null;
    const ids = new Set(deploymentStrategyIds(d));
    const mine = pnlRows.filter((r) => (r.deployment_id ? r.deployment_id === d.id : ids.has(r.strategy_id)));
    return mine.length > 0 ? moneyText(sumTotals(mine), "realized") : null;
  };
  // node age extrapolated from the time the last status arrived
  const sinceStatus = s.statusAt ? Math.max(0, now - s.statusAt) / 1000 : 0;
  const age = status && status.node_age_s !== null ? status.node_age_s + sinceStatus : null;
  const stale = age !== null && age > STALE_NODE_S;

  // Patch D55: the streams the monitor does not follow (nothing without a note: every stream is followed, or an older dashboard)
  const streamsNote = parseStreamsNote(status?.streams_note);
  const streamLines = streamsNote ? streamsWarning(streamsNote) : null;
  // Patch D72: the Monitor's open positions and the node's own account disagree (nothing without a note)
  const monitorNote = parseMonitorNote(status?.monitor_note);
  let banner: { text: string; bad: boolean } | null = null;
  if (!s.wsOpen) banner = { text: "Lost connection to the monitor service — reconnecting…", bad: true };
  else if (status && !status.redis_connected) banner = { text: `The monitor cannot reach Redis${status.redis_error ? ` (${status.redis_error})` : ""}. Retrying…`, bad: true };
  else if (status && status.streams === 0) banner = { text: status.msgbus_streams ? (node === "mainnet" ? "No mainnet node message bus streams in Redis yet. Is the mainnet node running?" : "No node message bus streams in Redis yet. Is the node running?") : "MSGBUS_STREAMS=false: the node publishes no message bus streams, so there is no live data.", bad: false };
  else if (stale && age !== null) banner = { text: `Node is stale: nothing received for ${fmtAge(age).replace(" ago", "")}. Data may be out of date.`, bad: false };

  const instruments = [...s.instruments.values()].sort((a, b) => a.instrument_id.localeCompare(b.instrument_id));
  // the history of earlier paper sessions is shown once the monitor says the node is in paper mode (its journal is
  // served by the same dashboard, so there is nothing to show before the first snapshot)
  const paper = !!status?.paper;
  // Patch 5.4: every panel under the charts, by kind. `inGrid` = it is a panel of a layout (an empty Deployments panel says so; Previous
  // paper sessions explains itself outside paper mode); otherwise the page as it always was.
  const scope: PanelScope = tabDep ? "strategy" : "account"; // Patch D75: a strategy tab counts nothing of the whole account or session
  const infoPanel = (kind: InfoKind, inGrid: boolean): React.ReactNode => {
    switch (kind) {
      case "deployments":
        return <DeploymentsPanel node={node} positions={s.accounts.size > 0 ? [...s.positions.values()] : null} visible={(d) => matchesDeployment(filter, d, labels)} realizedOf={realizedOf} showEmpty={inGrid} scope={scope} />;
      case "pnl":
        return <StrategyPnlPanel pnl={s.pnl} groups={groups} combined={combined} filtered={filtered} labels={labels} session={paper ? s.paperSession : null} scope={scope} nothingRuns={nothingRuns} />;
      case "equity":
        return <EquityPanel equity={s.equity} paper={paper} hasAccount={s.accounts.size > 0} feedLive={s.wsOpen && !stale && !!status && status.redis_connected && !status.node_stale} strategyCurves={s.pnl.table && !s.pnl.unavailable ? curves : null} curvesCurrency={s.pnl.table?.currency ?? null} curvesHint={filtered && groups.length === 0 ? "No strategy matches the filter." : null} />;
      case "indicators":
        return null; // a block of its own (see `renderBlock`): it needs the live candles and, in a strategy tab, its coin
      case "decision":
        return <DecisionPanel rows={teleRows} unavailable={tele.unavailable} loaded={tele.rows !== null} expected={teleMissing} labels={labels} nowMs={now} environment={status?.environment ?? null} />;
      case "history":
        return <PositionHistory history={s.history} labels={labels} filter={filter} onMore={s.moreHistory} paper={paper} session={s.paperSession} scope={scope} />;
      case "balances":
      case "positions":
      case "orders":
      case "events":
        return <Panels s={s} labels={labels} filter={filter} only={kind} scope={scope} />;
      case "ledger":
        return paper || inGrid ? <StrategyLedger paper={paper} refreshKey={s.epoch} endedRuns={s.pnl.table?.endedRuns ?? 0} labels={labels} /> : null;
      case "sessions":
        return paper ? (
          <PaperSessions refreshKey={s.epoch} />
        ) : inGrid ? (
          <Panel title="Previous paper sessions" flush collapsible="sessions">
            <div className="empty" data-testid="paper-sessions-off">Earlier paper sessions are listed here when the node runs in Demo (paper) mode.</div>
          </Panel>
        ) : null;
    }
  };
  // a block of the grid: a chart card or an info panel (the same for the All tab and a strategy tab; what each shows follows `filter`)
  const renderBlock = (p: AnyPanel, controls: PanelControls): ReactNode =>
    isChart(p) ? (
      <InstrumentCard panel={p} controls={controls} view={s.instruments.get(p.instrument_id) ?? { instrument_id: p.instrument_id }} points={s.series.get(p.instrument_id) ?? []} candles={s.candles.get(p.instrument_id)} rev={s.rev} epoch={s.epoch} nowMs={now} statusAtMs={s.statusAt} wsOpen={s.wsOpen} canPin={filter.coins.length > 0 && !tabDep} pinned={pinned.includes(p.instrument_id)} onPin={() => togglePin(p.instrument_id)} teleStrategies={teleRows.filter((r) => r.instrument_id === p.instrument_id)} labels={labels} streamsNote={streamsNote} />
    ) : p.kind === "indicators" ? (
      <IndicatorsBlock scope={tabDep ? "tab" : "all"} coin={p.coin} controls={controls} filter={filter} rows={teleRows} labels={labels} unavailable={tele.unavailable} loaded={tele.rows !== null} candles={s.candles} rev={s.rev} epoch={s.epoch} />
    ) : (
      infoPanel(p.kind, !controls.defaultView)
    );
  return (
    <div className="page">
      <PageHead page="/live" title="Monitor" sub={node === "mainnet" ? "Read-only view of the mainnet node: prices, balances, positions, orders and events straight from the message bus. It can never trade." : "Read-only view of the node: prices, balances, positions, orders and events straight from the message bus. It can never trade."}>
        <div className="row wrap">
          {switcher}
          {status ? <EnvBadge env={status.environment} paper={status.paper} big /> : node === "mainnet" ? <EnvBadge env="mainnet" big /> : settings && activeMode(settings.mode) ? <EnvBadge env={activeMode(settings.mode)} paper={isPaperMode(settings.mode)} big /> : <Badge>env ?</Badge>}
          {status && <Badge kind={status.mode === "DATA+ACCOUNT" ? "ok" : undefined} big>{status.mode}</Badge>}
          <Badge kind={s.wsOpen ? "ok" : "bad"} big>{s.wsOpen ? <><span className="live-dot" /> live</> : "disconnected"}</Badge>
          <Badge kind={!status || age === null ? "warn" : stale || !s.wsOpen ? "warn" : "ok"} big>node: {age === null ? "never seen" : `${fmtAge(age)}${stale ? " — STALE" : ""}`}</Badge>
          {status && <span className="dim mono" style={{ fontSize: 11.5 }}>{status.streams} streams · {status.messages.toLocaleString("en-US")} msgs</span>}
        </div>
      </PageHead>
      <KpiCards equity={s.equity} mainnet={node === "mainnet"} />
      <StrategyTabBar tabs={tabs} active={tabDep?.id ?? null} onPick={setTabParam} />
      {staleMainnet > 0 && (
        <div style={{ marginBottom: 14 }} data-testid="mainnet-stale">
          <Alert kind="warn">The mainnet node is not publishing its status: its {staleMainnet} deployment{staleMainnet === 1 ? "" : "s"} cannot be checked. What is shown here may be out of date.</Alert>
        </div>
      )}
      {banner && <div style={{ marginBottom: 14 }}><Alert kind={banner.bad ? "bad" : "warn"}>{banner.text}</Alert></div>}
      {monitorNote && (
        <div style={{ marginBottom: 14 }} data-testid="monitor-note">
          <Alert kind="warn">{monitorNote}</Alert>
        </div>
      )}
      {streamLines && (
        <div style={{ marginBottom: 14 }} data-testid="streams-warning">
          <Alert kind="warn">{streamLines.map((line, i) => <div key={i}>{line}</div>)}</Alert>
        </div>
      )}
      {tabGone && (
        <div className="dim" style={{ fontSize: 13, marginBottom: 14 }} data-testid="strategy-tab-gone">
          The strategy tab you asked for is not on this node any more (its deployment was removed or never ran here), so All is shown.
        </div>
      )}
      {tabPending ? (
        <Spinner label="Loading the deployments…" />
      ) : tabDep && figures ? (
        <div data-testid="strategy-tab-body" data-deployment-id={tabDep.id} data-strategy-id={tabDep.strategy_id}>
          <StrategyFiguresLine figures={figures} />
          {deploymentCoins(tabDep).length > 1 && <MonitorFilterBar fixedStrategy filter={filter} onChange={(f) => setCoinPick({ dep: tabDep.id, coins: f.coins })} strategies={[]} coins={tabCoinOpts} />}
          <StrategyGrid key={tabDep.id} strategyId={tabDep.strategy_id} coins={deploymentCoins(tabDep)} visible={(id) => chartVisible(filter, NO_COINS, id)} renderPanel={renderBlock} initialDraft={tabDrafts[tabDep.id]} onDraft={onTabDraft} />
        </div>
      ) : (
        <>
          <MonitorFilterBar filter={filter} onChange={setFilter} strategies={strategyOpts} coins={coinOpts} />
          <MonitorGrid instrumentIds={instruments.map((v) => v.instrument_id)} emptyNote="Waiting for the first snapshot…" visible={(id) => chartVisible(filter, pinned, id)} renderPanel={renderBlock} initialChoice={allChoice} onChoice={setAllChoice} initialDraft={allDraft} onDraft={setAllDraft} />
        </>
      )}
    </div>
  );
}
