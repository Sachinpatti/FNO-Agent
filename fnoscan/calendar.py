"""NSE trading calendar: weekends, holidays file, special sessions, monthly-expiry detection."""
from __future__ import annotations
from datetime import date, datetime, time, timedelta
from pathlib import Path
import pandas as pd


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


class MarketCalendar:
    def __init__(self, cfg: dict):
        s = cfg["session"]
        self.tz = s["tz"]
        self.open, self.close = _t(s["open"]), _t(s["close"])
        self.special = s.get("special_sessions") or {}
        self.expiry_wd = s["monthly_expiry_weekday"]
        self.holidays: set[date] = set()
        p = Path(s["holidays_file"])
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.split("#")[0].strip()
                if line:
                    self.holidays.add(date.fromisoformat(line))

    def now(self) -> pd.Timestamp:
        return pd.Timestamp.now(tz=self.tz)

    def is_trading_day(self, d: date) -> bool:
        return str(d) in self.special or (d.weekday() < 5 and d not in self.holidays)

    def session(self, d: date) -> tuple[datetime, datetime]:
        sp = self.special.get(str(d))
        o, c = (_t(sp["open"]), _t(sp["close"])) if sp else (self.open, self.close)
        mk = lambda t: pd.Timestamp.combine(d, t).tz_localize(self.tz)
        return mk(o), mk(c)

    def next_trading_day(self, d: date) -> date:
        d += timedelta(days=1)
        while not self.is_trading_day(d):
            d += timedelta(days=1)
        return d

    def is_open(self, ts: pd.Timestamp | None = None) -> bool:
        ts = ts or self.now()
        if not self.is_trading_day(ts.date()):
            return False
        o, c = self.session(ts.date())
        return o <= ts < c

    def last_trading_day(self, d: date) -> date:
        while not self.is_trading_day(d):
            d -= timedelta(days=1)
        return d

    def is_expiry_day(self, d: date, expiries: list[date]) -> bool:
        """True if d equals any known stock-futures expiry from the instrument master (authoritative)."""
        return d in set(expiries)
