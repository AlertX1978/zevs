"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";
import {
  PANEL_KEY_PREFIX,
  clampWidth,
  clearStoredWidth,
  dragWidth,
  keyWidth,
  panelMax,
  panelMin,
  parseStored,
  readStoredWidth,
  writeStoredWidth,
  type Edge,
  type PanelCfg,
} from "@/lib/resizable";

// Patch D12. One in-memory cache per panel id, backed by localStorage (zsl.panel.<id>). useSyncExternalStore
// gives the server render (and the first client render) the default width, then the stored one: no layout
// flicker beyond that one hydration step.
const cache = new Map<string, number | null>();
const listeners = new Set<() => void>();
let storageHooked = false;

function emit() {
  listeners.forEach((l) => l());
}

function subscribe(cb: () => void) {
  listeners.add(cb);
  if (!storageHooked && typeof window !== "undefined") {
    storageHooked = true;
    // another tab changed (or reset) a width
    window.addEventListener("storage", (e) => {
      if (e.key === null) cache.clear();
      else if (e.key.startsWith(PANEL_KEY_PREFIX)) cache.set(e.key.slice(PANEL_KEY_PREFIX.length), parseStored(e.newValue));
      emit();
    });
  }
  return () => {
    listeners.delete(cb);
  };
}

/** window.localStorage itself can throw (blocked site data): then widths just live in memory for the session */
function safeStorage(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

function stored(id: string): number | null {
  if (!cache.has(id)) cache.set(id, readStoredWidth(safeStorage(), id));
  return cache.get(id) ?? null;
}

function subscribeViewport(cb: () => void) {
  window.addEventListener("resize", cb);
  return () => window.removeEventListener("resize", cb);
}

export interface PanelState {
  id: string;
  /** the width to render (px), always inside [min, max] for the current window */
  width: number;
  min: number;
  max: number;
  def: number;
  /** the width the user asked for, before any container-based limit (what fitPanels starts from) */
  wanted: number;
  /** set the width; persist=false while a drag is running */
  set: (width: number, persist?: boolean) => void;
  reset: () => void;
}

/** Resizable width of one side panel: clamped to [min, max of the viewport], remembered per panel id. */
export function useResizablePanel(id: string, cfg: PanelCfg): PanelState {
  const saved = useSyncExternalStore(subscribe, () => stored(id), () => null);
  const viewport = useSyncExternalStore(subscribeViewport, () => window.innerWidth, () => 1440);
  const min = panelMin(cfg);
  const max = panelMax(cfg, viewport);
  const width = clampWidth(saved ?? cfg.def, min, max);
  const wanted = clampWidth(saved ?? cfg.def, min, panelMax({ ...cfg, maxAbs: undefined }, viewport));
  return {
    id,
    width,
    min,
    max,
    def: cfg.def,
    wanted,
    set(next, persist = true) {
      const w = clampWidth(next, min, max);
      cache.set(id, w);
      if (persist) writeStoredWidth(safeStorage(), id, w);
      emit();
    },
    reset() {
      cache.set(id, null);
      clearStoredWidth(safeStorage(), id);
      emit();
    },
  };
}

/** The same panel with a fitted width and a container-based maximum (drag and keys clamp to it). */
export function limitPanel(p: PanelState, width: number, max: number): PanelState {
  const m = Math.max(p.min, max);
  return { ...p, width: clampWidth(width, p.min, m), max: m, set: (w, persist) => p.set(clampWidth(w, p.min, m), persist) };
}

/** Width of an element, kept up to date with a ResizeObserver (null until measured). Use the ref callback. */
export function useElementWidth(): [number | null, (el: HTMLElement | null) => void] {
  const [w, setW] = useState<number | null>(null);
  const ro = useRef<ResizeObserver | null>(null);
  const ref = useCallback((el: HTMLElement | null) => {
    ro.current?.disconnect();
    ro.current = null;
    if (!el) return;
    const measure = () => setW(Math.round(el.getBoundingClientRect().width));
    measure();
    ro.current = new ResizeObserver(measure);
    ro.current.observe(el);
  }, []);
  return [w, ref];
}

/** The drag handle: a focusable vertical separator on the inner edge of the panel. */
export function ResizeHandle({ panel, edge, label }: { panel: PanelState; edge: Edge; label: string }) {
  const drag = useRef<{ x: number; w: number; last: number; dirty: boolean } | null>(null);
  const raf = useRef(0);
  const panelRef = useRef(panel);
  const endRef = useRef<(commit: boolean) => void>(() => {});
  const blurRef = useRef<() => void>(() => {});

  useEffect(() => {
    panelRef.current = panel;
  });
  useEffect(() => {
    const onBlur = () => end(true);
    // every way a drag can finish: release, cancel, lost capture, window blur, no button on a move, unmount
    function end(commit: boolean) {
      const d = drag.current;
      if (!d) return;
      drag.current = null;
      cancelAnimationFrame(raf.current);
      document.body.classList.remove("rp-dragging");
      window.removeEventListener("blur", onBlur);
      if (!d.dirty) return; // a plain click: nothing moved, no write (a default stays a default)
      if (commit && d.last !== d.w) panelRef.current.set(d.last);
      else panelRef.current.set(d.w, false); // cancelled or dragged back to the start: no storage write
    }
    endRef.current = end;
    blurRef.current = onBlur;
    return () => end(false);
  }, []);

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { x: e.clientX, w: panel.width, last: panel.width, dirty: false };
    document.body.classList.add("rp-dragging");
    window.addEventListener("blur", blurRef.current);
  };
  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d) return;
    if ((e.buttons & 1) === 0) {
      endRef.current(true); // the button was released somewhere we did not see
      return;
    }
    const w = dragWidth(d.w, e.clientX - d.x, edge, panel.min, panel.max);
    d.last = w;
    d.dirty = true;
    cancelAnimationFrame(raf.current);
    raf.current = requestAnimationFrame(() => panel.set(w, false));
  };
  const onPointerUp = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d) return;
    d.last = dragWidth(d.w, e.clientX - d.x, edge, panel.min, panel.max);
    d.dirty ||= d.last !== d.w;
    endRef.current(true);
    if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
  };
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const w = keyWidth(e.key, panel.width, edge, panel.min, panel.max);
    if (w === null) return;
    e.preventDefault();
    panel.set(w);
  };

  return (
    <div
      className={`rp-handle rp-${edge}`}
      role="separator"
      aria-orientation="vertical"
      aria-label={`Resize ${label}`}
      aria-valuenow={panel.width}
      aria-valuetext={`${panel.width} px`}
      aria-valuemin={panel.min}
      aria-valuemax={panel.max}
      tabIndex={0}
      title="Drag to resize, double-click to reset"
      data-testid={`resize-${panel.id}`}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={() => endRef.current(false)}
      onLostPointerCapture={() => endRef.current(true)}
      onDoubleClick={panel.reset}
      onKeyDown={onKeyDown}
    />
  );
}

/**
 * Wraps a grid-child panel and adds the handle on its inner edge. The page owns the grid column and applies
 * panel.width to it (a CSS variable on the grid container); this wrapper only hosts the handle.
 * gap: the panel sits next to a grid gap instead of a border, so the handle is centred in the gap.
 */
export function ResizablePanel({ panel, edge, label, gap, children }: { panel: PanelState; edge: Edge; label: string; gap?: boolean; children: ReactNode }) {
  return (
    <div className={`rp${gap ? " rp-gap" : ""}`}>
      {children}
      <ResizeHandle panel={panel} edge={edge} label={label} />
    </div>
  );
}
