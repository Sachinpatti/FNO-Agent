"""Four independent scanners. Bullish rule-sets only; bearish = same rules on mirrored prices (symmetry by construction).
Entry, invalidation and confirmation rules are explicit; a setup is ALERT only if every mandatory rule passes,
otherwise WATCHLIST (developing) or nothing. Quality score = count of satisfied criteria, NOT a probability."""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import time as dtime
import numpy as np
import pandas as pd
from .indicators import atr, vwap, rvol_tod, rvol_daily, ema, invert
from .smc import (analyse_structure, sell_side_sweeps, bullish_fvgs, bullish_order_block, liquidity_above)
from .context import fut_supports, fut_opposes


@dataclass
class Setup:
    symbol: str; name: str; category: str; direction: str; lean: str; status: str
    price: float; data_ts: str; data_source: str; live_status: str
    htf_bias: str; sector_bias: str
    evidence: list; entry_trigger: str; entry_ref: float | None; entry_zone: tuple | None
    invalidation: float | None; targets: list; rr: float | None; rr_assumptions: str
    score: int; max_score: int; grade: str; score_breakdown: dict
    missing: list; risks: list; setup_key: str; extra: dict = field(default_factory=dict)


def grade(score: int, mx: int) -> str:
    f = score / mx if mx else 0
    return "A" if f >= .75 else "B" if f >= .55 else "C" if f >= .35 else "D"


def _lbl(x: int) -> str:
    return "BULLISH" if x > 0 else "BEARISH" if x < 0 else "NEUTRAL"


def _targets(entry: float, inval: float, liq: list[float], min_rr: float, fallback_r: list[float]):
    risk = entry - inval
    if risk <= 0:
        return [], None, "invalid risk"
    structural = [("Liquidity", v) for v in liq if (v - entry) / risk >= min_rr][:2]
    if structural:
        rr = (structural[0][1] - entry) / risk
        return structural, rr, "R:R = (first structural target - entry) / (entry - invalidation); entry at zone edge (limit-on-retest); excludes costs/slippage"
    if liq:
        return [("Liquidity", liq[0])], (liq[0] - entry) / risk, "nearest structural target gives R:R below minimum"
    proj = [(f"Projection {r}R", entry + r * risk) for r in fallback_r]
    return proj, fallback_r[0], "no structural liquidity overhead; targets are R-multiple PROJECTIONS (not market structure); excludes costs/slippage"


def _supports(ctx, key, sgn):
    v = ctx.get(key)
    return v is not None and sgn * v > 0


def _bar_close_pos(df: pd.DataFrame, idx: int) -> float:
    rng = float(df.high.iloc[idx] - df.low.iloc[idx])
    return float((df.close.iloc[idx] - df.low.iloc[idx]) / rng) if rng > 0 else 0.0


# ───────────────────────────── INTRADAY ─────────────────────────────
def intraday_core(f1h, f15, f5, cfg, sgn, ctx):
    c = cfg["intraday"]
    if min(len(f1h), len(f15), len(f5)) < c["min_bars"]:
        return None
    bull, ssl = ("bullish", "sell-side") if sgn > 0 else ("bearish", "buy-side")
    fm = lambda v: f"{sgn * v:.2f}"
    st1 = analyse_structure(f1h, c["htf_left"], c["htf_right"])
    htf = st1.trend                      # frames are already in "bullish view"; +1 = aligned with the trade direction
    if htf < 0 and not c["allow_counter_trend"]:
        return None
    st15 = analyse_structure(f15, c["left"], c["right"])
    a15 = atr(f15, c["atr_period"])
    n = len(f15)
    ups = [e for e in st15.events if e.dir == 1 and e.idx >= n - c["shift_lookback"] and e.kind in c["shift_types"]]
    if not ups:
        return None
    e = ups[-1]
    if c["same_session_only"] and f15.index[e.idx].date() != f5.index[-1].date():
        return None                                       # shift belongs to a previous session: not an intraday setup
    a15_e = float(a15.iloc[e.idx]) if not np.isnan(a15.iloc[e.idx]) else float(a15.iloc[-1])
    if np.isnan(a15_e):
        return None
    if (float(f15.close.iloc[e.idx]) - e.level) < c.get("min_break_atr", 0.15) * a15_e:
        return None                                       # marginal 1-tick poke beyond level (likely fakeout)
    if _bar_close_pos(f15, e.idx) < c.get("min_break_close_pos", 0.55):
        return None                                       # weak/rejection wick on break candle
    tol15 = c.get("retest_tolerance_atr", 0.25)
    for j in range(e.idx + 1, n):
        a15_j = float(a15.iloc[j]) if not np.isnan(a15.iloc[j]) else a15_e
        if float(f15.close.iloc[j]) < e.level - tol15 * a15_j:
            return None                                   # subsequent 15m close lost broken level (failed breakout)
    missing, evidence, sc = [], [], {}
    sc["htf_alignment"] = 2 if htf > 0 else 1
    evidence.append(f"1h structure {_lbl(htf)} (HTF context)")
    sc["structure_shift"] = 2 if e.kind == "CHoCH" else 1
    evidence.append(f"15m {bull} {e.kind} confirmed by close beyond {fm(e.level)} at {f15.index[e.idx]:%d-%b %H:%M}")

    sw = [s for s in sell_side_sweeps(f15, st15) if e.idx - c["sweep_window"] <= s.idx <= e.idx]
    sweep = sw[-1] if sw else None
    if sweep:
        sc["liquidity_sweep"] = 2
        evidence.append(f"{ssl.capitalize()} liquidity sweep: wick to {fm(sweep.extreme)} through swing {fm(sweep.level)}, closed back inside ({f15.index[sweep.idx]:%d-%b %H:%M})")
    else:
        missing.append(f"{ssl} liquidity sweep before the shift not found")

    disp = None
    disp_cpos = c.get("disp_close_pos", 0.55)
    for j in range(e.idx, min(e.idx + 3, n)):
        if (not np.isnan(a15.iloc[j])
                and f15.close.iloc[j] - f15.open.iloc[j] >= c["disp_atr"] * a15.iloc[j]
                and _bar_close_pos(f15, j) >= disp_cpos):
            disp = j
            break
    if disp is not None:
        sc["displacement"] = 1
        evidence.append(f"{bull.capitalize()} displacement candle body {(f15.close.iloc[disp]-f15.open.iloc[disp])/a15.iloc[disp]:.1f}x ATR(15m)")
    else:
        missing.append(f"no displacement candle (body >= {c['disp_atr']}x ATR) at the shift")

    start = sweep.idx if sweep else max(e.idx - 3, 0)
    fv = [z for z in bullish_fvgs(f15, a15, c["fvg_min_atr"]) if z.idx >= start and not z.filled]
    zone = fv[-1] if fv else (bullish_order_block(f15, disp) if disp is not None else None)
    if zone is not None and zone.filled:
        zone = None
    if zone:
        sc["entry_zone"] = 1
        lo_, hi_ = sorted((sgn * zone.bottom, sgn * zone.top))
        evidence.append(f"Unmitigated {zone.kind} {lo_:.2f}-{hi_:.2f} on 15m")
    else:
        missing.append("no unmitigated FVG/order-block entry zone")

    st5 = analyse_structure(f5, c["left"], c["right"])
    t_after = f15.index[e.idx] + pd.Timedelta(minutes=15)
    conf5 = [ev for ev in st5.events if ev.dir == 1 and f5.index[ev.idx] >= t_after]
    if conf5 and (not c.get("require_5m_trend", True) or st5.trend == 1):
        sc["5m_confirmation"] = 2
        evidence.append(f"5m {bull} {conf5[-1].kind} after the 15m shift (close beyond {fm(conf5[-1].level)})")
    elif conf5:
        missing.append(f"5m structure turned against setup after confirmation (possible fake{'out' if sgn > 0 else 'down'})")
    else:
        missing.append(f"5m {bull} structure confirmation not printed after the 15m shift")

    price = float(f5.close.iloc[-1])
    vw = float(vwap(f5).iloc[-1])
    if price > vw:
        sc["vwap"] = 1
        evidence.append(f"Price {fm(price)} {'above' if sgn>0 else 'below'} session VWAP {fm(vw)}")
    elif c["vwap_required"]:
        missing.append(f"price {'below' if sgn>0 else 'above'} session VWAP")
    rv = rvol_tod(f5, c["rvol_lookback_days"])
    rvl = float(np.nanmax([rv.iloc[-1], rv.tail(6).max()])) if rv.notna().any() else float("nan")
    if rvl >= c["rvol_min"]:
        sc["relative_volume"] = 1
        evidence.append(f"Relative volume {rvl:.1f}x (same-time-of-day basis)")
    elif c["require_volume"]:
        missing.append(f"relative volume {rvl:.1f}x below {c['rvol_min']}x" if np.isfinite(rvl) else "relative volume unavailable")

    if _supports(ctx, "rs20", sgn): sc["relative_strength"] = 1
    if _supports(ctx, "sector_trend", sgn): sc["sector_alignment"] = 1
    if fut_supports(ctx.get("fut"), sgn):
        sc["futures_oi"] = 1
        evidence.append(f"Futures OI {ctx['fut']['class'].replace('_',' ').lower()} (OI {ctx['fut']['oi_chg_pct']:+.1f}%, price {ctx['fut']['px_chg_pct']:+.2f}%)")
    elif fut_opposes(ctx.get("fut"), sgn):
        missing.append(f"futures OI opposes direction ({ctx['fut']['class'].replace('_',' ').lower()})")

    entry = inval = rr = None
    targets, assumptions, trigger = [], "", ""
    atr_last = float(a15.iloc[-1])
    if zone:
        entry = zone.top
        base = min(sweep.extreme, zone.bottom) if sweep else zone.bottom
        inval = base - c["sl_buffer_atr"] * atr_last
        if price <= inval:
            return None                                   # already invalidated
        liq = sorted(set(liquidity_above(f15, st15.pivots_high, entry) + liquidity_above(f1h, st1.pivots_high, entry)))
        targets, rr, assumptions = _targets(entry, inval, liq, c["min_rr"], c["fallback_target_r"])
        if rr is not None and rr < c["min_rr"]:
            missing.append(f"reward-to-risk {rr:.2f} below minimum {c['min_rr']}")
        elif rr is not None and rr >= 2:
            sc["reward_risk>=2"] = 1
        if price > zone.top + c["max_extension_atr"] * atr_last:
            missing.append(f"price extended {(price-zone.top)/atr_last:.1f} ATR beyond zone; wait for retest")
        trigger = f"{bull.capitalize()} reaction on retest of the 15m {zone.kind}; entry reference {fm(entry)}"
    if (f5.index[-1] + pd.Timedelta(minutes=5)).time() > dtime.fromisoformat(c["last_entry_time"]):
        missing.append(f"after last-entry time {c['last_entry_time']}")

    mx = 16
    status = "ALERT" if not missing else ("WATCHLIST" if (sweep or disp is not None) else None)
    if status is None:
        return None
    return dict(status=status, price=price, ts=f5.index[-1] + pd.Timedelta(minutes=5), htf=htf, evidence=evidence,
                trigger=trigger, entry=entry, zone=(zone.bottom, zone.top) if zone else None, inval=inval, targets=targets,
                rr=rr, assumptions=assumptions, score=sum(sc.values()), max=mx, breakdown=sc, missing=missing,
                key=f"I|{f15.index[e.idx]:%Y%m%d%H%M}|{e.level:.2f}")


# ───────────────────────────── SWING ─────────────────────────────
def swing_core(fd, f4h, fw, cfg, sgn, ctx):
    c = cfg["swing"]
    if len(fd) < c["min_bars_daily"] or len(f4h) < 30 or len(fw) < 25:
        return None
    bull = "bullish" if sgn > 0 else "bearish"
    fm = lambda v: f"{sgn * v:.2f}"
    stw = analyse_structure(fw, c["weekly_left"], c["weekly_right"])
    ew = ema(fw["close"], c["weekly_ema"]).iloc[-1]
    w = 1 if (stw.trend == 1 and fw.close.iloc[-1] > ew) else -1 if (stw.trend == -1 and fw.close.iloc[-1] < ew) else 0
    if w < 0 and not c["allow_counter_trend"]:
        return None
    std = analyse_structure(fd, c["left"], c["right"])
    ad = atr(fd, c["atr_period"])
    atr_last, n = float(ad.iloc[-1]), len(fd)
    if std.trend != 1 or np.isnan(atr_last):
        return None
    price = float(fd.close.iloc[-1])
    st4 = analyse_structure(f4h, 2, 2)
    rs = ctx.get("rs20")
    liq = sorted(set(liquidity_above(fd, std.pivots_high, price) + liquidity_above(fw, stw.pivots_high, price)))
    base_ev = [f"Weekly structure/trend {_lbl(w)} (close vs {c['weekly_ema']}w EMA)"]
    cands = []

    # A) pullback into a daily demand zone with 4h confirmation
    up_ev = [e for e in std.events if e.dir == 1]
    if up_ev:
        ev = up_ev[-1]
        zs = [z for z in bullish_fvgs(fd, ad, c["fvg_min_atr"]) if z.idx >= n - c["zone_lookback_bars"] and z.idx >= ev.idx - 6 and not z.filled]
        ob = bullish_order_block(fd, ev.idx)
        if ob and not ob.filled: zs.append(ob)
        tw = min(c["zone_touch_bars"], n - 1)
        for z in sorted(zs, key=lambda z: -z.idx):
            win = fd.iloc[-tw:]
            touched = win[win.low <= z.top]
            if touched.empty or price < z.bottom:
                continue
            t_touch = touched.index[0]
            conf = [x for x in st4.events if x.dir == 1 and f4h.index[x.idx] >= t_touch]
            cands.append(dict(type="PULLBACK", level=ev.level, zone=z, ev=ev, conf4=conf[-1] if conf else None, t=t_touch))
            break
    # B) confirmed daily breakout (BOS) that is holding on retest
    brk = [e for e in std.events if e.dir == 1 and e.kind == "BOS" and e.idx >= n - c["breakout_lookback_bars"]]
    if brk:
        ev = brk[-1]
        ad_ev = float(ad.iloc[ev.idx]) if not np.isnan(ad.iloc[ev.idx]) else atr_last
        brk_margin = float(fd.close.iloc[ev.idx]) - ev.level
        brk_body = float(fd.close.iloc[ev.idx] - fd.open.iloc[ev.idx])
        if brk_body > 0 and brk_margin >= c.get("min_break_atr", 0.20) * ad_ev:
            rv = rvol_daily(fd).iloc[ev.idx]
            pos = _bar_close_pos(fd, ev.idx)
            tol4 = c.get("retest_tolerance_atr", 0.25) * atr_last
            brk_date = fd.index[ev.idx].date()
            after = f4h[f4h.index.date > brk_date]
            if after.empty:
                same_day = f4h[f4h.index.date == brk_date]
                held_4h = (not same_day.empty) and float(same_day.close.iloc[-1]) >= ev.level - tol4
            else:
                held_4h = float(after.close.min()) >= ev.level - tol4
            held = held_4h and (price >= ev.level - tol4)
            cands.append(dict(type="BREAKOUT", level=ev.level, ev=ev, rv=float(rv) if np.isfinite(rv) else float("nan"), pos=float(pos), held=bool(held)))
    best = None
    for cd in cands:
        missing, evid, sc = [], list(base_ev), {"weekly_alignment": 2 if w > 0 else 1}
        ev = cd["ev"]
        sc["structure"] = 2 if ev.kind == "CHoCH" else 1
        evid.append(f"Daily {bull} {ev.kind}: close beyond {fm(ev.level)} on {fd.index[ev.idx]:%d-%b}")
        if cd["type"] == "PULLBACK":
            z = cd["zone"]
            sc["zone_pullback"] = 1
            lo_, hi_ = sorted((sgn * z.bottom, sgn * z.top))
            evid.append(f"Pullback into daily {z.kind} {lo_:.2f}-{hi_:.2f}; price holding beyond zone base")
            if cd["conf4"] is not None and (not c.get("require_4h_trend", True) or st4.trend == 1):
                sc["4h_confirmation"] = 2
                evid.append(f"4h {bull} {cd['conf4'].kind} after zone touch (close beyond {fm(cd['conf4'].level)})")
            elif cd["conf4"] is not None:
                missing.append("4h structure turned against pullback after confirmation")
            else:
                missing.append(f"4h {bull} structure confirmation after zone touch not printed")
            entry, zone_t = z.top, (z.bottom, z.top)
            inval = z.bottom - c["sl_buffer_atr"] * atr_last
            trig = f"4h-confirmed {bull} reaction in daily {z.kind}; entry reference {fm(entry)}"
        else:
            sc["breakout"] = 1
            if cd["rv"] >= c["breakout_rvol"]:
                sc["breakout_volume"] = 1; evid.append(f"Breakout-day relative volume {cd['rv']:.1f}x (20d)")
            else:
                missing.append(f"breakout volume {cd['rv']:.1f}x below {c['breakout_rvol']}x" if np.isfinite(cd["rv"]) else "breakout volume unavailable")
            if cd["pos"] >= c["breakout_close_pos"]:
                evid.append(f"Breakout bar closed in {'top' if sgn>0 else 'bottom'} {100*(1-cd['pos']):.0f}% of its range")
            else:
                missing.append("breakout bar closed weakly within its range")
            if cd["held"]:
                sc["4h_confirmation"] = 2; evid.append(f"4h closes since breakout all hold beyond {fm(cd['level'])} (retest held / no failed breakout)")
            else:
                missing.append("4h closes lost the breakout level (failed breakout/retest)")
            entry, zone_t = cd["level"] + 0.5 * atr_last, (cd["level"], cd["level"] + 0.5 * atr_last)
            inval = cd["level"] - c["breakout_sl_atr"] * atr_last
            trig = f"Hold above broken level {fm(cd['level'])} on 4h closes; entry reference {fm(entry)}"
        if price <= inval:
            continue
        if rs is None:
            if c["require_rs"]: missing.append("relative strength vs NIFTY unavailable")
        elif sgn * rs > c["rs_min"]:
            sc["relative_strength"] = 1 if sgn * rs < 0.05 else 2
            evid.append(f"Relative strength vs NIFTY over {c['rs_days']}d: {sgn*rs*100:+.1f}% ({'out' if sgn>0 else 'under'}performing)")
        elif c["require_rs"]:
            missing.append(f"relative {'strength' if sgn>0 else 'weakness'} vs NIFTY not present ({sgn*rs*100:+.1f}%)")
        if _supports(ctx, "sector_trend", sgn): sc["sector_alignment"] = 1
        if fut_supports(ctx.get("fut"), sgn):
            sc["futures_oi"] = 1; evid.append(f"Futures OI {ctx['fut']['class'].replace('_',' ').lower()}")
        elif fut_opposes(ctx.get("fut"), sgn):
            missing.append(f"futures OI opposes direction ({ctx['fut']['class'].replace('_',' ').lower()})")
        lq = sorted(set(liquidity_above(fd, std.pivots_high, entry) + liquidity_above(fw, stw.pivots_high, entry)))
        tg, rr, asm = _targets(entry, inval, lq, c["min_rr"], c["fallback_target_r"])
        if rr is not None and rr < c["min_rr"]:
            missing.append(f"reward-to-risk {rr:.2f} below minimum {c['min_rr']}")
        elif rr is not None and rr >= 3: sc["reward_risk>=3"] = 1
        if price > entry + 1.5 * atr_last:
            missing.append(f"price extended {(price-entry)/atr_last:.1f} ATR above entry reference; wait for retest")
        res = dict(status="ALERT" if not missing else "WATCHLIST", price=price,
                   ts=fd.index[-1].normalize() + pd.Timedelta(hours=15, minutes=30), htf=w, evidence=evid, trigger=trig,
                   entry=entry, zone=zone_t, inval=inval, targets=tg, rr=rr, assumptions=asm, score=sum(sc.values()),
                   max=12, breakdown=sc, missing=missing, key=f"S|{cd['type']}|{fd.index[ev.idx]:%Y%m%d}|{ev.level:.2f}",
                   sub=cd["type"])
        rank = (res["status"] == "ALERT", res["score"])
        if best is None or rank > best[0]:
            best = (rank, res)
    return best[1] if best else None


# ───────────────────────────── wrappers ─────────────────────────────
def _finalize(core, sgn, meta, category, ctx_info) -> Setup:
    f = lambda v: None if v is None else sgn * float(v)
    zone = None if core["zone"] is None else tuple(sorted((sgn * core["zone"][0], sgn * core["zone"][1])))
    direction = ("BULLISH" if sgn > 0 else "BEARISH") if core["status"] == "ALERT" else "WATCHLIST"
    sector = ctx_info.get("sector_trend")
    return Setup(symbol=meta["symbol"], name=meta["name"], category=category, direction=direction,
                 lean=("BULLISH" if sgn > 0 else "BEARISH"), status=core["status"], price=f(core["price"]),
                 data_ts=core["ts"].isoformat(), data_source=meta.get("source", ""), live_status=meta.get("live_status", ""),
                 htf_bias=_lbl(core["htf"] * sgn), sector_bias=_lbl(sector) if sector is not None else "unavailable",
                 evidence=core["evidence"], entry_trigger=core["trigger"], entry_ref=f(core["entry"]), entry_zone=zone,
                 invalidation=f(core["inval"]), targets=[(l, sgn * v) for l, v in core["targets"]],
                 rr=core["rr"], rr_assumptions=core["assumptions"], score=core["score"], max_score=core["max"],
                 grade=grade(core["score"], core["max"]), score_breakdown=core["breakdown"], missing=core["missing"],
                 risks=meta.get("risks", []), setup_key=f"{meta['symbol']}|{category}|{'L' if sgn>0 else 'S'}|{core['key']}",
                 extra={"sub": core.get("sub")})


def scan_intraday(sgn: int, f1h, f15, f5, cfg, ctx, meta) -> Setup | None:
    if sgn < 0:
        f1h, f15, f5 = invert(f1h), invert(f15), invert(f5)
    core = intraday_core(f1h, f15, f5, cfg, sgn, ctx)
    return _finalize(core, sgn, meta, "INTRADAY", ctx) if core else None


def scan_swing(sgn: int, fd, f4h, fw, cfg, ctx, meta) -> Setup | None:
    if sgn < 0:
        fd, f4h, fw = invert(fd), invert(f4h), invert(fw)
    core = swing_core(fd, f4h, fw, cfg, sgn, ctx)
    return _finalize(core, sgn, meta, "SWING", ctx) if core else None
