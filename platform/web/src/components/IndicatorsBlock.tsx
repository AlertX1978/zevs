"use client";

// Patch D77: the "Indicators" block of the Monitor: ONE strategy's indicator values (the telemetry it already publishes) as a chart with
// several panes on one time axis. The top pane is the price (candles) with every value that is in the price's own unit (moving averages,
// bands, levels); under it one pane per scale group (RSI, MACD, ADX, ...), a value of an unknown kind in a pane of its own. Under the
// block's title a legend per pane names every value as the Builder shows it, with its last value; a click hides or shows that line (kept
// in the page only: a layout holds no per-block settings). The entries and exits of the strategy are marked on the price pane. When
// there is nothing to draw the block says so in one sentence and gives the likely reasons.
//
// Isolation: the rows it gets are the page's telemetry rows AFTER the page's strategy / coin filter. In a strategy tab that filter is
// that deployment (every one of its Nautilus strategy ids, nothing else), so nothing of another deployment can reach this block. On the
// "All" tab the block draws only when exactly one strategy is chosen in the filter, and never mixes the values of two deployments.

import { useEffect, useMemo, useState } from "react";
import { CandleChart, type ChartOverlay, type IndicatorPane } from "@/components/CandleChart";
import type { PanelControls } from "@/components/MonitorGrid";
import { Badge } from "@/components/ui";
import { splitInstrument } from "@/lib/format";
import { CANDLE_INTERVALS, type Candle } from "@/lib/candles";
import { PRICE_PANE, chartPoints, defaultInterval, drawn, groupBlocks, indicatorsState, legendOf, minChartHeight, notDrawnText, precisionFor, subPanes, unnamedOutputs, unnamedText, showAdvice, UNNAMED_ADVICE, ADVICE_STEPS, ADVICE_NOTE } from "@/lib/indicators";
import { useMonitorNode } from "@/lib/monitor-node";
import { strategyKey, type MonitorFilter } from "@/lib/monitor-filter";
import { labelText, resolveLabel, type LabelMap } from "@/lib/strategy-labels";
import { levelLines, markersFrom, type LevelLine, type TeleSummary } from "@/lib/telemetry";
import { useIndicatorSeries, useLatest, useLog } from "@/lib/telemetry-hooks";

const byNewest = (a: TeleSummary, b: TeleSummary) => (a.age_s ?? Infinity) - (b.age_s ?? Infinity);

export interface IndicatorsBlockProps {
  /** "tab": a strategy tab (the block names a coin); "all": the All tab (the filter names the strategy) */
  scope: "tab" | "all";
  /** the coin of a strategy tab's block (its slot resolved); unused on the All tab */
  coin?: string;
  controls: PanelControls;
  /** the page's filter, and the telemetry rows that pass it */
  filter: MonitorFilter;
  rows: TeleSummary[];
  labels: LabelMap;
  /** the Monitor service has no telemetry endpoints */
  unavailable: boolean;
  /** the list of strategies that send telemetry has been answered */
  loaded: boolean;
  /** the live candles the Monitor holds, by instrument and interval, and what announces a change */
  candles: Map<string, Map<string, Candle[]>>;
  rev: number;
  epoch: number;
}

export function IndicatorsBlock({ scope, coin: tabCoin, controls, filter, rows, labels, unavailable, loaded, candles, rev, epoch }: IndicatorsBlockProps) {
  const node = useMonitorNode();
  // which strategy and coin: a strategy tab names the coin, the All tab takes the coins of the chosen strategy (a pick when it has several)
  const strategyKeys = new Set(rows.map((r) => strategyKey(r.strategy_id, labels)));
  const oneStrategy = scope === "tab" || (filter.strategies.length === 1 && strategyKeys.size <= 1);
  const coinList = useMemo(() => [...new Set(rows.map((r) => r.instrument_id))].sort(), [rows]);
  const [coinPick, setCoinPick] = useState<string | null>(null);
  const coin = scope === "tab" ? tabCoin : coinPick && coinList.includes(coinPick) ? coinPick : coinList[0];
  const row = useMemo(() => (oneStrategy && coin ? ([...rows].filter((r) => r.instrument_id === coin).sort(byNewest)[0] ?? null) : null), [oneStrategy, rows, coin]);
  const strategyId = row?.strategy_id ?? null;
  const active = !controls.collapsed && oneStrategy && !!row;

  const latest = useLatest(strategyId, active);
  const meta = latest?.meta ?? null;
  const grouping = useMemo(() => groupBlocks(meta), [meta]);
  const keys = useMemo(() => grouping.series.map((s) => s.key), [grouping]);
  const { series, loaded: seriesLoaded } = useIndicatorSeries(strategyId, meta?.m ?? "", keys, active && keys.length > 0);
  const log = useLog(active && keys.length > 0, strategyId ?? undefined, ["entry", "exit"]);

  // what can be drawn: the outputs the Monitor service really holds points for (whatever the table names); the rest is named under the legend
  const newestBar = latest?.bar?.t ?? null;
  const barSeconds = meta?.bs ?? 60;
  const plan = useMemo(() => drawn(grouping, series, newestBar, barSeconds), [grouping, series, newestBar, barSeconds]);
  const points = useMemo(() => plan.grouping.series.reduce((n, s) => n + (series[s.key]?.length ?? 0), 0), [plan, series]);
  const state = indicatorsState({ scope, oneStrategy, unavailable, loaded, row, latestLoaded: latest !== null, meta, grouping, seriesLoaded, points, mainnet: node === "mainnet", hours: latest?.hours });

  // the timeframe of the chart: the strategy's own bar size when it has a chart size, else the user's pick (this visit only)
  const [picked, setPicked] = useState<string | null>(null);
  const interval = picked && CANDLE_INTERVALS.some((i) => i.id === picked) ? picked : defaultInterval(meta?.bs);
  const chartSeconds = CANDLE_INTERVALS.find((i) => i.id === interval)?.seconds ?? 60;

  // the lines the user switched off (this visit only: a layout has no place for per-block settings)
  const [hiddenState, setHiddenState] = useState<{ sid: string | null; keys: string[] }>({ sid: null, keys: [] });
  const hidden = useMemo(() => new Set(hiddenState.sid === strategyId ? hiddenState.keys : []), [hiddenState, strategyId]);
  const setHidden = (keys: string[], hide: boolean) => {
    const next = new Set(hidden);
    for (const k of keys) {
      if (hide) next.add(k);
      else next.delete(k);
    }
    setHiddenState({ sid: strategyId, keys: [...next] });
  };
  const toggle = (key: string) => setHidden([key], !hidden.has(key));

  // markers and levels change rarely: they are rebuilt on a cheap key, not on every poll answer
  const logKey = log ? `${log.length}:${log[0]?.n ?? 0}:${log[log.length - 1]?.n ?? 0}:${log[log.length - 1]?.ts ?? 0}` : "";
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const markers = useMemo(() => (log ? markersFrom(log, barSeconds, chartSeconds, { entries: true, exits: true, signals: false }) : []), [logKey, barSeconds, chartSeconds]);
  const levelsKey = JSON.stringify(levelLines(latest?.bar ?? null));
  const levels = useMemo(() => JSON.parse(levelsKey) as LevelLine[], [levelsKey]);
  // the points of every line on the chart's candle times: rebuilt when the series or the timeframe changes (never on a plain render)
  const lineData = useMemo(() => {
    const m = new Map<string, { time: number; value: number }[]>();
    for (const s of plan.grouping.series) m.set(s.key, chartPoints(series[s.key], barSeconds, chartSeconds));
    return m;
  }, [plan, series, barSeconds, chartSeconds]);
  const overlay = useMemo<ChartOverlay>(
    () => ({
      lines: plan.grouping.series.filter((s) => s.pane === PRICE_PANE).map((s) => ({ key: s.key, label: s.label, color: s.color, dash: s.dash, hidden: hidden.has(s.key), data: lineData.get(s.key) ?? [] })),
      markers,
      levels,
    }),
    [plan, lineData, hidden, markers, levels],
  );
  const panes = useMemo<IndicatorPane[]>(
    () =>
      subPanes(plan.grouping).map((p) => ({
        id: p.id,
        title: p.title,
        refs: p.refs,
        lines: plan.grouping.series
          .filter((s) => s.pane === p.id)
          .map((s) => {
            const data = lineData.get(s.key) ?? [];
            return { key: s.key, label: s.label, color: s.color, dash: s.dash, hidden: hidden.has(s.key), precision: precisionFor(data.map((d) => d.value)), data };
          }),
      })),
    [plan, lineData, hidden],
  );
  const legend = useMemo(() => legendOf(plan.grouping, series, hidden), [plan, series, hidden]);
  const notDrawn = seriesLoaded ? notDrawnText(plan.missing, plan.grouping.series.length) : "";
  const unnamedCount = unnamedOutputs(meta, latest?.bar?.x);
  const unnamed = unnamedText(unnamedCount); // the notes box holds this alone; the advice has a row of its own (a 56 px scrolling box would hide it)
  const advice = unnamedCount > 0 && showAdvice(meta ? meta.cv : null);
  // Patch D78: the steps behind "How?" (in the page only: never saved in a layout)
  const [howOpen, setHowOpen] = useState(false);
  const howShown = advice && howOpen;
  useEffect(() => {
    if (!howShown) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setHowOpen(false);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [howShown]);

  const [symbol, product] = coin ? splitInstrument(coin) : ["", ""];
  const label = strategyId ? resolveLabel(strategyId, labels) : undefined;
  const shownOk = state.kind === "ok" && !!coin;

  return (
    <article className={`inst-card ${controls.editing ? "editing" : ""} ${controls.collapsed ? "is-collapsed" : ""}`} data-testid="indicators-block" data-state={state.kind} data-scope={scope} data-instrument={coin ?? ""} data-strategy-id={strategyId ?? ""} data-interval={interval}>
      <div className={`row wrap ${controls.editing ? "panel-drag" : ""}`} data-testid="indicators-head">
        {controls.editing && <span className="grip" aria-hidden="true">⠿</span>}
        <button type="button" className="panel-toggle no-drag" aria-expanded={!controls.collapsed} aria-label={`${controls.collapsed ? "Expand" : "Collapse"} the indicators`} data-testid="indicators-toggle" data-panel={controls.collapseName} onClick={controls.onToggleCollapse}>
          <span aria-hidden="true">{controls.collapsed ? "▸" : "▾"}</span>
        </button>
        <h3 className={controls.editing ? undefined : "panel-title-toggle no-drag"} style={{ fontSize: 17 }} data-testid="indicators-title" onClick={controls.editing ? undefined : controls.onToggleCollapse}>Indicators</h3>
        {symbol && <Badge>{symbol}</Badge>}
        {product && <Badge>{product}</Badge>}
        {label && <span className="dim" style={{ fontSize: 12 }} data-testid="indicators-strategy">{labelText(label)}</span>}
        <div className="sp" />
        {scope === "all" && coinList.length > 1 && !controls.collapsed && (
          <select className="select no-drag" aria-label="Indicators coin" data-testid="indicators-coin" value={coin ?? ""} onChange={(e) => setCoinPick(e.target.value)}>
            {coinList.map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        )}
        {shownOk && !controls.collapsed && (
          <select className="select no-drag candle-interval" aria-label="Indicators timeframe" data-testid="indicators-interval" value={interval} onChange={(e) => setPicked(e.target.value)}>
            {CANDLE_INTERVALS.map((i) => <option key={i.id} value={i.id}>{i.label}{i.liveOnly ? " (live)" : ""}</option>)}
          </select>
        )}
        {controls.editing && (
          <>
            {scope === "tab" && (
              <select className="select no-drag" aria-label="Indicators coin" data-testid="indicators-slot" value={tabCoin ?? ""} onChange={(e) => controls.onConfigure({ instrument_id: e.target.value })}>
                {controls.instrumentOptions.map((i) => <option key={i} value={i}>{i}</option>)}
              </select>
            )}
            <button className="btn sm danger no-drag" aria-label="Remove Indicators" data-testid="indicators-remove" onClick={controls.onRemove}>Remove</button>
          </>
        )}
      </div>
      <div className="inst-body ind-body" hidden={controls.collapsed}>
        {state.kind !== "ok" && (
          <div className="empty" data-testid="indicators-empty" data-kind={state.kind}>
            <div data-testid="indicators-empty-text">{state.text}</div>
            {state.hints.length > 0 && (
              <ul className="dim" style={{ margin: "6px 0 0 18px", padding: 0, fontSize: 12, textAlign: "left" }} data-testid="indicators-hints">
                {state.hints.map((h) => <li key={h}>{h}</li>)}
              </ul>
            )}
          </div>
        )}
        {shownOk && coin && (
          <>
            <div className="ind-legend" data-testid="indicators-legend">
              {legend.map((p) => (
                <div key={p.id} className="ind-legend-pane" data-testid="indicators-legend-pane" data-pane={p.id}>
                  <span className="dim ind-legend-title">{p.title}</span>
                  <span className="ind-legend-all no-drag">
                    <button type="button" className="ind-legend-link" data-testid="indicators-pane-all" aria-label={`Show all lines of ${p.title}`} onClick={() => setHidden(p.entries.map((e) => e.key), false)}>all</button>
                    <button type="button" className="ind-legend-link" data-testid="indicators-pane-none" aria-label={`Hide all lines of ${p.title}`} onClick={() => setHidden(p.entries.map((e) => e.key), true)}>none</button>
                  </span>
                  {p.entries.map((e) => (
                    <button key={e.key} type="button" className={`ind-legend-btn no-drag ${e.hidden ? "off" : ""}`} aria-pressed={!e.hidden} title="Click to hide or show this line" data-testid="indicators-legend-item" data-key={e.key} data-hidden={e.hidden ? "yes" : "no"} data-color={e.color} data-dash={e.dash} onClick={() => toggle(e.key)}>
                      <span className="ind-swatch" style={{ borderTopColor: e.color, borderTopStyle: e.dash === 0 ? "solid" : e.dash === 1 ? "dotted" : "dashed" }} aria-hidden="true" /> {e.label} <span className="mono dim">{e.last}</span>
                    </button>
                  ))}
                </div>
              ))}
            </div>
            {(notDrawn || unnamed) && (
              <div className="dim ind-notes" data-testid="indicators-notes">
                {notDrawn && <div data-testid="indicators-not-drawn">{notDrawn}</div>}
                {unnamed && <div data-testid="indicators-unnamed">{unnamed}</div>}
              </div>
            )}
            {advice && (
              <div className="ind-advice" data-testid="indicators-advice-row">
                <span data-testid="indicators-advice">{UNNAMED_ADVICE}</span>{" "}
                <button type="button" className="ind-legend-link no-drag" data-testid="indicators-how" aria-expanded={howShown} aria-controls="ind-how-panel" onClick={() => setHowOpen((o) => !o)}>How?</button>
              </div>
            )}
            {howShown && (
              <div className="ind-how-anchor">
                <div className="ind-how no-drag" id="ind-how-panel" role="region" aria-label="How to see all the outputs" data-testid="indicators-how-panel">
                  <div className="row">
                    <b>How to see them all</b>
                    <div className="sp" />
                    <button type="button" className="btn sm" data-testid="indicators-how-close" onClick={() => setHowOpen(false)}>Close</button>
                  </div>
                  <ol data-testid="indicators-how-steps">
                    {ADVICE_STEPS.map((t) => <li key={t}>{t}</li>)}
                  </ol>
                  <div className="dim" data-testid="indicators-how-note">{ADVICE_NOTE}</div>
                </div>
              </div>
            )}
            <CandleChart instrumentId={coin} interval={interval} live={candles.get(coin)} rev={rev} epoch={epoch} height={minChartHeight(panes.length)} fill={controls.fill} volume={false} overlay={overlay} panes={panes} minHeight={minChartHeight(panes.length)} testId="indicators-chart" pageWheel />
            {state.text && <div className="warn" style={{ fontSize: 12, marginTop: 4 }} data-testid="indicators-note">{state.text}</div>}
          </>
        )}
      </div>
    </article>
  );
}
