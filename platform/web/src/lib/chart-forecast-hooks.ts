"use client";

// Patch 5.4: fetching the Kronos forecast of one Monitor chart (GET only, behind the platform login).

import { useEffect, useState } from "react";
import { ApiError, api, isAbort } from "./api";
import { FORECAST_DEFAULTS, canForecast, nextPollSeconds, parseChartForecast, type ForecastReady, type ForecastResult } from "./chart-forecast";

/** One request. Never throws (except an abort): the forecaster being off is a normal answer, not an error. */
export async function fetchChartForecast(instrumentId: string, interval: string, signal?: AbortSignal): Promise<ForecastResult> {
  const q = new URLSearchParams({
    instrument_id: instrumentId,
    interval,
    lookback: String(FORECAST_DEFAULTS.lookback),
    horizon: String(FORECAST_DEFAULTS.horizon),
    samples: String(FORECAST_DEFAULTS.samples),
  });
  try {
    const body = await api.get<unknown>(`/forecast/chart?${q.toString()}`, { signal });
    const forecast = parseChartForecast(body);
    return forecast ? { kind: "ok", forecast } : { kind: "error", message: "The platform API answered with something unexpected." };
  } catch (err) {
    if (isAbort(err)) throw err;
    if (err instanceof ApiError) {
      if (err.status === 503 && err.code === "forecaster_unavailable") {
        // Patch D73: an API from before the patch also sends a `command` field; it is not shown any more
        return { kind: "unavailable", message: err.message };
      }
      if (err.status === 404) return { kind: "error", message: "This platform API is older than the forecast panel: rebuild platform-api." };
      return { kind: "error", message: err.message };
    }
    return { kind: "error", message: "The forecast could not be fetched." };
  }
}

export interface ChartForecastState {
  /** the answer for `key`; null until the first one */
  result: ForecastResult | null;
  /**
   * The last ready forecast of this chart. A busy / waiting answer (live strategies come first, or the new bar is not stored yet)
   * does not take it away: the ghost candles stay drawn, marked stale by the panel. Off / unreachable / an error drop it: nothing is drawn then.
   */
  lastReady: ForecastReady | null;
  /** a request is in flight and there is no answer yet for this chart */
  loading: boolean;
}

/**
 * The forecast of one chart while `enabled`: asked at once, then again when it is due (the next closed bar of the
 * interval, or the server's retry hint when it was busy). Nothing is requested while off or for an interval under
 * one minute. Switching coin or interval drops the old answer.
 */
export function useChartForecast(instrumentId: string, interval: string, enabled: boolean): ChartForecastState {
  const active = enabled && canForecast(interval);
  const key = `${instrumentId}|${interval}`;
  const [held, setHeld] = useState<{ key: string; result: ForecastResult; ready: ForecastReady | null } | null>(null);
  useEffect(() => {
    if (!active) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const ctl = new AbortController();
    const run = async () => {
      let result: ForecastResult | null = null;
      try {
        result = await fetchChartForecast(instrumentId, interval, ctl.signal);
      } catch {
        return; // aborted
      }
      if (stopped) return;
      setHeld((old) => {
        const before = old && old.key === key ? old.ready : null;
        let ready: ForecastReady | null = null;
        if (result.kind === "ok") ready = result.forecast.state === "ready" ? result.forecast : result.forecast.state === "busy" || result.forecast.state === "waiting_for_candles" ? before : null;
        return { key, result, ready };
      });
      timer = setTimeout(() => void run(), nextPollSeconds(result, Date.now() / 1000) * 1000);
    };
    void run();
    return () => {
      stopped = true;
      ctl.abort();
      if (timer) clearTimeout(timer);
    };
  }, [active, instrumentId, interval, key]);
  const result = active && held && held.key === key ? held.result : null;
  const lastReady = active && held && held.key === key ? held.ready : null;
  return { result, lastReady, loading: active && result === null };
}
