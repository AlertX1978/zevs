"use client";

// Patch 2.4d-2: the series a run needs that the catalog lacks, listed with a "Download missing data" button.
// `MissingDataPanel` is the presentational part (the Backtest form uses it between the check and the run);
// `DeployCoverage` is the self-contained notice of the Deploy wizard's Review step.

import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import {
  dayText,
  describeMissing,
  downloadAndWait,
  feedMessages,
  isOtherCoin,
  shouldAutoDownload,
  summarize,
  type CoverageDeps,
  type CoverageReport,
} from "@/lib/coverage";
import { aboutDuration } from "@/lib/backtest-data";
import { useToast } from "@/components/Providers";
import { Alert, ProgressBar } from "../ui";

/** The real API behind `downloadAndWait`. */
export const coverageDeps: CoverageDeps = {
  post: <T,>(path: string, body: unknown) => api.post<T>(path, body),
  get: <T,>(path: string) => api.get<T>(path),
  sleep: (ms: number) => new Promise((resolve) => setTimeout(resolve, ms)),
};

export interface DownloadProgress {
  fraction: number;
  text: string;
}

/** Download progress (automatic or after a click). */
export function DownloadProgressBar({ report, progress, onCancel, cancelling, cancelFailed }: { report: CoverageReport; progress: DownloadProgress; onCancel?: () => void; cancelling?: boolean; cancelFailed?: boolean }) {
  return (
    <Alert kind="info">
      <div data-testid="coverage-progress">
        <b>Downloading missing data</b> <span className="dim">({summarize(report)})</span>
        <div style={{ margin: "8px 0 4px" }}>
          <ProgressBar value={progress.fraction} indeterminate={progress.fraction === 0} />
        </div>
        <div className="dim mono" style={{ fontSize: 11.5 }}>
          {Math.round(progress.fraction * 100)} % · {progress.text}
        </div>
        {cancelFailed && (
          <div style={{ marginTop: 8 }} data-testid="cancel-failed">
            Could not cancel, try again.
          </div>
        )}
        {onCancel && (
          <div className="row wrap" style={{ marginTop: 8, gap: 8, alignItems: "center" }}>
            <button className="btn sm" data-testid="cancel-download" disabled={cancelling} onClick={onCancel}>
              {cancelling ? "Cancelling…" : "Cancel"}
            </button>
            <span className="dim" style={{ fontSize: 11.5 }}>If you leave the page the download goes on; the backtest then starts only when you press Run backtest.</span>
          </div>
        )}
      </div>
    </Alert>
  );
}

/** The decision panel: what is missing, and the choice to download it (the run starts afterwards) or go without. */
export function MissingDataPanel({
  report,
  busy,
  onDownload,
  onSkip,
  onCancel,
  completeFrom,
  onStartFrom,
  canSkip = true,
  undelivered = false,
}: {
  report: CoverageReport;
  busy?: boolean;
  onDownload: () => void;
  onSkip?: () => void;
  onCancel?: () => void;
  /** from when the candles are complete, when a later start would be */
  completeFrom?: string | null;
  onStartFrom?: (iso: string) => void;
  canSkip?: boolean;
  /** a download has just finished and these are still missing */
  undelivered?: boolean;
}) {
  const lines = describeMissing(report);
  const coinMessages = feedMessages(report);
  return (
    <Alert kind="warn">
      <div data-testid="missing-data">
        <b>Data missing for this run</b>
        <div className="dim" style={{ marginTop: 4 }}>
          {report.native_warmup
            ? "The longer timeframes are warmed up from their own klines before the start, so the catalog needs them too. "
            : ""}
          {report.series.some((s) => s.role === "kronos")
            ? "A Kronos block on a longer timeframe forecasts from the candles of that timeframe, so its history before the start is listed too. "
            : ""}
          {report.series.some(isOtherCoin)
            ? "The strategy also reads other coins (Market bars blocks): their series are listed with the coin's own symbol, and the run needs them as much as the traded coin's. "
            : ""}
          {undelivered ? (
            `Bybit did not deliver these candles (${summarize(report)}).`
          ) : (
            <>
              {summarize(report)} from Bybit (no key needed)
              {report.estimated_seconds && report.missing_total_bars > report.auto_download_max_klines ? `, ${aboutDuration(report.estimated_seconds)}` : ""}. More than {report.auto_download_max_klines.toLocaleString("en-US")} candles are never downloaded without asking.
            </>
          )}
        </div>
        <ul style={{ margin: "6px 0 0", paddingLeft: 18 }} data-testid="missing-lines">
          {lines.map((l) => (
            <li key={l} className="mono" style={{ fontSize: 12 }}>{l}</li>
          ))}
        </ul>
        {completeFrom && onStartFrom && (
          <div style={{ marginTop: 8 }} data-testid="complete-from">
            The candles are complete from {dayText(completeFrom)} UTC.{" "}
            <button className="btn sm" disabled={busy} onClick={() => onStartFrom(completeFrom)}>
              Start from then
            </button>
          </div>
        )}
        {coinMessages.length > 0 && (
          <ul className="feed-list dim" data-testid="missing-coin-messages">
            {coinMessages.map((m) => (
              <li key={m}>{m}</li>
            ))}
          </ul>
        )}
        <div className="row wrap" style={{ marginTop: 8, gap: 8 }}>
          <button className="btn primary sm" data-testid="download-missing" disabled={busy} onClick={onDownload}>
            {undelivered ? "Try the download again" : `Download missing data${onSkip ? " and run" : ""}`}
          </button>
          {onSkip && canSkip && (
            <button className="btn sm" data-testid="run-without" disabled={busy} onClick={onSkip}>
              Run without it
            </button>
          )}
          {onCancel && (
            <button className="btn sm" disabled={busy} onClick={onCancel}>
              Cancel
            </button>
          )}
        </div>
      </div>
    </Alert>
  );
}

/**
 * Deploy wizard: the higher-timeframe klines the live warm-up reads. The node reads the catalog first and Bybit
 * for the rest, so nothing here ever blocks a deployment; a small gap is downloaded at once, a large one waits for
 * the button.
 */
export function DeployCoverage({ strategyId, version }: { strategyId: string; version: number }) {
  const toast = useToast();
  const [report, setReport] = useState<CoverageReport | null>(null);
  const [progress, setProgress] = useState<DownloadProgress | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [round, setRound] = useState(0);
  const running = useRef(false);

  const download = useCallback(
    async () => {
      if (running.current) return;
      running.current = true;
      setProgress({ fraction: 0, text: "starting" });
      try {
        const out = await downloadAndWait(coverageDeps, { purpose: "deploy", strategy_id: strategyId, version }, (fraction, text) => setProgress({ fraction, text }));
        if (!out.ok) toast.info(`Download did not finish: ${out.message}`);
      } catch (e) {
        toast.error(e, "Download failed");
      } finally {
        running.current = false;
        setProgress(null);
        setRound((n) => n + 1);
      }
    },
    [strategyId, version, toast],
  );

  useEffect(() => {
    let alive = true;
    api
      .post<CoverageReport>("/coverage/check", { purpose: "deploy", strategy_id: strategyId, version })
      .then((r) => {
        if (!alive) return;
        setError(null);
        setReport(r);
        // a small gap is closed at once, and only once per check round that still finds something missing
        if (shouldAutoDownload(r) && round === 0) void download();
      })
      .catch(() => {
        if (alive) setError("The warm-up data could not be checked; the node reads Bybit directly at start.");
      });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [strategyId, version, round]);

  if (error) return <div className="dim" style={{ fontSize: 12 }}>{error}</div>;
  if (!report || !report.applicable) return null;
  if (progress) return <DownloadProgressBar report={report} progress={progress} />;
  if (report.complete) {
    return (
      <div className="dim" style={{ fontSize: 12 }} data-testid="coverage-ok">
        Warm-up klines of the longer timeframes are in the catalog.
      </div>
    );
  }
  return (
    <div data-testid="deploy-coverage">
      <MissingDataPanel report={report} onDownload={() => void download()} />
      <div className="dim" style={{ fontSize: 11.5, marginTop: 4 }}>
        Deploying is not blocked: at start the node reads the catalog and asks Bybit for what is missing, and falls back to the longer warm-up if it cannot.
      </div>
    </div>
  );
}
