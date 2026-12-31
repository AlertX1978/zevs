"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { ApiError, isAbort } from "./api";

export interface PollState<T> {
  data: T | null;
  error: unknown;
  loading: boolean;
  reload: () => void;
}

/**
 * Run `fn` now and then every `intervalMs` (null = once). `key` re-runs it when it changes.
 * Stale data is kept while reloading; errors never clear the last good value.
 */
export function usePoll<T>(
  fn: (signal: AbortSignal) => Promise<T>,
  intervalMs: number | null,
  key: string | number = "",
  enabled = true,
  stopWhen?: (data: T) => boolean,
): PollState<T> {
  const [state, setState] = useState<{ data: T | null; error: unknown; loading: boolean }>({
    data: null,
    error: null,
    loading: true,
  });
  const fnRef = useRef(fn);
  const stopRef = useRef(stopWhen);
  useEffect(() => {
    fnRef.current = fn;
    stopRef.current = stopWhen;
  });
  const [tick, setTick] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const ctl = new AbortController();
    let failures = 0;
    const run = async () => {
      let done = false;
      let failed = false;
      try {
        const d = await fnRef.current(ctl.signal);
        failures = 0;
        if (!stopped) setState({ data: d, error: null, loading: false });
        done = !!stopRef.current?.(d);
      } catch (e) {
        if (!stopped && !isAbort(e)) {
          setState((s) => ({ ...s, error: e, loading: false }));
          failed = true;
          failures++;
          // the resource is gone: polling it again can never succeed
          if (e instanceof ApiError && e.status === 404) done = true;
        }
      }
      if (!stopped && !done && intervalMs) {
        // back off while the endpoint keeps failing (x2 per failure, capped at 30 s)
        const delay = failed ? Math.min(30000, intervalMs * 2 ** Math.min(failures, 6)) : intervalMs;
        timer = setTimeout(run, delay);
      }
    };
    void run();
    return () => {
      stopped = true;
      ctl.abort();
      if (timer) clearTimeout(timer);
    };
  }, [intervalMs, key, tick, enabled]);

  const reload = useCallback(() => setTick((t) => t + 1), []);
  return { ...state, reload };
}

/** Ticks every second; used for elapsed-time displays. */
export function useNow(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs]);
  return now;
}

/** Debounced copy of a value. */
export function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const id = setTimeout(() => setV(value), ms);
    return () => clearTimeout(id);
  }, [value, ms]);
  return v;
}

/** below this width the columns of a page go below each other (the same query as in globals.css) */
const NARROW_WINDOW = "(max-width: 899.98px)";

function onNarrowWindow(change: () => void) {
  const query = window.matchMedia(NARROW_WINDOW);
  query.addEventListener("change", change);
  return () => query.removeEventListener("change", change);
}

export function useNarrowWindow(): boolean {
  return useSyncExternalStore(onNarrowWindow, () => window.matchMedia(NARROW_WINDOW).matches, () => false);
}
