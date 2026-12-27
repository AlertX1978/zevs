"""
Patch D44 test rig: a compiled module driven by synthetic candles, with a probe at every trigger
evaluation and a Kronos feed that answers at once (the "live" side) or reads a table (the backtest side).
"""

from __future__ import annotations

import re
from typing import Any

from platform_api.compiler import compile_graph
from platform_api.tests.d44_graphs import COIN

SEC = 1_000_000_000
MIN = 60 * SEC
HOUR = 3600 * SEC
MIDNIGHT = 1_700_000_000 * SEC // (86_400 * SEC) * (86_400 * SEC)  # a UTC midnight


def candle(k: int) -> tuple[float, float, float, float, float]:
    """
    Deterministic 1-minute candle number k as (open, high, low, close, volume).
    """
    import math

    close = round(100.0 + 8.0 * math.sin(k / 37.0) + (k % 7) * 0.1, 2)
    prev = round(100.0 + 8.0 * math.sin((k - 1) / 37.0) + ((k - 1) % 7) * 0.1, 2)
    return (
        prev,
        round(max(prev, close) + 0.3, 2),
        round(min(prev, close) - 0.3, 2),
        close,
        1.0 + k % 5,
    )


def minute_bars(first: int, count: int, *, base_ns: int = MIN, origin: int = MIDNIGHT) -> list[Any]:
    """
    Closed 1-minute Nautilus bars for the candle numbers `first .. first + count - 1`; candle k opens at
    `origin + k * base_ns` (ts_event is the close, like the catalog).
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str("BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
    out = []
    for k in range(first, first + count):
        o, h, low, c, v = candle(k)
        ts = origin + (k + 1) * base_ns
        out.append(
            Bar(
                bar_type,
                Price(o, 2),
                Price(h, 2),
                Price(low, 2),
                Price(c, 2),
                Quantity(v, 3),
                ts,
                ts,
            )
        )
    return out


class InstantFeed:
    """
    The live side with an instant forecaster: `submit` computes the forecast at once from the candles it
    is handed (a pure function of them) and `get` returns the newest forecast made on an EARLIER candle
    (the `KronosFeed` contract). `log` keeps every request.
    """

    def __init__(self) -> None:
        self.log: list[tuple[int, int, int, list[tuple[Any, ...]]]] = []
        self.rows: dict[int, list[tuple[Any, ...]]] = {}

    @staticmethod
    def forecast(
        rows: list[tuple[Any, ...]], horizon: int
    ) -> tuple[float, float, float, float, None]:
        base = rows[-1][4]
        close = round(base + (rows[-1][4] - rows[0][4]) / len(rows) * horizon, 4)
        return (
            base,
            close,
            round(max(base, close) * 1.001, 4),
            round(min(base, close) * 0.999, 4),
            None,
        )

    def submit(
        self,
        block: int,
        open_ns: int,
        lookback: int,
        horizon: int,
        samples: int,
        seed: int,
        bar_ns: int,
        rows: list[tuple[Any, ...]],
    ) -> None:
        self.log.append((block, open_ns, bar_ns, rows))
        self.rows.setdefault(block, []).append((open_ns, *self.forecast(rows, horizon)))

    def get(self, block: int, open_ns: int) -> Any:
        for row in reversed(self.rows.get(block, [])):
            if row[0] < open_ns:
                return row
        return None

    def problem(self) -> str | None:
        return None


class Rig:
    """
    One compiled module. `strategy()` builds a GraphStrategy; `feed(bars, ...)` drives it and returns the
    probe rows `{trigger close ns: {local name: value}}`. `live` makes the Kronos blocks believe the bars
    are live (they submit) while the graph itself still runs as a history replay (no orders).
    """

    def __init__(self, raw: dict[str, Any], *, live: bool = False) -> None:
        self.result = compile_graph(raw)
        assert self.result.ok, [i.to_json() for i in self.result.issues]
        code = self.result.code or ""
        probe = (
            "        PROBE.append((id(self), dict({k: v for k, v in locals().items() "
            "if k[0] == 'o' and k[1:2].isdigit() and not k.endswith('_bar')"
            " and not k.endswith('_bar_2')}, ts=int(bar.ts_event))))\n"
        )
        assert "        if not trade:\n" in code
        patched = code.replace("        if not trade:\n", probe + "        if not trade:\n", 1)
        patched = patched.replace("GRAPH_SHA256 =", "PROBE = []\nLIVE = [False]\nGRAPH_SHA256 =", 1)
        if live:
            patched = patched.replace(
                "self._kr_live = trade ", "self._kr_live = LIVE[0] or trade ", 1
            )
            # a single-timeframe module passes `trade` straight to the block
            patched = re.sub(r"(self\._kr_out\(\d+, \w+, )trade\)", r"\1LIVE[0] or trade)", patched)
        self.code = code
        self.ns: dict[str, Any] = {}
        exec(compile(patched, "<generated>", "exec"), self.ns)  # our own generated module
        self.info = self.result.info

    def strategy(
        self,
        feed: Any = None,
        every: dict[int, int] | None = None,
        bar_type: str = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
    ) -> Any:
        s = self.ns["create_strategy"](COIN, bar_type, {})
        if feed is not None:
            s.kronos_set(feed, every or {})
        return s

    def index_of(self, node_id: str) -> int:
        for row in self.info.get("kronos", []):
            if row["node_id"] == node_id:
                return int(row["index"])
        m = re.search(rf"# node \w+: {node_id}\n(?:[^\n#]*\n)*?\s+o(\d+)_", self.code)
        assert m, node_id
        return int(m.group(1))

    def rows(self, strat: Any) -> dict[int, dict[str, Any]]:
        return {row["ts"]: row for sid, row in self.ns["PROBE"] if sid == id(strat)}

    def run(self, strat: Any, bars: list[Any], *, live_from: int | None = None) -> None:
        """
        Feed `bars`; from bar number `live_from` on the Kronos blocks see live bars (after
        `_kr_warm_done`, as a live start does when its history replay ends).
        """
        for n, bar in enumerate(bars):
            if live_from is not None and n == live_from:
                self.ns["LIVE"][0] = True
                strat._kr_warm_done()
            strat._process(bar, False)
        self.ns["LIVE"][0] = False


def hour_bars(first_hour: int, count: int, *, origin: int = MIDNIGHT) -> list[Any]:
    """
    Closed 1-HOUR bars built from the same minute candles (hour h = minutes 60h .. 60h + 59): exactly what
    the exchange's own 1-hour klines would be for that stream.
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str("BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL")
    out = []
    for h in range(first_hour, first_hour + count):
        mins = [candle(h * 60 + j) for j in range(60)]
        ts = origin + (h + 1) * HOUR
        out.append(
            Bar(
                bar_type,
                Price(mins[0][0], 2),
                Price(max(m[1] for m in mins), 2),
                Price(min(m[2] for m in mins), 2),
                Price(mins[-1][3], 2),
                Quantity(sum(m[4] for m in mins), 3),
                ts,
                ts,
            )
        )
    return out
