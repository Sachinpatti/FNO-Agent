"""Deterministic indicators."""
from __future__ import annotations
import numpy as np
import pandas as pd


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def vwap(df: pd.DataFrame) -> pd.Series:
    """Session-anchored VWAP (resets each trading date)."""
    tp = (df["high"] + df["low"] + df["close"]) / 3
    day = df.index.date
    pv = (tp * df["volume"]).groupby(day).cumsum()
    vv = df["volume"].groupby(day).cumsum().replace(0, np.nan)
    return pv / vv


def rvol_tod(df: pd.DataFrame, lookback_days: int = 10) -> pd.Series:
    """Relative volume vs. the mean of the SAME time-of-day bar over the previous N sessions."""
    key = pd.Series(df.index.strftime("%H:%M"), index=df.index)
    prior = df["volume"].groupby(key).transform(lambda x: x.shift(1).rolling(lookback_days, min_periods=3).mean())
    return df["volume"] / prior.replace(0, np.nan)


def rvol_daily(df: pd.DataFrame, n: int = 20) -> pd.Series:
    return df["volume"] / df["volume"].shift(1).rolling(n, min_periods=5).mean().replace(0, np.nan)


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def invert(df: pd.DataFrame) -> pd.DataFrame:
    """Mirror prices (p -> -p) so ONE bullish rule-set serves both directions. Volume unchanged."""
    out = df.copy()
    out["open"], out["close"] = -df["open"], -df["close"]
    out["high"], out["low"] = -df["low"], -df["high"]
    return out
