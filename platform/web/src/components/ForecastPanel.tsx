"use client";

// Patch 5.4: the forecast panel of a Monitor chart card: what the Kronos model predicts for this coin and candle interval
// (the ghost candles on the chart), when it was made and from what, and - separately labelled - the forecast outputs of the
// running strategies' own Kronos blocks (from their telemetry; nothing extra is requested for them).

import { useState, type ReactNode } from "react";
import { Badge } from "@/components/ui";
import { StrategyName } from "@/components/StrategyName";
import type { ChartForecastState } from "@/lib/chart-forecast-hooks";
import {
  fmtForecastPrice,
  fmtPctSigned,
  modelText,
  paramsText,
  stalenessText,
  barsBehind,
  strategyForecastRows,
  waitText,
  type ForecastReady,
} from "@/lib/chart-forecast";
import { fmtDateTime } from "@/lib/format";
import { useLatest } from "@/lib/telemetry-hooks";
import type { TeleSummary } from "@/lib/telemetry";
import type { LabelMap } from "@/lib/strategy-labels";

function Cell({ k, v, id, tone }: { k: string; v: string; id: string; tone?: "pos" | "neg" }) {
  return (
    <div>
      <div className="dim" style={{ fontSize: 10, letterSpacing: "0.1em", textTransform: "uppercase", fontWeight: 600 }}>{k}</div>
      <div className={`mono ${tone ?? ""}`} style={{ fontSize: 12 }} data-testid={id}>{v}</div>
    </div>
  );
}

const tone = (v: number): "pos" | "neg" | undefined => (v > 0 ? "pos" : v < 0 ? "neg" : undefined);

function ReadyView({ f, nowS, symbol, intervalLabel }: { f: ForecastReady; nowS: number; symbol: string; intervalLabel: string }) {
  const behind = barsBehind(f, nowS);
  const s = f.summary;
  return (
    <div data-testid="forecast-ready">
      <div className="row wrap" style={{ gap: 8, marginBottom: 6, alignItems: "baseline" }}>
        <b data-testid="forecast-coin">{symbol} · {intervalLabel}</b>
        <span className="dim" data-testid="forecast-made">
          made at <span className="mono">{fmtDateTime(f.anchor.closed_at)}</span> on the candle that closed then (last close {fmtForecastPrice(f.anchor.close)})
        </span>
        <span data-testid="forecast-stale" data-behind={behind}>
          <Badge kind={behind === 0 ? "ok" : "warn"}>{behind === 0 ? "current" : `${behind} behind`}</Badge>
        </span>
        {f.cached && <span className="dim" style={{ fontSize: 11 }} data-testid="forecast-cached">cached</span>}
      </div>
      <div className="grid c4" style={{ gap: 8, margin: "6px 0" }}>
        <Cell k={`Close in ${f.horizon} candles`} v={fmtForecastPrice(s.close)} id="forecast-close" />
        <Cell k="Change vs last close" v={fmtPctSigned(s.pct)} id="forecast-pct" tone={tone(s.pct)} />
        <Cell k="High over the horizon" v={`${fmtForecastPrice(s.high)} (${fmtPctSigned(s.high_pct)})`} id="forecast-high" />
        <Cell k="Low over the horizon" v={`${fmtForecastPrice(s.low)} (${fmtPctSigned(s.low_pct)})`} id="forecast-low" />
      </div>
      <div className="grid c4" style={{ gap: 8, margin: "6px 0" }}>
        <Cell k="Spread (p90 - p10)" v={s.spread === null ? "needs samples ≥ 2" : fmtForecastPrice(s.spread)} id="forecast-spread" />
        <Cell k="Lookback / horizon" v={`${f.lookback} / ${f.horizon} candles`} id="forecast-window" />
        <Cell k="Samples / seed" v={`${f.samples} / ${f.seed}`} id="forecast-sampling" />
        <Cell k="Model" v={modelText(f.model)} id="forecast-model" />
      </div>
      <div className="dim" style={{ fontSize: 11 }} data-testid="forecast-params" title="Closed candles only: the forming candle is never an input. The same candles and seed always give the same forecast.">
        {paramsText(f)} · {stalenessText(f, nowS)}
      </div>
    </div>
  );
}

/** The strategy's own Kronos outputs (one strategy). Renders nothing for a strategy without a Kronos block. */
function StrategyRows({ row, labels }: { row: TeleSummary; labels: LabelMap }) {
  const latest = useLatest(row.strategy_id, true);
  const rows = strategyForecastRows(latest?.meta ?? null, latest?.bar ?? row.bar);
  if (rows.length === 0) return null;
  return (
    <div data-testid="forecast-strategy" data-strategy-id={row.strategy_id} style={{ marginTop: 6 }}>
      <div style={{ fontSize: 12 }}>
        <b><StrategyName id={row.strategy_id} labels={labels} /></b> <span className="dim">· the strategy&apos;s own forecast (its Kronos block, not the chart&apos;s)</span>
      </div>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr><th>Block</th><th className="num">Close</th><th className="num">High</th><th className="num">Low</th><th className="num">Change</th><th className="num">Spread</th><th>Fresh</th></tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.index} data-testid="forecast-strategy-row" data-block={r.index} data-fresh={String(r.fresh)}>
                <td>{r.label}</td>
                <td className="num" data-field="close">{fmtForecastPrice(r.close)}</td>
                <td className="num" data-field="high">{fmtForecastPrice(r.high)}</td>
                <td className="num" data-field="low">{fmtForecastPrice(r.low)}</td>
                <td className="num" data-field="pct">{fmtPctSigned(r.pct)}</td>
                <td className="num" data-field="spread">{fmtForecastPrice(r.spread)}</td>
                <td>{r.fresh === null ? "no value" : r.fresh ? "fresh" : "held"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/**
 * The collapsible forecast panel under a chart. `state` is the chart's forecast (`useChartForecast`); `strategies` are the
 * strategies of this coin that send telemetry (and pass the Monitor's filters).
 */
export function ForecastPanel({ state, nowS, symbol, intervalLabel, strategies, labels }: { state: ChartForecastState; nowS: number; symbol: string; intervalLabel: string; strategies: TeleSummary[]; labels: LabelMap }) {
  const [open, setOpen] = useState(true);
  const { result, loading } = state;
  let status = "loading";
  let body: ReactNode = <div className="dim" data-testid="forecast-loading">Asking the forecaster…</div>;
  if (result?.kind === "unavailable") {
    status = "unavailable";
    body = (
      <div data-testid="forecast-unavailable">
        <div>The Kronos forecaster is off or not reachable, so no ghost candles are drawn.</div>
        <div className="dim" style={{ fontSize: 12, margin: "4px 0" }}>{result.message}</div>
        <div style={{ fontSize: 12 }} data-testid="forecast-starts-itself">It starts with the lab by itself, so it may still be starting. This page checks again by itself.</div>
      </div>
    );
  } else if (result?.kind === "error") {
    status = "error";
    body = <div className="warn" data-testid="forecast-error">{result.message}</div>;
  } else if (result?.kind === "ok") {
    const f = result.forecast;
    status = f.state;
    body =
      f.state === "ready" ? (
        <ReadyView f={f} nowS={nowS} symbol={symbol} intervalLabel={intervalLabel} />
      ) : (
        <>
          <div className="dim" data-testid="forecast-wait">{waitText(f)}</div>
          {state.lastReady && <div style={{ marginTop: 6 }}><ReadyView f={state.lastReady} nowS={nowS} symbol={symbol} intervalLabel={intervalLabel} /></div>}
        </>
      );
  } else if (!loading) {
    status = "idle";
  }
  return (
    <div className="panel-sub" data-testid="forecast-panel" data-state={status} style={{ borderTop: "1px solid var(--line)", marginTop: 8, paddingTop: 8 }}>
      <div className="row" style={{ gap: 8 }}>
        <b style={{ fontSize: 13 }}>Kronos forecast</b>
        <span className="dim" style={{ fontSize: 11 }}>ghost candles on the chart · closed candles only · not advice</span>
        <div className="sp" />
        <button className="btn sm ghost no-drag" aria-expanded={open} data-testid="forecast-collapse" onClick={() => setOpen((v) => !v)}>{open ? "Hide details" : "Show details"}</button>
      </div>
      {open && (
        <div style={{ marginTop: 6 }}>
          {body}
          {strategies.map((s) => <StrategyRows key={s.strategy_id} row={s} labels={labels} />)}
        </div>
      )}
    </div>
  );
}
