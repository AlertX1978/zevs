"""
Patch D46: the parity check. Runs a fixed list of scenarios (long and short, flips, partial closes, cancelled and
denied orders, many fills a trade, no trade, one trade, a position left open, tables cut and chart downsampled,
multi-timeframe, a Kronos table, second candles, leverage, other coins with the block trace) through
`runner.execute` on fixture bars and writes the FULL result document (the block trace included) of each as sorted
JSON, without `meta.elapsed_secs`. Run it with two trees of `platform/worker` and compare the files:

    docker run --rm --network none -v <tree>/platform_worker:/srv/platform_worker:ro -v <out>:/out       -e OPENBLAS_NUM_THREADS=1 ghcr.io/alertx1978/zevs-backtester:1.0.0 python -m platform_worker.parity_check /out [scenario ...]
    python -m platform_worker.parity_check --compare <out-head> <out-tree>   # every file of the first folder

`--compare` is byte-strict. The one thing it normalises: the engine's `cache.position_snapshots()` came in a
different order from one process to the next (HEAD, before D48), which reorders ADJACENT trades that share an open
AND a close time (and, with them, the markers and trace links of those trades). When two files differ it sorts
only those trade runs and renumbers the ids, and says how many trade runs it reordered; EQUAL-UP-TO-TIES needs at
least one reordered trade run (markers and links are never counted), and any other difference (a reversed trade
or marker list, a swap of two trades that are not tied, a swap of two markers of trades that are not tied, a
changed price, quantity or pnl) is DIFFERENT.

(the markers and links are strict). Needs `platform_worker/tests` and `/srv/golden`.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from . import fixtures, runner
from .tests import test_d45b_feed_backtest as fb
from .tests.kronos_stub import rows_of, table
from .tests.test_kronos_block import blocks_of

GOLDEN = Path("/srv/golden")

DENSE_CODE = """
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import BarType, InstrumentId, OrderSide
from nautilus_trader.trading import Strategy

PERIOD = {period}


class DenseConfig(StrategyConfig):
    def __new__(cls, *args, **kwargs):
        return super().__new__(cls)

    def __init__(self, *, instrument_id, bar_type, **_kwargs):
        super().__init__()
        self.instrument_id = instrument_id
        self.bar_type = bar_type


class Dense(Strategy):
    def __init__(self, config):
        super().__init__(config)
        self._iid = InstrumentId.from_str(config.instrument_id)
        self._bt = BarType.from_str(config.bar_type)
        self._n = 0
        self._cycle = 0
        self._open = False

    def on_start(self):
        self.subscribe_bars(self._bt)

    def on_bar(self, bar):
        self._n += 1
        if self._n % PERIOD:
            return
        if self._open:
            self.close_all_positions(self._iid)
            self._open = False
            return
        instrument = self.cache.instrument(self._iid)
        side = OrderSide.BUY if self._cycle % 2 == 0 else OrderSide.SELL
        self._cycle += 1
        self.submit_order(self.order_factory.market(self._iid, side, instrument.make_qty(0.001)))
        self._open = True


def create_strategy(instrument_id, bar_type, options):
    return Dense(DenseConfig(instrument_id=instrument_id, bar_type=bar_type))
"""


def golden_job(name, inst, bars, **extra):
    code = (GOLDEN / f"{name}.py").read_text()
    return {
        "job_id": "p-" + name,
        "code": code,
        "code_origin": "compiled",
        "instrument_id": str(inst.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": {"level_exits": True, **extra.pop("options", {})},
        **extra,
    }


def run_golden(name, n=2500, **extra):
    inst = fixtures.make_instrument()
    bars = fixtures.make_bars(inst, n)
    return runner.execute(
        golden_job(name, inst, bars, **extra), lambda *_: None, instrument=inst, bars=bars
    )


def run_dense(period, n, **extra):
    code = DENSE_CODE.format(period=period)
    inst = fixtures.make_instrument()
    bars = fixtures.make_bars(inst, n)
    job = {
        "job_id": "p-dense",
        "code": code,
        "code_origin": "free",
        "instrument_id": str(inst.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": {},
        **extra,
    }
    return runner.execute(job, lambda *_: None, instrument=inst, bars=bars)


def run_second_bars():
    inst = fixtures.make_instrument()
    bars = fixtures.make_bars(inst, 3000, interval="5-SECOND", source="INTERNAL")
    return runner.execute(
        golden_job("ema_cross_5s", inst, bars), lambda *_: None, instrument=inst, bars=bars
    )


def run_kronos():
    inst = fixtures.make_instrument()
    bars = fixtures.make_bars(inst, 2500)
    forecasts = table(rows_of(bars), blocks_of("kronos_basic"))
    return runner.execute(
        golden_job("kronos_basic", inst, bars, forecasts=forecasts),
        lambda *_: None,
        instrument=inst,
        bars=bars,
    )


def run_feeds(golden, back=300):
    mk = fb.Market(back=back)
    with tempfile.TemporaryDirectory() as tmp:
        mk.catalog(tmp)
        return fb.run_job(
            tmp, fb.job_for(golden, trace={"snapshot_bars": 5, "full": True, "cap_rows": 20000})
        )


SCENARIOS = {
    "ema_cross_long_short": lambda: run_golden("ema_cross", 6000),
    "ema_cross_trace_full": lambda: run_golden(
        "ema_cross", 3000, trace={"snapshot_bars": 5, "full": True, "cap_rows": 200000}
    ),
    "exec_partial": lambda: run_golden("exec_partial"),
    "exec_reverse_flips": lambda: run_golden("exec_reverse"),
    "rest_flip": lambda: run_golden("rest_flip"),
    "rest_post_only_cancels": lambda: run_golden("rest_post_only"),
    "rest_stop_short": lambda: run_golden("rest_stop_short"),
    "capped_exits_many_fills": lambda: run_golden("capped_exits", 3000),
    "kitchen_vars": lambda: run_golden("kitchen_vars"),
    "log_only_zero_trades": lambda: run_golden("log_only"),
    "dense_one_trade_then_open": lambda: run_dense(50, 160),
    "dense_only_open_position": lambda: run_dense(50, 60),
    "dense_exactly_one_trade_flat": lambda: run_dense(
        30, 70, options={"close_positions_on_stop": True}
    ),
    "dense_truncated_tables": lambda: run_dense(3, 4000, max_table_rows=7, max_chart_points=40),
    "dense_small_chart_no_downsample": lambda: run_dense(5, 400, max_chart_points=5000),
    "mtf_trend_filter": lambda: run_golden("mtf_trend_filter", 3000),
    "kronos_table": run_kronos,
    "second_candles_internal": run_second_bars,
    "leverage_5": lambda: run_golden("kitchen_sink", 2500, leverage=5),
    "daily_loss_denied": lambda: run_golden("exec_daily_loss"),
    "feeds_probe_two_coins": lambda: run_feeds("feeds_probe"),
    "feeds_acceptance_kronos": lambda: run_feeds("feeds_acceptance", 1300),
}


def _dump(item: dict, skip: str) -> str:
    return json.dumps({k: v for k, v in item.items() if k != skip}, sort_keys=True)


def _permute_in_slots(items: list, positions: list[int], key) -> None:
    """
    Put the items at `positions` in sorted order, in those same places; every other item stays where it is.
    """
    if len(positions) < 2:
        return
    ordered = sorted((items[i] for i in positions), key=key)
    for i, item in zip(positions, ordered, strict=True):
        items[i] = item


def _marker_key(marker: dict) -> tuple:
    """
    The natural order of the markers of one tie run inside one time: the result lists them by kind (entries, then
    exits) and, inside a kind, in the order of the trades.
    """
    return (marker.get("kind"), marker.get("trade_id") or 0)


def _link_key(link: dict) -> int:
    """
    The natural order of the trace links of one tie run: the order of the trades.
    """
    return link.get("trade_id") or 0


def _normalised(doc: dict) -> tuple[dict, int]:
    """
    The document with the engine's tie nondeterminism undone, and how many TRADE runs that took (only these
    count towards EQUAL-UP-TO-TIES): adjacent trades that share both `entry_time` and `exit_time` are put in a
    fixed order (sorted by content without `id`) and the ids are numbered again by position. What follows from a
    reordered run is undone too, and only that: the markers and the trace links OF THE TRADES OF A REORDERED RUN
    change places among themselves (markers only inside one `time`, links only inside one run), every other
    marker and link stays in its place. Everything else keeps its place, so any other change of order (two
    markers of trades that are not tied included) stays visible.
    """
    doc = json.loads(json.dumps(doc))
    trades = doc.get("trades")
    if not trades:
        return doc, 0
    original = doc["trades"]
    # two tied trades can have the same content; the order ids of their trace links then tell them apart
    order_ids: dict = {}
    trace_in = doc.get("_trace")
    if isinstance(trace_in, dict) and isinstance(trace_in.get("links"), list):
        order_ids = {
            x.get("trade_id"): (str(x.get("entry_order_id")), str(x.get("exit_order_id")))
            for x in trace_in["links"]
        }
    # per tie run (adjacent trades with one open and one close time): the new id of each old id, the run of
    # each new id, and the new ids of the runs whose order was changed
    new_id: dict = {}
    group: dict = {}
    moved_ids: set = set()
    ordered_trades: list = []
    moved = 0
    start = run_no = 0
    while start < len(original):
        end = start + 1
        while end < len(original) and (original[end]["entry_time"], original[end]["exit_time"]) == (
            original[start]["entry_time"],
            original[start]["exit_time"],
        ):
            end += 1
        order = sorted(
            range(start, end),
            key=lambda i: (_dump(original[i], "id"), order_ids.get(original[i]["id"], ("", ""))),
        )
        if order != list(range(start, end)):
            moved += 1
            moved_ids.update(start + rank + 1 for rank in range(end - start))
        for rank, i in enumerate(order):
            new_id[original[i]["id"]] = start + rank + 1
            group[start + rank + 1] = run_no
            ordered_trades.append(original[i])
        run_no += 1
        start = end
    doc["trades"] = [{**t, "id": n} for n, t in enumerate(ordered_trades, 1)]
    markers = [
        {**m, "trade_id": new_id.get(m.get("trade_id"), m.get("trade_id"))}
        for m in doc.get("markers", [])
    ]

    # the markers of a reordered run, inside each stretch of adjacent markers of one time: only markers of ONE
    # run and ONE kind change places among themselves (markers of two runs, or an exit and an entry, never do)
    def settle(stretch: list[int]) -> None:
        slots: dict = {}
        for j in stretch:
            tid = markers[j].get("trade_id")
            if tid in moved_ids:
                slots.setdefault((group[tid], markers[j].get("kind")), []).append(j)
        for places in slots.values():
            _permute_in_slots(markers, places, _marker_key)

    stretch: list[int] = []
    for i, m in enumerate(markers):
        if stretch and markers[stretch[-1]]["time"] != m["time"]:
            settle(stretch)
            stretch = []
        stretch.append(i)
    settle(stretch)
    doc["markers"] = markers
    trace = doc.get("_trace")
    if isinstance(trace, dict) and isinstance(trace.get("links"), list):
        links = [
            {**x, "trade_id": new_id.get(x.get("trade_id"), x.get("trade_id"))}
            for x in trace["links"]
        ]
        stretch = []
        for i, x in enumerate(links):
            if stretch and (
                x.get("trade_id") not in group
                or group.get(links[stretch[-1]].get("trade_id")) != group[x["trade_id"]]
            ):
                _permute_in_slots(
                    links,
                    [j for j in stretch if links[j].get("trade_id") in moved_ids],
                    _link_key,
                )
                stretch = []
            stretch.append(i)
        _permute_in_slots(
            links,
            [j for j in stretch if links[j].get("trade_id") in moved_ids],
            _link_key,
        )
        trace["links"] = links
    return doc, moved


def compare(first: Path, second: Path) -> int:
    """
    Compare every file of `first` with the same file of `second`: byte-identical, EQUAL-UP-TO-TIES (they differ
    only by the order of trades that share their open and close time, and what follows from it) or DIFFERENT.
    Returns the number of DIFFERENT files.
    """
    different = identical = tied = 0
    for path in sorted(first.glob("*.json")):
        other = second / path.name
        if not other.exists():
            print("MISSING", path.name)
            different += 1
        elif path.read_bytes() == other.read_bytes():
            identical += 1
        else:
            (a, ra), (b, rb) = (
                _normalised(json.loads(path.read_text())),
                _normalised(json.loads(other.read_text())),
            )
            if a == b and ra + rb > 0:
                print(f"EQUAL-UP-TO-TIES {path.name}: {ra + rb} tie run(s) reordered")
                tied += 1
            else:
                print("DIFFERENT", path.name)
                different += 1
    print(f"{identical} identical, {tied} equal up to ties, {different} different")
    return different


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "--compare":
        return 1 if compare(Path(argv[2]), Path(argv[3])) else 0
    out = Path(argv[1])
    out.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name in argv[2:] or list(SCENARIOS):
        try:
            result = SCENARIOS[name]()
            doc = json.loads(json.dumps(result))
            doc["meta"].pop("elapsed_secs", None)
            (out / f"{name}.json").write_text(json.dumps(doc, sort_keys=True, indent=0))
            s = result.get("summary", {})
            print(
                "OK",
                name,
                "trades",
                s.get("trades"),
                "fills",
                s.get("fills"),
                "orders",
                s.get("orders"),
                "open",
                bool(s.get("open_position")),
                flush=True,
            )
        except Exception as exc:  # the scenario is a result too: a tree that raises must differ
            failed += 1
            (out / f"{name}.json").write_text(
                json.dumps({"EXCEPTION": f"{type(exc).__name__}: {exc}"})
            )
            print("EXC", name, type(exc).__name__, str(exc)[:200], flush=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
