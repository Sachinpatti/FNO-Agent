"""Orchestration: universe -> validated frames -> context -> four scanners -> alerts. Read-only; never places orders."""
from __future__ import annotations
import logging, time
from dataclasses import dataclass, field
from pathlib import Path
import pandas as pd

from .data import DataError, validate_candles, completed_only, h4_from_h1, weekly_from_daily, resample_ohlcv
from .context import relative_strength, trend_sign, futures_context, fut_supports, fut_opposes, risk_flags
from .scanners import scan_intraday, scan_swing, grade
from .universe import find_index_token
from .outcomes import simulate_trade

log = logging.getLogger(__name__)
SOURCE = "Angel One SmartAPI (completed candles; quotes via getMarketData)"


@dataclass
class CycleResult:
    kind: str
    ts: pd.Timestamp
    total: int = 0
    analysed: int = 0
    no_trade: int = 0
    setups: list = field(default_factory=list)
    skipped: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)


class Engine:
    def __init__(self, cfg, cal, store, provider, universe, master=None, ban: set[str] | None = None, stream=None, alerts=None):
        self.cfg, self.cal, self.store, self.p, self.uni = cfg, cal, store, provider, universe
        self.ban = {b.upper() for b in (ban or set())}
        self.stream = stream
        self.alerts = alerts
        self.bench = find_index_token(master, cfg["benchmark"]["nifty_name"]) if master else None
        self.sector_of: dict[str, str] = {}
        mp = Path(cfg["sectors"]["map_csv"])
        if mp.exists():
            df = pd.read_csv(mp)
            self.sector_of = {str(r.symbol).upper(): str(r.sector) for r in df.itertuples()} if len(df) else {}
        self.sector_idx = {}
        for sec, nm in (cfg["sectors"]["index_names"] or {}).items():
            tk = find_index_token(master, nm) if master else None
            if tk: self.sector_idx[sec] = tk
        self._oi_cache: dict[str, tuple] = {}
        self._bench_d = None; self._sector_d: dict = {}; self._ctx_day = None

    # ── frames ──
    def _get(self, exch, token, interval, now, check_stale=True):
        raw = self.store.get(exch, token, interval, now)
        df, rep = validate_candles(raw, interval, now, self.cfg, self.cal, check_stale=check_stale)
        if not rep.ok:
            raise DataError(f"{interval}: {'; '.join(rep.reasons)}")
        return completed_only(df, interval, now, self.cal)

    def _refresh_market_ctx(self, now):
        day = now.date()
        if self._ctx_day == day:
            return
        self._bench_d = self._sector_d = None
        try:
            if self.bench:
                self._bench_d = self._get(*self.bench, "ONE_DAY", now, check_stale=False)
            self._sector_d = {s: self._get(*tk, "ONE_DAY", now, check_stale=False) for s, tk in self.sector_idx.items()}
        except Exception as e:
            log.warning("benchmark/sector context unavailable: %s", e)
        self._ctx_day = day

    def _ctx(self, st, daily, spot, now, intraday: bool, fetch_fut: bool = True):
        c = {"rs20": relative_strength(daily, self._bench_d, self.cfg["swing"]["rs_days"]), "sector_trend": None, "fut": None}
        sec = self.sector_of.get(st.name)
        if sec and self._sector_d and sec in self._sector_d:
            c["sector_trend"] = trend_sign(self._sector_d[sec])
        if fetch_fut:
            try:
                fut = self._get("NFO", st.fut_token, "FIFTEEN_MINUTE" if intraday else "ONE_HOUR", now, check_stale=intraday)
                oi = self._oi(st, now)
                lb = self.cfg["intraday"]["oi_lookback_bars"] if intraday else 14
                c["fut"] = futures_context(fut, oi, spot, lb)
            except Exception as e:
                log.debug("futures context unavailable for %s: %s", st.name, e)
        return c

    def _enrich_futures_ctx(self, setup, st, spot: float, sgn: int, now, intraday: bool):
        """Fetch futures candles + OI only for stocks that produced a setup (avoids hundreds of wasted API calls)."""
        if self.p is None or setup is None or "futures_oi" in setup.score_breakdown:
            return
        try:
            fut = self._get("NFO", st.fut_token, "FIFTEEN_MINUTE" if intraday else "ONE_HOUR", now, check_stale=intraday)
            oi = self._oi(st, now)
            lb = self.cfg["intraday"]["oi_lookback_bars"] if intraday else 14
            fc = futures_context(fut, oi, spot, lb)
            if fut_supports(fc, sgn):
                setup.score_breakdown["futures_oi"] = 1
                setup.score = sum(setup.score_breakdown.values())
                setup.grade = grade(setup.score, setup.max_score)
                if intraday:
                    setup.evidence.append(
                        f"Futures OI {fc['class'].replace('_', ' ').lower()} "
                        f"(OI {fc['oi_chg_pct']:+.1f}%, price {fc['px_chg_pct']:+.2f}%)"
                    )
                else:
                    setup.evidence.append(f"Futures OI {fc['class'].replace('_', ' ').lower()}")
            elif fut_opposes(fc, sgn):
                setup.missing.append(f"futures OI opposes direction ({fc['class'].replace('_', ' ').lower()})")
                if setup.status == "ALERT":
                    setup.status = "WATCHLIST"
                    setup.direction = "WATCHLIST"
        except Exception as e:
            log.debug("futures context enrichment skipped for %s: %s", st.name, e)

    def _intraday_higher_frames(self, st, f5: pd.DataFrame, now):
        """Build 15m and 1h frames from validated 5m candles + cached history to avoid redundant API calls."""
        if self.p is None or not hasattr(self.store, "peek"):
            return self._get("NSE", st.eq_token, "FIFTEEN_MINUTE", now), self._get("NSE", st.eq_token, "ONE_HOUR", now)

        def _merge(cached: pd.DataFrame, resampled: pd.DataFrame) -> pd.DataFrame:
            if cached is None or cached.empty:
                return resampled
            if resampled.empty:
                return cached
            older = cached[cached.index < resampled.index[0]]
            out = pd.concat([older, resampled])
            return out[~out.index.duplicated(keep="last")].sort_index()

        f15_new = completed_only(resample_ohlcv(f5, "15min", "9h15min"), "FIFTEEN_MINUTE", now, self.cal)
        f15 = _merge(self.store.peek("NSE", st.eq_token, "FIFTEEN_MINUTE"), f15_new)
        if len(f15) < self.cfg["intraday"]["min_bars"]:
            f15 = self._get("NSE", st.eq_token, "FIFTEEN_MINUTE", now)

        f1h_new = completed_only(resample_ohlcv(f5, "60min", "9h15min"), "ONE_HOUR", now, self.cal)
        cached_1h = self.store.peek("NSE", st.eq_token, "ONE_HOUR")
        if cached_1h is None or cached_1h.empty:
            f1h = self._get("NSE", st.eq_token, "ONE_HOUR", now)
        else:
            f1h = _merge(cached_1h, f1h_new)
            if len(f1h) < self.cfg["intraday"]["min_bars"]:
                f1h = self._get("NSE", st.eq_token, "ONE_HOUR", now)
        return f15, f1h

    def _oi(self, st, now):
        hit = self._oi_cache.get(st.name)
        if hit and (now - hit[0]).total_seconds() < 900:
            return hit[1]
        oi = None
        if self.p is not None:
            try:
                oi = self.p.open_interest("NFO", st.fut_token, "FIFTEEN_MINUTE", now - pd.Timedelta(days=5), now)
            except Exception as e:
                log.debug("OI fetch failed for %s: %s", st.name, e)
        self._oi_cache[st.name] = (now, oi)
        return oi

    def _meta(self, st, daily, now, live):
        dte = (st.fut_expiry - now.date()).days
        return {"symbol": st.nse_symbol, "name": st.name, "source": SOURCE, "live_status": live,
                "risks": risk_flags(daily, self.cfg, expiry_today=self.cal.is_expiry_day(now.date(), st.all_expiries),
                                    days_to_expiry=dte, in_ban=st.name in self.ban)}

    # ── quotes ──
    def _quotes(self, now, res):
        all_tokens = [s.eq_token for s in self.uni.stocks]
        q_ws = {}
        # 1. Use WebSocket stream if running; briefly wait on fresh connect for initial tick burst
        if self.stream is not None:
            for _ in range(10):
                if getattr(self.stream, "is_alive", lambda: False)():
                    q_ws = self.stream.get_quotes() or {}
                    if len(q_ws) >= len(all_tokens) * 0.8:
                        return q_ws
                if self.p is None:
                    break
                time.sleep(0.25)
            if getattr(self.stream, "is_alive", lambda: False)():
                q_ws = self.stream.get_quotes() or {}
        if self.p is None:
            return q_ws
        missing = [t for t in all_tokens if t not in q_ws] if q_ws else all_tokens
        try:
            q_rest = self.p.quotes("NSE", missing) if missing else {}
            return {**q_rest, **q_ws}
        except Exception as e:
            if q_ws:
                return q_ws
            res.notes.append(f"Live quotes unavailable ({type(e).__name__}); using last completed 5m candle for price")
            return None

    def _check_quote(self, q, now):
        """Returns (ltp, feed_ts, age_s) or raises DataError if stale."""
        ltp = float(q.get("ltp"))
        raw_ts = q.get("exchFeedTime")
        if not raw_ts:
            return ltp, None, None
        ts = pd.to_datetime(raw_ts, errors="coerce")
        if pd.isna(ts):
            return ltp, None, None
        ts = ts.tz_localize(self.cal.tz) if ts.tzinfo is None else ts.tz_convert(self.cal.tz)
        age = (now - ts).total_seconds()
        if age > self.cfg["data"]["stale_quote_seconds"]:
            raise DataError(f"stale quote ({age:.0f}s old)")
        return ltp, ts, age

    def _filter_candidates(self, quotes: dict | None, res: CycleResult) -> list:
        all_stocks = self.uni.stocks
        c_cfg = self.cfg.get("intraday", {}).get("candidate_filter", {})
        if not c_cfg.get("enabled", False) or not quotes:
            return all_stocks
        max_c = c_cfg.get("max_candidates", 35)
        if len(all_stocks) <= max_c:
            return all_stocks

        # Keep stocks with open alerts so tracked positions are never dropped
        open_symbols = set()
        if self.alerts is not None and hasattr(self.alerts, "open_alerts"):
            try:
                for a in self.alerts.open_alerts():
                    sym = a.get("symbol", "")
                    if sym.endswith("-EQ"): sym = sym[:-3]
                    open_symbols.add(sym.upper())
            except Exception as e:
                log.debug("could not read open alerts for filter: %s", e)

        scored = []
        for st in all_stocks:
            q = quotes.get(st.eq_token, {})
            if st.name.upper() in open_symbols:
                scored.append((float("inf"), st))
                continue
            p_chg = abs(float(q.get("pChange") or 0.0))
            if p_chg == 0.0:
                ltp = float(q.get("ltp") or 0.0)
                cl = float(q.get("close") or 0.0)
                if cl > 0 and ltp > 0:
                    p_chg = abs(ltp - cl) / cl * 100.0
            vol = float(q.get("tradeVolume") or 0.0)
            score = p_chg * (1.2 if vol >= c_cfg.get("min_volume", 50000) else 0.8)
            scored.append((score, st))

        scored.sort(key=lambda x: x[0], reverse=True)
        chosen = [st for _, st in scored[:max_c]]
        chosen_tokens = {st.eq_token for st in chosen}
        for st in all_stocks:
            if st.eq_token not in chosen_tokens:
                res.skipped[st.name] = "pre-filtered: not in top active candidates"
        res.notes.append(f"Candidate pre-filter active: scanning top {len(chosen)}/{len(all_stocks)} movers")
        return chosen

    # ── intraday ──
    def run_intraday(self, now, force=False) -> CycleResult:
        res = CycleResult("INTRADAY", now, total=len(self.uni.stocks))
        if not (force or self.cal.is_open(now)):
            res.notes.append("Market closed: intraday scan not run (no price-based alerts outside trading hours)")
            return res
        self._refresh_market_ctx(now)
        quotes = self._quotes(now, res)
        candidates = self._filter_candidates(quotes, res)
        t_start = time.monotonic()
        budget = float(self.cfg.get("data", {}).get("max_intraday_scan_seconds", 240))
        for idx, st in enumerate(candidates):
            if budget > 0 and (time.monotonic() - t_start) > budget:
                for rem in candidates[idx:]:
                    res.skipped[rem.name] = "scan time budget exceeded"
                res.notes.append(f"Intraday scan stopped early at {budget:.0f}s budget ({idx}/{len(candidates)} candidates processed)")
                log.warning("Intraday scan reached %.0fs time budget after %d/%d candidates", budget, idx, len(candidates))
                break
            try:
                q = None
                if quotes is not None and self.p is not None:
                    if st.eq_token not in quotes:
                        raise DataError("no quote returned")
                    q = self._check_quote(quotes[st.eq_token], now)
                f5 = self._get("NSE", st.eq_token, "FIVE_MINUTE", now)
                # only today's session participates in VWAP; frames must contain today's bars
                if f5.empty or f5.index[-1].date() != now.date():
                    raise DataError("no completed 5m candles for today yet")
                f15, f1h = self._intraday_higher_frames(st, f5, now)
                daily = self._get("NSE", st.eq_token, "ONE_DAY", now, check_stale=False)
                live = "LIVE" if q and q[2] is not None else "CANDLE-ONLY (quote age unknown)" if q else "CANDLE-ONLY (no quote)"
                spot = float(f5.close.iloc[-1])
                ctx = self._ctx(st, daily, spot, now, True, fetch_fut=self.p is None)
                meta = self._meta(st, daily, now, live)
                res.analysed += 1
                found = False
                for sgn in (1, -1):
                    s = scan_intraday(sgn, f1h.tail(500), f15.tail(400), f5.tail(900), self.cfg, ctx, meta)
                    if s is None:
                        continue
                    if q:
                        ltp, qts, age = q
                        if s.invalidation is not None and ((sgn > 0 and ltp <= s.invalidation) or (sgn < 0 and ltp >= s.invalidation)):
                            continue                                        # live price already invalidated it
                        s.price = ltp
                        s.data_ts = qts.isoformat() if qts is not None else s.data_ts
                    self._enrich_futures_ctx(s, st, spot, sgn, now, True)
                    res.setups.append(s); found = True
                if not found:
                    res.no_trade += 1
            except Exception as e:
                res.skipped[st.name] = str(e)[:160]
        return res

    # ── swing ──
    def run_swing(self, now, force=False) -> CycleResult:
        res = CycleResult("SWING", now, total=len(self.uni.stocks))
        t = now.date()
        done = self.cal.is_trading_day(t) and now >= self.cal.session(t)[1] + pd.Timedelta(minutes=self.cfg["scheduler"]["swing_after_close_min"])
        if self.cal.is_trading_day(t) and not done and not force:
            res.notes.append("Daily candle not yet closed: swing scan uses data through the previous completed session")
        self._refresh_market_ctx(now)
        t_start = time.monotonic()
        budget = float(self.cfg.get("data", {}).get("max_swing_scan_seconds", 600))
        for idx, st in enumerate(self.uni.stocks):
            if budget > 0 and (time.monotonic() - t_start) > budget:
                for rem in self.uni.stocks[idx:]:
                    res.skipped[rem.name] = "scan time budget exceeded"
                res.notes.append(f"Swing scan stopped early at {budget:.0f}s budget ({idx}/{len(self.uni.stocks)} stocks processed)")
                log.warning("Swing scan reached %.0fs time budget after %d/%d stocks", budget, idx, len(self.uni.stocks))
                break
            try:
                daily = self._get("NSE", st.eq_token, "ONE_DAY", now, check_stale=True)
                h1 = self._get("NSE", st.eq_token, "ONE_HOUR", now, check_stale=False)
                last_d = daily.index[-1].date()
                h1 = h1[h1.index.date <= last_d]                              # align 4h with the last completed daily bar
                f4h = h4_from_h1(h1)
                fw = weekly_from_daily(daily)
                if len(fw) and fw.index[-1].date() > last_d:
                    fw = fw.iloc[:-1]                                        # drop the incomplete week
                spot = float(daily.close.iloc[-1])
                ctx = self._ctx(st, daily, spot, now, False, fetch_fut=self.p is None)
                meta = self._meta(st, daily, now, f"END-OF-DAY data through {last_d}")
                res.analysed += 1
                found = False
                for sgn in (1, -1):
                    s = scan_swing(sgn, daily.tail(500), f4h.tail(400), fw.tail(200), self.cfg, ctx, meta)
                    if s:
                        self._enrich_futures_ctx(s, st, spot, sgn, now, False)
                        res.setups.append(s); found = True
                if not found: res.no_trade += 1
            except Exception as e:
                res.skipped[st.name] = str(e)[:160]
        return res

    def run_premarket(self, now) -> CycleResult:
        r = self.run_swing(now, force=True)
        r.kind = "PREMARKET"
        r.notes.append("Pre-market watchlist built from the previous completed session only; intraday confirmations cannot exist before the open")
        r.setups = [s for s in r.setups]
        if self.ban:
            r.notes.append(f"F&O ban list loaded: {', '.join(sorted(self.ban))}")
        return r

    # ── outcome tracking / invalidation events ──
    def track_outcomes(self, alerts, now, notifier=None):
        for a in alerts.open_alerts():
            try:
                intr = a["category"] == "INTRADAY"
                st = next(s for s in self.uni.stocks if s.nse_symbol == a["symbol"])
                iv = "FIVE_MINUTE" if intr else "ONE_HOUR"
                bars = self._get("NSE", st.eq_token, iv, now, check_stale=False)
                t0 = pd.Timestamp(a["created_ts"])
                bars = bars[bars.index >= t0]
                if bars.empty or a["target1"] is None:
                    continue
                sgn = 1 if a["direction"] == "BULLISH" else -1
                ex = self.cfg["scheduler"]["outcome_expiry_bars"]
                r = simulate_trade(sgn, a["entry"], a["stop"], a["target1"], bars, entry_valid=60 if intr else 35,
                                   max_hold=ex["INTRADAY"] if intr else ex["SWING"] * 7, bar_minutes=5 if intr else 60,
                                   force_exit_time=pd.Timestamp("15:15").time() if intr else None)
                if r["state"] != "OPEN" and r["state"] != "NOT_FILLED":
                    alerts.set_outcome(a["id"], r["state"], r["exit_ts"] or now, r["exit_px"])
                    if notifier and r["state"] in ("STOP", "INVALIDATED_BEFORE_ENTRY", "TARGET"):
                        notifier.send(f"{a['symbol']} {a['category']} {a['direction']}: {r['state']}",
                                      f"Alert {a['setup_key']} resolved: {r['state']} (invalidation {a['stop']}, target {a['target1']}).")
            except Exception as e:
                log.warning("outcome tracking failed for %s: %s", a.get("symbol"), e)
