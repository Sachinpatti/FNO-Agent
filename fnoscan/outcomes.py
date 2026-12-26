"""Trade-outcome simulation shared by live outcome tracking and the backtester.
Conservative assumptions: limit entry at the entry reference; stop checked before target within a bar;
no target credit on the entry bar; gaps through the stop exit at the open."""
from __future__ import annotations
import pandas as pd
from .indicators import invert


def simulate_trade(sgn: int, entry: float, stop: float, target: float, bars: pd.DataFrame, *, entry_valid: int,
                   max_hold: int, force_exit_time=None, bar_minutes: int = 5) -> dict:
    """`bars`: candles strictly AFTER the alert time. Returns dict(state, entry_ts, exit_ts, entry_px, exit_px)."""
    if sgn < 0:
        bars = invert(bars)
        entry, stop, target = -entry, -stop, -target
    res = dict(state="NOT_FILLED", entry_ts=None, exit_ts=None, entry_px=None, exit_px=None)
    filled, held = False, 0
    for i, (ts, b) in enumerate(bars.iterrows()):
        end = ts + pd.Timedelta(minutes=bar_minutes)
        if not filled:
            if i >= entry_valid:
                res["state"] = "NOT_FILLED_EXPIRED"; break
            if b.low <= stop and b.low < entry:           # invalidated before/while filling -> no trade
                res["state"] = "INVALIDATED_BEFORE_ENTRY"; break
            if b.low <= entry:
                filled = True
                res.update(state="OPEN", entry_ts=ts, entry_px=entry)
                held = 0
                if force_exit_time is not None and end.time() >= force_exit_time:
                    return _close(res, sgn, end, b.close, "TIME_EXIT")
            continue
        held += 1
        if b.low <= stop:
            return _close(res, sgn, end, min(stop, b.open), "STOP")
        if b.high >= target:
            return _close(res, sgn, end, target, "TARGET")
        if (force_exit_time is not None and end.time() >= force_exit_time) or held >= max_hold:
            return _close(res, sgn, end, b.close, "TIME_EXIT")
    return res


def _close(res, sgn, ts, px, state):
    res.update(state=state, exit_ts=ts, exit_px=px)
    if sgn < 0:
        res["entry_px"], res["exit_px"] = -res["entry_px"], -res["exit_px"]
    return res
