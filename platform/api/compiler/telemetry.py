"""
Strategy telemetry (Patch 4.2 + 4.3): the text a compiled strategy carries so the Monitor can show
what it is doing, from compiler v25 on.

Every generated strategy gets the same small runtime (this file's static text) plus two tables built
from the graph (`build_tables`): the blocks whose values are sent (`TELE_BLOCKS`) and the action
blocks (`TELE_ACTIONS`). The runtime is OFF unless the strategy config says `telemetry=True` (the node
sets it from `STRATEGY_TELEMETRY`; a backtest never does), and then it publishes, on the loop thread
inside the strategy and through the strategy's own `publish_signal`:

* `meta`  the tables above (sent once at start and every `TELE_META_EVERY` bar messages),
* `bar`   once per processed BASE bar after the graph was evaluated and never during warm-up
          (`trade=False`): block values, which actions fire, the position and the exit levels,
* `ev`    one per entry / exit / skipped entry / refused entry / denied order / other action.

The message goes out as `publish_signal(name, json)`, name `tlm<slot>`: the node's message bus streams
it to Redis as `data.Signal<Name>` (one stream per strategy, trimmed like every stream). Nothing here
changes a trade: emission is fire-and-forget, every call is inside a try/except that only counts the
failure (`_tele_err`), a message is capped (`MAX_BYTES` for `bar` and `ev`, the larger `META_MAX_BYTES`
for `meta`; a long list is cut and counted) and the strategy is only READ (cache queries, attributes).

The block values reuse the 2.9 data model: a value is `<index>.<port>` where the index is the node's
place in the generated code's numbering (`o<index>_<port>` locals), the same index the backtest export
uses. Nothing here is user text: a block is named by its type's label and numeric parameters (a user label
never reaches the module, as everywhere else in the compiler).
"""

from __future__ import annotations

import re
from typing import Any

from .registry import NODE_SPECS

MAX_BYTES = 8192  # one `bar` or `ev` message, JSON text
# Patch D78: the `meta` message (the block table `b` and the action table `a`) has its own, larger cap. The
# Monitor service refuses a message over 20,000 characters (`MAX_MESSAGE_CHARS` in dashboard/telemetry.py,
# the same number before D77), so 16,384 keeps 3,616 characters (18 %) of room under it. The text is pure
# ASCII (`_tj` escapes everything else), so characters and bytes are the same number.
META_MAX_BYTES = 16384
# The Monitor reads at most this many action rows (`raw[:40]` in dashboard/telemetry.py): rows after it are
# never shown, so a meta message that is over its cap loses them first (at no cost to the Monitor).
META_ACTION_ROWS = 40
MIN_GAP_NS = 100_000_000  # a bar message at most every 100 ms of strategy time
META_EVERY = 120  # the tables are repeated every N bar messages ...
META_GAP_NS = 600_000_000_000  # ... and at least every 10 minutes (a stream is trimmed after 30)
MAX_EVENTS_PER_BAR = 20
MAX_BLOCKS = 80  # tracked outputs per strategy
LABEL_MAX = 60  # Patch D78: a block label is cut here (it was 40); the Monitor keeps 60
NUMERIC_PORTS = ("series", "bool")

_UNSAFE = re.compile(r"[^A-Za-z0-9 _.,:;()+=/-]")


def _label(text: str) -> str:
    return _UNSAFE.sub("", text)[:LABEL_MAX].strip()


def assigned_top_level(lines: list[str], indent: int = 8) -> set[str]:
    """
    The `o<i>_<port>` locals assigned UNCONDITIONALLY (at the function body's indent) in the lines of
    one evaluation function. A local assigned only inside an `if` may be unbound, so it is not sent.
    """
    found: set[str] = set()
    prefix = " " * indent
    for line in lines:
        if not line.startswith(prefix) or line.startswith(prefix + " "):
            continue
        body = line[indent:]
        if not body.startswith("o"):
            continue
        parts = body.split(" = ")
        if len(parts) < 2:
            continue
        for lhs in parts[:-1]:
            for name in lhs.split(","):
                name = name.strip()
                if re.fullmatch(r"o\d+_\w+", name):
                    found.add(name)
    return found


def _kind(category: str, port_type: str, node_type: str, port: str) -> str:
    if category == "source":
        return "src"
    if category == "indicator":
        return "cond" if port_type == "bool" else "ind"
    if port_type == "bool" or (node_type == "calculus" and port == "out"):
        return "cond"
    return "var"


def build_tables(
    analysis: Any,
    order: list[str],
    index: dict[str, int],
    edge_to: dict[tuple[str, str], tuple[str, str]],
    assigned: set[str],
    action_order: list[str],
) -> tuple[list[tuple[str, str]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Return `(vars, blocks, actions)`.

    * `vars`    `(key, local name)` of the values sent each bar, `key` = `<index>.<port>`
    * `blocks`  the meta rows `{k, c, l, n, p, o}`: key, kind (ind / cond / var / src), label, node
                type, pane hint (price / osc) and the input wires `[[port, key], ...]`
    * `actions` the meta rows of the action blocks in the order the per-bar `g` list uses
    """
    nodes = {n.id: n for n in analysis.graph.nodes}
    vars_: list[tuple[str, str]] = []
    blocks: list[dict[str, Any]] = []
    keys: dict[tuple[str, str], str] = {}
    for nid in order:
        node = nodes[nid]
        spec = NODE_SPECS[node.type]
        if spec.category in ("action", "risk") or node.type in ("bars", "market_bars"):
            continue
        for out in spec.outputs:
            ok_type = out.type in NUMERIC_PORTS
            if not ok_type:
                continue
            local = f"o{index[nid]}_{out.name}"
            if local not in assigned or len(vars_) >= MAX_BLOCKS:
                continue
            key = f"{index[nid]}.{out.name}"
            keys[(nid, out.name)] = key
            vars_.append((key, local))
    for nid in order:
        node = nodes[nid]
        spec = NODE_SPECS[node.type]
        if spec.category in ("action", "risk") or node.type in ("bars", "market_bars"):
            continue
        params = analysis.params.get(nid, {})
        shown = []
        for ps in spec.params:
            if ps.type in ("int", "float") and isinstance(params.get(ps.name), (int, float)):
                shown.append(f"{params[ps.name]:g}")
            if len(shown) == 2:
                break
        base = spec.label  # a user label never reaches the module (the compiler's rule)
        if shown:
            base = f"{base} ({','.join(shown)})"
        for out in spec.outputs:
            key = keys.get((nid, out.name))
            if key is None:
                continue
            label = base + (f" {out.label}" if len(spec.outputs) > 1 else "")
            wires = []
            for port in spec.inputs:
                src = edge_to.get((nid, port.name))
                if src is not None and src in keys:
                    wires.append([port.name, keys[src]])
            pane = "price" if (out.range or {}).get("kind") == "price" else "osc"
            blocks.append(
                {
                    "k": key,
                    "c": _kind(spec.category, out.type, node.type, out.name),
                    "l": _label(label),
                    "n": node.type,
                    "p": pane,
                    "o": wires,
                }
            )
    actions: list[dict[str, Any]] = []
    for pos, nid in enumerate(action_order):
        node = nodes[nid]
        spec = NODE_SPECS[node.type]
        wires = []
        for port in spec.inputs:
            src = edge_to.get((nid, port.name))
            if src is not None and src in keys:
                wires.append([port.name, keys[src]])
        actions.append({"x": pos, "n": node.type, "l": _label(spec.label), "o": wires})
    return vars_, blocks, actions


# ---- static text ---------------------------------------------------------------------------------

# module level (after the constants): the JSON writer. The strategy modules may not import `json`.
RUNTIME_MODULE = r"""
def _tj(value) -> str:
    # compact JSON text for the telemetry messages (str, bool, None, int, float, list, dict only)
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(value, ".12g") if value - value == 0.0 else "null"
    if isinstance(value, str):
        out = ['"']
        for ch in value:
            code = ord(ch)
            if ch == '"':
                out.append('\\"')
            elif ch == "\\":
                out.append("\\\\")
            elif code < 32 or 126 < code < 65536:
                out.append("\\u%04x" % code)
            elif code >= 65536:
                high = 55296 + ((code - 65536) >> 10)
                low = 56320 + ((code - 65536) & 1023)
                out.append("\\u%04x\\u%04x" % (high, low))
            else:
                out.append(ch)
        out.append('"')
        return "".join(out)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_tj(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(_tj(str(k)) + ":" + _tj(v) for k, v in value.items()) + "}"
    return _tj(str(value))
"""

INIT_LINES = (
    "self._tele_on = bool(config.telemetry)  # Patch 4.2: strategy telemetry (off in backtests)",
    'self._tele_name = "tlm" + (config.slot or "")',
    "self._tele_err = 0  # emission failures (counted, never raised)",
    "self._tele_cut = 0  # messages that had to be cut to the size cap",
    "self._tele_drop = 0  # messages not sent (rate / size / per-bar event cap)",
    "self._tele_bars = 0",
    "self._tele_evbar = 0  # event messages of the bar being processed",
    "self._tele_meta_due = 0",
    "self._tele_meta_ns = 0  # when the tables were last sent",
    "self._tele_skipped = False  # `_skip` ran during the entry being reported",
    "self._tele_last_ns = 0",
    "self._tele_bar_s = 0",
    "self._tele_warned = False",
)

# `@@LEVELS@@` the exit level lines; `@@LAST@@` `_last_ts` (or `_eval_ts` for multi-timeframe graphs)
METHODS = """
    def _tele_fail(self) -> None:
        self._tele_err += 1
        if not self._tele_warned:
            self._tele_warned = True
            try:
                self.log.warning("Telemetry emission failed; further failures are only counted")
            except Exception:
                pass

    def _tele_pub(self, msg: dict, fit: str | None = None) -> None:
        text = _tj(msg)
        cap = TELE_MAX_BYTES
        if msg.get("k") == "meta":
            cap = TELE_META_MAX_BYTES  # Patch D78: the block table may be larger than a bar message
            if len(text) > cap:
                text = self._tele_fit_meta(msg, cap)
                self._tele_cut += 1
        elif fit is not None and len(text) > cap:
            items = msg[fit]
            as_dict = isinstance(items, dict)
            pairs = list(items.items()) if as_dict else list(items)
            total = len(pairs)
            while pairs and len(text) > cap:
                pairs = pairs[: len(pairs) // 2]
                msg[fit] = dict(pairs) if as_dict else pairs
                msg["tc"] = total - len(pairs)
                text = _tj(msg)
            self._tele_cut += 1
        if len(text) > cap:
            self._tele_drop += 1
            return
        self.publish_signal(self._tele_name, text)

    def _tele_fit_meta(self, msg: dict, cap: int) -> str:
        # a meta message over its cap loses as little as possible: first the action rows the Monitor never
        # reads, then block rows from the END of `b`, one row at a time in effect (the largest prefix that
        # fits is found exactly), `tc` = block rows left out. `a` is never what drops the message: once
        # it is cut to the Monitor's rows it always fits next to an empty `b`.
        blocks = list(msg["b"])
        total = len(blocks)
        if len(msg["a"]) > TELE_META_ACTION_ROWS:
            msg["a"] = list(msg["a"])[:TELE_META_ACTION_ROWS]
        text = _tj(msg)
        if len(text) <= cap:
            return text
        low = 0
        high = total - 1
        while low < high:
            mid = (low + high + 1) // 2
            msg["b"] = blocks[:mid]
            msg["tc"] = total - mid
            if len(_tj(msg)) <= cap:
                low = mid
            else:
                high = mid - 1
        msg["b"] = blocks[:low]
        msg["tc"] = total - low
        return _tj(msg)

    def _tele_levels(self, entry: float, is_long: bool) -> dict:
        out = {}
        sl = GRAPH_STOP_LOSS_PCT
        tp = GRAPH_TAKE_PROFIT_PCT
        if sl is not None:
            out["sl"] = entry * (1.0 - sl / 100.0) if is_long else entry * (1.0 + sl / 100.0)
        if tp is not None:
            out["tp"] = entry * (1.0 + tp / 100.0) if is_long else entry * (1.0 - tp / 100.0)
@@LEVELS@@        return out

    def _tele_bar(self, bar, vals: dict, acts: tuple) -> None:
        # once per processed (non warm-up) base bar, after the graph was evaluated; read-only
        self._tele_bars += 1
        self._tele_evbar = 0
        bar_s = int(bar.ts_event) // 1_000_000_000
        self._tele_bar_s = bar_s
        now = self.clock.timestamp_ns()
        if now - self._tele_last_ns < TELE_MIN_GAP_NS:
            self._tele_drop += 1
            return
        self._tele_last_ns = now
        if self._tele_meta_due <= 0 or now - self._tele_meta_ns >= TELE_META_GAP_NS:
            self._tele_meta_due = TELE_META_EVERY
            self._tele_meta_ns = now
            self._tele_pub(
                {
                    "v": 1,
                    "k": "meta",
                    "s": str(self.strategy_id),
                    "i": str(self._instrument_id),
                    "m": GRAPH_SHA256[:8],
                    "cv": COMPILER_VERSION,
                    "bs": TELE_BAR_S,
                    "b": TELE_BLOCKS,
                    "a": TELE_ACTIONS,
                },
                "b",
            )
        self._tele_meta_due -= 1
        position = None
        levels = None
        for pos in self.cache.positions_open(
            instrument_id=self._instrument_id,
            strategy_id=self.strategy_id,
        ):
            is_long = pos.signed_qty > 0
            entry = float(pos.avg_px_open)
            position = ["LONG" if is_long else "SHORT", str(pos.quantity), entry]
            levels = self._tele_levels(entry, is_long)
            break
        self._tele_pub(
            {
                "v": 1,
                "k": "bar",
                "s": str(self.strategy_id),
                "i": str(self._instrument_id),
                "m": GRAPH_SHA256[:8],
                "t": bar_s,
                "n": self._tele_bars,
                "c": float(bar.close),
                "x": vals,
                "g": [i for i, ok in enumerate(acts) if ok],
                "p": position,
                "l": levels,
                "q": [self._tele_err, self._tele_cut, self._tele_drop],
            },
            "x",
        )

    def _tele_ev(self, kind: str, text: str = "", detail: str = "", price=None) -> None:
        if not self._tele_on:
            return
        try:
            if self._tele_evbar >= TELE_MAX_EVENTS:
                self._tele_drop += 1
                return
            self._tele_evbar += 1
            self._tele_pub(
                {
                    "v": 1,
                    "k": "ev",
                    "s": str(self.strategy_id),
                    "i": str(self._instrument_id),
                    "t": int(self.clock.timestamp_ns()) // 1_000_000_000,
                    "bt": self._tele_bar_s,
                    "e": kind,
                    "r": str(text)[:80],
                    "d": str(detail)[:300],
                    "p": price,
                }
            )
        except Exception:
            self._tele_fail()

    def _tele_skip(self, reason: str, detail: str) -> None:
        self._tele_skipped = True
        self._tele_ev("skip", reason, detail)

    def _tele_denied(self, event) -> None:
        if self._tele_on:
            try:
                self._tele_ev("denied", "order denied", str(event.reason))
            except Exception:
                self._tele_fail()

    def _tele_enter_block(self, side, allow_add, price@@REST_PARAM@@):
        # the silent refusals of `_enter` (the ones that do not call `_skip`), read from the same state
        if self.cache.instrument(self._instrument_id) is None or price <= 0:
            return "no instrument or price"
@@REST_GUARD@@        if self._cooldown_left > 0:
            return "cooldown"
        if self._exit_reason is not None or self._pending_reduce() > 0:
            return "exit in progress"
        if self._entry_ts == self.@@LAST@@:
            return "one entry per bar"
        sign = 1 if side == OrderSide.BUY else -1
        exposure = self._net_qty() + self._pending_entries()
@@REST_EXPOSURE@@        exposure = exposure * sign
        if exposure > 0 and not allow_add:
            return "already in the position (Allow add is off)"
        if exposure < 0 and self._exit_wait > 0:
            return "exit orders pending"
        return None
"""

# The wrappers keep the parameter list of the helper they wrap (`@@SIG@@` is its `def` line(s), the
# original `<name>` is renamed `<name>_core`): the backtest recorder and its tests read those names.
WRAP_ENTER = """
@@SIG@@
        if not self._tele_on:
            return self._enter_core(@@CALL@@)
        why = None
        try:
            why = self._tele_enter_block(side, allow_add, price@@REST_ARG@@)
        except Exception:
            self._tele_fail()
        before = self._entry_ts
        self._tele_skipped = False
        result = self._enter_core(@@CALL@@)
        try:
            if self._entry_ts != before:
                dry = "" if self._enable_orders else " (dry run)"
                self._tele_ev("entry", side.name + " order submitted" + dry, "", float(price))
            elif why is not None and not self._tele_skipped:
                self._tele_ev("noentry", why, "", float(price))
        except Exception:
            self._tele_fail()
        return result
"""

WRAP_EXIT = """
@@SIG@@
        if not self._tele_on:
            return self._start_exit_core(@@CALL@@)
        fresh = self._exit_reason is None
        result = self._start_exit_core(@@CALL@@)
        if fresh:
            try:
                self._tele_ev("exit", str(reason), "" if self._enable_orders else "dry run", float(price))
            except Exception:
                self._tele_fail()
        return result
"""

# the other action helpers: a plain "an action ran" event, then the original method
WRAP_ACTION = """
@@SIG@@
        if self._tele_on:
            self._tele_ev("act", "@@NAME@@")
        return self.@@NAME@@_core(@@CALL@@)
"""
