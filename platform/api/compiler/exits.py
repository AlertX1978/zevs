"""
Live exits (Patch 2.7): the text of the stop loss / take profit / armed trailing exit machinery that
is emitted into a generated strategy, only for graphs that have at least one of those blocks.

Three ways the same generated module runs its exits, picked once in `__init__`:

* ``mark``  (the live node on a LINEAR / INVERSE contract): the strategy subscribes to the Bybit mark
  price (`subscribe_mark_prices` / `on_mark_price`) and a 1-second timer evaluates the LATEST mark
  price against the stop loss, take profit and trailing levels. A mark price that is older than
  10 s (or none yet) hands the exits back to the bar-close check (bar high / low) until it returns.
  While the feed is fresh the bar close does not test the levels (one price source at a time).
* ``bar``   (live on a contract without a mark price, e.g. SPOT): the bar-close check of Patch 2.3.
* ``level`` (backtests, ``level_exits`` option set by the worker): the engine only has bars, so the
  stop / take profit / trail levels rest in the simulated exchange as reduce-only STOP_MARKET /
  MARKET_IF_TOUCHED orders that the bar's open-high-low-close path triggers: the exit fills at the
  level, or at the open when the bar gaps through it. The bar-close check stays as a safety net.

Everything here is static text (no user value is ever interpolated); the compiler only swaps the
`@@...@@` placeholders for validated literals or generated identifiers.
"""

from __future__ import annotations

MARK_STALE_S = 10  # no mark price for longer than this (with a position open): bar-close fallback
MARK_EVAL_S = 1  # the exits are evaluated at most once per second


CONSTANTS = f"""MARK_EVAL_NS = {MARK_EVAL_S * 1_000_000_000:_}  # live exits: evaluated at most once a second
MARK_STALE_NS = {MARK_STALE_S * 1_000_000_000:_}  # no mark price for this long: bar-close fallback"""

# ---- the stop loss / take profit step (no trailing exit) -----------------------------------------
PLAIN_STOPS = """
    def _check_stops(self, bar: Bar) -> None:
        # bar close: the levels are tested against the bar high / low unless the live mark price
        # (checked once a second) is alive and owns the exits
        if self._mark_exits:
            if self._mark_fresh():
                return
            self._mark_stale_check()
        self._stops_step(float(bar.high), float(bar.low), float(bar.close), False)

    def _stops_step(self, high: float, low: float, price: float, live: bool) -> None:
        for pos in self.cache.positions_open(
            instrument_id=self._instrument_id,
            strategy_id=self.strategy_id,
        ):
            entry = float(pos.avg_px_open)
            if entry <= 0:
                continue
            is_long = pos.signed_qty > 0
            sl = GRAPH_STOP_LOSS_PCT
            tp = GRAPH_TAKE_PROFIT_PCT
            if is_long:
                sl_hit = sl is not None and low <= entry * (1.0 - sl / 100.0)
                tp_hit = tp is not None and high >= entry * (1.0 + tp / 100.0)
            else:
                sl_hit = sl is not None and high >= entry * (1.0 + sl / 100.0)
                tp_hit = tp is not None and low <= entry * (1.0 - tp / 100.0)
            if sl_hit:
                self._exit_now("stop loss", price, pos, live)
            elif tp_hit:
                self._exit_now("take profit", price, pos, live)
"""

# ---- the same with the armed trailing exit (replaces the Patch 2.3 _TRAIL_CHECK_STOPS) ----------
TRAIL_STOPS = """
    def _check_stops(self, bar: Bar, arm_signal=None, arm_level=None, arm_value=None) -> None:
        # mode 0: the whole bar (high / low / close); mode 2: the live mark price is alive and owns
        # the exits, the bar close only judges a `condition` / `variable` arming trigger
        mode = 0
        if self._mark_exits:
            if self._mark_fresh():
                mode = 2
            else:
                self._mark_stale_check()
        self._stops_step(
            float(bar.high), float(bar.low), float(bar.close), arm_signal, arm_level, arm_value, mode
        )

    def _stops_step(
        self, high: float, low: float, price: float, arm_signal, arm_level, arm_value, mode: int
    ) -> None:
        # mode 1: one live mark price (high = low = price)
        positions = list(
            self.cache.positions_open(
                instrument_id=self._instrument_id,
                strategy_id=self.strategy_id,
            )
        )
        if not positions:
            self._trail_reset()  # flat: the next position starts disarmed
            return
        live = mode == 1
        for pos in positions:
            entry = float(pos.avg_px_open)
            if entry <= 0:
                continue
            is_long = pos.signed_qty > 0
            trail_level = self._trail_step(
                pos, entry, is_long, high, low, price, arm_signal, arm_level, arm_value, mode
            )
            if mode == 2:
                continue
            sl = GRAPH_STOP_LOSS_PCT
            tp = GRAPH_TAKE_PROFIT_PCT
            if is_long:
                sl_level = None if sl is None else entry * (1.0 - sl / 100.0)
                sl_hit = sl_level is not None and low <= sl_level
                tp_hit = tp is not None and high >= entry * (1.0 + tp / 100.0)
            else:
                sl_level = None if sl is None else entry * (1.0 + sl / 100.0)
                sl_hit = sl_level is not None and high >= sl_level
                tp_hit = tp is not None and low <= entry * (1.0 - tp / 100.0)
            if trail_level is not None:
                # stop-type exits win over the take profit; between the fixed stop and the trail
                # the level closer to the price wins (a tie goes to the stop loss)
                if sl_hit and (sl_level >= trail_level if is_long else sl_level <= trail_level):
                    self._exit_now("stop loss", price, pos, live)
                else:
                    # a fixed stop or take profit hit on the same bar makes it a full exit
                    self._trail_exit(pos, price, sl_hit or tp_hit, live)
            elif sl_hit:
                self._exit_now("stop loss", price, pos, live)
            elif tp_hit:
                self._exit_now("take profit", price, pos, live)
"""

# ---- shared by every graph with a stop loss, take profit or trailing exit --------------------------
COMMON = """
    def _exit_now(
        self, reason: str, price: float, pos, live: bool, held=None, checked: bool = False
    ) -> None:
        # live: the exit was decided on the mark price (once a second); in a dry run say it once
        if live:
            reason = f"{reason} (mark 1 s)"
            if not checked and self._dry_dup(pos, reason):
                return
            if self._enable_orders:
                self.log.info(f"Exit ({reason}) at mark price {price}")
                self._lv_exit = True  # as in a backtest, the bar this happens in takes no entry
            else:
                self.log.info(f"[dry-run] (mark) {reason}: mark price {price}")
        @@START_EXIT@@

    def _dry_dup(self, pos, reason: str) -> bool:
        # a dry run never closes anything, so the same exit would be decided every second
        if self._enable_orders:
            return False
        key = (str(pos.id), int(pos.ts_opened), reason)  # netting: one id for every position
        if key in self._dry_logged:
            return True
        if len(self._dry_logged) > 64:
            self._dry_logged.clear()
        self._dry_logged.add(key)
        return False

    def on_mark_price(self, mark_price) -> None:
        # the latest Bybit mark price; the 1-second timer evaluates it (never more than once a second)
        if not self._mark_exits:
            return
        px = float(mark_price.value)
        if px - px != 0.0 or px <= 0.0:
            return
        self._mk_px = px
        self._mk_ts = self.clock.timestamp_ns()
        self._mk_pending = True
        if not self._mk_timer:  # started by the first price: a feed-less run has no timer
            self._mk_timer = True
            self.clock.set_timer_ns("mark-exits", MARK_EVAL_NS, callback=self._on_mark_timer)
        if self._mk_warned:
            self._mk_warned = False
            self.log.info(
                "Mark price feed recovered: stop loss / take profit / trailing exit read the "
                "live mark price again"
            )

    def _on_mark_timer(self, event) -> None:
        if self._mk_pending and self._mk_px is not None:
            self._mk_pending = False  # a value that arrives after this is picked up next second
            self._mark_eval(self._mk_px)
        if not self._mark_fresh():
            self._mark_stale_check()

    def _mark_fresh(self) -> bool:
        return self._mk_ts > 0 and self.clock.timestamp_ns() - self._mk_ts <= MARK_STALE_NS

    def _mark_stale_check(self) -> None:
        # one WARNING per outage, and only while a position is open (nothing to protect otherwise)
        if self._mk_warned or self._mk_start_ns == 0:
            return
        if self.clock.timestamp_ns() - max(self._mk_ts, self._mk_start_ns) <= MARK_STALE_NS:
            return
        if self._own_net_qty() == 0:
            return
        self._mk_warned = True
        self.log.warning(
            "No mark price for more than 10 s while a position is open: stop loss / take profit / "
            "trailing exit use the bar-close check (bar high / low) until the mark feed returns"
        )

    def _mark_eval(self, px: float) -> None:
        if self._flatten_only or self._exit_reason is not None:
            return  # flattening, or an exit is already in progress (it is never fired twice)
        @@MARK_STEP@@

    def on_order_filled(self, event) -> None:
        if not self._level_exits:
            return
        item = self._lv.get(str(event.client_order_id))
        if item is not None:
            self.log.info(f"Exit filled: {item[2]} (at level) {event.last_qty} @ {event.last_px}")
            self._lv_exit = True
            @@LV_FILLED@@
            return  # the bar's end re-aligns the remaining levels (a chunked exit fills together)
        self._level_sync()

    def on_order_rejected(self, event) -> None:
        item = self._lv.get(str(event.client_order_id))
        if item is not None:
            self._lv_bad.add(item[0])  # do not send the same level again; the bar check covers it
            self.log.warning(f"Exit order ({item[2]}) rejected: {event.reason}")

    def _lv_took_exit(self) -> bool:
        took, self._lv_exit = self._lv_exit, False
        return took

    def _lv_trigger(self, level: float, is_long: bool, instrument) -> Decimal:
        # the level on the price grid: a long rounds up, a short down (the stop triggers whenever
        # the exact level would have, a take profit is never reached earlier than the exact level)
        inc = instrument.price_increment.as_decimal()
        exact = Decimal(repr(level))
        steps = exact // inc
        if is_long and steps * inc < exact:
            steps += 1
        return steps * inc

    def _lv_parts(self, qty: Decimal, price: Decimal, instrument) -> list:
        # One order per level: the simulated exchange resizes reduce-only orders to the position,
        # so chunks cannot be kept apart. Under an order notional limit, or above the largest order
        # quantity (a stop or a target executes as a market order), the risk engine would deny a
        # bigger order, so none rests; the bar-close check then exits in chunks at the bar close.
        order_max = self._order_max(instrument)
        if order_max is not None and qty > order_max:
            return []
        if self._max_order_notional is not None and qty * price > Decimal(
            repr(0.95 * self._max_order_notional)
        ):
            return []
        return [qty]

    def _lv_wanted(self, pos, instrument) -> list:
        # (kind, trigger price, quantity) of the exit orders the position should have resting
        entry = float(pos.avg_px_open)
        if entry <= 0:
            return []
        is_long = pos.signed_qty > 0
        sign = 1.0 if is_long else -1.0
        qty = pos.quantity.as_decimal()
        sl = GRAPH_STOP_LOSS_PCT
        tp = GRAPH_TAKE_PROFIT_PCT
        wanted: list = []
        if sl is not None:
            level = entry * (1.0 - sign * sl / 100.0)
            wanted.append(("stop loss", self._lv_trigger(level, is_long, instrument), qty))
        if tp is not None:
            level = entry * (1.0 + sign * tp / 100.0)
            wanted.append(("take profit", self._lv_trigger(level, is_long, instrument), qty))
        @@LV_TRAIL@@
        return wanted

    def _level_sync(self) -> None:
        # Backtest only. Keep the position's reduce-only exit orders in line with its current
        # levels: a STOP_MARKET for the stop loss and the trail, a MARKET_IF_TOUCHED for the take
        # profit. The simulated exchange triggers them on the next bar's open-high-low-close path.
        if not self._level_exits or not self._enable_orders:
            return
        instrument = self.cache.instrument(self._instrument_id)
        positions = list(
            self.cache.positions_open(
                instrument_id=self._instrument_id,
                strategy_id=self.strategy_id,
            )
        )
        pos = None
        wanted: list = []
        if instrument is not None and positions and not self._flatten_only:
            # while the strategy itself is closing (a reversal, a signal, a chunked exit) the old
            # levels are cancelled and nothing new is placed: the position is about to change
            if self._exit_reason is None and self._pending_reduce() == 0:
                pos = positions[0]
                for kind, trigger, qty in self._lv_wanted(pos, instrument):
                    for part in self._lv_parts(qty, trigger, instrument):
                        key = (kind, trigger, part)
                        if key not in self._lv_bad:
                            wanted.append(key)
        if not positions:
            self._lv_bad.clear()
        stale: list = []
        for cid, (key, order, kind) in list(self._lv.items()):
            live = self.cache.order(order.client_order_id)
            if live is None or live.is_closed:
                del self._lv[cid]
                self._lv_cancelling.discard(cid)
            elif cid in self._lv_cancelling:
                continue  # a cancel is on its way; it stays "ours" until the venue confirms it
            elif key in wanted:
                wanted.remove(key)
            else:
                stale.append((cid, key, order, kind, live))
        for cid, key, order, kind, live in stale:
            # the same kind and quantity at another level (a moving trail): move the order
            mate = next((w for w in wanted if w[0] == key[0] and w[2] == key[2]), None)
            if mate is None:
                self.cancel_order(live.client_order_id)
                self._lv_cancelling.add(cid)
            else:
                wanted.remove(mate)
                new_price = instrument.make_price(float(mate[1]))
                if live.trigger_price != new_price:
                    self.modify_order(live.client_order_id, trigger_price=new_price)
                self._lv[cid] = (mate, order, kind)
        if pos is None:
            return
        side = OrderSide.SELL if pos.signed_qty > 0 else OrderSide.BUY
        for key in wanted:
            kind, trigger, part = key
            args = (
                self._instrument_id,
                side,
                instrument.make_qty(part),
                instrument.make_price(float(trigger)),
            )
            if kind == "take profit":
                order = self.order_factory.market_if_touched(*args, reduce_only=True)
            else:
                order = self.order_factory.stop_market(*args, reduce_only=True)
            self.submit_order(order, position_id=pos.id)
            self._lv[str(order.client_order_id)] = (key, order, kind)

    def _lv_cancel_all(self) -> None:
        for cid, (_key, order, _kind) in list(self._lv.items()):
            live = self.cache.order(order.client_order_id)
            if live is not None and not live.is_closed and cid not in self._lv_cancelling:
                self.cancel_order(live.client_order_id)
                self._lv_cancelling.add(cid)
"""

# trailing-exit additions (only for graphs with an armed_trailing_exit block)
LV_TRAIL = """if self.trail_armed and not self.trail_spent and self.trail_level is not None:
            if self._trail_key == (int(pos.ts_opened), 1 if is_long else -1):
                keep = self._trail_keep(pos, False)
                part = qty if keep is None else qty - keep
                trigger = self._lv_trigger(self.trail_level, is_long, instrument)
                wanted.append(("trailing stop", trigger, part))"""

LV_FILLED_TRAIL = """if item[2] == "trailing stop" and self._own_net_qty() != 0:
                self.trail_spent = True  # a partial trailing exit fires once per position"""
