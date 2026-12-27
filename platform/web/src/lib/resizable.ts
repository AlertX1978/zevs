// Patch D12: flexible-width side panels. Pure helpers (clamp, storage, keyboard) behind the
// useResizablePanel hook in components/ResizablePanel.tsx, kept free of React/DOM so node --test covers them.

import { readMigrated, removeBoth } from "./storage-migrate.ts";

export const PANEL_KEY_PREFIX = "zsl.panel.";
/** the prefix before patch D67b: read once, copied to the new key, removed (see storage-migrate.ts) */
export const OLD_PANEL_KEY_PREFIX = "nsl.panel.";
export const KEY_STEP = 16;
/** hard floor of the minimum (px): a panel never gets narrower than this whatever the config says */
export const ABS_MIN = 120;
/** which side of the panel the drag handle sits on: "right" for a left-hand panel, "left" for a right-hand one */
export type Edge = "left" | "right";

export interface PanelCfg {
  /** default width (px), also what a double click restores */
  def: number;
  /** minimum width (px), default 200 */
  min?: number;
  /** maximum as a fraction of the viewport width, default 0.6 */
  maxFrac?: number;
  /** optional absolute maximum (px) on top of maxFrac */
  maxPx?: number;
  /** px of the viewport that must stay free for the rest of the layout */
  reserve?: number;
  /** absolute maximum (px) from the real container (e.g. the grid minus the column that must keep its room) */
  maxAbs?: number;
}

export const DEFAULT_MIN = 200;
export const DEFAULT_MAX_FRAC = 0.6;

export function panelMin(cfg: PanelCfg): number {
  return Math.max(ABS_MIN, Math.round(cfg.min ?? DEFAULT_MIN));
}

/** The largest allowed width for this viewport width; never below the minimum. */
export function panelMax(cfg: PanelCfg, viewport: number): number {
  const min = panelMin(cfg);
  let max = viewport * (cfg.maxFrac ?? DEFAULT_MAX_FRAC);
  if (cfg.maxPx !== undefined) max = Math.min(max, cfg.maxPx);
  if (cfg.reserve) max = Math.min(max, viewport - cfg.reserve);
  if (cfg.maxAbs !== undefined) max = Math.min(max, cfg.maxAbs);
  return Math.max(min, Math.floor(max));
}

export function clampWidth(width: number, min: number, max: number): number {
  if (!Number.isFinite(width)) return min;
  return Math.min(Math.max(Math.round(width), min), Math.max(min, max));
}

export const storageKey = (id: string) => PANEL_KEY_PREFIX + id;
export const oldStorageKey = (id: string) => OLD_PANEL_KEY_PREFIX + id;

/** Stored value -> width, or null when absent or not a sane number (never throws). */
export function parseStored(raw: string | null | undefined): number | null {
  if (raw === null || raw === undefined || !/^\d{2,5}(\.\d+)?$/.test(raw.trim())) return null;
  const n = Number(raw);
  return Number.isFinite(n) && n >= ABS_MIN ? Math.round(n) : null;
}

type Store = Pick<Storage, "getItem" | "setItem" | "removeItem">;

export function readStoredWidth(storage: Store | null | undefined, id: string): number | null {
  try {
    return parseStored(readMigrated(storage, storageKey(id), oldStorageKey(id)));
  } catch {
    return null; // storage blocked or unavailable
  }
}

export function writeStoredWidth(storage: Store | null | undefined, id: string, width: number): void {
  try {
    storage?.setItem(storageKey(id), String(Math.round(width)));
  } catch {
    /* quota or blocked: the width just is not remembered */
  }
}

export function clearStoredWidth(storage: Store | null | undefined, id: string): void {
  try {
    removeBoth(storage, storageKey(id), oldStorageKey(id));
  } catch {
    /* ignore */
  }
}

/** Width after dragging the handle by dx px (the handle moves with the pointer). */
export function dragWidth(startWidth: number, dx: number, edge: Edge, min: number, max: number): number {
  return clampWidth(edge === "right" ? startWidth + dx : startWidth - dx, min, max);
}

/**
 * Keyboard: the arrow moves the HANDLE, so on the right edge of a left panel ArrowRight widens it and on the
 * left edge of a right panel ArrowLeft widens it. Home/End jump to the minimum/maximum. null = not our key.
 */
export function keyWidth(key: string, width: number, edge: Edge, min: number, max: number, step = KEY_STEP): number | null {
  if (key === "ArrowRight") return clampWidth(edge === "right" ? width + step : width - step, min, max);
  if (key === "ArrowLeft") return clampWidth(edge === "right" ? width - step : width + step, min, max);
  if (key === "Home") return min;
  if (key === "End") return max;
  return null;
}

/**
 * Fit side panels into a container so the middle (canvas) keeps canvasMin px: when the wanted widths do not
 * fit, the LAST panel shrinks first, then the one before it, never below its minimum. If even the minimums do
 * not fit, the minimums are returned (the canvas gets what is left).
 */
export function fitPanels(available: number, canvasMin: number, wants: number[], mins: number[]): number[] {
  const out = wants.map((w, i) => Math.max(w, mins[i]));
  let over = out.reduce((a, b) => a + b, 0) + canvasMin - available;
  for (let i = out.length - 1; i >= 0 && over > 0; i--) {
    const cut = Math.min(over, out[i] - mins[i]);
    out[i] -= cut;
    over -= cut;
  }
  return out;
}

/** Largest width for one panel given the container, the canvas minimum and the other panels' fitted widths. */
export function maxInContainer(available: number, canvasMin: number, others: number[], min: number): number {
  return Math.max(min, Math.floor(available - canvasMin - others.reduce((a, b) => a + b, 0)));
}
