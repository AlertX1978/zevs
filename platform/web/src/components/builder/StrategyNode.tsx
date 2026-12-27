"use client";

import { memo, useEffect, useRef } from "react";
import { Handle, Position, useConnection, useUpdateNodeInternals, type Node, type NodeProps } from "@xyflow/react";
import type { Issue, NodeDef, ParamValue } from "@/lib/types";
import { CATEGORY_COLOR, CATEGORY_SOLID, isActive, rangeTag, visibleOutputs } from "@/lib/graph";
import { MAIN_BARS_ID, MARKET_BARS_ID, isBarsBlock } from "@/lib/feeds";

export type SNData = {
  def: NodeDef;
  params: Record<string, ParamValue>;
  label: string | null;
  issues: Issue[];
};
export type SNode = Node<SNData, "strategy">;

function fmtParam(v: ParamValue): string {
  if (typeof v === "string") return v.length > 24 ? `${v.slice(0, 22)}…` : v;
  return String(v);
}

/**
 * While a connection is being dragged: "<handle type being dragged>:<port type>" (e.g. "source:series"),
 * else "". A primitive, so nodes only re-render when the drag starts/ends.
 */
function useDragSignature(): string {
  return useConnection((c) => {
    if (!c.inProgress || !c.fromHandle) return "";
    const def = (c.fromNode?.data as Partial<SNData> | undefined)?.def;
    const ports = c.fromHandle.type === "source" ? def?.outputs : def?.inputs;
    const t = ports?.find((p) => p.name === c.fromHandle.id)?.type;
    return t ? `${c.fromHandle.type}:${t}` : "";
  });
}

function StrategyNodeImpl({ id, data, selected }: NodeProps<SNode>) {
  const { def, params, label, issues } = data;
  const drag = useDragSignature();
  // a handle is a compatible drop target when it is the opposite kind and has the same port type
  const compat = (kind: "source" | "target", type: string) =>
    drag !== "" && drag === `${kind === "source" ? "target" : "source"}:${type}` ? "compat" : "";
  const errors = issues.filter((i) => i.severity === "error");
  const warns = issues.filter((i) => i.severity === "warning");
  const badPorts = new Set(errors.map((i) => i.port).filter(Boolean) as string[]);
  const cls = `sn ${selected ? "selected" : ""} ${errors.length ? "has-err" : warns.length ? "has-warn" : ""}`;
  // unused timeframe slots of a Bars block (empty values) are not worth a line on the card
  const active = def.params.filter((p) => isActive(p, params, def.params) && !(isBarsBlock(def.id) && (params[p.name] ?? p.default) === ""));
  const shown = active.slice(0, 3);
  const outputs = visibleOutputs(def, params); // a Bars / Market bars block shows one port per selected timeframe
  const updateInternals = useUpdateNodeInternals();
  const portKey = outputs.map((p) => p.name).join(",");
  // the handles of a Bars block change with its timeframes: have the canvas measure them again
  const firstPortKey = useRef(portKey);
  useEffect(() => {
    if (isBarsBlock(def.id) && firstPortKey.current !== portKey) {
      firstPortKey.current = portKey;
      updateInternals(id);
    }
  }, [def.id, id, portKey, updateInternals]);
  return (
    <div className={cls} style={{ ["--cat" as string]: CATEGORY_COLOR[def.category] }}>
      <div className="sn-head">
        <span className="cat-dot" style={{ background: CATEGORY_SOLID[def.category] }} />
        <span className="t">{label || def.label}</span>
        {def.id === MAIN_BARS_ID && (
          <span className="sn-tag" data-testid="traded-coin-tag" title="The coin this strategy trades: orders, sizing and the stops always use it. Other coins can be read with Market bars blocks.">
            traded coin
          </span>
        )}
        {def.id === MARKET_BARS_ID && (
          <span className="sn-tag read" data-testid="reads-only-tag" title="Read only: this block never trades its coin.">
            read only
          </span>
        )}
        <span className="cat">{label ? def.label : def.category}</span>
      </div>
      {(def.inputs.length > 0 || outputs.length > 0) && (
        <div className="sn-ports">
          <div className="side">
            {def.inputs.map((p) => (
              <div className="sn-port" key={p.name} title={`${p.label} · ${p.type}${p.required ? " · required" : ""}`}>
                <Handle
                  id={p.name}
                  type="target"
                  position={Position.Left}
                  className={`handle-${p.type} ${badPorts.has(p.name) ? "err" : ""} ${compat("target", p.type)}`}
                />
                {p.label}
              </div>
            ))}
          </div>
          <div className="side">
            {outputs.map((p) => (
              <div className="sn-port out" key={p.name} data-port={p.name} title={`${p.label} · ${p.type}${rangeTag(p.range) ? ` · range ${rangeTag(p.range)}` : ""}`}>
                {rangeTag(p.range) && (
                  <span className="sn-range" title={`${p.label} always lies in ${rangeTag(p.range)}`}>
                    {rangeTag(p.range)}
                  </span>
                )}
                {p.label}
                <Handle
                  id={p.name}
                  type="source"
                  position={Position.Right}
                  className={`handle-${p.type} ${badPorts.has(p.name) ? "err" : ""} ${compat("source", p.type)}`}
                />
              </div>
            ))}
          </div>
        </div>
      )}
      {shown.length > 0 && (
        <div className="sn-params">
          {shown.map((p) => (
            <div key={p.name}>
              {p.name} <b>{fmtParam(params[p.name] ?? p.default)}</b>
            </div>
          ))}
          {active.length > shown.length && <div>+{active.length - shown.length} more</div>}
        </div>
      )}
      {issues.length > 0 && (
        <div className={`sn-issue ${errors.length ? "" : "w"}`} title={issues.map((i) => i.message).join("\n")} data-node={id}>
          {issues[0].message}
          {issues.length > 1 && <b> (+{issues.length - 1})</b>}
        </div>
      )}
    </div>
  );
}

export const StrategyNode = memo(StrategyNodeImpl);
