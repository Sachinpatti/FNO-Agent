"""Session-aware loop. Respects holidays/special sessions; intraday every N minutes; swing after daily close."""
from __future__ import annotations
import logging, time
import pandas as pd
from . import report

log = logging.getLogger(__name__)


def _hm(s):
    h, m = s.split(":"); return int(h), int(m)


def _emit(app, res, header):
    new = []
    for s in res.setups:
        kind = app.alerts.upsert(s, res.ts)
        if kind != "UNCHANGED":
            new.append(s)                                  # only NEW / UPGRADED setups notify (no repeats)
    app.notifier.send_setups([s for s in new if s.status == "ALERT"], header)
    md = report.save([res], app.universe.summary(), stem=f"{res.kind.lower()}_{res.ts:%Y%m%d_%H%M}")
    report.save([res], app.universe.summary(), stem=f"latest_{res.kind.lower()}")
    return new


def run_forever(app, once_check=False):
    cfg, cal = app.cfg, app.cal
    sc = cfg["scheduler"]
    done = {"pre": None, "swing": None}
    next_due = None
    try:
        while True:
            now = cal.now()
            d = now.date()
            if not cal.is_trading_day(d):
                log.info("Non-trading day; sleeping"); time.sleep(1800); continue
            o, c = cal.session(d)
            pre = pd.Timestamp.combine(d, pd.Timestamp(sc["premarket_time"]).time()).tz_localize(cal.tz)
            if now >= pre and now < o and done["pre"] != d:
                try:
                    _emit(app, app.engine.run_premarket(now), "Pre-market watchlist")
                finally:
                    done["pre"] = d
            first = o + pd.Timedelta(minutes=sc["first_scan_offset_min"])
            last = c - pd.Timedelta(minutes=sc["last_scan_before_close_min"])
            if first <= now <= last and (next_due is None or now >= next_due):
                t0 = time.monotonic()
                log.info("Starting intraday scan...")
                try:
                    res = app.engine.run_intraday(now)
                    _emit(app, res, "Intraday reassessment")
                    app.engine.track_outcomes(app.alerts, now, app.notifier)
                    log.info(
                        "Intraday scan completed in %.1fs: analysed=%d alerts=%d watchlist=%d skipped=%d",
                        time.monotonic() - t0, res.analysed,
                        sum(s.status == "ALERT" for s in res.setups),
                        sum(s.status == "WATCHLIST" for s in res.setups),
                        len(res.skipped),
                    )
                except Exception:
                    log.exception("intraday cycle failed")
                step = pd.Timedelta(minutes=sc["intraday_interval_minutes"])
                done_at = cal.now()
                next_due = (done_at + step).floor(f"{sc['intraday_interval_minutes']}min") + pd.Timedelta(seconds=15)
            if now >= c + pd.Timedelta(minutes=sc["swing_after_close_min"]) and done["swing"] != d:
                t0 = time.monotonic()
                log.info("Starting post-market swing scan...")
                try:
                    res = app.engine.run_swing(now)
                    _emit(app, res, "Swing scan (after daily close)")
                    app.engine.track_outcomes(app.alerts, now, app.notifier)
                    log.info(
                        "Swing scan completed in %.1fs: analysed=%d alerts=%d watchlist=%d skipped=%d",
                        time.monotonic() - t0, res.analysed,
                        sum(s.status == "ALERT" for s in res.setups),
                        sum(s.status == "WATCHLIST" for s in res.setups),
                        len(res.skipped),
                    )
                finally:
                    done["swing"] = d
            if once_check:
                return
            time.sleep(5)
    finally:
        if getattr(app, "stream", None):
            log.info("Stopping WebSocket QuoteStream...")
            app.stream.stop()
