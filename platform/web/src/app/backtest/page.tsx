"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, api } from "@/lib/api";
import { REMOVED_BACKTEST_NOTE } from "@/lib/storage-cleanup";
import { usePoll } from "@/lib/hooks";
import { seg, uuidParam, versionParam } from "@/lib/ids";
import {
  fmtDateTime,
  fmtInt,
  fmtNum,
  fmtPct,
  fmtSigned,
  fmtUtc,
  isoToLocalInput,
  localInputToIso,
  pnlClass,
  splitInstrument,
} from "@/lib/format";
import type { BacktestJob, BacktestResult, BySide, Catalog, CatalogBarType, CompileResult, EquityPoint, ForecastInfo, Graph, InputSpec, PreflightOtherCoins, SizingWarning, Strategy, Summary, Version, VersionRow } from "@/lib/types";
import { deadBlocks, pruneBlocks, pruneNote, warmupChange, type DeadBlock } from "@/lib/deadblocks";
import { collectInputs, initialInputTexts } from "@/lib/inputs";
import { TRACE_DEFAULT_BARS, TRACE_MAX_BARS, parseSnapshotBars, traceBody } from "@/lib/exportfile";
import { InputParams } from "@/components/InputParams";
import { useToast } from "@/components/Providers";
import { Alert, Badge, ConfirmDialog, DataTable, Field, PageHead, Panel, ProgressBar, Spinner, type Col } from "@/components/ui";
import { BacktestResults } from "@/components/backtest/Results";
import { FeedRefusalPanel, ForecastRefusalPanel, SizingWarnings } from "@/components/backtest/SizingNotices";
import { feedRefusal, feedsOf, overrideNote, phaseText, phasesFor, preflightCoinsText, type FeedRefusal } from "@/lib/feeds";
import { MAX_REALISTIC_DAYS, lastDaysStart, periodProblem, DEFAULT_FUNDING, DEFAULT_LIMIT_FILL, DEFAULT_MODE, DEFAULT_SLIPPAGE_TEXTS, MODE_LABEL, SLIPPAGE_FIELDS, checkSlippage, downloadingLabel, modeFields, modeOf, type BacktestMode, type LimitFill, type SlippageTexts } from "@/lib/realistic";
import { RealisticOptions } from "@/components/RealisticOptions";
import { useMeasuredSlippage } from "@/lib/use-measured-slippage";
import { measuredNote } from "@/lib/comparison";
import { actionableWarnings, forecastRefusal, forecastingLabel, isForecastInfo, type ForecastRefusal } from "@/lib/forecast";
import { DeadBlocksDialog } from "@/components/backtest/DeadBlocksDialog";
import { DownloadProgressBar, MissingDataPanel, coverageDeps, type DownloadProgress } from "@/components/backtest/MissingData";
import { downloadAndWait, shouldAutoDownload, type CoverageBody, type CoverageReport } from "@/lib/coverage";
import { CompareChart, type CompareSeries } from "@/components/charts";
import { ResizablePanel, useElementWidth, useResizablePanel } from "@/components/ResizablePanel";
import { isBacktestSeries, isSecondInterval } from "@/lib/seconds";
import { KPI_ROWS, SIDE_LABEL } from "@/lib/sidekpis";

const TERMINAL = new Set(["completed", "failed", "timeout", "cancelled"]);
const COLORS = ["#f7a823", "#5eaaff", "#c58cff", "#b8e65c", "#ff5d73", "#e8ebf0"];
// Patch 2.5: shown (and blocking) when the strategy reads live trades; the API refuses the run with the same text
const PRECISE_POC_MESSAGE = "Precise POC needs live trades; use Rolling or Session for backtests";

interface FormState {
  source: "strategy" | "custom";
  strategyId: string;
  version: string;
  code: string;
  instrument: string;
  interval: string;
  start: string;
  end: string;
  balance: string;
  leverage: string;
  maker: string;
  taker: string;
  slip: string;
  seed: string;
  maxNotional: string;
  maxQty: string;
  timeout: string;
  name: string;
  /** Patch 2.9: bars before each trade in the block snapshots, and the full trace switch */
  snapBars: string;
  fullTrace: boolean;
  /** Patch D64: Realistic (the page default) or Fast, and the three slippage fields in basis points (Realistic only) */
  mode: BacktestMode;
  bps: SlippageTexts;
  /** Patch D66 (Realistic only): count funding payments, and how a resting limit order fills */
  funding: boolean;
  limitFill: LimitFill;
}

const DEFAULTS: FormState = {
  source: "strategy",
  strategyId: "",
  version: "",
  code: "",
  instrument: "",
  interval: "",
  start: "",
  end: "",
  balance: "10000",
  leverage: "1",
  maker: "0.0002",
  taker: "0.00055",
  slip: "0",
  seed: "42",
  maxNotional: "",
  maxQty: "",
  timeout: "900",
  name: "",
  snapBars: String(TRACE_DEFAULT_BARS),
  fullTrace: false,
  mode: DEFAULT_MODE,
  bps: DEFAULT_SLIPPAGE_TEXTS,
  funding: DEFAULT_FUNDING,
  limitFill: DEFAULT_LIMIT_FILL,
};

function ceilMinute(iso: string): string {
  const d = new Date(iso);
  if (d.getUTCSeconds() > 0 || d.getUTCMilliseconds() > 0) d.setUTCMinutes(d.getUTCMinutes() + 1, 0, 0);
  return isoToLocalInput(d.toISOString());
}

function initForm(catalog: Catalog, initial: Partial<FormState>): FormState {
  const base: FormState = { ...DEFAULTS, ...initial };
  const linear = catalog.bar_types.filter((b) => splitInstrument(b.instrument_id)[1] === "LINEAR" && isBacktestSeries(b));
  const insts = [...new Set(linear.map((b) => b.instrument_id))].sort();
  if (insts.length === 0) return base;
  const first = insts.includes("BTCUSDT-LINEAR.BYBIT") ? "BTCUSDT-LINEAR.BYBIT" : insts[0];
  const opts = linear.filter((b) => b.instrument_id === first);
  const bt = opts.find((b) => b.interval === "1-MINUTE") ?? opts[0];
  return { ...base, instrument: first, interval: bt.interval, start: ceilMinute(bt.start), end: isoToLocalInput(bt.end) };
}

function Form({ catalog, strategies, initial, onSubmitted }: { catalog: Catalog; strategies: Strategy[]; initial: Partial<FormState>; onSubmitted: (job: BacktestJob) => void }) {
  const toast = useToast();
  const [f, setF] = useState<FormState>(() => initForm(catalog, initial));
  const [versions, setVersions] = useState<VersionRow[]>([]);
  const [busy, setBusy] = useState(false);
  const [showAdv, setShowAdv] = useState(false);
  // pre-flight order-size warnings awaiting the user's "Run anyway" (non-blocking)
  const [pending, setPending] = useState<SizingWarning[] | null>(null);
  // Patch 5.3: the Kronos forecast summary of that pre-flight, and a refusal (too many forecasts / forecaster unavailable)
  const [pendingForecast, setPendingForecast] = useState<ForecastInfo | null>(null);
  const [refusal, setRefusal] = useState<ForecastRefusal | null>(null);
  // Patch D45: the refusals about the strategy's other coins (data missing, instrument conflict, too many bars), the other coins of the
  // chosen version and the pre-flight's other-coins line
  const [feedRef, setFeedRef] = useState<FeedRefusal | null>(null);
  const [otherCoins, setOtherCoins] = useState<string[]>([]);
  const [pendingCoins, setPendingCoins] = useState<string | null>(null);
  // Patch 6.1b: blocks of the chosen version that feed no action, awaiting the user's decision (never blocks the run)
  const [deadAsk, setDeadAsk] = useState<{ blocks: DeadBlock[]; graph: Graph; warmup: { from: number; to: number } | null; skipPreflight: boolean; skipCoverage: boolean } | null>(null);
  const [deadBusy, setDeadBusy] = useState(false);
  const deadHandled = useRef(""); // "strategy:version" the user already decided about for this run
  // Patch 2.4d-2: series the catalog lacks (waiting for the user's decision) and the running download
  const [missing, setMissing] = useState<CoverageReport | null>(null);
  const [dl, setDl] = useState<{ report: CoverageReport; progress: DownloadProgress } | null>(null);
  // Patch 2.1: the strategy's input parameters (declared by the compiled version) and what the user typed
  const [inputSpecs, setInputSpecs] = useState<InputSpec[]>([]);
  const [inputTexts, setInputTexts] = useState<Record<string, string>>({});
  // Patch 2.5: the chosen version reads live trades (Volume Profile POC, Precise mode): no backtests
  const [liveOnly, setLiveOnly] = useState(false);
  // Patch D65: the slippage measured from live trades of the chosen coin (a stored setting), and whether the user typed over it
  const bpsTouched = useRef(false);
  const set = (p: Partial<FormState>) => {
    setPending(null);
    setPendingForecast(null);
    setRefusal(null);
    setFeedRef(null);
    setMissing(null);
    setF((cur) => ({ ...cur, ...p }));
  };

  // Patch D65: a coin with measured slippage opens with its numbers (until the user types his own)
  const measured = useMeasuredSlippage(f.instrument, true, () => bpsTouched.current, (texts) => setF((cur) => ({ ...cur, bps: texts })));

  // downloaded (EXTERNAL) series plus the recorded 5/10/15/30-second candles (Patch 1.1b); other INTERNAL series stay hidden
  const linear = useMemo(() => catalog.bar_types.filter((b) => splitInstrument(b.instrument_id)[1] === "LINEAR" && isBacktestSeries(b)), [catalog]);
  const instruments = useMemo(() => [...new Set(linear.map((b) => b.instrument_id))].sort(), [linear]);
  const intervalsFor = (inst: string) => linear.filter((b) => b.instrument_id === inst);
  const coverage: CatalogBarType | undefined = linear.find((b) => b.instrument_id === f.instrument && b.interval === f.interval);
  // list every strategy: the current draft may not compile while older versions do
  const compiled = strategies;
  const latestStrategy = useRef(initial.strategyId ?? "");

  function pickMarket(inst: string, interval?: string, keepRange = false) {
    const opts = intervalsFor(inst);
    const bt = opts.find((b) => b.interval === interval) ?? opts[0];
    if (!bt) {
      set({ instrument: inst, interval: interval ?? "" });
      return;
    }
    set({
      instrument: inst,
      interval: bt.interval,
      ...(keepRange ? {} : { start: ceilMinute(bt.start), end: isoToLocalInput(bt.end) }),
    });
  }

  function pickStrategy(id: string, version?: string) {
    latestStrategy.current = id;
    set({ strategyId: id, version: "" });
    setVersions([]);
    setInputSpecs([]);
    setLiveOnly(false);
    setOtherCoins([]);
    if (id) void loadStrategy(id, version);
  }

  async function loadStrategy(id: string, version?: string) {
    try {
      const list = await api.get<{ versions: VersionRow[] }>(`/strategies/${seg(id)}/versions`);
      if (latestStrategy.current !== id) return; // the user picked another strategy meanwhile
      const ok = list.versions.filter((v) => v.compile_ok).sort((a, b) => b.version - a.version);
      setVersions(ok);
      const chosen = version && ok.some((v) => String(v.version) === version) ? version : ok[0] ? String(ok[0].version) : "";
      set({ strategyId: id, version: chosen });
      if (chosen) await applyVersionMarket(id, chosen);
    } catch (e) {
      toast.error(e, "Could not load versions");
    }
  }

  async function applyVersionMarket(id: string, v: string) {
    try {
      const ver = await api.get<Version>(`/strategies/${seg(id)}/versions/${seg(v)}`);
      const specs = ver.info?.inputs ?? [];
      setInputSpecs(specs);
      setLiveOnly(Boolean(ver.info?.precise_poc));
      setOtherCoins(feedsOf(ver.info?.feeds).map((x) => x.instrument_id));
      setInputTexts(initialInputTexts(specs));
      const inst = ver.info?.instrument_id;
      if (inst && instruments.includes(inst)) {
        pickMarket(inst, ver.info?.interval);
        const wanted = ver.info?.interval;
        if (isSecondInterval(wanted) && !intervalsFor(inst).some((b) => b.interval === wanted))
          toast.info(`No recorded ${wanted} candles for ${inst}: second candles are recorded by the node (Settings → Market data), not downloaded. Pick a recorded bar type below.`);
      } else if (inst) toast.info(`${inst} has no downloadable LINEAR data in the catalog — pick another instrument below or download it first.`);
    } catch {
      /* optional */
    }
  }

  // preselect strategy from the URL
  useEffect(() => {
    if (initial.strategyId) void loadStrategy(initial.strategyId, initial.version);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const startIso = f.start ? localInputToIso(f.start) : "";
  const endIso = f.end ? localInputToIso(f.end) : "";
  const problems: string[] = [];
  if (f.source === "strategy" && !f.strategyId) problems.push("Choose a strategy.");
  if (f.source === "strategy" && f.strategyId && !f.version) problems.push("This strategy has no compiled version.");
  if (f.source === "custom" && f.code.trim().length < 20) problems.push("Paste the strategy code.");
  if (f.source === "strategy" && liveOnly) problems.push(PRECISE_POC_MESSAGE);
  if (!coverage) problems.push("Pick an instrument and bar type that exist in the catalog.");
  if (coverage && startIso && endIso) {
    if (new Date(startIso) >= new Date(endIso)) problems.push("Start must be before end.");
    if (new Date(startIso) < new Date(coverage.start)) problems.push(`Start is before the catalog coverage (${fmtUtc(coverage.start)}).`);
    if (new Date(endIso) > new Date(coverage.end)) problems.push(`End is after the catalog coverage (${fmtUtc(coverage.end)}).`);
  }
  const inputsNow = f.source === "strategy" ? collectInputs(inputSpecs, inputTexts) : { values: {}, errors: {} };
  if (inputsNow.values === null) problems.push("Fix the input parameters (red fields).");
  const num = (s: string) => Number(s);
  const snapBars = parseSnapshotBars(f.snapBars);
  if (f.source === "strategy" && snapBars === null) problems.push(`Bars before each trade must be a whole number from 0 to ${TRACE_MAX_BARS}.`);
  const slipCheck = checkSlippage(f.bps);
  if (f.mode === "realistic") for (const fld of SLIPPAGE_FIELDS) if (slipCheck.errors[fld.key]) problems.push(slipCheck.errors[fld.key] as string);
  const tooLong = f.mode === "realistic" && startIso && endIso ? periodProblem(f.mode, startIso, endIso) : null;
  if (tooLong) problems.push(tooLong);
  if (!(num(f.balance) >= 10)) problems.push("Starting balance must be ≥ 10.");
  if (!(num(f.leverage) >= 1 && num(f.leverage) <= 100)) problems.push("Leverage must be 1–100.");
  for (const [k, label] of [["maker", "Maker fee"], ["taker", "Taker fee"]] as const) {
    const v = num(f[k]);
    if (!(v >= 0 && v <= 0.01)) problems.push(`${label} must be between 0 and 0.01 (1 %).`);
  }

  async function fetchMissing(cov: CoverageReport, body: CoverageBody) {
    setDl({ report: cov, progress: { fraction: 0, text: "starting" } });
    try {
      const out = await downloadAndWait(coverageDeps, body, (fraction, text) => setDl({ report: cov, progress: { fraction, text } }));
      if (!out.ok) toast.info(`Download did not finish (${out.message}); running with the data that exists.`);
    } finally {
      setDl(null);
    }
  }

  async function submit(skipPreflight = false, skipCoverage = false, version = f.version) {
    setBusy(true);
    setPending(null);
    setPendingForecast(null);
    setPendingCoins(null);
    setRefusal(null);
    setFeedRef(null);
    setMissing(null);
    try {
      if (f.source === "strategy" && f.strategyId && version && deadHandled.current !== `${f.strategyId}:${version}`) {
        // Patch 6.1b: blocks that feed no action are ignored by the run: say so first. A failing lookup never blocks.
        const ver = await api.get<Version>(`/strategies/${seg(f.strategyId)}/versions/${seg(version)}`).catch(() => null);
        // the list comes from a fresh compile (the stored warnings may be older than the compiler); if it fails, the stored ones
        const fresh = ver ? await api.post<CompileResult>("/compile", { graph: ver.graph, include_code: false }).catch(() => null) : null;
        const freshOk = fresh?.ok ? fresh : null;
        const blocks = ver ? deadBlocks(ver.graph, freshOk ? freshOk.warnings : ver.warnings) : [];
        if (ver && blocks.length > 0) {
          let warmup = null;
          if (freshOk) {
            const pruned = await api.post<CompileResult>("/compile", { graph: pruneBlocks(ver.graph, blocks.map((b) => b.id)), include_code: false }).catch(() => null);
            if (pruned?.ok) warmup = warmupChange(freshOk.info, pruned.info);
          }
          setDeadAsk({ blocks, graph: ver.graph, warmup, skipPreflight, skipCoverage });
          return;
        }
      }
      const body: Record<string, unknown> = {
        source: f.source,
        instrument_id: f.instrument,
        interval: f.interval,
        start: startIso,
        end: endIso,
        starting_balance: num(f.balance),
        leverage: num(f.leverage),
        maker_fee: num(f.maker),
        taker_fee: num(f.taker),
        // Realistic: the slippage comes from the three basis point fields, so the probability control is not used
        fill_model: { prob_slippage: f.mode === "realistic" ? 0 : num(f.slip) || 0, prob_fill_on_limit: 1.0, random_seed: Math.trunc(num(f.seed)) || 0 },
        timeout_secs: Math.trunc(num(f.timeout)) || 900,
        // Patch D65: always the numbers shown; the API labels them `measured` when they are the coin's stored ones
        ...(modeFields(f.mode, f.bps, { funding: f.funding, limitFill: f.limitFill }) ?? { mode: f.mode }),
      };
      if (f.name.trim()) body.name = f.name.trim();
      if (f.source === "strategy") {
        body.strategy_id = f.strategyId;
        body.version = Number(version);
        if (inputSpecs.length > 0 && inputsNow.values) body.inputs = inputsNow.values;
      } else body.code = f.code;
      const options: Record<string, number> = {};
      if (f.maxNotional.trim()) options.max_order_notional = num(f.maxNotional);
      if (f.maxQty.trim()) options.max_position_qty = num(f.maxQty);
      if (Object.keys(options).length) body.options = options;
      if (!skipCoverage && f.source === "strategy") {
        // Patch 2.4d-2: the series this run needs (the base interval for the range, the longer timeframes'
        // warm-up klines). A failing check never blocks the run; a small gap is downloaded first, a large one asks.
        const covBody: CoverageBody = {
          purpose: "backtest",
          strategy_id: f.strategyId,
          version: Number(version),
          instrument_id: f.instrument,
          interval: f.interval,
          start: startIso,
          end: endIso,
        };
        const cov = await api.post<CoverageReport>("/coverage/check", covBody).catch(() => null);
        if (cov && cov.missing_total_bars > 0) {
          if (!shouldAutoDownload(cov)) {
            setMissing(cov);
            return;
          }
          await fetchMissing(cov, covBody);
        }
      }
      if (f.source === "strategy" && snapBars !== null) {
        const trace = traceBody(snapBars, f.fullTrace);
        if (trace) body.trace = trace;
      }
      if (!skipPreflight && f.source === "strategy") {
        // a failing pre-flight never blocks the run, except the two Kronos refusals (Patch 5.3), which are shown and stop it
        let refused: ForecastRefusal | null = null;
        let feedRefused: FeedRefusal | null = null;
        const pre = await api.post<{ warnings: SizingWarning[]; forecast?: unknown; other_coins?: PreflightOtherCoins }>("/backtests/preflight", body).catch((e: unknown) => {
          refused = forecastRefusal(e);
          feedRefused = feedRefusal(e);
          return null;
        });
        if (refused) {
          setRefusal(refused);
          return;
        }
        if (feedRefused) {
          setFeedRef(feedRefused);
          return;
        }
        // only actionable warnings hold the run back ("could not check" notices never do)
        const actionable = pre ? actionableWarnings(pre.warnings) : [];
        if (pre && actionable.length > 0) {
          setPending(pre.warnings);
          setPendingForecast(isForecastInfo(pre.forecast) ? pre.forecast : null);
          setPendingCoins(preflightCoinsText(pre.other_coins));
          return;
        }
      }
      const job = await api.post<BacktestJob>("/backtests", body);
      deadHandled.current = "";
      onSubmitted(job);
    } catch (e) {
      const refused = forecastRefusal(e);
      const feedRefused = feedRefusal(e);
      if (refused) setRefusal(refused);
      else if (feedRefused) setFeedRef(feedRefused);
      else toast.error(e, "Backtest rejected");
    } finally {
      setBusy(false);
    }
  }

  // Patch 6.1b: "Run anyway" is today's behaviour
  function deadRunAnyway() {
    const ask = deadAsk;
    if (!ask) return;
    deadHandled.current = `${f.strategyId}:${f.version}`;
    setDeadAsk(null);
    void submit(ask.skipPreflight, ask.skipCoverage);
  }

  // Patch 6.1b: save a copy of the version without those blocks (a new version; the old one stays), then run it
  async function deadRemoveAndRun() {
    const ask = deadAsk;
    if (!ask) return;
    setDeadBusy(true);
    try {
      const res = await api.put<{ version: Version | null }>(`/strategies/${seg(f.strategyId)}`, {
        graph: pruneBlocks(ask.graph, ask.blocks.map((b) => b.id)),
        note: pruneNote(ask.blocks),
      });
      const created = res.version;
      if (!created || !created.compile_ok) {
        toast.error(new Error("the strategy without those blocks does not compile"), "Could not remove the blocks");
        return;
      }
      const list = await api.get<{ versions: VersionRow[] }>(`/strategies/${seg(f.strategyId)}/versions`).catch(() => null);
      if (list) setVersions(list.versions.filter((v) => v.compile_ok).sort((a, b) => b.version - a.version));
      const next = String(created.version);
      set({ version: next });
      deadHandled.current = `${f.strategyId}:${next}`;
      setDeadAsk(null);
      await submit(ask.skipPreflight, ask.skipCoverage, next);
    } catch (e) {
      toast.error(e, "Could not remove the blocks");
    } finally {
      setDeadBusy(false);
    }
  }

  const presets = coverage
    ? [
        { label: "Full range", from: coverage.start, to: coverage.end },
        { label: "Last 7 d", from: new Date(new Date(coverage.end).getTime() - 7 * 86400e3).toISOString(), to: coverage.end },
        { label: "Last 24 h", from: new Date(new Date(coverage.end).getTime() - 86400e3).toISOString(), to: coverage.end },
        ...(f.mode === "realistic" ? [{ label: `Last ${MAX_REALISTIC_DAYS} days`, from: lastDaysStart(coverage.end, MAX_REALISTIC_DAYS, coverage.start), to: coverage.end }] : []),
      ]
    : [];

  return (
    <Panel title="New backtest">
      <div className="col gap-12">
        <div className="seg" role="group" aria-label="Source">
          <button className={f.source === "strategy" ? "on" : ""} onClick={() => set({ source: "strategy" })}>
            Strategy graph
          </button>
          <button className={f.source === "custom" ? "on" : ""} onClick={() => set({ source: "custom" })}>
            Custom code
          </button>
        </div>

        {f.source === "strategy" ? (
          <div className="grid c2" style={{ gridTemplateColumns: "1fr 110px" }}>
            <Field label="Strategy">
              <select className="select" value={f.strategyId} onChange={(e) => pickStrategy(e.target.value)}>
                <option value="">— choose —</option>
                {compiled.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                    {s.compile_ok ? "" : " (current draft has errors)"}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Version">
              <select
                className="select"
                value={f.version}
                onChange={(e) => {
                  set({ version: e.target.value });
                  void applyVersionMarket(f.strategyId, e.target.value);
                }}
              >
                {versions.map((v) => (
                  <option key={v.version} value={v.version}>
                    v{v.version}
                  </option>
                ))}
              </select>
            </Field>
          </div>
        ) : (
          <div className="col" style={{ gap: 6 }}>
            <Alert kind="warn">
              <b>Sandbox backtest only — not deployable.</b> Code runs in the network-less backtest sandbox after static safety checks.
            </Alert>
            <Field label="Strategy module" hint="Defines create_strategy(instrument_id, bar_type, options).">
              <textarea className="textarea mono" rows={8} spellCheck={false} value={f.code} onChange={(e) => set({ code: e.target.value })} placeholder="# paste a strategy module" />
            </Field>
          </div>
        )}

        {f.source === "strategy" && inputSpecs.length > 0 && (
          <InputParams
            specs={inputSpecs}
            texts={inputTexts}
            what="backtest"
            onChange={(name, text) => {
              setPending(null);
              setInputTexts((cur) => ({ ...cur, [name]: text }));
            }}
          />
        )}

        <div className="grid fit" style={{ ["--min" as string]: "170px" }}>
          <Field label="Instrument (LINEAR in catalog)">
            <select className="select" value={f.instrument} onChange={(e) => pickMarket(e.target.value, f.interval)}>
              {instruments.length === 0 && <option value="">— catalog is empty —</option>}
              {instruments.map((i) => (
                <option key={i} value={i}>
                  {i}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Bar type">
            <select className="select" value={f.interval} onChange={(e) => pickMarket(f.instrument, e.target.value)}>
              {intervalsFor(f.instrument).map((b) => (
                <option key={b.bar_type} value={b.interval}>
                  {b.interval} · {fmtInt(b.rows)} bars
                </option>
              ))}
            </select>
          </Field>
        </div>
        {f.source === "strategy" && overrideNote(otherCoins) && (
          <span className="hint dim" style={{ fontSize: 11.5 }} data-testid="override-note">
            {overrideNote(otherCoins)}
          </span>
        )}
        {instruments.length === 0 && (
          <Alert kind="warn">
            No LINEAR data in the catalog yet. <Link href="/data">Download bars first</Link>.
          </Alert>
        )}
        {f.strategyId && coverage === undefined && f.instrument && <Alert kind="warn">No bars for this strategy&apos;s bar type — download them on the Data page.</Alert>}
        {coverage && isSecondInterval(coverage.interval) && (
          <Alert kind="info">
            <span data-testid="second-series-note">
              {coverage.interval} candles are recorded live by the node (built from trades) and kept for a limited time, so a backtest can only use the range below. They cannot be downloaded.
            </span>
          </Alert>
        )}

        <div className="grid fit" style={{ ["--min" as string]: "190px" }}>
          <Field label="Start (UTC)">
            <input className="input mono" type="datetime-local" value={f.start} min={coverage ? ceilMinute(coverage.start) : undefined} max={coverage ? isoToLocalInput(coverage.end) : undefined} onChange={(e) => set({ start: e.target.value })} />
          </Field>
          <Field label="End (UTC)">
            <input className="input mono" type="datetime-local" value={f.end} min={coverage ? ceilMinute(coverage.start) : undefined} max={coverage ? isoToLocalInput(coverage.end) : undefined} onChange={(e) => set({ end: e.target.value })} />
          </Field>
        </div>
        {coverage && (
          <div className="col" style={{ gap: 4 }}>
            <div className="row wrap">
              {presets.map((p) => (
                <button key={p.label} className="btn sm" onClick={() => set({ start: ceilMinute(p.from), end: isoToLocalInput(p.to) })}>
                  {p.label}
                </button>
              ))}
            </div>
            <span className="hint dim" style={{ fontSize: 11.5 }}>
              Catalog covers {fmtUtc(coverage.start)} → {fmtUtc(coverage.end)} UTC
              {coverage.segments.length > 1 && <b className="neg"> · {coverage.segments.length} segments (gaps inside)</b>}
            </span>
          </div>
        )}

        <RealisticOptions
          label="Fill mode"
          modes={["realistic", "fast"]}
          mode={f.mode}
          onMode={(m) => set({ mode: m })}
          bps={f.bps}
          onBps={(next) => {
            bpsTouched.current = true;
            set({ bps: next });
          }}
          errors={slipCheck.errors}
          funding={f.funding}
          onFunding={(on) => set({ funding: on })}
          limitFill={f.limitFill}
          onLimitFill={(v) => set({ limitFill: v })}
          note={measuredNote(measured, f.bps)}
        />

        <div className="grid c2">
          <Field label="Starting balance (USDT)">
            <input className="input mono" inputMode="decimal" value={f.balance} onChange={(e) => set({ balance: e.target.value })} />
          </Field>
          <Field label="Leverage" hint="also multiplies “% of equity” position sizing (fixed quantities are unchanged)">
            <input className="input mono" inputMode="decimal" value={f.leverage} onChange={(e) => set({ leverage: e.target.value })} />
          </Field>
          <Field label="Maker fee" hint="fraction, 0.0002 = 0.02 %">
            <input className="input mono" inputMode="decimal" value={f.maker} onChange={(e) => set({ maker: e.target.value })} />
          </Field>
          <Field label="Taker fee" hint="0.00055 = 0.055 %">
            <input className="input mono" inputMode="decimal" value={f.taker} onChange={(e) => set({ taker: e.target.value })} />
          </Field>
        </div>

        <button className="btn ghost sm" style={{ alignSelf: "flex-start" }} onClick={() => setShowAdv(!showAdv)}>
          {showAdv ? "▾" : "▸"} Fill model &amp; limits
        </button>
        {showAdv && (
          <div className="grid c2">
            {f.mode === "fast" && (
              <Field label="Slippage probability" hint="0–1 (0 = fills at the bar close)">
                <input className="input mono" inputMode="decimal" value={f.slip} onChange={(e) => set({ slip: e.target.value })} />
              </Field>
            )}
            <Field label="Random seed">
              <input className="input mono" inputMode="numeric" value={f.seed} onChange={(e) => set({ seed: e.target.value })} />
            </Field>
            <Field label="Max order notional" hint="optional, USDT">
              <input className="input mono" inputMode="decimal" value={f.maxNotional} onChange={(e) => set({ maxNotional: e.target.value })} />
            </Field>
            <Field label="Max position qty" hint="optional, base units">
              <input className="input mono" inputMode="decimal" value={f.maxQty} onChange={(e) => set({ maxQty: e.target.value })} />
            </Field>
            <Field label="Time limit (s)" hint="10–3600">
              <input className="input mono" inputMode="numeric" value={f.timeout} onChange={(e) => set({ timeout: e.target.value })} />
            </Field>
            <Field label="Label (optional)">
              <input className="input" value={f.name} maxLength={80} onChange={(e) => set({ name: e.target.value })} />
            </Field>
          </div>
        )}

        {f.source === "strategy" && (
          <fieldset className="col" style={{ border: 0, padding: 0, margin: 0, gap: 6 }} data-testid="trace-options">
            <Field label="Bars before each trade in the block snapshots" hint={`0–${TRACE_MAX_BARS}; the value of every block on the bar of each order and on this many bars before it is always recorded`}>
              <input
                className="input mono"
                inputMode="numeric"
                aria-label="Bars before each trade in the block snapshots"
                aria-invalid={snapBars === null}
                value={f.snapBars}
                onChange={(e) => set({ snapBars: e.target.value })}
              />
            </Field>
            <label className="row" style={{ gap: 8, fontSize: 13 }}>
              <input type="checkbox" checked={f.fullTrace} onChange={(e) => set({ fullTrace: e.target.checked })} />
              <span>Record every block on every bar (full trace)</span>
            </label>
            <span className="dim" style={{ fontSize: 11.5 }}>
              Snapshots add roughly 1–3 MB for a typical run. The full trace stores every bar (about 0.2 KB per bar for a small graph) and stops at about 200,000 bars or
              12 MB, whichever comes first; the file then says it was cut. Both go into “Download results (JSON)” and are not shown on this page.
            </span>
          </fieldset>
        )}

        {problems.length > 0 && (
          <ul className="dim" style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>
            {problems.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        )}
        {deadAsk && <DeadBlocksDialog blocks={deadAsk.blocks} warmup={deadAsk.warmup} busy={deadBusy} onRemoveAndRun={() => void deadRemoveAndRun()} onRunAnyway={deadRunAnyway} onCancel={() => setDeadAsk(null)} />}
        {pending && <SizingWarnings warnings={pending} forecast={pendingForecast} otherCoins={pendingCoins} busy={busy} onRunAnyway={() => submit(true, true)} onCancel={() => { setPending(null); setPendingForecast(null); setPendingCoins(null); }} />}
        {refusal && <ForecastRefusalPanel refusal={refusal} onDismiss={() => setRefusal(null)} />}
        {feedRef && <FeedRefusalPanel refusal={feedRef} onDismiss={() => setFeedRef(null)} />}
        {dl && <DownloadProgressBar report={dl.report} progress={dl.progress} />}
        {missing && (
          <MissingDataPanel
            report={missing}
            busy={busy}
            onDownload={() => {
              const body: CoverageBody = {
                purpose: "backtest",
                strategy_id: f.strategyId,
                version: Number(f.version),
                instrument_id: f.instrument,
                interval: f.interval,
                start: startIso,
                end: endIso,
              };
              setMissing(null);
              setBusy(true);
              void fetchMissing(missing, body).then(() => submit(false, true), () => setBusy(false));
            }}
            onSkip={() => void submit(false, true)}
            onCancel={() => setMissing(null)}
          />
        )}
        <button className="btn primary" style={{ height: 38 }} disabled={busy || problems.length > 0} onClick={() => submit()}>
          {busy && <span className="spinner" />}Run backtest
        </button>
      </div>
    </Panel>
  );
}

function JobProgress({ job, onCancel }: { job: BacktestJob; onCancel: () => void }) {
  // Patch 5.3: a job that precomputes Kronos forecasts has one more phase (its progress is the share of forecasts done)
  // forecasting comes first: queued, starting, loading data and running all happen after it; Patch D45: loading the other coins comes after loading_data
  const [seenOtherCoins, setSeenOtherCoins] = useState(false);
  if (job.phase === "loading_other_coins" && !seenOtherCoins) setSeenOtherCoins(true);
  const phases = phasesFor(job.phase, seenOtherCoins);
  const idx = Math.max(0, phases.indexOf(job.phase));
  const active = !TERMINAL.has(job.state);
  const forecastText = forecastingLabel(job) ?? downloadingLabel(job);
  return (
    <Panel
      title={
        <span className="row">
          {active && <span className="spinner" />}
          Backtest {job.state}
        </span>
      }
      actions={active ? <button className="btn sm" onClick={onCancel}>Cancel</button> : undefined}
    >
      <div className="col gap-12">
        <ProgressBar value={job.state === "completed" ? 1 : job.progress} indeterminate={active && job.progress === 0} />
        <div className="row wrap mono" style={{ fontSize: 11.5 }}>
          {phases.slice(0, -1).map((p, i) => (
            <span key={p} className={i < idx ? "pos" : i === idx && active ? "" : "dim"} style={i === idx && active ? { color: "var(--amber-hi)" } : undefined}>
              {i < idx ? "✓" : i === idx && active ? "›" : "·"} {phaseText(p)}
            </span>
          ))}
        </div>
        {forecastText && active && (
          <div className="mono" style={{ fontSize: 12.5 }} data-testid="job-phase-label">
            {forecastText}
          </div>
        )}
        {job.error && (
          <Alert kind="bad">
            <b>{job.state}</b>: {job.error}
          </Alert>
        )}
      </div>
    </Panel>
  );
}

/** Patch D14: per-side rows of the comparison table (runs stored before D14 show "—") */
const SIDE_COMPARE_ROWS = KPI_ROWS.filter((r) => ["trades", "win_rate", "profit_factor", "net_pnl", "max_dd"].includes(r.key));

function ComparePanel({ rows }: { rows: BacktestJob[] }) {
  const ids = rows.map((r) => r.id);
  const { data, loading } = usePoll<{ id: string; equity: EquityPoint[]; summary: Summary; by_side?: Pick<BySide, "stats"> }[]>(
    (signal) => Promise.all(ids.map(async (id) => ({ id, ...(await api.get<{ equity: EquityPoint[]; summary: Summary; by_side?: Pick<BySide, "stats"> }>(`/backtests/${seg(id)}/equity`, { signal })) }))),
    null,
    ids.join(","),
    ids.length >= 2,
  );
  const series: CompareSeries[] = useMemo(
    () =>
      (data ?? []).map((d, i) => {
        const job = rows.find((r) => r.id === d.id);
        return { label: job?.name || d.id.slice(0, 6), color: COLORS[i % COLORS.length], equity: d.equity, startingBalance: d.summary.starting_balance };
      }),
    [data, rows],
  );
  if (ids.length < 2) return null;
  const metric = (label: string, fn: (s: Summary) => string, tone?: (s: Summary) => string) => (
    <tr key={label}>
      <td className="dim">{label}</td>
      {(data ?? []).map((d) => (
        <td key={d.id} className={`num ${tone?.(d.summary) ?? ""}`}>
          {fn(d.summary)}
        </td>
      ))}
    </tr>
  );
  return (
    <Panel title="Compare runs">
      {loading && !data ? (
        <Spinner label="Loading equity curves…" />
      ) : (
        <div className="col gap-12">
          <CompareChart runs={series} />
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>Metric</th>
                  {series.map((s) => (
                    <th key={s.label} className="num" style={{ color: s.color }}>
                      ● {s.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {metric("Return", (s) => fmtPct(s.return_pct, 2, true), (s) => pnlClass(s.return_pct))}
                {metric("Net PnL", (s) => fmtSigned(s.net_pnl), (s) => pnlClass(s.net_pnl))}
                {metric("Max drawdown", (s) => fmtPct(-Math.abs(s.max_drawdown_pct)))}
                {metric("Sharpe", (s) => fmtNum(s.sharpe))}
                {metric("Win rate", (s) => (s.win_rate === null ? "—" : fmtPct(s.win_rate * 100, 1)))}
                {metric("Profit factor", (s) => fmtNum(s.profit_factor))}
                {metric("Trades", (s) => fmtInt(s.trades))}
                {metric("Fees", (s) => fmtNum(s.fees_total))}
                {(["long", "short"] as const).flatMap((side) =>
                  SIDE_COMPARE_ROWS.map((row) => (
                    <tr key={`${side}-${row.key}`} data-testid={`compare-${side}-${row.key}`}>
                      <td className="dim">{`${row.label} · ${SIDE_LABEL[side]}`}</td>
                      {(data ?? []).map((d) => (
                        <td key={d.id} className="num">
                          {d.by_side ? row.value(d.by_side.stats[side]) : "—"}
                        </td>
                      ))}
                    </tr>
                  )),
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </Panel>
  );
}

function Runs({ activeId, onOpen }: { activeId: string | null; onOpen: (id: string) => void }) {
  const toast = useToast();
  const { data, reload } = usePoll<{ backtests: BacktestJob[] }>((signal) => api.get("/backtests", { signal }), 4000);
  const [sel, setSel] = useState<Set<string>>(new Set());
  const [del, setDel] = useState<BacktestJob | null>(null);
  const rows = useMemo(() => [...(data?.backtests ?? [])].sort((a, b) => b.created_at - a.created_at), [data]);
  const selected = rows.filter((r) => sel.has(r.id) && r.state === "completed");

  const cols: Col<BacktestJob>[] = [
    {
      key: "cmp",
      label: "",
      render: (r) => (
        <input
          type="checkbox"
          aria-label="Compare"
          disabled={r.state !== "completed"}
          checked={sel.has(r.id)}
          onClick={(e) => e.stopPropagation()}
          onChange={(e) =>
            setSel((cur) => {
              const n = new Set(cur);
              if (e.target.checked) n.add(r.id);
              else n.delete(r.id);
              return n;
            })
          }
        />
      ),
    },
    {
      key: "name",
      label: "Run",
      sort: (r) => r.name ?? "",
      render: (r) => {
        return (
          <span style={{ fontWeight: 600 }}>
            {r.name || (r.source === "custom" ? "custom code" : `strategy v${r.strategy_version ?? "?"}`)}
          </span>
        );
      },
    },
    { key: "mode", label: "Mode", sort: (r) => modeOf(r), render: (r) => <Badge kind={modeOf(r) === "realistic" ? "info" : undefined}>{MODE_LABEL[modeOf(r)]}</Badge> },
    { key: "state", label: "State", sort: (r) => r.state, render: (r) => <Badge kind={r.state === "completed" ? "ok" : r.state === "failed" || r.state === "timeout" ? "bad" : r.state === "cancelled" ? undefined : "info"}>{r.state}</Badge> },
    { key: "bt", label: "Market", render: (r) => <span className="mono dim">{String(r.params.bar_type ?? "").replace(/-LAST-(EXTERNAL|INTERNAL)$/, "").replace(".BYBIT", "")}</span> },
    { key: "ret", label: "Return", num: true, sort: (r) => r.summary?.return_pct ?? null, className: (r) => pnlClass(r.summary?.return_pct), render: (r) => (r.summary ? fmtPct(r.summary.return_pct, 2, true) : "—") },
    { key: "dd", label: "Max DD", num: true, sort: (r) => r.summary?.max_drawdown_pct ?? null, render: (r) => (r.summary ? fmtPct(-Math.abs(r.summary.max_drawdown_pct)) : "—") },
    { key: "tr", label: "Trades", num: true, sort: (r) => r.summary?.trades ?? null, render: (r) => (r.summary ? fmtInt(r.summary.trades) : "—") },
    { key: "t", label: "Started", sort: (r) => r.created_at, render: (r) => <span className="dim">{fmtDateTime(r.created_at)}</span> },
    {
      key: "a",
      label: "",
      render: (r) => (
        <div className="row gap-4" style={{ justifyContent: "flex-end" }}>
          <button className="btn sm" onClick={() => onOpen(r.id)}>Open</button>
          <button className="btn sm ghost" style={{ color: "var(--short)" }} disabled={!TERMINAL.has(r.state)} onClick={() => setDel(r)}>Delete</button>
        </div>
      ),
    },
  ];

  return (
    <>
      <Panel title="Runs" flush actions={<span className="dim" style={{ fontSize: 11.5 }}>tick two or more completed runs to compare</span>}>
        <DataTable rows={rows} cols={cols} rowKey={(r) => r.id} selectedKey={activeId} initialSort={{ key: "t", dir: "desc" }} maxHeight={320} onRowClick={(r) => onOpen(r.id)} empty="No backtests yet — run one." />
      </Panel>
      {selected.length >= 2 && <ComparePanel rows={selected} />}
      {del && (
        <ConfirmDialog
          title="Delete backtest"
          confirmLabel="Delete"
          danger
          onClose={() => setDel(null)}
          onConfirm={async () => {
            try {
              await api.del(`/backtests/${seg(del.id)}`);
              setSel((cur) => {
                const n = new Set(cur);
                n.delete(del.id);
                return n;
              });
              if (del.id === activeId) onOpen("");
              reload();
            } catch (e) {
              toast.error(e, "Delete failed");
            }
            setDel(null);
          }}
        >
          Delete this run and its stored result?
        </ConfirmDialog>
      )}
    </>
  );
}

function BacktestView() {
  const [gridW, gridRef] = useElementWidth();
  const side = useResizablePanel("backtest.form", { def: 380, min: 240, maxPx: 720, maxAbs: gridW === null ? undefined : gridW - 14 - 520 }); // the results keep >= 520 px
  const sp = useSearchParams();
  const router = useRouter();
  const toast = useToast();
  const activeId = uuidParam(sp.get("id"));

  const cat = usePoll<Catalog>((signal) => api.get("/data/catalog", { signal }), null);
  const strategies = usePoll<{ strategies: Strategy[] }>((signal) => api.get("/strategies", { signal }), null);
  useEffect(() => {
    if (cat.error) toast.error(cat.error, "Could not load the data catalog");
  }, [cat.error, toast]);

  const job = usePoll<BacktestJob>((signal) => api.get(`/backtests/${seg(activeId ?? "")}`, { signal }), 1000, activeId ?? "", !!activeId, (j) => TERMINAL.has(j.state));
  const current = job.data && job.data.id === activeId ? job.data : null;
  const completed = current?.state === "completed";
  const result = usePoll<BacktestResult>((signal) => api.get(`/backtests/${seg(activeId ?? "")}/result`, { signal }), null, `${activeId}:${completed}`, !!activeId && completed);
  const res = result.data && result.data.job.id === activeId ? result.data : null;

  const initial = useMemo<Partial<FormState>>(() => {
    const o: Partial<FormState> = {};
    const s = uuidParam(sp.get("strategy"));
    if (s) o.strategyId = s;
    const v = versionParam(sp.get("version"));
    if (v) o.version = String(v);
    return o;
    // the URL params only seed the form once
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const open = (id: string) => router.replace(id ? `/backtest?id=${id}` : "/backtest");

  return (
    <div className="page">
      <PageHead page="/backtest" title="Backtest" sub="Runs in the isolated sandbox against the downloaded Bybit catalog. Fills use Nautilus' bar execution model: an order submitted on a bar close fills at that close." />
      <div className="grid sidebar" ref={gridRef} style={{ ["--sidebar-w" as string]: `${side.width}px` }}>
        <ResizablePanel panel={side} edge="right" gap label="backtest form">
        <div className="col gap-12">
          {cat.data && strategies.data ? (
            <Form
              catalog={cat.data}
              strategies={strategies.data.strategies}
              initial={initial}
              onSubmitted={(j) => {
                toast.success("Backtest queued");
                router.replace(`/backtest?id=${j.id}`);
              }}
            />
          ) : (
            <Panel title="New backtest">
              <Spinner label="Loading catalog…" />
            </Panel>
          )}
        </div>
        </ResizablePanel>
        <div className="col gap-12" style={{ minWidth: 0 }}>
          {activeId && current && !completed && <JobProgress job={current} onCancel={() => api.post(`/backtests/${seg(activeId ?? "")}/cancel`).catch((e) => toast.error(e, "Cancel failed"))} />}
          {activeId && !current && !(job.error instanceof ApiError && job.error.status === 404) && <Spinner label="Loading run…" />}
          {activeId && !current && job.error instanceof ApiError && job.error.status === 404 && (
            <Alert kind="info">
              <span data-testid="backtest-removed">{REMOVED_BACKTEST_NOTE}</span>
            </Alert>
          )}
          {activeId && completed && !res && !result.error && <Spinner label="Loading results…" />}
          {activeId && completed && result.error ? <Alert kind="bad">Could not load the result (it may have expired). </Alert> : null}
          {res && <BacktestResults result={res} />}
          {!activeId && (
            <Panel>
              <div className="empty-state">
                <h3>No run selected</h3>
                <p>Configure a run on the left, or open one from the list below.</p>
              </div>
            </Panel>
          )}
          <Runs activeId={activeId} onOpen={open} />
        </div>
      </div>
    </div>
  );
}

export default function BacktestPage() {
  return (
    <Suspense fallback={null}>
      <BacktestView />
    </Suspense>
  );
}
