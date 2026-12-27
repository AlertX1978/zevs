"""
Patch D45: supplementary coins (Market bars blocks) in the generated strategy.

A graph may carry up to three `market_bars` blocks: bars of ANOTHER coin that the strategy only reads
(indicators, conditions, Kronos, Volume Profile on that coin's candles). This module holds the text and the
small emitters of the runtime that serves them; `codegen.py` wires them in ONLY for a graph that uses
such a block (every other graph compiles to the same module as before apart from the version lines).

What always means the traded coin
---------------------------------
Orders, sizing, stop loss, take profit, trailing, break-even, cooldown, time exit, bar counts, `_last_ts`,
`_last_close`, the mark-price exits, the telemetry candles and the Calculus built-ins (`close`, `open`,
`high`, `low`, `volume`, `position_qty`, `entry_price`). A feed bar only ever reaches the functions of
ITS clocks (`_process_tf<10 x feed + slot>`), which hold their outputs for the trigger evaluation exactly
like the functions of the longer timeframes of the Bars block.

Same-instant rule (deterministic, identical in a backtest and live)
-------------------------------------------------------------------
At one close time T every feed's bars (and the timeframes built from them) are processed BEFORE the traded
coin's bar. The engine's delivery order of bars with the same timestamp is not defined (it follows the order
of the `add_data` calls in a backtest, and the network in live), so the strategy does not rely on it:

* a main bar closing at T arrives while some feed, whose base grid contains T (T is a multiple of the feed's
  bar length), has not delivered its bar of T yet: the bar is KEPT and a one-shot time alert
  `FEED_SYNC_WAIT_NS` = min(2 s, main base bar length / 4) later is set;
* the kept bar is processed when every expected feed bar has arrived, or when the alert fires, whichever
  is first (a hole in a feed's series costs the wait, nothing else);
* a later main bar flushes a kept one first: main bars never overtake each other;
* a feed bar that arrives after the main bar it belongs to was processed is applied on arrival (the next
  evaluation sees it) and counted as late (`feed_status()["late"]`);
* mark-price exits have their own timer and are never deferred.

History contract (called by the backtest runner (D45b) and the live node (D45c))
-------------------------------------------------------------------------------
`strategy.feeds_plan(ref_ns)` (pure) describes what each feed needs; `strategy.feeds_set(payload)` hands the
history over BEFORE `on_start` runs. The main history (live: `on_historical_bars`) and the feed histories are
then merged in time order, feeds first at equal times, so the state at the first live evaluation equals a
strategy that ran through that history. Live bars (of any series) that arrive before the history is done
are held and applied afterwards in order. Without a handed-over history a LIVE start (history requested)
refuses to run (`on_start` stops with an error: it would trade blind); a backtest (no history requested)
runs and the feed blocks have no value until their windows fill. The exact shapes are in `feeds_plan` /
`_feeds_accept` below.
"""

from __future__ import annotations

from typing import Any

SYNC_WAIT_MAX_NS = 2_000_000_000
HOLD_MAX = 5000  # live bars kept while the history has not arrived (then the oldest are dropped)
MARGIN = 2  # bars requested beyond the need (like the native klines of Patch 2.4d-2)
HISTORY_WAIT_MIN_NS = 60_000_000_000  # a live start waits at least this long for the history


def history_wait_ns(main_base_ns: int) -> int:
    """
    The deadline of the live history wait: max(60 s, 3 x the main base bar length).
    """
    return max(HISTORY_WAIT_MIN_NS, 3 * main_base_ns)


def sync_wait_ns(main_base_ns: int) -> int:
    """
    The longest a main bar waits for a feed bar of the same close time: min(2 s, base bar length / 4).
    """
    return min(SYNC_WAIT_MAX_NS, main_base_ns // 4)


def module_constants(
    rows: list[dict[str, Any]],
    built: dict[int, list[tuple[int, int]]],
    base_clocks: dict[int, int],
    main_base_ns: int,
    lit: Any,
    main_history: bool = True,
) -> list[str]:
    """
    The module-level lines: `FEEDS` and the constants of the same-instant rule and the history.
    `built[feed]` lists `(clock, bar length ns)` of the timeframes built from the feed's base series.
    """
    body = []
    for r in rows:
        extra = ", ".join(f"({lit(c)}, {lit(ns)})" for c, ns in built[r["index"]])
        body.append(
            f"({lit(r['index'])}, {lit(r['instrument_id'])}, {lit(r['bar_type'])}, "
            f"{lit(r['base_ns'])}, {lit(r['history_bars'])}, {lit(base_clocks[r['index']])}, "
            f"({extra}{',' if built[r['index']] else ''}))"
        )
    return [
        "# Patch D45 supplementary coins: (feed number, instrument, base bar type, base bar length ns,",
        "# history bars needed, clock of the base series, ((clock, bar length ns) of the built timeframes))",
        "FEEDS = (" + ", ".join(body) + ",)",
        f"FEED_SPAN_NS = {lit(int(rows[0]['span_ns']))}  # one time span: every history covers it",
        f"FEED_SYNC_WAIT_NS = {lit(sync_wait_ns(main_base_ns))}  # a main bar waits this long for a feed bar",
        f"FEED_MARGIN = {MARGIN}  # bars requested beyond the need",
        f"FEED_MAIN_HISTORY = {lit(main_history)}  # the traded coin's history is requested (not for second candles)",
        f"FEED_HOLD_MAX = {HOLD_MAX}  # live bars held while the history has not arrived",
        f"FEED_HISTORY_WAIT_NS = {lit(history_wait_ns(main_base_ns))}  # ... at most this long (then cold)",
    ]


def init_lines(
    rows: list[dict[str, Any]], built: dict[int, list[tuple[int, int]]], base_clocks: dict[int, int]
) -> list[str]:
    """
    `__init__` lines (indent 2 added by the caller).
    """
    aggs = ", ".join(
        f"{r['index']}: ["
        + ", ".join(f"({c}, _Aggregator({ns}, {r['base_ns']}))" for c, ns in built[r["index"]])
        + "]"
        for r in rows
    )
    last = ", ".join(f"{r['index']}: 0" for r in rows)
    return [
        "self._fd_ids = {n: InstrumentId.from_str(iid) for n, iid, _bt, _ns, _b, _c, _t in FEEDS}",
        "self._fd_bt = {n: BarType.from_str(bt) for n, _iid, bt, _ns, _b, _c, _t in FEEDS}",
        "self._fd_types = {bt: n for n, bt in self._fd_bt.items()}  # bar type -> feed number",
        f"self._fd_aggs = {{{aggs}}}  # feed -> [(clock, aggregator)] of the built timeframes",
        f"self._fd_last = {{{last}}}  # close time of the last base bar of each feed",
        "self._fd_payload = None  # the history handed over (feeds_set)",
        "self._fd_rows = None  # the validated history, replayed once",
        "self._fd_wait = False  # live: the history has not arrived, live bars are held",
        "self._fd_hold: list = []  # (close ns, 0 feed / 1 main, feed, bar) held bars",
        "self._fd_hold_dropped = 0",
        f"self._fd_late = {{{last}}}  # feed bars that arrived after their main bar was processed",
        "self._fd_deferred = 0  # main bars kept for a feed bar",
        "self._fd_timeouts = 0  # ... of which the wait ended with the alert (a hole or a late bar)",
        "self._fd_ignored = 0  # bars of an unknown series",
        "self._fd_skip = False  # a flatten-only start closes the position and ignores the other coins",
        "self._fd_refused = False  # the start was refused: on_stop must not touch the clock",
        "self._fd_deadline = False  # the live history deadline alert is set",
        "self._pend = None  # the kept main bar",
        "self._pend_seq = 0",
        "self._pend_name = ''",
        "self._main_done_ts = 0  # close time of the last main bar that was processed",
    ]


def dispatch_lines(clocks: list[int]) -> list[str]:
    """
    The body of `_feed_tf` (indent 2 added by the caller): one branch per feed clock that has a function.
    """
    lines: list[str] = []
    for k, clock in enumerate(clocks):
        lines.append(f"{'if' if k == 0 else 'elif'} clock == {clock}:")
        lines.append(f"    self._process_tf{clock}(bar)")
    if not lines:
        lines.append("pass")
    return lines


METHODS = r"""
def feeds_plan(self, ref_ns: int) -> dict:
    # Patch D45 (pure): the history each supplementary coin needs, ending at its last bar boundary at or
    # before `ref_ns` (live: now - 2 s; a backtest: its first bar's open). `bars` is what to hand over (the
    # need plus FEED_MARGIN), `from_ns` the earliest instant any of them reaches back to.
    feeds = []
    for number, instrument_id, bar_type, base_ns, bars, _clock, _built in FEEDS:
        feeds.append(
            {
                "feed": number,
                "instrument_id": instrument_id,
                "bar_type": bar_type,
                "base_ns": base_ns,
                "need": bars,
                "bars": bars + FEED_MARGIN,
                "cut_ns": ref_ns // base_ns * base_ns,
            }
        )
    return {
        "feeds": feeds,
        "span_ns": FEED_SPAN_NS,
        "main_bars": WARMUP_BARS,
        "from_ns": min(f["cut_ns"] - f["bars"] * f["base_ns"] for f in feeds),
    }

def feeds_set(self, payload) -> None:
    # {"feeds": {<feed number or its text>: {"cut_ns": int, "bars": [[close_ns, o, h, l, c, v], ...]}}}
    # the closed base bars of each feed in time order, every close on the feed's grid and not after
    # `cut_ns`; handed over before on_start (the strategy validates it again)
    self._fd_payload = payload

def feed_status(self) -> dict:
    # counters for the node / telemetry; read only
    return {
        "late": dict(self._fd_late),
        "deferred": self._fd_deferred,
        "timeouts": self._fd_timeouts,
        "ignored": self._fd_ignored,
        "waiting_for_history": self._fd_wait,
        "held": len(self._fd_hold),
        "held_dropped": self._fd_hold_dropped,
    }

def _feeds_accept(self, payload):
    # the validated history {feed: [bar, ...]}, or None (nothing / unusable: the reason is logged)
    if not payload:
        return None
    try:
        table = payload["feeds"]
        out = {}
        for number, _iid, _bt, base_ns, bars, _clock, _built in FEEDS:
            entry = table.get(number)
            if entry is None:
                entry = table[str(number)]
            cut = int(entry["cut_ns"])
            if cut % base_ns:
                raise ValueError(f"feed {number}: the cut is not on the bar grid")
            built = []
            last = 0
            for row in entry["bars"]:
                ts = int(row[0])
                if ts <= last or ts % base_ns or ts > cut:
                    raise ValueError(f"feed {number}: the bars are not ascending on the grid up to the cut")
                last = ts
                built.append(
                    _AggBar(float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]), ts)
                )
            if len(built) < bars:
                self.log.warning(
                    f"Supplementary coin {number}: {len(built)} history bars, {bars} needed; its blocks "
                    "have no value until their windows fill"
                )
            out[number] = built
        return out
    except Exception as exc:
        self.log.warning(f"Supplementary coin history rejected: {type(exc).__name__}: {exc}")
        return None

def _feeds_real(self, rows):
    # the history as REAL Nautilus bars of each feed's base series (VWAP calls `handle_bar` with the Bar
    # object itself); prices and quantities on the instrument's own grid. None: unusable (logged).
    try:
        out = {}
        for number, bars in rows.items():
            inst = self.cache.instrument(self._fd_ids[number])
            bar_type = self._fd_bt[number]
            out[number] = [
                Bar(
                    bar_type,
                    inst.make_price(b.open),
                    inst.make_price(b.high),
                    inst.make_price(b.low),
                    inst.make_price(b.close),
                    inst.make_qty(b.volume),
                    b.ts_event,
                    b.ts_event,
                )
                for b in bars
            ]
        return out
    except Exception as exc:
        self.log.warning(f"Supplementary coin history could not be built: {type(exc).__name__}: {exc}")
        return None

def _feeds_start(self) -> bool:
    # on_start, first: every other coin must be known, the history must have been handed over (live) and
    # the feeds' bars are subscribed. False: the strategy stops.
    if self._flatten_only:
        # "stop and flatten" only closes the traded coin's position: it needs no other coin, and a position
        # must never stay open because a history could not be had
        self._fd_skip = True
        return True
    for number, instrument_id, _bt, _ns, _bars, _clock, _built in FEEDS:
        if self.cache.instrument(self._fd_ids[number]) is None:
            self.log.error(f"Instrument {instrument_id} (supplementary coin) is not in the cache; stopping")
            return False
    rows = self._feeds_accept(self._fd_payload)
    self._fd_payload = None
    if rows is not None:
        rows = self._feeds_real(rows)
    if self.config.request_warmup:
        if rows is None:
            self.log.error(
                "The history of the supplementary coins was not handed over: a live start without it "
                "would trade blind; stopping"
            )
            return False
        # the live bars wait for the merge with the traded coin's history; second candles have none, the
        # feeds' history is replayed at once
        self._fd_wait = FEED_MAIN_HISTORY
        if self._fd_wait:  # never wait for ever: a history request that is never answered ends cold
            self._fd_deadline = True
            self.clock.set_time_alert_ns(
                "feeds-history-deadline",
                self.clock.timestamp_ns() + FEED_HISTORY_WAIT_NS,
                lambda event: self._on_history_deadline(),
            )
    elif rows is None:
        self.log.warning(
            "No history of the supplementary coins was handed over: their blocks have no value until "
            "their windows fill from the bars of this run"
        )
    self._fd_rows = rows
    for number in self._fd_bt:
        self.subscribe_bars(self._fd_bt[number])
    return True

def _feeds_refuse(self) -> None:
    # stopping from inside on_start re-enters the component: stop right after it has returned; `on_stop`
    # must not cancel timers then (it would run inside the timer callback that stops the strategy)
    self._fd_refused = True
    self.clock.set_time_alert_ns(
        "feeds-stop", self.clock.timestamp_ns() + 1, lambda event: self.stop()
    )

def _feeds_begin(self) -> None:
    # end of on_start: a run without a history request (a backtest) replays the feeds' history now; live,
    # on_historical_bars merges it with the main history
    if self._fd_wait or self._fd_rows is None:
        return
    rows, self._fd_rows = self._fd_rows, None
    self._feeds_replay([], rows)

def _feeds_replay(self, main_bars, rows) -> int:
    # the history in time order, the supplementary coins first at the same instant; returns the number of
    # main bars fed. Nothing trades in it (live=False).
    events = [(int(b.ts_event), 1, 0, b) for b in main_bars]
    for number, bars in (rows or {}).items():
        events.extend((int(b.ts_event), 0, number, b) for b in bars)
    events.sort(key=lambda ev: (ev[0], ev[1], ev[2]))
    fed = 0
    for _ts, kind, number, bar in events:
        if kind:
            self._process(bar, False)
            fed += 1
        else:
            self._feed_process(number, bar, False)
    return fed

def _on_history_deadline(self) -> None:
    # the history never came: run cold like before supplementary coins existed (the feeds' own history is
    # replayed, the held bars are applied; the indicator gate keeps entries out); a late answer is harmless
    # because `_process` skips bars older than the last one
    self._fd_deadline = False
    if not self._fd_wait:
        return
    self.log.error(
        "The history of the traded coin did not arrive in time: continuing without it (the blocks fill "
        "from live bars)"
    )
    rows, self._fd_rows = self._fd_rows, None
    self._feeds_replay([], rows)
    self._feeds_released()

def _feeds_released(self) -> None:
    # the history is done: live bars that arrived meanwhile are applied now, in order
    self._fd_wait = False
    if self._fd_deadline:
        self._fd_deadline = False
        try:
            self.clock.cancel_timer("feeds-history-deadline")
        except Exception:
            pass
    held, self._fd_hold = self._fd_hold, []
    held.sort(key=lambda ev: (ev[0], ev[1], ev[2]))
    for _ts, kind, number, bar in held:
        if kind:
            self._main_in(bar)
        else:
            self._feed_live(number, bar)

def _hold(self, kind: int, number: int, bar) -> None:
    self._fd_hold.append((int(bar.ts_event), kind, number, bar))
    if len(self._fd_hold) > FEED_HOLD_MAX:
        del self._fd_hold[0]
        self._fd_hold_dropped += 1

def _feed_in(self, bar) -> None:
    # a bar of a series other than the traded coin's: a feed's base series, or something unknown
    number = self._fd_types.get(bar.bar_type)
    if number is None:
        self._fd_ignored += 1
        return
    if self._fd_wait:
        self._hold(0, number, bar)
        return
    self._feed_live(number, bar)

def _feed_live(self, number: int, bar) -> None:
    ts = int(bar.ts_event)
    pend = self._pend
    if pend is not None and ts > int(pend.ts_event):
        # a feed bar NEWER than the kept main bar (its own feed had a hole at that instant, or a burst of
        # held / backlog bars is being applied): the kept bar is evaluated first, without it, never with it
        self._fd_timeouts += 1
        self._flush_pending()
    if ts <= self._main_done_ts and ts > self._fd_last[number]:
        self._fd_late[number] += 1  # its main bar was processed without it: the next evaluation sees it
    self._feed_process(number, bar, True)
    pend = self._pend
    if pend is not None and not self._feeds_missing(int(pend.ts_event)):
        self._flush_pending()

def _feed_process(self, number: int, bar, live: bool) -> None:
    # one closed base bar of a feed: its own base timeframe and the timeframes built from it
    ts = int(bar.ts_event)
    if ts <= self._fd_last[number]:
        return
    self._fd_last[number] = ts
    self._kr_live = live
    events = [(FEEDS[number - 1][5], bar)]
    for clock, agg in self._fd_aggs[number]:
        events.extend((clock, done) for done in agg.push(bar))
    if len(events) > 1:
        events.sort(key=lambda ev: int(ev[1].ts_event))
    for clock, tf_bar in events:
        self._feed_tf(clock, tf_bar)

def _feeds_missing(self, ts: int) -> bool:
    # a feed whose base grid contains `ts` has not delivered its bar of that instant
    if self._fd_skip:
        return False
    for number, _iid, _bt, base_ns, _bars, _clock, _built in FEEDS:
        if ts % base_ns == 0 and self._fd_last[number] < ts:
            return True
    return False

def _main_in(self, bar) -> None:
    # a closed bar of the traded coin: the same-instant rule (see the module doc of compiler/feeds.py)
    if self._fd_wait:
        self._hold(1, 0, bar)
        return
    if self._pend is not None:
        self._flush_pending()  # main bars never overtake each other
    if self._feeds_missing(int(bar.ts_event)):
        self._pend = bar
        self._fd_deferred += 1
        self._pend_seq += 1
        seq = self._pend_seq
        self._pend_name = f"feed-sync-{seq}"
        self.clock.set_time_alert_ns(
            self._pend_name,
            self.clock.timestamp_ns() + FEED_SYNC_WAIT_NS,
            lambda event, seq=seq: self._on_sync_alert(seq),
        )
        return
    self._run_main(bar)

def _on_sync_alert(self, seq: int) -> None:
    if self._pend is not None and seq == self._pend_seq:
        self._fd_timeouts += 1
        self._flush_pending(False)

def _flush_pending(self, cancel: bool = True) -> None:
    bar, self._pend = self._pend, None
    if bar is None:
        return
    if cancel:
        try:
            self.clock.cancel_timer(self._pend_name)
        except Exception:
            pass
    self._run_main(bar)
"""

# `on_bar` of a graph with supplementary coins: the traded coin's series takes the old path (through the
# same-instant rule), a feed's series goes to `_feed_in`
ON_BAR_OLD = "    def on_bar(self, bar: Bar) -> None:\n        @@FIRSTBAR@@\n        self._process(bar, True)\n"
ON_BAR_NEW = (
    "    def on_bar(self, bar: Bar) -> None:\n"
    "        if bar.bar_type != self._bar_type:\n"
    "            self._feed_in(bar)\n"
    "            return\n"
    "        @@FIRSTBAR@@\n"
    "        self._main_in(bar)\n"
    "\n"
    "    def _run_main(self, bar: Bar) -> None:\n"
    "        self._main_done_ts = int(bar.ts_event)\n"
    "        self._process(bar, True)\n"
)
