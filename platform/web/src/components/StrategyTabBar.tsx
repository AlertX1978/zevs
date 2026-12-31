"use client";

import { useEffect, useRef } from "react";
import type { StrategyTab } from "@/lib/strategy-tabs";

/**
 * Patch D75: the row of sub-tabs under the KPI cards: "All" (the Monitor as it always was) and one tab per deployment of the node.
 * With many tabs the row scrolls sideways; it never wraps and never pushes the cards.
 */
export function StrategyTabBar({ tabs, active, onPick }: { tabs: StrategyTab[]; active: string | null; onPick: (id: string | null) => void }) {
  const bar = useRef<HTMLDivElement>(null);
  // the chosen tab is brought into view, also when the page opens on `?tab=` of a tab far out in a long row. Only the row
  // scrolls: the page would jump away from the Stop and Kill buttons further down whenever a deployment starts or ends
  useEffect(() => {
    const row = bar.current;
    const el = row?.querySelector<HTMLElement>('[aria-selected="true"]');
    if (!row || !el) return;
    const [r, t] = [row.getBoundingClientRect(), el.getBoundingClientRect()];
    if (t.left < r.left) row.scrollLeft -= r.left - t.left;
    else if (t.right > r.right) row.scrollLeft += t.right - r.right;
  }, [active, tabs.length]);
  return (
    <div ref={bar} className="strategy-tabs" role="tablist" aria-label="Strategy tabs" data-testid="strategy-tabs">
      <button type="button" role="tab" className={`strategy-tab${active === null ? " on" : ""}`} aria-selected={active === null} data-testid="strategy-tab" data-tab="all" onClick={() => onPick(null)}>
        All
      </button>
      {tabs.map((t) => (
        <button key={t.id} type="button" role="tab" className={`strategy-tab${active === t.id ? " on" : ""}`} aria-selected={active === t.id} data-testid="strategy-tab" data-tab={t.id} title={t.deployment.label && t.deployment.label !== t.title ? `${t.title} (${t.deployment.label})` : t.title} onClick={() => onPick(t.id)}>
          {t.title}
        </button>
      ))}
    </div>
  );
}
