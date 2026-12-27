"""
Patch D26: catalog-first live warm-up of the strategy's BASE bar series.

Every generated strategy asks for its indicator history in `on_start` (`request_bars(bar_type, limit=N)`)
and the node's Bybit data client downloads that history from Bybit's public kline endpoint at every
start. Here the history comes from the local Data catalog first, and only the gaps are downloaded.

Delivery needs no compiler change (Patch 2.8 / 2.4d-2 style, but node side)
-------------------------------------------------------------------------
`begin(strategy, ...)` plans the series, patches the strategy's CLASS once (every deployment executes its
own copy of the compiled module, so the class is never shared, the pattern of `isolation.install`) and
starts a worker thread that builds the bars. The worker only reads the catalog and calls Bybit's public
klines; it never touches the strategy. On the strategy's own thread (rc9's Strategy is `unsendable`):

* `PendingPrep.finish()` stores the prepared bars on the strategy (`_catalog_warmup`).
* The class-level `request_bars` wrapper, when `on_start` asks for the base history, answers it with the
  prepared bars instead of a Bybit request: it builds the `Bar` objects and delivers them to the
  strategy's own `on_historical_bars` from a 1 ms clock alert, i.e. on the event-loop thread right after
  `on_start` has returned, exactly where the data client's response would arrive. The strategy cannot tell
  the difference (and Patch 2.8's `_warm_bars()` / Patch 2.4d-2's `_warm_feed` see one single call, as
  with a response): there is no double feed. Only the LAST `limit` bars are delivered.
* Anything unusual (no payload, other arguments, fewer bars than `limit`, a stale payload, a failed alert)
  leaves the call to the original `request_bars`: today's path, unchanged.
* Bars that closed between the preparation and `on_start` (a few seconds to half a minute of node
  start-up) are the "tail": at most `MAX_TAIL_BARS` of them are requested from the data client with a
  small `request_bars(limit=tail + 1)`; the `on_historical_bars` wrapper merges them behind the prepared
  bars so the strategy still gets ONE contiguous list. A tail that does not arrive complete is replaced by
  the full original request.

Second candles (INTERNAL 5/10/15/30 s) have no history request at all (Bybit has none): the strategy
warms up on live candles. The recorder stores these candles in the catalog, so the `on_start` wrapper
delivers the stored ones the same way (alert after `on_start`), when they are contiguous and recent
(`SECOND_MAX_AGE_S`). A strategy with volume blocks or a multi-timeframe graph keeps its own warm-up.

Interval mapping (the Bar type the strategy uses -> the catalog series; Bybit is only used for klines)
-----------------------------------------------------------------------------------------------------
* `N-MINUTE|HOUR|DAY-LAST-EXTERNAL` with a size Bybit offers as a kline (1/3/5/15/30 min, 1/2/4/6/12 h,
  1 day): the catalog series of the SAME bar type (the recorder's / the Data page's native klines),
  `ts_event` = open + interval; gaps from Bybit's native klines of that size. Never aggregated from
  1-minute bars: the live data client does not do that either.
* `N-SECOND-LAST-INTERNAL` (5/10/15/30 s): the stored candles of that bar type; no Bybit.
* Anything else: not handled here (the original request).

Safety (shares Patch 2.8's catalog reader and hardened Bybit client)
-------------------------------------------------------------------
Catalog read-only (shared lock); the only network use is Bybit's public `GET /v5/market/kline` on the
mainnet host (no key, no redirect, host checked, body capped), at most `MAX_REQUESTS` requests /
`MAX_KLINES` klines and `DEADLINE_S` seconds. Testnet is skipped. Nothing here raises into the caller.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import volume_prewarm as vp

LOG = logging.getLogger("catalog_warmup")

NS = vp.NS
DEADLINE_S = 20.0
MAX_REQUESTS = 12
MAX_KLINES = 5000
MAX_BARS = 5000  # a longer history is left to the data client
SLACK_BARS = 30  # history can grow by the bars that close between the plan and `on_start`
SAFETY_NS = 2 * NS  # the newest kline must have closed this long ago before it is asked for
MAX_TAIL_BARS = (
    10  # bars that closed between preparation and `on_start`, asked from the data client
)
SECOND_MAX_AGE_S = (
    180  # stored second candles must end this recently (a gap this short is accepted)
)
STATE_ATTR = "_catalog_warmup"
INSTALLED = "_catalog_warmup_installed"
STORED_SECOND_STEPS = (
    5,
    10,
    15,
    30,
)  # runtime_settings.SECOND_INTERVALS, the candles the recorder stores
CATALOG_DIR = vp.CATALOG_DIR

_BAR_TYPE = re.compile(
    r"^(?P<instrument>.+)-(?P<step>\d+)-(?P<agg>[A-Z]+)-(?P<price>[A-Z]+)-(?P<source>[A-Z]+)$"
)
_UNIT_S = {"SECOND": 1, "MINUTE": 60, "HOUR": 3600, "DAY": 86400}


@dataclass(frozen=True)
class Plan:
    """
    What to prepare: `count` bars of `bar_type` ending at the close `end_ns` (a multiple of `size_ns`).
    """

    kind: str  # "kline" (EXTERNAL, Bybit gap fill) or "second" (stored INTERNAL candles)
    bar_type: str
    instrument: str
    size_ns: int
    count: int  # bars wanted
    need: int  # bars the series must hold at least (equal to `count` for klines)
    end_ns: int


def parse_bar_type(text: str) -> dict[str, Any] | None:
    """
    `BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL` -> its parts, or None.
    """
    match = _BAR_TYPE.match(text.strip())
    if not match or match["agg"] not in _UNIT_S:
        return None
    return {
        "instrument": match["instrument"],
        "step": int(match["step"]),
        "agg": match["agg"],
        "price": match["price"],
        "source": match["source"],
    }


def series_size_ns(parts: dict[str, Any]) -> tuple[str, int] | None:
    """
    `(kind, size_ns)` of a bar type this module can serve, else None (see the interval mapping above).
    """
    seconds = parts["step"] * _UNIT_S[parts["agg"]]
    if parts["price"] != "LAST" or seconds <= 0:
        return None
    if parts["source"] == "EXTERNAL" and parts["agg"] != "SECOND" and seconds in vp.INTERVALS:
        return "kline", seconds * NS
    if (
        parts["source"] == "INTERNAL"
        and parts["agg"] == "SECOND"
        and seconds in STORED_SECOND_STEPS
    ):
        return "second", seconds * NS
    return None


# ---- the plan (pure; runs on the strategy's thread) -----------------------------------------------
def _module_globals(strategy: object) -> dict[str, Any]:
    import inspect

    init = inspect.unwrap(type(strategy).__init__)
    found = getattr(init, "__globals__", None)
    return found if isinstance(found, dict) else {}


def make_plan(
    strategy: object, now_ns: int, *, warmup_bars: int | None = None, bar_type: str | None = None
) -> tuple[Plan | None, str]:
    """
    The plan for `strategy`, or None and the reason. `warmup_bars` overrides the compiled module's
    `WARMUP_BARS` (tests).
    """
    raw = bar_type or str(getattr(strategy, "_bar_type", "") or "")
    parts = parse_bar_type(raw) if raw else None
    if parts is None:
        return None, "not available: the strategy's bar type is unknown"
    mapped = series_size_ns(parts)
    if mapped is None:
        return None, (
            f"not available: {parts['step']}-{parts['agg']}-{parts['price']}-{parts['source']} "
            "has no stored series"
        )
    kind, size = mapped
    g = _module_globals(strategy)
    warm = warmup_bars if warmup_bars is not None else g.get("WARMUP_BARS")
    if not isinstance(warm, int) or isinstance(warm, bool) or warm < 0:
        return None, "not available: the strategy's WARMUP_BARS is unknown"
    vol_plan = getattr(strategy, "vol_plan", None)
    native_plan = getattr(strategy, "native_plan", None)
    end = (now_ns - SAFETY_NS) // size * size
    if kind == "second":
        if callable(vol_plan) or callable(native_plan):
            return None, "not used: the strategy has its own volume / higher-timeframe warm-up"
        # the indicators are ready after WARMUP_BARS + 1 candles
        return Plan(kind, raw, parts["instrument"], size, warm + 5, warm + 1, end), "ok"
    count = warm + 5
    try:
        if callable(
            vol_plan
        ):  # Patch 2.8: after a kline pre-warm only part of the history is asked
            cut = int(vol_plan(now_ns)["cut_ns"])
            need = max(int(g.get("WARMUP_BARS_OTHER", 0) or 0), (now_ns - cut) // size + 2)
            persisted = int(getattr(strategy, "_pst_ts", 0) or 0)
            if persisted:
                need = max(need, (now_ns - persisted) // size + 2)
            count = need + 5 + SLACK_BARS
        elif callable(native_plan):  # Patch 2.4d-2: the history reaches back to the first cut-over
            planned = native_plan(now_ns - SAFETY_NS)
            back = (now_ns - int(planned["from_ns"])) // size
            count = max(int(planned["base_bars"]), back + 2) + 5 + SLACK_BARS
    except Exception as exc:
        return None, f"not available: the strategy's warm-up plan failed ({exc})"
    if count < 1:
        return None, "not needed: no history"
    if count > MAX_BARS:
        return None, f"not available: {count} bars are more than the {MAX_BARS} handled here"
    return Plan(kind, raw, parts["instrument"], size, count, count, end), "ok"


# ---- building the bars (worker thread: catalog + Bybit only) -----------------------------------------
def _read_series(
    read: vp.Reader, plan: Plan, first_open: int, last_open: int
) -> dict[int, vp.Kline]:
    size = plan.size_ns
    found: dict[int, vp.Kline] = {}
    for ts, o, h, lo, c, v in read(plan.bar_type, first_open + size, last_open + size):
        opened = int(ts) - size
        if opened % size or opened < first_open or opened > last_open:
            continue
        if vp._valid(o, h, lo, c, v):
            found[opened] = (opened, size, o, h, lo, c, v)
    return found


def build_payload(
    plan: Plan,
    *,
    reader: vp.Reader | None = None,
    catalog_dir: str | None = None,
    fetch: vp.Fetcher | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, Any] | None, str]:
    """
    The payload `{bar_type, instrument, size_ns, end_ns, bars: [(close_ns, o, h, l, c, v)], bybit: [close_ns],
    summary}` and a one-line outcome. The payload is None when the catalog (plus Bybit's gap fill) cannot
    deliver the whole contiguous series: the caller then keeps today's request.
    """
    began = clock()
    deadline = began + DEADLINE_S
    size = plan.size_ns
    last_open = plan.end_ns - size
    first_open = plan.end_ns - plan.count * size
    if plan.kind == "second":  # the newest stored candle may end a little before the start
        first_open -= -(-SECOND_MAX_AGE_S * NS // size) * size
    directory = catalog_dir if catalog_dir is not None else CATALOG_DIR
    read = reader
    if read is None:

        def read(
            bar_type: str, a: int, b: int
        ) -> list[tuple[int, float, float, float, float, float]]:
            return vp.read_catalog_bars(directory, bar_type, a, b)

    try:
        got = _read_series(read, plan, first_open, last_open)
    except Exception as exc:
        return None, f"catalog unreadable: {type(exc).__name__}: {exc}"[:200]
    if not got:
        return None, "catalog has no bars of this series"
    from_bybit: set[int] = set()
    errors: list[str] = []
    if plan.kind == "kline":
        missing = [o for o in range(first_open, last_open + 1, size) if o not in got]
        if missing:
            bybit = vp.BybitKlines(
                plan.instrument,
                fetch=fetch if fetch is not None else _default_fetch,
                clock=clock,
                deadline=deadline,
                max_requests=MAX_REQUESTS,
                max_klines=MAX_KLINES,
            )
            for lo, hi in vp._runs(
                missing, size
            ):  # exactly the holes, never the bars the catalog has
                for opened, k in bybit.get(size, lo, hi).items():
                    if opened not in got and first_open <= opened <= last_open:
                        got[opened] = k
                        from_bybit.add(opened + size)
            errors = list(dict.fromkeys(bybit.errors))
        run = [got[o] for o in range(first_open, last_open + 1, size) if o in got]
        if len(run) != plan.count:
            why = f"; Bybit: {'; '.join(errors)}" if errors else ""
            return None, (
                f"catalog incomplete: {len(run)} of {plan.count} bars (catalog "
                f"{len(got) - len(from_bybit)}, Bybit {len(from_bybit)}){why}"
            )
    else:  # stored second candles: the newest contiguous run, which must be recent
        latest = max(got)
        age = plan.end_ns - (latest + size)
        if age > SECOND_MAX_AGE_S * NS:
            return (
                None,
                f"stored candles end {age // NS} s before the start (more than {SECOND_MAX_AGE_S} s)",
            )
        run = []
        opened = latest
        while opened in got and len(run) < plan.count:
            run.append(got[opened])
            opened -= size
        run.reverse()
        if len(run) < plan.need:
            return None, f"stored candles: {len(run)} contiguous, {plan.need} needed"
    rows = [(k[0] + size, k[2], k[3], k[4], k[5], k[6]) for k in run]
    cat = len(rows) - len(from_bybit)
    summary = f"{cat} bars from catalog + {len(from_bybit)} from Bybit; prepared in {clock() - began:.2f} s"
    payload = {
        "bar_type": plan.bar_type,
        "instrument": plan.instrument,
        "kind": plan.kind,
        "size_ns": size,
        "end_ns": rows[-1][0],
        "bars": rows,
        "bybit": frozenset(from_bybit),
        "summary": summary,
    }
    return payload, summary


def _default_fetch(url: str, timeout: float) -> Any:
    return vp.default_fetch(url, timeout)  # looked up per call so that tests can replace it


# ---- delivery (the strategy's own thread) ------------------------------------------------------------
def _decimals(value: float) -> int:
    text = repr(float(value))
    if "e" in text or "E" in text or "." not in text:
        return 0
    return len(text.split(".", 1)[1].rstrip("0"))


def make_bars(strategy: Any, payload: dict[str, Any], rows: list[tuple]) -> list[Any]:
    """
    `Bar` objects for `rows` (`(close_ns, o, h, l, c, v)`), at the instrument's precision (inferred
    from the values when the instrument is not in the cache).
    """
    from nautilus_trader.model import Bar, BarType, InstrumentId, Price, Quantity

    price_precision = size_precision = None
    try:
        instrument = strategy.cache.instrument(InstrumentId.from_str(payload["instrument"]))
        if instrument is not None:
            price_precision = int(instrument.price_precision)
            size_precision = int(instrument.size_precision)
    except Exception:
        pass
    if price_precision is None:
        price_precision = min(9, max(_decimals(x) for r in rows for x in r[1:5]))
    if size_precision is None:
        size_precision = min(9, max(_decimals(r[5]) for r in rows))
    bar_type = BarType.from_str(payload["bar_type"])
    return [
        Bar(
            bar_type,
            Price(o, price_precision),
            Price(h, price_precision),
            Price(lo, price_precision),
            Price(c, price_precision),
            Quantity(v, size_precision),
            int(ts),
            int(ts),
        )
        for ts, o, h, lo, c, v in rows
    ]


class State:
    """
    One strategy's prepared warm-up (set by `PendingPrep.finish`, used by the class hooks; all of it on the
    strategy's thread).
    """

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.payload: dict[str, Any] | None = None
        self.note = ""  # why the original request runs (the log line)
        self.tail: dict[str, Any] | None = None  # bars requested from the data client, being merged
        self.seq = 0

    def set_payload(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    # -- helpers
    def _log(self, strategy: Any, text: str) -> None:
        try:
            strategy.log.info(text)
        except Exception:
            LOG.info("%s", text)

    def _line(self, rows: list[tuple], payload: dict[str, Any], extra_bybit: int = 0) -> str:
        filled = sum(1 for r in rows if r[0] in payload["bybit"])
        return (
            f"Warm-up: {len(rows) - filled} bars from catalog + {filled + extra_bybit} from Bybit"
        )

    def deliver(self, strategy: Any, payload: dict[str, Any], rows: list[tuple], line: str) -> bool:
        """
        Hand `rows` to the strategy's `on_historical_bars` from a clock alert (after `on_start` returned).
        False when the alert could not be set: the caller then keeps the original request.
        """
        try:
            bars = make_bars(strategy, payload, rows)
            self.seq += 1

            def fire(_event: Any = None, _bars: list[Any] = bars, _line: str = line) -> None:
                self._fire(strategy, _bars, _line)

            strategy.clock.set_time_alert_ns(
                f"catalog-warmup-{self.seq}", strategy.clock.timestamp_ns() + 1_000_000, fire
            )
            return True
        except Exception as exc:
            LOG.warning("Catalog warm-up: could not schedule the delivery: %s", exc)
            return False

    def _fire(self, strategy: Any, bars: list[Any], line: str) -> None:
        running = getattr(strategy, "is_running", None)
        if callable(running) and not running():
            return  # stopped meanwhile: a response would be dropped as well
        self._log(strategy, line)
        strategy.on_historical_bars(bars)

    # -- kline series: the answer to request_bars
    def answer_request(
        self,
        strategy: Any,
        base_request: Callable[..., Any],
        bar_type: Any,
        args: tuple,
        kwargs: dict,
    ) -> bool:
        """
        True when the request was answered from the prepared bars (nothing was sent to the data client for
        the part the prepared bars cover). False: the caller sends the original request.
        """
        payload = self.payload
        limit = kwargs.get("limit")
        if (
            payload is None
            or payload["kind"] != "kline"
            or args
            or set(kwargs) != {"limit"}
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or str(bar_type) != payload["bar_type"]
        ):
            if payload is None and self.note and str(bar_type) == self.plan.bar_type:
                self._log(strategy, f"Warm-up: Bybit ({self.note})")
                self.note = ""
            return False
        self.payload = None  # used once
        rows: list[tuple] = payload["bars"]
        if len(rows) < limit:
            self._log(
                strategy,
                f"Warm-up: Bybit (catalog incomplete: {len(rows)} of {limit} bars prepared)",
            )
            return False
        size = payload["size_ns"]
        newest = (strategy.clock.timestamp_ns() - SAFETY_NS) // size * size
        have = int(payload["end_ns"])
        rows = [r for r in rows if r[0] <= newest]
        gap = (newest - have) // size
        if gap > MAX_TAIL_BARS or len(rows) < limit:
            self._log(strategy, "Warm-up: Bybit (catalog incomplete: prepared bars are stale)")
            return False
        if gap <= 0:
            chosen = rows[-limit:]
            return self.deliver(strategy, payload, chosen, self._line(chosen, payload))
        # bars closed since the preparation: ask the data client for just those
        self.tail = {
            "payload": payload,
            "rows": rows,
            "limit": limit,
            "have": have,
            "newest": newest,
            "size": size,
            "bar_type": bar_type,
        }
        try:
            base_request(strategy, bar_type, limit=gap + 1)
        except Exception:
            self.tail = None
            raise
        return True

    def merge_tail(
        self, strategy: Any, base_request: Callable[..., Any], bars: Any
    ) -> list[Any] | None:
        """
        The response to the small tail request: the prepared bars plus the tail as ONE list for the strategy's
        `on_historical_bars`, or None when the response was something else / the tail was incomplete (the
        full original request is then sent and nothing is delivered now).
        """
        tail, self.tail = self.tail, None
        if tail is None:
            return None
        try:
            size, have, newest = tail["size"], tail["have"], tail["newest"]
            arrived = {int(b.ts_event): b for b in bars}
            wanted = list(range(have + size, newest + size, size))
            if any(ts not in arrived for ts in wanted):
                raise ValueError(
                    f"{sum(ts in arrived for ts in wanted)} of {len(wanted)} tail bars"
                )
            payload = tail["payload"]
            rows = tail["rows"]
            keep = tail["limit"] - len(wanted)
            prefix = make_bars(strategy, payload, rows[-keep:]) if keep > 0 else []
            merged = [*prefix, *(arrived[ts] for ts in wanted)][-tail["limit"] :]
            if len(merged) != tail["limit"]:
                raise ValueError("not enough bars")
            line = self._line(rows[-keep:] if keep > 0 else [], payload, extra_bybit=len(wanted))
            self._log(strategy, line)
            return merged
        except Exception as exc:
            self._log(strategy, f"Warm-up: Bybit (catalog incomplete: tail {exc})")
            base_request(strategy, tail["bar_type"], limit=tail["limit"])
            return None

    # -- second candles: delivered after on_start
    def after_start(self, strategy: Any) -> None:
        payload, self.payload = self.payload, None
        if payload is None or payload["kind"] != "second":
            return
        cfg = getattr(strategy, "config", None)
        if not getattr(cfg, "request_warmup", True):
            return
        age = strategy.clock.timestamp_ns() - int(payload["end_ns"])
        if age > (SECOND_MAX_AGE_S + 60) * NS:
            self._log(
                strategy,
                f"Warm-up: live candles only (stored candles are {age // NS} s old at the start)",
            )
            return
        rows = payload["bars"]
        if not self.deliver(
            strategy, payload, rows, f"Warm-up: {len(rows)} stored second candles from catalog"
        ):
            self._log(
                strategy, "Warm-up: live candles only (stored candles could not be delivered)"
            )


def _method(cls: type, name: str) -> Callable[..., Any] | None:
    found = getattr(cls, name, None)
    return found if callable(found) else None


def install(strategy: Any, plan: Plan) -> State | None:
    """
    Patch the strategy's class once (`request_bars`, `on_historical_bars`, `on_start`) and give this instance
    its `State`. Returns None when the strategy cannot be instrumented (the original path then runs).
    """
    cls = type(strategy)
    try:
        state = State(plan)
        setattr(strategy, STATE_ATTR, state)
    except Exception:
        LOG.warning("Catalog warm-up: could not attach to %s", cls.__name__)
        return None
    if cls.__dict__.get(INSTALLED):
        return state
    base_request = _method(cls, "request_bars")
    base_history = _method(cls, "on_historical_bars")
    base_start = _method(cls, "on_start")
    if base_request is None or base_history is None or base_start is None:
        return None

    def request_bars(self: Any, bar_type: Any, *args: Any, **kwargs: Any) -> Any:
        st = getattr(self, STATE_ATTR, None)
        if st is not None:
            try:
                if st.answer_request(self, base_request, bar_type, args, kwargs):
                    return None
            except Exception as exc:
                LOG.warning("Catalog warm-up: falling back to the data client's request: %s", exc)
                st.tail = None
        return base_request(self, bar_type, *args, **kwargs)

    def on_historical_bars(self: Any, bars: Any) -> Any:
        st = getattr(self, STATE_ATTR, None)
        if st is not None and st.tail is not None:
            merged = st.merge_tail(self, base_request, bars)
            if merged is None:
                return None
            bars = merged
        return base_history(self, bars)

    def on_start(self: Any) -> Any:
        result = base_start(self)
        st = getattr(self, STATE_ATTR, None)
        if st is not None and getattr(self, "_start_refused", None):
            st.payload = None  # the start guard refused this strategy: it is inert, feed it nothing
            return result
        if st is not None and st.plan.kind == "second":
            try:
                st.after_start(self)
            except Exception as exc:
                LOG.warning("Catalog warm-up: stored second candles not delivered: %s", exc)
        return result

    for fn, name in (
        (request_bars, "request_bars"),
        (on_historical_bars, "on_historical_bars"),
        (on_start, "on_start"),
    ):
        fn.__name__ = name
    cls.request_bars = request_bars  # type: ignore[attr-defined]
    cls.on_historical_bars = on_historical_bars  # type: ignore[attr-defined]
    cls.on_start = on_start  # type: ignore[attr-defined]
    setattr(cls, INSTALLED, True)
    return state


# ---- the node's entry points -----------------------------------------------------------------------------
class CatalogPrep(vp.PendingPrep):
    """
    `PendingPrep` that also tells the strategy's state why no prepared bars exist (the log line).
    """

    def __init__(self, state: State, **kwargs: Any) -> None:
        self._state = state
        super().__init__(**kwargs)

    def finish(self) -> str:
        outcome = super().finish()
        if self._state.payload is None:
            self._state.note = "catalog incomplete" if outcome.startswith("catalog") else outcome
        return outcome


def begin(
    strategy: object,
    *,
    environment_ok: bool,
    instrument_id: str = "",
    bar_type: str | None = None,
    now_ns: int | None = None,
    catalog_dir: str | None = None,
    reader: vp.Reader | None = None,
    fetch: vp.Fetcher | None = None,
    clock: Callable[[], float] = time.monotonic,
    join_timeout: float = DEADLINE_S + 5.0,
    warmup_bars: int | None = None,
) -> vp.PendingPrep | str:
    """
    Start the catalog-first base warm-up for `strategy`: a `PendingPrep` to finish on this thread, or a final
    one-line outcome. Never raises; the strategy is left untouched unless a payload is delivered.
    """
    del instrument_id  # the bar type names the instrument
    began = clock()
    try:
        if not environment_ok:
            outcome = "skipped: only paper and mainnet read the market data the catalog holds"
            LOG.info("Catalog warm-up %s", outcome)
            return outcome
        now = time.time_ns() if now_ns is None else now_ns
        plan, why = make_plan(strategy, now, warmup_bars=warmup_bars, bar_type=bar_type)
        if plan is None:
            LOG.info("Catalog warm-up %s", why)
            return why
        state = install(strategy, plan)
        if state is None:
            return "not available: the strategy cannot be instrumented"
        return CatalogPrep(
            state,
            label="Catalog warm-up",
            fallback="falling back to the data client's history request",
            thread_name="catalog-warmup",
            set_fn=state.set_payload,
            build=lambda: build_payload(
                plan, reader=reader, catalog_dir=catalog_dir, fetch=fetch, clock=clock
            ),
            clock=clock,
            join_timeout=join_timeout,
            began=began,
        )
    except Exception as exc:
        LOG.exception("Catalog warm-up failed; falling back to the data client's history request")
        return f"failed: {exc}"


def attach(strategy: object, **kwargs: Any) -> str:
    """
    `begin` + wait + hand over (the single engine's start-up path). Returns the one-line outcome.
    """
    pending = begin(strategy, **kwargs)
    if isinstance(pending, str):
        return pending
    pending.wait()
    return pending.finish()
