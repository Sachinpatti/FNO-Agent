"""Market-data ingestion: Angel SmartAPI provider, validation, caching, resampling.
No candle or quote is used for alerts unless it passes validation (stale/missing/duplicate checks)."""
from __future__ import annotations
import logging, math, threading, time
from dataclasses import dataclass, field
from pathlib import Path
import numpy as np
import pandas as pd

log = logging.getLogger(__name__)
INTERVAL_MIN = {"ONE_MINUTE": 1, "FIVE_MINUTE": 5, "FIFTEEN_MINUTE": 15, "THIRTY_MINUTE": 30, "ONE_HOUR": 60, "ONE_DAY": 1440}


class DataError(RuntimeError):
    pass


class RateLimiter:
    def __init__(self, per_sec: float):
        self.base_gap = 1.0 / max(per_sec, 0.1)
        self.gap, self.lock, self.last = self.base_gap, threading.Lock(), 0.0
        self.cooldown_until = 0.0

    def wait(self):
        with self.lock:
            target = max(self.last + self.gap, self.cooldown_until)
            d = target - time.monotonic()
            if d > 0:
                time.sleep(d)
            self.last = time.monotonic()
            if self.gap > self.base_gap:
                self.gap = max(self.base_gap, self.gap * 0.95)

    def cooldown(self, seconds: float):
        with self.lock:
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + max(0.0, seconds))

    def slow_down(self, factor: float = 1.5, max_gap: float = 3.0):
        with self.lock:
            self.gap = min(max(self.base_gap, max_gap), self.gap * factor)


def _is_rate_limit(msg: str, code: str = "") -> bool:
    low = str(msg).lower()
    return (
        code in ("AB1021", "AB1004", "AB2001")
        or "access rate" in low
        or "exceed" in low
        or "too many requests" in low
        or "rate limit" in low
        or "429" in low
    )


@dataclass
class Report:
    ok: bool = True
    reasons: list = field(default_factory=list)
    duplicates: int = 0
    missing_ratio: float = 0.0
    stale: bool = False
    last_ts: pd.Timestamp | None = None


def to_frame(rows, tz="Asia/Kolkata") -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    if df.empty:
        return df.set_index(pd.DatetimeIndex([], tz=tz))
    ts = pd.to_datetime(df["ts"])
    ts = ts.dt.tz_localize(tz) if ts.dt.tz is None else ts.dt.tz_convert(tz)
    df = df.drop(columns="ts")
    df.index = pd.DatetimeIndex(ts, name="ts")
    return df.astype(float)


def validate_candles(df: pd.DataFrame, interval: str, now: pd.Timestamp, cfg: dict, cal, check_stale=True) -> tuple[pd.DataFrame, Report]:
    rep = Report()
    if df is None or df.empty:
        rep.ok, rep.reasons = False, ["no data"]
        return pd.DataFrame(), rep
    n0 = len(df)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    rep.duplicates = n0 - len(df)
    bad = (df[["open", "high", "low", "close"]] <= 0).any(axis=1) | (df.high < df.low) | \
          (df.high < df[["open", "close"]].max(axis=1) - 1e-9) | (df.low > df[["open", "close"]].min(axis=1) + 1e-9) | df.isna().any(axis=1)
    if bad.any():
        rep.reasons.append(f"dropped {int(bad.sum())} malformed candles")
        df = df[~bad]
    if df.empty:
        rep.ok = False
        return df, rep
    m = INTERVAL_MIN[interval]
    rep.last_ts = df.index[-1]
    if m < 1440:
        exp_per_day = math.ceil(375 / m)
        days = df.groupby(df.index.date).size()
        full = days.iloc[:-1] if len(days) > 1 else days.iloc[0:0]
        if len(full):
            if cal is not None:
                expected = sum(
                    int(cnt) if (d.weekday() >= 5 and str(d) not in getattr(cal, "special", {}))
                    else math.ceil((cal.session(d)[1] - cal.session(d)[0]).total_seconds() / 60 / m)
                    for d, cnt in full.items()
                )
            else:
                expected = exp_per_day * len(full)
            rep.missing_ratio = float(max(0.0, 1 - full.sum() / max(expected, 1)))
            if rep.missing_ratio > cfg["data"]["max_missing_ratio"]:
                rep.ok = False
                rep.reasons.append(f"missing candle ratio {rep.missing_ratio:.1%} > limit")
        if check_stale and cal.is_open(now):
            age = (now - df.index[-1]).total_seconds() / 60
            if age > m * (1 + cfg["data"]["stale_candle_grace_bars"]):
                rep.stale, rep.ok = True, False
                rep.reasons.append(f"stale: last candle {df.index[-1]:%H:%M}, age {age:.0f} min")
    elif check_stale:
        ld = cal.last_trading_day(now.date() - pd.Timedelta(days=0 if now.time() > cal.session(now.date())[1].time() and cal.is_trading_day(now.date()) else 1))
        if df.index[-1].date() < ld - pd.Timedelta(days=3):
            rep.stale, rep.ok = True, False
            rep.reasons.append(f"stale daily data: last {df.index[-1].date()}")
    return df, rep


def completed_only(df: pd.DataFrame, interval: str, now: pd.Timestamp, cal=None) -> pd.DataFrame:
    """Drop still-forming candles. Intraday bar end = min(start+interval, that day's session close);
    the daily candle counts only once the session has closed (+10 min settle)."""
    if df.empty:
        return df
    m = INTERVAL_MIN[interval]
    if m >= 1440:
        today = now.date()
        if cal is not None and cal.is_trading_day(today) and now >= cal.session(today)[1] + pd.Timedelta(minutes=10):
            return df
        return df[df.index.date < today]
    end = pd.Series(df.index + pd.Timedelta(minutes=m), index=df.index)
    if cal is not None:
        cl = {d: cal.session(d)[1] for d in set(df.index.date)}
        end = pd.Series([min(e, cl[d]) for e, d in zip(end, df.index.date)], index=df.index)
    return df[(end <= now + pd.Timedelta(seconds=1)).to_numpy()]


def resample_ohlcv(df: pd.DataFrame, rule: str, offset: str | None = None) -> pd.DataFrame:
    kw = {"offset": offset, "origin": "start_day"} if offset else {}
    out = df.resample(rule, **kw).agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    return out.dropna(subset=["open"])


def weekly_from_daily(daily: pd.DataFrame) -> pd.DataFrame:
    return resample_ohlcv(daily, "W-FRI")


def h4_from_h1(h1: pd.DataFrame) -> pd.DataFrame:
    """4-hour bars anchored to the NSE session: first 4 hourly bars (09:15-13:15), then the remainder (13:15-close)."""
    if h1.empty:
        return h1
    g = h1.copy()
    g["_d"] = g.index.date
    g["_b"] = g.groupby("_d").cumcount() // 4
    out = g.groupby(["_d", "_b"]).agg(ts=("close", lambda s: s.index[0]), open=("open", "first"), high=("high", "max"),
                                       low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
    out.index = pd.DatetimeIndex(out["ts"], name="ts")
    return out.drop(columns="ts")


class AngelProvider:
    """Read-only SmartAPI access: candles, historical OI, quotes. All calls rate-limited with retries."""
    def __init__(self, smart, cfg: dict):
        self.smart, self.cfg = smart, cfg
        a = cfg["angel"]
        self.rl, self.retries, self.backoff = RateLimiter(a["rate_limit_per_sec"]), a["retries"], a["backoff_seconds"]
        self.quote_rl = RateLimiter(min(a["rate_limit_per_sec"], 0.9))   # getMarketData is limited to 1 req/s on SmartAPI
        self.tz = cfg["session"]["tz"]
        timeout = a.get("timeout", 30)
        if hasattr(smart, "timeout"):
            smart.timeout = timeout

    def _call(self, fn, *args, rl: RateLimiter | None = None):
        limiter = rl or self.rl
        last = None
        for i in range(self.retries):
            limiter.wait()
            try:
                r = fn(*args)
                if isinstance(r, dict) and r.get("status") is False:
                    msg = str(r.get("message", ""))
                    code = str(r.get("errorcode", ""))
                    last = DataError(f"{msg} ({code})")
                    if _is_rate_limit(msg, code):
                        limiter.slow_down()
                        cd = min(max(10.0, self.backoff), 20.0)
                        limiter.cooldown(cd)
                        if i + 1 < self.retries:
                            continue
                        raise last
                    raise last
                return r
            except DataError:
                raise
            except Exception as e:
                last = e
                if _is_rate_limit(str(e)):
                    limiter.slow_down()
                    limiter.cooldown(min(max(10.0, self.backoff), 20.0))
                elif i + 1 < self.retries:
                    time.sleep(min(self.backoff, 5.0) * (2 ** i))
        raise DataError(f"API call failed after retries: {last}")

    def candles(self, exch: str, token: str, interval: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        step = pd.Timedelta(days=self.cfg["angel"]["hist_max_days"][interval])
        frames, cur = [], start
        while cur < end:
            nxt = min(cur + step, end)
            params = {"exchange": exch, "symboltoken": token, "interval": interval,
                      "fromdate": cur.strftime("%Y-%m-%d %H:%M"), "todate": nxt.strftime("%Y-%m-%d %H:%M")}
            r = self._call(self.smart.getCandleData, params)
            rows = (r or {}).get("data") or []
            if rows:
                frames.append(to_frame(rows, self.tz))
            cur = nxt
        return pd.concat(frames).sort_index() if frames else pd.DataFrame()

    def open_interest(self, exch: str, token: str, interval: str, start, end) -> pd.DataFrame | None:
        fn = getattr(self.smart, "getOIData", None)
        if fn is None:
            log.warning("Installed smartapi-python has no getOIData; OI unavailable (upgrade the SDK)")
            return None
        params = {"exchange": exch, "symboltoken": token, "interval": interval,
                  "fromdate": start.strftime("%Y-%m-%d %H:%M"), "todate": end.strftime("%Y-%m-%d %H:%M")}
        r = self._call(fn, params)
        rows = (r or {}).get("data") or []
        if not rows:
            return None
        recs = [(x.get("time") or x.get("timestamp"), x.get("oi")) if isinstance(x, dict) else (x[0], x[1]) for x in rows]
        df = pd.DataFrame(recs, columns=["ts", "oi"])
        ts = pd.to_datetime(df["ts"])
        ts = ts.dt.tz_localize(self.tz) if ts.dt.tz is None else ts.dt.tz_convert(self.tz)
        df.index = pd.DatetimeIndex(ts, name="ts")
        return df[["oi"]].astype(float).sort_index()

    def quotes(self, exch: str, tokens: list[str], mode: str = "FULL") -> dict[str, dict]:
        out, b = {}, self.cfg["angel"]["quote_batch"]
        for i in range(0, len(tokens), b):
            r = self._call(self.smart.getMarketData, mode, {exch: tokens[i:i + b]}, rl=self.quote_rl)
            for q in ((r or {}).get("data") or {}).get("fetched", []):
                out[str(q.get("symbolToken"))] = q
        return out


class CandleStore:
    """Incremental candle cache (memory + CSV). Refreshes only when a new bar should exist."""
    def __init__(self, provider: AngelProvider | None, cfg: dict, cal):
        self.p, self.cfg, self.cal = provider, cfg, cal
        self.mem: dict[tuple, pd.DataFrame] = {}
        self.dir = Path(cfg["data"]["cache_dir"]); self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, exch, token, interval): return self.dir / f"{exch}_{token}_{interval}.csv"

    def _load(self, key):
        if key in self.mem:
            return self.mem[key]
        p = self._path(*key)
        if p.exists():
            if p.stat().st_size == 0:
                log.warning("Removing empty candle cache file %s", p.name)
                p.unlink(missing_ok=True)
                return pd.DataFrame()
            try:
                df = pd.read_csv(p, index_col=0, parse_dates=True)
            except (pd.errors.EmptyDataError, pd.errors.ParserError, ValueError) as e:
                log.warning("Removing corrupt candle cache file %s: %s", p.name, e)
                p.unlink(missing_ok=True)
                return pd.DataFrame()
            if df.empty:
                return pd.DataFrame()
            df.index = pd.to_datetime(df.index, utc=True).tz_convert(self.cfg["session"]["tz"])
            self.mem[key] = df
            return df
        return pd.DataFrame()

    def peek(self, exch: str, token: str, interval: str) -> pd.DataFrame:
        """Read cached candles from memory or disk without hitting the remote API."""
        return self._load((exch, token, interval))

    def _latest_expected_bar(self, interval: str, now: pd.Timestamp) -> pd.Timestamp | None:
        if self.cal is None:
            return None
        m = INTERVAL_MIN[interval]
        today = now.date()
        if m >= 1440:
            return None
        if self.cal.is_trading_day(today):
            o, c = self.cal.session(today)
            if now >= o + pd.Timedelta(minutes=m):
                if now >= c:
                    sess_min = int((c - o).total_seconds() // 60)
                    return o + pd.Timedelta(minutes=((sess_min - 1) // m) * m)
                elapsed_min = int((now - o).total_seconds() // 60)
                return o + pd.Timedelta(minutes=(elapsed_min // m - 1) * m)
        prev_d = self.cal.last_trading_day(today - pd.Timedelta(days=1))
        po, pc = self.cal.session(prev_d)
        sess_min = int((pc - po).total_seconds() // 60)
        return po + pd.Timedelta(minutes=((sess_min - 1) // m) * m)

    def get(self, exch: str, token: str, interval: str, now: pd.Timestamp, refresh=True) -> pd.DataFrame:
        key = (exch, token, interval)
        df = self._load(key)
        m = INTERVAL_MIN[interval]

        if not df.empty and self.cal is not None:
            if interval == "ONE_DAY":
                today = now.date()
                done_today = self.cal.is_trading_day(today) and now >= self.cal.session(today)[1] + pd.Timedelta(minutes=10)
                expected_day = today if done_today else self.cal.last_trading_day(today - pd.Timedelta(days=1))
                if df.index[-1].date() >= expected_day:
                    return df
            else:
                expected_bar = self._latest_expected_bar(interval, now)
                if expected_bar is not None and df.index[-1] >= expected_bar:
                    return df

        due = df.empty or (refresh and self.p is not None and (now - df.index[-1]).total_seconds() / 60 >= m)
        if due and self.p is not None:
            lb = self.cfg["data"]["lookback_days"][interval]
            if not df.empty:
                start = df.index[-1] - pd.Timedelta(minutes=m * 3)
            else:
                start = (now - pd.Timedelta(days=lb)).normalize() + pd.Timedelta(hours=9, minutes=15)
            try:
                new = self.p.candles(exch, token, interval, start.tz_convert(self.cfg["session"]["tz"]), now)
                if not new.empty:
                    df = pd.concat([df, new])
                    df = df[~df.index.duplicated(keep="last")].sort_index()
                    df = df[df.index >= now - pd.Timedelta(days=lb + 5)]
                    self.mem[key] = df
                    dst = self._path(*key)
                    tmp = dst.with_suffix(".csv.tmp")
                    df.to_csv(tmp)
                    tmp.replace(dst)
            except Exception as e:
                log.warning("Candle fetch failed for %s %s (%s): %s", exch, token, interval, e)
                if df.empty:
                    raise
        return df
