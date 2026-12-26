"""Walk-forward replay of the EXACT live rules. At each decision time only data available then is passed to the scanner
(no look-ahead). Costs, slippage, conservative fills. Reports win rate, avg win/loss, expectancy, max drawdown,
regime split and an in-sample / out-of-sample verdict. A strategy is never labelled 'profitable' here."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import time as dtime
import numpy as np
import pandas as pd
from .data import h4_from_h1, weekly_from_daily
from .context import relative_strength
from .scanners import scan_intraday, scan_swing
from .outcomes import simulate_trade


def trade_costs(buy_val: float, sell_val: float, product: str, c: dict) -> float:
    brk = min(c["brokerage_flat"], c["brokerage_pct"] * buy_val) + min(c["brokerage_flat"], c["brokerage_pct"] * sell_val)
    if product == "INTRADAY":
        stt, exch, stamp = c["stt_intraday_sell_pct"] * sell_val, c["exch_txn_pct"] * (buy_val + sell_val), c["stamp_intraday_buy_pct"] * buy_val
    elif product == "DELIVERY":
        stt, exch, stamp = c["stt_delivery_pct"] * (buy_val + sell_val), c["exch_txn_pct"] * (buy_val + sell_val), c["stamp_delivery_buy_pct"] * buy_val
    else:  # FUTURES
        stt, exch, stamp = c["stt_futures_sell_pct"] * sell_val, c["exch_txn_futures_pct"] * (buy_val + sell_val), c["stamp_futures_buy_pct"] * buy_val
    sebi = c["sebi_pct"] * (buy_val + sell_val)
    return brk + stt + exch + sebi + stamp + c["gst_pct"] * (brk + exch + sebi)


def regime(bench_d: pd.DataFrame | None, d) -> str:
    if bench_d is None:
        return "UNKNOWN"
    b = bench_d[bench_d.index.date < d]["close"]
    if len(b) < 60:
        return "UNKNOWN"
    sma = b.rolling(50).mean()
    return "UPTREND" if b.iloc[-1] > sma.iloc[-1] and sma.iloc[-1] > sma.iloc[-6] else \
           "DOWNTREND" if b.iloc[-1] < sma.iloc[-1] and sma.iloc[-1] < sma.iloc[-6] else "RANGE"


def _book(setup, sim, sgn, product, cfg, bench_d, category):
    bt = cfg["backtest"]
    if sim["state"] not in ("TARGET", "STOP", "TIME_EXIT"):
        return None
    slip = bt["slippage_bps"][category] / 1e4
    e = sim["entry_px"] * (1 + slip * sgn)               # adverse slippage both sides
    x = sim["exit_px"] * (1 - slip * sgn)
    risk_ps = abs(sim["entry_px"] - setup.invalidation)
    qty = int(bt["risk_per_trade"] // risk_ps) if risk_ps > 0 else 0
    qty = min(qty, int(bt["capital"] // sim["entry_px"]))
    if qty < 1:
        return None
    gross = (x - e) * sgn * qty
    buy_val, sell_val = (e * qty, x * qty) if sgn > 0 else (x * qty, e * qty)
    cost = trade_costs(buy_val, sell_val, product, bt["costs"])
    net = gross - cost
    return dict(symbol=setup.symbol, category=category, direction="BULLISH" if sgn > 0 else "BEARISH", grade=setup.grade,
                alert_ts=setup.data_ts, entry_ts=sim["entry_ts"], exit_ts=sim["exit_ts"], entry=e, exit=x, stop=setup.invalidation,
                qty=qty, gross=gross, costs=cost, net=net, r_net=net / (risk_ps * qty), reason=sim["state"],
                regime=regime(bench_d, sim["entry_ts"].date()), setup=setup.extra.get("sub"))


def backtest_swing(frames: dict, bench_d, cfg, start, end, symbols=None) -> pd.DataFrame:
    """frames[symbol] = {'1d': df, '1h': df}. Decision after each daily close; execution on 1h bars."""
    bt, trades = cfg["backtest"], []
    for sym, fr in frames.items():
        if symbols and sym not in symbols: continue
        d, h1 = fr["1d"], fr["1h"]
        h4_all, fw_all = h4_from_h1(h1), weekly_from_daily(d)
        busy_until = None
        days = [t for t in d.index if start <= t.date() <= end][:: bt["step_bars"]["SWING"]]
        for t in days:
            dd = t.date()
            if busy_until is not None and t < busy_until: continue
            fd = d[d.index <= t]
            if len(fd) < cfg["swing"]["min_bars_daily"]: continue
            f4h = h4_all[h4_all.index.date <= dd]; fw = fw_all[fw_all.index.date <= dd]
            ctx = {"rs20": relative_strength(fd, bench_d[bench_d.index <= t] if bench_d is not None else None, cfg["swing"]["rs_days"]),
                   "sector_trend": None, "fut": None}
            meta = {"symbol": sym, "name": sym}
            for sgn in (1, -1):
                s = scan_swing(sgn, fd.tail(500), f4h.tail(400), fw.tail(200), cfg, ctx, meta)
                if not s or s.status != "ALERT" or not s.targets: continue
                nxt = h1[h1.index.date > dd]
                sim = simulate_trade(sgn, s.entry_ref, s.invalidation, s.targets[0][1], nxt, entry_valid=bt["entry_valid_bars"]["SWING"],
                                     max_hold=bt["max_hold_bars"]["SWING"], bar_minutes=60)
                prod = bt["swing_bull_product"] if sgn > 0 else bt["swing_bear_product"]
                tr = _book(s, sim, sgn, prod, cfg, bench_d, "SWING")
                if tr:
                    trades.append(tr); busy_until = tr["exit_ts"]
                break
    return pd.DataFrame(trades)


def backtest_intraday(frames: dict, bench_d, cfg, start, end, symbols=None) -> pd.DataFrame:
    """frames[symbol] = {'1d','1h','15m','5m'}. Decisions every step_bars 5m bars; one trade per symbol per day."""
    bt, ic, trades = cfg["backtest"], cfg["intraday"], []
    force = dtime(15, 15)
    for sym, fr in frames.items():
        if symbols and sym not in symbols: continue
        d, h1, m15, m5 = fr["1d"], fr["1h"], fr["15m"], fr["5m"]
        close_of = lambda day: pd.Timestamp.combine(day, dtime(15, 30)).tz_localize(m5.index.tz)
        h1_end = pd.Series([min(t + pd.Timedelta(minutes=60), close_of(t.date())) for t in h1.index], index=h1.index)
        m15_end = m15.index + pd.Timedelta(minutes=15)
        m5_end = m5.index + pd.Timedelta(minutes=5)
        for day in sorted({t.date() for t in m5.index if start <= t.date() <= end}):
            idx = np.where(m5.index.date == day)[0]
            traded = False
            for k in idx[(int(bt["step_bars"]["INTRADAY"]) - 1)::bt["step_bars"]["INTRADAY"]]:
                if traded: break
                t_end = m5_end[k]
                if t_end.time() < dtime(10, 0) or t_end.time() > dtime(14, 45): continue
                f5 = m5.iloc[max(0, k - 700):k + 1]
                f15 = m15[m15_end <= t_end].tail(400); f1h = h1[(h1_end <= t_end).to_numpy()].tail(500)
                dly = d[d.index.date < day]
                if len(f15) < ic["min_bars"] or len(f1h) < ic["min_bars"] or len(dly) < 30: continue
                ctx = {"rs20": relative_strength(dly, bench_d, cfg["swing"]["rs_days"]) if bench_d is not None else None, "sector_trend": None, "fut": None}
                meta = {"symbol": sym, "name": sym}
                for sgn in (1, -1):
                    s = scan_intraday(sgn, f1h, f15, f5, cfg, ctx, meta)
                    if not s or s.status != "ALERT" or not s.targets: continue
                    nxt = m5.iloc[k + 1:]; nxt = nxt[nxt.index.date == day]
                    sim = simulate_trade(sgn, s.entry_ref, s.invalidation, s.targets[0][1], nxt, entry_valid=bt["entry_valid_bars"]["INTRADAY"],
                                         max_hold=bt["max_hold_bars"]["INTRADAY"], force_exit_time=force, bar_minutes=5)
                    tr = _book(s, sim, sgn, "INTRADAY", cfg, bench_d, "INTRADAY")
                    traded = True
                    if tr: trades.append(tr)
                    break
    return pd.DataFrame(trades)


def metrics(t: pd.DataFrame) -> dict:
    if t is None or t.empty:
        return {"trades": 0}
    w, l = t[t.net > 0], t[t.net <= 0]
    eq = t.sort_values("exit_ts").net.cumsum()
    dd = float((eq - eq.cummax()).min())
    gp, gl = w.net.sum(), -l.net.sum()
    return {"trades": len(t), "win_rate": len(w) / len(t), "avg_win": float(w.net.mean()) if len(w) else 0.0,
            "avg_loss": float(l.net.mean()) if len(l) else 0.0, "expectancy_inr": float(t.net.mean()),
            "expectancy_R": float(t.r_net.mean()), "profit_factor": float(gp / gl) if gl > 0 else float("inf"),
            "net_pnl": float(t.net.sum()), "total_costs": float(t.costs.sum()), "max_drawdown_inr": dd}


def evaluate(trades: pd.DataFrame, cfg) -> dict:
    bt = cfg["backtest"]
    out = {"all": metrics(trades)}
    if trades.empty:
        out["verdict"] = "NOT VALIDATED: no trades generated"
        return out
    trades = trades.sort_values("entry_ts")
    cut = trades.entry_ts.iloc[int(len(trades) * (1 - bt["oos_fraction"]))]
    ins, oos = trades[trades.entry_ts < cut], trades[trades.entry_ts >= cut]
    out["in_sample"], out["out_of_sample"] = metrics(ins), metrics(oos)
    out["by_regime"] = {k: metrics(g) for k, g in trades.groupby("regime")}
    out["by_grade"] = {k: metrics(g) for k, g in trades.groupby("grade")}
    o = out["out_of_sample"]
    if o["trades"] < bt["min_oos_trades"]:
        out["verdict"] = f"NOT VALIDATED: only {o['trades']} out-of-sample trades (< {bt['min_oos_trades']} required)"
    elif o["expectancy_R"] <= 0 or o["profit_factor"] < bt["min_oos_profit_factor"]:
        out["verdict"] = "NOT VALIDATED: out-of-sample expectancy/profit factor does not clear the configured bar after costs"
    else:
        out["verdict"] = ("NO EVIDENCE OF FAILURE in out-of-sample test after costs (not a profitability claim: check regimes, "
                          "parameter stability, and forward paper-trading before relying on it)")
    return out


def render(ev: dict, title: str) -> str:
    f = lambda m: "no trades" if m.get("trades", 0) == 0 else (
        f"n={m['trades']} win={m['win_rate']:.1%} avgW={m['avg_win']:.0f} avgL={m['avg_loss']:.0f} "
        f"exp={m['expectancy_inr']:.0f} INR / {m['expectancy_R']:.2f}R PF={m['profit_factor']:.2f} net={m['net_pnl']:.0f} "
        f"costs={m['total_costs']:.0f} maxDD={m['max_drawdown_inr']:.0f}")
    L = [f"# Backtest: {title}", f"**Verdict:** {ev['verdict']}", "", f"All: {f(ev['all'])}"]
    for k in ("in_sample", "out_of_sample"):
        if k in ev: L.append(f"{k}: {f(ev[k])}")
    for k in ("by_regime", "by_grade"):
        for name, m in ev.get(k, {}).items(): L.append(f"{k[3:]} {name}: {f(m)}")
    L.append("\nAssumptions: costs/slippage per config (verify current statutory rates); limit entry at zone edge, stop-before-target in a bar, "
             "no target credit on the fill bar, gaps through stops exit at the open, one open trade per symbol. Results depend on thresholds: "
             "tuning on the out-of-sample window invalidates it.")
    return "\n".join(L)
