// Patch 2.4d-2: catalog coverage of what a run needs, and the "download missing data" action. Pure helpers
// (no React); the API calls are injected so the polling logic is testable.

export interface CoverageRange {
  start: string;
  end: string;
  bars: number;
}

export interface CoverageSeries {
  /** Patch D44: "kronos" = the candles a Kronos block needs before the start on its own timeframe (never required) */
  role: "base" | "native" | "kronos" | "feed" | "mark";
  price_type?: "MARK";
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
  /** with something missing: from when the candles are complete, and the longest hole */
  complete_from?: string;
  longest_hole?: number;
  /** Bybit no longer lists the coin: listed, never downloaded */
  delisted?: boolean;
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
  /** about how long the download takes (absent from an older API) */
  estimated_seconds?: number;
  /** true when the missing amount is at most `auto_download_max_klines`: downloaded without asking */
  auto_download: boolean;
  auto_download_max_klines: number;
  complete: boolean;
  /** Patch D45: the symbols of the other coins the strategy reads (absent without any) */
  other_coins?: string[];
  /** symbols of coins Bybit no longer lists that have something missing */
  delisted?: string[];
  /** why no backtest can start (another coin was listed too late), in words for the user */
  blocked?: string[];
}

export interface CoverageBody {
  purpose: "backtest" | "deploy";
  /** absent: custom code */
  strategy_id?: string;
  version?: number;
  /** "realistic": the mark price candles are needed too */
  mode?: string;
  instrument_id?: string;
  interval?: string;
  start?: string;
  end?: string;
}

export interface CoverageDownload {
  /** `series`: which of the report's series with something missing the job fetches (several for a long one) */
  jobs: { id: string; interval: string; reused: boolean; series?: number }[];
  report: CoverageReport;
}

export interface JobState {
  id: string;
  state: string;
  progress: number;
  message: string;
  /** what a finished job says about each symbol */
  results?: Record<string, { existing_bars?: number; bars_fetched?: number; still_missing_bars?: number }>;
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

/** `1-MINUTE` → `1-minute` */
export function candleName(interval: string): string {
  return interval.toLowerCase();
}

/** The job's own word for waiting behind another download, in plain words; an API restart as such. */
export function jobText(message: string): string {
  if (message === "queued") return "Waiting for another download to finish";
  return message === "interrupted by an API restart" ? "Zevs was restarted" : message;
}

const ROLE_TEXT: Record<CoverageSeries["role"], string> = { base: "run range", native: "warm-up", kronos: "Kronos history", feed: "other coin", mark: "mark price" };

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

const FEW_BARS = 10;

/** One line per missing range, for example `BTCUSDT 1h (warm-up): 2026-09-01 → 2026-10-01, ~720 klines`. */
export function describeMissing(report: CoverageReport): string[] {
  const lines: string[] = [];
  for (const s of report.series) {
    // a few candles at the very end (closed since the last download) are not listed beside a real range
    const real = s.missing.some((r) => r.bars > FEW_BARS);
    for (const r of s.missing) {
      if (real && r.bars <= FEW_BARS) continue;
      lines.push(`${s.symbol} ${candleName(s.interval)} candles (${ROLE_TEXT[s.role]}): ${dayText(r.start)} → ${dayText(r.end)}, about ${r.bars.toLocaleString("en-US")}`);
    }
  }
  return lines;
}

/** `5,120 candles (3 coins and candle lengths)` */
export function summarize(report: CoverageReport): string {
  const n = report.missing_total_bars;
  const s = report.missing_series;
  return `${n.toLocaleString("en-US")} candle${n === 1 ? "" : "s"}${s > 1 ? ` (${s} coins and candle lengths)` : ""}`;
}

/** Whether the run should start the download itself: something is missing and it is small. */
export function shouldAutoDownload(report: CoverageReport | null): boolean {
  return !!report && report.missing_total_bars > 0 && report.auto_download;
}

const DONE = new Set(["completed", "failed", "cancelled"]);
export const isDone = (state: string) => DONE.has(state);

export interface DownloadOutcome {
  ok: boolean;
  message: string;
  report: CoverageReport;
  /** a job was cancelled (nothing is missing for another reason) */
  cancelled?: boolean;
  /** the caller stopped waiting (it left the page); the jobs go on */
  stopped?: boolean;
  /** Zevs stopped answering; the download may still be running */
  unanswered?: boolean;
  /** the jobs as they ended, and which series of the report (with something missing) each one fetched */
  jobs?: JobState[];
  series?: number[];
}

/**
 * Start the Data download jobs for the missing series and wait for them. `onProgress` gets 0..1 and a text.
 * Resolves (never rejects) with `ok: false` when a job failed or the wait timed out.
 */
export async function downloadAndWait(
  deps: CoverageDeps,
  body: CoverageBody,
  onProgress: (fraction: number, text: string) => void,
  opts: { pollMs?: number; timeoutMs?: number; silentMs?: number; onStart?: (ids: string[], own: string[]) => void; stopped?: (jobs?: JobState[]) => boolean } = {},
): Promise<DownloadOutcome> {
  const pollMs = opts.pollMs ?? 800;
  const timeoutMs = opts.timeoutMs ?? 24 * 60 * 60_000;
  const started = await deps.post<CoverageDownload>("/coverage/download", body);
  const ids = started.jobs.map((j) => j.id);
  if (ids.length === 0) return { ok: true, message: "nothing to download", report: started.report };
  opts.onStart?.(ids, started.jobs.filter((j) => !j.reused).map((j) => j.id));
  const series = started.jobs.map((j, i) => j.series ?? i);
  // one failed question does not end the waiting: only a long silence does
  const silentMs = opts.silentMs ?? 60_000;
  let waited = 0;
  let silent = 0;
  let last: JobState[] | undefined;
  for (;;) {
    if (opts.stopped?.(last)) return { ok: false, stopped: true, jobs: last, series, message: "", report: started.report };
    let jobs: JobState[];
    try {
      jobs = await Promise.all(ids.map((id) => deps.get<JobState>(`/data/jobs/${id}`)));
      silent = 0;
    } catch {
      if (silent >= silentMs) return { ok: false, unanswered: true, message: "Zevs did not answer; the download may still be running", report: started.report };
      await deps.sleep(pollMs);
      silent += pollMs;
      continue;
    }
    last = jobs;
    const fraction = jobs.reduce((a, j) => a + (DONE.has(j.state) ? 1 : j.progress), 0) / jobs.length;
    const running = jobs.find((j) => !DONE.has(j.state));
    onProgress(fraction, running ? jobText(running.message) : "finishing");
    if (!running) {
      const bad = jobs.filter((j) => j.state !== "completed");
      if (bad.length > 0) {
        const failed = bad.filter((j) => j.state !== "cancelled");
        return { ok: false, jobs, series, cancelled: failed.length === 0, message: [...new Set((failed.length ? failed : bad).map((j) => jobText(j.message || j.state)))].join("; "), report: started.report };
      }
      return { ok: true, jobs, series, message: jobs.map((j) => j.message).filter(Boolean).join(" | "), report: started.report };
    }
    if (waited >= timeoutMs) return { ok: false, message: "the download is taking too long; it goes on, come back to this page later", report: started.report };
    await deps.sleep(pollMs);
    waited += pollMs;
  }
}
