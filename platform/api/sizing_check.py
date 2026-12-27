"""
Pre-flight order-size check (Patch D2).

A compiled strategy silently skips every entry whose size is below the instrument's minimum order
(lot step / min quantity / min notional). This module answers, BEFORE a backtest or deployment,
"would my sizes survive the instrument's limits?" and returns NON-blocking warnings.

It mirrors the sizing arithmetic of the generated `_enter()` (size -> max position -> order
notional caps -> floor to the size increment -> minimum quantity / notional) on plain numbers,
using the instrument definition from the data catalog (read-only) and the latest catalog close.
Nothing here writes, and any failure degrades to a warning: it can never block a request.
"""

from __future__ import annotations

import logging
import math
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

from . import catalog_ops
from .compiler import graph as graph_mod
from .compiler.registry import NODE_SPECS

LOG = logging.getLogger("sizing_check")
LATEST_WINDOW_NS = 3 * 86_400 * 1_000_000_000  # how far back from the last bar to look for a close


def _dec(value: Any) -> Decimal:
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))


def _num(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text if "." not in text else text.rstrip("0").rstrip(".")


# ---- catalog access (read-only) ---------------------------------------------------------------
def instrument_spec(instrument: Any) -> dict[str, Any]:
    """
    The sizing-relevant fields of a Nautilus instrument as plain JSON values.
    """

    def qty(value: Any) -> str | None:
        return str(value) if value is not None else None

    min_notional = getattr(instrument, "min_notional", None)
    return {
        "instrument_id": str(instrument.id),
        "size_increment": qty(instrument.size_increment),
        "min_quantity": qty(getattr(instrument, "min_quantity", None)),
        "max_quantity": qty(getattr(instrument, "max_quantity", None)),
        "min_notional": float(min_notional) if min_notional is not None else None,
        "min_notional_currency": (str(min_notional.currency) if min_notional is not None else None),
        "price_precision": int(instrument.price_precision),
        "price_increment": str(instrument.price_increment),
        "size_precision": int(instrument.size_precision),
        "multiplier": float(instrument.multiplier),
        "margin_init": float(getattr(instrument, "margin_init", 1) or 1),
        "base_currency": str(instrument.base_currency)
        if hasattr(instrument, "base_currency")
        else None,
        "quote_currency": str(instrument.quote_currency),
    }


def read_instrument(
    catalog_dir: Path | str, instrument_id: str, bar_type: str | None = None
) -> tuple[dict[str, Any], float | None] | None:
    """
    Read the (newest) definition of `instrument_id` from the catalog and, when `bar_type` has
    data, the latest close. None when the catalog or the instrument does not exist.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_dir)
    if not path.exists():
        return None
    with catalog_ops.read_lock(path, timeout=3.0):  # advisory read: never hold a request
        catalog = ParquetDataCatalog(str(path))
        found = catalog.instruments(instrument_ids=[instrument_id])
        if not found:
            return None
        spec = instrument_spec(max(found, key=lambda i: i.ts_init))
        close: float | None = None
        if bar_type:
            try:
                intervals = list(catalog.get_intervals(NautilusDataType.Bar, bar_type))
                if intervals:
                    end = int(intervals[-1][1])
                    bars = catalog.query(
                        NautilusDataType.Bar,
                        identifiers=[bar_type],
                        start=max(0, end - LATEST_WINDOW_NS),
                        end=end,
                    )
                    if bars:
                        close = float(max(bars, key=lambda b: b.ts_event).close)
            except Exception:  # price-dependent checks are skipped
                LOG.warning("could not read the latest close of %s", bar_type, exc_info=True)
    return spec, close


# ---- graph -> sizing inputs -------------------------------------------------------------------
def sizing_inputs(raw_graph: Any, inputs: dict[str, float] | None = None) -> dict[str, Any] | None:
    """
    Extract `{"sizes": [...], "max_position": float|None, "instrument_id", "interval"}` from a raw
    graph document, or None when it does not analyse cleanly. A size read from an input variable
    (`$name`) uses the value in `inputs` when given, else the input's default (Patch 2.1).
    """
    analysis = graph_mod.analyze(raw_graph)
    if not analysis.ok or analysis.graph is None:
        return None

    def number(nid: str, pname: str) -> float:
        ref = analysis.refs.get((nid, pname))
        if ref is not None and inputs and ref in inputs and analysis.variables[ref].kind == "input":
            given = inputs[ref]
            if isinstance(given, (int, float)) and not isinstance(given, bool):
                try:  # an invalid value is rejected by the request itself; here it is just ignored
                    value = float(given)
                except OverflowError:
                    value = float("nan")
                if value == value and abs(value) != float("inf"):
                    return value
        return float(analysis.num(nid, pname))

    sizes: list[dict[str, Any]] = []
    max_position: float | None = None
    trail: dict[str, Any] | None = None
    profiles: list[dict[str, Any]] = []  # Patch 2.5: Volume Profile POC blocks
    for node in analysis.graph.nodes:
        params = analysis.params[node.id]
        if node.type == "position_size" and node.id in analysis.used:
            if params["mode"] == "fixed_qty":
                sizes.append({"mode": "fixed_qty", "value": number(node.id, "qty")})
            else:
                sizes.append({"mode": "percent_equity", "value": number(node.id, "percent")})
        elif node.type == "risk_percent_size" and node.id in analysis.used:  # Patch 2.4c-1
            # the stop: the parameter when above 0, else the stop loss block; None when it comes
            # from the connected series (unknown before run time)
            stop: float | None = None
            if not any(
                e.target == node.id and e.target_port == "stop_pct" for e in analysis.graph.edges
            ):
                own = number(node.id, "stop_pct")
                if own > 0:
                    stop = own
                else:
                    sl = next((n for n in analysis.graph.nodes if n.type == "stop_loss"), None)
                    stop = number(sl.id, "percent") if sl is not None else None
            sizes.append(
                {
                    "mode": "risk_percent",
                    "value": number(node.id, "risk_percent"),
                    "stop": stop,
                }
            )
        elif node.type == "max_position" and NODE_SPECS[node.type].category == "risk":
            max_position = number(node.id, "qty")
        elif node.type == "armed_trailing_exit":
            trail = _trail_inputs(node.id, params, number)
        elif node.type == "volume_profile_poc" and node.id in analysis.used:
            profiles.append(
                {
                    "node_id": node.id,
                    "mode": params["mode"],
                    "session": params["session"],
                    "bin_ticks": int(number(node.id, "bin_ticks")),
                }
            )
    info = analysis.info
    # D5: price-unit series (EMA, SMA, Bollinger, OHLC) compared with a Constant
    price_comparisons = [
        {"node_id": c.node_id, "port": c.const_port, "edge_id": c.edge_id}
        | {"label": c.label, "op": c.op, "constant": c.constant}
        for c in analysis.comparisons
        if c.kind.get("kind") == "price"
    ]
    return {
        "price_comparisons": price_comparisons,
        "trail": trail,
        "volume_profiles": profiles,
        "sizes": sizes,
        "max_position": max_position,
        "instrument_id": info.get("instrument_id"),
        "interval": info.get("interval"),
        "places_orders": bool(info.get("places_orders")),
        "precise_poc": bool(info.get("precise_poc")),  # Patch 2.5: live-only block (no backtest)
        "feeds": bool(
            info.get("feeds")
        ),  # Patch D45: reads other coins (sizes use the traded coin)
    }


def _trail_inputs(nid: str, params: dict[str, Any], number: Any) -> dict[str, Any]:
    """
    Patch 2.3: the distances of an Armed Trailing Exit (the base one and every active tightening
    step), in the unit of its distance kind (percent, price units or ATR multiple).
    """
    kind = params["trail_kind"]
    if kind == "profit_steps":  # Patch 2.3b: a percent distance between the min and the start
        distances = [number(nid, "ps_start_distance")]
        if number(nid, "ps_distance_step") < 0:
            distances.append(number(nid, "ps_min_distance"))
        return {"node_id": nid, "kind": "percent", "distances": distances}
    base = number(
        nid, {"percent": "trail_percent", "absolute": "trail_absolute"}.get(kind, "atr_mult")
    )
    distances = [base]
    for n in (1, 2):
        if number(nid, f"tighten_{n}_profit") > 0:
            distances.append(number(nid, f"tighten_{n}_trail"))
    return {"node_id": nid, "kind": kind, "distances": distances}


# ---- the check --------------------------------------------------------------------------------
def _warn(code: str, message: str, suggestion: str | None = None) -> dict[str, Any]:
    return {"severity": "warning", "code": code, "message": message, "suggestion": suggestion}


def unchecked_warning(reason: str) -> dict[str, Any]:
    return _warn("sizing_unchecked", f"could not check sizes: {reason}")


def check_price_scale(inputs: dict[str, Any] | None, price: float | None) -> list[dict[str, Any]]:
    """
    Patch D5: a price-unit series (EMA, SMA, Bollinger band, price field) compared with a
    constant below 10 % or above 10x the latest catalog close is almost certainly a typo
    (e.g. "EMA vs 5 while BTCUSDT trades ~76,000"). No price / no comparisons -> nothing.
    """
    if not inputs or price is None or price <= 0:
        return []
    symbol = str(inputs.get("instrument_id") or "").split("-")[0] or "the instrument"
    out: list[dict[str, Any]] = []
    for comp in inputs.get("price_comparisons") or []:
        c = float(comp["constant"])
        if price * 0.1 <= c <= price * 10:
            continue
        warning = _warn(
            "price_scale_mismatch",
            f"{comp['label']} is compared with {c:g} while {symbol} trades ~{price:,.6g}: the "
            f"constant is {'far below' if c < price else 'far above'} the price, so this "
            "condition is almost always or never true.",
            "use a constant near the instrument price, or compare against a price/indicator "
            "series instead",
        )
        warning.update(node_id=comp["node_id"], port=comp["port"], edge_id=comp["edge_id"])
        out.append(warning)
    return out


def check_volume_profile(
    inputs: dict[str, Any] | None, spec: dict[str, Any] | None, price: float | None
) -> list[dict[str, Any]]:
    """
    Patch 2.5: a Volume Profile POC whose bins are probably too fine. A profile keeps at most
    `MAX_BINS` price bins and gives no value while it holds more, so the price range a profile can
    cover (assumed 5 % of the latest close for a rolling window or a day, 10 % for a week) divided
    by the bin width (bin ticks x the instrument's tick) is compared with that limit.
    """
    from .compiler.volume_profile import MAX_BINS

    if not inputs or spec is None or price is None or price <= 0:
        return []
    tick = _dec(spec["price_increment"]) if spec.get("price_increment") else None
    if tick is None:
        tick = Decimal(1).scaleb(-int(spec.get("price_precision") or 0))
    if tick <= 0:
        return []
    out: list[dict[str, Any]] = []
    for block in inputs.get("volume_profiles") or []:
        if block["mode"] == "precise":
            share = 0.10 if block["session"] == "week" else 0.05
        else:
            share = 0.10 if block["mode"] == "session" and block["session"] == "week" else 0.05
        width = float(tick) * block["bin_ticks"]
        bins = price * share / width
        if bins <= MAX_BINS:
            continue
        symbol = str(spec["instrument_id"]).split("-")[0]
        warning = _warn(
            "volume_profile_bins",
            f"Volume Profile POC: a bin of {block['bin_ticks']} ticks is {_num(_dec(width))} "
            f"{symbol} price units, so a {share * 100:g} % price range at ~{price:,.6g} would need "
            f"~{bins:,.0f} bins; a profile keeps at most {MAX_BINS} and gives no value while it "
            "holds more.",
            f"raise the bin size to at least {math.ceil(round(bins * block['bin_ticks'] / MAX_BINS, 9))} ticks",
        )
        warning.update(node_id=block["node_id"], port="bin_ticks", edge_id=None)
        out.append(warning)
    return out


def check_trail_distance(
    inputs: dict[str, Any] | None, spec: dict[str, Any] | None, price: float | None
) -> list[dict[str, Any]]:
    """
    Patch 2.3: an Armed Trailing Exit whose distance (also after tightening) is smaller than one
    price tick would sit on the best price and exit on any pullback. A percent distance needs the
    latest catalog close; an ATR multiple cannot be judged before the run.
    """
    trail = (inputs or {}).get("trail")
    if not trail or spec is None:
        return []
    tick = _dec(spec["price_increment"]) if spec.get("price_increment") else None
    if tick is None:
        tick = Decimal(1).scaleb(-int(spec.get("price_precision") or 0))
    if tick <= 0:
        return []
    kind = trail["kind"]
    if kind == "atr":
        return []
    if kind == "percent":
        if price is None or price <= 0:
            return []
        smallest = min(trail["distances"]) / 100.0 * price
    else:
        smallest = min(trail["distances"])
    if kind == "absolute" and price is not None and price > 0 and trail["distances"][0] >= price:
        warning = _warn(
            "trail_beyond_price",
            f"Armed trailing exit: the trail distance ({trail['distances'][0]:g}) is not smaller "
            f"than the latest price ({price:,.6g}): the level would be at or below 0 and could "
            "never trigger.",
            "use a distance well below the price",
        )
        warning.update(node_id=trail["node_id"], port=None, edge_id=None)
        return [warning]
    if Decimal(repr(float(smallest))) >= tick:
        return []
    symbol = str(spec["instrument_id"]).split("-")[0]
    shown = (
        f"{min(trail['distances']):g} % of {price:,.6g}"
        if kind == "percent"
        else f"{min(trail['distances']):g}"
    )
    warning = _warn(
        "trail_below_tick",
        f"Armed trailing exit: the trail distance ({shown} = {float(smallest):.6g} price units) is "
        f"smaller than one tick of {symbol} ({_num(tick)}): the level would sit on the best price "
        "and any pullback would exit.",
        f"use a distance of at least {_num(tick)} (a few ticks or more is usual)",
    )
    warning.update(node_id=trail["node_id"], port=None, edge_id=None)
    return [warning]


def check_sizing(
    inputs: dict[str, Any] | None,
    spec: dict[str, Any] | None,
    *,
    price: float | None = None,
    starting_balance: float | None = None,
    leverage: float = 1.0,
    max_order_notional: float | None = None,
    max_position_qty: float | None = None,
) -> list[dict[str, Any]]:
    """
    Compare the graph's sizes with the instrument limits. `max_order_notional` /
    `max_position_qty` are the run/deployment risk options (the strictest limit wins, exactly as
    in the generated strategy). Returns warnings (empty = sizes look tradable). Also includes the
    D5 price-scale warnings (constant vs price-unit series).
    """
    found = _check_order_sizes(
        inputs,
        spec,
        price=price,
        starting_balance=starting_balance,
        leverage=leverage,
        max_order_notional=max_order_notional,
        max_position_qty=max_position_qty,
    )
    if spec is None:  # inputs or definition missing: only the "unchecked" note
        return found
    return (
        found
        + check_price_scale(inputs, price)
        + check_trail_distance(inputs, spec, price)
        + check_volume_profile(inputs, spec, price)
    )


def _check_order_sizes(
    inputs: dict[str, Any] | None,
    spec: dict[str, Any] | None,
    *,
    price: float | None = None,
    starting_balance: float | None = None,
    leverage: float = 1.0,
    max_order_notional: float | None = None,
    max_position_qty: float | None = None,
) -> list[dict[str, Any]]:
    """
    The D2 order-size checks (unchanged).
    """
    if inputs is None:
        return [unchecked_warning("the strategy graph does not compile")]
    if spec is None:
        return [unchecked_warning("instrument definition not in catalog")]
    if not inputs["sizes"]:
        return []  # nothing places orders (e.g. log-only)

    symbol = str(spec["instrument_id"]).split("-")[0]
    increment = _dec(spec["size_increment"])
    minimum = _dec(spec["min_quantity"]) if spec.get("min_quantity") else Decimal(0)
    min_order = max(minimum, increment)
    margin_init = float(spec.get("margin_init") or 1.0)
    max_qty = _dec(spec["max_quantity"]) if spec.get("max_quantity") else None
    # Patch D80: an entry is a market order, and Bybit's largest market order is lower than its largest order
    max_mkt = _dec(spec["max_market_quantity"]) if spec.get("max_market_quantity") else None
    max_label = "instrument max quantity"
    if max_mkt is not None and max_mkt > 0 and (max_qty is None or max_mkt < max_qty):
        max_qty, max_label = max_mkt, "largest market order"
    min_notional = spec.get("min_notional")
    where = f"{symbol} min order {_num(min_order)} (lot {_num(increment)})"

    limits = [v for v in (inputs.get("max_position"), max_position_qty) if v is not None]
    max_position = _dec(min(limits)) if limits else None
    warnings: list[dict[str, Any]] = []
    needs_price = False

    if max_position is not None and max_position < min_order:
        warnings.append(
            _warn(
                "max_position_below_lot",
                f"Max position {_num(max_position)} is below the {where}: every entry will be "
                "skipped and the strategy will never trade.",
                f"raise Max position to at least {_num(min_order)}",
            )
        )

    for size in inputs["sizes"]:
        mode, value = size["mode"], float(size["value"])
        if mode == "fixed_qty":
            qty0 = _dec(value)
            limiter = "size_below_min"
            label = f"Position size {_num(qty0)}"
        elif mode == "risk_percent":
            stop = size.get("stop")
            if stop is None or stop <= 0:
                continue  # a stop from a connected series: unknown before run time
            if price is None or starting_balance is None:
                needs_price = True
                continue
            raw = starting_balance * value / 100.0 / (price * stop / 100.0)
            qty0 = _dec(min(raw, starting_balance * leverage / price))  # leverage is the ceiling
            limiter = "risk_size_too_small"
            label = (
                f"risk {value:g}% of equity with a {stop:g}% stop ({starting_balance:g} / "
                f"~{price:g}) = {_num(qty0)}"
            )
        else:
            if price is None or starting_balance is None:
                needs_price = True
                continue
            qty0 = _dec(starting_balance * value / 100.0 * leverage / price)
            limiter = "percent_equity_too_small"
            times = f" x {leverage:g}" if leverage != 1.0 else ""
            label = (
                f"{value:g}% of equity{times} ({starting_balance:g} / ~{price:g}) = {_num(qty0)}"
            )
        qty = qty0
        if max_position is not None and max_position <= qty:
            qty, limiter = max_position, "max_position"
        if max_order_notional is not None:
            if price is None:
                needs_price = True
            else:
                cap = Decimal("0.97") * _dec(max_order_notional) / _dec(price)
                if cap <= qty:
                    qty, limiter = cap, "max_order_notional_too_low"
                # a full exit must fit in one bar of 5 chunks of 95 % of the cap at +25 % price
                chunk_n = (
                    _dec(max_order_notional) * Decimal("0.95") / (_dec(price) * Decimal("1.25"))
                )
                if max_qty is not None:  # an exit chunk is a market order too
                    chunk_n = min(chunk_n, max_qty)
                chunk = (chunk_n // increment) * increment if increment > 0 else chunk_n
                if 5 * chunk <= qty:
                    qty, limiter = 5 * chunk, "chunk_cap"
        if max_qty is not None and max_qty <= qty:
            qty, limiter = max_qty, "instrument_max_qty"
        floored = (qty // increment) * increment if increment > 0 else qty
        if floored < min_order:
            if limiter == "max_position":
                continue  # already reported once above (max_position_below_lot)
            if limiter == "size_below_min":
                warnings.append(
                    _warn(
                        "size_below_min",
                        f"{label} is below the {where}: entries of this size will be skipped.",
                        f"raise the position size to at least {_num(min_order)}",
                    )
                )
            elif limiter == "percent_equity_too_small":
                warnings.append(
                    _warn(
                        "percent_equity_too_small",
                        f"{label} {symbol} is below the {where}: entries will be skipped at "
                        "this balance and price.",
                        "raise the percent of equity or the starting balance",
                    )
                )
            elif limiter == "risk_size_too_small":
                warnings.append(
                    _warn(
                        "risk_size_too_small",
                        f"{label} {symbol} is below the {where}: entries will be skipped at "
                        "this balance and price.",
                        "raise the risk % or the balance, or narrow the stop",
                    )
                )
            elif limiter == "chunk_cap":
                need = increment * _dec(price) * Decimal("1.25") / Decimal("0.95")
                warnings.append(
                    _warn(
                        "max_order_notional_too_low",
                        f"The max order notional {max_order_notional:g} is too low: an exit chunk "
                        f"(95 % of the cap at +25 % price) is below one lot ({_num(increment)} "
                        f"{symbol}) at ~{price:g}, so entries will be skipped.",
                        f"raise the max order notional to at least {_num(need.to_integral_value(rounding=ROUND_CEILING))}",
                    )
                )
            elif limiter == "max_order_notional_too_low":
                warnings.append(
                    _warn(
                        "max_order_notional_too_low",
                        f"The max order notional {max_order_notional:g} allows only "
                        f"{_num(floored)} {symbol} at ~{price:g}, below the {where}.",
                        "raise the max order notional",
                    )
                )
            else:
                warnings.append(
                    _warn(
                        "instrument_max_qty",
                        f"The {max_label} {_num(max_qty or Decimal(0))} is below the {where}.",
                        None,
                    )
                )
            continue
        if price is not None:
            notional = float(floored) * price
            if min_notional is not None and notional < float(min_notional):
                need = _dec(float(min_notional) / price)
                warnings.append(
                    _warn(
                        "below_min_notional",
                        f"{label}: an order of {_num(floored)} {symbol} is worth ~{notional:.2f} "
                        f"at ~{price:g}, below the instrument minimum notional "
                        f"{float(min_notional):g}: entries will be skipped.",
                        f"raise the size to about {_num(need.quantize(increment, ROUND_DOWN) + increment)}",
                    )
                )
            elif (
                starting_balance is not None
                and notional / max(leverage, 1.0) * margin_init > starting_balance
            ):
                warnings.append(
                    _warn(
                        "margin_unaffordable",
                        f"{label}: an order of {_num(floored)} {symbol} (~{notional:.2f} notional) "
                        f"needs ~{notional / max(leverage, 1.0) * margin_init:.2f} initial margin at "
                        f"{leverage:g}x (margin_init {margin_init:g}), more "
                        f"than the starting balance {starting_balance:g}: the exchange simulation "
                        "will reject it.",
                        "lower the size, raise the leverage or the starting balance",
                    )
                )
    if needs_price and price is None:
        warnings.append(
            _warn(
                "price_unknown",
                "percent-of-equity size / notional cap not checked: no price for the instrument "
                "in the catalog",
            )
        )
    return warnings


def leverage_summary(
    inputs: dict[str, Any] | None,
    spec: dict[str, Any] | None,
    *,
    leverage: float,
    price: float | None = None,
    balance: float | None = None,
    max_order_notional: float | None = None,
    max_position_qty: float | None = None,
) -> dict[str, Any] | None:
    """
    Patch D4: what the sizing leverage does to the graph's sizes, for the deploy confirm dialog.

    For each position-size node: the effective percent of equity (percent x leverage) and, when
    `price` and `balance` are known (paper trading), the capped quantity, its notional and the
    initial margin it locks (notional / leverage x the catalog margin rate, exactly the D2 check).
    Without a balance (testnet/mainnet: the account is not read here) only percentages are given.
    Returns None when there is nothing to show (no sizes).
    """
    if not inputs or not [z for z in inputs.get("sizes", []) if z["mode"] != "risk_percent"]:
        return None  # (a risk-based size has no percent-of-equity figure to show)
    margin_init = float((spec or {}).get("margin_init") or 1.0)
    limits = [v for v in (inputs.get("max_position"), max_position_qty) if v is not None]
    max_position = min(limits) if limits else None
    rows: list[dict[str, Any]] = []
    for size in inputs["sizes"]:
        if size["mode"] == "risk_percent":
            continue
        mode, value = size["mode"], float(size["value"])
        row: dict[str, Any] = {
            "mode": mode,
            "value": value,
            "effective_percent": value * leverage if mode == "percent_equity" else None,
            "margin_percent": value * margin_init if mode == "percent_equity" else None,
            "quantity": None,
            "notional": None,
            "margin": None,
            "capped_by": None,
        }
        qty: float | None = None
        if mode == "fixed_qty":
            qty = value
        elif price and balance:
            qty = balance * value / 100.0 * leverage / price
        if qty is not None:
            if max_position is not None and max_position < qty:
                qty, row["capped_by"] = max_position, "max_position"
            if max_order_notional is not None and price:
                cap = 0.97 * max_order_notional / price
                if cap < qty:
                    qty, row["capped_by"] = cap, "max_order_notional"
            row["quantity"] = qty
            if price:
                row["notional"] = qty * price
                row["margin"] = qty * price / max(leverage, 1.0) * margin_init
        rows.append(row)
    return {
        "leverage": leverage,
        "price": price,
        "balance": balance,
        "margin_rate": margin_init,
        "sizes": rows,
        "max_order_notional": max_order_notional,
        "max_position_qty": max_position,
    }


def exposure_summary(
    per_coin: dict[str, dict[str, Any] | None], max_order_notional: float | None = None
) -> dict[str, Any]:
    """
    Patch 3.1: what N instances (one per coin) add up to. `per_coin` maps each coin to ITS OWN
    `leverage_summary` (computed with that coin's spec and price), or None when it has none.

    Sizing (% of equity x leverage) applies to EACH instance, so N coins can mean N times the exposure
    of one. `per_instance_percent` is the largest effective percent of equity among the graph's sizes
    and `total_percent` is N times it: both are PER ORDER (a strategy that adds to a position can go
    beyond them). A `fixed_qty` size is the same number of coins on every instrument, so its notional
    differs per coin: `per_instrument` lists each coin's largest order notional, and `total_notional` is
    their sum, or None as soon as one coin's notional is unknown (never extrapolated from one coin).
    """
    instances = len(per_coin)
    rows = [r for summary in per_coin.values() for r in (summary or {}).get("sizes") or []]
    percents = [r["effective_percent"] for r in rows if r.get("effective_percent") is not None]
    percent = max(percents) if percents else None
    per_instrument: list[dict[str, Any]] = []
    for coin, summary in per_coin.items():
        sizes = (summary or {}).get("sizes") or []
        notionals = [r["notional"] for r in sizes if r.get("notional") is not None]
        top = max(sizes, key=lambda r: r.get("notional") or 0) if notionals else None
        per_instrument.append(
            {
                "instrument_id": coin,
                "notional": max(notionals) if notionals else None,
                "capped_by": top.get("capped_by") if top else None,
            }
        )
    known = [p["notional"] for p in per_instrument if p["notional"] is not None]
    total_notional = sum(known) if per_instrument and len(known) == len(per_instrument) else None
    return {
        "instances": instances,
        "per_instance_percent": percent,
        "total_percent": percent * instances if percent is not None else None,
        "per_instance_notional": max(known) if known else None,
        "total_notional": total_notional,
        "per_instrument": per_instrument,
        "has_fixed_qty": any(r.get("mode") == "fixed_qty" for r in rows),
        "max_order_notional": max_order_notional,
        "total_max_order_notional": (
            max_order_notional * instances if max_order_notional is not None else None
        ),
    }
