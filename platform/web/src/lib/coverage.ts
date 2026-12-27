// Patch 2.4d-2: catalog coverage of what a run needs, and the "download missing data" action. Pure helpers
// (no React); the API calls are injected so the polling logic is testable.

export interface CoverageRange {
  start: string;
  end: string;
  bars: number;
}

export interface CoverageSeries {
  /** Patch D44: "kronos" = the candles a Kronos block needs before the start on its own timeframe (never required) */
  role: "base" | "native" | "kronos" | "feed";
  slot: number;
  interval: string;
  bar_type: string;
  symbol: string;
  start: string;
  end: string;
  expected_bars: number;
  existing_bars: number;
  missing_bars: number;
  missing: CoverageRange[];
  /** Patch D45: another coin's series (a Market bars block, or a Kronos block on it): the coin, its block and a per-coin message */
  instrument_id?: string;
  node_id?: string;
  message?: string;
}

export interface CoverageReport {
  purpose: "backtest" | "deploy";
  instrument_id: string;
  applicable: boolean;
  native_warmup: boolean;
  series: CoverageSeries[];
  missing_total_bars: number;
  missing_series: number;
  estimated_requests: number;
  /** true when the missing amount is at most `auto_download_max_klines`: downloaded without asking */
  auto_download: boolean;
  auto_download_max_klines: number;
  complete: boolean;
  /** Patch D45: the symbols of the other coins the strategy reads (absent without any) */
  other_coins?: string[];
}

export interface CoverageBody {
  purpose: "backtest" | "deploy";
  strategy_id: string;
  version?: number;
  instrument_id?: string;
  interval?: string;
  start?: string;
  end?: string;
}

export interface CoverageDownload {
  jobs: { id: string; interval: string; reused: boolean }[];
  report: CoverageReport;
}

export interface JobState {
  id: string;
  state: string;
  progress: number;
  message: string;
}

export interface CoverageDeps {
  post: <T>(path: string, body: unknown) => Promise<T>;
  get: <T>(path: string) => Promise<T>;
  sleep: (ms: number) => Promise<void>;
}

const SHORT: Record<string, string> = {
  "1-MINUTE": "1m",
  "3-MINUTE": "3m",
  "5-MINUTE": "5m",
  "15-MINUTE": "15m",
  "30-MINUTE": "30m",
  "1-HOUR": "1h",
  "2-HOUR": "2h",
  "4-HOUR": "4h",
  "6-HOUR": "6h",
  "12-HOUR": "12h",
  "1-DAY": "1d",
};

/** `1-HOUR` → `1h` (unknown values are returned as they are). */
export function shortInterval(interval: string): string {
  return SHORT[interval] ?? interval;
}

/** `2026-09-01T00:00:00Z` → `2026-09-01`; a time of day is kept only when there is one. */
export function dayText(iso: string): string {
  const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2}Z$/.exec(iso);
  if (!m) return iso;
  return m[2] === "00:00" ? m[1] : `${m[1]} ${m[2]}`;
}

const ROLE_TEXT: Record<CoverageSeries["role"], string> = { base: "run range", native: "warm-up", kronos: "Kronos history", feed: "other coin" };

/** Patch D45: whether a series belongs to another coin than the traded one (a Market bars block). */
export function isOtherCoin(s: CoverageSeries): boolean {
  return s.role === "feed" || !!s.instrument_id;
}

/** Patch D45: the per-coin messages of the other coins' series that have something missing (each once), for the missing-data panel. */
export function feedMessages(report: CoverageReport): string[] {
  const out: string[] = [];
  for (const s of report.series) {
    if (isOtherCoin(s) && s.missing_bars > 0 && s.message && !out.includes(s.message)) out.push(s.message);
  }
  return out;
}

/** One line per missing range, for example `BTCUSDT 1h (warm-up): 2026-09-01 → 2026-10-01, ~720 klines`. */
export function describeMissing(report: CoverageReport): string[] {
  const lines: string[] = [];
  for (const s of report.series) {
    for (const r of s.missing) {
      lines.push(`${s.symbol} ${shortInterval(s.interval)} (${ROLE_TEXT[s.role]}): ${dayText(r.start)} → ${dayText(r.end)}, ~${r.bars.toLocaleString("en-US")} klines`);
    }
  }
  return lines;
}

/** `5,120 klines in 3 series (about 6 requests)` */
export function summarize(report: CoverageReport): string {
  const n = report.missing_total_bars;
  const s = report.missing_series;
  const req = report.estimated_requests;
  return `${n.toLocaleString("en-US")} kline${n === 1 ? "" : "s"} in ${s} series (about ${req} request${req === 1 ? "" : "s"})`;
}

/** Whether the run should start the download itself: something is missing and it is small. */
export function shouldAutoDownload(report: CoverageReport | null): boolean {
  return !!report && report.missing_total_bars > 0 && report.auto_download;
}

const DONE = new Set(["completed", "failed", "cancelled"]);

export interface DownloadOutcome {
  ok: boolean;
  message: string;
  report: CoverageReport;
}

/**
 * Start the Data download jobs for the missing series and wait for them. `onProgress` gets 0..1 and a text.
 * Resolves (never rejects) with `ok: false` when a job failed or the wait timed out.
 */
export async function downloadAndWait(
  deps: CoverageDeps,
  body: CoverageBody,
  onProgress: (fraction: number, text: string) => void,
  opts: { pollMs?: number; timeoutMs?: number } = {},
): Promise<DownloadOutcome> {
  const pollMs = opts.pollMs ?? 800;
  const timeoutMs = opts.timeoutMs ?? 30 * 60_000;
  const started = await deps.post<CoverageDownload>("/coverage/download", body);
  const ids = started.jobs.map((j) => j.id);
  if (ids.length === 0) return { ok: true, message: "nothing to download", report: started.report };
  let waited = 0;
  for (;;) {
    const jobs = await Promise.all(ids.map((id) => deps.get<JobState>(`/data/jobs/${id}`)));
    const fraction = jobs.reduce((a, j) => a + (DONE.has(j.state) ? 1 : j.progress), 0) / jobs.length;
    const running = jobs.find((j) => !DONE.has(j.state));
    onProgress(fraction, running ? running.message : "finishing");
    if (!running) {
      const bad = jobs.filter((j) => j.state !== "completed");
      if (bad.length > 0) return { ok: false, message: bad.map((j) => j.message || j.state).join("; "), report: started.report };
      return { ok: true, message: jobs.map((j) => j.message).filter(Boolean).join(" | "), report: started.report };
    }
    if (waited >= timeoutMs) return { ok: false, message: "the download is taking too long; it keeps running in the Data page", report: started.report };
    await deps.sleep(pollMs);
    waited += pollMs;
  }
}
