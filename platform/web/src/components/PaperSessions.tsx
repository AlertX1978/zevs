"use client";

import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { fmtDateTime } from "@/lib/format";
import { EquityCharts, EquityFigures } from "@/components/EquityPanel";
import { PnlChart } from "@/components/PnlChart";
import { PnlGroupsTable } from "@/components/StrategyPnlPanel";
import { groupCurves, groupRows } from "@/lib/strategy-pnl";
import { StrategyName, StrategyNames } from "@/components/StrategyName";
import { usePlatformStatus } from "@/components/Providers";
import { fmtPct } from "@/lib/equity";
import { sessionLabels, type LabelMap } from "@/lib/strategy-labels";
import {
  balanceText,
  closeSourceLabel,
  fetchSessionDetail,
  fetchSessions,
  moneyMapText,
  pnlTone,
  reasonLabel,
  trimZeros,
  type PaperSession,
  type PaperSessionDetail,
  type SessionRecord,
} from "@/lib/paper-sessions";
import { Badge, InfoTip, Panel, Spinner } from "@/components/ui";
import { moneyText } from "@/lib/strategy-pnl";
import { OPEN_SESSION_EVENT, endedText, fetchLedger, runName, type LedgerRun, type OpenSessionRequest } from "@/lib/ledger";
import { useMonitorNode } from "@/lib/monitor-node";

const SHOWN_ROWS = 200;
const sideCls = (s?: string | null) => (s ? `side-${s.toLowerCase()}` : "");
const money = (m?: { amount: string; currency: string } | null) => (m ? `${trimZeros(m.amount)} ${m.currency}` : "—");

type DetailState = { status: "loading" } | { status: "error"; message: string } | { status: "ready"; detail: PaperSessionDetail };
type Tab = "fills" | "trades" | "events";

export function Rows({ head, children, empty }: { head: { l: string; num?: boolean }[]; children: ReactNode[]; empty: string }) {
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

export function FillRows({ rows, labels }: { rows: SessionRecord[]; labels: LabelMap }) {
  const shown = rows.slice(-SHOWN_ROWS).reverse();
  return (
    <>
      <Rows head={[{ l: "Time" }, { l: "Instrument" }, { l: "Side" }, { l: "Qty", num: true }, { l: "Price", num: true }, { l: "Fee", num: true }, { l: "Strategy" }]} empty="No fills in this session.">
        {shown.map((r, i) => (
          <tr key={`${r.eid ?? r.ts}-${i}`}>
            <td className="mono">{fmtDateTime(r.ts)}</td>
            <td className="mono">{r.instrument_id ?? "—"}</td>
            <td className={sideCls(r.side)}>{r.side ?? "—"}</td>
            <td className="num">{trimZeros(r.qty)}</td>
            <td className="num">{trimZeros(r.px)}</td>
            <td className="num">{money(r.fee)}</td>
            <td className="dim"><StrategyName id={r.strategy_id} labels={labels} /></td>
          </tr>
        ))}
      </Rows>
      {rows.length > SHOWN_ROWS && <div className="dim" style={{ padding: "6px 14px", fontSize: 12 }}>Showing the newest {SHOWN_ROWS} of {rows.length} fills.</div>}
    </>
  );
}

function TradeRows({ rows, labels }: { rows: SessionRecord[]; labels: LabelMap }) {
  const shown = rows.slice(-SHOWN_ROWS).reverse();
  return (
    <>
      <Rows head={[{ l: "Closed" }, { l: "Instrument" }, { l: "Side" }, { l: "Qty", num: true }, { l: "Entry", num: true }, { l: "Exit", num: true }, { l: "Realized PnL", num: true }, { l: "Strategy" }]} empty="No position was closed by the strategy in this session.">
        {shown.map((r, i) => {
          const n = r.realized_pnl ? Number(r.realized_pnl.amount) : 0;
          return (
            <tr key={`${r.eid ?? r.ts}-${i}`}>
              <td className="mono">{fmtDateTime(r.ts)}</td>
              <td className="mono">{r.instrument_id ?? "—"}</td>
              <td className={sideCls(r.side)}>{r.side ?? "—"}</td>
              <td className="num">{trimZeros(r.qty)}</td>
              <td className="num">{trimZeros(r.avg_px_open)}</td>
              <td className="num">{trimZeros(r.avg_px_close ?? r.px)}</td>
              <td className={`num ${n > 0 ? "pos" : n < 0 ? "neg" : ""}`}>{money(r.realized_pnl)}</td>
              <td className="dim"><StrategyName id={r.strategy_id} labels={labels} /></td>
            </tr>
          );
        })}
      </Rows>
      {rows.length > SHOWN_ROWS && <div className="dim" style={{ padding: "6px 14px", fontSize: 12 }}>Showing the newest {SHOWN_ROWS} of {rows.length} trades.</div>}
    </>
  );
}

export function EventRows({ rows, total, labels }: { rows: SessionRecord[]; total: number; labels: LabelMap }) {
  const shown = rows.slice(-SHOWN_ROWS).reverse();
  return (
    <>
      <Rows head={[{ l: "Time" }, { l: "Kind" }, { l: "Event" }, { l: "Instrument" }, { l: "Strategy" }, { l: "Side" }, { l: "Qty", num: true }, { l: "Price", num: true }, { l: "Status" }, { l: "Detail" }]} empty="No order, fill or position events were recorded.">
        {shown.map((r, i) => (
          <tr key={`${r.eid ?? r.ts}-${i}`}>
            <td className="mono">{fmtDateTime(r.ts)}</td>
            <td>{r.k}</td>
            <td>{r.event ?? (r.k === "fill" ? "Filled" : "")}</td>
            <td className="mono">{r.instrument_id ?? "—"}</td>
            <td className="dim"><StrategyName id={r.strategy_id} labels={labels} /></td>
            <td className={sideCls(r.side)}>{r.side ?? "—"}</td>
            <td className="num">{trimZeros(r.qty)}</td>
            <td className="num">{trimZeros(r.px)}</td>
            <td>{r.status ?? ""}</td>
            <td className="dim">{r.detail ?? (r.realized_pnl ? `realized ${money(r.realized_pnl)}` : "")}</td>
          </tr>
        ))}
      </Rows>
      {total > shown.length && <div className="dim" style={{ padding: "6px 14px", fontSize: 12 }}>Showing the newest {shown.length} of {total} recorded events.</div>}
    </>
  );
}

/**
 * Patch 4.4: what each strategy did in a finished paper session (realized P&L of its closed trades and of the partial
 * closes of the positions still open at the end, what the restart settled for those, fees, trades, win rate) and its stored
 * P&L curve. Sessions recorded before 4.4 have neither.
 */
function SessionPnlBlock({ session, detail, labels }: { session: PaperSession; detail: PaperSessionDetail; labels: LabelMap }) {
  const pnl = session.strategy_pnl;
  if (!pnl) {
    return <div className="dim" style={{ fontSize: 12, padding: "0 14px 8px" }} data-testid="paper-session-no-pnl">No per-strategy breakdown was recorded for this session (it ran before per-strategy P&amp;L existed).</div>;
  }
  const groups = groupRows(pnl.strategies, labels);
  const series = detail.strategy_pnl_series;
  const curves = series ? groupCurves(groups, series.series) : [];
  return (
    <div style={{ padding: "0 0 8px" }} data-testid="paper-session-pnl">
      <div style={{ padding: "6px 14px", fontWeight: 600 }}>P&amp;L per strategy</div>
      <PnlGroupsTable groups={groups} combined={pnl.combined} labels={labels} combinedLabel="Combined" settledLabel="Positions still open at the end were closed by the restart; this is what that closed (see the list below)." />
      {curves.length > 0 ? (
        <div style={{ padding: "8px 14px 0" }} data-testid="paper-session-pnl-curves" data-count={curves.length}>
          <div className="dim" style={{ fontSize: 11.5, marginBottom: 4 }}>Strategy P&amp;L{series?.currency ? ` (${series.currency})` : ""}: realized + unrealized, per deployment, from 0 at the start of the session</div>
          <PnlChart curves={curves} currency={series?.currency ?? null} testId="session-strategy-pnl-chart" />
        </div>
      ) : (
        <div className="dim" style={{ fontSize: 12, padding: "6px 14px 0" }} data-testid="paper-session-no-pnl-curves">No strategy P&amp;L curve was recorded for this session.</div>
      )}
    </div>
  );
}

/**
 * Patch D53: the strategy runs of a finished session, from the Strategy ledger (a run is one deployment's time on the node
 * inside the session; the detail of a run is in Strategy ledger).
 */
function SessionRuns({ sid }: { sid: string }) {
  const node = useMonitorNode();
  const [state, setState] = useState<{ runs: LedgerRun[]; total: number } | "unavailable" | "error" | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    fetchLedger({ limit: 200, session: sid, idle: true }, ctl.signal, node)
      .then((p) => setState(p === "unavailable" ? "unavailable" : { runs: p.runs, total: p.total }))
      .catch(() => {
        if (!ctl.signal.aborted) setState("error");
      });
    return () => ctl.abort();
  }, [sid, node]);
  if (state === null) return null;
  if (state === "unavailable") return <div className="dim" style={{ fontSize: 12, padding: "0 14px 8px" }}>This dashboard does not list the strategy runs of a session yet.</div>;
  if (state === "error") return <div className="dim" style={{ fontSize: 12, padding: "0 14px 8px" }} role="alert" data-testid="paper-session-runs-error">The strategy runs of this session could not be loaded. Close the session and open it again to retry.</div>;
  const { runs, total } = state;
  if (runs.length === 0) return <div className="dim" style={{ fontSize: 12, padding: "0 14px 8px" }} data-testid="paper-session-no-runs">No strategy runs are listed for this session.</div>;
  return (
    <div style={{ padding: "0 0 8px" }} data-testid="paper-session-runs">
      <div style={{ padding: "6px 14px", fontWeight: 600 }}>Strategy runs <span className="dim" style={{ fontWeight: 400, fontSize: 12 }}>(details in Strategy ledger)</span></div>
      <Rows head={[{ l: "Strategy" }, { l: "Coin" }, { l: "Started" }, { l: "Ended" }, { l: "How it ended" }, { l: "Trades", num: true }, { l: "Realized PnL", num: true }]} empty="">
        {runs.map((r) => (
          <tr key={r.id} data-testid="paper-session-run">
            <td>{runName(r)}{r.idle ? <> <Badge>no fills</Badge></> : null}</td>
            <td className="mono">{r.instrument_id ?? "—"}</td>
            <td className="mono">{fmtDateTime(r.started_at)}{r.approx ? " ~" : ""}</td>
            <td className="mono">{fmtDateTime(r.ended_at)}{r.approx ? " ~" : ""}</td>
            <td>{endedText(r)}</td>
            <td className="num">{r.trades}</td>
            <td className="num">{moneyText(r, "realized")}</td>
          </tr>
        ))}
      </Rows>
      {total > runs.length && <div className="dim" style={{ fontSize: 12, padding: "4px 14px" }} data-testid="paper-session-runs-more">Showing the newest {runs.length} of {total} runs of this session. The others are in Strategy ledger.</div>}
    </div>
  );
}

function SessionDetailView({ session, state, labels }: { session: PaperSession; state: DetailState | undefined; labels: LabelMap }) {
  const [tab, setTab] = useState<Tab>("fills");
  if (!state || state.status === "loading") return <div style={{ padding: 14 }}><Spinner label="Loading the session…" /></div>;
  if (state.status === "error") return <div className="empty" role="alert">Could not load this session ({state.message}).</div>;
  const { detail } = state;
  return (
    <div data-testid="paper-session-detail">
      <div className="row wrap dim" style={{ gap: 18, padding: "10px 14px", fontSize: 12.5 }}>
        <span>Started {fmtDateTime(session.started_at)}</span>
        <span>Ended {fmtDateTime(session.ended_at)}{session.end_detected_late ? " (approximate: it ended while the dashboard was not running)" : ""}</span>
        <span>Balance {balanceText(session.start_balance)} → {balanceText(session.end_balance)}</span>
        {session.end_equity && <span>Equity at the end {trimZeros(session.end_equity.total)} {session.end_equity.currency ?? ""}</span>}
        <span>Fees {moneyMapText(session.fees, false)} (already included in the PnL)</span>
      </div>
      <div style={{ padding: "0 14px 8px" }} data-testid="paper-session-equity">
        {detail.equity ? (
          <>
            <EquityFigures currency={detail.equity.currency} equity={detail.equity.points[detail.equity.points.length - 1][1]} peak={detail.equity.peak} drawdown={detail.equity.points[detail.equity.points.length - 1][2]} maxDrawdown={detail.equity.max_drawdown_pct} />
            {detail.equity.points.length >= 2 ? <EquityCharts points={detail.equity.points} currency={detail.equity.currency} testPrefix="session" /> : <div className="dim" style={{ fontSize: 12 }}>Too few equity samples were recorded to draw a curve.</div>}
            <div className="dim" style={{ fontSize: 12, marginTop: 6 }}>Account equity (balance + unrealized PnL), sampled every few seconds while it changed; it ends at the last sample before the restart.</div>
          </>
        ) : (
          <div className="dim" style={{ fontSize: 12 }} data-testid="paper-session-no-equity">No equity curve was recorded for this session (it ran before the equity recording existed, or it had no account data).</div>
        )}
      </div>
      <SessionRuns sid={session.sid} />
      <SessionPnlBlock session={session} detail={detail} labels={labels} />
      {session.truncated && <div className="dim" style={{ padding: "0 14px 8px", fontSize: 12 }} data-testid="paper-session-truncated">This session was long: only the first {session.records ?? "recorded"} events are listed. The trade count and PnL above are complete.</div>}
      {session.closed_by_restart.length > 0 && (
        <div data-testid="paper-session-open-at-end">
          <div style={{ padding: "6px 14px", fontWeight: 600 }}>Still open at the end: closed by the restart at the last mark price</div>
          <Rows head={[{ l: "Instrument" }, { l: "Strategy" }, { l: "Side" }, { l: "Qty", num: true }, { l: "Entry", num: true }, { l: "Closing price", num: true }, { l: "PnL", num: true }, { l: "Source" }]} empty="">
            {session.closed_by_restart.map((c) => {
              const n = c.pnl ? Number(c.pnl.amount) : 0;
              return (
                <tr key={c.position_id}>
                  <td className="mono">{c.instrument_id ?? "—"}</td>
                  <td className="dim"><StrategyName id={c.strategy_id} labels={labels} /></td>
                  <td className={sideCls(c.side)}>{c.side ?? "—"}</td>
                  <td className="num">{trimZeros(c.quantity)}</td>
                  <td className="num">{trimZeros(c.avg_px_open)}</td>
                  <td className="num">{trimZeros(c.close_px)}</td>
                  <td className={`num ${n > 0 ? "pos" : n < 0 ? "neg" : ""}`}>{money(c.pnl)}</td>
                  <td className="dim">{closeSourceLabel(c.source)}</td>
                </tr>
              );
            })}
          </Rows>
        </div>
      )}
      <div className="row" style={{ padding: "10px 14px 6px" }}>
        <div className="seg sm" role="group" aria-label="Session detail">
          <button className={tab === "fills" ? "on" : ""} aria-pressed={tab === "fills"} onClick={() => setTab("fills")}>Fills ({detail.fills.length})</button>
          <button className={tab === "trades" ? "on" : ""} aria-pressed={tab === "trades"} onClick={() => setTab("trades")}>Closed trades ({detail.trades.length})</button>
          <button className={tab === "events" ? "on" : ""} aria-pressed={tab === "events"} onClick={() => setTab("events")}>Events ({detail.events_total})</button>
        </div>
      </div>
      {tab === "fills" && <FillRows rows={detail.fills} labels={labels} />}
      {tab === "trades" && <TradeRows rows={detail.trades} labels={labels} />}
      {tab === "events" && <EventRows rows={detail.events} total={detail.events_total} labels={labels} />}
    </div>
  );
}

/**
 * Previous paper sessions (Patch D18), shown on the Monitor in paper mode only. A paper node run starts from a fresh
 * simulation, so the live panels above only ever show the current run; the read-only dashboard keeps a journal of the
 * earlier ones and this lists them (newest first) and shows the fills, closed trades and events of one on demand.
 * `refreshKey` changes whenever the live Monitor starts over (a node restart), which reloads the list.
 */
export function PaperSessions({ refreshKey }: { refreshKey: number }) {
  const { deployments } = usePlatformStatus();
  const node = useMonitorNode();
  // read at call time, so `load` stays a stable function for the listener below
  const nodeRef = useRef(node);
  useEffect(() => {
    nodeRef.current = node;
  });
  const [sessions, setSessions] = useState<PaperSession[] | "unavailable" | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [open, setOpen] = useState<string | null>(null);
  const [details, setDetails] = useState<Record<string, DetailState>>({});

  useEffect(() => {
    const ctl = new AbortController();
    fetchSessions(ctl.signal, node)
      .then((list) => {
        setSessions(list);
        setProblem(null);
      })
      .catch((err: unknown) => {
        if (ctl.signal.aborted) return;
        setProblem(err instanceof Error ? err.message : "request failed");
      });
    return () => ctl.abort();
  }, [refreshKey, reload, node]);

  // A node restart makes the dashboard store the ended session a moment after the Monitor starts over: ask once more
  // shortly after the monitor restarted (this also covers a store retry) so the session appears without a click.
  const mounted = useRef(false);
  useEffect(() => {
    if (!mounted.current) {
      mounted.current = true;
      return;
    }
    const timer = setTimeout(() => setReload((n) => n + 1), 3000);
    return () => clearTimeout(timer);
  }, [refreshKey]);

  const load = (sid: string) => {
    setOpen(sid);
    setDetails((d) => ({ ...d, [sid]: { status: "loading" } }));
    fetchSessionDetail(sid, undefined, nodeRef.current)
      .then((detail) => setDetails((d) => ({ ...d, [sid]: { status: "ready", detail } })))
      .catch((err: unknown) => setDetails((d) => ({ ...d, [sid]: { status: "error", message: err instanceof Error ? err.message : "request failed" } })));
  };
  const toggle = (sid: string) => {
    if (open === sid) {
      setOpen(null);
      return;
    }
    load(sid);
  };

  // Patch D53: a row of the Strategy ledger asks for its session to be opened here
  const known = useRef<string[]>([]);
  useEffect(() => {
    known.current = Array.isArray(sessions) ? sessions.map((s) => s.sid) : [];
  }, [sessions]);
  useEffect(() => {
    const onOpen = (e: Event) => {
      const request = (e as CustomEvent<OpenSessionRequest>).detail;
      if (!request || !known.current.includes(request.sid)) return;
      request.handled = true;
      load(request.sid);
      setTimeout(() => document.querySelector(`[data-sid="${request.sid}"]`)?.scrollIntoView({ block: "nearest" }), 50);
    };
    window.addEventListener(OPEN_SESSION_EVENT, onOpen);
    return () => window.removeEventListener(OPEN_SESSION_EVENT, onOpen);
  }, []);

  const list = Array.isArray(sessions) ? sessions : [];
  let body: ReactNode;
  if (sessions === "unavailable") {
    body = <div className="empty">The monitor service has no paper session history yet (it needs to be updated).</div>;
  } else if (sessions === null) {
    body = <div className="empty">{problem ? `The paper session history could not be loaded (${problem}).` : <Spinner label="Loading…" />}</div>;
  } else if (list.length === 0) {
    body = <div className="empty" data-testid="paper-sessions-empty">No earlier paper sessions yet. A session is kept here when the node restarts or the paper account is reset while it has traded (a restart without any orders is not kept).</div>;
  } else {
    body = (
      <div className="tbl-wrap">
        <table className="tbl" data-testid="paper-sessions-table">
          <thead>
            <tr>
              <th>Started</th>
              <th>Ended</th>
              <th>Why it ended</th>
              <th>Strategies</th>
              <th className="num">Trades</th>
              <th className="num">Realized PnL (net of fees)</th>
              <th className="num">End balance</th>
              <th className="num">Max drawdown</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {list.map((s) => (
              <Fragment key={s.sid}>
                <tr data-testid="paper-session-row" data-sid={s.sid} aria-expanded={open === s.sid}>
                  <td className="mono">{fmtDateTime(s.started_at)}</td>
                  <td className="mono">{fmtDateTime(s.ended_at)}{s.end_detected_late ? " ~" : ""}</td>
                  <td>
                    {reasonLabel(s.end_reason)}
                    {s.closed_by_restart.length > 0 && <> <Badge kind={s.end_estimated ? "warn" : undefined}>{s.closed_by_restart.length} open at end{s.end_estimated ? " · est." : ""}</Badge></>}
                  </td>
                  <td className="dim" data-testid="paper-session-strategies"><StrategyNames ids={s.strategies} labels={sessionLabels(s, deployments)} /></td>
                  <td className="num">{s.trades}</td>
                  <td className={`num ${pnlTone(s.realized_pnl)}`}>{moneyMapText(s.realized_pnl)}</td>
                  <td className="num">{balanceText(s.end_balance)}</td>
                  <td className={`num ${(s.equity_summary?.max_drawdown_pct ?? 0) < 0 ? "neg" : ""}`}>{s.equity_summary ? fmtPct(s.equity_summary.max_drawdown_pct) : "—"}</td>
                  <td>
                    <button className="btn sm" aria-expanded={open === s.sid} aria-label={`${open === s.sid ? "Hide" : "Show"} details of the session started ${fmtDateTime(s.started_at)}`} onClick={() => toggle(s.sid)}>
                      {open === s.sid ? "Hide" : "Details"}
                    </button>
                  </td>
                </tr>
                {open === s.sid && (
                  <tr data-testid="paper-session-expanded">
                    <td colSpan={9} style={{ padding: 0 }}>
                      <SessionDetailView session={s} state={details[s.sid]} labels={sessionLabels(s, deployments)} />
                    </td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>
      </div>
    );
  }

  return (
    <div data-testid="paper-sessions">
      <Panel
        title={
          <>
            Previous paper sessions{" "}
            <InfoTip text="Every node restart (a deploy, a stop, a mode change) and every paper account reset starts a new simulation, so the panels above only show the current one. The dashboard keeps the last 30 sessions that traded. A position that was still open is closed by the restart at the last mark price (no fee); the node's own paper state gives that price when it is available, otherwise it is an estimate." />
          </>
        }
        actions={<button className="btn sm" onClick={() => setReload((n) => n + 1)}>Refresh</button>}
        flush
        collapsible="sessions"
      >
        {body}
        {problem && sessions !== null && <div className="dim" style={{ padding: "6px 14px", fontSize: 12 }} role="alert">Refresh failed ({problem}); showing the last list.</div>}
      </Panel>
    </div>
  );
}
