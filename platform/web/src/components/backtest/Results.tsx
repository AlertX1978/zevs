"use client";

import { useMemo, useState } from "react";
import { describeError } from "@/lib/api";
import { downloadBacktestExport } from "@/lib/exportfile";
import { kronosMetaText, kronosWarnings } from "@/lib/forecast";
import { feedsCounterText, feedsMetaLines, feedsMetaText } from "@/lib/feeds";
import { MODE_LABEL, fundingSentence, realisticLines, realisticWarnings, resultMode, slippageSentence } from "@/lib/realistic";
import type { BacktestResult, MarginStats, OrderRow, Summary, Trade } from "@/lib/types";
import { fmtDuration, fmtInt, fmtNum, fmtPct, fmtPrice, fmtQty, fmtSigned, fmtUtc, pnlClass, shortHash } from "@/lib/format";
import { Alert, Badge, DataTable, Panel, Stat, Tabs, type Col } from "../ui";
import { EquityChart, PriceChart } from "../charts";
import { SkippedEntriesBanner } from "./SizingNotices";
import { SideKpiTable } from "./SideKpis";
import { resolveBySide } from "@/lib/sidekpis";

type Tab = "overview" | "chart" | "trades" | "orders" | "raw";

export function SummaryCards({ s }: { s: Summary }) {
  const tone = (v: number | null | undefined) => (v === null || v === undefined || v === 0 ? "" : v > 0 ? "pos" : "neg");
  // an older result has no mark: its trade figures are before funding
  const realisedNote = s.figures_after_funding === true ? " after funding" : typeof s.funding_total === "number" ? " before funding" : "";
  return (
    <div className="grid c4">
      <Stat label="Return" value={fmtPct(s.return_pct, 2, true)} tone={tone(s.return_pct)} sub={`${fmtNum(s.starting_balance, 0)} → ${fmtNum(s.ending_equity)}`} />
      <Stat
        label={typeof s.funding_total === "number" ? "Net PnL (after funding)" : "Net PnL"}
        value={fmtSigned(s.net_pnl)}
        tone={tone(s.net_pnl)}
        sub={`realised ${fmtSigned(s.realized_pnl)}${realisedNote}`}
      />
      <Stat label="Max drawdown" value={fmtPct(-Math.abs(s.max_drawdown_pct))} tone={s.max_drawdown_pct > 0 ? "neg" : ""} sub={`${fmtNum(s.max_drawdown)} peak-to-trough`} />
      <Stat label="Trades" value={fmtInt(s.trades)} sub={`${fmtInt(s.winning_trades)} won · ${fmtInt(s.losing_trades)} lost`} />
      <Stat label="Win rate" value={s.win_rate === null ? "—" : fmtPct(s.win_rate * 100, 1)} sub={`avg win ${fmtNum(s.avg_win)} · avg loss ${fmtNum(s.avg_loss)}`} />
      <Stat label="Profit factor" value={s.profit_factor === null ? "—" : fmtNum(s.profit_factor, 2)} tone={s.profit_factor === null ? "" : s.profit_factor >= 1 ? "pos" : "neg"} sub={`expectancy ${fmtSigned(s.expectancy)} / trade`} />
      <Stat label="Sharpe · Sortino" value={`${s.sharpe === null ? "—" : fmtNum(s.sharpe, 2)} · ${s.sortino === null ? "—" : fmtNum(s.sortino, 2)}`} sub="annualised, per-bar returns" />
      <Stat label="Fees paid" value={fmtNum(s.fees_total)} sub={`${fmtInt(s.orders)} orders · ${fmtInt(s.fills)} fills`} />
      {typeof s.funding_total === "number" && (
        <Stat label="Funding" value={fmtSigned(s.funding_total)} tone={tone(s.funding_total)} sub={typeof s.net_pnl_before_funding === "number" ? `Net PnL before funding ${fmtSigned(s.net_pnl_before_funding)}` : "included in Net PnL"} />
      )}
    </div>
  );
}

/** Patch D4: leverage and the engine's margin figures. */
export function MarginCards({ m, startingBalance }: { m: MarginStats; startingBalance: number }) {
  return (
    <div className="col gap-12" data-testid="margin-stats">
      {m.leverage > 1 && !m.sizing_applied && (
        <Alert kind="warn">
          This strategy version was compiled before compiler v7 (or is custom code), so “% of equity” sizes ignored the leverage of {m.leverage}×: it only changed the margin
          locked. Recompile the version to size by leverage.
        </Alert>
      )}
      <div className="grid c4">
        <Stat label="Leverage" value={`${fmtNum(m.leverage, m.leverage % 1 === 0 ? 0 : 2)}×`} sub={m.sizing_applied ? "sizes “% of equity” positions" : "margin only (not applied to sizing)"} />
        <Stat label="Peak margin used" value={fmtNum(m.peak_margin_used)} sub={`${fmtNum(m.peak_margin_pct_of_start, 1)} % of ${fmtNum(startingBalance, 0)} start`} />
        <Stat label="Lowest free balance" value={fmtNum(m.lowest_free_balance)} sub="balance not locked as margin" />
        <Stat label="Margin-denied orders" value={fmtInt(m.margin_denied_orders)} tone={m.margin_denied_orders > 0 ? "neg" : ""} sub={m.margin_denied_orders > 0 ? "not enough free balance for the margin" : "none"} />
      </div>
    </div>
  );
}

/** Patch 2.9: the whole run as one JSON file (metrics, trades, block snapshots) to keep. */
function DownloadButton({ id, enabled }: { id: string; enabled: boolean }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);
  return (
    <>
      <button
        className="btn sm"
        disabled={!enabled || busy}
        data-testid="download-results"
        onClick={async () => {
          setBusy(true);
          setErr(null);
          setSaved(null);
          try {
            setSaved(await downloadBacktestExport(id));
          } catch (e) {
            const d = describeError(e);
            setErr(`${d.code}: ${d.message}`);
          } finally {
            setBusy(false);
          }
        }}
      >
        {busy ? "Preparing…" : "Download results (JSON)"}
      </button>
      {saved && <span className="dim" style={{ fontSize: 11 }} role="status">saved {saved}</span>}
      {err && <span className="neg" style={{ fontSize: 12 }} role="alert">Download failed — {err}</span>}
    </>
  );
}

export function BacktestResults({ result, onFocusTrade }: { result: BacktestResult; onFocusTrade?: () => void }) {
  const [tab, setTab] = useState<Tab>("overview");
  const [focus, setFocus] = useState<{ t: number; nonce: number } | null>(null);
  const s = result.summary;
  const bySide = useMemo(() => resolveBySide(result), [result]);
  // Patch D66: the trades table has a Funding column when the run counted funding
  const hasFunding = result.trades.some((t) => typeof t.funding === "number");

  // `PnL` then holds the funding, and the engine's own figure has a column of its own
  const afterFunding = s.figures_after_funding === true;
  const hasBefore = result.trades.some((t) => typeof t.pnl_before_funding === "number");

  const tradeCols: Col<Trade>[] = useMemo(
    () => [
      { key: "side", label: "Side", sort: (r) => r.side, render: (r) => <span className={`side-${r.side.toLowerCase()}`}>{r.side}</span> },
      { key: "qty", label: "Qty", num: true, sort: (r) => r.qty, render: (r) => fmtQty(r.qty) },
      { key: "et", label: "Entry (UTC)", sort: (r) => r.entry_time, render: (r) => <span className="mono">{fmtUtc(r.entry_time, true)}</span> },
      { key: "ep", label: "Entry px", num: true, sort: (r) => r.entry_price, render: (r) => fmtPrice(r.entry_price) },
      { key: "xt", label: "Exit (UTC)", sort: (r) => r.exit_time, render: (r) => <span className="mono">{fmtUtc(r.exit_time, true)}</span> },
      { key: "xp", label: "Exit px", num: true, sort: (r) => r.exit_price, render: (r) => fmtPrice(r.exit_price) },
      { key: "pnl", label: "PnL", num: true, sort: (r) => r.pnl, className: (r) => pnlClass(r.pnl), render: (r) => fmtSigned(r.pnl, 3) },
      { key: "ret", label: "Return", num: true, sort: (r) => r.return_pct, className: (r) => pnlClass(r.return_pct), render: (r) => fmtPct(r.return_pct, 3, true) },
      { key: "fees", label: "Fees", num: true, sort: (r) => r.fees, render: (r) => fmtNum(r.fees, 3) },
      ...(hasFunding
        ? [{ key: "fund", label: "Funding", num: true, sort: (r: Trade) => r.funding ?? 0, className: (r: Trade) => pnlClass(r.funding ?? 0), render: (r: Trade) => fmtSigned(r.funding ?? 0, 3) } as Col<Trade>]
        : []),
      ...(hasBefore
        ? [{ key: "prefund", label: "Before funding", num: true, sort: (r: Trade) => r.pnl_before_funding ?? r.pnl, className: (r: Trade) => pnlClass(r.pnl_before_funding ?? r.pnl), render: (r: Trade) => fmtSigned(r.pnl_before_funding ?? r.pnl, 3) } as Col<Trade>]
        : []),
      { key: "dur", label: "Held", num: true, sort: (r) => r.duration_s, render: (r) => fmtDuration(r.duration_s) },
    ],
    [hasFunding, hasBefore],
  );
  const orderCols: Col<OrderRow>[] = useMemo(
    () => [
      { key: "t", label: "Time (UTC)", sort: (r) => r.time, render: (r) => <span className="mono">{fmtUtc(r.time, true)}</span> },
      { key: "side", label: "Side", sort: (r) => r.side, render: (r) => <span className={`side-${r.side.toLowerCase()}`}>{r.side}</span> },
      { key: "type", label: "Type", render: (r) => r.type },
      { key: "qty", label: "Qty", num: true, sort: (r) => r.qty, render: (r) => fmtQty(r.qty) },
      { key: "fq", label: "Filled", num: true, sort: (r) => r.filled_qty, render: (r) => fmtQty(r.filled_qty) },
      { key: "px", label: "Avg px", num: true, sort: (r) => r.avg_price, render: (r) => fmtPrice(r.avg_price) },
      { key: "st", label: "Status", sort: (r) => r.status, render: (r) => <Badge kind={r.status === "FILLED" ? "ok" : undefined}>{r.status}</Badge> },
      { key: "ro", label: "Reduce", render: (r) => (r.reduce_only ? "yes" : "") },
      { key: "fee", label: "Fees", num: true, sort: (r) => r.fees, render: (r) => fmtNum(r.fees, 3) },
    ],
    [],
  );

  const orderRows = result.orders.slice(0, 1500);
  // Patch 5.3: forecast count of the run and the Kronos warnings (e.g. kronos_forecasts_missing)
  const kronosText = kronosMetaText(result.meta.kronos);
  const kronosWarns = kronosWarnings(result.warnings);
  // Patch D45: the other coins of a strategy with Market bars blocks, their counters and the gap warning
  const feedsText = feedsMetaText(result.meta.feeds);
  const feedGapWarns = (result.warnings ?? []).filter((w) => w.code === "supplementary_coin_gaps");
  // Patch D64: the mode, the slippage used, the exits judged on the mark price and the mark data warnings (Realistic runs only)
  const mode = resultMode(result);
  const slipText = mode === "realistic" ? slippageSentence(result.meta.slippage_bps) : null;
  const realLines = mode === "realistic" ? realisticLines(result.meta.realistic) : [];
  const fundingText = mode === "realistic" ? fundingSentence(result.meta.realistic) : null;
  const realWarns = realisticWarnings(result.warnings); // (also the data guard's, which a fast run can have)

  return (
    <div className="col gap-12">
      <div className="row wrap">
        <h3 style={{ fontSize: 18 }}>{result.job.name || "Backtest result"}</h3>
        <Badge>{result.meta.instrument_id}</Badge>
        <Badge>{result.meta.bar_type.split(".BYBIT-")[1]?.replace(/-LAST-(EXTERNAL|INTERNAL)$/, "") ?? result.meta.bar_type}</Badge>
        <Badge kind={result.job.source === "custom" ? "warn" : undefined}>{result.job.source === "custom" ? "custom code (sandbox)" : `strategy v${result.job.strategy_version ?? "?"}`}</Badge>
        <span data-testid="result-mode">
          <Badge kind={mode === "realistic" ? "info" : undefined}>{MODE_LABEL[mode]}</Badge>
        </span>
        <span className="dim mono" style={{ fontSize: 11 }}>
          {fmtUtc(s.period_start)} → {fmtUtc(s.period_end)} · {fmtInt(s.bars)} bars · {result.meta.elapsed_secs.toFixed(1)}s · code {shortHash(result.meta.code_sha256, 8)}
          {kronosText && <span data-testid="kronos-meta"> · {kronosText}</span>}
          {feedsText && <span data-testid="feeds-meta"> · {feedsText}</span>}
        </span>
        <div className="sp" />
        <DownloadButton id={result.job.id} enabled={result.job.state === "completed"} />
      </div>
      <SkippedEntriesBanner result={result} />
      {(slipText || realLines.length > 0 || fundingText) && (
        <div className="dim" style={{ fontSize: 12 }} data-testid="realistic-details">
          {slipText && <div data-testid="realistic-slippage">{slipText}</div>}
          {fundingText && <div data-testid="realistic-funding">{fundingText}.</div>}
          {realLines.length > 0 && <div data-testid="realistic-exits">{realLines.join(". ")}.</div>}
        </div>
      )}
      {realWarns.map((w, i) => (
        <Alert key={`${w.code}-${i}`} kind={w.severity === "error" ? "bad" : w.severity === "info" ? "info" : "warn"}>
          <span data-testid={`realistic-warning-${w.code}`}>{w.message}</span>
        </Alert>
      ))}
      {kronosWarns.map((w, i) => (
        <Alert key={`${w.code}-${i}`} kind="warn">
          <span data-testid="kronos-result-warning">{w.message}</span>
        </Alert>
      ))}
      {feedGapWarns.map((w, i) => (
        <Alert key={`${w.code}-${i}`} kind="warn">
          <span data-testid="feed-gaps-warning">
            {w.message}
            {feedsCounterText(result.meta.feeds) && <span className="dim mono" data-testid="feed-gaps-counters"> ({feedsCounterText(result.meta.feeds)})</span>}
          </span>
        </Alert>
      ))}
      {feedsMetaLines(result.meta.feeds).length > 0 && (
        <div className="dim" style={{ fontSize: 12 }} data-testid="feeds-detail">
          <b>Other coins read by this run</b> (not traded):
          <ul style={{ margin: "2px 0 0", paddingLeft: 18 }}>
            {feedsMetaLines(result.meta.feeds).map((l) => (
              <li key={l} className="mono" style={{ fontSize: 11.5 }}>
                {l}
              </li>
            ))}
          </ul>
        </div>
      )}
      <SummaryCards s={s} />
      {result.margin && <MarginCards m={result.margin} startingBalance={s.starting_balance} />}
      {s.open_position && (
        <Alert kind="warn">
          Position still open at the end: <b>{s.open_position.side}</b> {fmtQty(s.open_position.qty)} @ {fmtPrice(s.open_position.entry_price)} (unrealised {fmtSigned(s.open_position.unrealized_pnl)}). It is not part of the trades table.
        </Alert>
      )}
      <Panel flush>
        <Tabs
          value={tab}
          onChange={setTab}
          tabs={[
            { id: "overview", label: "Equity" },
            { id: "chart", label: "Price & trades" },
            { id: "trades", label: "Trades", count: result.trades.length },
            { id: "orders", label: "Orders", count: result.orders.length },
            { id: "raw", label: "Engine stats" },
          ]}
        />
        <div style={{ padding: 14 }}>
          {tab === "overview" && (
            <>
              <EquityChart equity={result.equity} startingBalance={s.starting_balance} sides={bySide.by?.curves ?? null} />
              <p className="dim" style={{ margin: "8px 0 0", fontSize: 11.5 }}>
                “Equity (All, mark-to-market)” is marked to market at every bar close (UTC); the other curves are realised at trade close. {s.ratio_method}
              </p>
              <div style={{ marginTop: 14 }}>
                <SideKpiTable result={result} />
              </div>
            </>
          )}
          {tab === "chart" && (
            <>
              <PriceChart bars={result.bars} markers={result.markers} focusTime={focus} />
              <div className="row wrap dim" style={{ marginTop: 8, fontSize: 11.5 }}>
                <span><b className="pos">▲ L</b> long entry</span>
                <span><b className="neg">▼ S</b> short entry</span>
                <span>● exit, labelled with PnL</span>
                {result.bars_downsampled && <Badge kind="warn">candles merged to ≤1500 for display</Badge>}
              </div>
            </>
          )}
          {tab === "trades" && hasFunding && afterFunding && (
            <div className="dim" style={{ fontSize: 12, marginBottom: 6 }} data-testid="after-funding-legend">
              PnL, the win rate, the profit factor and the Long / Short tables are after funding. The Return column is the price move only.
            </div>
          )}
          {tab === "trades" && hasFunding && !afterFunding && (
            <div className="dim" style={{ fontSize: 12, marginBottom: 6 }} data-testid="before-funding-legend">
              The profit, the return, the win rate and the Long / Short tables are before funding. The Funding column and the Net PnL card have it.
            </div>
          )}
          {tab === "trades" && (
            <DataTable
              rows={result.trades}
              cols={tradeCols}
              rowKey={(r) => r.id}
              maxHeight={520}
              initialSort={{ key: "et", dir: "asc" }}
              empty="The strategy did not close any position in this period."
              onRowClick={(r) => {
                setFocus({ t: Math.floor(new Date(r.entry_time).getTime() / 1000), nonce: Date.now() });
                setTab("chart");
                onFocusTrade?.();
              }}
            />
          )}
          {tab === "orders" && (
            <>
              <DataTable rows={orderRows} cols={orderCols} rowKey={(r) => r.id} maxHeight={520} initialSort={{ key: "t", dir: "asc" }} empty="No orders." />
              {result.orders.length > orderRows.length && <p className="dim">Showing the first {orderRows.length} of {result.orders.length} orders.</p>}
            </>
          )}
          {tab === "raw" && afterFunding && (
            <p className="dim" style={{ margin: "0 0 6px", fontSize: 12 }} data-testid="engine-stats-note">
              These are the engine&apos;s own figures. They do not include funding.
            </p>
          )}
          {tab === "raw" && (
            <pre className="mono" style={{ margin: 0, fontSize: 11.5, maxHeight: 520, overflow: "auto", color: "var(--fg-1)" }}>
              {JSON.stringify(result.nautilus ?? {}, null, 2)}
            </pre>
          )}
        </div>
      </Panel>
    </div>
  );
}
