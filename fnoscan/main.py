"""CLI: preflight | universe | scan | run | fetch-history | backtest | journal"""
from __future__ import annotations
import argparse, logging, sys, time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import pandas as pd

from .config import load_config, Secrets, setup_logging, ConfigError
from .calendar import MarketCalendar
from .universe import load_scrip_master, build_universe, read_nse_reference
from .data import AngelProvider, CandleStore
from .engine import Engine
from .store import AlertStore
from .notify import Notifier
from . import report, backtest as bt

log = logging.getLogger("fnoscan")


@dataclass
class App:
    cfg: dict; cal: MarketCalendar; universe: object; engine: Engine; alerts: AlertStore; notifier: Notifier
    provider: object = None; session: object = None; secrets: object = None; master: list = None; stream: object = None


def build_app(cfg, live=True) -> App:
    cal = MarketCalendar(cfg)
    secrets = session = provider = None
    if live:
        from .auth import login
        secrets = Secrets.from_env()
        setup_logging(secrets)
        session = login(secrets)
        provider = AngelProvider(session.smart, cfg)
    else:
        setup_logging()
    master = load_scrip_master(cfg["angel"]["scrip_master_url"])
    uni = build_universe(master, cal.now().date(), read_nse_reference(cfg["universe"]["nse_reference_csv"]),
                         set(cfg["universe"]["exclude"]), cfg["universe"]["rollover_days"])
    ban = set()
    if cfg["universe"]["fo_ban_file"] and Path(cfg["universe"]["fo_ban_file"]).exists():
        ban = {l.strip().upper() for l in Path(cfg["universe"]["fo_ban_file"]).read_text().splitlines() if l.strip()}
    store = CandleStore(provider, cfg, cal)
    alerts = AlertStore()
    stream = None
    if live and cfg.get("angel", {}).get("use_websocket", True):
        try:
            from .stream import QuoteStream
            eq_tokens = [s.eq_token for s in uni.stocks]
            ws_mode = cfg.get("angel", {}).get("ws_mode", 2)
            ws_stale = cfg.get("angel", {}).get("ws_stale_seconds", 30)
            stream = QuoteStream(session, secrets, eq_tokens, exch_type=1, mode=ws_mode, stale_s=ws_stale)
            stream.start()
            log.info("QuoteStream started for %d tokens", len(eq_tokens))
        except Exception as e:
            log.warning("Could not start QuoteStream: %s", e)
            stream = None
    eng = Engine(cfg, cal, store, provider, uni, master, ban, stream=stream, alerts=alerts)
    return App(cfg, cal, uni, eng, alerts, Notifier(cfg), provider, session, secrets, master, stream)


def cmd_preflight(app: App):
    ok = lambda b: "OK  " if b else "FAIL"
    print(f"{ok(True)} login (credentials from env; never printed)")
    print(f"{ok(len(app.universe.stocks) > 100)} universe: {app.universe.summary()}")
    if app.universe.discrepancies.get("in_nse_not_angel"): print("WARN missing vs NSE:", app.universe.discrepancies["in_nse_not_angel"])
    st = next((s for s in app.universe.stocks if s.name in ("RELIANCE", "INFY", "TCS", "HDFCBANK")), app.universe.stocks[0])
    now = app.cal.now()
    for name, fn in [("candles 5m", lambda: app.provider.candles("NSE", st.eq_token, "FIVE_MINUTE", now - pd.Timedelta(days=5), now)),
                     ("open interest", lambda: app.provider.open_interest("NFO", st.fut_token, "FIFTEEN_MINUTE", now - pd.Timedelta(days=3), now)),
                     ("quotes", lambda: app.provider.quotes("NSE", [st.eq_token]))]:
        try:
            r = fn(); print(f"{ok(r is not None and len(r) > 0)} {name} ({st.name}): {'rows=' + str(len(r)) if r is not None else 'unavailable'}")
        except Exception as e:
            print(f"FAIL {name}: {e}")
    if app.stream:
        time.sleep(2)
        print(f"{ok(app.stream.is_alive())} websocket stream alive (ticks received: {len(app.stream.ticks)})")
    print(f"{ok(app.engine.bench is not None)} benchmark index token resolved: {app.engine.bench}")


def cmd_universe(app: App):
    df = pd.DataFrame([vars(s) for s in app.universe.stocks])
    Path("out").mkdir(exist_ok=True); df.to_csv("out/universe.csv", index=False)
    pd.DataFrame(app.universe.skipped.items(), columns=["underlying", "reason"]).to_csv("out/universe_skipped.csv", index=False)
    print(app.universe.summary()); print("written: out/universe.csv, out/universe_skipped.csv")


def cmd_scan(app: App, mode: str, force: bool):
    now = app.cal.now()
    runs = {"intraday": lambda: app.engine.run_intraday(now, force), "swing": lambda: app.engine.run_swing(now, force),
            "premarket": lambda: app.engine.run_premarket(now), "all": None}
    res = [runs[mode]()] if mode != "all" else [app.engine.run_intraday(now, force), app.engine.run_swing(now, force)]
    print(report.save(res, app.universe.summary(), stem="latest_manual"))


def cmd_fetch_history(app: App, days: int):
    now = app.cal.now(); store = app.engine.store
    store.cfg["data"]["lookback_days"] = {k: max(v, days) if k != "FIVE_MINUTE" else min(days, 90) for k, v in store.cfg["data"]["lookback_days"].items()}
    jobs = [(("NSE", s.eq_token), iv) for s in app.universe.stocks for iv in ("ONE_DAY", "ONE_HOUR", "FIFTEEN_MINUTE", "FIVE_MINUTE")]
    if app.engine.bench: jobs.append((app.engine.bench, "ONE_DAY"))
    for i, ((ex, tk), iv) in enumerate(jobs):
        try: store.get(ex, tk, iv, now)
        except Exception as e: log.warning("fetch %s %s %s failed: %s", ex, tk, iv, e)
        if i % 50 == 0: print(f"{i}/{len(jobs)}")


def cmd_backtest(app: App, mode: str, start: str, end: str, symbols):
    cfg, cal = app.cfg, app.cal
    st = CandleStore(None, cfg, cal)
    now = cal.now()
    frames = {}
    for s in app.universe.stocks:
        if symbols and s.name not in symbols: continue
        fr = {k: st.get("NSE", s.eq_token, iv, now, refresh=False) for k, iv in
              (("1d", "ONE_DAY"), ("1h", "ONE_HOUR"), ("15m", "FIFTEEN_MINUTE"), ("5m", "FIVE_MINUTE"))}
        if all(len(v) for v in fr.values()) or (mode == "swing" and len(fr["1d"]) and len(fr["1h"])): frames[s.nse_symbol] = fr
    bench = st.get(*app.engine.bench, "ONE_DAY", now, refresh=False) if app.engine.bench else None
    s0, e0 = date.fromisoformat(start), date.fromisoformat(end)
    trades = (bt.backtest_swing if mode == "swing" else bt.backtest_intraday)(frames, bench, cfg, s0, e0)
    Path("out").mkdir(exist_ok=True); trades.to_csv(f"out/backtest_{mode}_trades.csv", index=False)
    text = bt.render(bt.evaluate(trades, cfg), f"{mode} {start}..{end} ({len(frames)} symbols with cached data)")
    Path(f"out/backtest_{mode}.md").write_text(text); print(text)


def cmd_journal(app: App):
    h = app.alerts.history()
    if h.empty: print("No alerts recorded yet."); return
    print(h.groupby(["category", "direction", "outcome"]).size().unstack(fill_value=0)); h.to_csv("out/alert_journal.csv", index=False)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fnoscan", description="NSE F&O Smart Money alert agent (read-only)")
    ap.add_argument("--config"); ap.add_argument("--set", action="append", default=[], help="section.key=value override")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("preflight", "universe", "run", "journal"): sub.add_parser(n)
    s = sub.add_parser("scan"); s.add_argument("--mode", choices=["intraday", "swing", "premarket", "all"], default="all"); s.add_argument("--force", action="store_true")
    f = sub.add_parser("fetch-history"); f.add_argument("--days", type=int, default=400)
    b = sub.add_parser("backtest"); b.add_argument("--mode", choices=["intraday", "swing"], required=True)
    b.add_argument("--start", required=True); b.add_argument("--end", required=True); b.add_argument("--symbols", nargs="*")
    d = sub.add_parser("dashboard"); d.add_argument("--port", type=int, default=8080)
    a = ap.parse_args(argv)
    cfg = load_config(a.config, a.set)
    try:
        live = a.cmd in ("preflight", "scan", "run", "fetch-history")
        app = build_app(cfg, live=live)
    except ConfigError as e:
        sys.exit(f"Configuration error: {e}")
    if a.cmd == "preflight": cmd_preflight(app)
    elif a.cmd == "universe": cmd_universe(app)
    elif a.cmd == "scan": cmd_scan(app, a.mode, a.force)
    elif a.cmd == "fetch-history": cmd_fetch_history(app, a.days)
    elif a.cmd == "backtest": cmd_backtest(app, a.mode, a.start, a.end, set(a.symbols or []))
    elif a.cmd == "journal": cmd_journal(app)
    elif a.cmd == "dashboard":
        from .dashboard import start_dashboard
        start_dashboard(app, port=a.port)
    elif a.cmd == "run":
        from .scheduler import run_forever
        run_forever(app)


if __name__ == "__main__":
    main()
