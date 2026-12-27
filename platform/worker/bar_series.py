"""
Patch D46: the traded coin's bars as plain numbers.

A Nautilus `Bar` costs about 800 bytes of address space as a Python object, and the engine takes its own copy
when the bars are added. After that the result needs only the close time and the OHLCV of each bar (the
equity curve, the chart, the period). `BarSeries` keeps those six numbers per bar in packed arrays (48 bytes a
bar), so the Python objects can be dropped before the run: every value is the double / integer the object
returned, so what is computed from them is the same.
"""

from __future__ import annotations

from array import array
from collections.abc import Iterable
from typing import Any

from . import results as R


class BarSeries:
    """
    Close time (ns) and open / high / low / close / volume of every bar, in the order given.
    """

    __slots__ = ("bar_type", "close", "high", "low", "open", "ts", "volume")

    def __init__(self, bar_type: Any) -> None:
        self.bar_type = bar_type
        self.ts = array("q")
        self.open = array("d")
        self.high = array("d")
        self.low = array("d")
        self.close = array("d")
        self.volume = array("d")

    @classmethod
    def from_bars(cls, bars: Iterable[Any]) -> BarSeries:
        it = iter(bars)
        first = next(it, None)
        if first is None:
            return cls(None)
        series = cls(first.bar_type)
        series.append(first)
        for bar in it:
            series.append(bar)
        return series

    def append(self, bar: Any) -> None:
        self.ts.append(int(bar.ts_event))
        self.open.append(float(bar.open))
        self.high.append(float(bar.high))
        self.low.append(float(bar.low))
        self.close.append(float(bar.close))
        self.volume.append(float(bar.volume))

    def __len__(self) -> int:
        return len(self.ts)

    def chart(
        self, bar_secs: int, price_precision: int, size_precision: int, max_points: int
    ) -> list[dict[str, Any]]:
        """
        The chart candles of `R.downsample_bars` over `[{t, o, h, l, c, v}]` of every bar (`t` = open time,
        every number rounded to the instrument's precision), built per output candle: the full list of dicts
        (an object per bar) is never made. Same arithmetic, so the same numbers.
        """
        n = len(self)

        def one(i: int) -> dict[str, Any]:
            return {
                "t": self.ts[i] // R.NS_PER_SEC - bar_secs,
                "o": round(self.open[i], price_precision),
                "h": round(self.high[i], price_precision),
                "l": round(self.low[i], price_precision),
                "c": round(self.close[i], price_precision),
                "v": round(self.volume[i], size_precision),
            }

        if max_points <= 0 or n <= max_points:
            return [one(i) for i in range(n)]
        import math

        k = math.ceil(n / max_points)
        out: list[dict[str, Any]] = []
        for start in range(0, n, k):
            chunk = [one(i) for i in range(start, min(start + k, n))]
            out.append(
                {
                    "t": chunk[0]["t"],
                    "o": chunk[0]["o"],
                    "h": max(b["h"] for b in chunk),
                    "l": min(b["l"] for b in chunk),
                    "c": chunk[-1]["c"],
                    "v": sum(b["v"] for b in chunk),
                },
            )
        return out
