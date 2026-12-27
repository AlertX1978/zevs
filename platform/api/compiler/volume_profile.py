"""
Patch 2.5: the Volume Profile POC block (`volume_profile_poc`).

Self-contained: the node definition, the validation rules, the code-generation snippets and
`HELPERS_SOURCE`, the runtime that the generated strategy embeds (no new imports: plain builtins
only). Nothing here is reachable from a graph that has no such block, so every other graph compiles
exactly as before apart from the version number.

What it computes
----------------
A volume profile is volume per price bin. The block outputs the Point Of Control (POC, the bin with
the most volume), the Value Area High / Low (VAH / VAL, the price range around the POC that holds
`value_area_pct` of the volume) and the signed distance of the bar close to the POC in percent.

Modes
-----
* rolling   the last `rolling_bars` candles. Each candle's volume is spread evenly over the price
            levels (ticks) between its low and its high. Backtest and live.
* session   the candles of the current UTC session (`day`, or `week` starting Monday 00:00 UTC),
            spread the same way; the profile resets at each session start and the previous
            complete session's POC / VAH / VAL stay available. Backtest and live.
* precise   exact volume at each trade price, from every trade tick (the strategy subscribes to the
            trade stream). Session-based like `session`. LIVE ONLY: trades are not stored, so a
            backtest of a strategy that uses it is refused (`PRECISE_BACKTEST_MESSAGE`).

Exact definitions (the tests check them against a hand calculation and an independent oracle)
----------------------------------------------------------------------------------------------
Units. `tick` is the instrument's `price_increment`. A price becomes the integer tick number
`k = round(price / tick)` (rounding to the nearest tick removes float noise: exchange prices are
tick multiples). A bin holds `B = bin_ticks` consecutive tick numbers; the bin of tick `k` is
`k // B` (floor division, i.e. floor(price / bin) x bin aligned to a multiple of the bin size,
the bin starting at tick number `bin x B`). Volumes are integers: `round(volume x 1e8)` units of
1e-8 base units (0 for a zero, negative or non-finite volume), so every sum is exact and the result
never depends on the order of additions or on float noise.

Spreading a candle. A candle covers the `n = k_high - k_low + 1` tick levels from its low to its
high, each with the same weight (n = 1, a zero-range candle, puts all its volume in one bin). Bin
`b` holds `c_b` of those levels; with `C_b` the number of levels up to and including bin `b` the
bin receives `V*C_b // n - V*C_(b-1) // n` units (V = the candle's volume in units), so the shares
add up to exactly V. A zero-volume candle adds nothing (it still counts as a candle of the window).

Profile windows. rolling: the last `rolling_bars` candles (an older candle's exact contribution is
removed when it leaves); no value until that many candles have been seen. session / precise: all
candles (or trades) of the current session; sessions are cut by the candle OPEN time (close time
minus the interval; bars carry their close time) or the trade time, in UTC. A value needs a
positive total volume. The first session a strategy sees is "partial" unless its first candle opens
exactly at the session start; a partial session is never reported as "previous". The previous
session is the last COMPLETE session (the one immediately before, or, after a gap in the data, the
latest one that had candles); its values are frozen when the next session starts, using the last
close of that session as the reference price. A previous session without volume gives no value.

POC. The bin with the largest volume. Ties: the bin whose centre is nearest to the reference price
(the close of the bar being evaluated); if still tied, the lower bin. The reported POC price is the
bin centre `(2*bin*B + B - 1) / 2 x tick` (for B = 1 simply the tick price), rounded to the
instrument's price precision + 1 digits.

Value area. Start with the POC bin and its volume. While the accumulated volume is below
`value_area_pct` of the total (compared as integers, the percentage rounded to 0.01 %): look at
the next populated bin above and the next populated bin below the area and add the one with the
larger volume. Ties: the one whose centre is nearer the reference price, then the lower one. If
only one side has populated bins left, that side is added. Empty bins are skipped (they hold no
volume), so VAH is the highest tick of the topmost bin of the area, `((bin_top + 1) x B - 1) x tick`,
and VAL the lowest tick of its bottom bin, `bin_bottom x B x tick`.

Distance. `(close - POC) / POC x 100` (signed percent, no value when POC <= 0).

Memory bounds (no silent truncation)
------------------------------------
`MAX_BINS` price bins per profile (a precise or session profile stops growing at the cap; a rolling one keeps
the candles of its window and only reports no value above it), `MAX_ROLLING_BARS` candles per window, `MAX_BIN_TICKS` ticks per
bin and `MAX_NODES` blocks per strategy are enforced by compile errors (the parameter ranges). The
bin count depends on prices, so it is checked while running: a profile that would hold more than
`MAX_BINS` bins, or a single candle spanning more than that, is NEVER truncated; the block outputs
"no value" while it is over the limit (one ERROR in the log when it starts, one INFO when it fits
again) and the pre-flight warns about bin sizes that are probably too fine.

Any timeframe (Patch D44)
-------------------------
On a Bars block with several timeframes a Rolling or Session profile may read ANY timeframe's port
(it used to be the trigger's only). It then runs on that timeframe's clock: it is fed the closed
candles of its OWN timeframe (the generated runtime's aggregated candles, which carry the exchange's
open / high / low / close / volume), `rolling_bars` counts those candles, a session is cut by their
own open time, `interval_ns` is their length, and its outputs are held for the trigger evaluation like
every other block of a slower timeframe (the value of its last closed candle: no look-ahead). Its
history at the start is the real candles of its timeframe (the native warm-up of Patch 2.4d-2: catalog
first, Bybit's public klines for the rest, a catalog series in a backtest), NOT the klines pre-warm
below, which keeps serving the profiles on the trigger timeframe. Precise (trade-fed) stays on the
trigger timeframe's port (`mtf_volume_profile`).

Pre-warm from klines (Patch 2.8)
--------------------------------
A live start (the trusted node) can feed the rolling and session profiles from whole klines of
mixed sizes (4h ... 1m) instead of replaying
thousands of strategy-interval candles. `prewarm_start(cut)` is the first instant the klines must
cover, `add_kline` feeds one. A kline of the strategy's own interval is exactly `add_bar`; a coarser
kline spreads its volume over its own high-low range (the same per-candle method, so older volume
is placed less precisely) and, in a rolling window, occupies as many places as it has candles (its
volume sits on the middle place, so it leaves the window when the window start passes its middle).
Candles at or before the cut-over instant are not fed again (`_vol_cut`, set by the strategy).
The precise mode is not pre-warmed: its trades are not stored.
"""

from __future__ import annotations

from typing import Any

MODES = ("rolling", "session", "precise")
SESSIONS = ("day", "week")
MODE_CODE = {"rolling": 0, "session": 1, "precise": 2}

MAX_BINS = 5000
MAX_ROLLING_BARS = 2000
MAX_BIN_TICKS = 100_000
MAX_NODES = 4
# a session profile that needs more than this many bars of history at the start is flagged
LONG_WARMUP_BARS = 3000

DAY_NS = 86_400 * 1_000_000_000
# session length and offset (ns): `session id = (time + offset) // length`. The Unix epoch was a
# Thursday, so shifting by three days makes a week start on Monday 00:00 UTC.
SESSION_NS: dict[str, tuple[int, int]] = {"day": (DAY_NS, 0), "week": (7 * DAY_NS, 3 * DAY_NS)}
SESSION_SECONDS = {"day": 86_400, "week": 7 * 86_400}

NODE_TYPE = "volume_profile_poc"
PRECISE_BACKTEST_MESSAGE = "Precise POC needs live trades; use Rolling or Session for backtests"
PREV_PORTS = ("prev_poc", "prev_vah", "prev_val")
OUT_PORTS = ("poc", "vah", "val", "dist", *PREV_PORTS)


# ---- registry ---------------------------------------------------------------------------------
def node_spec() -> Any:
    """
    The node definition (built lazily: this module must not import the registry at load time,
    the registry imports it).
    """
    from .registry import RANGE_PRICE, NodeSpec, ParamSpec, PortSpec

    return NodeSpec(
        NODE_TYPE,
        "indicator",
        "Volume Profile POC",
        "Volume per price bin: the Point Of Control (POC, the price bin with the most volume), "
        "the Value Area High / Low (the range holding the chosen share of the volume) and the "
        "distance of the close to the POC in %. Rolling (last N candles) and Session (daily or "
        "weekly UTC, with the previous session's POC / VAH / VAL) spread each candle's volume evenly "
        "over its high-low range, so they are an approximation of the true volume at price and "
        "work in backtests and live. Precise uses every trade tick for the exact volume at each "
        "price and works LIVE ONLY (a backtest of a strategy using it is refused). Bin size = "
        "bin ticks x the instrument's tick size. Outputs are on the price scale (distance in %). "
        "With several timeframes on the Bars block, Rolling and Session may read ANY timeframe's "
        "port: the profile is built from the candles of THAT timeframe (N counts its own candles, "
        "a session is cut by its own candle length) and is full at the start from real candles of "
        "it; Precise stays on the trigger timeframe's port.",
        params=(
            ParamSpec(
                "mode",
                "enum",
                "Mode",
                "rolling",
                choices=MODES,
                description="rolling: last N candles; session: daily or weekly (UTC), resets each session "
                "and also gives the previous session; precise: exact volume from trade ticks, "
                "live only (not for backtests).",
            ),
            ParamSpec(
                "rolling_bars",
                "int",
                "Candles (window)",
                100,
                2,
                MAX_ROLLING_BARS,
                ref="static",
                description="The profile of the last N candles; no value until N candles have "
                "been seen.",
                show_if=(("mode", ("rolling",)),),
            ),
            ParamSpec(
                "session",
                "enum",
                "Session",
                "day",
                choices=SESSIONS,
                description="Daily (UTC 00:00-24:00) or weekly (UTC, from Monday 00:00). The profile starts "
                "empty at each session start. A session already running when the strategy "
                "starts is partial; it is not used as the previous session.",
                show_if=(("mode", ("session", "precise")),),
            ),
            ParamSpec(
                "bin_ticks",
                "int",
                "Bin size (ticks)",
                10,
                1,
                MAX_BIN_TICKS,
                ref="static",
                description="Price bin = this many ticks of the instrument (a tick is its price "
                f"step). At most {MAX_BINS} bins are kept; a bin size that is too fine for the "
                "price range gives no value (and an error in the log) instead of truncating.",
            ),
            ParamSpec(
                "value_area_pct",
                "float",
                "Value area (%)",
                70.0,
                1.0,
                100.0,
                ref="static",
                description="Share of the volume inside VAH-VAL (rounded to 0.01 %).",
            ),
        ),
        inputs=(PortSpec("bar", "bar", "Bar"),),
        outputs=(
            PortSpec("poc", "series", "POC", range=RANGE_PRICE),
            PortSpec("vah", "series", "Value area high", range=RANGE_PRICE),
            PortSpec("val", "series", "Value area low", range=RANGE_PRICE),
            PortSpec("dist", "series", "Distance to POC (%)"),
            PortSpec("prev_poc", "series", "Previous POC", range=RANGE_PRICE),
            PortSpec("prev_vah", "series", "Previous VAH", range=RANGE_PRICE),
            PortSpec("prev_val", "series", "Previous VAL", range=RANGE_PRICE),
        ),
    )


# ---- validation (the graph module wraps the tuples into Issue objects) ---------------------------
def structure_issues(
    nodes: dict[str, tuple[str, dict[str, Any]]], sources: list[tuple[str, str]]
) -> list[tuple[str, str, str, str | None, str | None]]:
    """
    Graph-level rules. `nodes`: id -> (type, clean params); `sources`: the (node, port) of every
    valid edge's output. Returns `(severity, code, message, node_id, port)` tuples.
    """
    out: list[tuple[str, str, str, str | None, str | None]] = []
    ids = sorted(nid for nid, (t, _p) in nodes.items() if t == NODE_TYPE)
    for nid in ids[MAX_NODES:]:
        out.append(
            (
                "error",
                "too_many_volume_profiles",
                f"at most {MAX_NODES} Volume Profile POC blocks",
                nid,
                None,
            )
        )
    for nid, port in sources:
        t, p = nodes[nid]
        if t == NODE_TYPE and port in PREV_PORTS and p.get("mode") == "rolling":
            out.append(
                (
                    "error",
                    "unavailable_output",
                    f"{NODE_TYPE}: '{port}' only exists in Session and Precise mode "
                    "(a rolling profile has no sessions)",
                    nid,
                    port,
                )
            )
    return out


def session_bars(session: str, interval_seconds: int) -> int:
    """
    Candles in one session of the given interval (rounded up).
    """
    return max(1, -(-SESSION_SECONDS[session] // interval_seconds))


def warmup(
    params: dict[str, Any],
    rolling_bars: int,
    interval_seconds: int,
    second: bool,
    uses_prev: bool = False,
) -> int:
    """
    Candles until the outputs are reliable: rolling = the window; session = one session of candles
    (a strategy started mid-session loads the session's start from the history), or TWO when a
    `prev_*` output is used (the history must hold one whole earlier session, otherwise the
    previous session stays empty until the next rollover); second candles have no history (the
    profile builds live); precise = from its first trade.
    """
    mode = params["mode"]
    if mode == "rolling":
        return max(1, int(rolling_bars))
    if mode == "session" and not second:
        return session_bars(params["session"], interval_seconds) * (2 if uses_prev else 1)
    return 1


def warnings(
    nodes: dict[str, tuple[str, dict[str, Any]]],
    interval_seconds: int | dict[str, int],
    second: bool,
    prev_users: frozenset[str] = frozenset(),
) -> list[tuple[str, str, str, str | None, str | None]]:
    """
    Non-blocking findings for the USED blocks (same tuple shape as `structure_issues`).
    `interval_seconds`: the candle length of the profiles, or (Patch D44: a profile may read any
    timeframe) a map from block id to its own candle length.
    """
    out: list[tuple[str, str, str, str | None, str | None]] = []
    for nid in sorted(nodes):
        t, p = nodes[nid]
        if t != NODE_TYPE:
            continue
        seconds = interval_seconds[nid] if isinstance(interval_seconds, dict) else interval_seconds
        if p["mode"] == "precise":
            out.append(("warning", "precise_live_only", PRECISE_BACKTEST_MESSAGE, nid, "mode"))
        elif p["mode"] == "session":
            if second:
                out.append(
                    (
                        "warning",
                        "session_no_history",
                        "second candles have no history: when the strategy starts the session "
                        "profile is pre-warmed from klines (Data catalog and Bybit, 1 minute at "
                        "the finest); if neither is reachable it starts empty and the previous "
                        "session needs a full session of live running",
                        nid,
                        "mode",
                    )
                )
            elif (
                session_bars(p["session"], seconds) * (2 if nid in prev_users else 1)
                > LONG_WARMUP_BARS
            ):
                n = session_bars(p["session"], seconds) * (2 if nid in prev_users else 1)
                out.append(
                    (
                        "warning",
                        "long_warmup",
                        f"the {p['session']} profile needs {n} candles of history at this interval: "
                        "it is pre-warmed from klines (fast); only if neither the Data catalog nor "
                        "Bybit klines are reachable at the start does the strategy fall back to "
                        "loading that much history (and starts slower)",
                        nid,
                        "session",
                    )
                )
    return out


def info_flags(nodes: dict[str, tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """
    Compile `info` flags of the used blocks: `precise_poc` = a block reads live trades (the backtest
    API refuses such a strategy).
    """
    if any(t == NODE_TYPE and p["mode"] == "precise" for t, p in nodes.values()):
        return {"precise_poc": True}
    return {}


# ---- code generation ---------------------------------------------------------------------------
def emit_init(
    idx: int,
    params: dict[str, Any],
    bin_ticks: str,
    window: str,
    va_pct: str,
    interval_s: int,
    uses_prev: bool = False,
) -> list[str]:
    """
    `__init__` lines (relative indentation 0). `bin_ticks` / `window` / `va_pct` are Python source:
    a literal or the variable attribute of a `$name`.
    """
    length, offset = SESSION_NS[params["session"]]
    lines = [
        f"self._vp{idx} = _VolumeProfile({MODE_CODE[params['mode']]}, {bin_ticks}, {window}, "
        f"{length}, {offset}, {va_pct}, {interval_s * 1_000_000_000})",
        f"self._vp{idx}_over = False",
    ]
    if uses_prev and params["mode"] == "session":  # Patch 2.8: the pre-warm covers two sessions
        lines.append(f"self._vp{idx}.want_prev = True")
    return lines


def prewarmed(params: dict[str, Any]) -> bool:
    """
    True for the profiles the kline pre-warm feeds (rolling and session; precise reads trades).
    """
    return params["mode"] != "precise"


def emit_start(idx: int, interval_ns: int | None = None) -> list[str]:
    """
    `on_start` lines: hand the instrument's tick and the interval of the bar type this strategy
    really runs on (a backtest may use another interval than the compiled one) to the profile.
    `interval_ns` (a multi-timeframe strategy, Patch 2.4d-1) is the TRIGGER timeframe the profile
    is fed with; the subscribed bar type is the shorter base series there.
    """
    interval = (
        "int(self._bar_type.spec.get_interval_ns())" if interval_ns is None else str(interval_ns)
    )
    return [
        f"self._vp{idx}.set_instrument(float(_vp_inst.price_increment), "
        f"int(_vp_inst.price_precision), {interval})"
    ]


def emit_process(
    idx: int, params: dict[str, Any], bar: str, prewarmed_block: bool = True
) -> list[str]:
    """
    `_process` lines for one block (relative indentation 0; the output locals are `o<idx>_<port>`).
    `prewarmed_block` False (Patch D44: a profile on a timeframe other than the trigger) leaves out the
    pre-warm cut-over gate: the candles of such a profile are real candles of its own timeframe, fed
    once (native warm-up, then the aggregator), and a cut-over of other blocks does not concern them.
    """
    o = {port: f"o{idx}_{port}" for port in OUT_PORTS}
    vp, c = f"self._vp{idx}", f"vp{idx}_c"
    lines = [
        f"{c} = float({bar}.close)",
        " = ".join(o.values()) + " = None",
    ]
    body: list[str] = []
    if params["mode"] != "precise":  # precise profiles are fed by `on_trade`
        body.append(
            f"{vp}.add_bar(int({bar}.ts_event), float({bar}.high), float({bar}.low), {c}, "
            f"float({bar}.volume))"
        )
    body += [
        f"vp{idx}_r = {vp}.result({c})",
        f"if vp{idx}_r is not None:",
        f"    {o['poc']}, {o['vah']}, {o['val']} = vp{idx}_r",
        f"    if {o['poc']} > 0.0:",
        f"        {o['dist']} = ({c} - {o['poc']}) / {o['poc']} * 100.0",
    ]
    if params["mode"] != "rolling":
        body += [
            f"vp{idx}_p = {vp}.prev",
            f"if vp{idx}_p is not None:",
            f"    {o['prev_poc']}, {o['prev_vah']}, {o['prev_val']} = vp{idx}_p",
        ]
    body += [
        f"if {vp}.overflow != self._vp{idx}_over:",
        f"    self._vp{idx}_over = {vp}.overflow",
        f"    if self._vp{idx}_over:",
        "        self.log.error(",
        f'            "Volume profile has more than {MAX_BINS} price bins: no value until it fits"',
        '            " (raise the bin size)"',
        "        )",
        "    else:",
        '        self.log.info("Volume profile fits the bin limit again")',
    ]
    if params["mode"] != "precise" and prewarmed_block:
        # Patch 2.8: candles up to the pre-warm cut-over are already in the profile; for those the
        # outputs have NO value (a frozen end-of-pre-warm value must never reach other blocks).
        # Without a pre-warm `_vol_cut` is 0 and the gate is always open.
        lines.append(f"if {bar}.ts_event > self._vol_cut:")
        lines += [f"    {line}" for line in body]
    else:
        lines += body
    return lines


def emit_trade(idx: int) -> list[str]:
    """
    `on_trade` lines feeding one precise profile.
    """
    return [f"self._vp{idx}.add_trade(stamp, price, size)"]


# ---- the runtime embedded in the generated module -------------------------------------------------
HELPERS_SOURCE = f"""\
VP_MAX_BINS = {MAX_BINS}


def _vp_volume(v):
    # volume as a whole number of 1e-8 base units; 0 for a missing, zero, negative or non-finite one
    if v - v != 0.0 or v <= 0.0:
        return 0
    return round(v * 100000000.0)


def _vp_spread(k_lo, k_hi, vq, b):
    # split vq over the tick levels k_lo..k_hi (equal weight per level) into bins of b ticks; a bin
    # gets the difference of the running floor(vq * levels_so_far / n), so the shares add up to vq
    n = k_hi - k_lo + 1
    out = []
    before = 0
    for bi in range(k_lo // b, k_hi // b + 1):
        through = min(k_hi, bi * b + b - 1) - k_lo + 1
        upto = vq * through // n
        out.append((bi, upto - before))
        before = upto
    return out


def _vp_value(profile, total, va_h, c2, b, tick, digits):
    # (poc, vah, val) of a profile; c2 = twice the reference price in ticks (for the tie-breaks)
    keys = sorted(profile)
    poc = 0
    top = -1
    gap = 0
    for i in range(len(keys)):
        v = profile[keys[i]]
        d = abs(2 * keys[i] * b + b - 1 - c2)
        if v > top or (v == top and d < gap):
            poc = i
            top = v
            gap = d
    lo = poc
    hi = poc
    acc = top
    while acc * 10000 < total * va_h:
        if lo == 0 and hi == len(keys) - 1:
            break
        if lo > 0 and hi + 1 < len(keys):
            up = profile[keys[hi + 1]]
            dn = profile[keys[lo - 1]]
            d_up = abs(2 * keys[hi + 1] * b + b - 1 - c2)
            d_dn = abs(2 * keys[lo - 1] * b + b - 1 - c2)
            go_up = up > dn or (up == dn and d_up < d_dn)
        else:
            go_up = lo == 0
        if go_up:
            hi += 1
            acc += profile[keys[hi]]
        else:
            lo -= 1
            acc += profile[keys[lo]]
    centre = round((2 * keys[poc] * b + b - 1) * tick / 2.0, digits + 1)
    high = round(((keys[hi] + 1) * b - 1) * tick, digits)
    low = round(keys[lo] * b * tick, digits)
    return centre, high, low


class _VolumeProfile:
    # mode: 0 rolling candles, 1 session candles, 2 session trades (live)
    def __init__(self, mode, bin_ticks, window, session_ns, offset_ns, va_pct, interval_ns):
        self.mode = mode
        self.b = max(1, int(bin_ticks))
        self.window = max(2, int(window))
        self.session_ns = session_ns
        self.offset_ns = offset_ns
        self.va_h = min(10000, max(1, round(va_pct * 100.0)))
        self.interval_ns = interval_ns
        self.tick = 0.0
        self.digits = 2
        self.profile = {{}}
        self.total = 0
        self.ring = []
        self.pos = 0
        self.bad = 0
        self.sid = None
        self.complete = False
        self.count = 0
        self.prev = None
        self.c2 = 0
        self.overflow = False
        self.want_prev = False

    def set_instrument(self, tick, digits, interval_ns=0):
        self.tick = tick
        self.digits = digits
        if interval_ns > 0:
            self.interval_ns = interval_ns

    def _put(self, k_lo, k_hi, vq, sign):
        # add (sign 1) or remove (sign -1) one candle; False when it alone spans more than the cap
        if k_hi // self.b - k_lo // self.b >= VP_MAX_BINS:
            return False
        if vq > 0:
            p = self.profile
            for bi, share in _vp_spread(k_lo, k_hi, vq, self.b):
                if share:
                    v = p.get(bi, 0) + sign * share
                    if v:
                        p[bi] = v
                    else:
                        del p[bi]
            self.total += sign * vq
        return True

    def _snap(self, c2):
        if self.total <= 0 or self.bad > 0 or len(self.profile) > VP_MAX_BINS:
            return None
        return _vp_value(self.profile, self.total, self.va_h, c2, self.b, self.tick, self.digits)

    def _roll(self, stamp, partial):
        # move to the session of `stamp` (the candle's open time / the trade time)
        sid = (stamp + self.offset_ns) // self.session_ns
        if sid == self.sid:
            return
        if self.sid is not None:
            if self.complete:
                self.prev = self._snap(self.c2)
            self.complete = True
        else:
            self.complete = not partial and stamp == sid * self.session_ns - self.offset_ns
        self.sid = sid
        self.profile = {{}}
        self.total = 0
        self.bad = 0
        self.count = 0

    def add_bar(self, ts_close, high, low, close, volume):
        if self.tick <= 0.0:
            return
        k_hi = round(high / self.tick)
        k_lo = round(low / self.tick)
        if k_hi < k_lo:
            k_hi, k_lo = k_lo, k_hi
        vq = _vp_volume(volume)
        if self.mode == 0:
            ok = self._put(k_lo, k_hi, vq, 1)
            if not ok:
                self.bad += 1
            entry = (k_lo, k_hi, vq, ok)
            if len(self.ring) < self.window:
                self.ring.append(entry)
            else:
                old = self.ring[self.pos]
                if old[3]:
                    self._put(old[0], old[1], old[2], -1)
                else:
                    self.bad -= 1
                self.ring[self.pos] = entry
                self.pos = (self.pos + 1) % self.window
        else:
            self._roll(ts_close - self.interval_ns, False)
            self.count += 1
            # a session profile over the cap cannot recover before the session ends: stop adding
            if self.bad == 0 and len(self.profile) <= VP_MAX_BINS and not self._put(k_lo, k_hi, vq, 1):
                self.bad += 1
        self.c2 = round(2.0 * close / self.tick)
        self.overflow = self.bad > 0 or len(self.profile) > VP_MAX_BINS

    def add_trade(self, ts_ns, price, size):
        if self.tick <= 0.0:
            return
        self._roll(ts_ns, True)
        self.count += 1
        self.c2 = round(2.0 * price / self.tick)
        vq = _vp_volume(size)
        if vq > 0:
            bi = round(price / self.tick) // self.b
            p = self.profile
            if bi in p or len(p) < VP_MAX_BINS:
                p[bi] = p.get(bi, 0) + vq
                self.total += vq
            else:
                self.bad += 1
        self.overflow = self.bad > 0

    def prewarm_start(self, cut):
        # the first instant a kline pre-warm must cover: the rolling window, or the session of the
        # last candle before `cut` (and the one before it when the previous session is used)
        if self.mode == 0:
            return cut - self.window * self.interval_ns
        sid = (cut - self.interval_ns + self.offset_ns) // self.session_ns
        return (sid - (1 if self.want_prev else 0)) * self.session_ns - self.offset_ns

    def add_kline(self, open_ns, high, low, close, volume, slots):
        # one whole kline of `slots` candles (>= 1). slots == 1 is exactly add_bar of that candle
        ts_close = open_ns + self.interval_ns
        if self.mode != 0 or slots <= 1:
            self.add_bar(ts_close, high, low, close, volume)
            return
        # rolling: the kline fills `slots` places of the window; its volume sits on the middle one
        # (empty zero-range candles on the others), so it leaves the window when the window start
        # passes its middle
        mid = slots // 2
        for j in range(slots):
            if j == mid:
                self.add_bar(ts_close, high, low, close, volume)
            else:
                self.add_bar(ts_close, close, close, close, 0.0)

    def result(self, close):
        # (poc, vah, val) of the current profile for this reference price, or None
        if self.tick <= 0.0 or (self.mode == 0 and len(self.ring) < self.window):
            return None
        return self._snap(round(2.0 * close / self.tick))
"""
