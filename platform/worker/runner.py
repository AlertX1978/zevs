"""
Run one backtest job (executed in a child process by `worker.py`).

Contract of a strategy module (compiled or free-form): it must define

    def create_strategy(instrument_id: str, bar_type: str, options: dict) -> Strategy

The job JSON carries the module source, so the sandbox never imports from a writable path.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sys
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import feed_history, kronos_table, memory_guard, native_history, realistic, report_rows
from . import results as R
from . import trace as T
from .bar_series import BarSeries
from .sandbox import load_strategy_module

PRODUCT_BACKTEST_SUPPORT = ("LINEAR",)
MAX_BARS = 1_500_000
ProgressFn = Callable[[str, float], None]


# a client order id from a report cell (the name the tests use)
_order_id = report_rows.order_id


class JobError(RuntimeError):
    """
    A user-correctable problem (bad parameters, missing data, invalid module).
    """


def _parse_ts(value: str | None, name: str) -> int | None:
    if value is None:
        return None
    try:
        text = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise JobError(f"{name} is not an ISO-8601 timestamp: {value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1_000_000_000)


def _bar_seconds(bar_type: Any) -> int:
    spec = bar_type.spec
    unit = {"SECOND": 1, "MINUTE": 60, "HOUR": 3600, "DAY": 86400, "WEEK": 604800}.get(
        str(spec.aggregation),
    )
    if unit is None:
        raise JobError(f"unsupported bar aggregation {spec.aggregation}")
    return int(spec.step) * unit


@contextlib.contextmanager
def _shared_catalog_lock(catalog_path: str, timeout: float = 30.0):  # type: ignore[no-untyped-def]
    """
    Wait (shared flock on the writers' lock file, which works on a read-only mount) while a catalog
    writer is in the middle of a delete + rewrite merge. Never blocks longer than `timeout`.
    """
    try:
        handle = open(os.path.join(catalog_path, ".write.lock"), "rb")  # noqa: SIM115 - held below
    except OSError:
        yield
        return
    with handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    break
                time.sleep(0.1)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_UN)


def load_from_catalog(
    catalog_path: str,
    instrument_id: str,
    bar_type_str: str,
    start_ns: int | None,
    end_ns: int | None,
) -> tuple[Any, list[Any]]:
    """
    Read the instrument definition and the bars from a Parquet catalog (read-only use).
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    catalog = ParquetDataCatalog(catalog_path)
    with _shared_catalog_lock(catalog_path):
        instruments = catalog.instruments(instrument_ids=[instrument_id])
        if not instruments:
            raise JobError(
                f"instrument {instrument_id} is not in the data catalog; download data for it first",
            )
        instrument = max(instruments, key=lambda i: i.ts_init)
        bars = catalog.query(
            NautilusDataType.Bar,
            identifiers=[bar_type_str],
            start=start_ns,
            end=end_ns,
        )
    if not bars:
        how = (
            "second candles are recorded by the node (Settings -> Market data), not downloaded"
            if bar_type_str.endswith("-LAST-INTERNAL")
            else "download them first"
        )
        raise JobError(f"no {bar_type_str} bars in the catalog for the requested period; {how}")
    return instrument, sorted(bars, key=lambda b: b.ts_event)


def as_external(bars: list[Any]) -> tuple[list[Any], str | None]:
    """
    Patch 1.1b: the second candles are stored as `...-<n>-SECOND-LAST-INTERNAL` bars (aggregated
    from trades in the live node), but a BacktestEngine only accepts EXTERNAL bar data. Return the
    same bars re-labelled EXTERNAL plus that bar type string for the strategy (None when the bars
    are not INTERNAL: nothing changes). The prices, volumes and timestamps are untouched.
    """
    first = str(bars[0].bar_type)
    if not first.endswith("-INTERNAL"):
        return bars, None
    from nautilus_trader.model import Bar, BarType

    external = BarType.from_str(first.removesuffix("-INTERNAL") + "-EXTERNAL")
    converted = [
        Bar(external, b.open, b.high, b.low, b.close, b.volume, b.ts_event, b.ts_init) for b in bars
    ]
    return converted, str(external)


def build_engine(
    instrument: Any,
    bars: list[Any],
    job: dict[str, Any],
    feeds: list[tuple[Any, list[Any]]] | None = None,
    feeds_first: bool = False,
    realistic_run: realistic.Context | None = None,
) -> Any:
    """
    Create a BacktestEngine for one Bybit linear instrument and add the data. Patch D45b: `feeds` are the
    other coins of a strategy with Market bars blocks, `(instrument, bars)` each: data-only instruments
    (added to the engine, never ordered on) and their bars. The strategy does not depend on which series
    is added first (bars with one close time are delivered in the order of the `add_data` calls);
    `feeds_first` exists so a test can prove it. Patch D64: `realistic_run` (a realistic job only) brings its fill
    model and the mark prices, which are added to the engine before every candle.
    """
    from nautilus_trader.backtest import BacktestEngine
    from nautilus_trader.common import LoggerConfig, LogLevel
    from nautilus_trader.config import BacktestEngineConfig, RiskEngineConfig
    from nautilus_trader.execution import DefaultFillModel, MakerTakerFeeModel
    from nautilus_trader.model import (
        AccountType,
        Money,
        OmsType,
        TraderId,
        Venue,
    )

    options = job.get("options", {})
    max_notional = options.get("max_order_notional")
    risk_kwargs: dict[str, Any] = {}
    if max_notional:
        risk_kwargs["max_notional_per_order"] = {str(instrument.id): str(max_notional)}
    config = BacktestEngineConfig(
        trader_id=TraderId.from_str("BACKTESTER-001"),
        logging=LoggerConfig(stdout_level=LogLevel.ERROR, is_colored=False),
        risk_engine=RiskEngineConfig(**risk_kwargs),
    )
    engine = BacktestEngine(config)
    currency = instrument.quote_currency
    balance = Decimal(str(job.get("starting_balance", 10000)))
    fill = job.get("fill_model") or {}
    engine.add_venue(
        venue=Venue(instrument.id.venue.value),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        starting_balances=[Money.from_decimal(balance, currency)],
        base_currency=currency,
        default_leverage=Decimal(str(job.get("leverage", 1))),
        fee_model=MakerTakerFeeModel(
            maker_rate=Decimal(str(job.get("maker_fee", "0.0002"))),
            taker_rate=Decimal(str(job.get("taker_fee", "0.00055"))),
        ),
        fill_model=realistic_run.fill_model
        if realistic_run is not None
        else DefaultFillModel(
            prob_fill_on_limit=float(fill.get("prob_fill_on_limit", 1.0)),
            prob_slippage=float(fill.get("prob_slippage", 0.0)),
            random_seed=int(fill.get("random_seed", 42)),
        ),
    )
    engine.add_instrument(instrument)
    for other, _other_bars in feeds or []:
        engine.add_instrument(other)
    if realistic_run is not None:
        # Patch D64: the mark prices go in first, in chunks: of two data points with one time stamp the one added
        # first is delivered first, so at every candle close the newest mark is the one stamped on that minute
        for chunk in realistic_run.chunks():
            engine.add_data(chunk)
    if feeds_first:
        for _other, other_bars in feeds or []:
            engine.add_data(other_bars)
    engine.add_data(bars)
    if not feeds_first:
        for _other, other_bars in feeds or []:
            engine.add_data(other_bars)
    return engine


def _denied_orders(engine: Any) -> list[tuple[str, bool]]:
    """
    `(reason, reduce_only)` of the orders the risk engine denied (from the engine's own cache).
    """
    denied: list[tuple[str, bool]] = []
    for order in engine.cache.orders():
        if "DENIED" not in str(order.status):
            continue
        event = getattr(order, "last_event", None)
        denied.append((str(getattr(event, "reason", "")), bool(order.is_reduce_only)))
    return denied


def _denied_reasons(engine: Any) -> list[str]:
    """
    Reasons of the orders the risk engine denied (from the engine's own cache).
    """
    return [reason for reason, _reduce_only in _denied_orders(engine)]


def collect_result(
    engine: Any,
    instrument: Any,
    bars: list[Any] | BarSeries,
    job: dict[str, Any],
    started: float,
    strategy: Any = None,
    trade_links: list[dict[str, Any]] | None = None,
    engine_result: Any = None,
    annotate_trades: Any = None,
    funding: Any = None,
) -> dict[str, Any]:
    """
    Turn a finished engine into the JSON result document.

    `strategy` (optional) is the strategy instance: compiled strategies expose `skip_stats`
    (entries skipped because of the order size), reported as `skipped_entries` + `warnings`.
    `trade_links` (optional, Patch 2.9) receives {trade_id, entry_order_id, exit_order_id} per trade for
    the block trace; it never changes the returned document.
    `engine_result` (optional, Patch D48) is the engine's `get_result()` when the caller already has it (the
    memory check reads it before the rows are built); it is asked for once and used here.
    `annotate_trades` (optional, Patch D65: a realistic run's `Context.annotate`) is called with the trade rows while
    they still carry their order ids, to add how each of their fills was priced.
    `funding` (optional, Patch D66: a realistic run's applied `FundingPlan`) is the funding payments cost line: the
    equity curve, the trade rows and the summary carry it. Without it nothing here changes.
    With it, every figure made from closed trades is after funding. A trade row's `pnl` is the engine's
    figure plus its payments (`pnl_before_funding` keeps the engine's) and the summary says so in
    `figures_after_funding`.
    """
    venue = instrument.id.venue
    series = bars if isinstance(bars, BarSeries) else BarSeries.from_bars(bars)
    bar_secs = _bar_seconds(series.bar_type)
    nautilus = engine_result if engine_result is not None else engine.get_result()
    starting_balance = float(job.get("starting_balance", 10000))
    multiplier = float(instrument.multiplier)

    # Patch D46: the rows come straight from the engine's cache, one object at a time (report_rows); the
    # engine's pandas reports copy every order / position / account state and ran the sandbox out of memory
    fills = sorted(report_rows.fill_rows(engine.cache.orders()), key=lambda f: f["ts"])
    balance_steps, margin_rows = report_rows.account_steps(engine.portfolio.account(venue))
    if balance_steps:
        # stable, on the timestamp only: states sharing a timestamp keep the report's event order
        # (the last one is the balance at that time), not value order
        balance_steps.sort(key=lambda s: s[0])

    curve = R.build_equity_curve(
        zip(series.ts, series.close, strict=True),
        fills,
        balance_steps,
        starting_balance,
        multiplier,
    )
    raw_curve = curve  # the equity curve WITHOUT funding: the open position's unrealised PnL is read from it
    if funding is not None:
        # a fill of an order that was sent earlier than its fill time rested: it filled inside the candle (funding.py)
        sent = {str(o.client_order_id): int(o.ts_init) for o in engine.cache.orders()}
        with_init = [{**f, "init": sent.get(f["order_id"], f["ts"])} for f in fills]
        funding.resting = {f["order_id"] for f in with_init if f["init"] < f["ts"]}
        funding.compute(
            with_init, int(series.ts[0]) - bar_secs * R.NS_PER_SEC, int(series.ts[-1]), multiplier
        )
        curve = funding.adjust_curve(curve)
    equity_values = [v for _, v in curve]
    dd_abs, dd_pct = R.max_drawdown(equity_values or [starting_balance])
    ratios = R.ratio_stats(equity_values, bar_secs)

    # Closed trades from the positions and their snapshots (each trade once)
    trades, open_row = report_rows.position_trades(
        engine.cache.positions(), engine.cache.position_snapshots()
    )
    open_position: dict[str, Any] | None = None
    if open_row is not None:
        open_position = {
            "side": open_row["side"],
            "qty": open_row["qty"],
            "entry_time": R.iso(open_row["ts_opened"]),
            "entry_price": open_row["avg_px_open"],
            "unrealized_pnl": (
                raw_curve[-1][1] - (balance_steps[-1][1] if balance_steps else starting_balance)
            )
            if raw_curve
            else 0.0,
            "_entry_ns": open_row["ts_opened"],
        }
    trades.sort(key=lambda t: t["_exit_ns"])
    for i, t in enumerate(trades, 1):
        t["id"] = i
    if funding is not None:
        funding.attribute(trades, open_row["ts_opened"] if open_row is not None else None)
        # Before anything below reads `pnl` (markers, by_side, the summary), it takes the funding in
        for t in trades:
            t["pnl_before_funding"] = t["pnl"]
            t["pnl"] = t["pnl"] + t["funding"]
        if open_position is not None:
            open_position["funding"] = funding.in_open

    markers: list[dict[str, Any]] = []
    for t in trades:
        buy_first = t["side"] == "LONG"
        markers.append(
            {
                "time": t["_entry_ns"] // R.NS_PER_SEC,
                "kind": "entry",
                "side": "BUY" if buy_first else "SELL",
                "price": t["entry_price"],
                "qty": t["qty"],
                "trade_id": t["id"],
            },
        )
        markers.append(
            {
                "time": t["_exit_ns"] // R.NS_PER_SEC,
                "kind": "exit",
                "side": "SELL" if buy_first else "BUY",
                "price": t["exit_price"],
                "qty": t["qty"],
                "trade_id": t["id"],
                "pnl": t["pnl"],
            },
        )
    if open_position is not None:
        markers.append(
            {
                "time": open_position["_entry_ns"] // R.NS_PER_SEC,
                "kind": "entry",
                "side": "BUY" if open_position["side"] == "LONG" else "SELL",
                "price": open_position["entry_price"],
                "qty": open_position["qty"],
                "trade_id": None,
            },
        )
        del open_position["_entry_ns"]
    markers.sort(key=lambda m: (m["time"], m["kind"]))
    # Patch D14: KPIs and realised curves by side, from the COMPLETE trade list (before the table is cut)
    by_side = R.side_breakdown(
        trades,
        starting_balance,
        (series.ts[0] - bar_secs * R.NS_PER_SEC) // R.NS_PER_SEC,
        series.ts[-1] // R.NS_PER_SEC,
        int(job.get("max_chart_points", 1500)),
        after_funding=funding is not None,
    )
    # the mark-to-market figures of the existing "All" curve, next to the realised ones
    by_side["mark_to_market"] = {
        "max_drawdown": dd_abs,
        "max_drawdown_pct": dd_pct * 100.0,
        "max_equity": max(equity_values) if equity_values else starting_balance,
        "final_equity": equity_values[-1] if equity_values else starting_balance,
    }
    if trade_links is not None:
        trade_links.extend(
            {
                "trade_id": t["id"],
                "entry_order_id": t["_open_oid"],
                "exit_order_id": t["_close_oid"],
                "exit_time_s": t["_exit_ns"] // R.NS_PER_SEC,
            }
            for t in trades
        )
    if annotate_trades is not None:
        annotate_trades(trades)  # patch D65: how each fill was priced (realistic results only)
    for t in trades:
        del t["_entry_ns"], t["_exit_ns"], t["_open_oid"], t["_close_oid"]

    # the orders table is cut to `max_table_rows` (rows are built only for those kept); `summary.orders` counts all
    max_trades = int(job.get("max_table_rows", 5000))
    orders_kept, orders_total = report_rows.order_table(engine.cache.orders(), max_trades)

    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    fees_total = sum(f["fee"] for f in fills)
    end_equity = equity_values[-1] if equity_values else starting_balance
    summary: dict[str, Any] = {
        "starting_balance": starting_balance,
        "ending_equity": end_equity,
        "net_pnl": end_equity - starting_balance,
        "return_pct": (end_equity / starting_balance - 1.0) * 100.0 if starting_balance else None,
        "realized_pnl": sum(pnls),
        "max_drawdown": dd_abs,
        "max_drawdown_pct": dd_pct * 100.0,
        "sharpe": R.clean_number(ratios["sharpe"]) if ratios["sharpe"] is not None else None,
        "sortino": R.clean_number(ratios["sortino"]) if ratios["sortino"] is not None else None,
        "win_rate": (len(wins) / len(pnls)) if pnls else None,
        "trades": len(trades),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "avg_win": (gross_win / len(wins)) if wins else None,
        "avg_loss": (-gross_loss / len(losses)) if losses else None,
        "expectancy": (sum(pnls) / len(pnls)) if pnls else None,
        "fees_total": fees_total,
        "orders": orders_total,
        "fills": len(fills),
        "open_position": open_position,
        "bars": len(series),
        "period_start": R.iso(series.ts[0] - bar_secs * R.NS_PER_SEC),
        "period_end": R.iso(series.ts[-1]),
        "ratio_method": "annualised from per-bar equity returns, risk-free rate 0",
    }

    if (
        funding is not None
    ):  # Patch D66: net_pnl above is after funding; the figure before it stays visible
        summary["funding_total"] = funding.total
        summary["net_pnl_before_funding"] = summary["net_pnl"] - funding.total
        # The mark a reader checks (absent: the trade figures are before funding)
        summary["realized_pnl_before_funding"] = sum(t["pnl_before_funding"] for t in trades)
        summary["figures_after_funding"] = True

    max_chart = int(job.get("max_chart_points", 1500))
    pp, sp = int(instrument.price_precision), int(instrument.size_precision)
    chart_bars = series.chart(bar_secs, pp, sp, max_chart)
    equity = R.downsample_curve(curve, max_chart)
    skipped = R.skipped_entries(getattr(strategy, "skip_stats", None))
    denied_list = _denied_orders(engine)
    denied = R.denied_orders(
        denied_list
    )  # Patch D80: a few reasons with counts, never one string per order
    margin = R.margin_stats(
        margin_rows,
        [reason for reason, _reduce_only in denied_list],
        float(job.get("leverage", 1)),
        starting_balance,
        sizing_applied=job.get("code_origin") == "compiled"
        and getattr(strategy, "_leverage", None) == float(job.get("leverage", 1)),
    )
    return {
        "status": "completed",
        "summary": summary,
        "equity": equity,
        "by_side": by_side,
        "bars": chart_bars,
        "bars_downsampled": len(chart_bars) < len(series),
        "markers": markers,
        "trades": trades[:max_trades],
        "orders": orders_kept,
        "nautilus": {
            "stats_pnls": R.clean_mapping(nautilus.stats_pnls),
            "stats_returns": R.clean_mapping(nautilus.stats_returns),
            "stats_general": R.clean_mapping(nautilus.stats_general),
            "iterations": nautilus.iterations,
            "total_orders": nautilus.total_orders,
            "total_positions": nautilus.total_positions,
        },
        "meta": {
            "instrument_id": str(instrument.id),
            "bar_type": str(series.bar_type),
            "elapsed_secs": round(time.time() - started, 3),
            "code_sha256": job.get("code_sha256"),
        },
        "skipped_entries": skipped,
        "margin": margin,
        "denied": denied,
        "warnings": R.result_warnings(
            skipped,
            len(trades),
            len(fills),
            denied=denied,
            open_position=open_position,
            ending_equity=end_equity,
            lowest_equity=min(equity_values) if equity_values else starting_balance,
        ),
    }


def _check_feed_instruments(
    engine: Any,
    feeds: dict[int, feed_history.FeedData],
    plan: dict[str, Any],
    names: dict[int, str],
) -> None:
    """
    Every other coin's instrument must be in the engine's cache before the strategy starts: a strategy
    that does not find one refuses its start and ends STOPPED with no evaluation and no error.
    """
    from nautilus_trader.model import InstrumentId

    for row in plan.get("feeds", []):
        iid = row["instrument_id"]
        if engine.cache.instrument(InstrumentId.from_str(iid)) is None:
            raise JobError(
                f"{feed_history.label(row, names)}: instrument {iid} did not reach the engine; "
                "download data for that coin first"
            )


def _check_feed_start(strategy: Any, names: dict[int, str], main_bars: int) -> None:
    """
    A strategy that refused its start (a missing instrument, a history it would trade blind without) has
    evaluated nothing: that is a job error, never an empty result.
    """
    if getattr(strategy, "_fd_refused", False):
        raise JobError(
            "the strategy refused to start because of its other coins (an instrument or the history "
            "of a Market bars block was not available); nothing was evaluated"
        )
    if main_bars and int(getattr(strategy, "_bar_count", 0)) == 0:
        raise JobError(
            "the strategy evaluated no bar of the traded coin although the period has "
            f"{main_bars} (its other coins' data may not cover the period); nothing was tested"
        )


def _safe_uninstall(recorder: Any) -> None:
    if recorder is None:
        return
    try:
        recorder.uninstall()
    except Exception:
        print("trace: uninstalling the recorder failed", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)


def execute(
    job: dict[str, Any],
    progress: ProgressFn,
    *,
    catalog_path: str | None = None,
    instrument: Any = None,
    bars: list[Any] | None = None,
    native_loader: native_history.Loader | None = None,
    feed_reader: feed_history.Reader | None = None,
    feeds_first: bool = False,
    mark_reader: realistic.MarkReader | None = None,
) -> dict[str, Any]:
    """
    Run a job. `instrument`/`bars` may be injected (tests); otherwise they come from the catalog.
    `native_loader` (tests) supplies the Patch 2.4d-2 pre-period of a multi-timeframe strategy; by
    default it is read from the catalog. Patch D45b: `feed_reader` (tests) supplies the other coins'
    instruments and bars of a strategy with Market bars blocks (default: the catalog); `feeds_first` adds
    their data to the engine before the traded coin's (a test of the same-instant rule). Patch D64:
    `mark_reader` (tests) supplies the mark candles of a job in realistic mode (default: the catalog).
    """
    started = time.time()
    progress("validating", 0.02)
    code = job["code"]
    digest = hashlib.sha256(code.encode()).hexdigest()
    if job.get("code_sha256") and digest != job["code_sha256"]:
        raise JobError("strategy code hash mismatch")
    job["code_sha256"] = digest

    product = str(job["instrument_id"]).split("-")[-1].split(".")[0]
    is_realistic = job.get("mode") == "realistic"
    if job.get("mode", "fast") not in ("fast", "realistic"):
        raise JobError(f"mode must be fast or realistic (got {job.get('mode')!r})")
    if is_realistic and product not in realistic.MARK_PRODUCTS:
        raise JobError(
            "Realistic mode needs a LINEAR or INVERSE coin (it uses the mark price); "
            f"{job['instrument_id']} is not one. Use Fast mode"
        )
    if product not in PRODUCT_BACKTEST_SUPPORT:
        raise JobError(
            f"backtests currently support {', '.join(PRODUCT_BACKTEST_SUPPORT)} instruments only "
            f"(got {product})",
        )

    try:
        module = load_strategy_module(code)
    except SyntaxError as exc:
        raise JobError(f"strategy code has a syntax error: {exc}") from None
    except ImportError as exc:
        raise JobError(f"strategy code failed to import: {exc}") from None
    factory = getattr(module, "create_strategy", None)
    if not callable(factory):
        raise JobError(
            "strategy module must define create_strategy(instrument_id, bar_type, options)"
        )

    progress("loading_data", 0.1)
    if instrument is None or bars is None:
        if catalog_path is None:
            raise JobError("no data source")
        instrument, bars = load_from_catalog(
            catalog_path,
            job["instrument_id"],
            job["bar_type"],
            _parse_ts(job.get("start"), "start"),
            _parse_ts(job.get("end"), "end"),
        )
    if len(bars) > MAX_BARS:
        raise JobError(f"too many bars ({len(bars)}); the limit is {MAX_BARS}")

    if not job.get("feeds"):
        progress(
            "running", 0.25
        )  # a job with other coins reports `running` after loading them (below)
    # second candles (INTERNAL in the catalog) are fed to the engine, and subscribed by the
    # strategy, as the equivalent EXTERNAL series; the result still reports the stored series
    engine_bars, strategy_bar_type = as_external(bars)
    options = dict(job.get("options", {}))
    options.setdefault("close_positions_on_stop", True)
    if job.get("code_origin") == "compiled":
        # Patch D4: compiled strategies size "% of equity" x leverage; the leverage is the one the
        # engine's account uses (same value as build_engine's default_leverage)
        options["sizing_leverage"] = float(job.get("leverage", 1))
        # Patch 2.7: a backtest has bars only, so a compiled strategy's stop loss / take profit /
        # trailing exit rest in the simulated exchange as level orders and fill at the level
        # (the live node reads the Bybit mark price instead). A job may switch it off (tests).
        options.setdefault("level_exits", True)
        if is_realistic:
            # Patch D64: realistic mode runs the strategy's live exit path (the mark price), never the level orders
            options["level_exits"] = False
        if job.get("inputs"):  # Patch 2.1: values of the strategy's input parameters
            options["inputs"] = dict(job["inputs"])
        # Patch D80: Bybit's largest market order (the instrument's own maximum is higher); a job without it
        # leaves the strategy with the instrument's maximum only, as before
        market_max = job.get("market_max_qty")
        if (
            isinstance(market_max, (int, float))
            and not isinstance(market_max, bool)
            and market_max > 0
        ):
            options.setdefault("max_market_qty", float(market_max))
    # Patch D64: the mark candles, the fill model and the checks of a realistic job (before anything is built)
    realistic_run: realistic.Context | None = None
    if is_realistic:
        reader = mark_reader
        if reader is None:
            if catalog_path is None:
                raise JobError("no data source for the mark price")
            reader = realistic.catalog_reader(catalog_path, job["instrument_id"])
        try:
            realistic_run = realistic.prepare(
                job,
                instrument,
                int(bars[0].ts_event) - _bar_seconds(bars[0].bar_type) * native_history.NS,
                int(bars[-1].ts_event),
                reader,
                int(bars[0].ts_event),
                _bar_seconds(bars[0].bar_type),
            )
        except realistic.RealisticError as exc:
            raise JobError(str(exc)) from None
    strategy = factory(job["instrument_id"], strategy_bar_type or job["bar_type"], options)
    # Patch D45b: the other coins of a strategy with Market bars blocks (instruments, bars, history)
    feeds: dict[int, feed_history.FeedData] = {}
    feed_plan: dict[str, Any] | None = None
    feed_names: dict[int, str] = {}
    if callable(getattr(strategy, "feeds_plan", None)) and callable(
        getattr(strategy, "feeds_set", None)
    ):
        first_open = int(bars[0].ts_event) - _bar_seconds(bars[0].bar_type) * native_history.NS
        try:
            feed_plan = strategy.feeds_plan(first_open)
            feed_names = feed_history.check_job_feeds(feed_plan, job.get("feeds"))
            reader = feed_reader
            if reader is None:
                if catalog_path is None:
                    raise JobError("no data source for the other coins")
                reader = feed_history.catalog_reader(catalog_path)
            progress("loading_other_coins", 0.15)
            feeds = feed_history.load(
                reader, feed_plan, feed_names, int(bars[-1].ts_event), len(bars)
            )
        except feed_history.FeedError as exc:
            raise JobError(str(exc)) from None
    if job.get("feeds"):
        progress(
            "running", 0.25
        )  # phases never step back: loading_data, loading_other_coins, running
    engine = build_engine(
        instrument,
        engine_bars,
        job,
        [(f.instrument, f.bars) for f in feeds.values()],
        feeds_first,
        realistic_run,
    )
    for f in feeds.values():
        f.bars = []  # the engine has them: keep only the counters (the Python objects are the biggest part)
    # Patch D46: the engine has the bars too, so the Python objects (about 800 bytes each) are dropped: the
    # result needs only their numbers (BarSeries) and the first bar, the count and the last time stamp
    first_bar, n_bars, last_ts_init = bars[0], len(bars), int(engine_bars[-1].ts_init)
    series = BarSeries.from_bars(bars)
    if realistic_run is not None:
        realistic_run.fill_model.bind(strategy, series)
    bars = engine_bars = None
    try:
        if feeds:
            _check_feed_instruments(engine, feeds, feed_plan or {}, feed_names)
            strategy.feeds_set({"feeds": {n: f.payload for n, f in feeds.items()}})
        # Patch 2.4d-2: a multi-timeframe strategy is warmed from native klines before the period
        loader = native_loader
        if loader is None and catalog_path is not None:
            loader = native_history.catalog_loader(
                catalog_path, job["instrument_id"], job["bar_type"]
            )
        native = native_history.attach(
            strategy, first_bar, _bar_seconds(first_bar.bar_type), loader
        )
        # Patch 5.3: the precomputed forecasts of the Kronos blocks (the API made them before the run)
        kronos = kronos_table.attach(strategy, job.get("forecasts"))
        engine.add_strategy(strategy)
        # Patch 2.9: block trace (snapshots, optional full trace). Only when the job asks for it;
        # it reads the strategy from outside, so the strategy code and the result are unchanged.
        # A recorder problem never fails or changes the run: it only costs the trace.
        recorder = None
        trace_cfg = T.normalize(job.get("trace"))
        if trace_cfg is not None:
            try:
                recorder = T.TraceRecorder(strategy, **trace_cfg)
                if not recorder.install():
                    recorder = None
            except Exception:
                print("trace: the recorder could not start; running untraced", file=sys.stderr)
                traceback.print_exc(file=sys.stderr)
                _safe_uninstall(recorder)
                recorder = None
        try:
            if feeds:
                # a main bar kept for a feed bar that never comes is released by a time alert after
                # `FEED_SYNC_WAIT_NS`; the engine does not fire it past the last data unless the run
                # is given an end after it, so the last main bar would be lost
                last_in = max(
                    [
                        last_ts_init,
                        *(f.last_ts_init for f in feeds.values()),
                    ]
                )
                engine.run(end=last_in + int(getattr(module, "FEED_SYNC_WAIT_NS", 0)))
            else:
                engine.run()
        finally:
            _safe_uninstall(recorder)
        if feeds:
            _check_feed_start(strategy, feed_names, n_bars)
        # Patch D46: the result is built from the engine's orders and positions: refuse a run that made more
        # than it can be built from, now, with a message, instead of running out of memory half way
        # (once: collect_result below is given this object, Patch D48)
        counted = engine.get_result()
        try:
            memory_guard.report_budget(
                orders=int(counted.total_orders),
                positions=int(counted.total_positions),
                bars=n_bars,
                traced=trace_cfg is not None,
            )
        except memory_guard.MemoryExhausted as exc:
            raise JobError(str(exc)) from None
        progress("reporting", 0.9)
        links: list[dict[str, Any]] = []
        result = collect_result(
            engine,
            instrument,
            series,
            job,
            started,
            strategy,
            links,
            engine_result=counted,
            annotate_trades=realistic_run.annotate if realistic_run is not None else None,
            funding=realistic_run.funding_for_result() if realistic_run is not None else None,
        )
        if realistic_run is not None:
            result["meta"].update(realistic_run.meta())
            result["warnings"] = [*result["warnings"], *realistic_run.warnings()]
        if feeds and feed_plan is not None:
            doc = feed_history.status_doc(feed_plan, feeds, feed_names, strategy.feed_status())
            result["meta"]["feeds"] = doc
            result["warnings"] = [*result["warnings"], *feed_history.warnings_for(doc)]
        if native is not None:
            result["meta"]["native_warmup"] = native
            result["warnings"] = [*result["warnings"], *native_history.warnings_for(native)]
        if kronos is not None:
            result["meta"]["kronos"] = kronos
            result["warnings"] = [*result["warnings"], *kronos_table.warnings_for(kronos)]
        if trace_cfg is not None:  # popped by main(); None = this strategy cannot be traced
            trace_doc = None
            if recorder is not None:
                try:
                    trace_doc = recorder.finish(links)
                except Exception:
                    print("trace: building the trace failed; no trace stored", file=sys.stderr)
                    traceback.print_exc(file=sys.stderr)
            result["_trace"] = trace_doc
        return result
    finally:
        try:
            engine.dispose()
        except Exception:  # pragma: no cover - best effort cleanup
            pass


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")))
    os.replace(tmp, path)


def _drop_trace(trace_path: Path) -> None:
    """
    Patch D48: a trace that could not be written costs the trace and nothing else. Whatever goes wrong here
    (a second `MemoryError` while the failure is reported, a file that cannot be removed) is passed over: the
    job goes on and the result is written. The files come first: a half-written trace must not be left behind.
    """
    try:
        leftovers = (trace_path, trace_path.with_name(trace_path.name + ".tmp"))
    except Exception:  # (building a path needs memory too)
        leftovers = (trace_path,)
    for leftover in leftovers:
        try:
            leftover.unlink(missing_ok=True)
        except Exception:  # nothing here may fail the job
            pass
    try:
        print("trace: writing trace.json failed; no trace stored", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
    except Exception:  # nothing here may fail the job (the report may run out of memory too)
        pass


def main(argv: list[str]) -> int:
    """
    CLI: `python -m platform_worker.runner <job.json> <result.json> <status.json> <catalog>`.
    """
    job_path, result_path, status_path, catalog = (Path(a) for a in argv[1:5])
    trace_path = result_path.with_name("trace.json")  # (made now: a path is memory too, Patch D48)
    job = json.loads(job_path.read_text())
    phase_now = ["validating"]

    def progress(phase: str, fraction: float) -> None:
        phase_now[0] = phase
        _write_json_atomic(
            status_path,
            {
                "job_id": job.get("job_id"),
                "state": "running",
                "phase": phase,
                "progress": fraction,
                "updated_at": time.time(),
            },
        )

    def job_error(message: str) -> None:
        _write_json_atomic(result_path, {"status": "failed", "error": message, "kind": "job"})

    try:
        result = execute(job, progress, catalog_path=str(catalog))
    except JobError as exc:
        job_error(str(exc))
        return 1
    except MemoryError:
        job_error(memory_guard.out_of_memory_message(phase_now[0], memory_guard.vm_size_mb()))
        return 1
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        _write_json_atomic(
            result_path,
            {"status": "failed", "error": f"{type(exc).__name__}: {exc}", "kind": "runtime"},
        )
        return 1
    try:
        trace_doc = result.pop("_trace", None)
        if trace_doc is not None:  # next to the result, so the result stays small and quick to load
            try:
                _write_json_atomic(trace_path, trace_doc)
            except (
                Exception
            ):  # (too large, disk full, out of memory ...): the result is published without a trace
                _drop_trace(trace_path)
            trace_doc = None  # (the result below needs the memory)
        _write_json_atomic(result_path, result)
    except MemoryError:
        trace_path.unlink(missing_ok=True)
        job_error(memory_guard.out_of_memory_message("reporting", memory_guard.vm_size_mb()))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
