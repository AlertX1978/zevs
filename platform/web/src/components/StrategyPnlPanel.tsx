"use client";

import { Fragment, useState } from "react";
import { Badge, InfoTip, Panel } from "@/components/ui";
import { NewSessionNote } from "@/components/NewSessionNote";
import type { PaperSessionInfo } from "@/lib/ledger";
import { StrategyName } from "@/components/StrategyName";
import { fmtLocalTime, splitInstrument } from "@/lib/format";
import { allSessionsRow, openAtEndNote } from "@/lib/earlier";
import type { PanelScope } from "@/lib/monitor-filter";
import { useEarlierPref, useEarlierTotals } from "@/lib/earlier-hooks";
import type { LabelMap } from "@/lib/strategy-labels";
import { fmtWinRate, moneyText, moneyTone, sumTotals, type PnlGroup, type PnlRow, type PnlTotals, type PnlView } from "@/lib/strategy-pnl";

const STOPPING_TIP = "You removed this deployment from Deployment, but it still has an open position, so its row stays here until the position is closed. Then it moves to Strategy ledger.";

/** Marks a row (or a group) whose deployment was removed from Deployment but still holds an open position. */
function Stopping({ rows }: { rows: PnlRow[] }) {
  if (!rows.some((r) => r.run_state === "stopping")) return null;
  return (
    <span title={STOPPING_TIP} data-testid="pnl-stopping">
      {" "}<Badge kind="warn">stopping</Badge>
    </span>
  );
}

function Cells({ t }: { t: PnlTotals }) {
  const cells: [string, string, string][] = [
    ["realized", moneyText(t, "realized"), moneyTone(t, "realized")],
    ["unrealized", moneyText(t, "unrealized") + (t.unpriced_positions > 0 ? " *" : ""), moneyTone(t, "unrealized")],
    ["total", moneyText(t, "total"), moneyTone(t, "total")],
    ["fees", moneyText(t, "fees", 4), ""],
  ];
  return (
    <>
      {cells.map(([field, text, tone]) => (
        <td key={field} className={`num mono ${tone}`} data-testid={`pnl-${field}`}>{text}</td>
      ))}
      <td className="num" data-testid="pnl-trades" title={`${t.fills} fills · ${t.wins} won · ${t.losses} lost`}>{t.trades}</td>
      <td className="num" data-testid="pnl-winrate">{fmtWinRate(t.win_rate)}</td>
      <td className="num" data-testid="pnl-open">{t.open_positions}</td>
    </>
  );
}

export function InstanceRow({ r, labels }: { r: PnlRow; labels: LabelMap }) {
  const inst = r.instrument_id;
  return (
    <tr data-testid="pnl-instance" data-strategy-id={r.strategy_id} data-instrument={inst ?? ""}>
      <td className="dim" style={{ paddingLeft: 30 }}>
        {inst ? <span className="mono">{splitInstrument(inst)[0]} </span> : null}
        <StrategyName id={r.strategy_id} labels={labels} />
        {" "}<span className="mono" style={{ fontSize: 11 }}>{r.strategy_id}</span>
        <Stopping rows={[r]} />
      </td>
      <Cells t={r} />
    </tr>
  );
}

/**
 * The table of deployments (instances when expanded) and the combined row; shared by the Monitor and the details of a
 * finished paper session (`settledLabel`: there the unrealized column is what the restart settled).
 */
export function PnlGroupsTable({ groups, combined, labels, combinedLabel, settledLabel, sessionTotal = null, sessionLabel = "", allSessions = null, allSessionsLabel = "", allSessionsTitle = "" }: { groups: PnlGroup[]; combined: PnlTotals; labels: LabelMap; combinedLabel: string; settledLabel?: string; sessionTotal?: PnlTotals | null; sessionLabel?: string; allSessions?: PnlTotals | null; allSessionsLabel?: string; allSessionsTitle?: string }) {
  const [open, setOpen] = useState<Set<string>>(new Set());
  const toggle = (key: string) =>
    setOpen((cur) => {
      const next = new Set(cur);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  return (
    <div className="tbl-wrap">
      <table className="tbl" data-testid="pnl-table">
        <thead>
          <tr>
            <th>Deployment</th>
            <th className="num">Realized</th>
            <th className="num" title={settledLabel ?? "Open positions, from the mark price like the Positions table (* = a position without a price is not included)"}>{settledLabel ? "Open at end (settled)" : "Unrealized"}</th>
            <th className="num">Total</th>
            <th className="num" title="Commissions of the fills. Realized P&L is already net of them (as the node reports it).">Fees</th>
            <th className="num" title="Closed positions">Trades</th>
            <th className="num" title="Closed positions with a profit / closed positions">Win rate</th>
            <th className="num">{settledLabel ? "Open at end" : "Open"}</th>
          </tr>
        </thead>
        <tbody>
          {groups.map((g) => (
            <Fragment key={g.key}>
              <tr data-testid="pnl-row" data-key={g.key}>
                <td>
                  <button className="btn sm ghost" aria-expanded={open.has(g.key)} aria-label={`${open.has(g.key) ? "Hide" : "Show"} the instances of ${g.label}`} onClick={() => toggle(g.key)} data-testid="pnl-expand">{open.has(g.key) ? "▾" : "▸"}</button>{" "}
                  <span title={g.title} data-testid="pnl-name">{g.label}</span>
                  {g.rows.length > 1 ? <span className="dim"> · {g.rows.length} coins</span> : null}
                  <Stopping rows={g.rows} />
                </td>
                <Cells t={g} />
              </tr>
              {open.has(g.key) && g.rows.map((r) => <InstanceRow key={r.key} r={r} labels={labels} />)}
            </Fragment>
          ))}
          <tr data-testid="pnl-combined" style={{ fontWeight: 600 }}>
            <td>{combinedLabel}</td>
            <Cells t={combined} />
          </tr>
          {sessionTotal ? (
            <tr data-testid="pnl-session-total" style={{ fontWeight: 600 }}>
              <td>{sessionLabel}</td>
              <Cells t={sessionTotal} />
            </tr>
          ) : null}
          {allSessions ? (
            <tr data-testid="pnl-all-sessions" style={{ fontWeight: 600 }}>
              <td title={allSessionsTitle}>{allSessionsLabel}</td>
              <Cells t={allSessions} />
            </tr>
          ) : null}
        </tbody>
      </table>
    </div>
  );
}

/**
 * Per-strategy and combined P&L on the Monitor (Patch 4.4): realized (closed positions, partial closes included),
 * unrealized (open positions, the Positions table's own mark-price figure), total, fees, trade count and win rate per
 * deployment, with its instances (one per coin) when expanded, and a combined row. The rows follow the Monitor's filter.
 */
export function StrategyPnlPanel({ pnl, groups, combined, filtered, labels, session = null, scope = "account", nothingRuns = false }: { pnl: PnlView; groups: PnlGroup[]; combined: PnlTotals; filtered: boolean; labels: LabelMap; session?: PaperSessionInfo | null; scope?: PanelScope; nothingRuns?: boolean }) {
  const own = scope === "strategy"; // Patch D75: a strategy tab shows nothing of the whole session or of the other strategies
  const table = pnl.table;
  const paper = table?.paper ?? false;
  // Patch D57: one extra line, "All paper sessions": the earlier sessions plus the running one (the browser's switch decides)
  const [pref] = useEarlierPref();
  const earlierTotals = useEarlierTotals(paper && pref && !pnl.unavailable && !own, session?.sid ?? null);
  const hasEarlier = earlierTotals !== null && (earlierTotals.sessions > 0 || earlierTotals.trades > 0);
  const allSessions = table && earlierTotals && hasEarlier ? allSessionsRow(earlierTotals, table.session ?? sumTotals(table.strategies)) : null;
  const allSessionsLabel = earlierTotals && hasEarlier ? `All paper sessions (${earlierTotals.sessions} earlier and the running one${filtered ? ", not filtered" : ""})` : "";
  const allSessionsTitle = earlierTotals && hasEarlier ? `The earlier paper sessions (the same totals as Strategy ledger) plus the running session, ended runs included.${earlierTotals.openAtEnd ? ` ${openAtEndNote(earlierTotals.openAtEnd)}` : ""}` : "";
  let body;
  if (pnl.unavailable) {
    body = <div className="empty" data-testid="pnl-unavailable">The monitor service does not provide per-strategy P&amp;L yet (it needs to be updated).</div>;
  } else if (!table) {
    body = <div className="empty">{pnl.loaded ? "Per-strategy P&L could not be loaded." : "Loading…"}</div>;
  } else if (own && groups.length === 0) {
    body = <div className="empty" data-testid="pnl-empty">No activity of this strategy yet. Figures appear when it trades.</div>;
  } else if (table.strategies.length === 0 && table.endedRuns > 0) {
    body = <div className="empty" data-testid="pnl-empty">{nothingRuns ? "No strategy is running." : "There are no figures of a running strategy here."} The {table.endedRuns} run{table.endedRuns === 1 ? "" : "s"} of this session that ended {table.endedRuns === 1 ? "is" : "are"} in Strategy ledger; together they made {moneyText(table.session ?? combined, "total")}.</div>;
  } else if (table.strategies.length === 0) {
    body = <div className="empty" data-testid="pnl-empty">No strategy activity yet. Figures appear when a deployed strategy trades.</div>;
  } else if (groups.length === 0) {
    body = <div className="empty" data-testid="pnl-none-match">No strategy matches the filter.</div>;
  } else {
    // Patch D53: with ended runs the two totals are named apart: the running strategies, and the whole session
    const ended = !own && table.endedRuns > 0 && table.session !== null;
    body = (
      <PnlGroupsTable
        groups={groups}
        combined={combined}
        labels={labels}
        combinedLabel={own ? "This strategy" : ended ? (filtered ? "Running strategies (filtered)" : "Running strategies") : filtered ? "Combined (filtered)" : "Combined (all strategies)"}
        sessionTotal={ended ? table.session : null}
        sessionLabel={`Whole session, including ${table.endedRuns} ended run${table.endedRuns === 1 ? "" : "s"}${filtered ? " (not filtered)" : ""}`}
        allSessions={allSessions}
        allSessionsLabel={allSessionsLabel}
        allSessionsTitle={allSessionsTitle}
      />
    );
  }
  return (
    <div data-testid="pnl-panel">
      <Panel
        title={
          <>
            P&amp;L per strategy{" "}
            <InfoTip text="Realized P&L is the sum of the closed positions of the strategy (a position's realized P&L already contains its partial closes), as the node reports it, net of commissions. Unrealized P&L is the open positions at the mark price, the same figure as the Positions table. A trade is a closed position; the win rate is the share of them that made a profit. Instances (one per coin) roll up to their deployment." />
          </>
        }
        actions={paper ? <Badge kind="info">paper session</Badge> : table ? <Badge>since monitor start</Badge> : undefined}
        flush
        collapsible="pnl"
        summary={table && table.strategies.length > 0 ? `${groups.length} strateg${groups.length === 1 ? "y" : "ies"}` : undefined}
      >
        {paper && table && !pnl.unavailable ? <NewSessionNote session={session} empty={table.strategies.length === 0 && table.endedRuns === 0} below={hasEarlier && !own ? "The line All paper sessions adds the earlier sessions up." : undefined} /> : null}
        {body}
        {allSessions && !(groups.length > 0 && table && table.strategies.length > 0) ? (
          <div className="mono" style={{ padding: "6px 14px", fontSize: 12 }} title={allSessionsTitle} data-testid="pnl-all-sessions-line">
            {allSessionsLabel}: realized {moneyText(allSessions, "realized")} · fees {moneyText(allSessions, "fees", 4)} · {allSessions.trades} trades · win rate {fmtWinRate(allSessions.win_rate)}
          </div>
        ) : null}
        {table && (table.strategies.length > 0 || table.endedRuns > 0) ? (
          <div className="dim" style={{ padding: "6px 14px 10px", fontSize: 12 }} data-testid="pnl-note">
            {paper
              ? own
                ? `Current paper session${table.since ? ` (since ${fmtLocalTime(table.since)})` : ""}: the figures of this strategy restart with the node.`
                : `Current paper session${table.since ? ` (since ${fmtLocalTime(table.since)})` : ""}: the figures restart with the node and are saved per strategy with the session in Previous paper sessions. A strategy you remove from Deployment leaves this table (once it has no open position) and is listed in Strategy ledger; the whole-session total still counts it.`
              : `Live only, since the monitor service started${table.since ? ` (${fmtLocalTime(table.since)})` : ""}; trades before that and anything the exchange did meanwhile are not included. Not stored.`}
            {table.truncated ? " Some strategies are grouped as (other) (too many to list)." : ""}
          </div>
        ) : null}
      </Panel>
    </div>
  );
}
