"""
Patch 2.4d-2: native higher-timeframe klines for a multi-timeframe strategy's live warm-up.

A strategy whose Bars block has several timeframes (for example 1-minute trigger, 1-hour trend filter)
used to warm the 1-hour indicators by replaying 60 base bars per hour (about 12,000 one-minute bars for
an EMA(200) on 1-hour bars). Here the node hands over the NATIVE 1-hour klines instead (about 200),
read from the Data catalog and, for whatever the catalog lacks up to now, from Bybit's PUBLIC kline
endpoint. During the run the higher timeframe is still built from the base series inside the strategy
(backtest / live parity, no look-ahead); the native klines only seed its history.

Contract with the generated strategy (Patch 2.4d-2 in `compiler/codegen.py`)
-------------------------------------------------------------------------
* `strategy.native_plan(ref_ns)` -> `{"slots": [{"slot", "step_ns", "need", "bars", "cut_ns"}],
  "base_ns", "base_bars", "from_ns"}`: pure. `cut_ns` is `ref_ns` floored to the timeframe's bar length
  (the close of the last closed bar); `bars` = `need` + a margin klines are wanted ending at `cut_ns`.
* `build_payload(plan, ...)` -> `{"slots": {slot: {"cut_ns", "bars": [(close_ns, o, h, l, c, v)]}}}` or None.
  The klines are oldest first, contiguous (no hole), and end exactly at the slot's `cut_ns`. A slot that
  cannot deliver at least `need` contiguous klines ends the whole attempt (all or nothing: a strategy
  never runs half native, half aggregated); the strategy then warms up from its aggregated history as in
  Patch 2.4d-1.
* `strategy.native_set(payload)`; the strategy validates it again, feeds it in `on_start` /
  `on_historical_bars` and asks for the base history from the first cut-over.

Safety (same hardening as Patch 2.8's `volume_prewarm`, whose catalog read and Bybit client this reuses)
------------------------------------------------------------------------------------------------------
* Catalog read-only (shared `.write.lock`); the only network use is Bybit's public `GET /v5/market/kline`
  on the mainnet host: no key, no signature, no redirect, answer host checked, body capped, at most
  `MAX_REQUESTS` requests / `MAX_KLINES` klines and `DEADLINE_S` seconds for everything.
* `attach` never raises and leaves the strategy untouched on any problem. Testnet is skipped (its prices
  are not the catalog's).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import volume_prewarm as vp

LOG = logging.getLogger("native_warmup")

NS = vp.NS
DEADLINE_S = 20.0
MAX_REQUESTS = 12
MAX_KLINES = 8000
SAFETY_S = 2.0  # the newest kline must have closed this long ago before it is asked for


def _read_slot(
    read: vp.Reader,
    instrument_id: str,
    size: int,
    first_open: int,
    last_open: int,
) -> dict[int, vp.Kline]:
    """
    Catalog klines of one size with an open in `[first_open, last_open]` (empty on any problem).
    """
    if size // NS not in vp.INTERVALS:
        return {}
    try:
        rows = read(vp._bar_type(instrument_id, size), first_open + size, last_open + size)
    except Exception as exc:
        LOG.warning(
            "Native warm-up: catalog series %s unreadable: %s", vp.INTERVALS[size // NS][0], exc
        )
        return {}
    found: dict[int, vp.Kline] = {}
    for ts, o, h, lo, c, v in rows:
        opened = int(ts) - size
        if opened % size or opened < first_open or opened > last_open:
            continue
        if vp._valid(o, h, lo, c, v):
            found[opened] = (opened, size, o, h, lo, c, v)
    return found


def build_payload(
    plan: dict[str, Any],
    instrument_id: str,
    *,
    reader: vp.Reader | None = None,
    catalog_dir: str = vp.CATALOG_DIR,
    fetch: vp.Fetcher = vp.default_fetch,
    clock: Callable[[], float] = time.monotonic,
    use_catalog: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """
    The native payload for `plan` (from `strategy.native_plan`) and a one-line outcome for the log;
    the payload is None when any timeframe cannot deliver its `need` contiguous klines.
    """
    began = clock()
    deadline = began + DEADLINE_S
    try:
        wanted = [
            (int(s["slot"]), int(s["step_ns"]), int(s["need"]), int(s["bars"]), int(s["cut_ns"]))
            for s in plan["slots"]
        ]
    except (KeyError, TypeError, ValueError):
        return None, "not available: bad plan"
    if not wanted:
        return None, "not needed: no higher timeframe"
    read = reader
    if read is None:

        def read(
            bar_type: str, a: int, b: int
        ) -> list[tuple[int, float, float, float, float, float]]:
            return vp.read_catalog_bars(catalog_dir, bar_type, a, b)

    bybit = vp.BybitKlines(
        instrument_id,
        fetch=fetch,
        clock=clock,
        deadline=deadline,
        max_requests=MAX_REQUESTS,
        max_klines=MAX_KLINES,
    )
    slots: dict[int, dict[str, Any]] = {}
    notes: list[str] = []
    for slot, size, need, count, cut in wanted:
        name = vp.SHORT_NAMES.get(size // NS, f"{size // NS}s")
        if size // NS not in vp.INTERVALS or cut % size or need < 1:
            return None, f"not available: {name} is not a kline size Bybit offers"
        first_open = cut - count * size
        last_open = cut - size
        got: dict[int, vp.Kline] = {}
        from_catalog = from_bybit = 0
        if use_catalog and clock() < deadline:
            got = _read_slot(read, instrument_id, size, first_open, last_open)
            from_catalog = len(got)
        missing = [o for o in range(first_open, last_open + 1, size) if o not in got]
        if missing:
            extra = bybit.get(size, min(missing), max(missing))
            for opened, k in extra.items():
                if opened not in got:
                    got[opened] = k
                    from_bybit += 1
        # the longest run of klines that ends at the cut-over, with no hole
        run: list[vp.Kline] = []
        opened = last_open
        while opened >= first_open and opened in got:
            run.append(got[opened])
            opened -= size
        run.reverse()
        if len(run) < need:
            why = f"; Bybit: {bybit.errors[-1]}" if bybit.errors else ""
            return (
                None,
                f"not available: {name} has {len(run)} contiguous klines up to the last closed "
                f"bar, {need} needed (catalog {from_catalog}, Bybit {from_bybit}{why})",
            )
        slots[slot] = {
            "cut_ns": cut,
            "bars": [(k[0] + size, k[2], k[3], k[4], k[5], k[6]) for k in run],
        }
        notes.append(f"{name} x{len(run)} (catalog {from_catalog}, Bybit {from_bybit})")
    return {"slots": slots}, f"{', '.join(notes)}; {clock() - began:.2f} s"


def begin(
    strategy: object,
    *,
    environment_ok: bool,
    instrument_id: str,
    now_ns: int | None = None,
    catalog_dir: str = vp.CATALOG_DIR,
    reader: vp.Reader | None = None,
    fetch: vp.Fetcher = vp.default_fetch,
    clock: Callable[[], float] = time.monotonic,
    join_timeout: float = DEADLINE_S + 5.0,
) -> vp.PendingPrep | str:
    """
    Start the native higher-timeframe preparation (Patch 3.0: the non-blocking form of `attach`): a
    `vp.PendingPrep` to finish on the strategy's own thread, or a final one-line outcome. Never raises.
    """
    plan_fn = getattr(strategy, "native_plan", None)
    set_fn = getattr(strategy, "native_set", None)
    if not callable(plan_fn) or not callable(set_fn):
        return "none (the strategy has a single timeframe or volume blocks)"
    began = clock()
    try:
        if not environment_ok:
            outcome = "skipped: only paper and mainnet read the market data the catalog holds"
            LOG.info("Native warm-up %s", outcome)
            return outcome
        now = time.time_ns() if now_ns is None else now_ns
        plan = plan_fn(now - int(SAFETY_S * NS))
        return vp.PendingPrep(
            label="Native warm-up",
            fallback="falling back to the aggregated warm-up",
            thread_name="native-warmup",
            set_fn=set_fn,
            build=lambda: build_payload(
                plan,
                instrument_id,
                reader=reader,
                catalog_dir=catalog_dir,
                fetch=fetch,
                clock=clock,
            ),
            clock=clock,
            join_timeout=join_timeout,
            began=began,
        )
    except Exception as exc:
        LOG.exception("Native warm-up failed; falling back to the aggregated warm-up")
        return f"failed: {exc}"


def attach(
    strategy: object,
    *,
    environment_ok: bool,
    instrument_id: str,
    now_ns: int | None = None,
    catalog_dir: str = vp.CATALOG_DIR,
    reader: vp.Reader | None = None,
    fetch: vp.Fetcher = vp.default_fetch,
    clock: Callable[[], float] = time.monotonic,
    join_timeout: float = DEADLINE_S + 5.0,
) -> str:
    """
    Prepare the native higher-timeframe klines for `strategy` and hand them over with `native_set`.
    Returns a one-line outcome (also logged). Never raises; the strategy is left untouched unless a
    complete payload is ready.
    """
    pending = begin(
        strategy,
        environment_ok=environment_ok,
        instrument_id=instrument_id,
        now_ns=now_ns,
        catalog_dir=catalog_dir,
        reader=reader,
        fetch=fetch,
        clock=clock,
        join_timeout=join_timeout,
    )
    if isinstance(pending, str):
        return pending
    pending.wait()  # only THIS thread ever calls `native_set`
    return pending.finish()
