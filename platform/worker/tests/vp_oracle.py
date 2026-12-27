"""
An independent re-implementation of the Patch 2.5 volume profile, written from the written
definition (compiler/volume_profile.py docstring) and sharing NO code with the generated runtime.

Differences in method on purpose: exact `Fraction` / `Decimal` arithmetic; the profile is rebuilt
from scratch from the raw candles on every call (no incremental add / remove); sessions are cut with
`datetime` (calendar day, ISO week) instead of epoch arithmetic; the POC and the value area are
found with sorts and searches instead of a scan.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction
from typing import Any


def units(volume: float) -> int:
    """
    Volume in 1e-8 base units (0 for zero / negative / non-finite).
    """
    if not math.isfinite(volume) or volume <= 0:
        return 0
    return int((Decimal(repr(volume)) * 10**8).to_integral_value(ROUND_HALF_EVEN))


class Oracle:
    def __init__(
        self,
        *,
        mode: str,  # rolling | session | precise
        bin_ticks: int,
        tick: str = "0.1",
        digits: int = 2,
        window: int = 100,
        session: str = "day",
        va_pct: float = 70.0,
        interval_s: int = 60,
    ) -> None:
        self.mode, self.b, self.window, self.session = mode, bin_ticks, window, session
        self.tick, self.digits, self.interval_s = Decimal(tick), digits, interval_s
        self.va = Fraction(int(round(va_pct * 100)), 10000)  # share of the volume, 0.01 % steps
        self.items: list[tuple[Any, ...]] = []  # (session key, lo, hi, units, close ticks x2)
        self.sessions: list[dict[str, Any]] = []  # finished-or-current sessions in time order
        self._shares: dict[tuple[int, int, int], dict[int, int]] = {}

    # ---- time ---------------------------------------------------------------------------------
    def _when(self, ns: int) -> datetime:
        return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ns // 1000)

    def _key_and_start(self, ns: int) -> tuple[Any, datetime]:
        t = self._when(ns)
        day = t.replace(hour=0, minute=0, second=0, microsecond=0)
        if self.session == "day":
            return day.date(), day
        monday = day - timedelta(days=day.weekday())
        return monday.date(), monday

    # ---- feeding ------------------------------------------------------------------------------
    def _ticks(self, price: float) -> int:
        return int((Decimal(repr(price)) / self.tick).to_integral_value(ROUND_HALF_EVEN))

    def _c2(self, price: float) -> int:
        return int((2 * Decimal(repr(price)) / self.tick).to_integral_value(ROUND_HALF_EVEN))

    def feed_bar(self, close_ns: int, high: float, low: float, close: float, volume: float) -> None:
        lo, hi = sorted((self._ticks(low), self._ticks(high)))
        if self.mode == "rolling":
            self.items.append((None, lo, hi, units(volume), self._c2(close)))
            return
        key, start = self._key_and_start(close_ns - self.interval_s * 10**9)
        opened = self._when(close_ns - self.interval_s * 10**9)
        self._session_item(key, opened == start, (key, lo, hi, units(volume), self._c2(close)))

    def feed_trade(self, ts_ns: int, price: float, size: float) -> None:
        key, _start = self._key_and_start(ts_ns)
        k = self._ticks(price)
        self._session_item(key, False, (key, k, k, units(size), self._c2(price)))

    def _session_item(self, key: Any, starts_on_boundary: bool, item: tuple[Any, ...]) -> None:
        if not self.sessions or self.sessions[-1]["key"] != key:
            first = not self.sessions
            self.sessions.append(
                {
                    "key": key,
                    "items": [],
                    "prof": {},
                    "complete": starts_on_boundary if first else True,
                }
            )
        session = self.sessions[-1]
        session["items"].append(item)
        for b, v in self._profile([item], self.mode == "precise").items():  # sessions only grow
            session["prof"][b] = session["prof"].get(b, 0) + v

    # ---- the profile --------------------------------------------------------------------------
    def _spread(self, lo: int, hi: int, vq: int) -> dict[int, int]:
        key = (lo, hi, vq)  # a candle's shares never change: compute them once
        if key not in self._shares:
            self._shares[key] = self._spread_now(lo, hi, vq)
        return self._shares[key]

    def _spread_now(self, lo: int, hi: int, vq: int) -> dict[int, int]:
        n = hi - lo + 1
        levels: dict[int, int] = {}
        for level in range(lo, hi + 1):
            levels[level // self.b] = levels.get(level // self.b, 0) + 1
        out: dict[int, int] = {}
        through, before = 0, 0
        for b in sorted(levels):
            through += levels[b]
            upto = math.floor(Fraction(vq * through, n))
            out[b] = upto - before
            before = upto
        return out

    def _profile(self, items: list[tuple[Any, ...]], trades: bool) -> dict[int, int]:
        prof: dict[int, int] = {}
        for _key, lo, hi, vq, _c2 in items:
            if vq <= 0:
                continue
            if trades:
                prof[lo // self.b] = prof.get(lo // self.b, 0) + vq
                continue
            if hi // self.b - lo // self.b >= 5000:
                raise AssertionError("fixture candle spans more bins than the cap")
            for b, share in self._spread(lo, hi, vq).items():
                if share:
                    prof[b] = prof.get(b, 0) + share
        return prof

    def _value(self, prof: dict[int, int], c2: int) -> tuple[float, float, float] | None:
        total = sum(prof.values())
        if total <= 0:
            return None

        def dist(b: int) -> int:
            return abs(2 * b * self.b + self.b - 1 - c2)

        bins = sorted(prof)
        poc = sorted(bins, key=lambda b: (-prof[b], dist(b), b))[0]
        low_i = high_i = bins.index(poc)  # the area is a run of populated bins: bins[low_i..high_i]
        got = prof[poc]
        while Fraction(got, total) < self.va:
            up = bins[high_i + 1] if high_i + 1 < len(bins) else None
            dn = bins[low_i - 1] if low_i > 0 else None
            if up is None:
                pick = dn
            elif dn is None:
                pick = up
            else:  # larger volume; then nearer the price; then the lower bin
                pick = sorted((dn, up), key=lambda b: (-prof[b], dist(b), b))[0]
            assert pick is not None
            if pick == up:
                high_i += 1
            else:
                low_i -= 1
            got += prof[pick]
        q = Decimal(1).scaleb(-self.digits)
        q1 = Decimal(1).scaleb(-(self.digits + 1))
        centre = (Decimal(2 * poc * self.b + self.b - 1) / 2 * self.tick).quantize(
            q1, ROUND_HALF_EVEN
        )
        vah = (Decimal((bins[high_i] + 1) * self.b - 1) * self.tick).quantize(q, ROUND_HALF_EVEN)
        val = (Decimal(bins[low_i] * self.b) * self.tick).quantize(q, ROUND_HALF_EVEN)
        return float(centre), float(vah), float(val)

    # ---- queries ------------------------------------------------------------------------------
    def result(self, close: float) -> tuple[float, float, float] | None:
        c2 = self._c2(close)
        if self.mode == "rolling":
            if len(self.items) < self.window:
                return None
            return self._value(self._profile(self.items[-self.window :], False), c2)
        if not self.sessions:
            return None
        return self._value(self.sessions[-1]["prof"], c2)

    def previous(self) -> tuple[float, float, float] | None:
        """
        The last complete session before the current one (its last close is the reference price).
        """
        if self.mode == "rolling":
            return None
        done = [s for s in self.sessions[:-1]]
        if not done:
            return None
        last = done[-1]
        # the previous session is the latest one before the current; a partial one is never used
        if not last["complete"]:
            return None
        if "value" not in last:  # frozen once: the session no longer changes
            last["value"] = self._value(last["prof"], last["items"][-1][4])
        return last["value"]
