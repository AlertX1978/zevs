// Patch D17: strategy export / import (`.zsl.json`; files made before D67b end in `.nsl.json` and still import). Pure helpers (unit tested) plus the two browser
// actions: a normal download through a blob + anchor, and reading a picked file for the import route.

import { ApiError } from "./api.ts";
import { seg } from "./ids.ts";

/** what an export writes (Patch D67b) */
export const STRATEGY_FILE_FORMAT = "zevs-strategy-lab/strategy";
/** the marker of files exported before D67b: still accepted on import, never remove it */
export const OLD_STRATEGY_FILE_FORMAT = "nautilus-strategy-lab/strategy";
export const ACCEPTED_STRATEGY_FILE_FORMATS: readonly string[] = [STRATEGY_FILE_FORMAT, OLD_STRATEGY_FILE_FORMAT];
/** same cap as the API (2 MB): a bigger file is refused before it is read */
export const IMPORT_MAX_BYTES = 2 * 1024 * 1024;

/** `<name>-v<n>.zsl.json` the same way the API builds it (used when the header cannot be read) */
export function fallbackFilename(name: string, version: number): string {
  const slug = name
    .normalize("NFKD")
    .replace(/[^\x20-\x7e]/g, "")
    .replace(/[^A-Za-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60)
    .replace(/-+$/g, "");
  return `${slug || "strategy"}-v${version}.zsl.json`;
}

/** filename of a `Content-Disposition: attachment; filename="..."` header, only if it is a plain safe name */
export function filenameFromDisposition(header: string | null): string | null {
  const m = header ? /filename="([^"\\/]+)"/.exec(header) : null;
  return m && /^[A-Za-z0-9._-]{1,120}$/.test(m[1]) ? m[1] : null;
}

export type Precheck = { ok: true; doc: Record<string, unknown> } | { ok: false; message: string };

/** cheap local check of a picked file before it is sent: size, JSON, format marker */
export function precheckImport(text: string, size = text.length): Precheck {
  if (size > IMPORT_MAX_BYTES) return { ok: false, message: "This file is larger than 2 MB: it is not a strategy file." };
  let doc: unknown;
  try {
    doc = JSON.parse(text.replace(/^﻿/, ""));
  } catch {
    return { ok: false, message: "This file is not valid JSON. Pick a .zsl.json (or older .nsl.json) file that was exported from a strategy." };
  }
  if (!doc || typeof doc !== "object" || Array.isArray(doc) || !ACCEPTED_STRATEGY_FILE_FORMATS.includes((doc as { format?: unknown }).format as string)) {
    return { ok: false, message: "This is not a Zevs Strategy Lab and Trader strategy file (the \"format\" marker is missing or different)." };
  }
  return { ok: true, doc: doc as Record<string, unknown> };
}

export interface ImportIssue {
  code?: string;
  message?: string;
  node_id?: string | null;
}

export interface ImportResult {
  id: string;
  name: string;
  renamed: boolean;
  version: number;
  compile_ok: boolean;
  compiler_version: number;
  graph_sha256: string | null;
  code_sha256: string | null;
  errors: ImportIssue[];
  compile_warnings: ImportIssue[];
  warnings: string[];
}

/** triggers a browser download of `blob` (anchor + object URL, revoked right after) */
export function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.rel = "noopener";
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** downloads one saved version of a strategy as a `.zsl.json` file; returns the file name */
export async function downloadStrategyFile(id: string, version: number, name: string): Promise<string> {
  let res: Response;
  try {
    res = await fetch(`/api/strategies/${seg(id)}/versions/${seg(version)}/export`, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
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
    const code = typeof payload.error === "string" ? payload.error : `http_${res.status}`;
    const message = typeof payload.message === "string" ? payload.message : `Download failed (HTTP ${res.status}).`;
    throw new ApiError(res.status, code, message, payload);
  }
  const filename = filenameFromDisposition(res.headers.get("Content-Disposition")) ?? fallbackFilename(name, version);
  saveBlob(await res.blob(), filename);
  return filename;
}
