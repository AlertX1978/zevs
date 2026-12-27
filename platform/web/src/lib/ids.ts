// Identifiers that come from the URL (query string) end up inside API paths: accept only the exact
// shape the API generates (UUID4) and encode every path segment.

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export function isUuid(v: string | null | undefined): v is string {
  return typeof v === "string" && UUID.test(v);
}

/** `?x=` value as a UUID, or null when absent/malformed */
export function uuidParam(v: string | null): string | null {
  return isUuid(v) ? v : null;
}

/** positive integer version from the URL, or null */
export function versionParam(v: string | null): number | null {
  return v !== null && /^[1-9]\d{0,5}$/.test(v) ? Number(v) : null;
}

/** encode one path segment */
export const seg = (v: string | number): string => encodeURIComponent(String(v));
