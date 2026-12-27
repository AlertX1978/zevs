"use client";

// Patch 4.2 + 4.3: polling hooks for the strategy telemetry (the dashboard serves it read-only over GET).

import { useRef } from "react";
import { ApiError } from "./api";
import { usePoll } from "./hooks";
import { lastTimes, mergeSeries, planRequests } from "./indicators";
import { useMonitorNode } from "./monitor-node";
import {
  TelemetryUnavailable,
  fetchLatest,
  fetchLog,
  fetchSeries,
  fetchSummary,
  type TeleLatest,
  type TeleLogEntry,
  type TeleSeries,
  type TeleSummary,
} from "./telemetry";

export const SUMMARY_MS = 5000;
export const LATEST_MS = 3000;
export const SERIES_MS = 6000;
export const LOG_MS = 4000;
export const LOG_LIMIT = 500;

/** an older dashboard answers 404: surface it as an ApiError so `usePoll` stops asking */
async function guard<T>(run: () => Promise<T>): Promise<T> {
  try {
    return await run();
  } catch (e) {
    if (e instanceof TelemetryUnavailable) throw new ApiError(404, "telemetry_unavailable", e.message);
    throw e;
  }
}

export interface Summary {
  rows: TeleSummary[] | null;
  /** an older dashboard without the endpoints */
  unavailable: boolean;
}

/** Which strategies send telemetry (every few seconds). */
export function useTelemetrySummary(enabled = true): Summary {
  const node = useMonitorNode();
  const poll = usePoll((signal) => guard(() => fetchSummary(signal, node)), SUMMARY_MS, `summary:${node}`, enabled);
  return { rows: poll.data, unavailable: poll.error instanceof ApiError && poll.error.status === 404 };
}

/** The latest evaluation (block values, table, newest log entries) of one strategy. */
export function useLatest(strategyId: string | null, enabled = true): TeleLatest | null {
  const node = useMonitorNode();
  const poll = usePoll((signal) => guard(() => fetchLatest(strategyId ?? "", signal, node)), LATEST_MS, `latest:${node}:${strategyId}`, enabled && !!strategyId);
  return poll.data && poll.data.strategy_id === strategyId ? poll.data : null;
}

/** The series of some block values of one strategy (chart overlays). */
export function useSeries(strategyId: string | null, keys: string[], enabled = true): TeleSeries {
  const node = useMonitorNode();
  const key = `series:${node}:${strategyId}:${keys.join(",")}`;
  const wanted = enabled && !!strategyId && keys.length > 0;
  const poll = usePoll((signal) => guard(() => fetchSeries(strategyId ?? "", keys, signal, node)), SERIES_MS, key, wanted);
  return wanted && poll.data ? poll.data : {};
}

/**
 * Patch D77: the series of the indicator outputs of one strategy for the Indicators block, kept up to date with the existing series
 * poll (`SERIES_MS`, no faster loop): the first answer is everything the Monitor service holds, then each poll asks only for what
 * is newer than what is held (keys asked in groups of 8, the endpoint's limit). The held rows restart when the strategy, the node,
 * the graph (a redeploy on the same id) or the list of keys changes. `loaded`: the first answer for these keys has arrived.
 */
export function useIndicatorSeries(strategyId: string | null, graph: string, keys: string[], enabled = true): { series: TeleSeries; loaded: boolean } {
  const node = useMonitorNode();
  const key = `indseries:${node}:${strategyId}:${graph}:${keys.join(",")}`;
  const wanted = enabled && !!strategyId && keys.length > 0;
  const held = useRef<{ key: string; data: TeleSeries }>({ key: "", data: {} });
  const poll = usePoll(
    async (signal) => {
      if (held.current.key !== key) held.current = { key, data: {} };
      const mine = held.current;
      for (const req of planRequests(keys, lastTimes(mine.data))) {
        const got = await guard(() => fetchSeries(strategyId ?? "", req.keys, signal, node, req.since));
        if (held.current !== mine) break; // the key changed while the answer was on its way
        mine.data = mergeSeries(mine.data, got);
      }
      return { key, data: mine.data };
    },
    SERIES_MS,
    key,
    wanted,
  );
  const ok = wanted && poll.data !== null && poll.data.key === key;
  return { series: ok ? poll.data!.data : {}, loaded: ok };
}

/** The newest decision-log entries, all strategies (filtered by the caller) or one. */
export function useLog(enabled = true, strategyId?: string, kinds?: string[]): TeleLogEntry[] | null {
  const node = useMonitorNode();
  const key = `log:${node}:${strategyId ?? ""}:${(kinds ?? []).join(",")}`;
  const poll = usePoll((signal) => guard(() => fetchLog({ strategyId, kinds, limit: LOG_LIMIT }, signal, node)), LOG_MS, key, enabled);
  return poll.data;
}
