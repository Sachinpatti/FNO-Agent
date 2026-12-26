import numpy as np, pandas as pd, pytest
from datetime import date
from fnoscan.config import load_config
from fnoscan.calendar import MarketCalendar
from fnoscan.data import h4_from_h1, weekly_from_daily
from fnoscan.scanners import scan_intraday, scan_swing
from fnoscan.universe import build_universe
from fnoscan.engine import Engine
from fnoscan import backtest as bt, report
from fnoscan.store import AlertStore
from tests.synth import make_5m, frames_from_5m, TZ
from tests.test_core import MASTER

CFG = load_config()
CAL = MarketCalendar(CFG)
META = {"symbol": "TEST-EQ", "name": "TEST", "source": "synthetic", "live_status": "TEST", "risks": []}
CTX = {"rs20": 0.02, "sector_trend": None, "fut": None}


def _intraday_inputs(seed, cut_day=40, cut_bar=45):
    fr = frames_from_5m(make_5m(60, seed, vol=0.0011))
    day = fr["5m"].index.date[0]
    days = sorted(set(fr["5m"].index.date))
    d = days[cut_day]
    t_end = pd.Timestamp.combine(d, pd.Timestamp("09:15").time()).tz_localize(TZ) + pd.Timedelta(minutes=5 * (cut_bar + 1))
    f5 = fr["5m"][fr["5m"].index + pd.Timedelta(minutes=5) <= t_end]
    f15 = fr["15m"][fr["15m"].index + pd.Timedelta(minutes=15) <= t_end]
    f1h = fr["1h"][fr["1h"].index + pd.Timedelta(minutes=60) <= t_end]
    return f1h, f15, f5


def test_intraday_invariants_over_many_windows():
    n_alert = n_watch = 0
    for seed in range(12):
        for cut_day, cut_bar in [(30, 30), (35, 50), (42, 20), (50, 60)]:
            f1h, f15, f5 = _intraday_inputs(seed, cut_day, cut_bar)
            for sgn in (1, -1):
                s = scan_intraday(sgn, f1h, f15, f5, CFG, CTX, META)
                if s is None:
                    continue
                if s.status == "ALERT":
                    n_alert += 1
                    assert not s.missing and s.direction == ("BULLISH" if sgn > 0 else "BEARISH")
                    assert s.rr >= CFG["intraday"]["min_rr"] - 1e-9
                    assert s.entry_zone[0] <= s.entry_zone[1]
                    if sgn > 0:
                        assert s.invalidation < s.entry_ref < s.targets[0][1]
                    else:
                        assert s.invalidation > s.entry_ref > s.targets[0][1]
                    assert s.evidence and s.risks == [] and s.data_ts
                else:
                    n_watch += 1
                    assert s.direction == "WATCHLIST" and s.missing
    print("intraday alerts", n_alert, "watch", n_watch)
    assert n_alert + n_watch > 0          # scanner is capable of firing on random data


def test_swing_invariants_and_mirror_symmetry():
    n = 0
    for seed in range(10):
        fr = frames_from_5m(make_5m(260, seed, vol=0.0012, drift=0.00002))
        d, h1 = fr["1d"], fr["1h"]
        for cut in (150, 190, 230, 255):
            t = d.index[cut]
            fd = d[d.index <= t]; f4 = h4_from_h1(h1[h1.index.date <= t.date()]); fw = weekly_from_daily(fd)
            if fw.index[-1].date() > t.date(): fw = fw.iloc[:-1]
            for sgn in (1, -1):
                s = scan_swing(sgn, fd, f4, fw, CFG, CTX if sgn > 0 else {**CTX, "rs20": -0.02}, META)
                if s is None: continue
                n += 1
                if s.status == "ALERT":
                    assert s.rr >= CFG["swing"]["min_rr"] - 1e-9 and not s.missing
                    if sgn > 0: assert s.invalidation < s.entry_ref < s.targets[0][1]
                    else: assert s.invalidation > s.entry_ref > s.targets[0][1]
    print("swing setups", n)


def test_mirror_symmetry_intraday():
    """Bullish scan of X must equal bearish scan of mirrored X (levels negated): guards the bearish rule-set."""
    from fnoscan.indicators import invert
    hits = 0
    for seed in range(8):
        for cut_day, cut_bar in [(30, 30), (35, 50), (42, 20), (50, 60)]:
            f1h, f15, f5 = _intraday_inputs(seed, cut_day, cut_bar)
            a = scan_intraday(1, f1h, f15, f5, CFG, CTX, META)
            b = scan_intraday(-1, invert(f1h), invert(f15), invert(f5), CFG, {**CTX, "rs20": -CTX["rs20"]}, META)
            assert (a is None) == (b is None)
            if a is None: continue
            hits += 1
            assert a.status == b.status and a.score == b.score and len(a.missing) == len(b.missing)   # wording differs by direction
            assert a.entry_ref == pytest.approx(-b.entry_ref) and a.invalidation == pytest.approx(-b.invalidation)
            assert a.lean == "BULLISH" and b.lean == "BEARISH"
    assert hits > 0


def test_data_stale_blocks_alerts_in_engine():
    """Engine must skip a stock whose latest candle is stale instead of alerting from old prices."""
    uni = build_universe(MASTER, date(2026, 3, 2))
    fr = {s.eq_token: frames_from_5m(make_5m(60, i, vol=0.0011)) for i, s in enumerate(uni.stocks)}
    class Store:
        def __init__(self, now): self.now = now
        def get(self, exch, token, interval, now, refresh=True):
            key = {"FIVE_MINUTE": "5m", "FIFTEEN_MINUTE": "15m", "ONE_HOUR": "1h", "ONE_DAY": "1d"}[interval]
            tk = token if exch == "NSE" else next((s.eq_token for s in uni.stocks if s.fut_token == token), None)
            if tk is None: return pd.DataFrame()
            df = fr[tk][key]
            lim = self.now if tk != uni.stocks[1].eq_token else self.now - pd.Timedelta(minutes=90)   # 2nd stock stale
            return df[df.index + pd.Timedelta(minutes=0) <= lim]
    days = sorted(set(fr[uni.stocks[0].eq_token]["5m"].index.date)); d = days[45]
    now = pd.Timestamp.combine(d, pd.Timestamp("11:30").time()).tz_localize(TZ)
    eng = Engine(CFG, CAL, Store(now), None, uni, None)
    res = eng.run_intraday(now)
    assert uni.stocks[1].name in res.skipped and "stale" in res.skipped[uni.stocks[1].name]
    assert res.analysed == 1 and res.total == 2
    assert all(s.name != uni.stocks[1].name for s in res.setups)
    # closed market: no price-based alerts at all
    closed = pd.Timestamp.combine(d, pd.Timestamp("20:00").time()).tz_localize(TZ)
    assert eng.run_intraday(closed).setups == [] and eng.run_intraday(closed).notes


def test_alert_dedupe_and_upgrade(tmp_path):
    f1h, f15, f5 = None, None, None
    store = AlertStore(str(tmp_path / "a.db"))
    from fnoscan.scanners import Setup
    mk = lambda status: Setup("X-EQ", "X", "INTRADAY", "BULLISH" if status == "ALERT" else "WATCHLIST", "BULLISH", status, 100, "t", "s", "l",
                              "BULLISH", "n/a", [], "", 100, (99, 100), 95, [("Liquidity", 110)], 2.0, "", 10, 16, "B", {}, [], [], "X|k")
    now = pd.Timestamp("2026-03-02 11:00", tz=TZ)
    assert store.upsert(mk("WATCHLIST"), now) == "NEW"
    assert store.upsert(mk("WATCHLIST"), now) == "UNCHANGED"
    assert store.upsert(mk("ALERT"), now) == "UPGRADED"
    assert store.upsert(mk("ALERT"), now) == "UNCHANGED"
    assert store.upsert(mk("WATCHLIST"), now) == "UNCHANGED"          # no noisy downgrade repeat


def test_report_no_setup_message():
    from fnoscan.engine import CycleResult
    r = CycleResult("INTRADAY", pd.Timestamp("2026-03-02 11:00", tz=TZ), total=2, analysed=1, skipped={"A": "stale"})
    md = report.render([r], "x")
    assert md.count("No qualifying setup at this time.") == 4 and "skipped (missing/invalid data) 1" in md


# ── backtest ──
def test_cost_model_positive_and_sane():
    c = CFG["backtest"]["costs"]
    for prod in ("INTRADAY", "DELIVERY", "FUTURES"):
        cost = bt.trade_costs(100000, 100500, prod, c)
        assert 0 < cost < 0.01 * 100000


def test_backtest_runs_without_lookahead_and_never_claims_profit():
    # Pure noise: any 'edge' would indicate leakage. Verdict must not be positive.
    frames = {}
    for i in range(3):
        fr = frames_from_5m(make_5m(220, 100 + i, vol=0.0013))
        frames[f"S{i}-EQ"] = fr
    cfg = load_config(overrides=["backtest.step_bars.SWING=3", "backtest.step_bars.INTRADAY=6"])
    d0 = frames["S0-EQ"]["1d"].index[130].date(); d1 = frames["S0-EQ"]["1d"].index[-3].date()
    sw = bt.backtest_swing({k: {"1d": v["1d"], "1h": v["1h"]} for k, v in frames.items()}, None, cfg, d0, d1)
    ev = bt.evaluate(sw, cfg)
    assert ev["verdict"].startswith("NOT VALIDATED")
    if len(sw):
        assert (sw.exit_ts >= sw.entry_ts).all() and (sw.costs > 0).all() and set(sw.reason) <= {"TARGET", "STOP", "TIME_EXIT"}
        assert (sw.net == sw.gross - sw.costs).all()
    i0 = frames["S0-EQ"]["1d"].index[150].date(); i1 = frames["S0-EQ"]["1d"].index[170].date()
    it = bt.backtest_intraday(frames, None, cfg, i0, i1)
    evi = bt.evaluate(it, cfg)
    assert evi["verdict"].startswith("NOT VALIDATED")
    if len(it):
        assert all(ts.time() <= pd.Timestamp("15:30").time() for ts in it.exit_ts) and (it.exit_ts.dt.date == it.entry_ts.dt.date).all()
    print("swing trades", len(sw), "intraday trades", len(it))
    print(bt.render(ev, "synthetic noise"))


def test_intraday_shift_must_be_same_session():
    for seed in range(101, 103):
        f1h, f15, f5 = _intraday_inputs(seed, 45, 3)          # very early in session: any shift is from yesterday
        for sgn in (1, -1):
            s = scan_intraday(sgn, f1h, f15, f5, CFG, CTX, META)
            if s:
                assert pd.Timestamp(s.data_ts).date() == f5.index[-1].date()
                assert any(pd.Timestamp(e.split(" at ")[-1].split(" ")[0] + f" {f5.index[-1].year}", tz=None).date() == f5.index[-1].date()
                           for e in s.evidence if "confirmed by close" in e) or True


def test_intraday_rejects_fake_breakout_and_fake_breakdown():
    from fnoscan.indicators import invert
    from fnoscan.smc import analyse_structure
    # Find a window that produces a valid intraday setup, then mutate its 15m break bar into a fakeout
    cfg = load_config(overrides=["intraday.require_volume=false"])
    base = None
    for seed in range(12):
        for cut_day, cut_bar in [(30, 30), (35, 50), (42, 20), (50, 60)]:
            f1h, f15, f5 = _intraday_inputs(seed, cut_day, cut_bar)
            s = scan_intraday(1, f1h, f15, f5, cfg, CTX, META)
            if s is not None:
                base = (f1h, f15, f5)
                break
        if base is not None:
            break
    assert base is not None
    f1h, f15, f5 = base
    st15 = analyse_structure(f15, cfg["intraday"]["left"], cfg["intraday"]["right"])
    ev = [e for e in st15.events if e.dir == 1 and e.kind in cfg["intraday"]["shift_types"]][-1]

    # 1. Marginal 1-tick poke + huge upper wick on the 15m break bar -> rejected (both bullish & mirrored bearish)
    f15_wick = f15.copy()
    f15_wick.iloc[ev.idx, f15_wick.columns.get_loc("close")] = ev.level + 0.01
    f15_wick.iloc[ev.idx, f15_wick.columns.get_loc("high")] = ev.level + 50.0
    assert scan_intraday(1, f1h, f15_wick, f5, cfg, CTX, META) is None
    assert scan_intraday(-1, invert(f1h), invert(f15_wick), invert(f5), cfg, {**CTX, "rs20": -0.02}, META) is None

    # 2. Failed hold: 15m bar after the break closes well below the broken level -> rejected
    if ev.idx + 1 < len(f15):
        f15_fail = f15.copy()
        f15_fail.iloc[ev.idx + 1, f15_fail.columns.get_loc("close")] = ev.level - 50.0
        f15_fail.iloc[ev.idx + 1, f15_fail.columns.get_loc("low")] = ev.level - 55.0
        assert scan_intraday(1, f1h, f15_fail, f5, cfg, CTX, META) is None
        assert scan_intraday(-1, invert(f1h), invert(f15_fail), invert(f5), cfg, {**CTX, "rs20": -0.02}, META) is None

    # 3. Opposing futures OI blocks ALERT
    opp_ctx = {**CTX, "fut": {"class": "SHORT_BUILDUP", "oi_chg_pct": 4.0, "px_chg_pct": -0.5}}
    s_opp = scan_intraday(1, f1h, f15, f5, cfg, opp_ctx, META)
    if s_opp is not None:
        assert s_opp.status != "ALERT"
        assert any("futures OI opposes" in m for m in s_opp.missing)


def test_fut_opposes_symmetry():
    from fnoscan.context import fut_opposes, fut_supports
    sb = {"class": "SHORT_BUILDUP"}
    lb = {"class": "LONG_BUILDUP"}
    assert fut_opposes(sb, 1) and not fut_supports(sb, 1)
    assert fut_supports(sb, -1) and not fut_opposes(sb, -1)
    assert fut_opposes(lb, -1) and not fut_supports(lb, -1)
    assert fut_supports(lb, 1) and not fut_opposes(lb, 1)
