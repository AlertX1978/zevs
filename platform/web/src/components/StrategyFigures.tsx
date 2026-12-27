"use client";

import type { ReactNode } from "react";
import { fmtPct, pnlClass } from "@/lib/format";
import { fmtSignedMoney, fmtSignedPct, type StrategyFigures as Figures } from "@/lib/kpi";
import { Badge } from "@/components/ui";

const DD_NOTE = "The fall from the best P&L this strategy has shown. The percent is of the account starting equity, not of the strategy's own peak.";

function Fig({ word, id, children, title, cls }: { word: string; id: string; children: ReactNode; title?: string; cls?: string }) {
  return (
    <div className="sf-item" title={title}>
      <span className="kpi-word">{word}</span>
      <span className={`mono ${cls ?? ""}`} data-testid={id}>{children}</span>
    </div>
  );
}

/**
 * Patch D75: the figures line at the top of a strategy tab (fixed, not a block of the grid): P&L now and max, Drawdown now and max,
 * trades, win rate, the coin(s) and the state of this deployment. Worked out from the P&L table of the Monitor service.
 */
export function StrategyFiguresLine({ figures: f }: { figures: Figures }) {
  const ccy = f.currency ? ` ${f.currency}` : "";
  const money = (v: number | null, pct: number | null) => (v === null ? "—" : `${fmtSignedMoney(v)}${ccy}${pct === null ? "" : ` (${fmtSignedPct(pct)})`}`);
  return (
    <div className="strategy-figures" data-testid="strategy-figures" role="group" aria-label="Figures of this strategy">
      <Fig word="P&L now" id="sf-pnl-now" cls={pnlClass(f.pnlNow)}>{f.pnlNow === null ? "—" : `${fmtSignedMoney(f.pnlNow)}${ccy}`}</Fig>
      <Fig word="P&L max" id="sf-pnl-max" cls={pnlClass(f.pnlMax)} title="The best P&L this strategy has shown since the session (or the Monitor record) started.">{f.pnlMax === null ? "—" : `${fmtSignedMoney(f.pnlMax)}${ccy}`}</Fig>
      <Fig word="Drawdown now" id="sf-dd-now" cls={pnlClass(f.ddNowAmount)} title={DD_NOTE}>{money(f.ddNowAmount, f.ddNowPct)}</Fig>
      <Fig word="Drawdown max" id="sf-dd-max" cls={pnlClass(f.ddMaxAmount)} title={DD_NOTE}>{money(f.ddMaxAmount, f.ddMaxPct)}</Fig>
      <Fig word="Trades" id="sf-trades">{f.trades === null ? "—" : String(f.trades)}</Fig>
      <Fig word="Win rate" id="sf-winrate">{f.winRate === null ? "—" : fmtPct(f.winRate * 100, 1)}</Fig>
      <Fig word="Coins" id="sf-coins">{f.coins || "—"}</Fig>
      <div className="sf-item">
        <span className="kpi-word">State</span>
        <span data-testid="sf-state"><Badge kind={f.state.kind === "info" ? undefined : f.state.kind}>{f.state.label}</Badge></span>
      </div>
    </div>
  );
}
