"use client";

import { useEffect, useMemo, useState } from "react";
import { CurveChart } from "@/components/CurveChart";
import { PnlChart } from "@/components/PnlChart";
import type { NamedCurve } from "@/lib/strategy-pnl";
import { Badge, InfoTip, Panel } from "@/components/ui";
import { drawdownLine, equityLine, fmtEquity, fmtPct, isStaleSeries, newSessionNote, seriesStart, withLiveTail, type EquityPoint, type EquitySummary, type EquityView } from "@/lib/equity";

/** The four figures above the charts. */
export function EquityFigures({ currency, equity, peak, drawdown, maxDrawdown }: { currency: string | null; equity: number | null; peak: number | null; drawdown: number | null; maxDrawdown: number | null }) {
  const cells: [string, string, string, boolean][] = [
    ["Equity", fmtEquity(equity, currency), "equity", false],
    ["Peak", fmtEquity(peak, currency), "peak", false],
    ["Drawdown", fmtPct(drawdown), "drawdown", drawdown !== null && drawdown < 0],
    ["Max drawdown", fmtPct(maxDrawdown), "max-drawdown", maxDrawdown !== null && maxDrawdown < 0],
  ];
  return (
    <div className="grid c4" style={{ gap: 8, margin: "0 0 10px" }}>
      {cells.map(([k, v, id, neg]) => (
        <div key={k}>
          <div className="dim" style={{ fontSize: 10, letterSpacing: "0.1em", textTransform: "uppercase", fontWeight: 600 }}>{k}</div>
          <div className={`mono ${neg ? "neg" : ""}`} style={{ fontSize: 14 }} data-testid={`equity-${id}`}>{v}</div>
        </div>
      ))}
    </div>
  );
}

/** The current time in epoch seconds, refreshed every `everyMs` (Patch D21: the live tail of a flat series). */
function useNowS(everyMs: number): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now() / 1000), everyMs);
    return () => clearInterval(id);
  }, [everyMs]);
  return now;
}

const clock = (s: number) => new Date(s * 1000).toLocaleTimeString();

/**
 * The two charts (equity and drawdown) of one series. `live` draws the last value on to the current time (Patch D21),
 * so a flat session shows a growing flat line; a finished session's curve ends at its last sample.
 */
export function EquityCharts({ points, currency, testPrefix, live = false, feedLive = true, clockOffsetS = 0 }: { points: EquityPoint[]; currency: string | null; testPrefix: string; live?: boolean; feedLive?: boolean; clockOffsetS?: number }) {
  const browserNowS = useNowS(live ? 2000 : 3_600_000);
  const nowS = browserNowS + clockOffsetS; // the dashboard's clock, so a skewed browser clock does not move the line
  const shown = useMemo(() => (live ? withLiveTail(points, nowS, { live: feedLive }) : points), [live, feedLive, points, nowS]);
  const equity = useMemo(() => equityLine(shown), [shown]);
  const drawdown = useMemo(() => drawdownLine(shown), [shown]);
  return (
    <div className="grid c2" style={{ gap: 12 }}>
      <div>
        <div className="dim" style={{ fontSize: 11.5, marginBottom: 4 }}>Equity{currency ? ` (${currency})` : ""}</div>
        <CurveChart points={equity} kind="equity" label="Equity curve" testId={`${testPrefix}-equity-chart`} />
      </div>
      <div>
        <div className="dim" style={{ fontSize: 11.5, marginBottom: 4 }}>Drawdown (% below the running peak)</div>
        <CurveChart points={drawdown} kind="drawdown" label="Drawdown curve" testId={`${testPrefix}-drawdown-chart`} />
      </div>
    </div>
  );
}

/**
 * Running equity and drawdown of the account (Patch D20), on the Monitor. Equity = balance + the unrealized PnL of the
 * open positions (the same mark-price figure as the Positions table). It is the ACCOUNT total; Patch 4.4 adds, under it, the
 * P&L curves of the strategies the Monitor's filter selects (realized + unrealized since the session started, from 0).
 * `strategyCurves` is null when the dashboard cannot provide them (an older dashboard): the section is left out.
 */
export function EquityPanel({ equity, paper, hasAccount, feedLive = true, strategyCurves = null, curvesCurrency = null, curvesHint = null }: { equity: EquityView; paper: boolean; hasAccount: boolean; feedLive?: boolean; strategyCurves?: NamedCurve[] | null; curvesCurrency?: string | null; curvesHint?: string | null }) {
  const s: EquitySummary | null = equity.summary;
  const points = equity.points;
  const startS = seriesStart(s, points);
  const since = startS === null ? "" : clock(startS);
  const noteText = newSessionNote(s, points, paper, since);
  const clockOffsetS = equity.clockOffsetS ?? 0;
  const nowDashS = useNowS(2000) + clockOffsetS;
  const lastS = points.length ? points[points.length - 1][0] : null;
  const noNewData = lastS !== null && (isStaleSeries(points, nowDashS) || (!feedLive && nowDashS - lastS >= 1));
  let body;
  if (equity.unavailable) {
    body = <div className="empty">The monitor service does not provide the equity series yet (it needs to be updated).</div>;
  } else if (!hasAccount && points.length === 0) {
    body = <div className="empty" data-testid="equity-empty">No account data yet (data-only mode shows no equity). The curves start when the node reports its account.</div>;
  } else {
    body = (
      <div style={{ padding: "12px 14px" }}>
        <EquityFigures currency={s?.currency ?? null} equity={s?.equity ?? null} peak={s?.peak ?? null} drawdown={s?.drawdown_pct ?? null} maxDrawdown={s ? s.max_drawdown_pct : null} />
        {noteText ? (
          <div className="dim" style={{ fontSize: 12, margin: "0 0 8px" }} data-testid="equity-new-session" data-reason={noteText.kind}>
            {noteText.text}
          </div>
        ) : null}
        <EquityCharts points={points} currency={s?.currency ?? null} testPrefix="live" live feedLive={feedLive} clockOffsetS={clockOffsetS} />
        {strategyCurves !== null ? (
          <div style={{ marginTop: 14 }} data-testid="equity-strategy-curves" data-count={strategyCurves.length}>
            <div className="dim" style={{ fontSize: 11.5, marginBottom: 4 }}>Strategy P&amp;L{curvesCurrency ? ` (${curvesCurrency})` : ""}: realized + unrealized, per deployment, from 0 at the start of the {paper ? "session" : "series"}</div>
            {strategyCurves.length > 0 ? <PnlChart curves={strategyCurves} currency={curvesCurrency} testId="strategy-pnl-chart" /> : <div className="dim" style={{ fontSize: 12 }} data-testid="equity-strategy-curves-empty">{curvesHint ?? "No strategy curve yet. A strategy gets one with its first position or fill."}</div>}
          </div>
        ) : null}
        {noNewData && lastS !== null ? (
          <div className="dim" style={{ fontSize: 12, marginTop: 6 }} data-testid="equity-no-new-data">No new data since {clock(lastS)}.</div>
        ) : null}
        <div className="dim" style={{ fontSize: 12, marginTop: 8 }} data-testid="equity-note">
          {paper
            ? "Paper session: this series restarts with the node (open positions are closed by the restart) and is saved with the session in Previous paper sessions."
            : "Live series since the monitor service started; it is not stored."}{" "}
          {s && s.thinned ? "Older points were thinned to keep the series small. " : ""}
          {s && s.unpriced_positions > 0 ? `${s.unpriced_positions} open position(s) without a price are not included. ` : ""}
          The account curve is not filtered by strategy.
        </div>
      </div>
    );
  }
  return (
    <div data-testid="equity-panel">
      <Panel
        title={
          <>
            Equity and drawdown{" "}
            <InfoTip text="Equity is the account balance plus the unrealized PnL of the open positions (from mark prices, the same figure as the Positions table), in the account currency. Drawdown is equity / running peak - 1. This is the account total, not a single strategy." />
          </>
        }
        actions={paper ? <Badge kind="info">paper</Badge> : <Badge>since monitor start</Badge>}
        flush
        collapsible="equity"
        summary={s && s.equity !== null ? `equity ${fmtEquity(s.equity, s.currency ?? null)}` : undefined}
      >
        {body}
      </Panel>
    </div>
  );
}
