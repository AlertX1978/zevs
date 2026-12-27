"use client";

import { useMemo } from "react";
import { DataTable, type Col } from "@/components/ui";
import { StrategyName } from "@/components/StrategyName";
import { NewSessionNote } from "@/components/NewSessionNote";
import { fmtDateTime } from "@/lib/format";
import { CURSOR_LOST_TEXT, ENDED_LATE_NOTE, EARLIER_OFF_TEXT, PENDING_TEXT, STALLED_TEXT, STARTED_APPROX_NOTE, dividerText, openAtEndText, sessionNotes, shownLine, totalsLine, totalsNotes, type EarlierFill, type EarlierSession, type EarlierView } from "@/lib/earlier";
import { useEarlier, useEarlierPref } from "@/lib/earlier-hooks";
import type { PaperSessionInfo } from "@/lib/ledger";
import { isFiltering, matches, type MonitorFilter, type PanelScope } from "@/lib/monitor-filter";
import { trimZeros } from "@/lib/paper-sessions";
import { filterRows, fmtMoney, type HistoryRow } from "@/lib/position-history";
import type { LabelMap } from "@/lib/strategy-labels";

const sideCls = (s?: string | null) => (s ? `side-${s.toLowerCase()}` : "");

/**
 * Patch D57: the switch "Show earlier paper sessions" (one choice per browser, shared by the Position history and Orders
 * blocks) and what it says when the dashboard cannot provide them yet.
 */
export function EarlierSwitch({ unavailable }: { unavailable: boolean }) {
  const [on, setOn] = useEarlierPref();
  return (
    <div className="row wrap" style={{ gap: 10, padding: "8px 14px", alignItems: "center" }} data-testid="earlier-switch-row">
      <label className="check" style={{ fontSize: 12 }}>
        <input type="checkbox" data-testid="earlier-switch" checked={on} onChange={(e) => setOn(e.target.checked)} />
        Show earlier paper sessions
      </label>
      {on && unavailable && (
        <span className="dim" style={{ fontSize: 12 }} data-testid="earlier-unavailable">
          {EARLIER_OFF_TEXT}
        </span>
      )}
    </div>
  );
}

/** The dividing line of one earlier session, with its notes and the positions it still held when it ended. */
function Divider({ s, kind, scope }: { s: EarlierSession<unknown>; kind: "positions" | "fills"; scope: PanelScope }) {
  const notes = sessionNotes(s, kind, scope);
  return (
    <div data-testid="earlier-divider" data-sid={s.sid}>
      <div
        role="heading"
        aria-level={4}
        style={{ padding: "6px 14px", fontSize: 12.5, fontWeight: 600, background: "var(--bg-2)", borderTop: "1px solid var(--line-3)", borderBottom: "1px solid var(--line)" }}
        title={`${s.sid} · started ${new Date(s.started_at * 1000).toISOString()} · ended ${new Date(s.ended_at * 1000).toISOString()} (UTC)`}
        data-testid="earlier-divider-text"
      >
        {dividerText(s)}
      </div>
      {s.startedApprox && (
        <div className="dim" style={{ padding: "4px 14px 0", fontSize: 12 }} data-testid="earlier-approx-note">
          {STARTED_APPROX_NOTE}
        </div>
      )}
      {s.endedLate && (
        <div className="dim" style={{ padding: "4px 14px 0", fontSize: 12 }} data-testid="earlier-approx-note">
          {ENDED_LATE_NOTE}
        </div>
      )}
      {notes.map((n) => (
        <div key={n} className="dim" style={{ padding: "4px 14px 0", fontSize: 12 }} data-testid="earlier-session-note">
          {n}
        </div>
      ))}
      {scope === "account" && s.openAtEnd.length > 0 && ( // the positions of ALL strategies that the restart closed: not shown in a strategy tab
        <div style={{ padding: "4px 14px 0", fontSize: 12 }} data-testid="earlier-open-at-end">
          {s.openAtEnd.map((o, i) => (
            <div key={o.position_id ?? i} className="dim">
              {openAtEndText(o)}
            </div>
          ))}
          {s.openAtEndTotal > s.openAtEnd.length && <div className="dim">and {s.openAtEndTotal - s.openAtEnd.length} more.</div>}
        </div>
      )}
    </div>
  );
}

function PositionsOfSession({ s, rows, columns, scope }: { s: EarlierSession<HistoryRow>; rows: HistoryRow[]; columns: (labels: LabelMap) => Col<HistoryRow>[]; scope: PanelScope }) {
  // the session's own names (never what the same strategy id means today)
  const cols = useMemo(() => columns(s.labels), [columns, s.labels]);
  return (
    <div data-testid="earlier-session" data-sid={s.sid} data-rows={rows.length}>
      <Divider s={s} kind="positions" scope={scope} />
      {rows.length === 0 ? (
        s.available ? <div className="empty" data-testid="earlier-no-rows">{s.rows.length === 0 ? "This session closed no position." : "No closed position of this session matches the filter."}</div> : null
      ) : (
        <DataTable rows={rows} cols={cols} rowKey={(r) => r.id} initialSort={{ key: "closed", dir: "desc" }} />
      )}
    </div>
  );
}

function MoreRow({ view, onMore, children }: { view: EarlierView<unknown>; onMore: () => void; children?: React.ReactNode }) {
  return (
    <div className="row wrap" style={{ gap: 12, padding: "8px 14px", alignItems: "center" }}>
      {children}
      {view.cursorLost && (
        <span className="dim" style={{ fontSize: 12 }} data-testid="earlier-cursor-lost">
          {CURSOR_LOST_TEXT}
        </span>
      )}
      <div className="sp" />
      {view.error && (
        <span className="neg" style={{ fontSize: 12 }} role="alert" data-testid="earlier-error">
          {view.error}
        </span>
      )}
      {view.next && (
        <button className="btn sm" data-testid="earlier-more" disabled={view.loadingMore} onClick={onMore}>
          {view.loadingMore ? "Loading…" : "Show more"}
        </button>
      )}
    </div>
  );
}

/** The session that just ended is not in the list yet: say so (and say when the dashboard did not manage to store it). */
function PendingNote({ view }: { view: EarlierView<unknown> }) {
  if (!view.pending) return null;
  return (
    <div className="dim" style={{ padding: "6px 14px", fontSize: 12 }} role="status" data-testid="earlier-pending">
      {view.stalled ? STALLED_TEXT : PENDING_TEXT}
    </div>
  );
}

/** What stands in place of the sessions while there are none to list (loading, an error, an empty journal). */
function Placeholder({ view, noun }: { view: EarlierView<unknown>; noun: string }) {
  if (view.sessions.length > 0) return null;
  if (view.status === "error") {
    return (
      <div className="empty" role="alert" data-testid="earlier-failed">
        The earlier paper sessions could not be loaded ({view.error}).
      </div>
    );
  }
  if (view.status === "ready" || view.status === "unavailable") {
    if (view.status === "unavailable") return null; // the switch row says so
    return (
      <div className="empty" data-testid="earlier-empty">
        {view.skipped > 0 ? `No earlier paper session could be read (${view.skipped} skipped).` : `No earlier paper session with ${noun} is stored yet.`}
      </div>
    );
  }
  return (
    <div className="empty" data-testid="earlier-loading">
      Loading the earlier paper sessions…
    </div>
  );
}

/**
 * Patch D57: below the live rows of Position history, the closed positions of the stored paper sessions, newest session first,
 * each under its own dividing line, with the same columns as the live rows. The Monitor's strategy / coin filter applies to
 * them (with that session's own names). The footer says what is shown and the totals of ALL earlier sessions.
 */
export function EarlierPositions({ view, onMore, filter, columns, scope = "account" }: { view: EarlierView<HistoryRow>; onMore: () => void; filter: MonitorFilter; columns: (labels: LabelMap) => Col<HistoryRow>[]; scope?: PanelScope }) {
  const filtering = isFiltering(filter);
  const perSession = useMemo(() => view.sessions.map((s) => ({ s, rows: filterRows(s.rows, filter, s.labels) })), [view.sessions, filter]);
  const shown = useMemo(() => perSession.flatMap((p) => p.rows), [perSession]);
  if (view.status === "unavailable") return null;
  const t = view.totals;
  return (
    <div data-testid="earlier-positions" data-sessions={view.sessions.length}>
      <PendingNote view={view} />
      <Placeholder view={view} noun="closed positions" />
      {perSession.map(({ s, rows }) => (
        <PositionsOfSession key={s.sid} s={s} rows={rows} columns={columns} scope={scope} />
      ))}
      {view.sessions.length > 0 && (
        <MoreRow view={view} onMore={onMore}>
          <div style={{ display: "grid", gap: 2 }}>
            <span className="mono" style={{ fontSize: 12 }} data-testid="earlier-shown">
              {shownLine(shown, view.sessions.length)}
              {filtering ? " (filtered)" : ""}
            </span>
            {scope === "account" && t && (
              <span className="mono" style={{ fontSize: 12 }} data-testid="earlier-total">
                {totalsLine(t)}
                {filtering ? " (not filtered)" : ""}
              </span>
            )}
            {scope === "account" && t && totalsNotes(t, view).map((n) => (
              <span key={n} className="dim" style={{ fontSize: 12 }} data-testid="earlier-total-note">
                {n}
              </span>
            ))}
            {view.next && (
              <span className="dim" style={{ fontSize: 12 }} data-testid="earlier-coverage">
                {view.sessions.length} of {view.stored} stored sessions are loaded{scope === "account" ? "; the totals count all earlier sessions." : "."}
              </span>
            )}
          </div>
        </MoreRow>
      )}
    </div>
  );
}

function FillsOfSession({ s, rows, scope }: { s: EarlierSession<EarlierFill>; rows: EarlierFill[]; scope: PanelScope }) {
  return (
    <div data-testid="earlier-session" data-sid={s.sid} data-rows={rows.length}>
      <Divider s={s} kind="fills" scope={scope} />
      {rows.length === 0 ? (
        s.available ? <div className="empty" data-testid="earlier-no-rows">{s.rows.length === 0 ? "This session has no fill." : "No fill of this session matches the filter."}</div> : null
      ) : (
        <div className="tbl-wrap">
          <table className="tbl" data-testid="earlier-fills-table">
            <thead>
              <tr>
                <th>Updated</th>
                <th>Instrument</th>
                <th>Strategy</th>
                <th>Side</th>
                <th className="num" title="The quantity of this fill (the journal does not store the order's own quantity or what was filled so far)">Fill qty</th>
                <th className="num" title="The price of this fill (the journal does not store the order's limit price)">Fill price</th>
                <th className="num">Fee</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((f) => (
                <tr key={f.id} data-testid="earlier-fill">
                  <td className="mono">{fmtDateTime(f.ts)}</td>
                  <td className="mono">{f.instrument_id ?? "—"}</td>
                  <td className="dim"><StrategyName id={f.strategy_id} labels={s.labels} /></td>
                  <td className={sideCls(f.side)}>{f.side ?? "—"}</td>
                  <td className="num">{trimZeros(f.qty)}</td>
                  <td className="num">{trimZeros(f.px)}</td>
                  <td className="num">{fmtMoney(f.fee)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/**
 * Patch D57: below the live orders, the fills of the stored paper sessions, newest session first, each under its own dividing
 * line. A paper session stores its fills and events, not its order objects, so the columns are the ones a fill has: time,
 * instrument, strategy, side, the fill's quantity and price and its fee. The order's type, limit price, quantity, what was
 * filled so far, status and reason are not stored and are not shown.
 */
export function EarlierFills({ view, onMore, filter, scope = "account" }: { view: EarlierView<EarlierFill>; onMore: () => void; filter: MonitorFilter; scope?: PanelScope }) {
  const filtering = isFiltering(filter);
  const perSession = useMemo(() => view.sessions.map((s) => ({ s, rows: s.rows.filter((f) => matches(filter, f, s.labels)) })), [view.sessions, filter]);
  const shown = perSession.reduce((n, p) => n + p.rows.length, 0);
  if (view.status === "unavailable") return null;
  const t = view.totals;
  return (
    <div data-testid="earlier-fills" data-sessions={view.sessions.length}>
      <PendingNote view={view} />
      <Placeholder view={view} noun="fills" />
      {perSession.map(({ s, rows }) => (
        <FillsOfSession key={s.sid} s={s} rows={rows} scope={scope} />
      ))}
      {view.sessions.length > 0 && (
        <MoreRow view={view} onMore={onMore}>
          <div style={{ display: "grid", gap: 2 }}>
            <span className="mono" style={{ fontSize: 12 }} data-testid="earlier-shown">
              Shown from {view.sessions.length} earlier session{view.sessions.length === 1 ? "" : "s"}: {shown} fill{shown === 1 ? "" : "s"}
              {filtering ? " (filtered)" : ""}
            </span>
            {scope === "account" && t && (
              <span className="mono" style={{ fontSize: 12 }} data-testid="earlier-total">
                All {t.sessions} earlier session{t.sessions === 1 ? "" : "s"} with figures: {t.fills} fills
                {filtering ? " (not filtered)" : ""}
              </span>
            )}
            {view.next && (
              <span className="dim" style={{ fontSize: 12 }} data-testid="earlier-coverage">
                {view.sessions.length} of {view.stored} stored sessions are loaded.
              </span>
            )}
          </div>
        </MoreRow>
      )}
    </div>
  );
}

/**
 * Patch D57: the Orders block's frame in paper mode: the switch and the new-session line above the live orders (`children`),
 * the earlier sessions' fills below. Outside paper mode it is just the live orders (nothing is requested).
 */
export function OrdersEarlier({ paper, session, filter, empty, children, scope = "account" }: { paper: boolean; session: PaperSessionInfo | null; filter: MonitorFilter; empty: boolean; children: React.ReactNode; scope?: PanelScope }) {
  const [pref] = useEarlierPref();
  const earlier = useEarlier("fills", paper && pref, session?.sid ?? null);
  if (!paper) return <>{children}</>;
  const unavailable = pref && earlier.view.status === "unavailable";
  const show = pref && !unavailable;
  return (
    <>
      <EarlierSwitch unavailable={unavailable} />
      <NewSessionNote session={session} empty={empty} below={show ? "The fills of earlier paper sessions are listed below." : undefined} />
      {children}
      {show && <EarlierFills view={earlier.view} onMore={earlier.more} filter={filter} scope={scope} />}
    </>
  );
}
