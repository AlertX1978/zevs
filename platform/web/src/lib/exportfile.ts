// Patch 2.9: the backtest export bundle (download) and the trace options of the backtest form.

import { ApiError } from "./api.ts";

export const TRACE_DEFAULT_BARS = 5;
export const TRACE_MAX_BARS = 50;

/** The file name of a Content-Disposition header (`filename="x"`, `filename=x` or `filename*=UTF-8''x`), else the fallback. */
export function dispositionFilename(header: string | null | undefined, fallback: string): string {
  if (!header) return fallback;
  const star = /filename\*\s*=\s*[^']*'[^']*'([^;]+)/i.exec(header);
  let name: string | null = null;
  if (star) {
    try {
      name = decodeURIComponent(star[1].trim());
    } catch {
      name = null;
    }
  }
  if (!name) {
    const plain = /filename\s*=\s*(?:"([^"]*)"|([^;]+))/i.exec(header);
    name = plain ? (plain[1] ?? plain[2] ?? "").trim() : null;
  }
  // never let the server pick a path
  name = (name ?? "").replace(/[\\/:*?"<>|\u0000-\u001f]+/g, "-").replace(/^[.\s-]+/, "");
  return name.length > 0 && name.length <= 160 ? name : fallback;
}

/** The whole number of bars before each trade for the block snapshots, or null when invalid (0..50). */
export function parseSnapshotBars(text: string): number | null {
  const t = text.trim();
  if (!/^\d{1,3}$/.test(t)) return null;
  const n = Number(t);
  return n >= 0 && n <= TRACE_MAX_BARS ? n : null;
}

/** The `trace` member of a backtest request, or undefined when it is the default (nothing to send). */
export function traceBody(bars: number, full: boolean): { snapshot_bars: number; full: boolean } | undefined {
  return bars === TRACE_DEFAULT_BARS && !full ? undefined : { snapshot_bars: bars, full };
}

/** Download `/api/backtests/{id}/export` and hand it to the browser as a file. */
export async function downloadBacktestExport(id: string): Promise<string> {
  let res: Response;
  try {
    res = await fetch(`/api/backtests/${encodeURIComponent(id)}/export`, { credentials: "same-origin", cache: "no-store" });
  } catch {
    throw new ApiError(0, "network_error", "Cannot reach the platform API (network error).");
  }
  if (!res.ok) {
    let payload: Record<string, unknown> = {};
    try {
      payload = (await res.json()) as Record<string, unknown>;
    } catch {
      /* not JSON */
    }
    throw new ApiError(
      res.status,
      typeof payload.error === "string" ? payload.error : `http_${res.status}`,
      typeof payload.message === "string" ? payload.message : `Download failed (HTTP ${res.status}).`,
      payload,
      null,
    );
  }
  const name = dispositionFilename(res.headers.get("Content-Disposition"), `${id}.backtest.json`);
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
  return name;
}
