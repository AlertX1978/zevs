// Loading the candles of the Monitor charts (Patch 1.1c, D22): stored history from platform-api and the live
// buffer of the read-only dashboard (both GET, both behind the platform login).

import { api, ApiError } from "./api.ts";
import { fromRow, fromTuple, type Candle, type CandleInterval } from "./candles.ts";
import { monitorBase } from "./two-nodes.ts";
import type { NodeId } from "./types.ts";

interface HistoryResponse {
  found?: boolean;
  candles?: unknown[];
}

interface LiveResponse {
  candles?: unknown[];
}

/** Stored candles (up to 1,500) of a 5/10/15/30-second or 1-minute series; empty when none are stored. */
export async function fetchHistory(instrumentId: string, interval: string, signal?: AbortSignal): Promise<Candle[]> {
  const q = new URLSearchParams({ instrument_id: instrumentId, interval });
  const res = await api.get<HistoryResponse>(`/data/bars?${q.toString()}`, { signal });
  return (res.candles ?? []).map(fromRow).filter((c): c is Candle => c !== null);
}

/**
 * The dashboard's in-memory candles of one series (the only source of the 1-second candles, and the
 * newest candles that the recorder has not written yet). A dashboard that predates this feature answers
 * 404: that is "no live candles", not an error.
 */
export async function fetchLive(instrumentId: string, interval: string, signal?: AbortSignal, node: NodeId = "demo"): Promise<Candle[]> {
  const q = new URLSearchParams({ instrument_id: instrumentId, interval });
  const res = await fetch(`${monitorBase(node)}/api/candles?${q.toString()}`, { signal, cache: "no-store", credentials: "same-origin" });
  if (res.status === 404) return [];
  if (!res.ok) throw new Error(`monitor HTTP ${res.status}`);
  const body = (await res.json()) as LiveResponse;
  return (body.candles ?? []).map(fromTuple).filter((c): c is Candle => c !== null);
}

/** What the klines endpoint answered besides the candles (all optional: an older answer simply lacks them). */
export interface KlineHistory {
  candles: Candle[];
  /** candles that came from Bybit (gap fill) instead of the catalog */
  filled: number;
  /** "none" nothing was missing, "complete", "partial", "rate_limited", "error" */
  fillStatus: string;
  /** candles of the window that are still missing after the fill */
  missing: number;
  /** the platform API predates the klines endpoint (404): no history, not an error */
  unsupported?: boolean;
}

interface KlineResponse {
  candles?: unknown[];
  sources?: { bybit?: unknown };
  fill?: { status?: unknown };
  missing?: { bars?: unknown }[];
}

export interface KlineWindow {
  /** first candle open time to return (UNIX seconds); default: the newest `limit` */
  start?: number;
  end?: number;
  limit?: number;
}

/**
 * Closed candles of a 1 m ... 1 d chart (GET /api/candles/history): the catalog first, the gaps filled from Bybit's public
 * klines on the server. Never fills in anything itself.
 */
export async function fetchKlines(instrumentId: string, interval: string, win: KlineWindow = {}, signal?: AbortSignal): Promise<KlineHistory> {
  const q = new URLSearchParams({ instrument_id: instrumentId, interval });
  if (win.start !== undefined) q.set("start", String(Math.max(0, Math.floor(win.start))));
  if (win.end !== undefined) q.set("end", String(Math.max(0, Math.floor(win.end))));
  if (win.limit !== undefined) q.set("limit", String(win.limit));
  const res = await api.get<KlineResponse>(`/candles/history?${q.toString()}`, { signal });
  const candles = (res.candles ?? []).map(fromRow).filter((c): c is Candle => c !== null);
  const bybit = res.sources?.bybit;
  const missing = (res.missing ?? []).reduce((n, m) => n + (typeof m?.bars === "number" ? m.bars : 0), 0);
  return { candles, filled: typeof bybit === "number" ? bybit : 0, fillStatus: typeof res.fill?.status === "string" ? res.fill.status : "none", missing };
}

/**
 * The stored history of a chart interval, whichever endpoint serves it. An API that predates the klines endpoint answers 404:
 * 1 m falls back to the catalog candles (/data/bars), the longer sizes have no history ("unsupported").
 */
export async function loadHistory(instrumentId: string, meta: CandleInterval | undefined, signal?: AbortSignal): Promise<KlineHistory> {
  const none: KlineHistory = { candles: [], filled: 0, fillStatus: "none", missing: 0 };
  if (!meta || meta.history === "none") return none;
  if (meta.history === "bars") return { ...none, candles: await fetchHistory(instrumentId, meta.id, signal) };
  try {
    return await fetchKlines(instrumentId, meta.id, {}, signal);
  } catch (e) {
    if (!(e instanceof ApiError) || e.status !== 404) throw e;
    if (meta.id === "1-MINUTE") return { ...none, candles: await fetchHistory(instrumentId, meta.id, signal) };
    return { ...none, unsupported: true };
  }
}
