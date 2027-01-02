// Types of the platform API.

export type PortType = "bar" | "series" | "bool" | "size" | "branch" | "bias";
export type Category = "source" | "variable" | "indicator" | "math" | "condition" | "logic" | "direction" | "action" | "risk";
export type ParamType = "int" | "float" | "bool" | "enum" | "instrument" | "text" | "ident" | "expr";
export type ParamValue = number | boolean | string;

export interface ParamDef {
  name: string;
  type: ParamType;
  label: string;
  default: ParamValue;
  min?: number;
  max?: number;
  choices?: string[];
  description?: string;
  /** Patch 2.1: a number parameter that also accepts a variable written $name ("static": constant or input variables only) */
  ref?: "static" | "dynamic";
  /** Patch 2.1: the parameter only applies when every listed parameter has one of the listed values */
  show_if?: Record<string, ParamValue[]>;
  /** Patch 2.4a+: the value of a SAVED node that lacks this parameter, when it differs from `default` (VWAP reset: saved graphs mean "none", a new block gets "day") */
  absent?: ParamValue;
}

/** Value scale of a series output port (Patch D5); absent when unknown. */
export type PortRange =
  | { kind: "bounded"; min: number; max: number }
  | { kind: "price" | "price_diff" | "constant" };

export interface PortDef {
  name: string;
  type: PortType;
  label: string;
  required?: boolean;
  range?: PortRange;
}

export interface NodeDef {
  id: string;
  category: Category;
  label: string;
  description?: string;
  params: ParamDef[];
  inputs: PortDef[];
  outputs: PortDef[];
  singleton: boolean;
}

export interface NodesResponse {
  schema_version: number;
  categories: Category[];
  port_types: PortType[];
  intervals: string[];
  nodes: NodeDef[];
  /** Patch D45d: the numbers the API enforces and the web only shows (absent from an older API: the web's fallbacks apply) */
  limits?: { max_market_bars?: number; live_feed_history_limit?: number };
}

export interface GraphNode {
  id: string;
  type: string;
  params: Record<string, ParamValue>;
  label?: string | null;
  position?: { x: number; y: number };
}

export interface GraphEdge {
  id?: string;
  source: string;
  source_port: string;
  target: string;
  target_port: string;
}

export interface Graph {
  schema_version: number;
  name: string;
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface Issue {
  severity: "error" | "warning";
  code: string;
  message: string;
  node_id?: string | null;
  port?: string | null;
  edge_id?: string | null;
}

/** Patch 2.1: one input parameter of a strategy (an input Variable block that feeds an action). */
export interface InputSpec {
  name: string;
  default: number;
  /** allowed range (declared bounds narrowed by the parameters that read the input) */
  min: number;
  max: number;
  integer: boolean;
}

export interface CompileInfo {
  instrument_id?: string;
  interval?: string;
  bar_type?: string;
  warmup_bars?: number;
  /** Patch 2.8: history bars the blocks other than the volume blocks need (present only when the strategy has Volume Profile / VWAP / OBV blocks: a live start pre-warms those from klines) */
  warmup_bars_other?: number;
  /** Patch 2.4d-2: a multi-timeframe strategy warms its longer timeframes from their own klines (absent for a single timeframe) */
  native_warmup?: {
    /** false for graphs with volume blocks: they keep the aggregated warm-up */
    enabled: boolean;
    /** base-series bars of history the base series needs on its own */
    base_bars: number;
    slots: { slot: number; interval: string; seconds: number; bars: number }[];
  };
  indicator_count?: number;
  order_action_nodes?: string[];
  places_orders?: boolean;
  product?: string;
  /** Patch 2.1: input parameters (absent when the strategy has none) */
  inputs?: InputSpec[];
  /** Patch 2.5: a Volume Profile POC block reads live trades (Precise mode): live only, no backtests */
  precise_poc?: boolean;
  /** Patch D44: node features the strategy needs (["timeframe_blocks"]: Kronos / Volume Profile on an additional timeframe); a node that does not publish one refuses the deploy with node_needs_restart */
  needs_node?: string[];
  /** Patch D44: one row per Kronos block (its timeframe slot, interval, candle size in ns, bar type, base series or not, late) */
  kronos?: KronosInfoRow[];
  /** Patch D45: one row per USED Market bars block (the other coins of the strategy); absent without such blocks */
  feeds?: FeedInfoRow[];
}

/** Patch D45: one timeframe of a Market bars block in `info.feeds[].timeframes`. */
export interface FeedTimeframeRow {
  slot: number;
  clock: number;
  port: string;
  interval: string;
  bars_per_bar?: number;
  used?: boolean;
}

/** Patch D45: one `info.feeds[]` row of a compile (a Market bars block). */
export interface FeedInfoRow {
  index: number;
  node_id: string;
  instrument_id: string;
  product?: string;
  base_interval?: string;
  base_ns?: number;
  bar_type?: string;
  timeframes?: FeedTimeframeRow[];
  span_ns?: number;
  history_bars?: number;
}

/** Patch D44: one `info.kronos[]` row of a compile. */
export interface KronosInfoRow {
  slot?: number;
  interval?: string;
  bar_ns?: number;
  bar_type?: string;
  base?: boolean;
  late?: boolean;
  trigger_ns?: number;
  [key: string]: unknown;
}

export interface CompileResult {
  ok: boolean;
  code?: string | null;
  code_sha256?: string;
  graph_sha256?: string;
  compiler_version?: number;
  info?: CompileInfo;
  errors: Issue[];
  warnings: Issue[];
}

export interface StrategyCompileResult extends CompileResult {
  strategy_id: string;
  version: number;
  /** false: this version was deployed, its stored module was left unchanged */
  persisted?: boolean;
  persist_note?: string;
}

export interface Strategy {
  id: string;
  name: string;
  created_at: number;
  updated_at: number;
  current_version: number;
  compile_ok: boolean;
  code_sha256: string | null;
  graph_sha256: string | null;
  instrument_id: string | null;
  interval: string | null;
  places_orders: boolean | null;
  /** Patch D45: the other coins (Market bars blocks) of the current version, e.g. ["BTCUSDT-LINEAR.BYBIT"]; absent without any or on an older API */
  other_coins?: string[];
}

export interface Version {
  strategy_id: string;
  version: number;
  graph: Graph;
  graph_sha256: string | null;
  code_sha256: string | null;
  compiler_version: number | null;
  compile_ok: boolean;
  errors: Issue[];
  warnings: Issue[];
  info: CompileInfo | null;
  created_at: number;
  note: string | null;
  code?: string | null;
}

export interface StrategyDetail extends Strategy {
  version: Version;
}

export interface VersionRow {
  version: number;
  graph_sha256: string | null;
  code_sha256: string | null;
  compile_ok: boolean;
  created_at: number;
  note: string | null;
}

// ----- data

export interface CatalogInstrument {
  instrument_id: string;
  type: string;
  price_precision: number;
  size_precision: number;
  base_currency: string;
  quote_currency: string;
}

export interface Segment {
  start: string;
  end: string;
}

export interface CatalogBarType {
  bar_type: string;
  instrument_id: string;
  interval: string;
  price_type: string;
  /** Patch D64: only on a MARK series ("Mark price (used by Realistic backtests, not a strategy series)") */
  label?: string | null;
  aggregation_source: string;
  start: string;
  end: string;
  segments: Segment[];
  rows: number;
}

export interface Catalog {
  instruments: CatalogInstrument[];
  bar_types: CatalogBarType[];
}

export interface ExchangeInstrument {
  symbol: string;
  base: string;
  quote: string;
  instrument_id: string;
}

export interface DataJobResult {
  instrument_id: string;
  bar_type: string;
  bars_fetched: number;
  bars_added: number;
  first: string | null;
  last: string | null;
  instrument_written: boolean;
  // Patch D1 (gap-only downloads); absent on results of jobs run before D1
  mode?: "gaps_only" | "full_refresh";
  period?: { start: string; end: string };
  expected_bars?: number;
  existing_bars?: number;
  missing_ranges_found?: number;
  missing_bars_found?: number;
  already_complete?: boolean;
  no_closed_bars?: boolean;
  fetch_windows?: number;
  missing_ranges?: { start: string; end: string; bars: number }[];
  still_missing_ranges?: number;
  still_missing_bars?: number;
  still_missing?: { start: string; end: string; bars: number }[];
}

export interface DataJob {
  id: string;
  state: "queued" | "running" | "completed" | "failed" | "cancelled";
  progress: number;
  message: string | null;
  params: Record<string, unknown>;
  results: Record<string, DataJobResult> | null;
  created_at: number;
  finished_at: number | null;
}

export interface Recording {
  node_recording: { enabled: boolean; bar_spec: string | null; bar_types: string[] } | null;
  recorder: {
    alive: boolean;
    ts: number | null;
    bars_written_total: number;
    last_flush: number | null;
    last_error: string | null;
    streams: string[];
    bar_types: Record<string, { written: number; buffered: number; last_bar: string | null }>;
    dropped_entries?: number;
    dropped_by_reason?: Record<string, number>;
    // Patch D71: damaged candle files moved to quarantine, series that cannot be stored, repairs applied
    quarantined?: { time: string; series: string | null; folder?: string | null; file: string | null; reason: string | null; bytes: number | null; kept_in: string | null; span_start?: string | null; span_end?: string | null; history_back: boolean }[];
    flush_failing?: { series: string; error: string; since: string; last: string }[];
    recovered?: { time: string; series: string | null; operation: string | null; bars_restored: number | null }[];
    recovery_failed?: { time: string; series: string | null; reason: string | null }[];
  } | null;
  streams: { bar_type: string; entries: number }[];
  note?: string;
}

// ----- backtests

export type JobState = "queued" | "running" | "completed" | "failed" | "timeout" | "cancelled";

export interface BacktestJob {
  id: string;
  name: string | null;
  source: "compiled" | "custom";
  strategy_id: string | null;
  strategy_version: number | null;
  code_sha256: string | null;
  state: JobState;
  phase: string;
  progress: number;
  error: string | null;
  created_at: number;
  finished_at: number | null;
  params: {
    bar_type?: string;
    start?: string;
    end?: string;
    starting_balance?: number;
    [k: string]: unknown;
  };
  summary: Summary | null;
  /** Patch D64: "fast" (also when missing: runs stored before D64) or "realistic"; the slippage is null for Fast */
  mode?: "fast" | "realistic";
  slippage_bps?: { candle_close: number; stop: number; target: number } | null;
}

export interface OpenPosition {
  side: string;
  qty: number;
  entry_time: string;
  entry_price: number;
  unrealized_pnl: number;
}

export interface Summary {
  starting_balance: number;
  ending_equity: number;
  net_pnl: number;
  return_pct: number;
  realized_pnl: number;
  max_drawdown: number;
  max_drawdown_pct: number;
  sharpe: number | null;
  sortino: number | null;
  win_rate: number | null;
  trades: number;
  winning_trades: number;
  losing_trades: number;
  profit_factor: number | null;
  avg_win: number | null;
  avg_loss: number | null;
  expectancy: number | null;
  fees_total: number;
  orders: number;
  fills: number;
  open_position: OpenPosition | null;
  bars: number;
  period_start: string;
  period_end: string;
  ratio_method?: string;
  /** Patch D66 (Realistic runs with funding): net_pnl is AFTER funding; the figure before it is beside it. */
  funding_total?: number;
  net_pnl_before_funding?: number;
  /** present (true) when every trade figure is after funding; absent: the trade figures are before it */
  figures_after_funding?: boolean;
  realized_pnl_before_funding?: number;
}

export interface EquityPoint {
  t: number;
  v: number;
}

/** Patch D14: the three trade sets the KPIs and curves are split into (a trade belongs to its ENTRY side) */
export type Side = "all" | "long" | "short";

/** Patch D14: KPIs of one trade set; every curve-based figure is on the realised-at-close curve */
export interface SideStats {
  trades: number;
  winning_trades: number;
  losing_trades: number;
  win_rate: number | null; // 0..1
  profit_factor: number | null; // gross win / gross loss; null without losses
  profit_factor_infinite: boolean; // wins but no losses
  gross_win: number;
  gross_loss: number; // positive
  avg_win: number | null;
  avg_loss: number | null; // negative
  avg_win_loss_ratio: number | null;
  net_pnl: number;
  largest_win: number | null;
  largest_loss: number | null; // negative
  avg_duration_s: number | null;
  max_drawdown: number;
  max_drawdown_pct: number; // percent
  max_equity: number;
  final_equity: number;
}

/** Patch D14: `by_side` of a result (absent in results stored before D14) */
export interface BySide {
  basis: "realised_at_close";
  stats: Record<Side, SideStats>;
  curves: Record<Side, EquityPoint[]>;
  /** the figures of the mark-to-market "All" curve (`equity`), for reference */
  mark_to_market?: { max_drawdown: number; max_drawdown_pct: number; max_equity: number; final_equity: number };
}

export interface Bar {
  t: number;
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
}

export interface TradeMarker {
  time: number;
  kind: "entry" | "exit";
  side: "BUY" | "SELL";
  price: number;
  qty: number;
  trade_id: string | null;
  pnl?: number;
}

export interface Trade {
  id: string;
  side: "LONG" | "SHORT";
  qty: number;
  entry_time: string;
  entry_price: number;
  exit_time: string;
  exit_price: number;
  pnl: number;
  return_pct: number;
  fees: number;
  duration_s: number;
  /** Patch D66: the funding of this trade (signed, negative = paid); only in a Realistic run that counted funding. */
  funding?: number;
  /** the engine's profit; present when `pnl` already holds `funding` */
  pnl_before_funding?: number;
}

export interface OrderRow {
  id: string;
  time: string;
  side: string;
  type: string;
  qty: number;
  filled_qty: number;
  avg_price: number | null;
  status: string;
  reduce_only: boolean;
  fees: number;
}

/** Order-size feedback (Patch D2): non-blocking sizing warning from the pre-flight check. */
export interface SizingWarning {
  severity: "warning";
  code: string;
  message: string;
  suggestion?: string | null;
}

/** Patch 5.3: non-blocking notice of a validate-only deployment request (e.g. kronos_forecaster_unreachable); absent in older APIs. */
export interface DeployWarning {
  severity: "warning";
  code: string;
  message: string;
}

/** Patch 5.3: GET/PUT /api/settings/forecast (Kronos "refresh every N bars" per interval). */
export interface ForecasterStatus {
  configured: boolean;
  reachable: boolean;
  message: string;
  model: string | null;
}

/** Patch D61: which engine the forecasts come from (an API older than D61 sends none). */
export interface ForecastEngine {
  name: "fast" | "exact" | null;
  label: string | null;
  text: string;
  ready: boolean;
  fingerprint: string;
  batch_workers: number;
  stored_current: number;
  stored_other: number;
  changed_from: string | null;
}

export interface ForecastDoc {
  intervals: string[];
  every_n: Record<string, number>;
  defaults: Record<string, number>;
  custom: string[];
  min: number;
  max: number;
  forecaster: ForecasterStatus;
  engine?: ForecastEngine;
}

/** Patch 5.3: one Kronos block in the pre-flight forecast summary. */
export interface ForecastBlock {
  node_id: string;
  index: number;
  lookback: number;
  horizon: number;
  samples: number;
  seed: number;
  every_n: number;
  every_source: "settings" | "node";
  forecasts: number;
  cached: number;
  missing: number;
  seconds_each: number;
  seconds_each_source: "estimated" | "measured";
  /** Patch D69: a stored time per forecast that looked wrong (outside what is plausible) and was NOT used; only given then */
  seconds_measured_ignored?: number;
  /** Patch D44: only on a block of a non-base timeframe of the Bars block (its slot 2..4, interval and bar type) */
  slot?: number;
  interval?: string;
  bar_type?: string;
}

/** Patch D44: the candle series a timeframe's Kronos blocks read (their own timeframe, not the base series). */
export interface ForecastCandles {
  interval: string;
  rows: number;
  source: "catalog" | "mixed" | "aggregated" | "none";
  from_base: boolean;
  missing: number;
}

/** Patch D44: the forecasts of the Kronos blocks that read one timeframe. */
export interface ForecastTimeframe {
  interval: string;
  blocks: number;
  forecasts: number;
  cached: number;
  missing: number;
  skipped: number;
  candles?: ForecastCandles;
}

/** Patch 5.3: the `forecast` object of the pre-flight (and of the kronos_too_many_forecasts refusal). */
export interface ForecastInfo {
  blocks: ForecastBlock[];
  /** Patch D44: one entry per timeframe the Kronos blocks read; the size limit applies to the total, the compute limit to the missing ones (absent in older APIs) */
  timeframes?: ForecastTimeframe[];
  forecasts: number;
  cached: number;
  missing: number;
  est_seconds: number;
  level: "ok" | "warn";
  warn_forecasts: number;
  warn_seconds: number;
  /** the most forecasts a run may still have to compute (stored ones do not count) */
  max_forecasts: number;
  max_seconds: number;
  /** Patch D79: the most forecasts one backtest carries, stored or not (absent in older APIs) */
  max_backtest_forecasts?: number;
  forecaster: { reachable: boolean; message: string };
}

/** Patch 5.3: result.meta.kronos of a finished backtest. */
export interface KronosMeta {
  used: boolean;
  message: string;
  forecasts: number;
}

/** Sizing limits of one catalog instrument (GET /api/data/instruments/{id}). */
export interface InstrumentLimits {
  instrument_id: string;
  size_increment: string;
  min_quantity: string | null;
  max_quantity: string | null;
  margin_init?: number;
  min_notional: number | null;
  min_notional_currency?: string | null;
  price_precision: number;
  size_precision: number;
  base_currency?: string | null;
  quote_currency?: string | null;
}

/** Entries the strategy signalled but skipped because of the order size (absent in old results). */
export interface SkippedEntries {
  total: number;
  by_reason: { reason: string; count: number; detail: string }[];
}

export interface ResultWarning {
  severity?: string;
  code: string;
  message: string;
}

/** Patch D4: the engine's margin figures of a backtest (result.margin). */
export interface MarginStats {
  leverage: number;
  /** false: the strategy was compiled before compiler v7 (or is custom code), so its size ignored the leverage */
  sizing_applied: boolean;
  peak_margin_used: number;
  peak_margin_pct_of_start: number;
  lowest_free_balance: number;
  margin_denied_orders: number;
  denied_orders: number;
}

export interface BacktestResult {
  job: BacktestJob;
  margin?: MarginStats;
  status: string;
  skipped_entries?: SkippedEntries;
  warnings?: ResultWarning[];
  summary: Summary;
  equity: EquityPoint[];
  by_side?: BySide;
  bars: Bar[];
  bars_downsampled: boolean;
  markers: TradeMarker[];
  trades: Trade[];
  orders: OrderRow[];
  nautilus?: Record<string, unknown>;
  meta: { instrument_id: string; bar_type: string; elapsed_secs: number; code_sha256: string | null; kronos?: KronosMeta; feeds?: FeedsMeta; mode?: "fast" | "realistic"; slippage_bps?: { candle_close: number; stop: number; target: number } | null; realistic?: RealisticMeta };
}

/** Patch D64: result.meta.realistic of a Realistic backtest (every figure may be missing). */
export interface RealisticMeta {
  mark_minutes?: number;
  mark_candles?: number;
  mark_holes?: number;
  mark_hole_minutes?: number;
  first_holes?: { from?: string; to?: string; minutes?: number }[];
  exits_on_mark?: number;
  exits_without_level?: number;
  gap_exits?: number;
  entries?: number;
  candle_exits?: number;
  /** Patch D66: what the backtester APPLIED (`funding`, `limit_through`, `stop_entry_slippage`) and what it saw */
  applied?: string[];
  limit_fill?: "through" | "touch";
  limit_touches?: number;
  limit_touched_unfilled?: number;
  stop_entries?: number;
  stop_entry_gaps?: number;
  funding?: FundingMeta;
}

/** Patch D66: result.meta.realistic.funding. */
export interface FundingMeta {
  requested?: boolean;
  applied?: boolean;
  reason?: string;
  rows?: number;
  payments?: number;
  total?: number;
  in_open_position?: number;
  mark_missing?: number;
  interval_hours?: number | null;
  covered_from?: string | null;
  covered_to?: string | null;
  uncovered?: { from?: string; to?: string }[];
  uncovered_ranges?: number;
}

/** Patch D45: result.meta.feeds of a backtest of a strategy with Market bars blocks. */
export interface FeedsMeta {
  /** every figure may be absent (older results, newer API versions); known extras: missing_before_first, missing_after_last */
  coins: { feed?: number; node_id?: string; instrument_id?: string; bar_type?: string; bars?: number; history_bars?: number; holes?: number; late?: number; missing_before_first?: number; missing_after_last?: number }[];
  deferred?: number;
  timeouts?: number;
  ignored?: number;
  holes?: number;
  late?: number;
}

/** Patch D45: `other_coins` of the backtest pre-flight. */
export interface PreflightOtherCoins {
  coins: { index: number; node_id: string; instrument_id: string; base_interval: string }[];
  data_ok: boolean;
  problems: { feed?: number; node_id?: string; instrument_id?: string; reason?: string; message: string }[];
  warnings: { severity?: string; code: string; message: string }[];
}

// ----- node status / deployments

export type Environment = "demo" | "testnet" | "mainnet";
/** environments that have an exchange API key pair (Demo is the local paper account: no keys) */
export type KeyEnvironment = "testnet" | "mainnet";

export interface NodeStatus {
  available: boolean;
  reason?: string;
  age_seconds?: number;
  ts?: number;
  environment?: Environment;
  key_pairs?: Record<Environment, boolean>;
  key_sources?: Partial<Record<KeyEnvironment, "store" | "env" | null>>;
  /** the real-money gate is open on this node (the Settings switch or the old `.env` line; Patch D70) */
  mainnet_confirm_set?: boolean;
  /** Patch D70: which source opened it; only a real-money node says */
  mainnet_gate_source?: GateSource | null;
  mode?: string;
  mode_source?: string;
  paper?: boolean;
  trading_epoch?: string;
  mode_notice?: string | null;
  engine_version?: string;
  node?: { state: string; started_at: number | null; last_error: string | null; updated_at: number | null };
  record_bars?: {
    enabled: boolean;
    bar_spec: string | null;
    bar_types: string[];
    /** Patch D73: where each value came from ("settings" or "env"), the defaults and what was wrong in the saved section (an older node sends none of them) */
    sources?: Record<string, "settings" | "env">;
    env_default?: { enabled: boolean; bar_spec: string; second_bars: boolean };
    problems?: string[];
  };
  engine?: "single" | "multi";
  deployments?: { id: string; state: string; error?: string | null; instrument_id?: string | null; nautilus_strategy_id?: string | null; risk_cap?: string }[];
  deployment?: {
    state: "loaded" | "paused_restart" | "stopped" | "error" | "none" | string;
    id?: string | null;
    strategy_name?: string | null;
    strategy_version?: number | null;
    code_sha256?: string | null;
    environment?: Environment | null;
    instrument_id?: string | null;
    places_orders?: boolean;
    dry_run?: boolean;
    orders_enabled?: boolean;
    error?: string | null;
  };
  supervisor?: {
    state: string;
    child_pid: number | null;
    child_started_at: number | null;
    restarts: number;
    last_restart_reason: string | null;
    manifest_fingerprint: string | null;
  };
}

export interface RiskLimits {
  max_order_notional?: number;
  max_position_qty?: number;
  max_order_submit_rate?: string;
}

export interface Deployment {
  id: string;
  strategy_id: string;
  strategy_version: number;
  strategy_name: string;
  code_sha256: string;
  environment: Environment;
  instrument_id: string;
  risk: RiskLimits;
  dry_run: boolean;
  flatten_only: boolean;
  /** Patch D4: multiplies "% of equity" sizing (1 = unchanged) */
  sizing_leverage?: number;
  /** Patch 2.1: the input parameter values this deployment runs with */
  inputs?: Record<string, number>;
  /** Patch 3.2: the deployment's name ("<strategy> v<version> · <coins> · <short inputs>", editable); older APIs send none */
  label?: string;
  places_orders: boolean;
  state: "active" | "stopped" | "superseded";
  created_at: number;
  stopped_at: number | null;
  stop_reason: string | null;
  paused_restart?: boolean;
  /** Patch 3.0: the deployment slot (derived from the instrument) and the Nautilus strategy id the multi engine runs it under */
  slot?: string;
  nautilus_strategy_id?: string;
  /** Patch 3.0: what the node reports for THIS deployment (multi engine: one entry per deployment) */
  node_state?: string | null;
  node_error?: string | null;
  /** Patch 3.1: every coin of the deployment (one strategy instance each); `instrument_id` is the first. Older APIs send none. */
  instruments?: string[];
  instrument_count?: number;
  /** Patch 3.1: the position cap of each coin (empty for old rows) */
  risk_by_instrument?: Record<string, { max_position_qty: number }>;
  /** Patch 3.1: one entry per instance with what the node reports for it (state/error/risk_cap null when unreported) */
  instances?: DeploymentInstance[];
  /** Patch 3.1: overall state from the instances: running | degraded | loading | paused_restart | needs_restart | error */
  deployment_state?: string | null;
  /** Patch 3.3: the watchdog / order-budget alerts of its instances (empty when none; older APIs send none) */
  alerts?: IsolationAlert[];
  /** Patch D45: the other coins (Market bars blocks) the strategy reads; [] without any, absent on an older API */
  feeds?: DeploymentFeed[];
}

/** Patch D45: one Market bars block of a deployed strategy. */
export interface DeploymentFeed {
  node_id: string;
  instrument_id: string;
  intervals: string[];
}

/** Patch D45: what the node reports about the other coins' streams of one instance. */
export interface FeedStatus {
  state: "ok" | "stale";
  alert: string | null;
  coins?: { feed?: number; instrument_id?: string; behind_bars?: number | null; last_bar_ns?: number | null; late?: number }[];
  deferred?: number;
  timeouts?: number;
  ignored?: number;
  held?: number;
  held_dropped?: number;
  waiting_for_history?: boolean | number;
  history?: Record<string, unknown>;
}

/** Patch 3.1: one instance (one coin) of a deployment. */
export interface DeploymentInstance {
  instrument_id: string;
  slot: string;
  nautilus_strategy_id: string;
  state?: string | null;
  error?: string | null;
  risk_cap?: string | null;
  /** Patch D45d: why a loading instance waits a moment before it starts (its other coins' newest bar is not final yet); absent on an older node */
  start_wait?: string | null;
  /** Patch 3.3: why the cap is what it is (rc9 cannot add an engine cap to a running node) */
  risk_cap_note?: string | null;
  /** Patch 3.3: handler timing of this instance's strategy on the shared event loop */
  watchdog?: WatchdogStatus | null;
  /** Patch 3.3: the instance's share of the node's order rate (null for a dry run / log-only) */
  order_budget?: OrderBudgetStatus | null;
  /** Patch 3.3: the node's kill report for this instance (null when never killed) */
  kill?: KillInstanceReport | null;
  /** Patch D63: the size limits the node itself enforces for this instance and what it has refused (null on an older node) */
  order_limits?: OrderLimitsStatus | null;
  /** Patch D45: the other coins' streams of this instance (null / absent without Market bars blocks or on an older node) */
  feeds?: FeedStatus | null;
  since?: number | null;
}

/** Patch 3.3: handler times (ms) of one strategy over the last minute, and its alert. */
export interface WatchdogStatus {
  calls: number;
  p50_ms: number;
  p99_ms: number;
  max_ms: number;
  max_ever_ms?: number;
  window_secs?: number;
  slow_calls?: number;
  worst_handler?: string | null;
  alert: string | null;
  limit_p99_ms?: number;
  limit_call_ms?: number;
  /** the watchdog stopped this instance's NEW orders (NODE_WATCHDOG_AUTO_PAUSE); positions are never closed */
  paused?: string | null;
  auto_pause?: boolean;
}

/** Patch 3.3: the per-deployment order budget (new orders per second; exits are never dropped). */
export interface OrderBudgetStatus {
  rate_per_sec: number;
  own_rate_per_sec?: number;
  node_rate_per_sec?: number;
  share_per_sec?: number;
  capacity?: number;
  submitted?: number;
  exit_orders?: number;
  dropped?: number;
  dropped_recent?: number;
  alert: string | null;
  blocked?: string | null;
}

export interface KillStep {
  step: string;
  ok: boolean;
  detail?: string;
  opened?: number;
  cancelled?: number;
  closed?: number;
  remaining?: number;
  cancel_requests?: number;
}

/** Patch 3.3: what the node did to one instance of a killed deployment. */
export interface KillInstanceReport {
  kill_id?: string;
  state?: "running" | "done" | "incomplete";
  ok?: boolean;
  steps?: KillStep[];
  orders_cancelled?: number;
  orders_remaining?: number;
  positions_closed?: number;
  positions_remaining?: number;
  errors?: string[];
  /** state `incomplete`: the persistent warning */
  alert?: string;
}

/** Patch 3.3: the answer of POST /deployments/<id>/kill (200 done, 202 pending) and of GET .../kill. */
export interface KillResponse {
  state: "none" | "pending" | "done" | "incomplete";
  kill_id?: string;
  ok?: boolean;
  requested_at?: string;
  deployment_id?: string;
  orders_cancelled?: number;
  orders_remaining?: number;
  positions_closed?: number;
  positions_remaining?: number;
  errors?: string[];
  instances?: { instrument_id: string; ok?: boolean; steps?: KillStep[]; errors?: string[]; orders_cancelled?: number; positions_closed?: number; orders_remaining?: number; positions_remaining?: number; state?: string | null; kill?: KillInstanceReport | null }[];
}

/** Patch D63: the node's own check of order size (per-order notional and position size). */
export interface OrderLimitsStatus {
  max_order_notional: number | null;
  max_position_qty: number | null;
  enforced_by?: string;
  checked?: number;
  denied_notional?: number;
  denied_position?: number;
  denied_price_unknown?: number;
  denied_unreadable?: number;
  denied_other_instrument?: number;
  /** every refusal, whatever the reason */
  denied_total?: number;
  alert?: string | null;
  last_denied?: { at: string; reason: string } | null;
}

/** Patch 3.3: one alert of a deployment (handler timing or order budget). */
export interface IsolationAlert {
  kind: "watchdog" | "order_budget" | "order_limits" | "kill_incomplete" | "feed";
  instrument_id: string;
  text: string;
}

/** Patch 3.1: what N instances add up to (sizing applies to EACH coin); every figure may be null. */
export interface ExposureSummary {
  instances: number;
  per_instance_percent: number | null;
  total_percent: number | null;
  per_instance_notional: number | null;
  /** the SUM of each coin's own notional; null as soon as one coin's price is unknown */
  total_notional: number | null;
  per_instrument?: { instrument_id: string; notional: number | null; capped_by: string | null }[];
  /** a fixed-quantity size: the same number of coins on every instrument */
  has_fixed_qty?: boolean;
  max_order_notional: number | null;
  total_max_order_notional: number | null;
}

export interface DeploymentsResponse {
  /** Patch 3.0: "multi" runs several deployments at once and adds/removes them without restarting the node */
  engine?: "single" | "multi";
  /** the newest active deployment (compatibility with the single-deployment UI) */
  current: Deployment | null;
  /** every active deployment, newest first (Patch 3.0); older APIs send only `current` */
  active?: Deployment[];
  migration_note?: string | null;
  node: NodeStatus;
  history: Deployment[];
  /** Patch D63: always false now (a mainnet deployment asks for no typed phrase); an older API may still send true */
  mainnet_confirm_phrase_required?: boolean;
}

export interface DeployRequest {
  strategy_id: string;
  version: number;
  code_sha256?: string;
  /** optional: the deployment always follows the active mode; when sent it must equal it */
  environment?: Environment;
  instrument_id: string;
  /** Patch 3.1 (multi engine): more than one coin = one strategy instance per coin; `instrument_id` is the first */
  instrument_ids?: string[];
  risk: RiskLimits;
  /** Patch 3.1: a position cap per coin, in that coin's own units (required for every coin of an order-placing multi-coin deploy) */
  risk_by_instrument?: Record<string, { max_position_qty: number }>;
  dry_run: boolean;
  validate_only?: boolean;
  /** Patch D4: testnet/mainnet only (Demo uses the paper account leverage from Settings); default 1 */
  sizing_leverage?: number;
  /** Patch 2.1: input parameter values (name -> number); omitted ones use their defaults */
  inputs?: Record<string, number>;
  /** Patch 3.2: the deployment's name; omitted = generated by the API */
  label?: string;
}

/** Patch D4: what the sizing leverage does to the strategy's sizes (confirm dialog). */
export interface SizingSummary {
  leverage: number;
  price: number | null;
  balance: number | null;
  margin_rate: number;
  paper: boolean;
  max_order_notional: number | null;
  max_position_qty: number | null;
  sizes: {
    mode: "fixed_qty" | "percent_equity";
    value: number;
    effective_percent: number | null;
    margin_percent: number | null;
    quantity: number | null;
    notional: number | null;
    margin: number | null;
    capped_by: "max_position" | "max_order_notional" | null;
  }[];
  /** Patch 3.1: only for a multi-coin request. The summary may then have `sizes: []` (no percent sizes). */
  exposure?: ExposureSummary;
}

export interface DeployResponse {
  validated: boolean;
  written: boolean;
  orders_enabled: boolean;
  confirm_phrase_required?: boolean;
  deployment?: Deployment;
  manifest_preview?: Record<string, unknown>;
  /** order-size warnings of a validate-only request (non-blocking, Patch D2) */
  sizing_warnings?: SizingWarning[];
  /** other non-blocking notices of a validate-only request (Patch 5.3: kronos_forecaster_unreachable) */
  warnings?: DeployWarning[];
  /** effective size / margin of the sizing leverage (validate-only requests, Patch D4) */
  sizing_summary?: SizingSummary | null;
  /** second-candle strategies (Patch 1.1b): no exchange history, the indicators warm up live */
  second_bars?: SecondBarsInfo | null;
  note?: string;
}

export interface SecondBarsInfo {
  interval: string;
  history_warmup: false;
  warmup_bars: number;
  live_warmup_seconds: number;
  note: string;
}

export interface OpenPositions {
  count: number | null;
  ids?: string[];
  source?: string;
}

export interface StopResponse {
  stopped: boolean;
  /** Patch 3.0: `all=true` stops every deployment */
  all?: boolean;
  /** engine mismatch / leftover manifest files removed by a stop (never a refusal) */
  engine_warnings?: string[];
  count?: number;
  flattening?: boolean;
  stop_id?: string;
  was_active?: Deployment | null;
  deployment?: Deployment;
  open_positions?: OpenPositions;
  warning?: string;
  note?: string;
}

export interface AuditEntry {
  id: number;
  ts: number;
  actor: string;
  action: string;
  detail: Record<string, unknown>;
}

export interface Health {
  status: string;
  /** the platform ("Lab") version */
  version: string;
  engine?: {
    /** NautilusTrader version (the node's if known, else the API's) */
    version: string | null;
    node: string | null;
    platform_api: string | null;
    mismatch: boolean;
  };
  components: {
    database?: { ok: boolean };
    catalog?: { ok: boolean; path?: string };
    jobs?: { ok: boolean };
    backtester?: { ok: boolean; age_seconds?: number };
    node?: { ok: boolean; age_seconds?: number; engine_version?: string | null };
  };
}

export interface SessionInfo {
  authenticated: boolean;
  csrf_token?: string;
  expires_at?: number;
}

// ----- settings: mode, paper account, exchange keys

export interface ModeInfo {
  /** null while the one-time migration is pending (see migration_pending) */
  selected: Environment | null;
  /** settings.json does not exist yet: the node keeps running its legacy .env mode until the user chooses */
  migration_pending?: boolean;
  running: Environment | null;
  running_paper: boolean;
  /** the node runs the selected mode and follows the platform settings */
  applied: boolean;
  /** "platform" (this UI decides), "env" (BYBIT_ENVIRONMENT in .env: locked) or null (unknown, e.g. node just restarted) */
  source: string | null;
  locked: boolean;
  locked_reason: string | null;
  node_available: boolean;
  notice: string | null;
  updated_at: string | null;
}

/** Patch D70: where the open real-money gate comes from: the Settings switch, the old `.env` line, or both */
export type GateSource = "switch" | "env" | "both";

/** Patch D70: the "Real-money trading" switch; absent on an API from before it */
export interface MainnetSwitch {
  /** false: no second node is configured, so there is nothing to switch */
  available: boolean;
  on: boolean;
  /** the stored value could not be read (the switch then counts as off) */
  error: string | null;
  node_running: boolean;
  /** the switch and the mainnet node disagree: the node has not picked the change up yet */
  pending: boolean;
  /** order-placing mainnet deployments that make turning it off impossible */
  blocked_off_by: { id: string; strategy_name?: string | null }[];
}

export interface MainnetGate {
  /** the mainnet node's real-money gate is open (null = unknown: the node is not publishing status) */
  set: boolean | null;
  /** Patch D70: which source opened it */
  source?: GateSource | null;
  /** Patch D70 */
  switch?: MainnetSwitch;
  /** the legacy `.env` line; nothing the owner has to edit any more */
  variable: string;
  required_value: string;
  steps: string[];
  phrase_required: string;
}

/** `PUT /api/settings/mainnet-trading` */
export interface MainnetTradingResponse {
  changed: boolean;
  enabled: boolean;
  previous: boolean;
  /** the mainnet node restarts its trading process to pick the change up */
  node_restarts: boolean;
}

export interface PaperPosition {
  instrument_id: string;
  side: string;
  quantity: string;
  avg_px_open: string | null;
  last_px: string | null;
  unrealized: string | null;
}

export interface AccountBalance {
  currency: string;
  total: string;
  free: string;
  locked: string;
}

export interface PaperAccount {
  source: "live" | "stored";
  epoch: string | null;
  epoch_matches: boolean;
  balance: string | null;
  unrealized: string | null;
  equity: string | null;
  currency: string;
  updated_at: number | null;
  stale: boolean;
  positions: PaperPosition[];
  balances: AccountBalance[];
}

export interface PaperSettings {
  starting_balance: number;
  leverage: number;
  currency: string;
  account_id: string;
  epoch: string | null;
  reset_at: string | null;
  running_with: {
    account_id?: string | null;
    epoch?: string | null;
    starting_balance?: number | null;
    configured_balance?: number | null;
    leverage?: number | null;
    carry_note?: string | null;
  } | null;
  account: PaperAccount | null;
  semantics: string[];
  limits: { min_balance: number; max_balance: number; max_leverage: number };
}

export interface KeyTested {
  ok: boolean;
  checked_at: number | null;
  error_code: string | null;
}

/** never contains the key or the secret: only whether a pair exists and its last four characters */
export interface KeyStatus {
  set: boolean;
  last4: string | null;
  saved_at: number | null;
  /** "store" (entered in the UI) wins over "env" (fallback pair in .env, last4 unknown) */
  source: "store" | "env" | null;
  tested?: KeyTested | null;
}

export interface ExchangeAccount {
  account_id: string | null;
  balances: AccountBalance[];
  balance: string | number | null;
  equity: string | number | null;
  updated_at: number | null;
  stale: boolean;
}

export interface SecretsStore {
  ok: boolean;
  error: string | null;
}

export interface SwitchInfo {
  /** the platform password is required for a mode switch (current mode is mainnet, or a real order-placing deployment would be stopped) */
  password_required: boolean;
  reason: string | null;
  active_deployment: {
    id: string;
    strategy_name: string;
    environment: Environment;
    places_orders: boolean;
    dry_run: boolean;
  } | null;
  open_positions: { count: number | null; ids: string[]; source: string };
}

/** Patch D25: the deployment engine as a platform setting (GET /api/settings -> engine). */
export type EngineId = "single" | "multi";

export interface EngineDeploymentRef {
  id: string;
  label?: string | null;
  strategy_name: string;
  environment: Environment;
  places_orders: boolean;
  dry_run: boolean;
  instrument_count: number;
}

export interface EngineInfo {
  /** the engine in force (settings value, else the .env default, else the locked .env value) */
  selected: EngineId;
  /** where `selected` comes from: the settings, the .env default, or the .env value when locked */
  source: "settings" | "env" | "env_locked";
  env_default: EngineId;
  /** DEPLOYMENT_ENGINE_FROM_ENV=true: the switch is read-only */
  locked: boolean;
  /** what the node reports (null while it is silent) */
  running: EngineId | null;
  node_state: string | null;
  /** applied = node runs `selected` and is running; switching = it does not yet (restarting) */
  phase: "applied" | "switching" | "node_unavailable" | "node_error";
  node_available: boolean;
  /** the engine a switch would go to */
  target: EngineId;
  meanings: Record<EngineId, string>;
  blockers: {
    open_positions: { count: number | null; ids: string[] };
    /** working + in-flight orders; null = the node does not report them */
    open_orders: number | null;
    active_deployments: EngineDeploymentRef[];
  };
  /** why a switch to `target` is refused right now (empty = allowed) */
  problems: { code: string; message: string }[];
  can_switch: boolean;
  password_required: boolean;
  /** the word to type (mainnet) */
  confirm_word: string | null;
  note: string | null;
}

export interface EngineSwitchResponse {
  changed: boolean;
  engine: EngineId;
  previous?: EngineId;
  deployments_moved?: string[];
  mainnet_paused?: string[];
  notes?: string[];
  note?: string;
}

export interface SettingsDoc {
  mode: ModeInfo;
  switch: SwitchInfo;
  /** Patch D25; absent on an API from before it */
  engine?: EngineInfo;
  mainnet_gate: MainnetGate;
  paper: PaperSettings;
  keys: Record<KeyEnvironment, KeyStatus>;
  exchange_account: ExchangeAccount | null;
  secrets_store: SecretsStore;
  node: { available: boolean; age_seconds?: number | null; state?: string | null };
}

export interface ModeChangeResponse {
  changed: boolean;
  mode: Environment;
  previous?: Environment | null;
  deployment_stopped?: {
    id: string;
    strategy_name?: string;
    environment?: Environment;
    open_positions?: OpenPositions;
    warning?: string | null;
  } | null;
  warnings?: string[];
  note?: string;
}

export interface PaperResetResponse {
  reset: boolean;
  epoch?: string;
  starting_balance?: number;
  node_restarts?: boolean;
}

export interface KeySaveResponse {
  environment: KeyEnvironment;
  saved: boolean;
  key: KeyStatus;
  node_restarts: boolean;
}

export interface KeyTestSuccess {
  environment: KeyEnvironment;
  checked_at: number;
  ok: true;
  latency_ms?: number;
  account_type?: string;
  equity?: string | null;
  available?: string | null;
  currency?: string | null;
  usdt?: { equity?: string | null; wallet_balance?: string | null; available_to_withdraw?: string | null } | null;
}

export interface KeyTestFailure {
  environment: KeyEnvironment;
  checked_at: number;
  ok: false;
  error: { code: string; message: string; ret_code?: number | null };
}

export type KeyTestResponse = KeyTestSuccess | KeyTestFailure;

// ----- settings: market data (second candles, Patch 1.1a)

export type SeriesState = "recording" | "waiting" | "off";

export interface MarketSeries {
  interval: string;
  bar_type: string;
  enabled: boolean;
  /** the interval the running node builds (differs from `enabled` until the node restarted) */
  running: boolean;
  state: SeriesState;
  bars_written: number;
  buffered: number;
  last_bar: string | null;
}

export interface MarketInstrument {
  instrument_id: string;
  source: "recorded" | "deployment";
  intervals: string[];
  explicit: boolean;
  live: {
    bar_type: string;
    state: "live" | "waiting" | "off";
    last_bar: string | null;
    stream_entries: number | null;
    stored: false;
  };
  series: MarketSeries[];
}

export interface MarketDeployment {
  id: string;
  strategy_name: string;
  environment: Environment;
  instrument_id: string;
  places_orders: boolean;
  dry_run: boolean;
}

/** Patch D73: live candle recording as the Settings screen sees it (an API older than the patch sends none) */
export interface MarketRecording {
  /** what is saved on the Settings screen (null = not saved, the default counts) */
  stored: { enabled: boolean | null; bar_spec: string | null; second_bars: boolean | null };
  /** the defaults the node published (null while the node has not said, or runs older code) */
  env_default: { enabled: boolean | null; bar_spec: string | null; second_bars: boolean | null } | null;
  /** what the node will use when it next starts */
  effective: { enabled: boolean | null; bar_spec: string | null; second_bars: boolean | null };
  sources: Record<string, "settings" | "env">;
  /** what the node runs now (null while it publishes nothing) */
  running: { enabled: boolean; bar_spec: string | null; second_bars: boolean | null } | null;
  pending: boolean;
  waiting: { enabled?: boolean; bar_spec?: string; second_bars?: boolean };
  problems: string[];
  bar_specs: string[];
  applies: "next_start";
  note: string;
}

export interface MarketRecordingSaveResponse {
  saved: boolean;
  changed: boolean;
  node_restarts: boolean;
}

export interface MarketDataDoc {
  pending: boolean;
  /** Patch D73 (an API older than the patch sends none) */
  recording?: MarketRecording;
  intervals: string[];
  live_interval: string;
  retention: { days: number; default: number; min: number; max: number; last_run: number | null; deleted_rows_total: number | null };
  instruments: MarketInstrument[];
  /** the instruments the node records: Settings (Patch 1.2) or BYBIT_INSTRUMENTS of the .env (the default) */
  record: { instruments: string[]; source: "settings" | "env"; env_default: string[]; max: number };
  node: { available: boolean; recording: boolean; second_candles_enabled: boolean; applied: boolean };
  recorder: { alive: boolean; dropped_by_reason: Record<string, number>; last_error: string | null };
  restart: { active_deployment: MarketDeployment | null; password_required: boolean; note: string };
  notes: string[];
}

export interface MarketDataSaveResponse {
  saved: boolean;
  changed: boolean;
  restart_required: boolean;
  node_restarts?: boolean;
  retention_days?: number;
  record_instruments?: string[];
  /** instruments removed from the list that the active deployment still streams */
  kept_for_deployment?: string[];
  note?: string;
}

// ---- instrument registry (Patch 1.2) ------------------------------------------------------------
export type Product = "SPOT" | "LINEAR" | "INVERSE";

export interface RegistryInstrument {
  instrument_id: string;
  symbol: string;
  product: Product;
  status: string;
  delisted: boolean;
  base_coin: string;
  quote_coin: string;
  tick_size: string | null;
  lot_step: string | null;
  min_qty: string | null;
  max_qty: string | null;
  min_notional: number | null;
  max_leverage: number | null;
  /** when the contract was listed (absent for spot and before the first sync that reads it) */
  launch_ms?: number | null;
  last_price: number | null;
  turnover_24h: number;
  synced_at: number;
  favorite: boolean;
}

export interface InstrumentSync {
  running: boolean;
  last_started: number | null;
  last_finished: number | null;
  last_ok: number | null;
  ok: boolean | null;
  products: Record<string, { ok: boolean; error?: string | null; count?: number }>;
  interval_hours: number;
  total: number;
  trading: number;
  delisted: number;
}

export interface InstrumentList {
  instruments: RegistryInstrument[];
  total: number;
  limit: number;
  offset: number;
  quote_coins: string[];
  sync: InstrumentSync;
}

// ----- Patch D62b: two nodes (a demo node and a mainnet node). Declaration merging adds the new optional fields to the
// shapes above, so an API without a second node (and every older fixture) still type-checks as one node.

export type NodeId = "demo" | "mainnet";

export interface Deployment {
  /** Patch D62b: the node the deployment runs on; absent on an API without a second node (= "demo") */
  node?: NodeId;
}

export interface NodeStatus {
  /** Patch D62b: the environment a node is pinned to (the demo node reports "demo" once it was recreated) */
  pinned_environment?: Environment | null;
  /** Patch D44 / D63: what the node can do; `order_limits` = it refuses an order above a deployment's size limits itself */
  capabilities?: string[];
}

/** One node in `GET /api/deployments` `nodes` (the demo entry has no `configured`). */
export interface NodeDeployments {
  engine?: "single" | "multi";
  environment?: Environment;
  /** `nodes.mainnet` only: the API has a second node service configured */
  configured?: boolean;
  current: Deployment | null;
  active: Deployment[];
  node: NodeStatus;
  history: Deployment[];
  migration_note?: string | null;
  /** `nodes.mainnet` only: why its folder could not be opened */
  error?: string | null;
}

export interface DeploymentsResponse {
  nodes?: { demo?: NodeDeployments; mainnet?: NodeDeployments };
  /** both nodes, newest first */
  active_all?: Deployment[];
  history_all?: Deployment[];
  /** strategies a node runs that are in no list (for example after a restored database); only when there is one */
  unlisted?: UnlistedDeployment[];
}

export interface UnlistedDeployment {
  id: string;
  instrument_ids: string[];
  node: NodeId;
}

export interface ModeInfo {
  /** Patch D62b: true when the API has a second node: this node is Demo (paper) only and the mode cannot go to testnet / mainnet */
  demo_only?: boolean;
}

/** Patch D62b: body of `POST /api/deployments/stop` */
export interface StopRequest {
  all?: boolean;
  node?: NodeId;
  reason?: string;
  flatten?: boolean;
}
