"use client";

// The reusable instrument picker (Patch 1.2): searches the synchronized Bybit instrument registry
// (GET /api/instruments) with filters (product, quote coin, trading status, minimum 24 h turnover),
// favourites and single or multi selection. Used by Data downloads, the Builder's Bars block, the Deploy
// wizard and Settings -> Market data. `InstrumentPickerDialog` wraps it in a modal for the places where
// there is no room for it inline.

import { useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, api } from "@/lib/api";
import { useDebounced, usePoll } from "@/lib/hooks";
import { timeAgo } from "@/lib/format";
import {
  DEFAULT_FILTERS,
  PAGE_SIZE,
  PRODUCTS,
  STATUS_CHOICES,
  TURNOVER_CHOICES,
  customCandidate,
  fmtTurnover,
  instrumentsQuery,
  toggleSelection,
  type PickerFilters,
} from "@/lib/instruments";
import type { InstrumentList, InstrumentSync, Product, RegistryInstrument } from "@/lib/types";
import { useToast } from "@/components/Providers";
import { Alert, Badge, Modal, Spinner } from "@/components/ui";

export interface InstrumentPickerProps {
  mode: "single" | "multi";
  /** the selected instrument ids */
  value: string[];
  onChange: (ids: string[]) => void;
  /** multi mode: the most instruments that can be selected */
  max?: number;
  /** restrict the product (the filter is then fixed) */
  lockProduct?: Product | null;
  /** let the user use a typed id that is not in the registry (not for recording) */
  allowCustom?: boolean;
  /** an extra badge per row (Deploy: "no catalog data") */
  flag?: (row: RegistryInstrument) => ReactNode;
  /** the registry only offers instruments in this status by default */
  defaultStatus?: string;
  label?: string;
  /** instruments listed first and marked (Backtest: the ones with stored data) */
  pinned?: string[];
  pinnedLabel?: string;
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function bare(id: string): RegistryInstrument {
  return { instrument_id: id, status: "", delisted: false, base_coin: "", quote_coin: "", turnover_24h: 0, max_leverage: null } as RegistryInstrument;
}

function statusBadge(row: RegistryInstrument) {
  if (row.delisted) return <Badge kind="bad">delisted</Badge>;
  return <Badge kind={row.status === "Trading" ? "ok" : "warn"}>{row.status}</Badge>;
}

export function InstrumentPicker({ mode, value, onChange, max = Infinity, lockProduct = null, allowCustom = false, flag, defaultStatus = "Trading", label = "Instruments", pinned = [], pinnedLabel = "stored data" }: InstrumentPickerProps) {
  const toast = useToast();
  const [filters, setFilters] = useState<PickerFilters>({ ...DEFAULT_FILTERS, status: defaultStatus, product: lockProduct ?? "" });
  const effective: PickerFilters = { ...filters, product: lockProduct ?? filters.product };
  const dq = useDebounced(effective.q, 250);
  const query = instrumentsQuery({ ...effective, q: dq });
  const list = usePoll<InstrumentList>((signal) => api.get(`/instruments?${query}`, { signal }), null, query);
  const [favOverride, setFavOverride] = useState<Record<string, boolean>>({});
  const [syncing, setSyncing] = useState(false);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const data = list.data;
  const found = data?.instruments ?? [];
  // pinned first; one that the page of results does not hold is shown with its id alone
  const needle = dq.trim().toUpperCase();
  const first = pinned
    .filter((id) => id.includes(needle))
    .map((id) => found.find((r) => r.instrument_id === id) ?? bare(id));
  const rows = [...first, ...found.filter((r) => !pinned.includes(r.instrument_id))];
  const sync: InstrumentSync | undefined = data?.sync;
  const isFav = (r: RegistryInstrument) => favOverride[r.instrument_id] ?? r.favorite;
  const set = (patch: Partial<PickerFilters>) => setFilters((f) => ({ ...f, ...patch }));
  const full = mode === "multi" && value.length >= max;
  const custom = allowCustom ? customCandidate(effective.q, lockProduct) : null;
  const customShown = custom !== null && !rows.some((r) => r.instrument_id === custom) && !value.includes(custom);

  function pick(id: string) {
    onChange(toggleSelection(value, id, mode, max));
  }

  async function toggleFavorite(row: RegistryInstrument) {
    const next = !isFav(row);
    setFavOverride((o) => ({ ...o, [row.instrument_id]: next }));
    try {
      await api.put("/instruments/favorites", { instrument_id: row.instrument_id, favorite: next });
      if (effective.favoritesOnly) list.reload();
    } catch (e) {
      setFavOverride((o) => ({ ...o, [row.instrument_id]: !next }));
      toast.error(e, "Could not change the favourite");
    }
  }

  async function syncNow() {
    setSyncing(true);
    try {
      try {
        await api.post("/instruments/sync");
      } catch (e) {
        // 409: a sync is already running (the scheduler's or another tab's): just wait for it
        if (!(e instanceof ApiError && e.status === 409)) throw e;
      }
      for (let i = 0; i < 180 && alive.current; i++) {
        await sleep(1000);
        const s = await api.get<InstrumentSync>("/instruments/sync");
        if (!s.running) break;
      }
      if (alive.current) {
        list.reload();
        toast.success("Instruments synchronized");
      }
    } catch (e) {
      toast.error(e, "Sync failed");
    } finally {
      if (alive.current) setSyncing(false);
    }
  }

  const failing = sync && sync.ok === false;
  return (
    <div className="col gap-8" data-testid="instrument-picker" style={{ minWidth: 0 }}>
      {mode === "multi" && (
        <div className="row wrap" style={{ gap: 6 }} aria-label={`Selected ${label.toLowerCase()}`}>
          {value.length === 0 && <span className="dim" style={{ fontSize: 12 }}>nothing selected</span>}
          {value.map((id) => (
            <span key={id} className="chip">
              {id}
              <button aria-label={`Remove ${id}`} onClick={() => onChange(value.filter((x) => x !== id))}>×</button>
            </span>
          ))}
          {Number.isFinite(max) && <span className="dim mono" style={{ fontSize: 11.5 }}>{value.length}/{max}</span>}
        </div>
      )}
      <div className="row wrap" style={{ gap: 6 }}>
        <input
          className="input mono"
          style={{ flex: "1 1 180px", minWidth: 140 }}
          placeholder="Search BTC, ETHUSDT, DOGE…"
          aria-label="Search instruments"
          value={filters.q}
          onChange={(e) => set({ q: e.target.value })}
          spellCheck={false}
        />
        <select className="select" aria-label="Product" value={lockProduct ?? filters.product} disabled={!!lockProduct} onChange={(e) => set({ product: e.target.value as Product | "", quote: "" })}>
          <option value="">All products</option>
          {PRODUCTS.map((p) => (
            <option key={p} value={p}>{p}</option>
          ))}
        </select>
        <select className="select" aria-label="Quote coin" value={filters.quote} onChange={(e) => set({ quote: e.target.value })}>
          <option value="">Any quote</option>
          {(data?.quote_coins ?? []).map((q) => (
            <option key={q} value={q}>{q}</option>
          ))}
        </select>
        <select className="select" aria-label="Trading status" value={filters.status} onChange={(e) => set({ status: e.target.value })}>
          {STATUS_CHOICES.map((s) => (
            <option key={s.label} value={s.value}>{s.label}</option>
          ))}
        </select>
        <select className="select" aria-label="Minimum 24 h turnover" value={filters.minTurnover} onChange={(e) => set({ minTurnover: Number(e.target.value) })}>
          {TURNOVER_CHOICES.map((t) => (
            <option key={t.value} value={t.value}>{t.label}</option>
          ))}
        </select>
        <label className="row" style={{ gap: 6, fontSize: 12.5 }}>
          <input type="checkbox" checked={filters.favoritesOnly} onChange={(e) => set({ favoritesOnly: e.target.checked })} />
          Favourites
        </label>
      </div>

      <div className="row wrap dim" style={{ fontSize: 11.5, gap: 8 }} data-testid="picker-sync-line">
        {sync ? (
          <span>
            Registry: {sync.total} instruments ({sync.trading} trading{sync.delisted ? `, ${sync.delisted} delisted` : ""}) · {sync.last_ok ? `synced ${timeAgo(sync.last_ok)}` : "never synchronized"}
          </span>
        ) : (
          <span>Registry…</span>
        )}
        {failing && <Badge kind="warn">last sync incomplete</Badge>}
        <div className="sp" />
        <button className="btn sm" disabled={syncing || sync?.running} onClick={() => void syncNow()} title="Re-read the instruments and 24 h turnover from Bybit's public API">
          {(syncing || sync?.running) && <span className="spinner" />}Sync now
        </button>
      </div>

      {list.error && !data ? <Alert kind="bad">Could not load the instruments.</Alert> : null}
      {data && data.total === 0 && sync && sync.total === 0 && (
        <Alert kind="info">The instrument registry is empty. It fills on the first sync (a few seconds): press <b>Sync now</b>.</Alert>
      )}

      <div className="tbl-wrap" style={{ maxHeight: 320, overflow: "auto" }}>
        <table className="tbl" aria-label="Instruments">
          <thead>
            <tr>
              <th style={{ width: 28 }} />
              <th style={{ width: 28 }} />
              <th>Instrument</th>
              <th>Status</th>
              <th className="num" title="24 h turnover in the quote coin">24 h turnover</th>
              <th className="num">Max lev.</th>
            </tr>
          </thead>
          <tbody>
            {list.loading && !data && (
              <tr>
                <td colSpan={6} className="empty"><Spinner label="Loading…" /></td>
              </tr>
            )}
            {data && rows.length === 0 && !customShown && (
              <tr>
                <td colSpan={6} className="empty">No instrument matches the filters.</td>
              </tr>
            )}
            {customShown && custom && (
              <tr>
                <td colSpan={6}>
                  <button className="btn sm" disabled={full} onClick={() => pick(custom)}>
                    Use {custom}
                  </button>
                  <span className="dim" style={{ marginLeft: 8, fontSize: 11.5 }}>not in the registry</span>
                </td>
              </tr>
            )}
            {rows.map((r) => {
              const on = value.includes(r.instrument_id);
              const blocked = !on && full;
              return (
                <tr key={r.instrument_id} className={on ? "sel" : ""} data-testid={`picker-row-${r.instrument_id}`}>
                  <td>
                    <input
                      type={mode === "single" ? "radio" : "checkbox"}
                      checked={on}
                      disabled={blocked}
                      aria-label={`Select ${r.instrument_id}`}
                      onChange={() => pick(r.instrument_id)}
                    />
                  </td>
                  <td>
                    <button className="btn ghost icon sm" aria-label={`${isFav(r) ? "Unstar" : "Star"} ${r.instrument_id}`} aria-pressed={isFav(r)} onClick={() => void toggleFavorite(r)} style={{ color: isFav(r) ? "var(--warn, #e0b341)" : undefined }}>
                      {isFav(r) ? "★" : "☆"}
                    </button>
                  </td>
                  <td>
                    <span className="mono" style={{ fontWeight: 600 }}>{r.instrument_id}</span>
                    {r.base_coin && <span className="dim" style={{ marginLeft: 6, fontSize: 11 }}>{r.base_coin}/{r.quote_coin}</span>}
                    {pinned.includes(r.instrument_id) && (
                      <span style={{ marginLeft: 6 }}>
                        <Badge kind="ok">{pinnedLabel}</Badge>
                      </span>
                    )}
                    {flag?.(r)}
                  </td>
                  <td>{r.status ? statusBadge(r) : null}</td>
                  <td className="num mono">{fmtTurnover(r.turnover_24h)}</td>
                  <td className="num mono">{r.max_leverage ? `${r.max_leverage}x` : "—"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {data && data.total > rows.length && (
        <div className="dim" style={{ fontSize: 11.5 }}>
          Showing {rows.length} of {data.total} (limit {PAGE_SIZE}): refine the search or the filters.
        </div>
      )}
      {full && <div className="dim" style={{ fontSize: 11.5 }}>Limit of {max} reached: remove one to add another.</div>}
    </div>
  );
}

/** The picker in a modal, with a Done button. In single mode a click on a row selects it and closes. */
export function InstrumentPickerDialog({ title, onClose, ...picker }: { title: string; onClose: () => void } & InstrumentPickerProps) {
  return (
    <Modal
      title={title}
      wide
      onClose={onClose}
      footer={
        <button className="btn primary" onClick={onClose}>
          Done
        </button>
      }
    >
      <InstrumentPicker
        {...picker}
        onChange={(ids) => {
          picker.onChange(ids);
          if (picker.mode === "single") onClose();
        }}
      />
    </Modal>
  );
}
