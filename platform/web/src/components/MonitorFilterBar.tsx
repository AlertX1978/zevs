"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { FILTER_STORAGE_KEY, NO_FILTER, filterToQuery, isFiltering, loadPinned, loadStoredFilter, parseFilterQuery, savePinned, saveFilter, summaryText, toggle, type FilterOption, type MonitorFilter } from "@/lib/monitor-filter";

// Patch 4.4. The Monitor's strategy / coin filter: its state (URL query + localStorage, per browser) and the bar.

interface FilterState {
  filter: MonitorFilter;
  pinned: string[];
}

const SERVER_STATE: FilterState = { filter: NO_FILTER, pinned: [] };
let state: FilterState | null = null;
const listeners = new Set<() => void>();

/** window.localStorage itself can throw (blocked site data): then the choice just lives in the URL and in memory */
function safeStorage(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

function current(): FilterState {
  if (state === null) {
    const store = safeStorage();
    state = { filter: parseFilterQuery(window.location.search) ?? loadStoredFilter(store) ?? NO_FILTER, pinned: loadPinned(store) };
  }
  return state;
}

function subscribe(cb: () => void) {
  listeners.add(cb);
  const onStorage = (e: StorageEvent) => {
    if (e.key === FILTER_STORAGE_KEY || e.key === null) {
      state = null; // another tab changed it: read it again
      listeners.forEach((l) => l());
    }
  };
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(cb);
    window.removeEventListener("storage", onStorage);
  };
}

const noSubscribe = () => () => {};

export interface MonitorFilterApi {
  filter: MonitorFilter;
  setFilter: (f: MonitorFilter) => void;
  pinned: string[];
  togglePin: (instrumentId: string) => void;
  /** false while the page is server-rendered / hydrating (the stored choice is not read yet) */
  ready: boolean;
}

/** The Monitor's filter: the URL query wins over the stored choice; every change is written to both. */
export function useMonitorFilter(): MonitorFilterApi {
  const s = useSyncExternalStore(subscribe, current, () => SERVER_STATE);
  const ready = useSyncExternalStore(noSubscribe, () => true, () => false);
  const setFilter = useCallback((f: MonitorFilter) => {
    state = { ...current(), filter: f };
    saveFilter(safeStorage(), f);
    listeners.forEach((l) => l());
  }, []);
  const togglePin = useCallback((id: string) => {
    const next = toggle(current().pinned, id);
    state = { ...current(), pinned: next };
    savePinned(safeStorage(), next);
    listeners.forEach((l) => l());
  }, []);
  // keep the address in step (shareable); not before the stored choice has been read
  useEffect(() => {
    if (!ready) return;
    const q = filterToQuery(s.filter, window.location.search);
    if (q !== window.location.search) window.history.replaceState(window.history.state, "", `${window.location.pathname}${q}${window.location.hash}`);
  }, [ready, s.filter]);
  return { filter: s.filter, setFilter, pinned: s.pinned, togglePin, ready };
}

function MultiSelect({ label, id, options, selected, onChange, testId }: { label: string; id: string; options: FilterOption[]; selected: string[]; onChange: (next: string[]) => void; testId: string }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) setOpen(false);
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", esc);
    };
  }, [open]);
  return (
    <div className="mon-filter-dd" ref={box} data-testid={testId}>
      <span className="dim" style={{ fontSize: 12 }} id={`${id}-label`}>{label}</span>
      <button type="button" className={`btn sm ${selected.length > 0 ? "primary" : ""}`} aria-haspopup="true" aria-expanded={open} aria-labelledby={`${id}-label ${id}-btn`} id={`${id}-btn`} data-testid={`${testId}-button`} onClick={() => setOpen((v) => !v)}>
        {summaryText(selected, options)} ▾
      </button>
      {open && (
        <div className="mon-filter-pop" role="group" aria-label={label}>
          <label className="check">
            <input type="checkbox" checked={selected.length === 0} onChange={() => onChange([])} />
            All
          </label>
          {options.length === 0 && <div className="dim" style={{ fontSize: 12, padding: "2px 4px" }}>Nothing to choose yet.</div>}
          {options.map((o) => (
            <label key={o.value} className="check" title={o.title}>
              <input type="checkbox" checked={selected.includes(o.value)} onChange={() => onChange(toggle(selected, o.value))} data-value={o.value} />
              {o.label}
              {o.missing ? <span className="dim"> (not seen now)</span> : null}
            </label>
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * The filter bar above the charts: strategies (deployments, named like the D20 / 3.2 labels) and coins, multi-select,
 * "All" by default. It restricts the charts, positions, orders, events, the Deployments panel, the P&L table and the
 * strategy curves; balances and the account equity curve are the account's and are not filtered.
 */
export function MonitorFilterBar({ filter, onChange, strategies, coins, fixedStrategy = false }: { filter: MonitorFilter; onChange: (f: MonitorFilter) => void; strategies: FilterOption[]; coins: FilterOption[]; fixedStrategy?: boolean }) {
  // Patch D75: in a strategy tab the strategy is fixed (the tab is the strategy): only the coins of the deployment can be chosen
  const active = fixedStrategy ? filter.coins.length > 0 : isFiltering(filter);
  return (
    <div className="mon-bar mon-filter" role="group" aria-label="Filter" data-testid="monitor-filter" data-active={active ? "yes" : "no"}>
      {!fixedStrategy && <MultiSelect label="Strategies" id="mon-f-strat" options={strategies} selected={filter.strategies} onChange={(next) => onChange({ ...filter, strategies: next })} testId="filter-strategies" />}
      <MultiSelect label="Coins" id="mon-f-coin" options={coins} selected={filter.coins} onChange={(next) => onChange({ ...filter, coins: next })} testId="filter-coins" />
      {active && <button type="button" className="btn sm ghost" onClick={() => onChange(fixedStrategy ? { ...filter, coins: [] } : NO_FILTER)} data-testid="filter-clear">Clear filter</button>}
      {active && !fixedStrategy && (
        <span className="dim" style={{ fontSize: 12 }} data-testid="filter-note">
          Showing {[filter.strategies.length ? `${filter.strategies.length} strateg${filter.strategies.length === 1 ? "y" : "ies"}` : "", filter.coins.length ? `${filter.coins.length} coin${filter.coins.length === 1 ? "" : "s"}` : ""].filter(Boolean).join(" · ")}
. Balances and the account equity are not filtered.
        </span>
      )}
    </div>
  );
}
