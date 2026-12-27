"use client";

// Patch D57: React side of the earlier paper sessions in the Monitor's main blocks (see earlier.ts). The per-browser choice
// lives in localStorage and is shared by everything that reads it (the Position history and Orders blocks, and the
// "All paper sessions" line), so a change made in one place is seen at once everywhere, and in other tabs. The sessions are
// fetched on demand, newest first, only while the choice is on and the Monitor is in paper mode; they are loaded again when
// the live paper session changes (the session that just ended now lies below the dividing line, once).

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { isAbort } from "./api";
import { useMonitorNode } from "./monitor-node";
import {
  PENDING_RETRIES,
  PENDING_RETRY_MS,
  appendPage,
  emptyEarlier,
  fetchEarlier,
  fetchEarlierTotals,
  readEarlierPref,
  viewFromPage,
  writeEarlierPref,
  type EarlierKind,
  type EarlierTotals,
  type EarlierView,
  type RowOf,
} from "./earlier";

const listeners = new Set<() => void>();
let attached = false;

function store(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null; // storage disabled
  }
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn);
  if (!attached && typeof window !== "undefined") {
    attached = true;
    window.addEventListener("storage", () => listeners.forEach((l) => l())); // another tab
  }
  return () => {
    listeners.delete(fn);
  };
}

/** `[on, set]`: show the earlier paper sessions in the Monitor's main blocks (on for a browser that never chose). */
export function useEarlierPref(): [boolean, (on: boolean) => void] {
  const on = useSyncExternalStore(
    subscribe,
    () => readEarlierPref(store()),
    () => true,
  );
  const set = useCallback((value: boolean) => {
    writeEarlierPref(store(), value);
    listeners.forEach((l) => l());
  }, []);
  return [on, set];
}

const message = (e: unknown) => (e instanceof Error ? e.message : "request failed");

/**
 * The earlier sessions of one block (`kind`): the newest ones at once, older ones with `more()`. Nothing is requested while
 * `active` is false (real modes, or the choice is off). `sessionKey` is the live paper session: when it changes the first
 * page is read again (the old list stays on screen until the new one arrives, so rows never blink out).
 */
export function useEarlier<K extends EarlierKind>(kind: K, active: boolean, sessionKey: string | null): { view: EarlierView<RowOf<K>>; more: () => void } {
  const node = useMonitorNode();
  const [view, setView] = useState<EarlierView<RowOf<K>>>(() => emptyEarlier());
  const loads = useRef(0);
  const viewRef = useRef(view);
  useEffect(() => {
    viewRef.current = view;
  });

  useEffect(() => {
    const load = ++loads.current;
    if (!active) return;
    const ctl = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let tries = 0;
    const run = () => {
      fetchEarlier(kind, null, ctl.signal, node)
        .then((page) => {
          if (load !== loads.current) return;
          if (page === "unavailable") {
            setView({ ...emptyEarlier(), status: "unavailable" });
            return;
          }
          setView(viewFromPage(page));
          // the session that just ended may not be stored yet: the dashboard says so, ask again in a moment
          if (page.pending > 0 && tries < PENDING_RETRIES) {
            tries++;
            timer = setTimeout(run, PENDING_RETRY_MS);
          } else if (page.pending > 0) {
            setView((v) => ({ ...v, stalled: true }));
          }
        })
        .catch((err: unknown) => {
          if (isAbort(err) || load !== loads.current) return;
          setView((v) => ({ ...v, status: "error", error: message(err), loadingMore: false }));
        });
    };
    run();
    return () => {
      ctl.abort();
      if (timer) clearTimeout(timer);
    };
  }, [kind, active, sessionKey, node]);

  const more = useCallback(() => {
    const current = viewRef.current;
    if (!current.next || current.loadingMore) return;
    const load = loads.current;
    setView((v) => ({ ...v, loadingMore: true, error: null }));
    fetchEarlier(kind, current.next, undefined, node)
      .then((page) => {
        if (load !== loads.current) return;
        setView((v) => (page === "unavailable" ? { ...v, loadingMore: false } : appendPage(v, page)));
      })
      .catch((err: unknown) => {
        if (load !== loads.current) return;
        setView((v) => ({ ...v, loadingMore: false, error: message(err) }));
      });
  }, [kind, node]);

  // nothing is shown (or asked for) while the block is off; the list read last stays in memory for when it is on again
  return { view: active ? view : emptyEarlier(), more };
}

/**
 * The totals of all earlier paper sessions for the "All paper sessions" line (null until known, or when the dashboard does
 * not provide them). `sessionKey` is the live paper session: the totals are read again when it changes, and a read made for
 * another session than the live one is not used.
 */
export function useEarlierTotals(active: boolean, sessionKey: string | null): EarlierTotals | null {
  const node = useMonitorNode();
  const [state, setState] = useState<{ totals: EarlierTotals | null; for: string | null }>({ totals: null, for: null });
  useEffect(() => {
    if (!active) return;
    const ctl = new AbortController();
    fetchEarlierTotals(ctl.signal, node)
      .then((r) => {
        if (r === "unavailable" || !r.ready) setState({ totals: null, for: null });
        else setState({ totals: r.totals, for: r.session?.sid ?? null });
      })
      .catch(() => {
        // the line simply stays as it was (or hidden): it is a summary, not the book
      });
    return () => ctl.abort();
  }, [active, sessionKey, node]);
  // the totals of another live session than the one shown now would count a trade twice, or not at all
  return active && state.totals !== null && state.for === sessionKey ? state.totals : null;
}
