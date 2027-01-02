"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { api } from "@/lib/api";
import { usePoll } from "@/lib/hooks";
import { seg, uuidParam } from "@/lib/ids";
import { fmtNum, fmtPct, fmtUtc, pnlClass } from "@/lib/format";
import {
  KINDS,
  KIND_LABEL,
  SOURCE_LABEL,
  STATE_LABEL,
  assumedText,
  exitKindText,
  fmtBp,
  fmtGap,
  isBusy,
  leftOutText,
  slippageHint,
  type ComparisonView,
  type OnlyRow,
  type PairRow,
  type Report,
  type StoredSlippage,
  type Totals,
} from "@/lib/comparison";
import { useToast } from "@/components/Providers";
import { Alert, Badge, DataTable, PageHead, Panel, ProgressBar, Spinner, type Col } from "@/components/ui";

const BASE = (id: string, coin: string | null) => `/deployments/${seg(id)}/comparison${coin ? `?instrument_id=${encodeURIComponent(coin)}` : ""}`;

function shortCoin(id: string): string {
  return id.split("-")[0];
}

function TotalsTable({ report }: { report: Report }) {
  const live = report.totals.live;
  const bt = report.totals.backtest;
  const cell = (t: Totals | null, f: (t: Totals) => string) => (t ? f(t) : "—");
  const rows: { label: string; live: string; bt: string }[] = [
    { label: "Trades", live: cell(live, (t) => String(t.trades)), bt: String(bt.trades) },
    { label: "Wins", live: cell(live, (t) => String(t.wins)), bt: String(bt.wins) },
    { label: "Win rate", live: cell(live, (t) => (t.win_rate === null ? "—" : fmtPct(t.win_rate * 100, 1))), bt: bt.win_rate === null ? "—" : fmtPct(bt.win_rate * 100, 1) },
    { label: "Sum of returns", live: cell(live, (t) => fmtPct(t.sum_return_pct, 2, true)), bt: fmtPct(bt.sum_return_pct, 2, true) },
    { label: "Net profit (USDT)", live: cell(live, (t) => (t.net_usdt === null ? "—" : fmtNum(t.net_usdt, 2))), bt: bt.net_usdt === null ? "—" : fmtNum(bt.net_usdt, 2) },
  ];
  return (
    <Panel title="Totals" flush>
      <div className="tbl-wrap">
      <table className="tbl" data-testid="totals">
        <thead>
          <tr>
            <th />
            <th className="num">Live</th>
            <th className="num">Backtest</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.label}>
              <td>{r.label}</td>
              <td className="num mono">{r.live}</td>
              <td className="num mono">{r.bt}</td>
            </tr>
          ))}
        </tbody>
      </table>
      </div>
      <p className="dim" style={{ fontSize: 11.5, margin: "6px 12px 10px" }}>
        Returns are price moves in percent of the entry price, before fees. Net profit is after fees and before funding on both sides. The accounts differ in size, so compare the returns, not the amounts.
      </p>
    </Panel>
  );
}

function SlippagePanel({ view, onStore, onClear, busy }: { view: ComparisonView; onStore: () => void; onClear: () => void; busy: boolean }) {
  const report = view.report as Report;
  const slip = report.slippage;
  const coin = shortCoin(view.instrument_id);
  const stored: StoredSlippage | null = view.stored_slippage;
  return (
    <Panel title="Measured slippage" flush>
      <div className="tbl-wrap">
      <table className="tbl" data-testid="slippage">
        <thead>
          <tr>
            <th>Kind</th>
            <th className="num">Fills</th>
            <th className="num">Average</th>
            <th className="num">Median</th>
            <th className="num">Lowest</th>
            <th className="num">Highest</th>
          </tr>
        </thead>
        <tbody>
          {KINDS.map((k) => {
            const s = slip.kinds[k];
            return (
              <tr key={k} data-testid={`slip-${k}`}>
                <td>{KIND_LABEL[k]}</td>
                <td className="num mono">
                  {s.count}
                  {assumedText(s) ? (
                    <span className="dim" style={{ fontSize: 11.5 }} data-testid={`assumed-${k}`}>
                      {" "}({assumedText(s)})
                    </span>
                  ) : null}
                </td>
                <td className="num mono">{fmtBp(s.mean)}</td>
                <td className="num mono">{fmtBp(s.median)}</td>
                <td className="num mono">{fmtBp(s.min)}</td>
                <td className="num mono">{fmtBp(s.max)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      </div>
      <div className="col gap-12" style={{ padding: "8px 12px 12px" }}>
        {(["candle_close", "stop", "target"] as const).map((k) =>
          leftOutText(slip.kinds[k]) ? (
            <span key={k} className="dim" style={{ fontSize: 11.5 }} data-testid={`left-out-${k}`}>
              {KIND_LABEL[k]}: {leftOutText(slip.kinds[k])}.
            </span>
          ) : null,
        )}
        <span className="dim" style={{ fontSize: 11.5 }}>
          Positive means the live fill was worse than the backtest&apos;s price (a buy that paid more, a sell that got less). Small samples and a paper node that fills on live bid and ask are only an estimate.
        </span>
        <div className="row wrap gap-12">
          <button className="btn" data-testid="store-slippage" disabled={!slip.can_save || busy} onClick={onStore}>
            Use these for Realistic backtests of {coin}
          </button>
          <span className="dim" style={{ fontSize: 11.5 }} data-testid="slippage-hint">
            {slippageHint(view)}
          </span>
        </div>
        {stored && (
          <div className="row wrap gap-12" data-testid="stored-slippage">
            <span style={{ fontSize: 12.5 }}>
              Stored for {coin}: entries {stored.candle_close} bp, stop exits {stored.stop} bp, target exits {stored.target} bp
              {stored.measured_at ? ` (measured ${stored.measured_at.slice(0, 10)}${stored.matched ? ` from ${stored.matched} live trades` : ""})` : ""}.
            </span>
            <button className="btn sm ghost" data-testid="clear-slippage" disabled={busy} onClick={onClear}>
              Clear
            </button>
          </div>
        )}
      </div>
    </Panel>
  );
}

function PairsTable({ report }: { report: Report }) {
  const cols: Col<PairRow>[] = [
    { key: "side", label: "Side", render: (r) => <Badge kind={r.side === "LONG" ? "ok" : "bad"}>{r.side}</Badge> },
    {
      key: "entry",
      label: "Entry (live / backtest)",
      render: (r) => (
        <div className="mono" style={{ fontSize: 11.5 }}>
          <div>{fmtUtc(r.entry_time_live, true)} · {fmtNum(r.entry_price_live, 2)}</div>
          <div className="dim">{fmtUtc(r.entry_time_backtest, true)} · {fmtNum(r.entry_price_backtest, 2)}</div>
        </div>
      ),
    },
    { key: "ed", label: "Entry gap", num: true, render: (r) => <span className="mono">{fmtBp(r.entry_diff_bps)} · {fmtGap(r.entry_diff_s)}</span> },
    {
      key: "exit",
      label: "Exit (live / backtest)",
      render: (r) => (
        <div className="mono" style={{ fontSize: 11.5 }}>
          <div>{fmtUtc(r.exit_time_live, true)} · {fmtNum(r.exit_price_live, 2)}</div>
          <div className="dim">{fmtUtc(r.exit_time_backtest, true)} · {fmtNum(r.exit_price_backtest, 2)}</div>
        </div>
      ),
    },
    { key: "xd", label: "Exit gap", num: true, render: (r) => <span className="mono">{fmtBp(r.exit_diff_bps)} · {fmtGap(r.exit_diff_s)}</span> },
    {
      key: "kind",
      label: "Ended by (live / backtest)",
      render: (r) => (
        <div style={{ fontSize: 12 }}>
          <div>
            {exitKindText(r.exit_kind_live)}
            {r.exit_kind_live_assumed ? (
              <span className="dim" data-testid="kind-assumed">
                {" "}(taken from the backtest)
              </span>
            ) : null}
          </div>
          <div className="dim">{exitKindText(r.exit_kind_backtest)}</div>
        </div>
      ),
    },
    {
      key: "ret",
      label: "Return (live / backtest)",
      num: true,
      render: (r) => (
        <div className="mono" style={{ fontSize: 11.5 }}>
          <div className={pnlClass(r.return_pct_live)}>{fmtPct(r.return_pct_live, 3, true)}</div>
          <div className={`dim ${pnlClass(r.return_pct_backtest)}`}>{fmtPct(r.return_pct_backtest, 3, true)}</div>
        </div>
      ),
    },
    {
      key: "qty",
      label: "Size (live / backtest)",
      num: true,
      render: (r) => (
        <div className="mono" style={{ fontSize: 11.5 }}>
          <div>{r.qty_live ?? "—"}</div>
          <div className="dim">{r.qty_backtest ?? "—"}{r.sizes_differ ? " ≠" : ""}</div>
        </div>
      ),
    },
    {
      key: "flag",
      label: "",
      render: (r) =>
        r.ended_differently ? (
          <div style={{ fontSize: 11.5 }}>
            <Badge kind="warn">ended differently</Badge>
            {r.why.map((w) => (
              <div key={w} className="dim">{w}</div>
            ))}
          </div>
        ) : null,
    },
  ];
  const left = report.counts.pairs_left_out;
  return (
    <Panel title={`Matched trades (${report.counts.matched}, ${report.counts.ended_differently} ended differently)`} flush>
      <div data-testid="pairs">
        <DataTable rows={report.pairs} cols={cols} rowKey={(r) => `${r.entry_time_live}-${r.side}-${r.entry_price_live}`} maxHeight={420} empty="No trade of the two sides matched." />
      </div>
      {left > 0 && (
        <p className="dim" data-testid="pairs-left-out" style={{ fontSize: 11.5, margin: "6px 12px 10px" }}>
          {left} more matched trade{left === 1 ? " is" : "s are"} left out of this list (the ones that ended differently come first). Open the backtest to see every trade.
        </p>
      )}
    </Panel>
  );
}

function OnlyTable({ title, rows, left, testId }: { title: string; rows: OnlyRow[]; left: number; testId: string }) {
  const cols: Col<OnlyRow>[] = [
    { key: "side", label: "Side", render: (r) => <Badge kind={r.side === "LONG" ? "ok" : "bad"}>{r.side}</Badge> },
    { key: "in", label: "Entry", render: (r) => <span className="mono">{fmtUtc(r.entry_time, true)} · {fmtNum(r.entry_price, 2)}</span> },
    { key: "out", label: "Exit", render: (r) => <span className="mono">{fmtUtc(r.exit_time, true)} · {fmtNum(r.exit_price, 2)}</span> },
    { key: "kind", label: "Ended by", render: (r) => exitKindText(r.exit_kind) },
    { key: "ret", label: "Return", num: true, render: (r) => <span className={`mono ${pnlClass(r.return_pct)}`}>{fmtPct(r.return_pct, 3, true)}</span> },
  ];
  return (
    <Panel title={`${title} (${rows.length + left})`} flush>
      <div data-testid={testId}>
        <DataTable rows={rows} cols={cols} rowKey={(r) => `${r.entry_time}-${r.side}-${r.entry_price}`} maxHeight={260} empty="None." />
      </div>
      {left > 0 && (
        <p className="dim" data-testid={`${testId}-left-out`} style={{ fontSize: 11.5, margin: "6px 12px 10px" }}>
          {left} more trade{left === 1 ? " is" : "s are"} left out of this list.
        </p>
      )}
    </Panel>
  );
}

function CompareView({ id, coin }: { id: string; coin: string | null }) {
  const toast = useToast();
  const router = useRouter();
  const [working, setWorking] = useState(false);
  const view = usePoll<ComparisonView>(
    (signal) => api.get(BASE(id, coin), { signal }),
    2000,
    `${id}:${coin ?? ""}`,
    true,
    (v) => !isBusy(v.state),
  );
  const v = view.data;
  const busy = isBusy(v?.state) || working;

  const run = async () => {
    setWorking(true);
    try {
      await api.post(BASE(id, coin));
      view.reload();
    } catch (e) {
      toast.error(e, "Could not start the comparison");
    } finally {
      setWorking(false);
    }
  };
  const store = async () => {
    setWorking(true);
    try {
      await api.post(`/deployments/${seg(id)}/comparison/slippage${coin ? `?instrument_id=${encodeURIComponent(coin)}` : ""}`);
      toast.success("Stored. Realistic backtests of this coin now use these numbers.");
      view.reload();
    } catch (e) {
      toast.error(e, "Could not store the numbers");
    } finally {
      setWorking(false);
    }
  };
  const clear = async () => {
    if (!v) return;
    setWorking(true);
    try {
      await api.del(`/slippage/${encodeURIComponent(v.instrument_id)}`);
      toast.success("Cleared. Realistic backtests of this coin use the default numbers again.");
      view.reload();
    } catch (e) {
      toast.error(e, "Could not clear the numbers");
    } finally {
      setWorking(false);
    }
  };

  if (!v) {
    return view.error ? <Alert kind="bad">Could not load this deployment. It may not exist.</Alert> : <Spinner label="Loading…" />;
  }
  const report = v.state === "ready" ? v.report : undefined;
  return (
    <div className="col gap-12">
      <Panel
        title={`${v.deployment.label || v.deployment.strategy_name} · ${v.deployment.node === "mainnet" ? "Mainnet" : "Demo"} node`}
        actions={
          <div className="row gap-12">
            {v.instruments.length > 1 && (
              <select
                className="input"
                aria-label="Coin"
                value={v.instrument_id}
                onChange={(e) => router.replace(`/compare?deployment=${id}&coin=${encodeURIComponent(e.target.value)}`)}
              >
                {v.instruments.map((c) => (
                  <option key={c} value={c}>
                    {shortCoin(c)}
                  </option>
                ))}
              </select>
            )}
            <button className="btn primary" data-testid="run-comparison" disabled={busy || !v.eligible} onClick={run}>
              {v.state === "none" ? "Run comparison" : "Run again"}
            </button>
          </div>
        }
      >
        <div className="col gap-12">
          <div className="row wrap gap-12">
            <Badge kind={v.state === "ready" ? "ok" : v.state === "failed" ? "bad" : v.state === "none" ? undefined : "info"}>
              <span data-testid="comparison-state" data-state={v.state}>{STATE_LABEL[v.state]}</span>
            </Badge>
            <span className="dim" style={{ fontSize: 12 }}>
              {v.deployment.strategy_name} v{v.deployment.strategy_version} · {v.instrument_id}
            </span>
          </div>
          {!v.eligible && v.problem && <Alert kind="warn">{v.problem}</Alert>}
          {v.state === "none" && v.eligible && (
            <p className="dim" style={{ margin: 0 }}>
              This replays the deployment&apos;s strategy version over the period it ran, in Realistic mode, and sets its trades next to the live ones. It places no order and changes nothing.
            </p>
          )}
          {isBusy(v.state) && (
            <div className="col gap-4" data-testid="comparison-progress">
              <span>{v.message}</span>
              <ProgressBar value={v.backtest?.progress ?? 0} indeterminate={!v.backtest?.progress} />
            </div>
          )}
          {v.state === "failed" && <Alert kind="bad">{v.message}</Alert>}
          {v.period && (
            <span className="dim" style={{ fontSize: 12 }} data-testid="comparison-period">
              Period {fmtUtc(v.period.start, true)} to {fmtUtc(v.period.end, true)} UTC
              {v.period.limited_to_days ? ` (the last ${v.period.limited_to_days} days)` : ""}. Starting balance {fmtNum(v.period.starting_balance, 0)} USDT ({v.period.balance_source}).
              {v.backtest?.slippage_source ? ` Slippage: ${SOURCE_LABEL[v.backtest.slippage_source] ?? v.backtest.slippage_source}.` : ""}
            </span>
          )}
        </div>
      </Panel>

      {report && (
        <>
          {!report.live.available && <Alert kind="warn"><span data-testid="live-unavailable">{report.live.message}</span></Alert>}
          {report.live.available && (
            <p className="dim" style={{ margin: 0, fontSize: 12 }} data-testid="match-rule">
              A live trade is matched to the backtest trade of the same side whose entry is nearest, at most {report.tolerance.entry_s} s apart. Exits more than {report.tolerance.exit_min} minutes apart, or ended by a different kind, are marked.
            </p>
          )}
          <TotalsTable report={report} />
          {report.funding && (
            <p className="dim" style={{ margin: 0, fontSize: 12 }} data-testid="funding-counted">
              {report.funding.note}
            </p>
          )}
          {report.notes.length > 0 && (
            <Panel title="Notes">
              <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12.5 }} data-testid="notes">
                {report.notes.map((n) => (
                  <li key={n}>{n}</li>
                ))}
              </ul>
            </Panel>
          )}
          {report.live.available && (
            <>
              <PairsTable report={report} />
              <OnlyTable title="Live trades the backtest did not make" rows={report.only_live} left={report.counts.only_live_left_out} testId="only-live" />
              <OnlyTable title="Backtest trades with no live trade" rows={report.only_backtest} left={report.counts.only_backtest_left_out} testId="only-backtest" />
            </>
          )}
          {report.live.available && <SlippagePanel view={v} onStore={store} onClear={clear} busy={working} />}
          <p>
            <Link href={report.backtest_link} data-testid="open-backtest">Open the backtest result →</Link>
          </p>
        </>
      )}
    </div>
  );
}

function CompareInner() {
  const sp = useSearchParams();
  const id = uuidParam(sp.get("deployment"));
  const coin = sp.get("coin");
  const validCoin = coin && /^[A-Z0-9]{2,20}-(SPOT|LINEAR|INVERSE)\.BYBIT$/.test(coin) ? coin : null;
  return (
    <div className="page">
      <PageHead page="/deploy" word="Compare" title="Compare with backtest" sub="The live trades of a deployment next to a Realistic backtest of the same period." />
      {id ? <CompareView key={`${id}:${validCoin ?? ""}`} id={id} coin={validCoin} /> : <Alert kind="warn">Open this page from a deployment: use Compare with backtest on the Deploy page.</Alert>}
    </div>
  );
}

export default function ComparePage() {
  return (
    <Suspense fallback={null}>
      <CompareInner />
    </Suspense>
  );
}
