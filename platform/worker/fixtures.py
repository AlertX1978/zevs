"""
Deterministic test fixtures: a Bybit-like BTCUSDT-LINEAR instrument and synthetic 1-minute bars.

The price path uses an integer LCG plus a sine mixture (no `random` module) so the generated bars
are bit-for-bit reproducible on every platform and Python version. All prices are multiples of
the 0.10 tick size, so the simulated exchange never rejects a fill for tick compatibility.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

BAR_NS = 60_000_000_000
T0_NS = 1_760_000_000_000_000_000 - (1_760_000_000_000_000_000 % BAR_NS)  # minute aligned


def make_instrument(
    symbol: str = "BTCUSDT",
    *,
    size_increment: str = "0.001",
    min_quantity: str | None = None,
    max_quantity: str = "1500.000",
    min_notional: str = "5.00000000 USDT",
) -> Any:
    """
    Build a CryptoPerpetual with the same increments/limits Bybit reports for BTCUSDT (the
    keyword arguments override the size limits, e.g. a SOLUSDT-like lot step of 0.1).
    """
    from nautilus_trader.model import (
        CryptoPerpetual,
        Currency,
        InstrumentId,
        Money,
        Price,
        Quantity,
        Symbol,
    )

    btc, usdt = Currency.from_str("BTC"), Currency.from_str("USDT")
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{symbol}-LINEAR.BYBIT"),
        raw_symbol=Symbol(symbol),
        base_currency=btc,
        quote_currency=usdt,
        settlement_currency=usdt,
        is_inverse=False,
        price_precision=2,
        size_precision=len(size_increment.split(".")[1]) if "." in size_increment else 0,
        price_increment=Price.from_str("0.10"),
        size_increment=Quantity.from_str(size_increment),
        ts_event=0,
        ts_init=0,
        multiplier=Quantity.from_int(1),
        lot_size=Quantity.from_str(size_increment),
        max_quantity=Quantity.from_str(max_quantity),
        min_quantity=Quantity.from_str(min_quantity or size_increment),
        min_notional=Money.from_str(min_notional),
        max_price=Price.from_str("1999999.80"),
        min_price=Price.from_str("0.10"),
        margin_init=Decimal("0.1"),
        margin_maint=Decimal("0.1"),
    )


def make_bars(
    instrument: Any,
    count: int = 2000,
    *,
    interval: str = "1-MINUTE",
    start_ns: int = T0_NS,
    seed: int = 7,
    source: str = "EXTERNAL",
) -> list[Any]:
    """
    Generate `count` completed bars (ts_event = ts_init = close time = open + interval). `source`
    is the aggregation source of the bar type (INTERNAL for recorded second candles, Patch 1.1b).
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    step_secs = {"5-SECOND": 5, "1-MINUTE": 60, "5-MINUTE": 300, "1-HOUR": 3600}[interval]
    step_ns = step_secs * 1_000_000_000
    bar_type = BarType.from_str(f"{instrument.id}-{interval}-LAST-{source}")
    state = seed
    price = 60_000.0
    bars: list[Any] = []

    def rnd() -> float:
        nonlocal state
        state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
        return (state >> 11) / float(1 << 53) - 0.5  # uniform in [-0.5, 0.5)

    for k in range(count):
        o = price
        drift = 0.00025 * math.sin(k / 45.0) + 0.0001 * math.sin(k / 11.0)
        c = o * (1.0 + drift + 0.0014 * rnd())
        h = max(o, c) * (1.0 + 0.0004 * abs(rnd()))
        low = min(o, c) * (1.0 - 0.0004 * abs(rnd()))
        o_t, c_t = round(o, 1), round(c, 1)
        h_t = round(max(h, o_t, c_t), 1)
        l_t = round(min(low, o_t, c_t), 1)
        price = c_t
        ts = start_ns + (k + 1) * step_ns
        bars.append(
            Bar(
                bar_type,
                Price(o_t, 2),
                Price(h_t, 2),
                Price(l_t, 2),
                Price(c_t, 2),
                Quantity(10 + (k % 7), instrument.size_precision),
                ts,
                ts,
            ),
        )
    return bars
