// Number / time formatting helpers (display only).

export function fmtNum(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return v.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

export function fmtInt(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return Math.round(v).toLocaleString("en-US");
}

export function fmtSigned(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return (v > 0 ? "+" : "") + fmtNum(v, digits);
}

export function fmtPct(v: number | null | undefined, digits = 2, signed = false): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return (signed && v > 0 ? "+" : "") + v.toFixed(digits) + "%";
}

/** price with adaptive precision */
export function fmtPrice(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const a = Math.abs(v);
  const d = a >= 1000 ? 2 : a >= 1 ? 3 : a >= 0.01 ? 5 : 8;
  return v.toLocaleString("en-US", { minimumFractionDigits: Math.min(d, 2), maximumFractionDigits: d });
}

export function fmtQty(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return v.toLocaleString("en-US", { maximumFractionDigits: 6 });
}

export function pnlClass(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v) || v === 0) return "";
  return v > 0 ? "pos" : "neg";
}

const pad = (n: number) => String(n).padStart(2, "0");

/** UTC "2026-11-03 18:19" from an ISO string or epoch seconds */
export function fmtUtc(v: string | number | null | undefined, seconds = false): string {
  if (v === null || v === undefined || v === "") return "—";
  const d = typeof v === "number" ? new Date(v * 1000) : new Date(v);
  if (Number.isNaN(d.getTime())) return String(v);
  const base = `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
  return seconds ? `${base}:${pad(d.getUTCSeconds())}` : base;
}

export function fmtLocalTime(epochSeconds: number | null | undefined): string {
  if (!epochSeconds) return "—";
  return new Date(epochSeconds * 1000).toLocaleTimeString([], { hour12: false });
}

/** "HH:MM", local time (Patch D53: the new-session line). */
export function fmtClock(epochSeconds: number | null | undefined): string {
  if (!epochSeconds) return "—";
  const d = new Date(epochSeconds * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function fmtDateTime(epochSeconds: number | null | undefined): string {
  if (!epochSeconds) return "—";
  const d = new Date(epochSeconds * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  const s = Math.max(0, Math.round(seconds));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${pad(m)}m`;
  if (m > 0) return `${m}m ${pad(sec)}s`;
  return `${sec}s`;
}

export function fmtAge(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "never";
  if (seconds < 10) return `${seconds.toFixed(1)} s ago`;
  if (seconds < 120) return `${Math.round(seconds)} s ago`;
  return `${fmtDuration(seconds)} ago`;
}

export function timeAgo(epochSeconds: number | null | undefined): string {
  if (!epochSeconds) return "—";
  return fmtAge(Date.now() / 1000 - epochSeconds);
}

export function shortHash(h: string | null | undefined, n = 10): string {
  return h ? h.slice(0, n) : "—";
}

/** "BTCUSDT-LINEAR.BYBIT" -> ["BTCUSDT", "LINEAR", "BYBIT"] */
export function splitInstrument(id: string): [string, string, string] {
  const dot = id.lastIndexOf(".");
  const venue = dot > 0 ? id.slice(dot + 1) : "";
  const rest = dot > 0 ? id.slice(0, dot) : id;
  const dash = rest.lastIndexOf("-");
  return dash > 0 ? [rest.slice(0, dash), rest.slice(dash + 1), venue] : [rest, "", venue];
}

export function toIsoMinute(d: Date): string {
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** value of an <input type="datetime-local"> interpreted as UTC -> ISO string with Z */
export function localInputToIso(v: string): string {
  return v.length === 16 ? `${v}:00Z` : `${v}Z`;
}

export function isoToLocalInput(iso: string): string {
  return toIsoMinute(new Date(iso));
}
