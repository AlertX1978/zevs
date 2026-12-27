"use client";

import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { fmtDateTime, fmtDuration, fmtPct, splitInstrument } from "@/lib/format";
import { useDebounced } from "@/lib/hooks";
import { DataTable, Badge, InfoTip, Panel, Spinner } from "@/components/ui";
import { PnlChart } from "@/components/PnlChart";
import { historyColumns } from "@/components/PositionHistory";
import { EventRows, FillRows } from "@/components/PaperSessions";
import { StrategyName } from "@/components/StrategyName";
import {
  APPROX_NOTE,
  LEDGER_PAGE,
  OPEN_SESSION_EVENT,
  endedDetail,
  endedText,
  fetchLedger,
  fetchRun,
  footerLine,
  runName,
  unavailableText,
  type LedgerDetail,
  type LedgerPage,
  type LedgerRun,
  type OpenSessionRequest,
} from "@/lib/ledger";
import { footerText, totals as historyTotals } from "@/lib/position-history";
import { moneyMapText, closeSourceLabel, trimZeros, type SessionRecord } from "@/lib/paper-sessions";
import { moneyText, moneyTone } from "@/lib/strategy-pnl";
import type { LabelMap } from "@/lib/strategy-labels";
import { useMonitorNode } from "@/lib/monitor-node";

const what =
  "Every strategy run that has ended, newest first. A run is one deployment's time on the node inside one paper session: from the moment the Monitor first saw it until you stopped it (removed it from Deployment), another deployment took over its strategy id, or the session ended (a node restart, a paper account reset or a mode switch). Realized P&L is net of fees, as in P&L per strategy. Paper mode only: testnet and mainnet history lives at the exchange.";

type DetailState = { status: "loading" } | { status: "error"; message: string } | { status: "gone" } | { status: "unavailable" } | { status: "ready"; detail: LedgerDetail };
type Tab = "positions" | "fills" | "events" | "curve";

const coinOf = (id: string | null) => (id ? splitInstrument(id)[0] : "—");
const tone = (run: LedgerRun) => moneyTone(run, "realized");

function RunDetail({ run, state, labels, liveSession, onOpenSession }: { run: LedgerRun; state: DetailState | undefined; labels: LabelMap; liveSession: string | null; onOpenSession: (sid: string) => string | null }) {
  const [tab, setTab] = useState<Tab>("positions");
  const [note, setNote] = useState<string | null>(null);
  const cols = useMemo(() => historyColumns(labels), [labels]);
  const head = (
    <div style={{ padding: "10px 14px" }}>
      <div style={{ fontSize: 12.5 }} data-testid="ledger-ended-detail">{endedDetail(run)}</div>
      <div className="row wrap dim" style={{ gap: 18, fontSize: 12.5, marginTop: 4 }}>
        <span>Started {fmtDateTime(run.started_at)}</span>
        <span>Ended {fmtDateTime(run.ended_at)}</span>
        <span>Deployment {run.deployment_id ?? "unknown"}</span>
        <span className="mono">{run.strategy_id}</span>
        {liveSession === run.session ? (
          <span data-testid="ledger-session-live">This session is the live one</span>
        ) : (
          <button className="btn sm" data-testid="ledger-open-session" onClick={() => setNote(onOpenSession(run.session))}>Open the session in Previous paper sessions</button>
        )}
      </div>
      {run.approx && <div className="dim" style={{ fontSize: 12, marginTop: 4 }} data-testid="ledger-approx-note">{APPROX_NOTE}</div>}
      {note && <div className="dim" style={{ fontSize: 12, marginTop: 4 }} role="status" data-testid="ledger-session-note">{note}</div>}
    </div>
  );
  const open = run.open_at_end.length > 0 && (
    <div style={{ padding: "0 14px 8px" }} data-testid="ledger-open-at-end">
      <div style={{ fontWeight: 600, fontSize: 12.5 }}>Still open at the end: closed by the restart at the last mark price</div>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr><th>Instrument</th><th>Side</th><th className="num">Qty</th><th className="num">Entry</th><th className="num">Closing price</th><th className="num">PnL</th><th>Source</th></tr>
          </thead>
          <tbody>
            {run.open_at_end.map((c, i) => (
              <tr key={c.position_id ?? i}>
                <td className="mono">{c.instrument_id ?? "—"}</td>
                <td>{c.side ?? "—"}</td>
                <td className="num">{trimZeros(c.quantity)}</td>
                <td className="num">{trimZeros(c.avg_px_open)}</td>
                <td className="num">{trimZeros(c.close_px)}</td>
                <td className={`num ${c.pnl && Number(c.pnl.amount) > 0 ? "pos" : c.pnl && Number(c.pnl.amount) < 0 ? "neg" : ""}`}>{c.pnl ? `${trimZeros(c.pnl.amount)} ${c.pnl.currency}` : "—"}</td>
                <td className="dim">{closeSourceLabel(c.source)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
  let body;
  if (!state || state.status === "loading") body = <div style={{ padding: 14 }}><Spinner label="Loading the run…" /></div>;
  else if (state.status === "error") body = <div className="empty" role="alert">Could not load this run ({state.message}).</div>;
  else if (state.status === "gone") body = <div className="empty" data-testid="ledger-detail-gone">The dashboard no longer holds this run (it was restarted or the ledger was trimmed). Refresh the list.</div>;
  else if (state.status === "unavailable") body = <div className="empty">This dashboard does not provide the details of a run yet.</div>;
  else {
    const d = state.detail;
    const sum = historyTotals(d.positions);
    const fills = d.fills as unknown as SessionRecord[];
    const events = d.events as unknown as SessionRecord[];
    body = !d.available ? (
      <div className="empty" data-testid="ledger-detail-unavailable">{unavailableText(d.reason)}</div>
    ) : (
      <>
        {d.reason === "unattributed" && <div className="dim" style={{ padding: "0 14px 8px", fontSize: 12 }} data-testid="ledger-detail-unattributed">{unavailableText("unattributed")}</div>}
        {d.truncated && <div className="dim" style={{ padding: "0 14px 8px", fontSize: 12 }}>This session was long: only the first recorded events are stored, so the lists below may miss some. The figures in the row are complete.</div>}
        <div className="row" style={{ padding: "6px 14px" }}>
          <div className="seg sm" role="group" aria-label="Run detail">
            <button className={tab === "positions" ? "on" : ""} aria-pressed={tab === "positions"} onClick={() => setTab("positions")}>Closed positions ({d.positionsTotal})</button>
            <button className={tab === "fills" ? "on" : ""} aria-pressed={tab === "fills"} onClick={() => setTab("fills")}>Fills ({d.fillsTotal})</button>
            <button className={tab === "events" ? "on" : ""} aria-pressed={tab === "events"} onClick={() => setTab("events")}>Orders and events ({d.eventsTotal})</button>
            <button className={tab === "curve" ? "on" : ""} aria-pressed={tab === "curve"} onClick={() => setTab("curve")}>P&amp;L curve</button>
          </div>
        </div>
        {tab === "positions" && (
          d.positions.length === 0 ? (
            <div className="empty" data-testid="ledger-no-positions">This run closed no position.</div>
          ) : (
            <div data-testid="ledger-positions">
              <DataTable rows={d.positions} cols={cols} rowKey={(r) => r.id} initialSort={{ key: "closed", dir: "desc" }} />
              <div className="mono" style={{ fontSize: 12, padding: "6px 14px" }} data-testid="ledger-positions-footer">{footerText(sum)}</div>
            </div>
          )
        )}
        {tab === "fills" && <FillRows rows={fills} labels={labels} />}
        {tab === "events" && <EventRows rows={events} total={d.eventsTotal} labels={labels} />}
        {tab === "curve" &&
          (d.curve ? (
            <div style={{ padding: "0 14px 10px" }} data-testid="ledger-curve">
              <div className="dim" style={{ fontSize: 11.5, marginBottom: 4 }}>P&amp;L of the run{d.curve.currency ? ` (${d.curve.currency})` : ""}: realized + unrealized, from 0, sampled while the run traded.</div>
              <PnlChart curves={[{ key: d.curve.key, label: runName(run), points: d.curve.points }]} currency={d.curve.currency} testId="ledger-curve-chart" />
            </div>
          ) : (
            <div className="empty" data-testid="ledger-no-curve">No P&amp;L curve is stored for this run.</div>
          ))}
      </>
    );
  }
  return (
    <div data-testid="ledger-detail" data-run={run.id}>
      {head}
      {open}
      {body}
    </div>
  );
}

/**
 * Patch D53: Strategy ledger. The ended strategy runs of the paper sessions, newest first, across node and dashboard
 * restarts: strategy, coin, started, ended, duration, how it ended, trades, win rate, realized P&L and fees. Filter by
 * coin and by strategy text; runs without a fill are hidden unless the switch is on; "Show more" pages; the totals are
 * those of everything that passes the filters. A run opens to its closed positions (the Position history columns), fills,
 * orders and events, and its P&L curve. Paper mode only. `refreshKey` changes when the live Monitor starts over,
 * `endedRuns` when a run ended in the live session: both reload the list.
 */
export function StrategyLedger({ paper, refreshKey, endedRuns, labels }: { paper: boolean; refreshKey: number; endedRuns: number; labels: LabelMap }) {
  const node = useMonitorNode();
  const [coin, setCoin] = useState("");
  const [text, setText] = useState("");
  const query = useDebounced(text, 300);
  const [idle, setIdle] = useState(false);
  const [page, setPage] = useState<LedgerPage | "unavailable" | null>(null);
  const [runs, setRuns] = useState<LedgerRun[]>([]);
  const [problem, setProblem] = useState<string | null>(null);
  const [moreBusy, setMoreBusy] = useState(false);
  const [reload, setReload] = useState(0);
  const [open, setOpen] = useState<string | null>(null);
  const [details, setDetails] = useState<Record<string, DetailState>>({});
  const loads = useRef(0);

  useEffect(() => {
    if (!paper) return;
    const ctl = new AbortController();
    const load = ++loads.current;
    fetchLedger({ limit: LEDGER_PAGE, offset: 0, instrumentId: coin || undefined, q: query, idle }, ctl.signal, node)
      .then((p) => {
        if (load !== loads.current) return;
        setPage(p);
        setRuns(p === "unavailable" ? [] : p.runs);
        setProblem(null);
      })
      .catch((err: unknown) => {
        if (ctl.signal.aborted || load !== loads.current) return;
        setProblem(err instanceof Error ? err.message : "request failed");
      });
    return () => ctl.abort();
  }, [paper, coin, query, idle, refreshKey, endedRuns, reload, node]);

  const more = () => {
    if (page === null || page === "unavailable" || moreBusy) return;
    const load = loads.current;
    setMoreBusy(true);
    fetchLedger({ limit: LEDGER_PAGE, offset: runs.length, instrumentId: coin || undefined, q: query, idle }, undefined, node)
      .then((p) => {
        if (load !== loads.current) return;
        if (p !== "unavailable") {
          setPage(p);
          setRuns((cur) => {
            const have = new Set(cur.map((r) => r.id));
            return [...cur, ...p.runs.filter((r) => !have.has(r.id))];
          });
        }
        setProblem(null);
      })
      .catch((err: unknown) => setProblem(err instanceof Error ? err.message : "request failed"))
      .finally(() => setMoreBusy(false));
  };

  const toggle = (run: LedgerRun) => {
    if (open === run.id) {
      setOpen(null);
      return;
    }
    setOpen(run.id);
    setDetails((d) => ({ ...d, [run.id]: { status: "loading" } }));
    fetchRun(run.session, run.id, undefined, node)
      .then((r) => setDetails((d) => ({ ...d, [run.id]: r === "unavailable" || r === "gone" ? { status: r } : { status: "ready", detail: r } })))
      .catch((err: unknown) => setDetails((d) => ({ ...d, [run.id]: { status: "error", message: err instanceof Error ? err.message : "request failed" } })));
  };

  const openSession = (sid: string): string | null => {
    const request: OpenSessionRequest = { sid, handled: false };
    window.dispatchEvent(new CustomEvent(OPEN_SESSION_EVENT, { detail: request }));
    if (request.handled) return null;
    return "That session is not in Previous paper sessions (its details are no longer stored, or the block is not on this layout).";
  };

  const live = page !== null && page !== "unavailable" ? (page.session?.sid ?? null) : null;
  let body;
  if (!paper) {
    body = <div className="empty" data-testid="ledger-off">Strategy runs are kept in paper mode only. In testnet and mainnet the history of your orders and positions lives at the exchange.</div>;
  } else if (page === "unavailable") {
    body = <div className="empty" data-testid="ledger-unavailable">This dashboard does not provide the strategy ledger yet (it needs to be updated).</div>;
  } else if (page === null) {
    body = <div className="empty">{problem ? `The strategy ledger could not be loaded (${problem}).` : <Spinner label="Loading…" />}</div>;
  } else if (!page.ready) {
    body = <div className="empty" data-testid="ledger-loading">The monitor service is still reading its stored history. Refresh in a moment.</div>;
  } else if (runs.length === 0) {
    const filtered = coin !== "" || query.trim() !== "";
    body = (
      <div className="empty" data-testid="ledger-empty">
        {filtered
          ? "No ended run matches the filter."
          : page.idleHidden > 0
            ? `No ended run has traded yet. ${page.idleHidden} run${page.idleHidden === 1 ? "" : "s"} without a fill ${page.idleHidden === 1 ? "is" : "are"} hidden.`
            : "No strategy run has ended yet. A run appears here when you stop a deployment, another deployment replaces it, or the paper session ends (a restart or a reset) after it traded."}
      </div>
    );
  } else {
    body = (
      <div className="tbl-wrap">
        <table className="tbl" data-testid="ledger-table">
          <thead>
            <tr>
              <th>Strategy</th>
              <th>Coin</th>
              <th>Started</th>
              <th>Ended</th>
              <th className="num">Duration</th>
              <th>How it ended</th>
              <th className="num">Trades</th>
              <th className="num">Win rate</th>
              <th className="num" title="Realized P&L, net of fees (partial closes included)">Realized P&amp;L</th>
              <th className="num" title="Commissions of the fills; already included in the P&L">Fees</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {runs.map((run) => (
              <Fragment key={run.id}>
                <tr data-testid="ledger-row" data-run={run.id} data-session={run.session} aria-expanded={open === run.id}>
                  <td>
                    <span title={`${run.strategy_id}${run.deployment_id ? ` · deployment ${run.deployment_id}` : ""}`} data-testid="ledger-name">
                      {run.name ? runName(run) : <StrategyName id={run.strategy_id} labels={labels} />}
                    </span>
                    {run.idle ? <> <Badge>no fills</Badge></> : null}
                  </td>
                  <td className="mono" title={run.instrument_id ?? undefined}>{coinOf(run.instrument_id)}</td>
                  <td className="mono" title={run.approx ? APPROX_NOTE : undefined}>{fmtDateTime(run.started_at)}{run.approx ? " ~" : ""}</td>
                  <td className="mono" title={run.approx ? APPROX_NOTE : undefined}>{fmtDateTime(run.ended_at)}{run.approx ? " ~" : ""}</td>
                  <td className="num">{fmtDuration(run.duration_s)}</td>
                  <td data-testid="ledger-ended">
                    {endedText(run)}
                    {run.open_at_end.length > 0 && <> <Badge kind="warn">{run.open_at_end.length} open at end</Badge></>}
                  </td>
                  <td className="num">{run.trades}</td>
                  <td className="num">{run.win_rate === null ? "—" : fmtPct(run.win_rate * 100, 0)}</td>
                  <td className={`num ${tone(run)}`} data-testid="ledger-realized">{moneyText(run, "realized")}</td>
                  <td className="num">{moneyText(run, "fees", 4)}</td>
                  <td>
                    <button className="btn sm" aria-expanded={open === run.id} aria-label={`${open === run.id ? "Hide" : "Show"} the details of ${runName(run)} ended ${fmtDateTime(run.ended_at)}`} data-testid="ledger-toggle" onClick={() => toggle(run)}>
                      {open === run.id ? "Hide" : "Details"}
                    </button>
                  </td>
                </tr>
                {open === run.id && (
                  <tr data-testid="ledger-expanded">
                    <td colSpan={11} style={{ padding: 0 }}>
                      <RunDetail run={run} state={details[run.id]} labels={labels} liveSession={live} onOpenSession={openSession} />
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

  const ready = page !== null && page !== "unavailable" && page.ready;
  const shown = runs.length;
  const total = ready ? page.total : 0;
  return (
    <div data-testid="strategy-ledger" data-rows={shown} data-total={total}>
      <Panel
        title={
          <>
            Strategy ledger <InfoTip text={what} />
          </>
        }
        flush
        collapsible="ledger"
        summary={ready ? `${page.totals.runs} run${page.totals.runs === 1 ? "" : "s"}` : undefined}
        actions={paper ? <button className="btn sm" onClick={() => setReload((n) => n + 1)}>Refresh</button> : undefined}
      >
        {paper && page !== "unavailable" && (
          <div className="row wrap" style={{ gap: 10, padding: "8px 14px", alignItems: "center" }} data-testid="ledger-filters">
            <select className="select no-drag" aria-label="Coin" data-testid="ledger-coin" value={coin} onChange={(e) => setCoin(e.target.value)}>
              <option value="">All coins</option>
              {(ready ? page.coins : []).map((c) => <option key={c} value={c}>{coinOf(c)}</option>)}
              {coin && ready && !page.coins.includes(coin) ? <option value={coin}>{coinOf(coin)}</option> : null}
            </select>
            <input className="input no-drag" type="search" placeholder="Strategy name, version or id" aria-label="Strategy text" data-testid="ledger-text" maxLength={64} value={text} onChange={(e) => setText(e.target.value)} />
            <label className="check" style={{ fontSize: 12 }}>
              <input type="checkbox" data-testid="ledger-idle" checked={idle} onChange={(e) => setIdle(e.target.checked)} />
              Show runs without a fill{ready && !idle && page.idleHidden > 0 ? ` (${page.idleHidden})` : ""}
            </label>
          </div>
        )}
        {body}
        {ready && runs.length > 0 && (
          <div className="row wrap" style={{ gap: 12, padding: "8px 14px", alignItems: "center" }}>
            <span className="mono" style={{ fontSize: 12 }} data-testid="ledger-footer">{footerLine(page.totals, moneyMapText)}</span>
            <span className="dim" style={{ fontSize: 12 }} data-testid="ledger-note">
              {shown < total ? `${shown} of ${total} runs are loaded; the totals count all ${total}.` : `All ${total} run${total === 1 ? "" : "s"} are shown.`}
              {!idle && page.idleHidden > 0 ? ` ${page.idleHidden} without a fill ${page.idleHidden === 1 ? "is" : "are"} hidden.` : ""}
              {` The ledger keeps the last ${page.capacity} runs (${page.stored} stored).`}
            </span>
            <div className="sp" />
            {problem && <span className="neg" style={{ fontSize: 12 }} role="alert">{problem}</span>}
            {shown < total && (
              <button className="btn sm" data-testid="ledger-more" disabled={moreBusy} onClick={more}>
                {moreBusy ? "Loading…" : "Show more"}
              </button>
            )}
          </div>
        )}
        {problem && page !== null && !ready ? <div className="dim" style={{ padding: "6px 14px", fontSize: 12 }} role="alert">Refresh failed ({problem}).</div> : null}
      </Panel>
    </div>
  );
}
