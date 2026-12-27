"use client";

// Patch 4.3: the Decision panel of the Monitor. For every strategy that sends telemetry (and passes the strategy / coin
// filter): the latest evaluation (which conditions held, with the values that drove them, which actions fired) and a
// plain sentence on why an order was or was not sent; below it the timestamped decision log of the last hours with filters.
// A strategy that sends nothing is told to be recompiled (compiler v25).

import { useMemo, useState } from "react";
import { Badge, Panel } from "@/components/ui";
import { StrategyName } from "@/components/StrategyName";
import { useLatest, useLog } from "@/lib/telemetry-hooks";
import { KIND_LABEL, LOG_KINDS, NO_LOG_FILTER, decide, filterLog, fmtValue, type LogFilter, type TeleSummary } from "@/lib/telemetry";
import { fmtAge, fmtLocalTime } from "@/lib/format";
import { toggle } from "@/lib/monitor-filter";
import type { LabelMap } from "@/lib/strategy-labels";

const MAX_STRATEGIES_SHOWN = 6;
const KIND_BADGE: Record<string, "ok" | "bad" | "warn" | "info" | undefined> = { entry: "ok", exit: "info", skip: "warn", noentry: "warn", denied: "bad", signal: undefined, flip: undefined, act: undefined };

function valueBadge(v: boolean | number | null) {
  if (v === true) return <Badge kind="ok">true</Badge>;
  if (v === false) return <Badge kind="bad">false</Badge>;
  return <Badge>{fmtValue(v)}</Badge>;
}

function StrategyDecision({ row, labels, nowMs }: { row: TeleSummary; labels: LabelMap; nowMs: number }) {
  const latest = useLatest(row.strategy_id, true);
  const bar = latest?.bar ?? row.bar;
  const decision = useMemo(() => decide(latest?.meta ?? null, latest?.bar ?? null, latest?.recent ?? []), [latest]);
  const age = bar ? Math.max(0, nowMs / 1000 - bar.t) : null;
  const pos = bar?.p;
  const levels = bar && bar.p ? (["sl", "tp", "tr", "be"] as const).filter((k) => typeof bar.l[k] === "number" && (k !== "tr" || bar.l.ta === true) && (k !== "be" || bar.l.ba === true)) : [];
  const failures = bar?.q[0] ?? 0;
  return (
    <div className="panel-sub" data-testid="decision-strategy" data-strategy-id={row.strategy_id} style={{ padding: "10px 14px", borderTop: "1px solid var(--line)" }}>
      <div className="row wrap" style={{ gap: 10, alignItems: "baseline" }}>
        <b><StrategyName id={row.strategy_id} labels={labels} /></b>
        <span className="mono dim">{row.instrument_id}</span>
        {pos ? (
          <Badge kind={pos[0] === "LONG" ? "ok" : "bad"}>{pos[0]} {pos[1]}{pos[2] !== null ? ` @ ${fmtValue(pos[2])}` : ""}</Badge>
        ) : (
          <Badge>flat</Badge>
        )}
        {levels.length > 0 && (
          <span className="mono" style={{ fontSize: 12 }} data-testid="decision-levels">
            {levels.map((k) => `${k === "sl" ? "SL" : k === "tp" ? "TP" : k === "tr" ? "Trail" : "BE"} ${fmtValue(bar?.l[k])}`).join(" · ")}
          </span>
        )}
        <div className="sp" />
        <span className="dim mono" style={{ fontSize: 11.5 }}>{age === null ? "no evaluation yet" : `evaluated bar closed ${fmtAge(age)}`}</span>
      </div>
      {!decision ? (
        <div className="dim" style={{ marginTop: 6 }} data-testid="decision-loading">Waiting for the first evaluation…</div>
      ) : (
        <>
          <div style={{ margin: "8px 0" }} data-testid="decision-headline">{decision.headline}</div>
          <div className="tbl-wrap">
            <table className="tbl" data-testid="decision-conditions">
              <thead><tr><th>Condition</th><th>Result</th><th>Values</th></tr></thead>
              <tbody>
                {decision.conditions.map((c) => (
                  <tr key={c.key} data-testid="decision-condition" data-key={c.key} data-result={String(c.value)}>
                    <td>{c.label}</td>
                    <td>{valueBadge(c.value)}</td>
                    <td className="mono dim">{c.detail}</td>
                  </tr>
                ))}
                {decision.conditions.length === 0 && <tr><td colSpan={3} className="dim">This strategy has no condition blocks.</td></tr>}
              </tbody>
            </table>
          </div>
          <div className="row wrap" style={{ gap: 8, marginTop: 6 }} data-testid="decision-actions">
            {decision.actions.map((a) => (
              <Badge key={a.index} kind={a.fired ? "ok" : undefined}>
                <span data-testid="decision-action" data-fired={String(a.fired)}>{a.label}: {a.fired ? "signal" : "no signal"}</span>
              </Badge>
            ))}
          </div>
        </>
      )}
      {failures > 0 && <div className="warn" style={{ marginTop: 6, fontSize: 12 }}>Telemetry emission failed {failures} time{failures === 1 ? "" : "s"} in this strategy (counted, trading is not affected).</div>}
      {bar && bar.tc > 0 && <div className="dim" style={{ marginTop: 4, fontSize: 12 }}>The latest message was cut to the size cap ({bar.tc} values left out).</div>}
    </div>
  );
}

function DecisionLog({ strategyIds, labels, ids }: { strategyIds: string[]; labels: LabelMap; ids: Set<string> }) {
  const log = useLog(true);
  const [filter, setFilter] = useState<LogFilter>(NO_LOG_FILTER);
  const mine = useMemo(() => (log ?? []).filter((e) => ids.has(e.s)), [log, ids]);
  const shown = useMemo(() => filterLog(mine, filter), [mine, filter]);
  return (
    <div style={{ padding: "10px 14px", borderTop: "1px solid var(--line)" }} data-testid="decision-log">
      <div className="row wrap" style={{ gap: 12, marginBottom: 8 }}>
        <b>Decision log</b>
        <div className="row wrap" role="group" aria-label="Log kinds" style={{ gap: 10, fontSize: 12 }}>
          {LOG_KINDS.map((k) => (
            <label key={k.id} className="check">
              <input type="checkbox" data-testid={`log-kind-${k.id}`} checked={filter.kinds.includes(k.id)} onChange={() => setFilter({ ...filter, kinds: toggle(filter.kinds, k.id) })} />
              {k.label}
            </label>
          ))}
        </div>
        {strategyIds.length > 1 && (
          <select className="select" aria-label="Log strategy" data-testid="log-strategy" value={filter.strategies[0] ?? ""} onChange={(e) => setFilter({ ...filter, strategies: e.target.value ? [e.target.value] : [] })}>
            <option value="">All strategies</option>
            {strategyIds.map((id) => <option key={id} value={id}>{labels[id]?.name ?? id}</option>)}
          </select>
        )}
        <input className="input" style={{ maxWidth: 200 }} placeholder="Search text" aria-label="Search the log" data-testid="log-query" value={filter.query} onChange={(e) => setFilter({ ...filter, query: e.target.value })} />
        <span className="dim" style={{ fontSize: 12 }} data-testid="log-count">{shown.length} of {mine.length} entries</span>
      </div>
      {log === null ? (
        <div className="dim">Loading the log…</div>
      ) : shown.length === 0 ? (
        <div className="empty" data-testid="log-empty">{mine.length === 0 ? "Nothing logged yet: entries, exits, skipped entries, signals and condition changes appear here as the strategies evaluate bars." : "No entry matches the filter."}</div>
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead><tr><th>Time</th><th>Strategy</th><th>Kind</th><th>What</th><th>Why / values</th><th className="num">Price</th></tr></thead>
            <tbody>
              {shown.map((e) => (
                <tr key={`${e.s}-${e.n}-${e.ts}`} data-testid="log-row" data-kind={e.kind}>
                  <td className="mono">{fmtLocalTime(e.ts)}</td>
                  <td className="dim"><StrategyName id={e.s} labels={labels} /></td>
                  <td><Badge kind={KIND_BADGE[e.kind]}>{KIND_LABEL[e.kind] ?? e.kind}</Badge></td>
                  <td>{e.text}</td>
                  <td className="dim mono">{e.detail}</td>
                  <td className="num">{e.price !== null ? fmtValue(e.price) : ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export function DecisionPanel({ rows, unavailable, loaded, expected, labels, nowMs, environment = null, hours = 6 }: {
  /** the strategies that send telemetry and pass the filter */
  rows: TeleSummary[];
  /** an older dashboard without the telemetry endpoints */
  unavailable: boolean;
  /** the summary has been loaded at least once */
  loaded: boolean;
  /** strategy ids that run (platform deployments) and pass the filter but sent no telemetry */
  expected: string[];
  labels: LabelMap;
  nowMs: number;
  /** the node's active environment (demo / testnet / mainnet) */
  environment?: string | null;
  hours?: number;
}) {
  const shown = rows.slice(0, MAX_STRATEGIES_SHOWN);
  const ids = useMemo(() => new Set(rows.map((r) => r.strategy_id)), [rows]);
  return (
    <Panel title="Decision" flush collapsible="decision" summary={rows.length > 0 ? `${rows.length} strateg${rows.length === 1 ? "y" : "ies"} sending telemetry` : undefined} actions={<span className="dim" style={{ fontSize: 12 }}>latest evaluation · log of the last {hours} h</span>}>
      <div data-testid="decision-panel">
        {unavailable && <div className="empty" data-testid="telemetry-unavailable">The monitor service does not offer strategy telemetry yet (it is older than this version). Rebuild and restart the dashboard.</div>}
        {!unavailable && !loaded && <div className="empty">Loading…</div>}
        {!unavailable && loaded && shown.length === 0 && expected.length === 0 && <div className="empty" data-testid="decision-empty">No strategy is sending telemetry. Deploy a strategy compiled with compiler v25 or later; telemetry is on in Demo (paper) and off on testnet / mainnet unless <code className="mono">STRATEGY_TELEMETRY=true</code>.</div>}
        {expected.map((id) => (
          <div key={id} className="alert warn" style={{ margin: 10 }} data-testid="telemetry-notice" data-strategy-id={id}>
            <b><StrategyName id={id} labels={labels} /></b>: no telemetry received yet (it arrives with the strategy&apos;s next closed bar).{" "}
            {environment === "testnet" || environment === "mainnet" ? <>Telemetry is off on testnet and mainnet unless <code className="mono">STRATEGY_TELEMETRY=true</code>. </> : null}
            A strategy compiled before v25 sends none: recompile this strategy to v25 and deploy the new version to see its decisions here.
          </div>
        ))}
        {shown.map((row) => <StrategyDecision key={row.strategy_id} row={row} labels={labels} nowMs={nowMs} />)}
        {rows.length > shown.length && <div className="dim" style={{ padding: "6px 14px", fontSize: 12 }}>{rows.length - shown.length} more strategies send telemetry; narrow the strategy filter to see them.</div>}
        {!unavailable && loaded && rows.length > 0 && <DecisionLog strategyIds={rows.map((r) => r.strategy_id)} labels={labels} ids={ids} />}
      </div>
    </Panel>
  );
}
