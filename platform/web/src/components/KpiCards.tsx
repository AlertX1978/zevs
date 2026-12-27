"use client";

import { fmtDateTime, pnlClass } from "@/lib/format";
import type { EquityView } from "@/lib/equity";
import { MAINNET_KPI_NOTE, fmtMoney, fmtSignedMoney, fmtSignedPct, kpiOf } from "@/lib/kpi";
import { InfoTip } from "@/components/ui";

const DEMO_NOTE = "Max is counted since the current paper session started. It starts over when the node restarts or the paper account is reset.";

/** One line of a card: a small word, the figure, and (when there is one) the same figure as a percent. */
function Line({ word, id, value, pct, cls }: { word: string; id: string; value: string; pct?: string; cls?: string }) {
  return (
    <div className="kpi-line">
      <span className="kpi-word">{word}</span>
      <span className={`kpi-fig mono ${cls ?? ""}`} data-testid={id}>
        {value}
        {pct !== undefined && <span className="kpi-pct" data-testid={`${id}-pct`}> ({pct})</span>}
      </span>
    </div>
  );
}

/**
 * Patch D75: three cards at the top of the Monitor for the WHOLE ACCOUNT of the node being viewed: Equity (now, max), P&L (now, max:
 * equity minus the starting equity, as an amount and as a percent of the starting equity) and Drawdown (now, max: the fall below the
 * peak). They are fixed, not blocks of the grid, and are the same on every tab. "Max" counts since the equity record of this node
 * started (see the caption). A figure that is not known yet shows "—".
 */
export function KpiCards({ equity, mainnet }: { equity: EquityView; mainnet: boolean }) {
  const k = kpiOf(equity.summary);
  const ccy = k.currency ? ` ${k.currency}` : "";
  const note = mainnet ? `${MAINNET_KPI_NOTE} Max is counted since the Monitor started recording the equity.` : DEMO_NOTE;
  const caption = k.since !== null ? `since ${fmtDateTime(k.since)}` : "no data yet";
  const ddMax = k.ddMaxAmount === null ? (k.ddMaxPct === null ? "—" : "") : `${fmtSignedMoney(k.ddMaxAmount)}${ccy}`;
  return (
    <div className="kpi-cards" data-testid="kpi-cards" role="group" aria-label="Account figures">
      <section className="kpi-card" data-testid="kpi-equity" aria-label="Equity">
        <div className="kpi-title">Equity <InfoTip text="The account balance plus the unrealized P&L of the open positions. The whole account, not one strategy." /></div>
        <Line word="now" id="kpi-equity-now" value={k.equityNow === null ? "—" : `${fmtMoney(k.equityNow)}${ccy}`} />
        <Line word="max" id="kpi-equity-max" value={k.equityMax === null ? "—" : `${fmtMoney(k.equityMax)}${ccy}`} />
        <div className="kpi-since dim" data-testid="kpi-since">{caption} <InfoTip text={note} /></div>
      </section>
      <section className="kpi-card" data-testid="kpi-pnl" aria-label="P&L">
        <div className="kpi-title">P&amp;L <InfoTip text="Equity minus the starting equity (the first equity the Monitor recorded). The percent is of the starting equity. Max is the peak equity minus the starting equity." /></div>
        <Line word="now" id="kpi-pnl-now" value={k.pnlNow === null ? "—" : `${fmtSignedMoney(k.pnlNow)}${ccy}`} pct={k.pnlNowPct === null ? undefined : fmtSignedPct(k.pnlNowPct)} cls={pnlClass(k.pnlNow)} />
        <Line word="max" id="kpi-pnl-max" value={k.pnlMax === null ? "—" : `${fmtSignedMoney(k.pnlMax)}${ccy}`} pct={k.pnlMaxPct === null ? undefined : fmtSignedPct(k.pnlMaxPct)} cls={pnlClass(k.pnlMax)} />
        <div className="kpi-since dim" data-testid="kpi-pnl-start">{k.startEquity === null ? "starting equity —" : `starting equity ${fmtMoney(k.startEquity)}${ccy}`}</div>
      </section>
      <section className="kpi-card" data-testid="kpi-drawdown" aria-label="Drawdown">
        <div className="kpi-title">Drawdown <InfoTip text="How far equity is below its peak. Now is the fall from the peak at this moment. Max is the deepest fall so far." /></div>
        <Line word="now" id="kpi-dd-now" value={k.ddNowAmount === null ? "—" : `${fmtSignedMoney(k.ddNowAmount)}${ccy}`} pct={k.ddNowPct === null ? undefined : fmtSignedPct(k.ddNowPct)} cls={pnlClass(k.ddNowAmount)} />
        <Line word="max" id="kpi-dd-max" value={ddMax} pct={k.ddMaxPct === null ? undefined : fmtSignedPct(k.ddMaxPct)} cls={pnlClass(k.ddMaxAmount ?? k.ddMaxPct)} />
        <div className="kpi-since dim">{caption}</div>
      </section>
    </div>
  );
}
