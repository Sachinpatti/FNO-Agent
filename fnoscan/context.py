"""Context metrics: relative strength, sector bias, futures basis/OI, risk flags. All computed, none estimated."""
from __future__ import annotations
import numpy as np
import pandas as pd
from .indicators import atr, ema


def relative_strength(stock_d: pd.DataFrame, bench_d: pd.DataFrame | None, days: int) -> float | None:
    """Stock N-day return minus benchmark N-day return (raw, not direction-adjusted)."""
    if bench_d is None or len(stock_d) <= days or len(bench_d) <= days:
        return None
    s = stock_d["close"]; b = bench_d["close"].reindex(stock_d.index, method="ffill")
    if b.isna().iloc[-1] or b.isna().iloc[-1 - days]:
        return None
    return float(s.iloc[-1] / s.iloc[-1 - days] - b.iloc[-1] / b.iloc[-1 - days])


def trend_sign(df: pd.DataFrame | None, n: int = 20) -> int | None:
    if df is None or len(df) < n + 5:
        return None
    e = ema(df["close"], n)
    last, prev = df["close"].iloc[-1], e.iloc[-1]
    slope = e.iloc[-1] - e.iloc[-5]
    return 1 if (last > prev and slope > 0) else -1 if (last < prev and slope < 0) else 0


def futures_context(fut: pd.DataFrame | None, oi: pd.DataFrame | None, spot: float, lookback: int,
                    px_min_pct: float = 0.15, oi_min_pct: float = 1.0) -> dict | None:
    if fut is None or len(fut) < lookback + 2 or not np.isfinite(spot):
        return None
    out = {"basis": float(fut["close"].iloc[-1] - spot), "basis_pct": float((fut["close"].iloc[-1] / spot - 1) * 100),
           "px_chg_pct": float((fut["close"].iloc[-1] / fut["close"].iloc[-1 - lookback] - 1) * 100),
           "oi_chg_pct": None, "class": None}
    if oi is not None and len(oi) > 2:
        o = oi["oi"].reindex(fut.index, method="ffill").dropna()
        if len(o) > lookback and o.iloc[-1 - lookback] > 0:
            out["oi_chg_pct"] = float((o.iloc[-1] / o.iloc[-1 - lookback] - 1) * 100)
            p, q = out["px_chg_pct"], out["oi_chg_pct"]
            if abs(p) >= px_min_pct and abs(q) >= oi_min_pct:
                out["class"] = ("LONG_BUILDUP" if p > 0 and q > 0 else "SHORT_COVERING" if p > 0 else
                                "SHORT_BUILDUP" if q > 0 else "LONG_UNWINDING")
    return out


def fut_supports(fc: dict | None, sgn: int) -> bool:
    if not fc or not fc.get("class"):
        return False
    return fc["class"] in (("LONG_BUILDUP", "SHORT_COVERING") if sgn > 0 else ("SHORT_BUILDUP", "LONG_UNWINDING"))


def fut_opposes(fc: dict | None, sgn: int) -> bool:
    if not fc or not fc.get("class"):
        return False
    return fc["class"] in (("SHORT_BUILDUP", "LONG_UNWINDING") if sgn > 0 else ("LONG_BUILDUP", "SHORT_COVERING"))


def risk_flags(daily: pd.DataFrame, cfg: dict, *, expiry_today: bool, days_to_expiry: int | None,
               in_ban: bool, atr_period: int = 14) -> list[str]:
    r, out = cfg["risk"], []
    if len(daily) > 60:
        a = atr(daily, atr_period)
        atr_pct = float(a.iloc[-1] / daily["close"].iloc[-1] * 100)
        if atr_pct > r["high_atr_pct"]:
            out.append(f"High volatility: daily ATR {atr_pct:.1f}% of price")
        gaps = ((daily["open"] - daily["close"].shift(1)).abs() / a).tail(60).dropna()
        if len(gaps) > 20 and gaps.quantile(0.9) > r["gap_risk_atr"]:
            out.append(f"Gap risk: 90th-pct overnight gap = {gaps.quantile(0.9):.2f} ATR over last 60 sessions")
        turn = float((daily["close"] * daily["volume"]).tail(20).mean())
        if turn < r["low_turnover_inr"]:
            out.append(f"Liquidity caution: 20-day avg cash turnover ~INR {turn/1e7:.1f} cr")
    if expiry_today:
        out.append("Derivatives expiry day: expiry-related volatility/pinning possible")
    elif days_to_expiry is not None and days_to_expiry <= 2:
        out.append(f"Futures expiry in {days_to_expiry} day(s)")
    if in_ban:
        out.append("Stock is in the F&O ban list (per supplied file): fresh F&O positions restricted")
    out.append("News/events: NOT assessed (no news feed connected). Check NSE announcements, results calendar and corporate actions before acting")
    return out
