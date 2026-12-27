"""
Patch D45a (compiler v28) on the real NautilusTrader BacktestEngine and on direct calls: the runtime of a
strategy with supplementary coins (Market bars blocks).

Engine runs (a main instrument and data-only instruments; the generated module is the `feeds_probe`,
`feeds_acceptance` golden):

* every block sees exactly the candles of ITS OWN feed, held for the trigger evaluation, and nothing that
  closed after the evaluation (compared with an independent reference built from the raw bars);
* the same-instant rule: the feed bar delivered BEFORE and AFTER the main bar of the same close time, and
  with a hole in the feed, give the same block outputs at every evaluation; a feed bar later than the
  deadline is applied on arrival, counted as late, and only the following evaluations see it;
* the traded coin's own state (bar count, last close / ts, cooldown, evaluations, telemetry) is never touched
  by a feed bar;
* the history contract: the merged replay and the state at the first evaluation after a history that has
  exactly the size the strategy asked for equals an uninterrupted run, at several start offsets, for every
  feed and timeframe; what happens without a history; Kronos windows and the Rolling profile of another coin.

Direct calls (a stand-in for `self` around the generated methods) pin the parts the engine cannot produce:
main bars never overtaking each other, the alert, mark-price exits during a deferral, the merge order, the
validation of the payload, the unknown series and the cost of `on_bar`.
"""

from __future__ import annotations

import inspect
import re
import time
import types
import unittest
from decimal import Decimal
from typing import Any

from platform_worker import fixtures
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import GOLDEN
from .vp_oracle import Oracle

NS = 1_000_000_000
MIN = 60 * NS
HOUR = 60 * MIN
START = fixtures.T0_NS // HOUR * HOUR  # the hour the data starts on (open of the first bar)


# ---- fixtures -------------------------------------------------------------------------------------
def make_inst(symbol: str, tick: str = "0.10") -> Any:
    from nautilus_trader.model import (
        CryptoPerpetual,
        Currency,
        InstrumentId,
        Money,
        Price,
        Quantity,
        Symbol,
    )

    usdt = Currency.from_str("USDT")
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{symbol}-LINEAR.BYBIT"),
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str("BTC"),
        quote_currency=usdt,
        settlement_currency=usdt,
        is_inverse=False,
        price_precision=2,
        size_precision=3,
        price_increment=Price.from_str(tick),
        size_increment=Quantity.from_str("0.001"),
        ts_event=0,
        ts_init=0,
        multiplier=Quantity.from_int(1),
        lot_size=Quantity.from_str("0.001"),
        max_quantity=Quantity.from_str("1500.000"),
        min_quantity=Quantity.from_str("0.001"),
        min_notional=Money.from_str("5.00000000 USDT"),
        max_price=Price.from_str("1999999.80"),
        min_price=Price.from_str("0.01"),
        margin_init=Decimal("0.1"),
        margin_maint=Decimal("0.1"),
    )


def series(inst: Any, count: int, interval: str, seed: int, start: int = START) -> list[Any]:
    return fixtures.make_bars(inst, count, interval=interval, start_ns=start, seed=seed)


def delayed(bar: Any, ns: int) -> Any:
    """
    The same bar, delivered `ns` later than its close (ts_init is when the engine hands it over).
    """
    from nautilus_trader.model import Bar

    return Bar(
        bar.bar_type,
        bar.open,
        bar.high,
        bar.low,
        bar.close,
        bar.volume,
        bar.ts_event,
        bar.ts_event + ns,
    )


def build_engine(instruments: list[Any]) -> Any:
    from nautilus_trader.backtest import BacktestEngine
    from nautilus_trader.common import LoggerConfig, LogLevel
    from nautilus_trader.config import BacktestEngineConfig
    from nautilus_trader.execution import DefaultFillModel, MakerTakerFeeModel
    from nautilus_trader.model import AccountType, Money, OmsType, TraderId, Venue

    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId.from_str("BACKTESTER-001"),
            logging=LoggerConfig(stdout_level=LogLevel.ERROR, is_colored=False),
        )
    )
    currency = instruments[0].quote_currency
    engine.add_venue(
        venue=Venue("BYBIT"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        starting_balances=[Money.from_decimal(Decimal(10000), currency)],
        base_currency=currency,
        default_leverage=Decimal(1),
        fee_model=MakerTakerFeeModel(maker_rate=Decimal("0.0002"), taker_rate=Decimal("0.00055")),
        fill_model=DefaultFillModel(prob_fill_on_limit=1.0, prob_slippage=0.0, random_seed=42),
    )
    for inst in instruments:  # a data-only instrument needs no orders, only to be added
        engine.add_instrument(inst)
    return engine


def code_of(name: str) -> str:
    return (GOLDEN / f"{name}.py").read_text()


def node_indices(code: str) -> dict[str, int]:
    """
    node id -> its position in the module (`o<N>_...`), read from the `# node <type>: <id>` comments.
    """
    out: dict[str, int] = {}
    pending = None
    for line in code.split("\n"):
        m = re.match(r"\s*# node (\w+): (\w+)\s*$", line)
        if m:
            pending = m.group(2)
            continue
        if pending:
            m2 = re.search(r"\bo(\d+)_\w+", line)
            if m2:
                out.setdefault(pending, int(m2.group(1)))
                pending = None
    return out


# ---- independent references (they share no code with the generated runtime) ---------------------------
def visible_candles(rows: list[tuple[int, float]], step: int, base: int, upto: int) -> list[float]:
    """
    The closes of the candles of `step` ns that are visible after the base bars closing at or before `upto`:
    a candle is visible when its last base bar closes, or (a hole at the end) when the next candle's first
    base bar arrives. `rows` = (close time, close).
    """
    out: list[float] = []
    cur: tuple[int, float] | None = None
    for ts, close in rows:
        if ts > upto:
            break
        bucket = (ts - base) // step
        if cur is not None and cur[0] != bucket:
            out.append(cur[1])
            cur = None
        cur = (bucket, close)
        if ts == (bucket + 1) * step:
            out.append(close)
            cur = None
    return out


def sma(values: list[float], n: int) -> float | None:
    return sum(values[-n:]) / n if len(values) >= n else None


def rows_of(bars: list[Any]) -> list[tuple[int, float]]:
    return [(int(b.ts_event), float(b.close)) for b in bars]


def close_to(a: float | None, b: float | None, tol: float = 1e-6) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= tol * max(1.0, abs(b))


# ---- the engine rig ---------------------------------------------------------------------------------
class Result:
    def __init__(self, strategy: Any, evals: list[dict[str, Any]], module: Any) -> None:
        self.strategy = strategy
        self.evals = evals
        self.module = module

    def at(self, ts: int) -> dict[str, Any]:
        return next(x for x in self.evals if x["ts"] == ts)


class Rig:
    """
    SOL (traded, tick 0.01), BTC and ETH (data only). `probe` names the held values read at every
    evaluation: (node id, port).
    """

    def __init__(self, golden: str = "feeds_probe") -> None:
        self.golden = golden
        self.code = code_of(golden)
        self.sol = make_inst("SOLUSDT", "0.01")
        self.btc = make_inst("BTCUSDT", "0.10")
        self.eth = make_inst("ETHUSDT", "0.10")

    def run(
        self,
        main: list[Any],
        feeds: list[list[Any]],
        *,
        order: str = "feeds_first",
        options: dict[str, Any] | None = None,
        probe: list[tuple[str, str]] | None = None,
        payload: dict[str, Any] | None = None,
        on_start: Any = None,
        telemetry_spy: bool = False,
        end_pad_ns: int = 0,
        instruments: list[Any] | None = None,
        constants: dict[str, Any] | None = None,
    ) -> Result:
        module = load_strategy_module(self.code)
        for key, value in (constants or {}).items():
            setattr(module, key, value)  # e.g. a module constant a test must not wait for
        cls = module.GraphStrategy
        index = node_indices(self.code)
        attrs = [f"_f{index[nid]}_{port}" for nid, port in (probe or [])]
        evals: list[dict[str, Any]] = []
        original = cls._evaluate

        def spy(this: Any, bar: Any, trade: bool) -> None:
            evals.append(
                {
                    "ts": int(bar.ts_event),
                    "trade": trade,
                    "bar_type": str(getattr(bar, "bar_type", "aggregated")),
                    "vals": [getattr(this, a, "MISSING") for a in attrs],
                    "ready": all(i.initialized for i in this._indicators),
                    "bar_count": this._bar_count,
                }
            )
            original(this, bar, trade)

        cls._evaluate = spy
        original_start = cls.on_start
        if on_start is not None:
            hook = on_start

            def start(this: Any) -> None:
                original_start(this)
                hook(this)

            cls.on_start = start
        if (options or {}).get("request_warmup"):
            cls.request_bars = lambda this, *a, **k: None  # the history is handed over by the test
        tele: list[str] = []
        if telemetry_spy:
            cls._tele_bar = lambda this, bar, *a, **k: tele.append(str(bar.bar_type))
        try:
            engine = build_engine(instruments or [self.sol, self.btc, self.eth])
            datasets = [("main", main), *[(f"feed{k}", f) for k, f in enumerate(feeds)]]
            if order == "feeds_first":
                datasets = [*datasets[1:], datasets[0]]
            for _name, data in datasets:
                if data:
                    engine.add_data(data)
            strategy = module.create_strategy(
                str(self.sol.id),
                str(main[0].bar_type) if main else module.BAR_TYPE,
                {
                    "enable_orders": False,
                    **({"telemetry": True} if telemetry_spy else {}),
                    **(options or {}),
                },
            )
            if payload is not None:
                strategy.feeds_set(payload)
            engine.add_strategy(strategy)
            if end_pad_ns:  # let the alert of a kept last bar fire before the run ends
                engine.run(end=int(main[-1].ts_init) + end_pad_ns)
            else:
                engine.run()
            result = Result(strategy, evals, module)
            result.state = str(strategy.state())  # type: ignore[attr-defined]
            result.tele = tele  # type: ignore[attr-defined]
            engine.dispose()
            return result
        finally:
            cls._evaluate = original
            cls.on_start = original_start


def probe_ports() -> list[tuple[str, str]]:
    return [("sma_b1", "value"), ("sma_b5", "value"), ("sma_e", "value"), ("mix2", "value")]


def expected_probe(btc: list[Any], eth: list[Any], ts: int) -> list[float | None]:
    """
    What the four held values must be at the evaluation closing at `ts`: SMA(3) of BTC's 1-minute and
    5-minute candles, SMA(3) of ETH's 5-minute candles (the third entry), and the EMA(4) of BTC's
    5-minute candles as 'has a value' (its exact number is not what this checks).
    """
    b1 = [c for _t, c in rows_of(btc) if _t <= ts]
    b5 = visible_candles(rows_of(btc), 5 * MIN, MIN, ts)
    e5 = [c for _t, c in rows_of(eth) if _t <= ts]
    return [sma(b1, 3), sma(b5, 3), sma(e5, 3), None if len(b5) < 4 else 1.0]


def compare_probe(
    test: unittest.TestCase, got: list[Any], want: list[float | None], ts: int
) -> None:
    for k, (g, w) in enumerate(zip(got[:3], want[:3], strict=True)):
        test.assertTrue(close_to(g, w), f"value {k} at {ts}: {g} != {w}")
    test.assertEqual(got[3] is None, want[3] is None, f"the EMA value at {ts}")


N = 360  # minutes of data
SEED_SOL, SEED_BTC, SEED_ETH = 3, 5, 9


class Data:
    def __init__(self, rig: Rig, n: int = N) -> None:
        self.main = series(rig.sol, n, "1-MINUTE", SEED_SOL)
        self.btc = series(rig.btc, n, "1-MINUTE", SEED_BTC)
        self.eth = series(rig.eth, n // 5, "5-MINUTE", SEED_ETH)


# ---- engine tests ---------------------------------------------------------------------------------
class TestOwnCandlesAndNoLookAhead(unittest.TestCase):
    def test_every_block_sees_exactly_its_own_feeds_candles_at_every_evaluation(self) -> None:
        rig = Rig()
        d = Data(rig)
        run = rig.run(d.main, [d.btc, d.eth], probe=probe_ports())
        trade_evals = [x for x in run.evals if x["trade"]]
        self.assertEqual(len(trade_evals), len(d.main))
        for x in trade_evals:
            compare_probe(self, x["vals"], expected_probe(d.btc, d.eth, x["ts"]), x["ts"])
        # a value is held, not recomputed: the 5-minute values only change at 5-minute boundaries
        b5 = [x["vals"][1] for x in trade_evals]
        changes = [i for i in range(1, len(b5)) if b5[i] != b5[i - 1]]
        for i in changes:
            self.assertEqual(trade_evals[i]["ts"] % (5 * MIN), 0)
        self.assertGreater(len(changes), 20)
        self.assertEqual(run.strategy.feed_status()["late"], {1: 0, 2: 0})

    def test_a_value_never_depends_on_a_candle_that_closed_after_it(self) -> None:
        rig = Rig()
        d = Data(rig)
        full = rig.run(d.main, [d.btc, d.eth], probe=probe_ports())
        cut = 200  # the data after minute 200 does not exist in the second run
        short = rig.run(d.main[:cut], [d.btc[:cut], d.eth[: cut // 5]], probe=probe_ports())
        a = [x for x in full.evals if x["trade"]][:cut]
        b = [x for x in short.evals if x["trade"]]
        self.assertEqual(len(b), cut)
        for x, y in zip(a, b, strict=True):
            self.assertEqual(x["ts"], y["ts"])
            self.assertEqual(x["vals"], y["vals"])

    def test_the_evaluations_are_the_traded_coins_bars_only(self) -> None:
        rig = Rig()
        d = Data(rig)
        run = rig.run(d.main, [d.btc, d.eth], probe=probe_ports())
        main_type = str(d.main[0].bar_type)
        self.assertEqual({x["bar_type"] for x in run.evals}, {main_type})
        self.assertEqual(len(run.evals), len(d.main))


class TestSameInstant(unittest.TestCase):
    def runs(self, d: Data, rig: Rig, feeds: list[list[Any]]) -> tuple[Result, Result]:
        first = rig.run(d.main, feeds, order="feeds_first", probe=probe_ports())
        second = rig.run(d.main, feeds, order="main_first", probe=probe_ports())
        return first, second

    def test_the_delivery_order_of_the_same_instant_changes_nothing(self) -> None:
        rig = Rig()
        d = Data(rig)
        first, second = self.runs(d, rig, [d.btc, d.eth])
        self.assertEqual([x["vals"] for x in first.evals], [x["vals"] for x in second.evals])
        self.assertEqual([x["ts"] for x in first.evals], [x["ts"] for x in second.evals])
        f1, f2 = first.strategy.feed_status(), second.strategy.feed_status()
        self.assertEqual(f1["deferred"], 0)  # the feeds arrived first: nothing to wait for
        self.assertGreater(f2["deferred"], 300)  # the main bar came first: kept until the feed bar
        self.assertEqual((f1["timeouts"], f2["timeouts"]), (0, 0))  # ... and never until the alert
        for x in second.evals:
            compare_probe(self, x["vals"], expected_probe(d.btc, d.eth, x["ts"]), x["ts"])

    def test_a_hole_in_a_feed_costs_the_wait_and_changes_no_value(self) -> None:
        rig = Rig()
        d = Data(rig)
        # minute 100 (a plain minute) and minute 125 (the end of a 5-minute candle) are missing from BTC
        holed = [b for k, b in enumerate(d.btc) if k not in (99, 124)]
        first, second = self.runs(d, rig, [holed, d.eth])
        self.assertEqual([x["vals"] for x in first.evals], [x["vals"] for x in second.evals])
        for run in (first, second):
            self.assertEqual(len(run.evals), len(d.main))  # every main bar was evaluated
            for x in run.evals:
                compare_probe(self, x["vals"], expected_probe(holed, d.eth, x["ts"]), x["ts"])
            self.assertEqual(run.strategy.feed_status()["timeouts"], 2)  # the alert fired twice
            self.assertEqual(run.strategy.feed_status()["late"], {1: 0, 2: 0})

    def test_a_feed_bar_after_the_deadline_is_applied_on_arrival_and_counted_late(self) -> None:
        rig = Rig()
        d = Data(rig)
        k = 150  # the BTC bar closing at minute 151 reaches the strategy 5 s after it closed
        late_bar = d.btc[k]
        btc = [*d.btc[:k], delayed(late_bar, 5 * NS), *d.btc[k + 1 :]]
        for order in ("feeds_first", "main_first"):
            run = rig.run(d.main, [btc, d.eth], order=order, probe=probe_ports())
            ts = int(late_bar.ts_event)
            status = run.strategy.feed_status()
            self.assertEqual(status["late"], {1: 1, 2: 0}, order)
            self.assertEqual(status["timeouts"], 1, order)
            seen = {x["ts"]: x for x in run.evals}
            without = [b for b in d.btc if int(b.ts_event) != ts]
            # the evaluation of that instant did not have the bar (the main bar was not held longer)
            compare_probe(self, seen[ts]["vals"], expected_probe(without, d.eth, ts), ts)
            # the next evaluations did
            for later in (ts + MIN, ts + 2 * MIN, ts + 10 * MIN):
                compare_probe(self, seen[later]["vals"], expected_probe(d.btc, d.eth, later), later)
            for before in (ts - MIN, ts - 7 * MIN):
                compare_probe(
                    self, seen[before]["vals"], expected_probe(d.btc, d.eth, before), before
                )

    def test_without_any_feed_bar_the_main_bars_still_run_after_the_wait(self) -> None:
        rig = Rig()
        d = Data(rig, 60)
        run = rig.run(d.main, [], probe=probe_ports(), end_pad_ns=3 * NS)
        self.assertEqual(len(run.evals), 60)
        self.assertEqual(run.strategy.feed_status()["timeouts"], 60)
        self.assertTrue(all(x["vals"] == [None, None, None, None] for x in run.evals))


class TestTradedCoinStateIsUntouched(unittest.TestCase):
    def test_feed_bars_alone_change_nothing_of_the_traded_coin(self) -> None:
        rig = Rig()
        d = Data(rig, 120)
        seen: dict[str, Any] = {}

        def after_start(this: Any) -> None:
            this._cooldown_left = 7
            seen["cd"] = this._cooldown_left

        run = rig.run(
            [], [d.btc, d.eth], on_start=after_start, telemetry_spy=True, probe=probe_ports()
        )
        s = run.strategy
        self.assertEqual(run.evals, [])  # the evaluation never ran
        self.assertEqual((s._bar_count, s._last_ts, s._last_close, s._entry_ts), (0, 0, 0.0, 0))
        self.assertEqual(s._cooldown_left, 7)
        self.assertEqual(s._exit_wait, 0)
        self.assertEqual(s._eval_ts, 0)
        self.assertEqual(s._main_done_ts, 0)
        self.assertEqual(run.tele, [])  # type: ignore[attr-defined]
        self.assertEqual(s.skip_stats, {})
        # while the feeds' own state advanced
        self.assertEqual(s._fd_last[1], int(d.btc[-1].ts_event))
        self.assertEqual(s._fd_last[2], int(d.eth[-1].ts_event))

    def test_with_main_bars_the_state_is_the_main_coins_alone(self) -> None:
        rig = Rig()
        d = Data(rig, 120)
        run = rig.run(d.main, [d.btc, d.eth], telemetry_spy=True, probe=probe_ports())
        s = run.strategy
        self.assertEqual(s._bar_count, len(d.main))
        self.assertEqual(s._last_ts, int(d.main[-1].ts_event))
        self.assertEqual(s._last_close, float(d.main[-1].close))
        self.assertEqual(s._main_done_ts, int(d.main[-1].ts_event))
        self.assertEqual(set(run.tele), {str(d.main[0].bar_type)})  # type: ignore[attr-defined]
        self.assertNotEqual(float(d.main[-1].close), float(d.btc[-1].close))

    def test_the_cooldown_counts_main_bars_only(self) -> None:
        rig = Rig()
        d = Data(rig, 60)

        def set_cd(this: Any) -> None:
            this._cooldown_left = 40

        run = rig.run(d.main, [d.btc, d.eth], on_start=set_cd, probe=probe_ports())
        self.assertEqual(
            run.strategy._cooldown_left, 0
        )  # 40 main bars of 60, never one per feed bar
        run2 = rig.run(d.main[:20], [d.btc, d.eth], on_start=set_cd, probe=probe_ports())
        self.assertEqual(
            run2.strategy._cooldown_left, 20
        )  # 20 main bars (the feeds had 20 + 4 bars)


class TestTheHistoryContract(unittest.TestCase):
    def payload(self, rig: Rig, run_module: Any, d: Data, first_live: int) -> dict[str, Any]:
        """
        The payload the runner / node would build from `feeds_plan`: per feed the last `bars` base bars that
        closed at or before the cut.
        """
        strategy_for_plan = run_module.create_strategy(
            str(rig.sol.id), run_module.BAR_TYPE, {"enable_orders": False}
        )
        plan = strategy_for_plan.feeds_plan(int(d.main[first_live].ts_event) - MIN)
        sources = {1: d.btc, 2: d.eth}
        out: dict[str, Any] = {}
        for f in plan["feeds"]:
            rows = [
                [
                    int(b.ts_event),
                    float(b.open),
                    float(b.high),
                    float(b.low),
                    float(b.close),
                    float(b.volume),
                ]
                for b in sources[f["feed"]]
                if int(b.ts_event) <= f["cut_ns"]
            ][-f["bars"] :]
            out[str(f["feed"])] = {"cut_ns": f["cut_ns"], "bars": rows}
        return {"feeds": out}

    def run_from(self, rig: Rig, d: Data, k: int, exact: bool = True) -> Result:
        """
        A run that starts at main bar `k`: the history (main: exactly WARMUP_BARS bars; feeds: exactly what
        `feeds_plan` asked) is handed over first; only data after it is delivered by the engine.
        """
        module = load_strategy_module(rig.code)
        payload = self.payload(rig, module, d, k)
        warm = module.WARMUP_BARS + (0 if exact else 50)
        history = d.main[max(0, k - warm) : k]
        cut = {int(f["cut_ns"]) for f in payload["feeds"].values()}
        btc_live = [b for b in d.btc if int(b.ts_event) > int(payload["feeds"]["1"]["cut_ns"])]
        eth_live = [b for b in d.eth if int(b.ts_event) > int(payload["feeds"]["2"]["cut_ns"])]
        self.assertTrue(cut)

        def hand_over(this: Any) -> None:
            this.on_historical_bars(history)

        return rig.run(
            d.main[k:],
            [btc_live, eth_live],
            options={"request_warmup": True},
            probe=probe_ports(),
            payload=payload,
            on_start=hand_over,
        )

    def test_the_plan_is_pure_and_shaped_as_documented(self) -> None:
        rig = Rig("feeds_acceptance")
        module = load_strategy_module(rig.code)
        strategy = module.create_strategy(module.INSTRUMENT_ID, module.BAR_TYPE, {})
        ref = START + 1000 * MIN + 17 * NS
        plan = strategy.feeds_plan(ref)
        self.assertEqual(plan, strategy.feeds_plan(ref))
        self.assertEqual(set(plan), {"feeds", "span_ns", "main_bars", "from_ns"})
        (feed,) = plan["feeds"]
        self.assertEqual(
            set(feed), {"feed", "instrument_id", "bar_type", "base_ns", "need", "bars", "cut_ns"}
        )
        self.assertEqual(feed["instrument_id"], "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(feed["bar_type"], "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(feed["base_ns"], MIN)
        self.assertEqual(feed["need"], 1079)  # the figure pinned by the compiler test
        self.assertEqual(feed["bars"], 1081)  # + FEED_MARGIN
        self.assertEqual(feed["cut_ns"], ref // MIN * MIN)
        self.assertEqual(plan["span_ns"], 1019 * MIN)
        self.assertEqual(plan["main_bars"], 1019)
        self.assertEqual(plan["from_ns"], feed["cut_ns"] - 1081 * MIN)
        self.assertEqual(module.FEEDS[0][0:3], (1, feed["instrument_id"], feed["bar_type"]))

    def test_the_state_at_the_first_evaluation_equals_an_uninterrupted_run(self) -> None:
        rig = Rig()
        d = Data(rig, 360)
        whole = rig.run(d.main, [d.btc, d.eth], probe=probe_ports())
        want = {x["ts"]: x for x in whole.evals}
        # offsets inside and across 5-minute candles (a history that starts inside a candle)
        for k in (60, 61, 62, 63, 64, 97, 143, 200, 201):
            part = self.run_from(rig, d, k)
            live = [x for x in part.evals if x["trade"]]
            self.assertEqual(len(live), len(d.main) - k, k)
            self.assertEqual(live[0]["ts"], int(d.main[k].ts_event), k)
            for x in live[:12]:
                ref = want[x["ts"]]
                self.assertTrue(x["ready"], f"indicators ready at the first evaluation (start {k})")
                for j in range(3):  # the windowed blocks are exact
                    self.assertTrue(
                        close_to(x["vals"][j], ref["vals"][j]),
                        (k, x["ts"], j, x["vals"], ref["vals"]),
                    )
                self.assertEqual(x["vals"][3] is None, ref["vals"][3] is None, (k, x["ts"]))
                self.assertIsNotNone(
                    x["vals"][0]
                )  # a feed value exists from the very first evaluation
                self.assertIsNotNone(x["vals"][1])
                self.assertIsNotNone(x["vals"][2])
            self.assertIsNotNone(
                live[0]["vals"][3], f"EMA has a value at the first evaluation ({k})"
            )

    def test_one_bar_less_than_asked_is_not_enough_for_the_slowest_block(self) -> None:
        # the figures are not slack: 3 BTC bars fewer than the need leave the 5-minute EMA without a value
        rig = Rig()
        d = Data(rig, 360)
        k = 200
        module = load_strategy_module(rig.code)
        payload = self.payload(rig, module, d, k)
        rows = payload["feeds"]["1"]["bars"]
        payload["feeds"]["1"]["bars"] = rows[-18:]  # 3 whole candles: the EMA(4) cannot be ready
        history = d.main[k - module.WARMUP_BARS : k]
        btc_live = [b for b in d.btc if int(b.ts_event) > payload["feeds"]["1"]["cut_ns"]]
        eth_live = [b for b in d.eth if int(b.ts_event) > payload["feeds"]["2"]["cut_ns"]]
        run = rig.run(
            d.main[k:],
            [btc_live, eth_live],
            options={"request_warmup": True},
            probe=probe_ports(),
            payload=payload,
            on_start=lambda this: this.on_historical_bars(history),
        )
        live = [x for x in run.evals if x["trade"]]
        self.assertIsNone(live[0]["vals"][3])

    def test_live_bars_before_the_history_are_held_and_applied_in_order(self) -> None:
        rig = Rig()
        d = Data(rig, 200)
        k = 100
        module = load_strategy_module(rig.code)
        payload = self.payload(rig, module, d, k)
        history = d.main[k - module.WARMUP_BARS : k]
        btc_live = [b for b in d.btc if int(b.ts_event) > payload["feeds"]["1"]["cut_ns"]]
        eth_live = [b for b in d.eth if int(b.ts_event) > payload["feeds"]["2"]["cut_ns"]]
        seen: dict[str, Any] = {}
        whole = rig.run(d.main, [d.btc, d.eth], probe=probe_ports())
        want = {x["ts"]: x for x in whole.evals}

        def late_history(this: Any) -> None:
            # nothing handed over in on_start: the engine delivers bars first, the history comes at the end
            seen["wait"] = this._fd_wait

        run = rig.run(
            d.main[k : k + 5],
            [btc_live[:5], eth_live[:1]],
            options={"request_warmup": True},
            probe=probe_ports(),
            payload=payload,
            on_start=late_history,
            constants={
                "FEED_HISTORY_WAIT_NS": 10**15
            },  # this test is about the hold, not the deadline
        )
        # the history call never came: the five main bars and the feed bars were only held
        self.assertTrue(seen["wait"])
        self.assertEqual(run.evals, [])
        self.assertEqual(run.strategy.feed_status()["held"], 5 + 5 + 1)
        # now the history arrives: everything held is applied in order and gives the uninterrupted run's values
        s = run.strategy
        s.on_historical_bars(history)
        self.assertEqual(s.feed_status()["held"], 0)
        self.assertFalse(s._fd_wait)
        self.assertEqual(s._bar_count, len(history) + 5)  # the history, then the five held bars
        last = int(d.main[k + 4].ts_event)
        self.assertEqual((s._last_ts, s._main_done_ts), (last, last))
        self.assertEqual(s._fd_last[1], int(btc_live[4].ts_event))
        self.assertEqual(s._fd_last[2], int(eth_live[0].ts_event))
        index = node_indices(rig.code)
        got = [getattr(s, f"_f{index[nid]}_{port}") for nid, port in probe_ports()]
        compare_probe(self, got, expected_probe(d.btc, d.eth, last), last)
        ref = want[last][
            "vals"
        ]  # ... and it is what the uninterrupted run holds at that evaluation
        for j in range(3):
            self.assertTrue(close_to(got[j], ref[j]), j)

    def test_without_a_handed_over_history_a_live_start_stops_and_a_backtest_runs(self) -> None:
        rig = Rig()
        d = Data(rig, 120)
        live = rig.run(
            d.main, [d.btc, d.eth], options={"request_warmup": True}, probe=probe_ports()
        )
        self.assertEqual(
            live.evals, []
        )  # on_start refused: nothing was subscribed, nothing was processed
        self.assertEqual(live.strategy._bar_count, 0)
        # the refusal really stops the strategy (on_stop completes, no timer-callback exception)
        self.assertIn("STOPPED", live.state)  # type: ignore[attr-defined]
        cold = rig.run(d.main, [d.btc, d.eth], probe=probe_ports())
        self.assertEqual(len(cold.evals), 120)
        self.assertEqual(
            cold.evals[0]["vals"], [None, None, None, None]
        )  # blocks fill from this run's bars
        self.assertFalse(cold.evals[0]["ready"])
        last = cold.evals[-1]
        compare_probe(self, last["vals"], expected_probe(d.btc, d.eth, last["ts"]), last["ts"])

    def test_a_backtest_history_before_the_first_bar_gives_values_from_the_first_evaluation(
        self,
    ) -> None:
        rig = Rig()
        d = Data(rig, 200)
        module = load_strategy_module(rig.code)
        k = 100
        payload = self.payload(rig, module, d, k)
        btc_live = [b for b in d.btc if int(b.ts_event) > payload["feeds"]["1"]["cut_ns"]]
        eth_live = [b for b in d.eth if int(b.ts_event) > payload["feeds"]["2"]["cut_ns"]]
        run = rig.run(d.main[k:], [btc_live, eth_live], probe=probe_ports(), payload=payload)
        first = run.evals[0]
        self.assertIsNotNone(first["vals"][0])
        self.assertIsNotNone(first["vals"][1])
        self.assertIsNotNone(first["vals"][2])
        compare_probe(self, first["vals"], expected_probe(d.btc, d.eth, first["ts"]), first["ts"])


class TestAcceptanceGraphOnTheEngine(unittest.TestCase):
    N = 26 * 60

    def test_the_kronos_window_and_the_rolling_profile_are_built_from_the_other_coins_hours(
        self,
    ) -> None:
        rig = Rig("feeds_acceptance")
        sol = series(rig.sol, self.N, "1-MINUTE", 3)
        btc = series(rig.btc, self.N, "1-MINUTE", 5)
        run = rig.run(sol, [btc], options={"request_warmup": False})
        s = run.strategy
        module = run.module
        (index,) = module.KRONOS  # the one Kronos block
        window = s._kr_win[index]
        self.assertEqual(len(window), 16)
        hours = []
        for h in range(self.N // 60):
            chunk = btc[h * 60 : (h + 1) * 60]
            hours.append(
                (
                    START + h * HOUR,
                    float(chunk[0].open),
                    max(float(b.high) for b in chunk),
                    min(float(b.low) for b in chunk),
                    float(chunk[-1].close),
                    sum(float(b.volume) for b in chunk),
                )
            )
        want = hours[-16:]
        for got, ref in zip(window, want, strict=True):
            self.assertEqual(got[0], ref[0])
            for g, r in zip(got[1:], ref[1:], strict=True):
                self.assertAlmostEqual(g, r, places=6)
        # the traded coin's own prices are not what it holds
        self.assertNotAlmostEqual(window[-1][4], float(sol[-1].close), places=2)
        # the Rolling profile: BTC's tick (0.10, SOL's is 0.01), the 1-hour candle length, and the oracle's numbers
        vp = next(getattr(s, name) for name in dir(s) if re.fullmatch(r"_vp\d+", name))
        self.assertEqual(Decimal(str(round(vp.tick, 2))), Decimal("0.1"))
        self.assertEqual(vp.interval_ns, HOUR)
        oracle = Oracle(
            mode="rolling", bin_ticks=10, tick="0.1", digits=2, window=5, interval_s=3600
        )
        for h in hours:
            chunk = btc[(h[0] - START) // HOUR * 60 : (h[0] - START) // HOUR * 60 + 60]
            oracle.feed_bar(h[0] + HOUR, h[2], h[3], h[4], h[5])
        got = vp.result(hours[-1][4])
        want_profile = oracle.result(hours[-1][4])
        self.assertIsNotNone(got)
        for g, w in zip(got, want_profile, strict=True):
            self.assertAlmostEqual(g, w, places=6)
        self.assertEqual(s.feed_status()["late"], {1: 0})
        self.assertEqual(s._bar_count, self.N)


# ---- direct calls ---------------------------------------------------------------------------------------
class FakeClock:
    def __init__(self, now: int = 0) -> None:
        self.now = now
        self.alerts: dict[str, tuple[int, Any]] = {}
        self.cancelled: list[str] = []

    def timestamp_ns(self) -> int:
        return self.now

    def set_time_alert_ns(self, name: str, ts: int, callback: Any) -> None:
        self.alerts[name] = (ts, callback)

    def cancel_timer(self, name: str) -> None:
        if name not in self.alerts:
            raise KeyError(name)
        del self.alerts[name]
        self.cancelled.append(name)

    def fire(self, name: str) -> None:
        ts, callback = self.alerts.pop(name)
        self.now = max(self.now, ts)
        callback(types.SimpleNamespace(name=name))


class FakeLog:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def __getattr__(self, level: str) -> Any:
        return lambda text, *a, **k: self.lines.append((level, str(text)))


class Fake:
    """
    A stand-in for `self` around the generated methods: the state of a freshly built strategy, a fake clock
    and log, and the class's plain functions bound to it. Methods can be replaced by plain attributes.
    """

    def __init__(self, golden: str = "feeds_probe", request_warmup: bool = False) -> None:
        self.rig = Rig(golden)
        self.module = load_strategy_module(self.rig.code)
        real = self.module.create_strategy(
            self.module.INSTRUMENT_ID, self.module.BAR_TYPE, {"enable_orders": False}
        )
        self.__dict__.update(real.__dict__)
        self._cls = self.module.GraphStrategy
        self.clock = FakeClock(START)
        self.log = FakeLog()
        self.config = types.SimpleNamespace(request_warmup=request_warmup)
        self.ran: list[int] = []
        self._run_main = self._record_main  # type: ignore[method-assign]

    def _record_main(self, bar: Any) -> None:
        self._main_done_ts = int(bar.ts_event)  # what the real `_run_main` does first
        self.ran.append(int(bar.ts_event))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            attr = inspect.getattr_static(self._cls, name)
        except AttributeError:
            raise AttributeError(name) from None
        if isinstance(attr, types.FunctionType):
            return types.MethodType(attr, self)
        raise AttributeError(name)


def bar_at(inst: Any, k: int, interval: str = "1-MINUTE", seed: int = 5) -> Any:
    step = {"1-MINUTE": MIN, "5-MINUTE": 5 * MIN}[interval]
    return fixtures.make_bars(inst, k + 1, interval=interval, start_ns=START, seed=seed)[k], step


class TestDirectCalls(unittest.TestCase):
    def setUp(self) -> None:
        self.f = Fake()
        self.sol, self.btc, self.eth = self.f.rig.sol, self.f.rig.btc, self.f.rig.eth
        self.main = series(self.sol, 20, "1-MINUTE", 3)
        self.feed = series(self.btc, 20, "1-MINUTE", 5)

    def test_main_bars_never_overtake_each_other(self) -> None:
        f = self.f
        f._main_in(
            self.main[0]
        )  # waits for the BTC bar of the same instant (and ETH is on a 5-minute grid)
        self.assertEqual(f.ran, [])
        self.assertIsNotNone(f._pend)
        self.assertEqual(len(f.clock.alerts), 1)
        f._main_in(self.main[1])  # the next main bar flushes the first one first, then waits itself
        self.assertEqual(f.ran, [int(self.main[0].ts_event)])
        self.assertEqual(int(f._pend.ts_event), int(self.main[1].ts_event))
        self.assertEqual(len(f.clock.alerts), 1)  # the old alert was cancelled, a new one set
        self.assertEqual(len(f.clock.cancelled), 1)
        f._feed_in(self.feed[0])  # the first minute's feed bar comes late: counted, applied
        self.assertEqual(f._fd_late[1], 1)
        self.assertEqual(
            f.ran, [int(self.main[0].ts_event)]
        )  # the second bar still waits for ITS minute
        f._feed_in(self.feed[1])
        self.assertEqual(f.ran, [int(self.main[0].ts_event), int(self.main[1].ts_event)])
        self.assertIsNone(f._pend)
        self.assertEqual(f.clock.alerts, {})
        self.assertEqual(f._fd_late[1], 1)
        self.assertEqual((f._fd_deferred, f._fd_timeouts), (2, 0))

    def test_the_alert_runs_the_kept_bar_and_a_stale_alert_does_nothing(self) -> None:
        f = self.f
        f._main_in(self.main[0])
        (name,) = f.clock.alerts
        ts, _callback = f.clock.alerts[name]
        self.assertEqual(ts, START + 0 + f.clock.now - START + 2 * NS)  # now + min(2 s, 60 s / 4)
        self.assertEqual(self.module_const("FEED_SYNC_WAIT_NS"), 2 * NS)
        f._on_sync_alert(f._pend_seq + 7)  # not this deferral's alert
        self.assertEqual(f.ran, [])
        f.clock.fire(name)
        self.assertEqual(f.ran, [int(self.main[0].ts_event)])
        self.assertEqual(f._fd_timeouts, 1)
        self.assertIsNone(f._pend)
        f._on_sync_alert(f._pend_seq)  # a second call finds nothing to run
        self.assertEqual(len(f.ran), 1)

    def module_const(self, name: str) -> Any:
        return getattr(self.f.module, name)

    def test_the_wait_is_a_quarter_of_a_short_main_bar(self) -> None:
        import ast

        for golden in ("feeds_probe", "feeds_two", "feeds_acceptance"):
            text = code_of(golden)
            m = re.search(r"^FEED_SYNC_WAIT_NS = (\d+)", text, re.M)
            assert m
            base = ast.literal_eval(re.search(r"^BASE_INTERVAL_NS = (\d+)", text, re.M).group(1))  # type: ignore[union-attr]
            self.assertEqual(int(m.group(1)), min(2 * NS, base // 4), golden)

    def test_an_already_complete_instant_is_not_deferred(self) -> None:
        f = self.f
        f._feed_in(self.feed[0])
        f._main_in(self.main[0])
        self.assertEqual(f.ran, [int(self.main[0].ts_event)])
        self.assertEqual((f._fd_deferred, f._fd_late[1]), (0, 0))

    def test_the_feed_wait_only_covers_instants_on_the_feeds_grid(self) -> None:
        f = self.f
        f._feed_in(self.feed[0])  # BTC is on a 1-minute grid: caught up to minute 1
        f._feed_in(self.feed[1])
        # ETH's grid is 5 minutes: minutes 2 to 4 do not wait for it, minute 5 does
        for k in (2, 3):
            f._feed_in(self.feed[k])
            f._main_in(self.main[k])
        self.assertEqual(len(f.ran), 2)
        f._feed_in(self.feed[4])
        f._main_in(self.main[4])  # the instant of ETH's first 5-minute bar, not delivered yet
        self.assertEqual(len(f.ran), 2)
        f._feed_in(series(self.eth, 1, "5-MINUTE", 9)[0])
        self.assertEqual(len(f.ran), 3)

    def test_an_unknown_series_is_ignored_and_counted(self) -> None:
        f = self.f
        other = series(make_inst("XRPUSDT"), 1, "1-MINUTE", 1)[0]
        self._cls_on_bar(f, other)
        self._cls_on_bar(f, other)
        self.assertEqual(f._fd_ignored, 2)
        self.assertEqual((f.ran, f._fd_last), ([], {1: 0, 2: 0}))
        # the traded coin's bar goes the main way, a feed's bar the feed way
        self._cls_on_bar(f, self.feed[0])
        self.assertEqual(f._fd_last[1], int(self.feed[0].ts_event))
        self._cls_on_bar(f, self.main[0])
        self.assertEqual(f.ran, [int(self.main[0].ts_event)])

    def _cls_on_bar(self, f: Fake, bar: Any) -> None:
        f._cls.on_bar(f, bar)

    def test_a_mark_price_exit_is_not_deferred_by_a_kept_bar(self) -> None:
        f = self.f
        evaluated: list[float] = []
        f._mark_eval = lambda px: evaluated.append(px)  # type: ignore[method-assign]
        f._main_in(self.main[0])
        self.assertIsNotNone(f._pend)
        f._mk_pending = True
        f._mk_px = 150.5
        f._mk_ts = f.clock.timestamp_ns()
        f._on_mark_timer(types.SimpleNamespace(name="mark-exits"))
        self.assertEqual(evaluated, [150.5])  # judged at once, while the bar is still kept
        self.assertIsNotNone(f._pend)
        self.assertEqual(f.ran, [])

    def test_the_history_is_merged_in_time_order_with_the_feeds_first(self) -> None:
        f = self.f
        order: list[tuple[str, int]] = []
        f._process = lambda bar, trade: order.append(("main", int(bar.ts_event)))  # type: ignore[method-assign]
        f._feed_process = lambda n, bar, live: order.append((f"feed{n}", int(bar.ts_event)))  # type: ignore[method-assign]
        rows = {1: self.feed[:6], 2: series(self.eth, 1, "5-MINUTE", 9)}
        fed = f._feeds_replay(self.main[:8], rows)
        self.assertEqual(fed, 8)
        times = [t for _k, t in order]
        self.assertEqual(times, sorted(times))
        at: dict[int, list[str]] = {}
        for kind, ts in order:
            at.setdefault(ts, []).append(kind)
        self.assertEqual(at[int(self.main[0].ts_event)], ["feed1", "main"])
        self.assertEqual(at[int(self.main[4].ts_event)], ["feed1", "feed2", "main"])
        self.assertEqual(at[int(self.main[7].ts_event)], ["main"])  # no feed bar after minute 6

    def test_bars_that_arrive_before_the_history_are_held_then_applied_in_order(self) -> None:
        f = self.f
        f._fd_wait = True
        applied: list[tuple[str, int]] = []
        real_feed = f._feed_process
        f._run_main = lambda bar: applied.append(("main", int(bar.ts_event)))  # type: ignore[method-assign]

        def feed(n: int, bar: Any, live: bool) -> None:
            applied.append((f"feed{n}", int(bar.ts_event)))
            real_feed(n, bar, live)

        f._feed_process = feed  # type: ignore[method-assign]
        # arrival order: main 2, feed 1, main 1, feed 2 (a feed bar and the main bar of one instant)
        f._cls.on_bar(f, self.main[1])
        f._cls.on_bar(f, self.feed[0])
        f._cls.on_bar(f, self.main[0])
        f._cls.on_bar(f, self.feed[1])
        self.assertEqual(applied, [])
        self.assertEqual(len(f._fd_hold), 4)
        f._feeds_released()
        self.assertFalse(f._fd_wait)
        self.assertEqual(f._fd_hold, [])
        self.assertEqual(
            applied,
            [
                ("feed1", int(self.feed[0].ts_event)),
                ("main", int(self.main[0].ts_event)),
                ("feed1", int(self.feed[1].ts_event)),
                ("main", int(self.main[1].ts_event)),
            ],
        )

    def test_a_flatten_only_start_needs_no_other_coin_and_never_waits(self) -> None:
        f = self.f
        f._flatten_only = (
            True  # "stop and flatten": a position must not stay open for want of a history
        )
        f.config.request_warmup = True
        self.assertTrue(f._feeds_start())  # no payload, no cache lookup, no subscription
        self.assertFalse(f._fd_wait)
        self.assertTrue(f._fd_skip)
        self.assertFalse(f._feeds_missing(int(self.main[0].ts_event)))
        f._main_in(self.main[0])
        self.assertEqual(f.ran, [int(self.main[0].ts_event)])
        self.assertEqual((f._fd_deferred, f.clock.alerts), (0, {}))

    def test_a_live_start_waits_for_the_main_history_only_when_there_is_one(self) -> None:
        for main_history in (True, False):
            f = Fake()
            f.module.FEED_MAIN_HISTORY = main_history  # what a second-candle main coin compiles to
            f.config.request_warmup = True
            known = {str(i.id): i for i in (f.rig.btc, f.rig.eth)}
            f.cache = types.SimpleNamespace(instrument=lambda iid, known=known: known[str(iid)])
            subscribed: list[Any] = []
            f.subscribe_bars = subscribed.append  # type: ignore[method-assign]
            rows = {
                "feeds": {
                    1: {"cut_ns": START, "bars": [[START, 1.0, 2.0, 0.5, 1.5, 10.0]]},
                    2: {"cut_ns": START, "bars": []},
                }
            }
            f.feeds_set(rows)
            replayed: list[int] = []
            f._feed_process = lambda n, bar, live: replayed.append(n)  # type: ignore[method-assign]
            self.assertTrue(f._feeds_start())
            self.assertEqual(len(subscribed), 2)  # both feeds' base series
            self.assertEqual(f._fd_wait, main_history)
            f._feeds_begin()  # the end of on_start
            self.assertEqual(
                replayed, [] if main_history else [1]
            )  # replayed at once without a main history
            self.assertEqual(f._fd_rows is None, not main_history)

    def test_the_hold_is_bounded(self) -> None:
        f = self.f
        f._fd_wait = True
        limit = self.module_const("FEED_HOLD_MAX")
        bars = series(self.btc, 6, "1-MINUTE", 5)
        for _ in range(limit // 6 + 2):
            for b in bars:
                f._hold(0, 1, b)
        self.assertEqual(len(f._fd_hold), limit)
        self.assertGreater(f._fd_hold_dropped, 0)

    def test_the_payload_is_validated(self) -> None:
        f = self.f
        base = int(self.feed[9].ts_event)

        def rows(ts: list[int]) -> list[list[float]]:
            return [[t, 1.0, 2.0, 0.5, 1.5, 10.0] for t in ts]

        good = {
            "feeds": {
                1: {"cut_ns": base, "bars": rows([base - 2 * MIN, base - MIN, base])},
                "2": {"cut_ns": base // (5 * MIN) * 5 * MIN, "bars": rows([])},
            }
        }
        accepted = f._feeds_accept(good)
        self.assertIsNotNone(accepted)
        self.assertEqual([int(b.ts_event) for b in accepted[1]], [base - 2 * MIN, base - MIN, base])
        self.assertTrue(
            any("history bars" in text for _lvl, text in f.log.lines)
        )  # short: warned, accepted
        for bad in (
            None,
            {},
            {"feeds": {}},
            {
                "feeds": {1: {"cut_ns": base + 1, "bars": []}, 2: {"cut_ns": 0, "bars": []}}
            },  # off the grid
            {
                "feeds": {
                    1: {"cut_ns": base, "bars": rows([base, base])},
                    2: {"cut_ns": 0, "bars": []},
                }
            },
            {
                "feeds": {
                    1: {"cut_ns": base, "bars": rows([base - MIN, base + MIN])},
                    2: {"cut_ns": 0, "bars": []},
                }
            },  # after the cut
            {
                "feeds": {
                    1: {"cut_ns": base, "bars": rows([base + 7])},
                    2: {"cut_ns": 0, "bars": []},
                }
            },
            {"feeds": {1: {"cut_ns": base, "bars": []}}},  # feed 2 missing
        ):
            self.assertIsNone(f._feeds_accept(bad), bad)

    def test_the_cost_of_on_bar_is_a_small_bound(self) -> None:
        f = self.f
        feed = series(self.btc, 600, "1-MINUTE", 5)
        main = series(self.sol, 600, "1-MINUTE", 3)
        f._run_main = lambda bar: None  # type: ignore[method-assign]
        costs = []
        for k in range(600):
            t0 = time.perf_counter()
            f._cls.on_bar(f, feed[k])  # the whole feed path: aggregator, blocks, held values
            costs.append(time.perf_counter() - t0)
            t0 = time.perf_counter()
            f._cls.on_bar(f, main[k])  # the traded coin's path with its same-instant check
            costs.append(time.perf_counter() - t0)
        costs.sort()
        self.assertLess(
            costs[int(len(costs) * 0.99)], 0.02
        )  # p99 under 20 ms (the watchdog's is 200 ms)
        self.assertLess(sum(costs) / len(costs), 0.002)
        self.assertEqual(f._fd_ignored, 0)


def history_for(
    rig: Rig, module: Any, d: Data, k: int, sources: dict[int, list[Any]]
) -> dict[str, Any]:
    """
    A payload built strictly from `feeds_plan` (the first live bar's open) from raw bars.
    """
    strategy = module.create_strategy(str(rig.sol.id), module.BAR_TYPE, {"enable_orders": False})
    plan = strategy.feeds_plan(int(d.main[k].ts_event) - MIN)
    out: dict[str, Any] = {}
    for f in plan["feeds"]:
        rows = [
            [
                int(b.ts_event),
                float(b.open),
                float(b.high),
                float(b.low),
                float(b.close),
                float(b.volume),
            ]
            for b in sources[f["feed"]]
            if int(b.ts_event) <= f["cut_ns"]
        ][-f["bars"] :]
        out[str(f["feed"])] = {"cut_ns": f["cut_ns"], "bars": rows}
    return {"feeds": out}


class TestReviewRound1(unittest.TestCase):
    """
    The five blocking findings of the first review: look-ahead when a newer feed bar arrives while a main
    bar is kept (B1), VWAP / OBV on a feed with a handed-over history (B2), a flatten-only start without
    the other coin's instrument (B3), a refused start that really stops (B4), the deadline of the live
    history wait (B5).
    """

    def test_b1_a_feed_bar_newer_than_the_kept_main_bar_never_reaches_it_directly(self) -> None:
        f = Fake()
        main = series(f.rig.sol, 4, "1-MINUTE", 3)
        feed = series(f.rig.btc, 4, "1-MINUTE", 5)
        seen: list[tuple[int, int]] = []
        f._run_main = lambda bar: seen.append((int(bar.ts_event), f._fd_last[1]))  # type: ignore[method-assign]
        f._main_in(main[0])  # kept: the BTC bar of minute 1 is missing (a hole)
        f._feed_in(feed[1])  # the BTC bar of minute 2 arrives while it is kept
        self.assertEqual(
            seen, [(int(main[0].ts_event), 0)]
        )  # evaluated BEFORE the newer bar was applied
        self.assertEqual(f._fd_last[1], int(feed[1].ts_event))
        self.assertEqual(f._fd_timeouts, 1)
        f._main_in(main[1])  # the bar of minute 2 has its feed bar already: no wait
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1][1], int(feed[1].ts_event))

    def test_b1_released_held_bars_are_evaluated_like_a_live_run_with_a_hole(self) -> None:
        rig = Rig()
        d = Data(rig, 200)
        k = 100
        module = load_strategy_module(rig.code)
        hole = int(d.main[k + 1].ts_event)
        btc = [b for b in d.btc if int(b.ts_event) != hole]
        payload = history_for(rig, module, d, k, {1: btc, 2: d.eth})
        history = d.main[k - module.WARMUP_BARS : k]
        btc_live = [b for b in btc if int(b.ts_event) > payload["feeds"]["1"]["cut_ns"]]
        eth_live = [b for b in d.eth if int(b.ts_event) > payload["feeds"]["2"]["cut_ns"]]

        def history_late(
            this: Any,
        ) -> None:  # the history answer comes 10 s after the third live bar
            this.clock.set_time_alert_ns(
                "late-history",
                int(d.main[k + 2].ts_event) + 10 * NS,
                lambda event: this.on_historical_bars(history),
            )

        run = rig.run(
            d.main[k : k + 10],
            [btc_live, eth_live],
            options={"request_warmup": True},
            probe=probe_ports(),
            payload=payload,
            on_start=history_late,
        )
        live = [x for x in run.evals if x["trade"]]
        self.assertEqual([x["ts"] for x in live], [int(b.ts_event) for b in d.main[k : k + 10]])
        for (
            x
        ) in live:  # EVERY evaluation, the held ones included, against the independent reference
            compare_probe(self, x["vals"], expected_probe(btc, d.eth, x["ts"]), x["ts"])
        self.assertEqual(run.strategy.feed_status()["held"], 0)
        self.assertGreaterEqual(run.strategy.feed_status()["timeouts"], 1)

    def test_b5_without_a_history_answer_the_deadline_makes_a_cold_start(self) -> None:
        rig = Rig()
        d = Data(rig, 200)
        k = 100
        module = load_strategy_module(rig.code)
        self.assertEqual(module.FEED_HISTORY_WAIT_NS, 180 * NS)  # max(60 s, 3 x one minute)
        payload = history_for(rig, module, d, k, {1: d.btc, 2: d.eth})
        history = d.main[k - module.WARMUP_BARS : k]
        btc_live = [b for b in d.btc if int(b.ts_event) > payload["feeds"]["1"]["cut_ns"]]
        eth_live = [b for b in d.eth if int(b.ts_event) > payload["feeds"]["2"]["cut_ns"]]
        run = rig.run(
            d.main[k : k + 10],
            [btc_live, eth_live],
            options={"request_warmup": True},  # request_bars is a no-op here: it is never answered
            probe=probe_ports(),
            payload=payload,
        )
        s = run.strategy
        live = [x for x in run.evals if x["trade"]]
        self.assertEqual([x["ts"] for x in live], [int(b.ts_event) for b in d.main[k : k + 10]])
        for x in live:  # held bars applied in order, feeds warm from their own history
            compare_probe(self, x["vals"], expected_probe(d.btc, d.eth, x["ts"]), x["ts"])
        self.assertFalse(s._fd_wait)
        self.assertEqual(s.feed_status()["held"], 0)
        # a late answer changes nothing: its bars are older than the last one processed
        before = (s._bar_count, s._last_ts, s._last_close, s._fd_last[1])
        s.on_historical_bars(history)
        self.assertEqual((s._bar_count, s._last_ts, s._last_close, s._fd_last[1]), before)

    def test_b5_the_alert_is_set_cancelled_and_harmless_when_late(self) -> None:
        f = Fake()
        f.config.request_warmup = True
        known = {str(i.id): i for i in (f.rig.btc, f.rig.eth)}
        f.cache = types.SimpleNamespace(instrument=lambda iid: known[str(iid)])
        f.subscribe_bars = lambda bt: None  # type: ignore[method-assign]
        f.feeds_set({"feeds": {1: {"cut_ns": START, "bars": []}, 2: {"cut_ns": START, "bars": []}}})
        self.assertTrue(f._feeds_start())
        (name,) = f.clock.alerts
        self.assertEqual(name, "feeds-history-deadline")
        self.assertEqual(f.clock.alerts[name][0], START + f.module.FEED_HISTORY_WAIT_NS)
        f._feeds_released()  # the answer came: the alert goes
        self.assertEqual(f.clock.alerts, {})
        self.assertEqual(f.clock.cancelled, ["feeds-history-deadline"])
        lines = len(f.log.lines)
        f._on_history_deadline()  # a stale call does nothing
        self.assertEqual(len(f.log.lines), lines)

    def test_b2_vwap_and_obv_on_a_feed_with_a_history_equal_an_uninterrupted_run(self) -> None:
        rig = Rig("feeds_volume")
        n_bars = 1500  # the data starts 08:00 UTC: the VWAP day changes at minute 960
        main = series(rig.sol, n_bars, "1-MINUTE", 3)
        btc = series(rig.btc, n_bars, "1-MINUTE", 5)
        d = Data.__new__(Data)
        d.main, d.btc, d.eth = main, btc, []
        probe = [("cv", "value"), ("co", "value")]
        whole = rig.run(main, [btc], probe=probe)
        want = {x["ts"]: x for x in whole.evals}
        self.assertTrue(all(isinstance(v, float) for v in whole.evals[-1]["vals"]))
        module = load_strategy_module(rig.code)
        for live_path in (False, True):
            for k in (1100, 1101, 1180):
                payload = history_for(rig, module, d, k, {1: btc})
                history = main[max(0, k - module.WARMUP_BARS) : k]
                btc_live = [b for b in btc if int(b.ts_event) > payload["feeds"]["1"]["cut_ns"]]
                if live_path:
                    run = rig.run(
                        main[k:],
                        [btc_live],
                        options={"request_warmup": True},
                        probe=probe,
                        payload=payload,
                        on_start=lambda this, history=history: this.on_historical_bars(history),
                    )
                else:
                    run = rig.run(main[k:], [btc_live], probe=probe, payload=payload)
                live = [x for x in run.evals if x["trade"]]
                self.assertEqual(len(live), n_bars - k, (live_path, k))
                for x in live[:12]:
                    for g, w in zip(x["vals"], want[x["ts"]]["vals"], strict=True):
                        self.assertTrue(close_to(g, w, 1e-9), (live_path, k, x["ts"], g, w))

    def test_b3_a_flatten_only_start_needs_no_other_coin_in_the_cache(self) -> None:
        rig = Rig("feeds_acceptance")
        main = series(rig.sol, 30, "1-MINUTE", 3)
        module = load_strategy_module(rig.code)
        exits: list[str] = []
        original = module.GraphStrategy._start_exit

        def spy(this: Any, reason: str, price: float, *a: Any, **k: Any) -> None:
            exits.append(reason)
            original(this, reason, price, *a, **k)

        module.GraphStrategy._start_exit = spy
        engine = build_engine([rig.sol])  # the BTC instrument does not exist in this engine
        engine.add_data(main)
        strategy = module.create_strategy(
            str(rig.sol.id),
            str(main[0].bar_type),
            {"enable_orders": False, "request_warmup": True, "flatten_only": True},
        )
        module.GraphStrategy.request_bars = lambda this, *a, **k: None
        engine.add_strategy(strategy)
        engine.run()  # raises when on_start fails
        self.assertTrue(strategy._fd_skip)
        self.assertEqual(strategy._bar_count, 30)
        self.assertIn("flatten (stop requested)", exits)
        self.assertNotIn("STOPPING", str(strategy.state()))

    def test_b4_a_missing_feed_instrument_stops_the_strategy_for_real(self) -> None:
        rig = Rig()
        main = series(rig.sol, 30, "1-MINUTE", 3)
        run = rig.run(main, [], instruments=[rig.sol], probe=probe_ports())
        self.assertEqual(run.evals, [])
        self.assertIn("STOPPED", run.state)  # type: ignore[attr-defined]


class TestKronosOnAnotherCoinsCandles(unittest.TestCase):
    def test_the_usable_time_is_relative_to_the_main_trigger_bar(self) -> None:
        """
        D44's rule with the other coin's 1-hour candle and the traded coin's 1-minute trigger: the forecast
        made at the close M of an hourly candle is usable from the first MAIN trigger bar that opens at or
        after M (`made_open < X`, X the open of the hourly candle that contains the trigger bar's open).
        """
        f = Fake("feeds_acceptance")
        (index,) = f.module.KRONOS
        seen: list[int] = []

        class Hub:
            def get(self, i: int, ref_ns: int) -> None:
                seen.append(ref_ns)

            def problem(self) -> None:
                return None

        f._kr_feed = Hub()
        for eval_ts in (START + HOUR, START + HOUR + MIN, START + 2 * HOUR - MIN, START + 2 * HOUR):
            f._eval_ts = eval_ts
            f._kr_late(index)
        self.assertEqual(seen, [START, START + HOUR, START + HOUR, START + HOUR])
        self.assertEqual(f.module.KRONOS_TF[index], (12, "1-HOUR", HOUR, MIN))
        self.assertEqual(f.module.KRONOS_SRC[index][0], "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(f.kronos_plan()["sources"], f.module.KRONOS_SRC)


if __name__ == "__main__":
    unittest.main()
