// A backtest gets its market data by itself: the start values of the form and the sentences about a download.
// Pure helpers (no React), unit tested in backtest-data.test.ts.

import { candleName, dayText, type CoverageReport, type CoverageSeries, type JobState } from "./coverage.ts";

/** The candle lengths Bybit can be asked for (seconds candles are only recorded by the node). */
export const DOWNLOAD_INTERVALS = ["1-MINUTE", "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "2-HOUR", "4-HOUR", "6-HOUR", "12-HOUR", "1-DAY"];

export const DEFAULT_COIN = "BTCUSDT-LINEAR.BYBIT";
export const DEFAULT_DAYS = 30;

const iso = (ms: number) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");

/** The range the form starts with: what is stored, otherwise the last 30 days (never before the listing). */
export function defaultRange(stored: { start: string; end: string } | undefined, listedMs: number | null, nowMs: number): { start: string; end: string } {
  if (stored) return { start: stored.start, end: stored.end };
  const end = Math.floor(nowMs / 60_000) * 60_000;
  const start = Math.max(end - DEFAULT_DAYS * 86_400_000, listedMs === null ? 0 : Math.ceil(listedMs / 60_000) * 60_000);
  return { start: iso(Math.min(start, end)), end: iso(end) };
}

/** `about 20 seconds`, `about 5 minutes` */
export function aboutDuration(seconds: number): string {
  if (seconds < 90) return `about ${Math.max(1, Math.round(seconds / 10)) * 10} seconds`;
  return `about ${Math.round(seconds / 60)} minutes`;
}

/** The backtest holds at most this many candles of the traded coin (the sandbox's limit). */
export const BACKTEST_MAX_CANDLES = 1_500_000;
export const MAX_MISSING_SHARE = 0.02;

/** What a report says is missing, in a few words: `1-minute candles of BTCUSDT from 2026-11-01 to 2026-12-01`. */
export function missingWhat(report: CoverageReport): string {
  const lacking = report.series.filter((s) => s.missing_bars > 0);
  const first = lacking[0];
  if (!first) return "candles";
  const kind = first.role === "mark" ? "mark price candles" : "candles";
  const more = lacking.length > 1 ? ` (and ${lacking.length - 1} more)` : "";
  return `${candleName(first.interval)} ${kind} of ${first.symbol} from ${dayText(first.missing[0]?.start ?? first.start)} to ${dayText(first.complete_from ?? first.end)}${more}`;
}

const NETWORK = /network|timeout|timed out|connect|kept failing|HTTP 5\d\d/i;

/** The API's sentence when a full disk left the series empty until a repair: nothing may be added to it. */
export const NEEDS_SPACE = "Your candles are safe, but Zevs needs free space";

/** What the note about an earlier download adds: nothing to promise when the message says it itself. */
export function keptText(reason: string): string {
  if (reason.includes(NEEDS_SPACE)) return "";
  const said = /what was downloaded is kept/i.test(reason);
  return said ? " Press Run backtest to download the rest." : " What was downloaded is kept; press Run backtest to download the rest.";
}

export function downloadFailedText(report: CoverageReport, reason: string): string {
  if (reason.includes(NEEDS_SPACE)) return `No backtest was started. ${reason}`;
  const kept = /what was downloaded is kept/i.test(reason) ? "" : " What was downloaded is kept;";
  const hint = NETWORK.test(reason) ? "check the internet connection and press" : "press";
  return `No backtest was started, because ${missingWhat(report)} could not be downloaded (${reason}).${kept} ${kept ? hint : hint[0].toUpperCase() + hint.slice(1)} Run backtest again.`;
}

/** `checked`: `report` is what the check says after the download stopped (it may lack nothing any more). */
export function downloadCancelledText(report: CoverageReport, elsewhere = false, checked = false): string {
  const who = elsewhere ? "the download was cancelled in another window" : "you cancelled the download";
  if (checked && report.missing_total_bars === 0)
    return `No backtest was started, because ${who === "you cancelled the download" ? "you cancelled" : who}. All candles are stored; press Run backtest.`;
  return `No backtest was started, because ${who} and ${missingWhat(report)} are still missing. What was downloaded is kept; press Run backtest to download the rest.`;
}

export const UNANSWERED_TEXT = "No backtest was started, because Zevs did not answer; the download may still be running. Press Run backtest again in a moment.";

/** The series of the report whose download did not finish (`series[i]`: the series `jobs[i]` fetched). */
export function stillLacking(report: CoverageReport, jobs: JobState[] | undefined, series?: number[]): CoverageReport {
  const lacking = report.series.filter((s) => s.missing_bars > 0);
  const rest = lacking.filter((_, n) => {
    const mine = (jobs ?? []).filter((_j, i) => (series?.[i] ?? i) === n);
    return mine.length === 0 || mine.some((j) => j.state !== "completed");
  });
  return { ...report, series: rest.length > 0 ? rest : lacking };
}

/** After a finished download: whether Bybit has nothing at all of the traded coin's candles for the run. */
export function bybitHasNothing(report: CoverageReport, jobs: JobState[] | undefined, series?: number[]): boolean {
  const lacking = report.series.filter((s) => s.missing_bars > 0);
  return lacking.some((s, n) => {
    const got = (jobs ?? []).filter((_j, i) => (series?.[i] ?? i) === n).flatMap((j) => Object.values(j.results ?? {}));
    return s.role === "base" && s.existing_bars === 0 && got.length > 0 && got.every((r) => r.existing_bars === 0 && r.bars_fetched === 0);
  });
}

/** Whether the traded coin has no candle at all for the run: then there is nothing to run "without". */
export function nothingToTest(report: CoverageReport): boolean {
  return report.series.some((s) => s.role === "base" && s.existing_bars === 0 && s.missing_bars > 0);
}

const stepMs = (interval: string) => {
  const [n, unit] = interval.split("-");
  return Number(n) * ({ SECOND: 1000, MINUTE: 60_000, HOUR: 3_600_000, DAY: 86_400_000 }[unit] ?? 60_000);
};

/** Missing candles that count: the newest ones (closed within the last 15 minutes of the period) are no hole. */
function counted(s: CoverageSeries): number {
  const step = stepMs(s.interval);
  const last = s.missing[s.missing.length - 1];
  const tail = last && Date.parse(last.end) >= Date.parse(s.end) && last.bars <= Math.max(1, Math.floor(900_000 / step)) ? last.bars : 0;
  return s.missing_bars - tail;
}

/** The series that lack more than 2 % of their candles. */
export function tooMuchMissing(report: CoverageReport): CoverageSeries[] {
  return report.series.filter((s) => !s.delisted && counted(s) > MAX_MISSING_SHARE * s.expected_bars);
}

/** The earliest start of the run from which every series that lacks too much is complete, or null. */
export function completeStart(report: CoverageReport, startIso: string, endIso: string): string | null {
  let best = 0;
  for (const s of tooMuchMissing(report)) {
    if (!s.complete_from) return null;
    // (a series that reaches back before the start needs as much history before the new start)
    best = Math.max(best, Date.parse(s.complete_from) + Math.max(0, Date.parse(startIso) - Date.parse(s.start)));
  }
  return best > Date.parse(startIso) && best < Date.parse(endIso) ? iso(best) : null;
}

/** `x of y candles missing, longest hole z`, per series that lacks some; null when nothing is missing. */
export function holesText(report: CoverageReport): string | null {
  const parts = report.series
    .filter((s) => s.missing_bars > 0)
    .map((s) => `${s.missing_bars.toLocaleString("en-US")} of ${s.expected_bars.toLocaleString("en-US")} ${candleName(s.interval)} candles of ${s.symbol} are missing, the longest hole is ${(s.longest_hole ?? s.missing_bars).toLocaleString("en-US")}`);
  return parts.length ? `${parts.join("; ")}. The test uses what there is.` : null;
}

/** The problem of a period the backtest cannot hold, or null. */
export function tooManyCandles(interval: string, startIso: string, endIso: string): string | null {
  const n = Math.floor((Date.parse(endIso) - Date.parse(startIso)) / stepMs(interval));
  if (!(n > BACKTEST_MAX_CANDLES)) return null;
  return `A backtest holds at most ${BACKTEST_MAX_CANDLES.toLocaleString("en-US")} candles and this period has about ${n.toLocaleString("en-US")}: choose a shorter period or longer candles.`;
}
