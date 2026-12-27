"""
Patch 2.4a+ oracles: textbook Wilder ADX / +DI / -DI and a per-UTC-day VWAP, in plain Python with
80-digit `Decimal` arithmetic (so rounding is ~1e-70, far below the 1e-8 the tests allow; exact
`Fraction`s were tried first and are far too slow: the denominators grow like N^bars). They share
nothing with the compiler or with Nautilus: the inputs are the bar prices as decimal strings.

Wilder (1978) ADX, N = period, bars t = 0, 1, 2 ...
* from t = 1:  +DM = up if up > down and up > 0 else 0, -DM = down if down > up and down > 0 else 0
  (up = high[t] - high[t-1], down = low[t-1] - low[t]); TR = max(high[t], close[t-1]) -
  min(low[t], close[t-1]).
* smoothed sums: S[N] = the sum of the N values t = 1..N, then S[t] = S[t-1] - S[t-1] / N + x[t].
* +DI = 100 S(+DM) / S(TR), -DI = 100 S(-DM) / S(TR), DX = 100 |+DI - -DI| / (+DI + -DI)
  (convention here: 0 where a denominator is 0, a flat market).
* ADX[2N-1] = the mean of DX[N..2N-1], then ADX[t] = (ADX[t-1] (N - 1) + DX[t]) / N.

Ties: when up == down exactly, the textbook gives +DM = -DM = 0 (the oracle compares exact decimals).
The native `DirectionalMovement` block compares floats and can award such a tie to one side, so its
`pos` / `neg` can differ from this on tie bars; the ADX block does not use it (it rounds the moves
to 9 decimals first) and matches this oracle.
So the first +DI / -DI / DX exist at bar index N (bar number N + 1) and the first ADX at 2N - 1 (bar
number 2N).
"""

from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Any

DAY_NS = 86_400 * 1_000_000_000

# (high, low, close) -> expected (adx, +di, -di) at each bar, None before the first ADX
HAND_BARS = [(10, 8, 9), (11, 9, 10), (12, 10, 11), (11, 9, 9), (13, 10, 12), (12, 10, 11)]
# period 2, worked by hand
HAND_EXPECTED = [
    None,
    None,
    None,
    (Fraction(50), Fraction(25), Fraction(25)),
    (Fraction(175, 3), Fraction(125, 3), Fraction(25, 3)),
    (Fraction(125, 2), Fraction(25), Fraction(5)),
]


def frac(value: Any) -> Decimal:
    """
    A price / volume as the exact decimal it prints as (`float` noise is not part of the input).
    """
    return Decimal(str(value))


def wilder_adx(
    bars: list[tuple[Decimal, Decimal, Decimal]],
    n: int,
) -> list[tuple[Decimal, Decimal, Decimal] | None]:
    with localcontext() as ctx:
        ctx.prec = 80
        return _wilder_adx(bars, n)


def _wilder_adx(
    bars: list[tuple[Decimal, Decimal, Decimal]], n: int
) -> list[tuple[Decimal, Decimal, Decimal] | None]:
    zero = Decimal(0)
    out: list[tuple[Decimal, Decimal, Decimal] | None] = [None] * len(bars)
    pdm: list[Decimal] = []
    mdm: list[Decimal] = []
    trs: list[Decimal] = []
    for t in range(1, len(bars)):
        (h0, l0, c0), (h1, l1, _c1) = bars[t - 1], bars[t]
        up, down = h1 - h0, l0 - l1
        fu, fd = up, down
        pdm.append(up if fu > fd and fu > 0 else zero)
        mdm.append(down if fd > fu and fd > 0 else zero)
        trs.append(max(h1, c0) - min(l1, c0))
    sp = sm = st = zero
    dxs: list[Decimal] = []
    adx: Decimal | None = None
    for t in range(1, len(bars)):
        k = t - 1
        if t <= n:
            sp, sm, st = sp + pdm[k], sm + mdm[k], st + trs[k]
            if t < n:
                continue
        else:
            sp, sm, st = sp - sp / n + pdm[k], sm - sm / n + mdm[k], st - st / n + trs[k]
        pdi = 100 * sp / st if st else zero
        mdi = 100 * sm / st if st else zero
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else zero
        if adx is None:
            dxs.append(dx)
            if len(dxs) < n:
                continue
            adx = sum(dxs, zero) / n
        else:
            adx = (adx * (n - 1) + dx) / n
        out[t] = (adx, pdi, mdi)
    return out


def daily_vwap(
    bars: list[tuple[int, Decimal, Decimal, Decimal, Decimal]],
) -> list[Decimal | None]:
    """
    bars = (ts_event, high, low, close, volume); the VWAP of the typical prices of the bars of the
    same UTC day, a bar belonging to the day of (ts_event - 1 ns). None until volume has traded.
    """
    return _vwap(bars, daily=True)


def cumulative_vwap(
    bars: list[tuple[int, Decimal, Decimal, Decimal, Decimal]],
) -> list[Decimal | None]:
    return _vwap(bars, daily=False)


def _vwap(
    bars: list[tuple[int, Decimal, Decimal, Decimal, Decimal]], *, daily: bool
) -> list[Decimal | None]:
    with localcontext() as ctx:
        ctx.prec = 80
        out: list[Decimal | None] = []
        day, pv, vol = None, Decimal(0), Decimal(0)
        for ts, h, low, c, v in bars:
            d = (ts - 1) // DAY_NS if daily else 0
            if d != day:
                day, pv, vol = d, Decimal(0), Decimal(0)
            pv += (h + low + c) / 3 * v
            vol += v
            out.append(pv / vol if vol else None)
        return out
