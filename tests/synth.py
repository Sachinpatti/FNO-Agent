"""Synthetic OHLCV for offline tests only. Never used for live alerts."""
import numpy as np, pandas as pd
from fnoscan.data import resample_ohlcv

TZ = "Asia/Kolkata"


def make_5m(days=60, seed=0, start="2026-01-05", vol=0.0009, drift=0.0, p0=1000.0):
    rng = np.random.default_rng(seed)
    bd = pd.bdate_range(start, periods=days)
    idx = pd.DatetimeIndex([pd.Timestamp.combine(d.date(), pd.Timestamp("09:15").time()) + pd.Timedelta(minutes=5 * i)
                            for d in bd for i in range(75)]).tz_localize(TZ)
    n = len(idx)
    r = rng.normal(drift, vol, n)
    close = p0 * np.exp(np.cumsum(r))
    open_ = np.r_[p0, close[:-1]]
    rngs = np.abs(rng.normal(0, vol * 0.8, n)) * close
    high = np.maximum(open_, close) + rngs
    low = np.minimum(open_, close) - rngs
    tod = np.tile(np.r_[np.linspace(2.0, 0.8, 20), np.full(35, 0.8), np.linspace(0.8, 1.8, 20)], days)
    volu = rng.gamma(4, 5000, n) * tod
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volu}, index=idx)


def frames_from_5m(m5):
    m15 = resample_ohlcv(m5, "15min", "9h15min")
    h1 = resample_ohlcv(m5, "60min", "9h15min")
    d = m5.resample("1D").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna(subset=["open"])
    return {"5m": m5, "15m": m15, "1h": h1, "1d": d}
