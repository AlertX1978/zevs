"use client";

// Patch 4.2: the strategy overlays of a Monitor chart. The user toggles them per chart: the strategy's indicators as lines
// on the price scale (oscillators and other scales are listed, not drawn), entry / exit / signal markers, and the live stop
// loss, take profit and trailing lines of the open position. Only strategies that send telemetry (compiler v25+) on this
// coin AND pass the Monitor's strategy filter are offered.

import { useMemo, useState, type ReactNode } from "react";
import type { ChartOverlay } from "@/components/CandleChart";
import { useLatest, useLog, useSeries } from "@/lib/telemetry-hooks";
import { MAX_OVERLAY_LINES, levelLines, lineData, markersFrom, overlayCandidates, type TeleSummary } from "@/lib/telemetry";
import { labelText, resolveLabel, type LabelMap } from "@/lib/strategy-labels";

interface Prefs {
  open: boolean;
  strategyId: string | null;
  /** chosen indicator keys; null = every indicator on the price scale (up to the line cap) */
  keys: string[] | null;
  entries: boolean;
  exits: boolean;
  signals: boolean;
  levels: boolean;
}

const DEFAULTS: Prefs = { open: false, strategyId: null, keys: null, entries: true, exits: true, signals: false, levels: true };

export interface CardOverlay {
  overlay: ChartOverlay | null;
  /** the toggle and its options (null: no strategy with telemetry on this coin) */
  toolbar: ReactNode;
  /** what is drawn, as text (the canvas itself cannot be read) */
  legend: ReactNode;
}

/**
 * The overlay state of one chart card. `strategies` are the telemetry summaries on this card's coin that pass the filter;
 * `chartSeconds` is the length of the chart's candles (telemetry points are placed on candle times).
 */
export function useCardOverlay(strategies: TeleSummary[], chartSeconds: number, labels: LabelMap, enabled: boolean): CardOverlay {
  const [prefs, setPrefs] = useState<Prefs>(DEFAULTS);
  const on = enabled && prefs.open && strategies.length > 0;
  const activeId = on ? (strategies.find((s) => s.strategy_id === prefs.strategyId) ?? strategies[0]).strategy_id : null;
  const latest = useLatest(activeId, on);
  const candidates = useMemo(() => overlayCandidates(latest?.meta ?? null, latest?.bar ?? null), [latest]);
  const chosen = useMemo(() => (prefs.keys ?? candidates.filter((c) => c.onPrice).map((c) => c.key)).filter((k) => candidates.some((c) => c.key === k && c.onPrice)).slice(0, MAX_OVERLAY_LINES), [prefs.keys, candidates]);
  const series = useSeries(activeId, chosen, on);
  const wantMarkers = prefs.entries || prefs.exits || prefs.signals;
  const log = useLog(on && wantMarkers, activeId ?? undefined, ["entry", "exit", "signal"]);
  const barSeconds = latest?.meta?.bs ?? 60;

  const overlay = useMemo<ChartOverlay | null>(() => {
    if (!on || !latest) return null;
    const lines = chosen.map((key) => {
      const c = candidates.find((x) => x.key === key);
      return { key, label: c?.label ?? key, color: c?.color ?? "#f5b84b", data: lineData(series[key], barSeconds, chartSeconds) };
    });
    const markers = wantMarkers && log ? markersFrom(log, barSeconds, chartSeconds, { entries: prefs.entries, exits: prefs.exits, signals: prefs.signals }) : [];
    return { lines, markers, levels: prefs.levels ? levelLines(latest.bar) : [] };
  }, [on, latest, chosen, candidates, series, log, barSeconds, chartSeconds, wantMarkers, prefs.entries, prefs.exits, prefs.signals, prefs.levels]);

  if (strategies.length === 0 || !enabled) return { overlay: null, toolbar: null, legend: null };

  const set = (p: Partial<Prefs>) => setPrefs((old) => ({ ...old, ...p }));
  const nameOf = (id: string) => {
    const label = resolveLabel(id, labels);
    return label ? labelText(label) : id;
  };
  const toolbar = (
    <div className="col gap-6" style={{ marginBottom: 6 }}>
      <div className="row wrap" style={{ gap: 8 }}>
        <button className={`btn sm ${prefs.open ? "primary" : "ghost"}`} aria-pressed={prefs.open} data-testid="overlay-toggle" title="Draw the strategy's indicators, markers and exit lines on this chart" onClick={() => set({ open: !prefs.open })}>
          Strategy overlays{strategies.length > 1 ? ` (${strategies.length})` : ""}
        </button>
        {prefs.open && strategies.length > 1 && (
          <select className="select" aria-label="Overlay strategy" data-testid="overlay-strategy" value={activeId ?? ""} onChange={(e) => set({ strategyId: e.target.value, keys: null })}>
            {strategies.map((s) => <option key={s.strategy_id} value={s.strategy_id}>{nameOf(s.strategy_id)}</option>)}
          </select>
        )}
      </div>
      {prefs.open && (
        <div className="row wrap" style={{ gap: 12, fontSize: 12 }} role="group" aria-label="Overlay options" data-testid="overlay-options">
          {!latest && <span className="dim">Loading the blocks of the strategy…</span>}
          {candidates.map((c) => (
            <label key={c.key} className="check" title={c.onPrice ? c.key : "Another scale than the price (an oscillator): not drawn on the price chart. Its value is in the Decision panel."}>
              <input type="checkbox" data-testid={`overlay-line-${c.key}`} checked={c.onPrice && chosen.includes(c.key)} disabled={!c.onPrice} onChange={() => set({ keys: chosen.includes(c.key) ? chosen.filter((k) => k !== c.key) : [...chosen, c.key] })} />
              <span style={{ color: c.onPrice ? c.color : undefined }}>{c.label}</span>
              {!c.onPrice && <span className="dim"> (other scale, not drawn)</span>}
            </label>
          ))}
          <label className="check"><input type="checkbox" data-testid="overlay-entries" checked={prefs.entries} onChange={() => set({ entries: !prefs.entries })} />Entries</label>
          <label className="check"><input type="checkbox" data-testid="overlay-exits" checked={prefs.exits} onChange={() => set({ exits: !prefs.exits })} />Exits</label>
          <label className="check"><input type="checkbox" data-testid="overlay-signals" checked={prefs.signals} onChange={() => set({ signals: !prefs.signals })} />Signals</label>
          <label className="check"><input type="checkbox" data-testid="overlay-levels" checked={prefs.levels} onChange={() => set({ levels: !prefs.levels })} />Stop / take profit / trail</label>
        </div>
      )}
    </div>
  );
  const levels = overlay?.levels ?? [];
  const legend = on ? (
    <div className="row wrap dim mono" style={{ fontSize: 11, gap: 10, marginTop: 2 }} data-testid="overlay-legend">
      {(overlay?.lines ?? []).map((l) => (
        <span key={l.key} data-testid="overlay-legend-line" data-key={l.key}><span style={{ color: l.color }}>━</span> {l.label}</span>
      ))}
      {overlay && overlay.markers.length > 0 && <span data-testid="overlay-legend-markers">{overlay.markers.length} marker{overlay.markers.length === 1 ? "" : "s"}</span>}
      {levels.map((lv) => (
        <span key={lv.id} data-testid="overlay-legend-level" data-level={lv.id} style={{ color: lv.color }}>{lv.title} {lv.price}</span>
      ))}
      {latest?.bar && !latest.bar.p && prefs.levels && <span data-testid="overlay-legend-flat">flat: no exit lines</span>}
      {latest && latest.age_s !== null && latest.age_s > 300 && <span className="warn" data-testid="overlay-stale">last evaluation {Math.round(latest.age_s / 60)} min ago</span>}
    </div>
  ) : null;
  return { overlay, toolbar, legend };
}
