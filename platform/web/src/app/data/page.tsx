"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import { api, ApiError } from "@/lib/api";
import { useNow, usePoll } from "@/lib/hooks";
import { idOf, symbolOf } from "@/lib/instruments";
import { isMarkSeries, markLabel } from "@/lib/realistic";
import { storeNotices } from "@/lib/store-notice";
import { fmtAge, fmtDateTime, fmtInt, fmtUtc, isoToLocalInput, localInputToIso, timeAgo } from "@/lib/format";
import type { Catalog, CatalogBarType, DataJob, NodesResponse, Product, Recording } from "@/lib/types";
import { InstrumentPicker } from "@/components/InstrumentPicker";
import { useToast } from "@/components/Providers";
import { ResizablePanel, useElementWidth, useResizablePanel } from "@/components/ResizablePanel";
import { Alert, Badge, ConfirmDialog, DataTable, Field, PageHead, Panel, ProgressBar, Spinner, type Col } from "@/components/ui";

const FALLBACK_INTERVALS = ["1-MINUTE", "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "2-HOUR", "4-HOUR", "6-HOUR", "12-HOUR", "1-DAY"];
const ACTIVE = new Set(["queued", "running"]);

function CatalogPanel({ catalog, onUpdate, onDelete }: { catalog: Catalog | null; onUpdate: (b: CatalogBarType) => void; onDelete: (b: CatalogBarType) => void }) {
  const cols: Col<CatalogBarType>[] = [
    { key: "i", label: "Instrument", sort: (r) => r.instrument_id, render: (r) => <span className="mono" style={{ fontWeight: 600 }}>{r.instrument_id}</span> },
    {
      key: "iv",
      label: "Bar type",
      sort: (r) => r.interval,
      render: (r) => (
        <span className="mono">
          {r.interval}
          {r.aggregation_source === "INTERNAL" && <span className="dim"> · built from trades</span>}
          {isMarkSeries(r) && (
            <span className="badge info" style={{ marginLeft: 6, whiteSpace: "normal" }} data-testid="mark-series-label">
              {markLabel(r)}
            </span>
          )}
        </span>
      ),
    },
    { key: "s", label: "From (UTC)", sort: (r) => r.start, render: (r) => <span className="mono">{fmtUtc(r.start)}</span> },
    { key: "e", label: "To (UTC)", sort: (r) => r.end, render: (r) => <span className="mono">{fmtUtc(r.end)}</span> },
    { key: "r", label: "Rows", num: true, sort: (r) => r.rows, render: (r) => fmtInt(r.rows) },
    { key: "g", label: "Coverage", render: (r) => (r.segments.length > 1 ? <Badge kind="warn">{r.segments.length} segments · gaps</Badge> : <Badge kind="ok">contiguous</Badge>) },
    {
      key: "a",
      label: "",
      render: (r) =>
        r.aggregation_source === "INTERNAL" ? (
          // second candles are recorded live by the node (Settings -> Market data): Bybit offers no
          // second klines to download, and backtests only use the downloadable EXTERNAL series
          <div className="row gap-4" style={{ justifyContent: "flex-end", alignItems: "center" }}>
            <span className="dim" style={{ fontSize: 11.5 }}>recorded live</span>
            <DeleteButton r={r} onDelete={onDelete} />
          </div>
        ) : (
          <div className="row gap-4" style={{ justifyContent: "flex-end" }}>
            <button className="btn sm" onClick={() => onUpdate(r)} title="Prefill the download form to extend this series up to now">
              Update
            </button>
            {!isMarkSeries(r) && (
              <Link className="btn sm" href="/backtest">
                Backtest
              </Link>
            )}
            <DeleteButton r={r} onDelete={onDelete} />
          </div>
        ),
    },
  ];
  return (
    <Panel title="Catalog" flush actions={catalog && <span className="dim mono" style={{ fontSize: 11.5 }}>{catalog.instruments.length} instrument(s) · {catalog.bar_types.length} bar series</span>}>
      {!catalog ? (
        <div className="empty"><Spinner label="Loading catalog…" /></div>
      ) : (
        <DataTable rows={catalog.bar_types} cols={cols} rowKey={(r) => r.bar_type} initialSort={{ key: "i", dir: "asc" }} empty="The catalog is empty — download bars below." />
      )}
    </Panel>
  );
}

function DeleteButton({ r, onDelete }: { r: CatalogBarType; onDelete: (b: CatalogBarType) => void }) {
  return (
    <button className="btn sm danger" data-testid="delete-series" onClick={() => onDelete(r)} title={`Delete the ${r.interval} series of ${r.instrument_id} from the catalog`}>
      Delete
    </button>
  );
}

function DeleteSeriesDialog({ series, recording, onClose, onDeleted }: { series: CatalogBarType; recording: Recording | null; onClose: () => void; onDeleted: () => void }) {
  const toast = useToast();
  const internal = series.aggregation_source === "INTERNAL";
  // the recorder also writes some downloadable (EXTERNAL) series; /data/recording lists them
  const written = !!recording?.recorder?.bar_types?.[series.bar_type] || !!recording?.node_recording?.bar_types?.includes(series.bar_type);
  const [needsAck, setNeedsAck] = useState(internal || written);
  const [flagged, setFlagged] = useState(false);
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function go() {
    setBusy(true);
    setError(null);
    try {
      const r = await api.del<{ deleted: string; rows: number }>(`/data/catalog/${encodeURIComponent(series.bar_type)}`, needsAck ? { confirm_recorded: true } : undefined);
      toast.success(`Deleted ${series.interval} of ${series.instrument_id} (${fmtInt(r.rows)} rows)`);
      onDeleted();
    } catch (e) {
      if (e instanceof ApiError && e.code === "confirm_recorded_required") {
        setNeedsAck(true);
        setFlagged(true);
        setError("This series is being recorded live; tick the box to confirm.");
      } else {
        setFlagged(false);
        setError(e instanceof Error ? e.message : "Delete failed");
      }
      setBusy(false);
    }
  }
  return (
    <ConfirmDialog title="Delete bar series" danger confirmLabel="Delete series" busy={busy} disabled={needsAck && !ack} onClose={onClose} onConfirm={go}>
      <div className="col gap-12" data-testid="delete-dialog">
        <dl className="kv">
          <dt>Instrument</dt>
          <dd className="mono">{series.instrument_id}</dd>
          <dt>Bar type</dt>
          <dd className="mono">{series.interval}{series.aggregation_source === "INTERNAL" ? " · built from trades" : ""}</dd>
          <dt>Rows</dt>
          <dd className="mono">{fmtInt(series.rows)}</dd>
          <dt>Range (UTC)</dt>
          <dd className="mono">{fmtUtc(series.start)} → {fmtUtc(series.end)}</dd>
        </dl>
        <Alert kind="warn">
          This removes every row of this series from the catalog. Other series and the instrument definition stay. Stored backtest results and strategies are not affected.
        </Alert>
        {needsAck && (
          <>
            {internal ? (
              <Alert kind="bad">This series is recorded live. Deleting it cannot be undone by downloading; the recorder keeps recording, so it reappears from the next recorded candle.</Alert>
            ) : (
              <Alert kind="warn">This series is recorded live. It can be downloaded again from Bybit; the recorder keeps recording, so new candles reappear from the next recorded candle.</Alert>
            )}
            <label className="row" style={{ gap: 8, fontSize: 12.5 }}>
              <input type="checkbox" checked={ack} disabled={busy} onChange={(e) => setAck(e.target.checked)} />
              {internal ? "Recorded candles cannot be downloaded again; recording continues from now." : "I understand: this series is recorded live and recording continues from now."}
            </label>
          </>
        )}
        {error && !flagged && <Alert kind="bad">{error}</Alert>}
        {error && flagged && !ack && <Alert kind="warn">{error}</Alert>}
      </div>
    </ConfirmDialog>
  );
}

function RecordingPanel({ rec }: { rec: Recording | null }) {
  const nowMs = useNow(1000);
  if (!rec) return <Panel title="Live recording"><Spinner label="Loading…" /></Panel>;
  const r = rec.recorder;
  const n = rec.node_recording;
  const now = nowMs / 1000;
  const types = r ? Object.entries(r.bar_types ?? {}) : [];
  return (
    <Panel
      title="Live recording"
      actions={
        <span className="row">
          <Badge kind={n?.enabled ? "ok" : "warn"}>node: {n?.enabled ? `recording ${n.bar_spec ?? ""}` : "recording off"}</Badge>
          <Badge kind={r?.alive ? "ok" : "bad"}>recorder {r?.alive ? "alive" : "no heartbeat"}</Badge>
        </span>
      }
    >
      <div className="col gap-12">
        {!n?.enabled && (
          <Alert kind="warn">
            The node is not recording live bars. Switch recording on in <Link href="/settings">Settings</Link>, Market data. It takes effect when the node next starts.
          </Alert>
        )}
        {r?.last_error && <Alert kind="bad">Recorder error: {r.last_error}</Alert>}
        {storeNotices(r).map((n) => (
          <Alert key={n.title} kind={n.kind}>
            <div data-testid="store-notice">{n.title}</div>
            <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
              {n.lines.map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          </Alert>
        ))}
        <dl className="kv">
          <dt>Bars written</dt>
          <dd className="mono">{fmtInt(r?.bars_written_total ?? 0)}</dd>
          <dt>Last flush</dt>
          <dd className="mono">{r?.last_flush ? fmtAge(now - r.last_flush) : "—"}</dd>
          <dt>Recorder status</dt>
          <dd className="mono">{r?.ts ? fmtAge(now - r.ts) : "—"}</dd>
          <dt>Redis streams</dt>
          <dd className="mono">{rec.streams.map((s) => `${s.bar_type.replace(".BYBIT", "")} (${s.entries})`).join(", ") || "—"}</dd>
          <dt>Not stored</dt>
          <dd className="mono" title="1-second readings are live only; disabled or unsupported bar types are dropped">
            {Object.entries(r?.dropped_by_reason ?? {}).map(([k, v]) => `${k.replace(/_/g, " ")}: ${fmtInt(v)}`).join(", ") || "—"}
          </dd>
        </dl>
        {types.length > 0 && (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>Bar type</th>
                  <th className="num">Written</th>
                  <th className="num">Buffered</th>
                  <th>Last bar (UTC)</th>
                </tr>
              </thead>
              <tbody>
                {types.map(([bt, v]) => (
                  <tr key={bt}>
                    <td className="mono">{bt}</td>
                    <td className="num">{fmtInt(v.written)}</td>
                    <td className="num">{fmtInt(v.buffered)}</td>
                    <td className="mono">{fmtUtc(v.last_bar)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {rec.note && <p className="dim" style={{ margin: 0, fontSize: 11.5 }}>{rec.note}</p>}
      </div>
    </Panel>
  );
}

function DownloadForm({ intervals, preset, onStarted }: { intervals: string[]; preset: { symbol: string; interval: string; product: string; price_type?: string; nonce: number } | null; onStarted: () => void }) {
  const toast = useToast();
  const [product, setProduct] = useState("LINEAR");
  const [symbols, setSymbols] = useState<string[]>(["BTCUSDT"]);
  const [interval, setInterval_] = useState("1-MINUTE");
  const [start, setStart] = useState(() => isoToLocalInput(new Date(Date.now() - 7 * 86400e3).toISOString()));
  const [end, setEnd] = useState(() => isoToLocalInput(new Date().toISOString()));
  const [busy, setBusy] = useState(false);
  const [fullRefresh, setFullRefresh] = useState(false);
  const [lastPreset, setLastPreset] = useState(0);
  // Patch D64: an Update of a MARK series downloads the mark price series (1-MINUTE only); any change of the form turns it back to normal bars
  const [priceType, setPriceType] = useState<"LAST" | "MARK">("LAST");

  if (preset && preset.nonce !== lastPreset) {
    setLastPreset(preset.nonce);
    setProduct(preset.product);
    setSymbols([preset.symbol]);
    setInterval_(preset.interval);
    setPriceType(preset.price_type === "MARK" ? "MARK" : "LAST");
    setEnd(isoToLocalInput(new Date().toISOString()));
  }


  const problems: string[] = [];
  if (symbols.length === 0) problems.push("Add at least one symbol.");
  if (!start || !end || new Date(localInputToIso(start)) >= new Date(localInputToIso(end))) problems.push("Start must be before end.");

  async function submit() {
    setBusy(true);
    try {
      await api.post<DataJob>("/data/download", {
        symbols,
        product,
        interval,
        start: localInputToIso(start),
        end: localInputToIso(end),
        full_refresh: fullRefresh,
        ...(priceType === "MARK" ? { price_type: "MARK" } : {}),
      });
      toast.success("Download queued");
      setFullRefresh(false);
      onStarted();
    } catch (e) {
      toast.error(e, "Download rejected");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Panel title="Download bars">
      <div className="col gap-12">
        <p className="dim" style={{ margin: 0, fontSize: 12 }}>
          Public Bybit mainnet klines (no key needed), written into the Parquet catalog. Only bars missing from the catalog (edges and holes) are fetched; bars already stored are kept.
        </p>
        <div className="grid c2">
          <Field label="Product">
            <select className="select" value={product} onChange={(e) => { setProduct(e.target.value); setPriceType("LAST"); }}>
              <option value="LINEAR">LINEAR (USDT perpetual)</option>
              <option value="SPOT">SPOT</option>
              <option value="INVERSE">INVERSE</option>
            </select>
          </Field>
          <Field label="Interval">
            <select className="select" value={interval} onChange={(e) => { setInterval_(e.target.value); setPriceType("LAST"); }}>
              {intervals.map((i) => (
                <option key={i}>{i}</option>
              ))}
            </select>
          </Field>
        </div>
        <div className="field">
          <span className="lbl">{`Symbols (${symbols.length}/10)`}</span>
          <InstrumentPicker
            mode="multi"
            max={10}
            lockProduct={product as Product}
            allowCustom
            label="Symbols"
            value={symbols.map((s) => idOf(s, product as Product))}
            onChange={(ids) => {
              setSymbols(ids.map(symbolOf));
              setPriceType("LAST");
            }}
          />
          <span className="hint">Search the synchronized Bybit list, filter it, star favourites and tick several (up to 10). A symbol that is not listed can be typed and used.</span>
        </div>
        <div className="grid c2">
          <Field label="Start (UTC)">
            <input className="input mono" type="datetime-local" value={start} onChange={(e) => setStart(e.target.value)} />
          </Field>
          <Field label="End (UTC)" hint="clamped to now">
            <input className="input mono" type="datetime-local" value={end} onChange={(e) => setEnd(e.target.value)} />
          </Field>
        </div>
        <label className="row" style={{ gap: 8, fontSize: 12.5 }} title="Fetch the whole period again and merge it idempotently (slower). Normally not needed.">
          <input type="checkbox" checked={fullRefresh} onChange={(e) => setFullRefresh(e.target.checked)} />
          Re-download entire period
        </label>
        {priceType === "MARK" && (
          <Alert kind="info">
            <span data-testid="mark-download-note">This download is for the mark price series that Realistic backtests use. Changing the product, interval or symbols goes back to normal bars.</span>
          </Alert>
        )}
        {problems.length > 0 && <ul className="dim" style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
        <button className="btn primary" disabled={busy || problems.length > 0} onClick={submit} style={{ height: 36 }}>
          {busy && <span className="spinner" />}Start download
        </button>
      </div>
    </Panel>
  );
}

function JobsPanel({ jobs, onChanged }: { jobs: DataJob[]; onChanged: () => void }) {
  const toast = useToast();
  return (
    <Panel title="Download jobs" flush>
      {jobs.length === 0 ? (
        <div className="empty">No downloads yet.</div>
      ) : (
        <div className="col" style={{ gap: 0 }}>
          {jobs.slice(0, 12).map((j) => {
            const active = ACTIVE.has(j.state);
            const syms = (j.params.symbols as string[] | undefined)?.join(", ") ?? "";
            return (
              <div key={j.id} style={{ padding: "12px 14px", borderBottom: "1px solid var(--line)" }}>
                <div className="row wrap">
                  <Badge kind={j.state === "completed" ? "ok" : j.state === "failed" ? "bad" : j.state === "cancelled" ? undefined : "info"}>{j.state}</Badge>
                  <span className="mono" style={{ fontWeight: 600 }}>{syms}</span>
                  <span className="dim mono">{String(j.params.product ?? "")} {String(j.params.interval ?? "")}</span>
                  <div className="sp" />
                  <span className="dim" style={{ fontSize: 11.5 }}>{timeAgo(j.created_at)}</span>
                  {active && <button className="btn sm" onClick={() => api.post(`/data/jobs/${j.id}/cancel`).then(onChanged).catch((e) => toast.error(e, "Cancel failed"))}>Cancel</button>}
                </div>
                {active && (
                  <div style={{ marginTop: 8 }}>
                    <ProgressBar value={j.progress} indeterminate={j.progress === 0} />
                    <div className="dim mono" style={{ fontSize: 11.5, marginTop: 4 }}>{Math.round(j.progress * 100)}% · {j.message}</div>
                  </div>
                )}
                {!active && j.message && j.state !== "completed" && <div className="dim" style={{ marginTop: 6, fontSize: 12 }}>{j.message}</div>}
                {j.results && (
                  <div className="mono dim" style={{ fontSize: 11.5, marginTop: 6 }}>
                    {Object.entries(j.results).map(([sym, r]) => (
                      <div key={sym} style={{ marginBottom: 4 }}>
                        {r.no_closed_bars ? (
                          <>{sym}: no completed bar in the period yet</>
                        ) : r.already_complete ? (
                          <>{sym}: already complete — nothing to download{r.existing_bars != null ? ` (${fmtInt(r.existing_bars)} bars in period)` : ""}</>
                        ) : (
                          <>{sym}: +{fmtInt(r.bars_added)} bars ({fmtInt(r.bars_fetched)} fetched) · {fmtUtc(r.first)} → {fmtUtc(r.last)}</>
                        )}
                        {r.period && (
                          <div>
                            period {fmtUtc(r.period.start)} → {fmtUtc(r.period.end)} · {r.mode === "full_refresh" ? "full re-download" : "gaps only"} · existing {fmtInt(r.existing_bars ?? 0)} bars · missing found {fmtInt(r.missing_ranges_found ?? 0)} ranges / {fmtInt(r.missing_bars_found ?? 0)} bars
                          </div>
                        )}
                        {(r.missing_ranges ?? []).length > 0 && (
                          <div>
                            missing before download:
                            {(r.missing_ranges ?? []).slice(0, 5).map((m) => (
                              <div key={m.start}>&nbsp;&nbsp;{fmtUtc(m.start)} → {fmtUtc(m.end)} ({fmtInt(m.bars)})</div>
                            ))}
                            {(r.missing_ranges_found ?? 0) > 5 && <div>&nbsp;&nbsp;… and {fmtInt((r.missing_ranges_found ?? 0) - 5)} more ranges</div>}
                          </div>
                        )}
                        {(r.still_missing_bars ?? 0) > 0 && (
                          <div style={{ color: "var(--warn, inherit)" }}>
                            {fmtInt(r.still_missing_bars ?? 0)} bars still missing in {fmtInt(r.still_missing_ranges ?? 0)} ranges: Bybit returned no data for these ranges
                            {(r.still_missing ?? []).slice(0, 5).map((m) => (
                              <div key={m.start}>&nbsp;&nbsp;{fmtUtc(m.start)} → {fmtUtc(m.end)} ({fmtInt(m.bars)})</div>
                            ))}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
                {j.finished_at && <div className="dim" style={{ fontSize: 11, marginTop: 4 }}>finished {fmtDateTime(j.finished_at)}</div>}
              </div>
            );
          })}
        </div>
      )}
    </Panel>
  );
}

export default function DataPage() {
  const toast = useToast();
  const [gridW, gridRef] = useElementWidth();
  const side = useResizablePanel("data.form", { def: 380, min: 240, maxPx: 720, maxAbs: gridW === null ? undefined : gridW - 14 - 520 }); // the catalog keeps >= 520 px
  const cat = usePoll<Catalog>((signal) => api.get("/data/catalog", { signal }), 15000);
  const rec = usePoll<Recording>((signal) => api.get("/data/recording", { signal }), 5000);
  const nodes = usePoll<NodesResponse>((signal) => api.get("/nodes", { signal }), null);
  const jobsPoll = usePoll<{ jobs: DataJob[] }>((signal) => api.get("/data/jobs", { signal }), 1500);
  const jobs = useMemo(() => [...(jobsPoll.data?.jobs ?? [])].sort((a, b) => b.created_at - a.created_at), [jobsPoll.data]);
  const anyActive = jobs.some((j) => ACTIVE.has(j.state));
  const [preset, setPreset] = useState<{ symbol: string; interval: string; product: string; price_type?: string; nonce: number } | null>(null);
  const [deleting, setDeleting] = useState<CatalogBarType | null>(null);

  // refresh the catalog when a download finishes
  const finishedKey = jobs.filter((j) => j.state === "completed").map((j) => j.id).join(",");
  const reloadCat = cat.reload;
  useEffect(() => {
    if (finishedKey) reloadCat();
  }, [finishedKey, reloadCat]);
  useEffect(() => {
    if (cat.error) toast.error(cat.error, "Catalog");
  }, [cat.error, toast]);

  return (
    <div className="page">
      {deleting && (
        <DeleteSeriesDialog
          series={deleting}
          recording={rec.data}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            setDeleting(null);
            cat.reload();
          }}
        />
      )}
      <PageHead page="/data" title="Data" sub="The Parquet catalog feeding the backtester: historical klines downloaded from Bybit plus bars recorded live by the node.">
        {anyActive && <Badge kind="info"><span className="spinner" /> download running</Badge>}
      </PageHead>
      <div className="grid sidebar" ref={gridRef} style={{ ["--sidebar-w" as string]: `${side.width}px` }}>
        <ResizablePanel panel={side} edge="right" gap label="download form">
        <div className="col gap-12">
          <DownloadForm
            intervals={nodes.data?.intervals ?? FALLBACK_INTERVALS}
            preset={preset}
            onStarted={() => {
              jobsPoll.reload();
            }}
          />
        </div>
        </ResizablePanel>
        <div className="col gap-12" style={{ minWidth: 0 }}>
          <CatalogPanel
            catalog={cat.data}
            onDelete={setDeleting}
            onUpdate={(b) => {
              const [symbol, product] = b.instrument_id.split(".")[0].split("-");
              setPreset({ symbol, product: product || "LINEAR", interval: b.interval, ...(isMarkSeries(b) ? { price_type: "MARK" } : {}), nonce: Date.now() });
              window.scrollTo({ top: 0, behavior: "smooth" });
            }}
          />
          <RecordingPanel rec={rec.data} />
          <JobsPanel jobs={jobs} onChanged={jobsPoll.reload} />
        </div>
      </div>
    </div>
  );
}
