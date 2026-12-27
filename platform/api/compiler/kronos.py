"""
Patch 5.3 "Kronos forecast block" (compiler v26).

One block, `kronos_forecast`, puts the open-source Kronos candle model (the optional `forecaster`
service of Patch 5.2a) in a graph:

    Bars --bar--> Kronos forecast --> close / high / low / pct / spread / fresh

What the outputs mean (all measured at the end of the forecast horizon, `horizon` bars ahead of the bar
the forecast was made on):

* `close`   the predicted close of the LAST horizon bar (price scale)
* `high`    the highest predicted high over the horizon (price scale)
* `low`     the lowest predicted low over the horizon (price scale)
* `pct`     `close` against the close of the bar the forecast was made on, in percent
* `spread`  the sample dispersion: the 90th minus the 10th percentile of the sampled closes of the last
            horizon bar (price units). Needs `samples` >= 2, otherwise no value
* `fresh`   True while the forecast is on schedule (made within the last N bars); always a bool, so a
            graph can gate on it. False when there is no forecast or it is late

Timing and look-ahead (the rules of 5.2a: closed bars only, `ts` = bar OPEN):

* A forecast made at the close of bar t is built from bars <= t only (the lookback ending at t) and is
  usable from bar t+1 on, never on bar t itself: live it arrives a few seconds after the close, so the
  backtest gives the graph exactly the same one-bar-later view.
* "Every N bars": a forecast is requested on the bars whose open time (in whole bars since the epoch)
  is a multiple of N, plus once when the history replay ends (live) / on the first bar of a run (backtest).
  The block holds the last forecast between requests. The numbers go to "no value" once a forecast is
  older than 2 x N bars (the forecaster is down, or too slow); `fresh` turns False after N bars.
* `every_n` 0 = the Settings default for the strategy's interval (Settings -> Kronos forecasts).

Patch D44 - any timeframe of a multi-timeframe Bars block. A block forecasts from the last `lookback`
CLOSED candles of the timeframe its `bar` input is wired to (its "own" timeframe), on that timeframe's
clock: `every_n` (or the Settings default OF THAT INTERVAL) counts its own bars. Two usable-time rules,
both "a forecast made at the close of an own bar t only ever sees bars <= t":

* own timeframe NOT slower than the trigger (the single-timeframe case, the base series, a faster
  timeframe, or the trigger itself): unchanged. The block runs when its own bar closes and looks up the
  newest forecast made on an EARLIER own bar (usable from bar t+1); the outputs are held for the trigger
  evaluation like any other block of that timeframe.
* own timeframe SLOWER than the trigger (1-hour block, 1-minute trigger): the window is kept when the
  own bar closes (`_kr_push`), but the outputs are looked up at EVERY trigger evaluation (`_kr_late`):
  the forecast made at the close M of an own bar is usable from the first trigger bar that OPENS at or
  after M (made 10:00:00 -> usable from the 10:01:00 evaluation, which evaluates the bar opened 10:00)
  and is held until a newer one is usable. In own-bar terms the lookup instant is the open of the own
  bar that contains the trigger bar's open: `X = (eval_ts - trigger_ns) // own_ns * own_ns`, and the
  rule is the same `made_open < X` as before. `fresh` (age <= N) and the hold limit (2 x N) count OWN
  bars: `age = (X - made_open) // own_ns`.

Where the forecast comes from is NOT in the module: the trusted platform attaches a source with
`kronos_set(feed, every)`:

* live / paper, the node: `node/kronos_feed.py` queues the request from the strategy's own thread and a
  background thread asks the forecaster; the strategy polls the finished forecasts on its own thread;
* backtest: the API precomputes the forecasts (deterministic seed, cached on disk) and the sandboxed
  worker looks them up in a table (`platform/worker/kronos_table.py`).

Without a source (a custom backtest, an old node) the outputs simply have no value. Everything here is
plain data and text; nothing is emitted for a graph without the block.
"""

from __future__ import annotations

from typing import Any

NODE_TYPE = "kronos_forecast"

# This version forecasts with the base Kronos model only. A graph may still say `"model": "base"`; any other
# value is refused, in the compiler and before a strategy is saved, imported, backtested or deployed.
MODEL_BASE = "base"
MODEL_REFUSED_CODE = "kronos_model_unavailable"
MODEL_REFUSED = "this version forecasts with the base Kronos model only: set the block's model to base or remove it"

MIN_LOOKBACK = 16  # the forecaster refuses fewer candles
MAX_LOOKBACK = 512  # Kronos-small's context
MAX_CONTEXT = 512  # lookback + horizon must fit
MAX_HORIZON = 256
MAX_SAMPLES = 16
MAX_SEED = 2**31 - 1
MAX_EVERY = 1000
DEFAULT_LOOKBACK = 128
DEFAULT_HORIZON = 10
DEFAULT_SAMPLES = 1
DEFAULT_SEED = 42
HOLD_FACTOR = 2  # a forecast is held for this many times its "every N bars"
WARN_GAP_NS = 3_600_000_000_000  # one warning per distinct text and hour

OUTPUT_PORTS = ("close", "high", "low", "pct", "spread", "fresh")


def build_nodes(
    node_spec: Any,
    param_spec: Any,
    port_spec: Any,
    price: dict[str, Any],
    price_diff: dict[str, Any],
) -> tuple[Any, ...]:
    """
    The registry spec of the block (`registry.py` passes its `NodeSpec`, `ParamSpec`, `PortSpec` and the
    two scale descriptors).
    """
    return (
        node_spec(
            NODE_TYPE,
            "indicator",
            "Kronos forecast",
            "Candle forecast of the Kronos model (optional forecaster service). Reads a Bars output "
            "(any timeframe's port: it forecasts from the last `lookback` closed candles of THAT "
            "timeframe, refreshed every N of its own bars) and forecasts the next `horizon` bars of "
            "that timeframe. A block on a timeframe slower than the strategy's trigger (a 1-hour "
            "forecast in a 1-minute strategy) uses real candles of its timeframe from the start "
            "(catalog or Bybit klines) and its forecast is usable from the first trigger bar after "
            "the candle it was made on closed. Outputs: predicted close (end of the horizon), "
            "the highest predicted high and the lowest predicted low over the horizon (price scale), "
            "pct (the predicted close against the close of the forecast bar, in percent), spread (the "
            "p90 - p10 dispersion of the sampled closes, needs samples >= 2) and fresh (a bool: the "
            "forecast is on schedule). A forecast made at the close of bar t uses only bars up to t "
            "and is usable from bar t+1. It is refreshed every N bars and held in between; with no "
            "forecast yet (forecaster off, history too short, a gap in the bars) the numbers have no "
            "value and fresh is False. Fresh is never empty: a rule such as `not fresh` is true "
            "whenever no forecast exists (the forecaster is down, or a start whose history was "
            "capped), not only when a forecast is late. In a backtest the forecasts are precomputed with the same "
            "seed and cached (can take long: see the pre-flight estimate); historical results with "
            "this model prove plumbing, not edge (the model may have seen that period).",
            params=(
                param_spec(
                    "lookback",
                    "int",
                    "Lookback (bars)",
                    DEFAULT_LOOKBACK,
                    MIN_LOOKBACK,
                    MAX_LOOKBACK,
                    description="Closed bars the model sees (16-512). lookback + horizon must be "
                    "at most 512. Longer is slower (a forecast takes seconds on the CPU).",
                ),
                param_spec(
                    "horizon",
                    "int",
                    "Horizon (bars)",
                    DEFAULT_HORIZON,
                    1,
                    MAX_HORIZON,
                    description="How many bars ahead to forecast (1-256). Cost grows linearly.",
                ),
                param_spec(
                    "samples",
                    "int",
                    "Samples",
                    DEFAULT_SAMPLES,
                    1,
                    MAX_SAMPLES,
                    description="Sampled paths (1-16). The forecast is their mean; 2 or more also "
                    "gives the spread. Cost grows with it (4 samples ~ 3x, 16 ~ 12x).",
                ),
                param_spec(
                    "seed",
                    "int",
                    "Seed",
                    DEFAULT_SEED,
                    0,
                    MAX_SEED,
                    description="Random seed of the sampling: the same seed on the same bars gives "
                    "the same forecast (backtests are reproducible).",
                ),
                param_spec(
                    "every_n",
                    "int",
                    "Every N bars (0 = Settings default)",
                    0,
                    0,
                    MAX_EVERY,
                    description="Refresh the forecast every N bars (aligned to the clock, so a "
                    "backtest and a live run refresh on the same bars). 0 uses the Settings "
                    "default for the interval (Settings -> Kronos forecasts: 15 on 1-minute, 5 on "
                    "3/5-minute, 1 on 15-minute and longer).",
                ),
            ),
            inputs=(port_spec("bar", "bar", "Bar"),),
            outputs=(
                port_spec("close", "series", "Predicted close", range=price),
                port_spec("high", "series", "Predicted high", range=price),
                port_spec("low", "series", "Predicted low", range=price),
                port_spec("pct", "series", "Change vs last close (%)"),
                port_spec("spread", "series", "Spread (p90 - p10)", range=price_diff),
                port_spec("fresh", "bool", "Fresh"),
            ),
        ),
    )


def refused_value(value: Any) -> bool:
    """Whether a block's `model` parameter asks for something else than the base model."""
    return value not in (None, "", MODEL_BASE)


def refused_model(graph: Any) -> str | None:
    """The plain refusal when any Kronos block of a graph document names another model, else None."""
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    for node in nodes if isinstance(nodes, list) else []:
        if isinstance(node, dict) and node.get("type") == NODE_TYPE:
            params = node.get("params")
            if isinstance(params, dict) and refused_value(params.get("model")):
                return MODEL_REFUSED
    return None


def semantic_issues(node_type: str, params: dict[str, Any]) -> list[str]:
    """
    Cross-parameter rules of the block (messages only; the caller wraps them in issues).
    """
    if node_type != NODE_TYPE:
        return []
    lookback, horizon = params.get("lookback"), params.get("horizon")
    if isinstance(lookback, int) and isinstance(horizon, int) and lookback + horizon > MAX_CONTEXT:
        return [
            f"kronos_forecast: lookback + horizon must be at most {MAX_CONTEXT} "
            f"(got {lookback} + {horizon}); the model's context is {MAX_CONTEXT} bars"
        ]
    return []


def warmup_bars(params: dict[str, Any]) -> int:
    """
    Closed bars of history until the block can request its first forecast (the lookback window).
    """
    return int(params["lookback"])


def info_row(
    node_id: str, index: int, params: dict[str, Any], series: dict[str, Any] | None = None
) -> dict[str, Any]:
    """
    One entry of `info["kronos"]` (what the API needs for the deploy check, the pre-flight estimate and
    the backtest forecast table). `index` is the block's position in the generated module.

    Patch D44: `series` describes the timeframe the block reads (slot, interval, bar_ns, bar_type, base:
    it is the strategy's own subscribed series, late: it is slower than the trigger, trigger_ns); the
    keys are added to the row, every older key keeps its meaning.
    """
    row = {
        **(series or {}),
        "node_id": node_id,
        "index": index,
        "lookback": int(params["lookback"]),
        "horizon": int(params["horizon"]),
        "samples": int(params["samples"]),
        "seed": int(params["seed"]),
        "every_n": int(params["every_n"]),
    }
    return row


def multi_series(rows: list[dict[str, Any]]) -> bool:
    """
    Patch D44: whether some block reads a series other than the strategy's own subscribed one. Only then
    does the module carry the per-block timeframe table and the second method set; a module whose blocks
    all read the subscribed series is exactly the compiler-v26 text (and runs on the older node).
    """
    return any(not r.get("base", True) for r in rows)


def module_constants(rows: list[dict[str, Any]], lit: Any) -> list[str]:
    """
    The module-level lines: `KRONOS = {index: (lookback, horizon, samples, seed, every_n)}`.
    """
    body = ", ".join(
        f"{lit(r['index'])}: ({lit(r['lookback'])}, {lit(r['horizon'])}, {lit(r['samples'])}, "
        f"{lit(r['seed'])}, {lit(r['every_n'])})"
        for r in rows
    )
    if multi_series(rows):
        tf = ", ".join(
            f"{lit(r['index'])}: ({lit(r['slot'])}, {lit(r['interval'])}, {lit(r['bar_ns'])}, "
            f"{lit(r['trigger_ns'] if r.get('late') else 0)})"
            for r in rows
        )
        lines = [
            f"KRONOS_HOLD = {HOLD_FACTOR}  # a forecast is held for this many times its every-N-bars",
            f"KRONOS_WARN_GAP_NS = {WARN_GAP_NS}  # one warning per distinct text and hour",
            "# Patch 5.3 Kronos blocks: index -> (lookback, horizon, samples, seed, every_n)",
            f"KRONOS = {{{body}}}",
            "# Patch D44: index -> (slot, interval, OWN bar length ns, trigger bar length ns when the "
            "block is slower than the trigger, else 0)",
            f"KRONOS_TF = {{{tf}}}",
        ]
    else:
        lines = [
            f"KRONOS_HOLD = {HOLD_FACTOR}  # a forecast is held for this many times its every-N-bars",
            f"KRONOS_WARN_GAP_NS = {WARN_GAP_NS}  # one warning per distinct text and hour",
            "# Patch 5.3 Kronos blocks: index -> (lookback, horizon, samples, seed, every_n)",
            f"KRONOS = {{{body}}}",
        ]
    return lines


def init_lines(rows: list[dict[str, Any]]) -> list[str]:
    """
    `__init__` lines (indent 2 added by the caller).
    """
    win = ", ".join(f"{r['index']}: []" for r in rows)
    started = ", ".join(f"{r['index']}: False" for r in rows)
    return [
        "self._kr_feed = None  # the trusted platform attaches the forecast source (kronos_set)",
        "self._kr_every: dict = {}  # block index -> the resolved every-N-bars",
        "self._kr_live = False  # the bar being processed is live (not a history replay)",
        "self._kr_bar_ns = int(self._bar_type.spec.get_interval_ns())  # the series the blocks read",
        f"self._kr_win = {{{win}}}  # closed bars: (open_ns, o, h, l, c, v)",
        f"self._kr_started = {{{started}}}",
        "self._kr_err = 0  # failures inside the block (counted, never raised)",
        "self._kr_warned: dict = {}",
    ]


def node_lines(index: int, bar: str, live: str, late: bool = False) -> list[str]:
    """
    The per-bar snippet of one block (indent 2 added by the caller). `late` (Patch D44): the block is on
    a timeframe slower than the trigger, so this snippet runs on the TRIGGER clock and only looks the
    forecast up (the window is kept by `_kr_push` in the block's own timeframe function).
    """
    i = index
    o = [f"o{i}_{p}" for p in OUTPUT_PORTS]
    call = f"self._kr_late({i})" if late else f"self._kr_out({i}, {bar}, {live})"
    return [
        f"{o[0]} = {o[1]} = {o[2]} = {o[3]} = {o[4]} = None",
        f"{o[5]} = False",
        f"_k{i} = {call}",
        f"if _k{i} is not None:",
        f"    {', '.join(o)} = _k{i}",
    ]


# ---- static text ---------------------------------------------------------------------------------

METHODS = r"""
def kronos_set(self, feed, every: dict) -> None:
    # Patch 5.3 (trusted platform code only): attach the forecast source. `feed.submit(...)` hands a
    # plain list of closed bars over, `feed.get(...)` returns the newest forecast made on an EARLIER
    # bar. `every` maps a block index to its resolved every-N-bars (the Settings default for a block
    # that leaves it empty).
    self._kr_feed = feed
    self._kr_every = dict(every or {})

def kronos_plan(self) -> dict:
    # pure: the bar length and, per block index, (lookback, horizon, samples, seed, every_n)
    return {"bar_ns": self._kr_bar_ns, "blocks": dict(KRONOS)}

def _kr_warn(self, text: str) -> None:
    # one warning per distinct text and hour; never an exception
    try:
        now = self.clock.timestamp_ns()
        last = self._kr_warned.get(text)
        if last is None or now - last >= KRONOS_WARN_GAP_NS:
            if len(self._kr_warned) >= 20:
                self._kr_warned.clear()
            self._kr_warned[text] = now
            self.log.warning(text)
    except Exception:
        self._kr_err += 1

def _kr_error(self, exc: Exception) -> None:
    self._kr_err += 1
    if self._kr_err <= 3:
        self._kr_warn(f"Kronos forecast block: {type(exc).__name__}: {str(exc)[:120]}")

def _kr_window_ok(self, win: list, lookback: int, bar_ns: int) -> bool:
    # a full window of CONSECUTIVE closed bars (the forecaster refuses gaps)
    if len(win) < lookback:
        return False
    for k in range(1, len(win)):
        if win[k][0] - win[k - 1][0] != bar_ns:
            return False
    return True

def _kr_out(self, i: int, bar, live: bool) -> tuple | None:
    # Per closed bar and block: remember the bar, maybe ask for a forecast of the window ENDING at this
    # bar (live only), return the newest forecast made on an earlier bar. Never raises, never blocks:
    # the request only goes into the feed's queue.
    lookback, horizon, samples, seed, every = KRONOS[i]
    bar_ns = self._kr_bar_ns
    open_ns = int(bar.ts_event) - bar_ns
    win = self._kr_win[i]
    win.append(
        (open_ns, float(bar.open), float(bar.high), float(bar.low), float(bar.close), float(bar.volume))
    )
    del win[:-lookback]
    feed = self._kr_feed
    if feed is None:
        return None
    try:
        n = max(1, int(every or self._kr_every.get(i, 1)))
        if live and (not self._kr_started[i] or (open_ns // bar_ns) % n == 0):
            if self._kr_window_ok(win, lookback, bar_ns):
                self._kr_started[i] = True
                feed.submit(i, open_ns, lookback, horizon, samples, seed, bar_ns, list(win))
        got = feed.get(i, open_ns)
        problem = feed.problem()
        if problem:
            self._kr_warn(problem)
        if got is None:
            return None
        made_ns, base, close, high, low, spread = got
        age = (open_ns - int(made_ns)) // bar_ns
        if age < 1 or age > KRONOS_HOLD * n:
            return None  # made on this or a later bar (never), or too old to trust
        if not (base > 0.0 and close - close == 0.0 and high - high == 0.0 and low - low == 0.0):
            return None
        if spread is not None and spread - spread != 0.0:
            spread = None
        return (close, high, low, (close / base - 1.0) * 100.0, spread, age <= n)
    except Exception as exc:
        self._kr_error(exc)
        return None

def _kr_warm_done(self) -> None:
    # End of the history replay (live): ONE forecast per block from the newest closed bar, never one
    # per replayed bar. The first live bar then already finds it (usable from the next bar on).
    feed = self._kr_feed
    if feed is None:
        return
    bar_ns = self._kr_bar_ns
    for i, (lookback, horizon, samples, seed, _every) in KRONOS.items():
        win = self._kr_win[i]
        if not win:
            continue
        try:
            if self._kr_window_ok(win, lookback, bar_ns):
                self._kr_started[i] = True
                feed.submit(i, win[-1][0], lookback, horizon, samples, seed, bar_ns, list(win))
        except Exception as exc:
            self._kr_error(exc)
"""


# The method set of a module with a block on another timeframe (Patch D44). Same behaviour as `METHODS`
# for a block on the subscribed series; every block has its own bar length (`KRONOS_TF`).
METHODS_TF = r"""
def kronos_set(self, feed, every: dict) -> None:
    # Patch 5.3 (trusted platform code only): attach the forecast source. `feed.submit(...)` hands a
    # plain list of closed bars over, `feed.get(...)` returns the newest forecast made on an EARLIER
    # bar. `every` maps a block index to its resolved every-N-bars (the Settings default of the block's
    # own interval for a block that leaves it empty).
    self._kr_feed = feed
    self._kr_every = dict(every or {})

def kronos_plan(self) -> dict:
    # pure: the subscribed bar length, per block index (lookback, horizon, samples, seed, every_n) and
    # (Patch D44) per block the series it reads: (slot, interval, own bar length ns, trigger ns or 0)
    return {"bar_ns": self._kr_bar_ns, "blocks": dict(KRONOS), "series": dict(KRONOS_TF)}

def _kr_warn(self, text: str) -> None:
    # one warning per distinct text and hour; never an exception
    try:
        now = self.clock.timestamp_ns()
        last = self._kr_warned.get(text)
        if last is None or now - last >= KRONOS_WARN_GAP_NS:
            if len(self._kr_warned) >= 20:
                self._kr_warned.clear()
            self._kr_warned[text] = now
            self.log.warning(text)
    except Exception:
        self._kr_err += 1

def _kr_error(self, exc: Exception) -> None:
    self._kr_err += 1
    if self._kr_err <= 3:
        self._kr_warn(f"Kronos forecast block: {type(exc).__name__}: {str(exc)[:120]}")

def _kr_window_ok(self, win: list, lookback: int, bar_ns: int) -> bool:
    # a full window of CONSECUTIVE closed bars (the forecaster refuses gaps)
    if len(win) < lookback:
        return False
    for k in range(1, len(win)):
        if win[k][0] - win[k - 1][0] != bar_ns:
            return False
    return True

def _kr_push(self, i: int, bar, live: bool) -> None:
    # Per closed bar of the block's OWN timeframe: remember the bar and maybe ask for a forecast of the
    # window ENDING at this bar (live only; on the block's own clock: every N own bars). Never raises,
    # never blocks: the request only goes into the feed's queue.
    lookback, horizon, samples, seed, every = KRONOS[i]
    bar_ns = KRONOS_TF[i][2]
    open_ns = int(bar.ts_event) - bar_ns
    win = self._kr_win[i]
    win.append(
        (open_ns, float(bar.open), float(bar.high), float(bar.low), float(bar.close), float(bar.volume))
    )
    del win[:-lookback]
    feed = self._kr_feed
    if feed is None:
        return
    try:
        n = max(1, int(every or self._kr_every.get(i, 1)))
        if live and (not self._kr_started[i] or (open_ns // bar_ns) % n == 0):
            if self._kr_window_ok(win, lookback, bar_ns):
                self._kr_started[i] = True
                feed.submit(i, open_ns, lookback, horizon, samples, seed, bar_ns, list(win))
    except Exception as exc:
        self._kr_error(exc)

def _kr_read(self, i: int, ref_ns: int) -> tuple | None:
    # The newest forecast made on an own bar that opened BEFORE `ref_ns` (an own-bar open instant),
    # as the outputs; None when there is none, it is too old (2 x N own bars) or it is unusable.
    lookback, horizon, samples, seed, every = KRONOS[i]
    bar_ns = KRONOS_TF[i][2]
    feed = self._kr_feed
    if feed is None:
        return None
    try:
        n = max(1, int(every or self._kr_every.get(i, 1)))
        got = feed.get(i, ref_ns)
        problem = feed.problem()
        if problem:
            self._kr_warn(problem)
        if got is None:
            return None
        made_ns, base, close, high, low, spread = got
        age = (ref_ns - int(made_ns)) // bar_ns
        if age < 1 or age > KRONOS_HOLD * n:
            return None  # made on this or a later bar (never), or too old to trust
        if not (base > 0.0 and close - close == 0.0 and high - high == 0.0 and low - low == 0.0):
            return None
        if spread is not None and spread - spread != 0.0:
            spread = None
        return (close, high, low, (close / base - 1.0) * 100.0, spread, age <= n)
    except Exception as exc:
        self._kr_error(exc)
        return None

def _kr_out(self, i: int, bar, live: bool) -> tuple | None:
    # A block that runs on its own clock (not slower than the trigger): keep the bar, then look up what
    # an EARLIER own bar made (usable from the next own bar on).
    self._kr_push(i, bar, live)
    return self._kr_read(i, int(bar.ts_event) - KRONOS_TF[i][2])

def _kr_late(self, i: int) -> tuple | None:
    # A block slower than the trigger, on the trigger clock: the forecast made at the close M of an own
    # bar is usable from the first trigger evaluation whose bar OPENED at or after M. The own bar that
    # contains that trigger bar's open starts at X; `made_open < X` is exactly "its close <= the trigger
    # bar's open".
    own_ns = KRONOS_TF[i][2]
    opened = int(self._eval_ts) - KRONOS_TF[i][3]
    return self._kr_read(i, opened // own_ns * own_ns)

def _kr_warm_done(self) -> None:
    # End of the history replay (live): ONE forecast per block from its newest closed own bar, never
    # one per replayed bar. The first live evaluation then already finds it.
    feed = self._kr_feed
    if feed is None:
        return
    for i, (lookback, horizon, samples, seed, _every) in KRONOS.items():
        win = self._kr_win[i]
        if not win:
            continue
        try:
            bar_ns = KRONOS_TF[i][2]
            if self._kr_window_ok(win, lookback, bar_ns):
                self._kr_started[i] = True
                feed.submit(i, win[-1][0], lookback, horizon, samples, seed, bar_ns, list(win))
        except Exception as exc:
            self._kr_error(exc)
"""
