"use client";

import { useMemo } from "react";
import { Badge, DataTable, InfoTip, Panel, type Col } from "@/components/ui";
import { StrategyName } from "@/components/StrategyName";
import { NewSessionNote } from "@/components/NewSessionNote";
import { EarlierPositions, EarlierSwitch } from "@/components/EarlierSessions";
import { useEarlier, useEarlierPref } from "@/lib/earlier-hooks";
import type { PaperSessionInfo } from "@/lib/ledger";
import { isFiltering, type MonitorFilter, type PanelScope } from "@/lib/monitor-filter";
import { labelText, resolveLabel, type LabelMap } from "@/lib/strategy-labels";
import { SORT, coinOf, coverageNote, filterRows, fmtClosed, fmtDecimal, fmtHeld, fmtMoney, fmtReturn, footerText, resultTone, totals, type HistoryRow, type HistoryView } from "@/lib/position-history";

const sideCls = (s?: string | null) => (s ? `side-${s.toLowerCase()}` : "");
// the pointer to Previous paper sessions only where that panel exists (paper mode)
const EMPTY = "No closed positions in this session yet.";
const EMPTY_PAPER = `${EMPTY} Earlier paper sessions are under Previous paper sessions.`;
const EMPTY_BELOW = `${EMPTY} The closed positions of earlier paper sessions are listed below.`;
const WHAT = "The positions that went flat in the running session (a restart of the node starts a new one). Result is what the node reported for the position, net of commissions. Size is the largest the position reached. Fees and the exit reason are shown only when the dashboard could attribute them with certainty.";
const WHAT_PAPER = "The positions that went flat in the running session (a paper restart starts a new one). With the switch on, the closed positions of the earlier paper sessions are listed below, each session under its own line (they are also under Previous paper sessions). Result is what the node reported for the position, net of commissions. Size is the largest the position reached. Fees and the exit reason are shown only when the dashboard could attribute them with certainty.";

/** The columns of the table of closed positions (Patch D53: the Strategy ledger shows a run's positions with the same ones). */
export function historyColumns(labels: LabelMap): Col<HistoryRow>[] {
  const nameOf = (r: HistoryRow) => {
    const label = r.strategy_id ? resolveLabel(r.strategy_id, labels) : undefined;
    return r.strategy_id ? (label ? labelText(label) : r.strategy_id) : null;
  };
  return [
    { key: "closed", label: "Closed", sort: SORT.closed, className: () => "mono", render: (r) => fmtClosed(r.ts_closed) },
    { key: "coin", label: "Coin", sort: SORT.coin, className: () => "mono", render: (r) => <span title={r.instrument_id ?? undefined}>{coinOf(r.instrument_id)}</span> },
    { key: "strategy", label: "Strategy", sort: nameOf, className: () => "dim", render: (r) => <StrategyName id={r.strategy_id} labels={labels} /> },
    { key: "side", label: "Side", sort: SORT.side, className: (r) => sideCls(r.side), render: (r) => r.side ?? "—" },
    { key: "qty", label: "Qty", num: true, sort: SORT.qty, render: (r) => fmtDecimal(r.quantity) },
    { key: "entry", label: "Entry", num: true, sort: SORT.entry, render: (r) => fmtDecimal(r.avg_px_open) },
    { key: "exit", label: "Exit", num: true, sort: SORT.exit, render: (r) => fmtDecimal(r.avg_px_close) },
    { key: "duration", label: "Duration", num: true, sort: SORT.duration, render: (r) => fmtHeld(r.duration_s) },
    { key: "result", label: <span title="The realized PnL the node reports for the position: net of the commissions, partial closes included">Result</span>, num: true, sort: SORT.result, className: (r) => resultTone(r.realized_pnl), render: (r) => fmtMoney(r.realized_pnl, true) },
    { key: "fees", label: <span title="The commissions of the trade, already included in Result (not subtracted again); shown only when every fill of it was seen">Fees</span>, num: true, sort: SORT.fees, render: (r) => fmtMoney(r.fees) },
    { key: "ret", label: <span title="Realized result as a percentage of the entry notional (quantity x entry price)">Return %</span>, num: true, sort: SORT.ret, className: (r) => resultTone(r.realized_pnl), render: (r) => fmtReturn(r.return_pct) },
    { key: "reason", label: "Exit reason", sort: SORT.reason, className: () => "dim", render: (r) => r.exit_reason ?? "—" },
  ];
}

/**
 * Patch D43: the closed positions (round-trip trades) of the running session, newest first: when it closed, coin, the
 * strategy (real name and version), side, the largest size, entry and exit price, how long it was open, the realized result
 * the node reported (net of the commissions) in colour, the commissions when the dashboard could attribute them, the
 * return on the entry notional and why the strategy exited. The Monitor's strategy / coin filter applies; the rows
 * the page has not loaded are fetched with "Show more". A click on a header sorts.
 */
export function PositionHistory({ history, labels, filter, onMore, paper, session = null, scope = "account" }: { history: HistoryView; labels: LabelMap; filter: MonitorFilter; onMore: () => void; paper: boolean; session?: PaperSessionInfo | null; scope?: PanelScope }) {
  const filtering = isFiltering(filter);
  const rows = useMemo(() => filterRows(history.rows, filter, labels), [history.rows, filter, labels]);
  const sum = useMemo(() => totals(rows), [rows]);
  const cols = useMemo(() => historyColumns(labels), [labels]);
  const note = history.loaded ? coverageNote(history, rows.length, filtering, scope) : null;
  const more = history.rows.length < history.total;
  // Patch D57: the earlier paper sessions below the live rows (paper mode, the browser's switch is on, and the dashboard has them)
  const [pref] = useEarlierPref();
  const earlier = useEarlier("positions", paper && pref && !history.unavailable, session?.sid ?? null);
  const unavailableEarlier = paper && pref && earlier.view.status === "unavailable";
  const showEarlier = paper && pref && !history.unavailable && !unavailableEarlier;
  return (
    <div data-testid="position-history" data-rows={rows.length} data-total={history.total}>
      <Panel
        title={
          <>
            Position history{" "}
            <InfoTip text={paper ? WHAT_PAPER : WHAT} />
          </>
        }
        flush
        collapsible="history"
        summary={scope === "strategy" ? `${rows.length} closed` : `${history.total} closed`}
        actions={history.unavailable ? <Badge kind="warn">unavailable</Badge> : undefined}
      >
        {paper && history.loaded && !history.unavailable && <EarlierSwitch unavailable={unavailableEarlier} />}
        {paper && history.loaded && !history.unavailable && <NewSessionNote session={session} empty={history.total === 0 && history.rows.length === 0} below={showEarlier ? "The closed positions of earlier paper sessions are listed below." : undefined} />}
        {history.unavailable ? (
          <div className="empty" data-testid="position-history-unavailable">This dashboard does not provide the position history yet.</div>
        ) : !history.loaded ? (
          <div className="empty">Loading the closed positions…</div>
        ) : history.total === 0 && history.rows.length === 0 ? (
          <div className="empty" data-testid="position-history-empty">{showEarlier ? EMPTY_BELOW : paper ? EMPTY_PAPER : EMPTY}</div>
        ) : rows.length === 0 ? (
          <div className="empty" data-testid="position-history-empty">No closed position matches the filter.{more ? " Older closed positions are not loaded yet: Show more." : ""}</div>
        ) : (
          <DataTable rows={rows} cols={cols} rowKey={(r) => r.id} initialSort={{ key: "closed", dir: "desc" }} />
        )}
        {history.loaded && !history.unavailable && (history.rows.length > 0 || history.total > 0) && (
          <div className="row wrap" style={{ gap: 12, padding: "8px 14px", alignItems: "center" }}>
            <span className="mono" style={{ fontSize: 12 }} data-testid="position-history-footer">{showEarlier && earlier.view.sessions.length > 0 ? "This session: " : ""}{footerText(sum)}</span>
            {note && <span className="dim" style={{ fontSize: 12 }} data-testid="position-history-note">{note}</span>}
            <div className="sp" />
            {history.error && <span className="neg" style={{ fontSize: 12 }} role="alert">{history.error}</span>}
            {more && (
              <button className="btn sm" data-testid="position-history-more" disabled={history.loadingMore} onClick={onMore}>
                {history.loadingMore ? "Loading…" : "Show more"}
              </button>
            )}
          </div>
        )}
        {showEarlier && history.loaded && <EarlierPositions view={earlier.view} onMore={earlier.more} filter={filter} columns={historyColumns} scope={scope} />}
      </Panel>
    </div>
  );
}
