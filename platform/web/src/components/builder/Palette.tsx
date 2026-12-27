"use client";

import { useMemo, useState } from "react";
import type { NodeDef, NodesResponse } from "@/lib/types";
import { CATEGORY_SOLID } from "@/lib/graph";
import { limitsOf, typeLimit } from "@/lib/feeds";

export const DND_TYPE = "application/x-zevs-node";

export function Palette({
  catalog,
  usedSingletons,
  typeCounts = {},
  onAdd,
}: {
  catalog: NodesResponse;
  usedSingletons: Set<string>;
  /** how many blocks of each type are on the canvas (the Market bars block is limited to three) */
  typeCounts?: Record<string, number>;
  onAdd: (def: NodeDef) => void;
}) {
  const [q, setQ] = useState("");
  const groups = useMemo(() => {
    const needle = q.trim().toLowerCase();
    return catalog.categories
      .map((cat) => ({
        cat,
        nodes: catalog.nodes.filter(
          (n) =>
            n.category === cat &&
            (!needle || n.label.toLowerCase().includes(needle) || n.id.includes(needle) || (n.description ?? "").toLowerCase().includes(needle)),
        ),
      }))
      .filter((g) => g.nodes.length > 0);
  }, [catalog, q]);

  return (
    <aside className="palette" aria-label="Node palette">
      <input className="input" placeholder="Search nodes…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search nodes" />
      <div className="row wrap" style={{ margin: "8px 2px 0", gap: 10, fontSize: 11 }}>
        {catalog.port_types.map((t) => (
          <span key={t} className="row gap-4 dim">
            <span className={`pdot ${t}`} />
            {t}
          </span>
        ))}
      </div>
      {groups.map(({ cat, nodes }) => (
        <div key={cat}>
          <h4>
            <span className="cat-dot" style={{ background: CATEGORY_SOLID[cat] }} />
            {cat}
          </h4>
          {nodes.map((n) => {
            const limit = typeLimit(n.id, typeCounts[n.id] ?? 0, limitsOf(catalog).maxMarketBars);
            const blocked = (n.singleton && usedSingletons.has(n.id)) || limit.blocked;
            return (
              <button
                key={n.id}
                className="pal-item"
                draggable={!blocked}
                disabled={blocked}
                title={`${n.description ?? ""}${limit.blocked ? `\n(${limit.reason})` : blocked ? "\n(already on the canvas — at most one)" : "\nClick to add, or drag onto the canvas."}`}
                style={blocked ? { opacity: 0.4, cursor: "not-allowed" } : undefined}
                onDragStart={(e) => {
                  e.dataTransfer.setData(DND_TYPE, n.id);
                  e.dataTransfer.effectAllowed = "move";
                }}
                onClick={() => onAdd(n)}
              >
                {limit.blocked ? (
                  <span>
                    <span>{n.label}</span>
                    <span className="pal-reason" data-testid={`palette-limit-${n.id}`}>
                      {limit.reason}
                    </span>
                  </span>
                ) : (
                  <span>{n.label}</span>
                )}
                <span className="ports" aria-hidden>
                  {n.inputs.map((p, i) => (
                    <span key={`i${i}`} className={`pdot ${p.type}`} />
                  ))}
                  {n.inputs.length > 0 && n.outputs.length > 0 && <span className="dim">›</span>}
                  {n.outputs.map((p, i) => (
                    <span key={`o${i}`} className={`pdot ${p.type}`} />
                  ))}
                </span>
              </button>
            );
          })}
        </div>
      ))}
      {groups.length === 0 && <p className="dim">No node matches “{q}”.</p>}
    </aside>
  );
}
