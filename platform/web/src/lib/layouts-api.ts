// Named Monitor layouts on the server (Patch 4.1): platform-api /api/monitor/layouts (login; mutations send the CSRF header).

import { api } from "./api";
import { canonical, parseSaved, type LayoutSpec, type SavedLayout } from "./layout";

interface ListResponse {
  layouts?: unknown[];
}

function saved(x: unknown): SavedLayout {
  const parsed = parseSaved(x);
  if (!parsed) throw new Error("The platform returned a layout this page cannot read.");
  return parsed;
}

/** All saved layouts (a layout the page cannot read is skipped, never fatal). */
export async function listLayouts(signal?: AbortSignal): Promise<SavedLayout[]> {
  const res = await api.get<ListResponse>("/monitor/layouts", { signal });
  return (res.layouts ?? []).map(parseSaved).filter((l): l is SavedLayout => l !== null);
}

export async function createLayout(name: string, spec: LayoutSpec, isDefault = false): Promise<SavedLayout> {
  return saved(await api.post<unknown>("/monitor/layouts", { name: name.trim(), spec: canonical(spec), is_default: isDefault }));
}

export async function updateLayout(id: string, patch: { name?: string; spec?: LayoutSpec; is_default?: boolean }): Promise<SavedLayout> {
  const body: Record<string, unknown> = {};
  if (patch.name !== undefined) body.name = patch.name.trim();
  if (patch.spec !== undefined) body.spec = canonical(patch.spec);
  if (patch.is_default !== undefined) body.is_default = patch.is_default;
  return saved(await api.put<unknown>(`/monitor/layouts/${encodeURIComponent(id)}`, body));
}

export async function deleteLayout(id: string): Promise<void> {
  await api.del(`/monitor/layouts/${encodeURIComponent(id)}`);
}
