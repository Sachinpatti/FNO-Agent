import os, logging
import numpy as np, pandas as pd, pytest
from fnoscan.config import load_config, Secrets, ConfigError, RedactFilter
from fnoscan.calendar import MarketCalendar
from fnoscan.data import validate_candles, resample_ohlcv, h4_from_h1, completed_only, weekly_from_daily
from fnoscan.universe import build_universe
from fnoscan.smc import analyse_structure, sell_side_sweeps, bullish_fvgs
from fnoscan.indicators import atr, invert, vwap
from fnoscan.outcomes import simulate_trade
from datetime import date
from tests.synth import make_5m, frames_from_5m, TZ

CFG = load_config()
CAL = MarketCalendar(CFG)


# ── secrets ──
def test_secrets_missing_env(monkeypatch):
    for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ConfigError):
        Secrets.from_env()

def test_secrets_never_repr_or_log(caplog):
    s = Secrets("KEY12345", "A123456", "9876", "TOTPSECRETXYZ")
    assert "KEY12345" not in repr(s) and "9876" not in str(s)
    f = RedactFilter(s.values())
    rec = logging.LogRecord("x", logging.INFO, "", 0, "login with KEY12345 and TOTPSECRETXYZ", (), None)
    f.filter(rec)
    assert "KEY12345" not in rec.getMessage() and "TOTPSECRETXYZ" not in rec.getMessage()


# ── validation ──
def _now(m5): return m5.index[-1] + pd.Timedelta(minutes=5)

def test_validation_dupes_malformed_missing_stale():
    m5 = make_5m(10)
    now = _now(m5)
    dup = pd.concat([m5, m5.iloc[[5]]])
    df, rep = validate_candles(dup, "FIVE_MINUTE", now, CFG, CAL, check_stale=False)
    assert rep.duplicates == 1 and rep.ok
    bad = m5.copy(); bad.iloc[3, bad.columns.get_loc("high")] = bad.iloc[3].low - 1
    df, rep = validate_candles(bad, "FIVE_MINUTE", now, CFG, CAL, check_stale=False)
    assert len(df) == len(m5) - 1
    gap = m5.drop(m5.index[100:140])
    _, rep = validate_candles(gap, "FIVE_MINUTE", now, CFG, CAL, check_stale=False)
    assert not rep.ok and rep.missing_ratio > 0.05
    # stale: market open at 11:00 but last candle 10:00
    t = pd.Timestamp("2026-01-16 11:00", tz=TZ)
    old = m5[m5.index <= pd.Timestamp("2026-01-16 10:00", tz=TZ)]
    _, rep = validate_candles(old, "FIVE_MINUTE", t, CFG, CAL)
    assert rep.stale and not rep.ok
    _, rep = validate_candles(pd.DataFrame(), "FIVE_MINUTE", t, CFG, CAL)
    assert not rep.ok

def test_completed_only_drops_forming_candle():
    m5 = make_5m(3)
    now = pd.Timestamp("2026-01-07 10:02", tz=TZ)
    out = completed_only(m5[m5.index <= now], "FIVE_MINUTE", now, CAL)
    assert out.index[-1] == pd.Timestamp("2026-01-07 09:55", tz=TZ)

def test_resampling_consistent():
    fr = frames_from_5m(make_5m(8))
    assert len(fr["15m"]) == 25 * 8 and len(fr["1h"]) == 7 * 8
    assert abs(fr["1h"].volume.sum() - fr["5m"].volume.sum()) < 1e-6
    h4 = h4_from_h1(fr["1h"])
    assert len(h4) == 2 * 8 and h4.high.max() == fr["5m"].high.max()


# ── universe ──
def _row(token, sym, name, exp, inst, seg, lot=100): return dict(token=str(token), symbol=sym, name=name, expiry=exp, strike="-1", lotsize=str(lot), instrumenttype=inst, exch_seg=seg, tick_size="5")

MASTER = [
    _row(1, "RELIANCE-EQ", "RELIANCE", "", "", "NSE"), _row(2, "TCS-EQ", "TCS", "", "", "NSE"), _row(3, "TCS-BE", "TCS", "", "", "NSE"),
    _row(10, "RELIANCE28JUL26FUT", "RELIANCE", "28JUL2026", "FUTSTK", "NFO"), _row(11, "RELIANCE25AUG26FUT", "RELIANCE", "25AUG2026", "FUTSTK", "NFO"),
    _row(12, "RELIANCE28JUL26FUT", "RELIANCE", "28JUL2026", "FUTSTK", "NFO"),                      # duplicate token row
    _row(13, "RELIANCE28JUL2630000CE", "RELIANCE", "28JUL2026", "OPTSTK", "NFO"), _row(14, "RELIANCE28JUL2631000CE", "RELIANCE", "28JUL2026", "OPTSTK", "NFO"),
    _row(20, "TCS28JUL26FUT", "TCS", "28JUL2026", "FUTSTK", "NFO"), _row(21, "NIFTY28JUL26FUT", "NIFTY", "28JUL2026", "FUTIDX", "NFO"),
    _row(22, "GHOST28JUL26FUT", "GHOST", "28JUL2026", "FUTSTK", "NFO"), _row(23, "OLD28MAY26FUT", "OLD", "28MAY2026", "FUTSTK", "NFO"),
]

def test_universe_unique_stocks_and_mapping():
    u = build_universe(MASTER, date(2026, 7, 1), nse_reference={"RELIANCE", "TCS", "INFY"})
    names = [s.name for s in u.stocks]
    assert names == ["RELIANCE", "TCS"]                                  # index, options, duplicates, expired not counted
    r = u.stocks[0]
    assert r.eq_token == "1" and r.fut_token == "10" and r.next_fut_token == "11"
    assert "GHOST" in u.skipped and "OLD" not in names
    assert u.stocks[1].nse_symbol == "TCS-EQ"                             # prefers -EQ over -BE
    assert u.discrepancies["in_nse_not_angel"] == ["INFY"] and u.discrepancies["in_angel_not_nse"] == []

def test_universe_rollover_near_expiry():
    u = build_universe(MASTER, date(2026, 7, 27), rollover_days=3)
    assert u.stocks[0].fut_token == "11"                                  # rolled to next month

def test_universe_schema_change_detected():
    with pytest.raises(ValueError):
        build_universe([{"token": "1"}], date(2026, 7, 1))


# ── SMC ──
def test_structure_no_lookahead_prefix_property():
    for seed in range(5):
        df = frames_from_5m(make_5m(15, seed))["15m"]
        full = analyse_structure(df, 2, 2)
        for k in (60, 120, 200, 300):
            part = analyse_structure(df.iloc[:k], 2, 2)
            exp = [(e.idx, e.kind, e.dir, round(e.level, 6)) for e in full.events if e.idx < k]
            assert [(e.idx, e.kind, e.dir, round(e.level, 6)) for e in part.events] == exp

def test_structure_bos_choch_labels():
    # up leg (BOS), then pullback and break below last low (CHoCH)
    closes = [10, 11, 12, 11, 10.5, 11.5, 13, 12, 11, 10, 9, 8, 8.5, 9]
    df = pd.DataFrame({"open": closes, "close": closes, "high": [c + .2 for c in closes], "low": [c - .2 for c in closes], "volume": 1.0},
                      index=pd.date_range("2026-01-05 09:15", periods=len(closes), freq="15min", tz=TZ))
    st = analyse_structure(df, 1, 1)
    kinds = [(e.kind, e.dir) for e in st.events]
    assert ("BOS", 1) in kinds and ("CHoCH", -1) in kinds

def test_sweep_requires_close_back_inside():
    base = [10, 11, 12, 11, 10, 11, 12, 13, 12, 11]
    def build(last_close):
        c = base + [last_close]
        lo = [x - .1 for x in c]; lo[-1] = 9.2                           # wick below swing low (~9.9)
        return pd.DataFrame({"open": c, "close": c, "high": [x + .1 for x in c], "low": lo, "volume": 1.0},
                            index=pd.date_range("2026-01-05 09:15", periods=len(c), freq="15min", tz=TZ))
    ok = build(10.5); st = analyse_structure(ok, 1, 1)
    assert len(sell_side_sweeps(ok, st)) == 1
    brk = build(9.4); st = analyse_structure(brk, 1, 1)
    assert len(sell_side_sweeps(brk, st)) == 0                           # closed below = real break, not a sweep

def test_fvg_detection_and_fill():
    h = [10.0, 10.5, 12.0, 12.5, 12.4, 12.3]; l = [9.5, 10.0, 11.5, 11.5, 11.0, 10.2]   # bar2 low 11.5 > bar0 high 10.0? make explicit
    df = pd.DataFrame({"open": l, "close": h, "high": h, "low": l, "volume": 1.0}, index=pd.date_range("2026-01-05 09:15", periods=6, freq="15min", tz=TZ))
    z = bullish_fvgs(df, pd.Series(1.0, index=df.index), 0.1)
    assert z and z[0].bottom == 10.0 and z[0].top == 11.5
    assert z[0].touched and not z[0].filled          # later lows reach 10.2: inside the gap (top 11.5) but above its base 10.0
    assert z[1].bottom == 10.5 and z[1].filled       # second gap (bars 1-3) is fully traded through by the 10.2 low

def test_invert_roundtrip_and_vwap():
    df = make_5m(3)
    inv = invert(invert(df)); assert np.allclose(inv.values, df.values)
    assert (invert(df).high >= invert(df).low).all()
    v = vwap(df); assert v.iloc[0] == pytest.approx((df.high.iloc[0] + df.low.iloc[0] + df.close.iloc[0]) / 3)
    assert v.iloc[75] == pytest.approx((df.high.iloc[75] + df.low.iloc[75] + df.close.iloc[75]) / 3)    # resets next day


# ── outcome simulation ──
def _bars(rows):
    idx = pd.date_range("2026-01-05 10:00", periods=len(rows), freq="5min", tz=TZ)
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx).assign(volume=1.0)

def test_sim_long_target_stop_priority_and_gap():
    # fill bar 0 (low<=entry), target hit later
    r = simulate_trade(1, 100, 95, 110, _bars([(101, 102, 99.5, 101), (101, 111, 100, 110)]), entry_valid=5, max_hold=50)
    assert r["state"] == "TARGET" and r["exit_px"] == 110
    # stop and target in same bar -> stop wins
    r = simulate_trade(1, 100, 95, 110, _bars([(101, 102, 99.5, 101), (101, 112, 94, 100)]), entry_valid=5, max_hold=50)
    assert r["state"] == "STOP"
    # no target credit on the fill bar even if high reaches target
    r = simulate_trade(1, 100, 95, 110, _bars([(105, 111, 99.5, 108), (108, 109, 107, 108)]), entry_valid=5, max_hold=1)
    assert r["state"] == "TIME_EXIT"
    # gap through stop exits at open
    r = simulate_trade(1, 100, 95, 110, _bars([(101, 102, 99.5, 101), (90, 92, 88, 91)]), entry_valid=5, max_hold=50)
    assert r["state"] == "STOP" and r["exit_px"] == 90
    # never filled
    r = simulate_trade(1, 100, 95, 110, _bars([(105, 106, 104, 105)] * 4), entry_valid=3, max_hold=50)
    assert r["state"] == "NOT_FILLED_EXPIRED"
    # invalidated before entry
    r = simulate_trade(1, 100, 95, 110, _bars([(98, 99, 94, 96)]), entry_valid=3, max_hold=50)
    assert r["state"] == "INVALIDATED_BEFORE_ENTRY"

def test_sim_short_mirror():
    r = simulate_trade(-1, 100, 105, 90, _bars([(99, 100.5, 98, 99), (99, 99.5, 89, 90)]), entry_valid=5, max_hold=50)
    assert r["state"] == "TARGET" and r["entry_px"] == 100 and r["exit_px"] == 90
    r = simulate_trade(-1, 100, 105, 90, _bars([(99, 100.5, 98, 99), (99, 106, 98, 99)]), entry_valid=5, max_hold=50)
    assert r["state"] == "STOP" and r["exit_px"] == 105
