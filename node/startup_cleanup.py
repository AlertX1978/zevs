"""
Start-up cleanup of leftover entry orders (Patch D16). Standard library only.

Why
---
After a crash, kill or OOM there is no `on_stop`, so an entry order the strategy had resting on the
venue (a limit / stop entry, Patch 2.4c-2) stays open. On the next start the order is reconciled
into the cache, but the strategy that placed it may not run: on mainnet the deployment comes back
PAUSED, a redeployed graph may have no resting-entry block, a dry run never cancels, and "no
deployment" loads no strategy at all. The order could then fill into a position without a stop.

Rule (always on, no setting)
----------------------------
On EVERY node start that has an execution client (paper included, where it finds nothing), after the
venue reconciliation has put the open orders into the cache and before any strategy acts, every open
or in-flight order on

* the instrument of the deployment manifest (also when the deployment is paused, refused or a dry
  run), and
* the instruments remembered in Redis (see `Memory`): up to 4 earlier deployments' instruments
  that have not been checked successfully yet. They are written before the run and forgotten
  only by a pass that listed them and sent every cancel, so a start that fails early loses
  nothing. An instrument whose product type the execution client does not load cannot be
  checked: it stays remembered and a WARNING says to check Bybit by hand

that is NOT `reduce_only` is cancelled. Reduce-only orders (exit chunks, stop losses) are never
touched. Orders of every other instrument are never touched. Manual orders on those instruments are
cancelled too: a platform strategy claims every external order of its instrument anyway (it counts
them as exposure), so the platform treats them as its own. Only cancels are sent, never an order.

Cancelling every time (not only when "paused / changed / no resting block") is the simplest safe
rule: when the same resting graph restarts unchanged, its own `_rest_on_start` would cancel the
orders anyway.

The cancel requests are fire-and-forget (nothing blocks start-up). `Cleanup.verify` runs
`VERIFY_AFTER_SECS` later and warns when an order is still open or FILLED before the cancel
(a position may then be open without a strategy managing it). Failures are logged as WARNING and
never raise.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import Any

import redis_min

LOG = logging.getLogger("startup_cleanup")

VERIFY_AFTER_SECS = 10.0  # when the cancels are checked again (start-up never waits for this)
MAX_LISTED = 10  # orders named in a log line
LAST_INSTRUMENT_TTL_SECS = 30 * 86_400
MAX_REMEMBERED = 4  # instruments kept for a later start
NO_ORDERS_LINE = "Start-up order cleanup: no open entry orders"


def last_instrument_key(trader_id: str, scope: str) -> str:
    """
    Redis key that remembers the instruments still to be checked in one trading scope (paper /
    testnet / mainnet, see `run_node.cache_scope`): a paper deployment never marks an instrument
    for cleanup on a real account.
    """
    return f"trader-{trader_id}:platform:cleanup:last_instrument:{scope}"


def merge(
    current: str | Iterable[str] | None,
    stored: Iterable[str],
    warn: bool = False,
    cap: int = MAX_REMEMBERED,
) -> list[str]:
    """
    `current + stored`, de-duplicated and capped at `cap` (default `MAX_REMEMBERED`; the newest
    first). `current` is one instrument or, with the multi deployment engine (Patch 3.0), the
    instruments of every deployment. With `warn`, a WARNING names the entries the cap drops.
    """
    now = [current] if isinstance(current, str) or current is None else list(current)
    wanted = list(dict.fromkeys(i for i in (*now, *stored) if i))
    if warn and len(wanted) > cap:
        LOG.warning(
            "Start-up order cleanup: more than %d instruments to check; dropping %s, which "
            "was never checked: check its open orders on Bybit by hand",
            cap,
            ", ".join(wanted[cap:]),
        )
    return wanted[:cap]


def parse_remembered(text: str | None, cap: int = MAX_REMEMBERED) -> list[str]:
    """
    The stored list: comma-separated. The old format (one instrument) is a list of one.
    """
    if not text:
        return []
    return merge(None, [part.strip() for part in text.split(",")], cap=cap)


class Memory:
    """
    The remembered instruments in Redis (`read(key)` / `write(key, text)` default to `redis_min`;
    tests inject their own). Nothing here raises.
    """

    def __init__(
        self,
        trader_id: str,
        scope: str,
        *,
        host: str = "redis",
        port: int = 6379,
        password: str | None = None,
        read: Callable[[str], str | None] | None = None,
        write: Callable[[str, str], None] | None = None,
        cap: int = MAX_REMEMBERED,
    ) -> None:
        self.key = last_instrument_key(trader_id, scope)
        self.cap = cap  # the multi engine remembers the instruments of every deployment
        self._get = read or (
            lambda k: redis_min.get_text(host, port, password, k, max_bytes=64 * max(4, cap))
        )
        self._put = write or (
            lambda k, v: redis_min.set_with_ttl(
                host, port, password, k, v, LAST_INSTRUMENT_TTL_SECS
            )
        )
        # Patch 3.3: ONE writer. The list of remembered instruments is kept here (`known`) under a
        # lock; every change goes through `_request`, and a single worker thread writes the newest
        # list to Redis. Before 3.3 each `remember` and each cleanup completion started its own
        # thread, and two of them could write an older list after a newer one.
        self.known: list[str] | None = None
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._wanted = 0
        self._written = 0
        self._last_ok = True
        self._thread: threading.Thread | None = None

    def load(self) -> list[str]:
        try:
            return parse_remembered(self._get(self.key), self.cap)
        except Exception as exc:
            LOG.warning("Start-up order cleanup: remembered instruments unknown (%s)", exc)
            return []

    def _write(self, instruments: Iterable[str]) -> bool:
        try:
            self._put(self.key, ",".join(merge(None, instruments, cap=self.cap)))
            return True
        except Exception as exc:
            LOG.warning("Start-up order cleanup: could not remember the instruments (%s)", exc)
            return False

    def store(self, instruments: Iterable[str]) -> bool:
        """
        Write the list now, on the calling thread (the start, before the node runs). True when written.
        """
        with self._lock:
            self.known = merge(None, instruments, cap=self.cap)
            snapshot = list(self.known)
        return self._write(snapshot)

    def remember(self, instrument: str) -> list[str]:
        """
        Add an instrument to the remembered list and have the writer thread store it; returns at once
        (the event loop never waits for Redis). Returns the list.
        """
        with self._lock:
            self.known = merge(instrument, self.known or [], cap=self.cap)
            known = list(self.known)
        self._request(wait=False)
        return known

    def _request(self, wait: bool, timeout: float = 10.0) -> bool:
        """
        Ask the single writer thread to store the newest list; with `wait`, block until it did.
        """
        with self._cond:
            self._wanted += 1
            ticket = self._wanted
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="cleanup-memory", daemon=True
                )
                self._thread.start()
            self._cond.notify_all()
            if not wait:
                return True
            self._cond.wait_for(lambda: self._written >= ticket, timeout)
            return self._written >= ticket and self._last_ok

    def _run(self) -> None:
        while True:
            with self._cond:
                if not self._cond.wait_for(lambda: self._written < self._wanted, timeout=1.0):
                    self._thread = None  # idle: the next request starts a new writer
                    return
                target = self._wanted
            with self._lock:
                snapshot = list(self.known or [])
            ok = self._write(snapshot)
            with self._cond:
                self._written = target
                self._last_ok = ok
                self._cond.notify_all()

    def completion(
        self, current: str | Iterable[str] | None, stored: Iterable[str]
    ) -> Callable[[Iterable[str]], bool]:
        """
        The callback for the end of a cleanup pass: forget every stored instrument that was checked
        successfully, keep the others, and always remember `current`.
        """
        before = tuple(stored)

        def done(checked: Iterable[str]) -> bool:
            ok = set(checked)
            now = [current] if isinstance(current, str) or current is None else list(current)
            with self._lock:
                # Patch 3.3: start from the live list (it also holds the instruments remembered since
                # the start), not from the one read at the start
                base = before if self.known is None else tuple(self.known)
                self.known = merge(
                    None, [*(i for i in now if i), *(i for i in base if i not in ok)], cap=self.cap
                )
            return self._request(wait=True)

        return done


def run_callback(callback: Callable[[set[str]], object], snapshot: set[str]) -> None:
    """
    Body of the completion thread. It must not touch the Strategy (rc9's Strategy is unsendable: use
    from another thread is a Rust panic that kills the process), so it logs through stdlib logging.
    Never raises.
    """
    try:
        callback(snapshot)
    except Exception as exc:
        LOG.warning("Start-up order cleanup: could not record the pass: %s", exc)


def unloaded_instruments(
    instruments: Iterable[str], product_types: Iterable[str], product_of: Callable[[str], str]
) -> tuple[str, ...]:
    """
    The instruments whose product type the execution client does not load (their orders are never
    reconciled, so they cannot be checked).
    """
    loaded = {p.upper() for p in product_types}
    out = []
    for instrument in instruments:
        try:
            ok = product_of(instrument).upper() in loaded
        except Exception:
            ok = False
        if not ok:
            out.append(instrument)
    return tuple(out)


def _word(value: Any) -> str:
    return str(value).split(".")[-1]


def describe_order(order: Any) -> str:
    """
    `BUY 0.010 @ 60000.0` (a stop order shows its trigger). Never raises, never has secrets.
    """
    try:
        qty = getattr(order, "leaves_qty", None) or order.quantity
        price = None
        if getattr(order, "has_price", False):
            price = order.price
        elif getattr(order, "has_trigger_price", False):
            price = order.trigger_price
        text = f"{_word(order.side)} {qty}"
        return text if price is None else f"{text} @ {price}"
    except Exception:
        return "?"


def _filled(order: Any) -> bool:
    try:
        return Decimal(str(getattr(order, "filled_qty", 0) or 0)) > 0
    except Exception:
        return False


def _flag(order: Any, name: str) -> bool:
    return bool(getattr(order, name, False))


class Cleanup:
    """
    The cancel logic with the engine objects injected (so it runs on fakes).

    `cache` has `orders_open(instrument_id=)` and `orders_inflight(instrument_id=)`; `cancel(order)`
    sends one cancel request; `log` has `info` / `warning`; `to_id` turns an instrument string into
    what the cache wants (`InstrumentId.from_str`).
    """

    def __init__(
        self,
        *,
        cache: Any,
        cancel: Callable[[Any], None],
        log: Any,
        instruments: Iterable[str],
        to_id: Callable[[str], Any] = lambda text: text,
        unchecked: Iterable[str] = (),
        verify_secs: float = VERIFY_AFTER_SECS,
    ) -> None:
        self._cache = cache
        self._cancel = cancel
        self._log = log
        self._instruments = tuple(instruments)
        self._to_id = to_id
        self._unchecked = tuple(unchecked)  # product type not loaded: cannot be checked
        self._verify_secs = verify_secs
        self.checked: set[str] = set()  # listed and every cancel sent without an error
        self._sent: list[tuple[str, Any]] = []  # (instrument, order) of the cancels sent
        self._problems = 0  # listing or cancel errors (then "no open entry orders" is not claimed)

    def _live(self, instrument: str) -> tuple[list[Any], int]:
        """
        (cancellable non-reduce-only orders, number of reduce-only orders kept) of one instrument.
        """
        instrument_id = self._to_id(instrument)
        seen: dict[str, Any] = {}
        for order in (
            *self._cache.orders_open(instrument_id=instrument_id),
            *self._cache.orders_inflight(instrument_id=instrument_id),
        ):
            seen[str(order.client_order_id)] = order
        entries: list[Any] = []
        kept = 0
        for order in seen.values():
            if _flag(order, "is_closed"):
                continue
            if _flag(order, "is_reduce_only"):
                kept += 1
            elif not _flag(order, "is_pending_cancel"):
                entries.append(order)
        return entries, kept

    def run(self) -> int:
        """
        Send the cancels and log the outcome. Returns the number of cancel requests sent.
        """
        found = 0
        for instrument in self._unchecked:
            self._problems += 1
            self._log.warning(
                f"Start-up order cleanup: cannot check {instrument}: its product type is not "
                "loaded by the execution client (BYBIT_PRODUCT_TYPES); check its open orders "
                "on Bybit by hand"
            )
        for instrument in self._instruments:
            if instrument in self._unchecked:
                continue
            failed = False
            try:
                entries, kept = self._live(instrument)
            except Exception as exc:
                self._problems += 1
                self._log.warning(
                    f"Start-up order cleanup: cannot list orders of {instrument}: {exc}"
                )
                continue
            if kept:
                self._log.info(
                    f"Start-up order cleanup: kept {kept} reduce-only order(s) on {instrument}"
                )
            sent: list[Any] = []
            for order in entries:
                try:
                    self._cancel(order)
                    sent.append(order)
                except Exception as exc:
                    failed = True
                    self._problems += 1
                    self._log.warning(
                        f"Start-up order cleanup: cancel of {order.client_order_id} failed: {exc}"
                    )
            if not failed:
                self.checked.add(instrument)
            if not sent:
                continue
            found += len(sent)
            self._sent.extend((instrument, order) for order in sent)
            listing = ", ".join(describe_order(o) for o in sent[:MAX_LISTED])
            more = len(sent) - MAX_LISTED
            if more > 0:
                listing += f", and {more} more"
            self._log.warning(
                f"Start-up order cleanup: cancelled {len(sent)} open non-reduce-only order(s) on "
                f"{instrument} (also manual ones on this instrument): {listing}"
            )
        if found == 0 and not self._problems:
            self._log.info(NO_ORDERS_LINE)
        return found

    def verify(self) -> int:
        """
        Check the cancelled orders: a fill before the cancel and an order still open are warnings.
        Returns how many such orders there are. Never raises.
        """
        if not self._sent:
            return 0
        left: list[Any] = []
        filled: list[tuple[str, Any]] = []
        try:
            for instrument, sent in self._sent:
                order = self._cache.order(sent.client_order_id)
                if order is None:
                    left.append(sent)
                elif _filled(order):
                    filled.append((instrument, order))
                elif not _flag(order, "is_closed"):
                    left.append(order)
        except Exception as exc:
            self._log.warning(f"Start-up order cleanup: cannot verify the cancels: {exc}")
            return 0
        for instrument, order in filled:
            self._log.warning(
                f"Start-up order cleanup: {describe_order(order)} on {instrument} FILLED before "
                "the cancel: a position may be open without a strategy managing it; check Bybit"
            )
        if left:
            self._log.warning(
                f"Start-up order cleanup: {len(left)} of {len(self._sent)} order(s) still open "
                f"{self._verify_secs:.0f} s after the cancel request: "
                + ", ".join(describe_order(o) for o in left[:MAX_LISTED])
            )
        elif not filled:
            self._log.info(
                f"Start-up order cleanup: all {len(self._sent)} cancel(s) confirmed by the venue"
            )
        return len(left) + len(filled)
