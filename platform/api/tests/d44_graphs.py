"""
Patch D44: graph builders shared by the tests of "Kronos and POC on any timeframe of the Bars block".

`acceptance_graph` is an example strategy: one Bars block (XRPUSDT-LINEAR.BYBIT,
1-MINUTE + 1-HOUR, trigger = slot 1), a Kronos block on `bar_2`, another on `bar` and a rolling POC on
`bar_2`, all three feeding actions.
"""

from __future__ import annotations

from typing import Any

COIN = "XRPUSDT-LINEAR.BYBIT"


def n(node_id: str, node_type: str, **params: object) -> dict[str, Any]:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict[str, Any]:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def kr_params(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "lookback": 96,
        "horizon": 6,
        "samples": 1,
        "seed": 11,
        "every_n": 0,
    }
    base.update(over)
    return base


def acceptance_graph(
    *,
    interval: str = "1-MINUTE",
    interval_2: str = "1-HOUR",
    trigger: str = "",
    kr_slow: dict[str, object] | None = None,
    kr_base: dict[str, object] | None = None,
    poc: dict[str, object] | None = None,
    poc_port: str = "bar_2",
    kr_slow_port: str = "bar_2",
    kr_base_port: str = "bar",
    extra_bars: dict[str, object] | None = None,
) -> dict[str, Any]:
    """
    Bars(1m + 1h) -> Kronos(bar_2) + Kronos(bar) + POC(bar_2) -> three conditions -> two actions.
    """
    bars = {
        "instrument_id": COIN,
        "interval": interval,
        "interval_2": interval_2,
        "trigger_interval": trigger,
        **(extra_bars or {}),
    }
    nodes = [
        n("src", "bars", **bars),
        n("px", "price", field="close"),
        n("kr_h", "kronos_forecast", **kr_params(**(kr_slow or {}))),
        n("kr_m", "kronos_forecast", **kr_params(**(kr_base or {}))),
        n(
            "poc",
            "volume_profile_poc",
            **{
                "mode": "rolling",
                "rolling_bars": 60,
                "bin_ticks": 25,
                "value_area_pct": 68,
                **(poc or {}),
            },
        ),
        n("gt_h", "greater_than"),
        n("lt_m", "less_than"),
        n("gt_p", "greater_than"),
        n("both", "or"),
        n("all3", "and"),
        n("size", "position_size", mode="fixed_qty", qty=3),
        n("buy", "market_buy"),
        n("sell", "market_sell"),
        n("not_h", "not"),
    ]
    edges = [
        e("src", kr_slow_port, "kr_h", "bar"),
        e("src", kr_base_port, "kr_m", "bar"),
        e("src", poc_port, "poc", "bar"),
        e("src", "bar", "px", "bar"),
        e("kr_h", "close", "gt_h", "a"),
        e("px", "value", "gt_h", "b"),
        e("kr_m", "high", "lt_m", "a"),
        e("px", "value", "lt_m", "b"),
        e("poc", "poc", "gt_p", "a"),
        e("px", "value", "gt_p", "b"),
        e("gt_h", "out", "both", "a"),
        e("lt_m", "out", "both", "b"),
        e("both", "out", "all3", "a"),
        e("gt_p", "out", "all3", "b"),
        e("all3", "out", "buy", "when"),
        e("kr_h", "fresh", "not_h", "a"),
        e("not_h", "out", "sell", "when"),
        e("size", "size", "buy", "size"),
        e("size", "size", "sell", "size"),
    ]
    return {"schema_version": 1, "name": "Example timeframes", "nodes": nodes, "edges": edges}
