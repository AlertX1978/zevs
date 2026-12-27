// Patch 1.1b: strategies and backtests on 5/10/15/30-second candles. Pure helpers (no React) for the
// Backtest page (which catalog series are selectable) and the deploy wizard (live warm-up estimate, the
// check that the deployed instrument records the interval).

import { SECOND_INTERVALS } from "./settings.ts";
import type { CatalogBarType, MarketDataDoc } from "./types.ts";

/** `5-SECOND`, `10-SECOND`, `15-SECOND` or `30-SECOND`: candles the node builds from live trades. */
export function isSecondInterval(interval: string | null | undefined): boolean {
  return !!interval && (SECOND_INTERVALS as readonly string[]).includes(interval);
}

/**
 * Whether a catalog series can be backtested: every EXTERNAL (downloaded) series, and of the INTERNAL ones only
 * the recorded 5/10/15/30-second candles. Any other INTERNAL series stays hidden (the API rejects it).
 */
export function isBacktestSeries(b: Pick<CatalogBarType, "aggregation_source" | "interval"> & { price_type?: string | null }): boolean {
  // Patch D64: the MARK price series serves Realistic backtests only; it is never a strategy series
  if (b.price_type === "MARK") return false;
  return b.aggregation_source !== "INTERNAL" || isSecondInterval(b.interval);
}

/** The step of a second interval in seconds (`15-SECOND` -> 15); null for any other interval. */
export function secondsOf(interval: string | null | undefined): number | null {
  return isSecondInterval(interval) ? Number((interval as string).split("-")[0]) : null;
}

/** `45 seconds`, `2.5 minutes`, `2 minutes` (same wording as the API note). */
export function describeDuration(seconds: number): string {
  if (seconds < 90) return `${Math.round(seconds)} seconds`;
  return `${Number((seconds / 60).toFixed(1))} minutes`;
}

export interface LiveWarmup {
  bars: number;
  seconds: number;
  text: string;
}

/**
 * Bybit has no sub-minute history, so second-candle indicators warm up live: `(warm-up bars + 1) x interval`.
 * Null for any interval that warms up from exchange history (minutes and larger).
 */
export function liveWarmup(interval: string | null | undefined, warmupBars: number | null | undefined): LiveWarmup | null {
  const step = secondsOf(interval);
  if (step === null || !warmupBars || warmupBars < 1) return null;
  const bars = warmupBars + 1; // the first candle after a start is dropped
  const seconds = bars * step;
  return {
    bars,
    seconds,
    text: `${bars} bars, no exchange history: the indicators warm up live in about ${describeDuration(seconds)} after the node starts`,
  };
}

/**
 * Why `instrument` does not record `interval` (Settings -> Market data), or null when it does or when that
 * cannot be known yet. An instrument that is not listed yet starts recording with the deployment itself.
 */
export function secondRecordingProblem(doc: MarketDataDoc | null | undefined, instrument: string, interval: string | null | undefined): string | null {
  if (!doc || !interval || !isSecondInterval(interval)) return null;
  // Round 2: what is SAVED on the Settings screen is what the node uses at its next start, and this deployment can
  // be what restarts it: a saved "off" is a problem even while the node still records
  const saved = doc.recording?.effective;
  const from = doc.recording?.sources;
  if (saved && ((saved.enabled === false && from?.enabled === "settings") || (saved.second_bars === false && from?.second_bars === "settings"))) {
    return "Candle recording is switched off in Settings (Market data, Recording). That applies when the node next starts, and this deployment can restart the node. Switch it back on there, or pick a minute interval.";
  }
  if (doc.node.available && !doc.node.recording) {
    return saved?.enabled === true && doc.recording?.sources?.enabled === "settings"
      ? "Bar recording is switched off on the node. It is switched on in Settings and applies when the node next starts. Or pick a minute interval."
      : "Bar recording is switched off on the node, so the second candles are not recorded. Switch it on in Settings, Market data (it takes effect when the node next starts), or pick a minute interval.";
  }
  const row = doc.instruments.find((i) => i.instrument_id === instrument);
  if (row && !row.intervals.includes(interval)) {
    return `${interval} candles are not recorded for ${instrument}. Enable that interval for the instrument in Settings → Market data, or pick another interval.`;
  }
  return null;
}
