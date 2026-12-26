"""Smart-money primitives. Bullish-only logic; bearish runs on inverted prices (see indicators.invert).

No look-ahead: a swing pivot only becomes known `right` bars after it forms, and structure breaks are
close-based. analyse_structure(df[:k]) == analyse_structure(df) restricted to bars < k (tested)."""
from __future__ import annotations
from dataclasses import dataclass
import numpy as np
import pandas as pd


@dataclass
class Event:
    idx: int
    kind: str      # BOS | CHoCH
    dir: int       # +1 up, -1 down
    level: float
    pivot_idx: int


@dataclass
class Structure:
    events: list
    trend: int                 # +1/-1/0 as of last bar
    pivots_high: list          # (pivot_idx, confirm_idx, price)
    pivots_low: list
    last_high: tuple | None    # (pivot_idx, price, broken)
    last_low: tuple | None


def analyse_structure(df: pd.DataFrame, left: int, right: int) -> Structure:
    h, l, c = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
    n = len(df)
    cand: dict[int, list] = {}
    for i in range(left, n - right):
        if h[i] > h[i - left:i].max() and h[i] > h[i + 1:i + right + 1].max():
            cand.setdefault(i + right, []).append(("H", i))
        if l[i] < l[i - left:i].min() and l[i] < l[i + 1:i + right + 1].min():
            cand.setdefault(i + right, []).append(("L", i))
    ph, pl, ev = [], [], []
    lh = ll = None
    trend = 0
    for k in range(n):
        for typ, i in cand.get(k, []):
            if typ == "H":
                lh = [i, h[i], False]; ph.append((i, k, float(h[i])))
            else:
                ll = [i, l[i], False]; pl.append((i, k, float(l[i])))
        if lh is not None and not lh[2] and c[k] > lh[1]:
            ev.append(Event(k, "BOS" if trend >= 0 else "CHoCH", 1, float(lh[1]), lh[0]))
            trend, lh[2] = 1, True
        elif ll is not None and not ll[2] and c[k] < ll[1]:
            ev.append(Event(k, "BOS" if trend <= 0 else "CHoCH", -1, float(ll[1]), ll[0]))
            trend, ll[2] = -1, True
    return Structure(ev, trend, ph, pl, tuple(lh) if lh else None, tuple(ll) if ll else None)


@dataclass
class Sweep:
    idx: int
    level: float
    extreme: float
    pivot_idx: int


def sell_side_sweeps(df: pd.DataFrame, st: Structure, max_age: int = 80) -> list[Sweep]:
    """Wick below a confirmed swing low that closes back above it (stop-run / liquidity grab)."""
    l, c = df["low"].to_numpy(), df["close"].to_numpy()
    out, done = [], set()
    for k in range(len(df)):
        for (i, conf, p) in st.pivots_low:
            if conf >= k or i in done or k - i > max_age:
                continue
            if l[k] < p:
                done.add(i)
                if c[k] > p:
                    out.append(Sweep(k, p, float(l[k]), i))
    return out


@dataclass
class Zone:
    kind: str      # FVG | OB
    idx: int
    bottom: float
    top: float
    touched: bool = False
    filled: bool = False


def bullish_fvgs(df: pd.DataFrame, atr: pd.Series, min_atr: float = 0.1) -> list[Zone]:
    h, l = df["high"].to_numpy(), df["low"].to_numpy()
    a = atr.to_numpy()
    zones = []
    for i in range(2, len(df)):
        if l[i] > h[i - 2] and (not np.isnan(a[i])) and (l[i] - h[i - 2]) >= min_atr * a[i]:
            z = Zone("FVG", i, float(h[i - 2]), float(l[i]))
            later_low = l[i + 1:]
            if len(later_low):
                z.touched = bool((later_low <= z.top).any())
                z.filled = bool((later_low <= z.bottom).any())
            zones.append(z)
    return zones


def bullish_order_block(df: pd.DataFrame, disp_idx: int, lookback: int = 5) -> Zone | None:
    o, c, h, l = (df[k].to_numpy() for k in ("open", "close", "high", "low"))
    for j in range(disp_idx - 1, max(disp_idx - lookback - 1, -1), -1):
        if c[j] < o[j]:
            z = Zone("OB", j, float(l[j]), float(h[j]))
            later = l[j + 1:]
            z.touched = bool(len(later) and (later[1:] <= z.top).any()) if len(later) > 1 else False
            z.filled = bool(len(later) and (later <= z.bottom).any())
            return z
    return None


def liquidity_above(df: pd.DataFrame, pivots_high: list, ref: float) -> list[float]:
    """Confirmed swing highs above `ref` that price has not yet traded through (resting buy-side liquidity)."""
    h = df["high"].to_numpy()
    lv = {round(p, 4) for (i, conf, p) in pivots_high if p > ref and (len(h) <= i + 1 or h[i + 1:].max() <= p)}
    return sorted(lv)
