"use client";

import { Fragment, useEffect, useId, useState } from "react";
import { api } from "@/lib/api";
import type { InstrumentLimits, Issue, NodeDef, ParamDef, ParamValue } from "@/lib/types";
import { CATEGORY_SOLID, PORT_COLOR, barsTimeframes, isActive, rangeTag, visibleOutputs } from "@/lib/graph";
import { KRONOS_INSPECTOR_NOTE, KRONOS_NODE_ID } from "@/lib/forecast";
import { MAIN_BARS_ID, MARKET_BARS_ID, feedCoinProblem, isBarsBlock, mainCoinProblem } from "@/lib/feeds";
import { RESERVED_VARIABLE_NAMES, VARIABLE_NAME_RE } from "@/lib/expr";
import type { VarInfo } from "@/lib/variables";
import { Switch } from "../ui";
import { InstrumentPickerDialog } from "../InstrumentPicker";
import { ExprField, RefNumberField } from "./ExprField";

function NumberField({
  def,
  value,
  onChange,
}: {
  def: ParamDef;
  value: number;
  onChange: (v: number) => void;
}) {
  const [text, setText] = useState(String(value));
  const [lastValue, setLastValue] = useState(value);
  if (value !== lastValue) {
    // value changed from outside (undo, another node selected with the same component instance)
    setLastValue(value);
    setText(String(value));
  }
  const n = Number(text);
  let problem: string | null = null;
  if (text.trim() === "" || !Number.isFinite(n)) problem = "Enter a number.";
  else if (def.type === "int" && !Number.isInteger(n)) problem = "Must be a whole number.";
  else if (def.min !== undefined && n < def.min) problem = `Minimum is ${def.min}.`;
  else if (def.max !== undefined && n > def.max) problem = `Maximum is ${def.max}.`;
  return (
    <>
      <input
        className={`input mono ${problem ? "invalid" : ""}`}
        type="number"
        inputMode="decimal"
        step={def.type === "int" ? 1 : "any"}
        min={def.min}
        max={def.max}
        value={text}
        aria-invalid={!!problem}
        onChange={(e) => {
          setText(e.target.value);
          const v = Number(e.target.value);
          if (e.target.value.trim() !== "" && Number.isFinite(v)) {
            setLastValue(v);
            onChange(v);
          }
        }}
      />
      {problem ? (
        <span className="hint" style={{ color: "var(--short)" }}>
          {problem}
        </span>
      ) : (
        (def.min !== undefined || def.max !== undefined) && (
          <span className="hint">
            {def.min ?? "−∞"} … {def.max ?? "∞"}
          </span>
        )
      )}
    </>
  );
}

/** Variable name field: letters, digits, _ ; not a built-in name; unique among the variables. */
function IdentField({ value, onChange, taken }: { value: string; onChange: (v: string) => void; taken: Set<string> }) {
  const low = value.toLowerCase();
  let problem: string | null = null;
  if (!VARIABLE_NAME_RE.test(value)) problem = "Letters, digits and _ only, starting with a letter or _ (max 32).";
  else if (RESERVED_VARIABLE_NAMES.has(value)) problem = `${value} is a built-in value or function name.`;
  else if (taken.has(low)) problem = `Another variable is already called ${value} (names are case-insensitive).`;
  return (
    <>
      <input className={`input mono ${problem ? "invalid" : ""}`} aria-label="Variable name" aria-invalid={!!problem} spellCheck={false} value={value} onChange={(e) => onChange(e.target.value)} />
      {problem ? (
        <span className="hint" style={{ color: "var(--short)" }}>{problem}</span>
      ) : (
        <span className="hint">
          Used as <code className="mono">${value}</code>
        </span>
      )}
    </>
  );
}

function ParamField({
  def,
  value,
  onChange,
  instruments,
  variables,
  nodeType,
  ownNodeId,
  siblings,
  problem = null,
}: {
  def: ParamDef;
  value: ParamValue;
  onChange: (v: ParamValue) => void;
  instruments: string[];
  variables: VarInfo[];
  nodeType: string;
  ownNodeId: string;
  /** the node's current parameter values (the Bars block's trigger list depends on its timeframes) */
  siblings: Record<string, ParamValue>;
  /** Patch D45: an instrument the coin rules refuse (shown under the field) */
  problem?: string | null;
}) {
  const listId = useId();
  const [browse, setBrowse] = useState(false);
  switch (def.type) {
    case "int":
    case "float":
      if (def.ref) {
        return (
          <RefNumberField
            label={def.label}
            value={typeof value === "string" ? value : Number(value)}
            onChange={onChange}
            variables={variables}
            isInt={def.type === "int"}
            min={def.min}
            max={def.max}
            staticOnly={def.ref === "static"}
          />
        );
      }
      return <NumberField def={def} value={Number(value)} onChange={onChange} />;
    case "expr":
      return <ExprField label={def.label} value={String(value)} onChange={onChange} allowInputs={nodeType === "calculus"} variables={variables} />;
    case "ident":
      if (nodeType === "get_variable") {
        const names = variables.map((v) => v.name);
        const list = names.includes(String(value)) ? names : [String(value), ...names];
        return (
          <>
            <select className="select" aria-label="Variable" value={String(value)} onChange={(e) => onChange(e.target.value)}>
              {list.map((n) => (
                <option key={n} value={n}>
                  ${n}
                </option>
              ))}
            </select>
            {!names.includes(String(value)) && (
              <span className="hint" style={{ color: "var(--short)" }}>
                No variable named ${String(value)}. Add a Variable block first.
              </span>
            )}
          </>
        );
      }
      return (
        <IdentField
          value={String(value)}
          onChange={onChange}
          taken={new Set(variables.filter((v) => v.nodeId !== ownNodeId).map((v) => v.name.toLowerCase()))}
        />
      );
    case "bool":
      return <Switch checked={!!value} onChange={onChange} label={value ? "on" : "off"} />;
    case "enum": {
      let choices = def.choices ?? [];
      const names: Record<string, string> = {};
      if (nodeType === "bars" && def.name === "trigger_interval") {
        // Patch 2.4d-1: the trigger is one of the selected timeframes ("" = Timeframe 1)
        const picked = barsTimeframes(siblings).map((t) => t.interval);
        choices = ["", ...picked.slice(1), ...(value && !picked.includes(String(value)) ? [String(value)] : [])];
        names[""] = `Timeframe 1 (${picked[0] ?? "1-MINUTE"})`;
      } else if (isBarsBlock(nodeType) && choices[0] === "") {
        names[""] = "none";
      }
      return (
        <select className="select" aria-label={isBarsBlock(nodeType) ? def.label : undefined} value={String(value)} onChange={(e) => onChange(e.target.value)}>
          {choices.map((c) => (
            <option key={c} value={c}>
              {names[c] ?? c}
            </option>
          ))}
        </select>
      );
    }
    case "instrument":
      return (
        <>
          <input
            className={`input mono ${problem ? "invalid" : ""}`}
            list={listId}
            value={String(value)}
            spellCheck={false}
            aria-invalid={!!problem}
            onChange={(e) => onChange(e.target.value.trim().toUpperCase())}
          />
          <datalist id={listId}>
            {instruments.map((i) => (
              <option key={i} value={i} />
            ))}
          </datalist>
          <div className="row" style={{ gap: 8 }}>
            <button type="button" className="btn sm" onClick={() => setBrowse(true)}>
              Browse instruments…
            </button>
            <span className="hint">Format SYMBOL-PRODUCT.BYBIT, e.g. BTCUSDT-LINEAR.BYBIT</span>
          </div>
          {browse && (
            <InstrumentPickerDialog
              title="Choose the instrument"
              mode="single"
              allowCustom
              value={[String(value)]}
              onChange={(ids) => ids[0] && onChange(ids[0])}
              onClose={() => setBrowse(false)}
            />
          )}
        </>
      );
    default:
      return <input className="input" value={String(value)} onChange={(e) => onChange(e.target.value)} />;
  }
}

/** Patch D45: the inline refusal of the instrument of a Bars / Market bars block (the compiler's coin rules); null = fine. */
function instrumentProblem(
  typeId: string,
  nodeId: string,
  value: string,
  coins: { main: string | null; feeds: { id: string; instrument: string }[] } | null,
): string | null {
  if (!coins) return null;
  const others = coins.feeds.filter((f) => f.id !== nodeId).map((f) => f.instrument);
  if (typeId === MARKET_BARS_ID) return feedCoinProblem(value, coins.main, others);
  if (typeId === MAIN_BARS_ID) return mainCoinProblem(value, coins.feeds.map((f) => f.instrument));
  return null;
}

/** Node/param pairs whose number is an order quantity in coins of the traded instrument. */
const QUANTITY_PARAMS: Record<string, string> = { position_size: "qty", max_position: "qty" };

/** Unit hint of a quantity parameter; shows min qty / lot step of the Bars node's instrument. */
function QuantityHint({ instrumentId }: { instrumentId: string | null }) {
  const [state, setState] = useState<{ id: string; limits: InstrumentLimits | null } | null>(null);
  useEffect(() => {
    if (!instrumentId) return;
    const ctl = new AbortController();
    api
      .get<InstrumentLimits>(`/data/instruments/${encodeURIComponent(instrumentId)}`, { signal: ctl.signal })
      .then((limits) => setState({ id: instrumentId, limits }))
      .catch(() => {
        if (!ctl.signal.aborted) setState({ id: instrumentId, limits: null });
      });
    return () => ctl.abort();
  }, [instrumentId]);
  const limits = state && state.id === instrumentId ? state.limits : null;
  return (
    <span className="hint" data-testid="quantity-hint">
      Coins of the traded instrument (base units), not USDT.
      {limits ? (
        <>
          {" "}
          {limits.instrument_id.split("-")[0]}: min order{" "}
          <code className="mono">{limits.min_quantity ?? limits.size_increment}</code>, lot step{" "}
          <code className="mono">{limits.size_increment}</code>
          {limits.min_notional != null && (
            <>
              , min notional <code className="mono">{limits.min_notional}</code>
            </>
          )}
          . A size below the min order is skipped.
        </>
      ) : instrumentId ? (
        " Minimum order size of the instrument not known (not in the data catalog)."
      ) : null}
    </span>
  );
}

export function Inspector({
  nodeId,
  def,
  params,
  label,
  issues,
  instruments,
  barsInstrument = null,
  coins = null,
  scaleHint = null,
  variables = [],
  onParam,
  onLabel,
  onDelete,
}: {
  nodeId: string;
  def: NodeDef;
  params: Record<string, ParamValue>;
  label: string | null;
  issues: Issue[];
  instruments: string[];
  /** instrument of the graph's Bars node, for the order-size hint */
  barsInstrument?: string | null;
  /** Patch D45: the coins of the canvas (the traded coin and each Market bars block's coin), for the same-coin rules */
  coins?: { main: string | null; feeds: { id: string; instrument: string }[] } | null;
  /** Constant nodes: what the connected condition compares this value with (scale hint) */
  scaleHint?: string | null;
  /** variables defined on the canvas (Patch 2.1), for `$name` fields and expression checks */
  variables?: VarInfo[];
  onParam: (name: string, v: ParamValue) => void;
  onLabel: (v: string) => void;
  onDelete: () => void;
}) {
  return (
    <div className="col gap-12">
      <div>
        <div className="row">
          <span className="cat-dot" style={{ background: CATEGORY_SOLID[def.category] }} />
          <h3 style={{ fontSize: 17 }}>{def.label}</h3>
          <span className="badge">{def.category}</span>
          <div className="sp" />
          <button className="btn sm danger" onClick={onDelete} title="Delete node (Del)">
            Delete
          </button>
        </div>
        <p className="dim" style={{ margin: "6px 0 0" }}>
          {def.description}
        </p>
        <p className="mono dim" style={{ margin: "4px 0 0", fontSize: 11 }}>
          id: {nodeId} · type: {def.id}
        </p>
        {def.id === MAIN_BARS_ID && (
          <p className="dim" style={{ margin: "6px 0 0" }} data-testid="traded-coin-note">
            This block is the <b>traded coin</b>: orders, sizing, stops and the built-in values (close, open, high, low, volume) always use it. Read other coins with Market bars blocks.
          </p>
        )}
        {def.id === MARKET_BARS_ID && (
          <p className="dim" style={{ margin: "6px 0 0" }} data-testid="market-bars-note">
            Read only: this block never trades its coin. Use a different coin from the Bars block and from the other Market bars blocks (same product type as the traded coin); wire a Price field to a port to use that coin&apos;s price.
          </p>
        )}
        {def.id === KRONOS_NODE_ID && (
          <p className="dim" style={{ margin: "6px 0 0" }} data-testid="kronos-note">
            {KRONOS_INSPECTOR_NOTE}
          </p>
        )}
      </div>

      {issues.length > 0 && (
        <div className="col" style={{ gap: 4 }}>
          {issues.map((i, k) => (
            <div key={k} className={`alert ${i.severity === "error" ? "bad" : "warn"}`}>
              <div>
                <code className="mono" style={{ fontSize: 10.5 }}>
                  {i.code}
                  {i.port ? ` · ${i.port}` : ""}
                </code>
                <div>{i.message}</div>
              </div>
            </div>
          ))}
        </div>
      )}

      <label className="field">
        <span className="lbl">Label (UI only)</span>
        <input className="input" value={label ?? ""} maxLength={40} placeholder={def.label} onChange={(e) => onLabel(e.target.value)} />
      </label>

      {def.params.length === 0 ? (
        <p className="dim">This node has no parameters.</p>
      ) : (
        def.params.filter((p) => isActive(p, params, def.params)).map((p) => (
          <Fragment key={p.name}>
          {def.id === MARKET_BARS_ID && p.name === "interval" && (
            <div className="field" data-testid="timeframes-heading">
              <span className="lbl">Timeframes of this coin (up to 4)</span>
              <span className="hint">
                Each timeframe gets its own output port, labelled with the coin and the timeframe. Every timeframe must be a whole multiple of the shortest one; no second-based timeframes. Rules and actions are still evaluated on the trigger timeframe of the Bars block and see the last closed candle of this coin.
              </span>
            </div>
          )}
          {def.id === "bars" && p.name === "interval" && (
            <div className="field" data-testid="timeframes-heading">
              <span className="lbl">Timeframes (up to 4)</span>
              <span className="hint">
                Pick up to four timeframes of this coin; each gets its own output port. The trigger timeframe drives the strategy, the others show the value of their last closed bar. Indicators, Kronos forecasts and Volume Profile (Rolling / Session) blocks can be wired to any port and then work on the candles of that port&apos;s own timeframe; a Precise Volume Profile needs the trigger timeframe&apos;s port, and VWAP the shortest one.
              </span>
            </div>
          )}
          {def.id === "armed_trailing_exit" && p.name === "tighten_1_profit" && (
            <div className="field" data-testid="tighten-heading">
              <span className="lbl">Tightening (optional)</span>
              <span className="hint">
                The trail narrows as profit grows, for example 1 % until +3 % peak profit, then 0.5 %. Each step has a profit and a narrower distance (0 switches a step off). The level never moves back. These steps cannot be combined with the profit_steps distance.
              </span>
            </div>
          )}
          <label className="field">
            <span className="lbl">{p.label}</span>
            <ParamField def={p} value={params[p.name] ?? p.default} onChange={(v) => onParam(p.name, v)} instruments={instruments} variables={variables} nodeType={def.id} ownNodeId={nodeId} siblings={params} problem={p.type === "instrument" ? instrumentProblem(def.id, nodeId, String(params[p.name] ?? p.default), coins) : null} />
            {p.description && <span className="hint">{p.description}</span>}
            {QUANTITY_PARAMS[def.id] === p.name && <QuantityHint instrumentId={barsInstrument} />}
            {def.id === "constant" && scaleHint && (
              <span className="hint" data-testid="scale-hint">
                {scaleHint}
              </span>
            )}
            {p.default !== undefined && p.type !== "bool" && p.type !== "expr" && p.type !== "ident" && (
              <span className="hint">
                default: <code className="mono">{String(p.default)}</code>
              </span>
            )}
          </label>
          {p.type === "instrument" && instrumentProblem(def.id, nodeId, String(params[p.name] ?? p.default), coins) && (
            // outside the label: inside it the text would become part of the input's accessible name
            <span className="hint" style={{ color: "var(--short)" }} data-testid="feed-coin-problem" role="alert">
              {instrumentProblem(def.id, nodeId, String(params[p.name] ?? p.default), coins)}
            </span>
          )}
          </Fragment>
        ))
      )}

      {(def.inputs.length > 0 || def.outputs.length > 0) && (
        <div>
          <div className="field">
            <span className="lbl">Ports</span>
          </div>
          <div className="col" style={{ gap: 4, marginTop: 6 }}>
            {def.inputs.map((p) => (
              <div key={`i-${p.name}`} className="row mono" style={{ fontSize: 12 }}>
                <span className="pdot" style={{ background: PORT_COLOR[p.type] }} /> in · {p.name}
                <span className="dim">: {p.type}</span>
                {p.required && <span className="badge warn">required</span>}
              </div>
            ))}
            {visibleOutputs(def, params).map((p) => (
              <div key={`o-${p.name}`} className="row mono" style={{ fontSize: 12 }}>
                <span className="pdot" style={{ background: PORT_COLOR[p.type] }} /> out · {p.name}
                {((def.id === "bars" && barsTimeframes(params).length > 1) || def.id === MARKET_BARS_ID) && <span data-testid="port-timeframe"> ({p.label})</span>}
                <span className="dim">: {p.type}</span>
                {rangeTag(p.range) && <span className="badge">range {rangeTag(p.range)}</span>}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
