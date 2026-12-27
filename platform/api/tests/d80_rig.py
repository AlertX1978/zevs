"""
Patch D80 test rig: a made-up instrument (lot 1, max quantity 500,000) and a scale-in strategy compiled by the
real compiler and run in the real backtest engine, so a test can see orders, fills, denials and the final position.

The fixture price is about 60,000 (BTC-like), so the account is made huge: only the quantity limits matter here.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from platform_api.compiler import compile_graph
from platform_worker import fixtures, runner
from platform_worker.sandbox import load_strategy_module

INST = "DEMOUSDT-LINEAR.BYBIT"
BIG = 10**13  # starting balance: margin never limits these runs
BAR = "1-MINUTE"


def n(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def demo(max_quantity: str = "500000", **kw: Any) -> Any:
    """
    The DEMO instrument of the catalog: lot 1, maximum 500,000.
    """
    return fixtures.make_instrument(
        "DEMOUSDT",
        size_increment="1",
        max_quantity=max_quantity,
        min_notional="5.00000000 USDT",
        **kw,
    )


def scale_in_graph(
    *,
    size: float = 300_000,
    max_position: float | None = 750_000,
    side: str = "buy",
    extra_nodes: list[dict] | None = None,
    extra_edges: list[dict] | None = None,
    reverse: bool = False,
    entry_when: str = "always",
) -> dict:
    """
    Enter on every bar while the entry condition holds (allow_add), so the position scales in until `max_position`;
    close when the opposite state holds (a signal exit, one `close_position`), or reverse into the other side.
    `entry_when`: "always" (price > 0) or "ema" (fast EMA above / below the slow one).
    """
    nodes = [
        n("src", "bars", instrument_id=INST, interval=BAR),
        n("px", "price", field="close"),
        n("size", "position_size", mode="fixed_qty", qty=size),
    ]
    edges = [e("src", "bar", "px", "bar")]
    if entry_when == "always":
        nodes += [n("zero", "constant", value=0.0), n("go", "greater_than")]
        edges += [e("px", "value", "go", "a"), e("zero", "value", "go", "b")]
        go_node = "go"
    else:
        nodes += [n("fast", "ema", period=7), n("slow", "ema", period=18)]
        edges += [e("px", "value", "fast", "input"), e("px", "value", "slow", "input")]
        nodes += [n("go", "greater_than" if side == "buy" else "less_than")]
        edges += [e("fast", "value", "go", "a"), e("slow", "value", "go", "b")]
        nodes += [n("back", "less_than" if side == "buy" else "greater_than")]
        edges += [e("fast", "value", "back", "a"), e("slow", "value", "back", "b")]
        go_node = "go"
    action = "market_buy" if side == "buy" else "market_sell"
    nodes.append(n("act", action, allow_add=True))
    edges += [e(go_node, "out", "act", "when"), e("size", "size", "act", "size")]
    if max_position is not None:
        nodes.append(n("maxpos", "max_position", qty=max_position))
    if entry_when == "ema":
        if reverse:
            other = "market_sell" if side == "buy" else "market_buy"
            nodes.append(n("rev", other, allow_add=False, close_opposite=True))
            edges += [e("back", "out", "rev", "when"), e("size", "size", "rev", "size")]
        else:
            nodes.append(n("close", "close_position"))
            edges.append(e("back", "out", "close", "when"))
    nodes += extra_nodes or []
    edges += extra_edges or []
    return {"schema_version": 1, "name": "d80 scale in", "nodes": nodes, "edges": edges}


def compile_code(graph: dict) -> str:
    result = compile_graph(graph)
    assert result.ok, [i.to_json() for i in result.issues]
    return result.code


def hand_bars(instrument: Any, rows: list[tuple[float, float, float, float]]) -> list:
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str(f"{instrument.id}-{BAR}-LAST-EXTERNAL")
    out = []
    for k, (o, h, low, c) in enumerate(rows):
        ts = fixtures.T0_NS + (k + 1) * fixtures.BAR_NS
        out.append(
            Bar(
                bar_type,
                Price(o, 2),
                Price(h, 2),
                Price(low, 2),
                Price(c, 2),
                Quantity(10, instrument.size_precision),
                ts,
                ts,
            )
        )
    return out


class Run:
    """
    What a run left in the engine: the orders, the denied reasons, the open and the closed positions.
    """

    def __init__(self, engine: Any, strategy: Any) -> None:
        self.strategy = strategy
        self.orders = [
            (
                o.side.name,
                int(o.quantity),
                o.order_type.name,
                bool(o.is_reduce_only),
                str(o.status),
                int(o.ts_init),
            )
            for o in engine.cache.orders()
        ]
        self.denied = []
        for o in engine.cache.orders():
            if "DENIED" in str(o.status):
                self.denied.append(str(getattr(o.last_event, "reason", "")))
        self.open = [(p.side.name, int(p.quantity)) for p in engine.cache.positions_open()]
        self.closed = len(engine.cache.positions_closed())
        self.fills = [
            (
                o.side.name,
                int(o.filled_qty),
                o.order_type.name,
                bool(o.is_reduce_only),
                float(o.avg_px),
            )
            for o in engine.cache.orders()
            if int(o.filled_qty) > 0
        ]

    def open_qty(self) -> int:
        return sum(q for _s, q in self.open)

    def biggest(self, *, market: bool = True, reduce_only: bool | None = None) -> int:
        """
        The largest quantity among the orders the strategy sent (market-type orders only when `market`).
        """
        sizes = []
        for _side, qty, kind, ro, _status, _ts in self.orders:
            if reduce_only is not None and ro != reduce_only:
                continue
            if market and kind not in ("MARKET", "STOP_MARKET", "MARKET_IF_TOUCHED"):
                continue
            sizes.append(qty)
        return max(sizes, default=0)

    def kinds(self) -> set[str]:
        return {k for _s, _q, k, _r, _st, _t in self.orders}


def run(
    code: str,
    *,
    instrument: Any | None = None,
    bars: list | None = None,
    options: dict | None = None,
    balance: float = BIG,
    extra: str = "",
    count: int = 600,
    job_extra: dict | None = None,
    marks: list | None = None,
) -> Run:
    """
    Run a compiled module as the worker does for a compiled job.
    """
    instrument = instrument or demo()
    bars = bars if bars is not None else fixtures.make_bars(instrument, count)
    job = {
        "job_id": "d80",
        "code_origin": "compiled",
        "code": code + extra,
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": balance,
        "options": dict(options or {}),
        **(job_extra or {}),
    }
    module = load_strategy_module(job["code"])
    runner_options = dict(job["options"])
    runner_options.setdefault("close_positions_on_stop", True)
    runner_options["sizing_leverage"] = float(job.get("leverage", 1))
    runner_options.setdefault("level_exits", True)
    engine = runner.build_engine(instrument, bars, job)
    if marks:
        engine.add_data(marks)
    try:
        strategy = module.create_strategy(str(instrument.id), job["bar_type"], runner_options)
        engine.add_strategy(strategy)
        engine.run()
        return Run(engine, strategy)
    finally:
        engine.dispose()


def decimal(value: Any) -> Decimal:
    return Decimal(str(value))


# A probe for tests: it records every exit that starts, and can switch on flatten-only at a given bar (the node does
# that when the owner stops a deployment with "flatten").
PROBE = """

class _Probe(GraphStrategy):
    def __init__(self, config):
        super().__init__(config)
        self.calls = []
        self.flatten_bar = None

    def _start_exit(self, reason, price, *rest):
        self.calls.append((self._bar_count, reason))
        super()._start_exit(reason, price, *rest)

    def on_bar(self, bar):
        super().on_bar(bar)
        if self.flatten_bar is not None and self._bar_count == self.flatten_bar and not self._flatten_only:
            self._flatten_only = True
            self._start_exit("flatten (stop requested)", float(bar.close))


def create_strategy(instrument_id, bar_type, options):
    allowed = (
        "max_market_qty",
        "max_order_notional",
        "max_position_qty",
        "enable_orders",
        "close_positions_on_stop",
        "level_exits",
        "sizing_leverage",
    )
    kwargs = {k: options[k] for k in allowed if k in options}
    strategy = _Probe(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
    strategy.flatten_bar = options.get("flatten_bar")
    return strategy
"""
