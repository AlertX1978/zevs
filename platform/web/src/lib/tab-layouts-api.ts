// Layouts of the Monitor's strategy tabs on the server (Patch D75): platform-api /api/monitor/tab-layouts (login; mutations send the
// CSRF header). One layout per platform strategy id, one shared layout for the strategies without their own.

import { api } from "./api";
import { canonicalTab, parseTabLayouts, type TabLayouts, type TabSpec } from "./tab-layout";

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

export async function getTabLayouts(strategyId: string, signal?: AbortSignal): Promise<TabLayouts> {
  return parseTabLayouts(await api.get<unknown>(`/monitor/tab-layouts/${encodeURIComponent(strategyId)}`, { signal }));
}

/** Store the strategy's own layout. */
export async function saveOwnLayout(strategyId: string, spec: TabSpec): Promise<TabLayouts> {
  return parseTabLayouts(await api.put<unknown>(`/monitor/tab-layouts/${encodeURIComponent(strategyId)}`, { spec: canonicalTab(spec) }));
}

/** "Use the shared layout": remove the strategy's own layout (already gone is the same result). */
export async function removeOwnLayout(strategyId: string): Promise<void> {
  try {
    await api.del(`/monitor/tab-layouts/${encodeURIComponent(strategyId)}`);
  } catch (err) {
    if ((err as { code?: string }).code !== "not_found") throw err;
  }
}

/** "Use the default arrangement": remove the shared layout (the own layouts stay; already gone is the same result). */
export async function removeSharedLayout(): Promise<void> {
  try {
    await api.del("/monitor/tab-layouts/shared");
  } catch (err) {
    if ((err as { code?: string }).code !== "not_found") throw err;
  }
}

/** "Save for all strategies": store the shared layout and, in the same call, remove every strategy's own layout. */
export async function saveSharedLayout(spec: TabSpec, replaceOwn: boolean): Promise<{ removedOwn: number }> {
  const res = await api.put<unknown>("/monitor/tab-layouts/shared", { spec: canonicalTab(spec), replace_own: replaceOwn });
  const removed = isObj(res) && typeof res.removed_own === "number" ? res.removed_own : 0;
  return { removedOwn: removed };
}
