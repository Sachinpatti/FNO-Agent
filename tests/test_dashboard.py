import json, urllib.request, time
import pytest
from fnoscan.config import load_config
from fnoscan.calendar import MarketCalendar
from fnoscan.store import AlertStore
from fnoscan.dashboard import start_dashboard, _load_alerts_from_store
from tests.synth import TZ

CFG = load_config()
CAL = MarketCalendar(CFG)


def test_load_alerts_from_store(tmp_path):
    store = AlertStore(str(tmp_path / "dash_test.db"))
    from fnoscan.scanners import Setup
    mk = lambda cat, sym: Setup(f"{sym}-EQ", sym, cat, "BULLISH", "BULLISH", "ALERT", 1000.0, "11:00", "Angel", "LIVE",
                                "BULLISH", "BULLISH", ["15m BOS"], "Limit", 995.0, (990.0, 998.0), 980.0, [("T1", 1040.0)],
                                2.5, "R:R", 9, 10, "A", {}, [], [], f"{sym}|k")
    now = CAL.now()
    store.upsert(mk("INTRADAY", "STOCK1"), now)
    store.upsert(mk("SWING", "STOCK2"), now)

    intra, swing = _load_alerts_from_store(store)
    assert len(intra) == 1
    assert intra[0]["name"] == "STOCK1"
    assert len(swing) == 1
    assert swing[0]["name"] == "STOCK2"


def test_dashboard_server_endpoints(tmp_path, monkeypatch):
    from fnoscan.scanners import Setup
    store = AlertStore(str(tmp_path / "server_test.db"))
    mk = lambda cat, sym, status="ALERT", rr=2.5: Setup(
        f"{sym}-EQ", sym, cat, "BULLISH" if status == "ALERT" else "WATCHLIST", "BULLISH", status,
        1000.0, "11:00", "Angel", "LIVE", "BULLISH", "BULLISH", ["15m BOS"], "Limit", 995.0,
        (990.0, 998.0), 980.0, [("T1", 1040.0)], rr, "R:R", 9, 10, "A", {}, [] if status == "ALERT" else ["5m conf"], [], f"{sym}|k"
    )
    now = CAL.now()
    store.upsert(mk("INTRADAY", "RELIANCE", "ALERT", 2.5), now)
    store.upsert(mk("SWING", "TCS", "WATCHLIST", float("nan")), now)

    class MockApp:
        cfg = CFG
        cal = CAL
        alerts = store

    port = 8899
    server = start_dashboard(MockApp(), port=port, blocking=False)
    time.sleep(0.3)

    try:
        # Test GET /
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
            assert r.status == 200
            html = r.read().decode("utf-8")
            assert "NSE F&O Smart Money" in html

        # Test GET /api/alerts across worker thread (catches SQLite thread error & NaN JSON)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/alerts", timeout=3) as r:
            assert r.status == 200
            raw = r.read().decode("utf-8")
            assert "NaN" not in raw
            data = json.loads(raw)
            assert "market" in data
            assert data["counts"]["intraday"] == 1
            assert data["counts"]["swing"] == 1
            assert data["alerts"]["intraday"][0]["name"] == "RELIANCE"
            assert data["alerts"]["swing"][0]["rr"] is None
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_priority_sorting_and_direction_separation(tmp_path):
    from fnoscan.scanners import Setup
    store = AlertStore(str(tmp_path / "prio_test.db"))
    mk = lambda sym, lean, status, grade, score, rr: Setup(
        f"{sym}-EQ", sym, "SWING", lean if status == "ALERT" else "WATCHLIST", lean, status,
        100.0, "15:30", "Angel", "EOD", lean, "n/a", ["Daily BOS"], "Limit", 99.0,
        (98.0, 99.0), 95.0, [("T1", 110.0)], rr, "R:R", score, 12, grade, {},
        [] if status == "ALERT" else ["4h conf"], [], f"{sym}|{lean}|k"
    )
    now = CAL.now()
    # Insert in scrambled order: Grade C watch, Grade B alert, Grade A low score, Grade A high score, Grade A watch
    store.upsert(mk("SYMC", "BULLISH", "WATCHLIST", "C", 5, 2.0), now)
    store.upsert(mk("SYMB", "BEARISH", "ALERT", "B", 8, 2.5), now)
    store.upsert(mk("SYMA_LOW", "BULLISH", "ALERT", "A", 9, 2.0), now)
    store.upsert(mk("SYMA_HIGH", "BEARISH", "ALERT", "A", 11, 4.0), now)
    store.upsert(mk("SYMA_WATCH", "BULLISH", "WATCHLIST", "A", 10, 3.0), now)

    _, swing = _load_alerts_from_store(store)
    names = [s["name"] for s in swing]
    # Priority order: Confirmed A (11) -> Confirmed A (9) -> Confirmed B (8) -> Watchlist A (10) -> Watchlist C (5)
    assert names == ["SYMA_HIGH", "SYMA_LOW", "SYMB", "SYMA_WATCH", "SYMC"]

    from fnoscan.dashboard import DASHBOARD_HTML
    assert "BULLISH" in DASHBOARD_HTML and "BEARISH" in DASHBOARD_HTML
    assert "Priority 1" in DASHBOARD_HTML and "Grade A" in DASHBOARD_HTML


def test_dashboard_csv_fallback_with_nan_missing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "latest_swing.csv").write_text(
        "category,direction,lean,symbol,name,price,data_ts,htf,sector,entry_ref,invalidation,target1,rr,grade,score,missing,live\n"
        "SWING,BULLISH,BULLISH,ABB-EQ,ABB,7313.0,2026-11-30T15:30:00+05:30,NEUTRAL,unavailable,7097.0,6898.5,7699.0,3.03,B,8,,END-OF-DAY\n"
    )

    class MockApp:
        cfg = CFG
        cal = CAL
        alerts = AlertStore(str(tmp_path / "out" / "empty.db"))

    port = 8900
    server = start_dashboard(MockApp(), port=port, blocking=False)
    time.sleep(0.3)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/alerts", timeout=3) as r:
            raw = r.read().decode("utf-8")
            assert "NaN" not in raw
            data = json.loads(raw)
            assert data["counts"]["swing"] == 1
            item = data["alerts"]["swing"][0]
            assert item["status"] == "ALERT"
            assert item["missing"] == []
            assert item["htf_bias"] == "NEUTRAL"
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_priority_sorting_and_direction_separation(tmp_path):
    from fnoscan.scanners import Setup
    store = AlertStore(str(tmp_path / "prio_test.db"))
    mk = lambda sym, lean, status, grade, score, rr: Setup(
        f"{sym}-EQ", sym, "SWING", lean if status == "ALERT" else "WATCHLIST", lean, status,
        100.0, "15:30", "Angel", "EOD", lean, "n/a", ["Daily BOS"], "Limit", 99.0,
        (98.0, 99.0), 95.0, [("T1", 110.0)], rr, "R:R", score, 12, grade, {},
        [] if status == "ALERT" else ["4h conf"], [], f"{sym}|{lean}|k"
    )
    now = CAL.now()
    # Insert in scrambled order: Grade C watch, Grade B alert, Grade A low score, Grade A high score, Grade A watch
    store.upsert(mk("SYMC", "BULLISH", "WATCHLIST", "C", 5, 2.0), now)
    store.upsert(mk("SYMB", "BEARISH", "ALERT", "B", 8, 2.5), now)
    store.upsert(mk("SYMA_LOW", "BULLISH", "ALERT", "A", 9, 2.0), now)
    store.upsert(mk("SYMA_HIGH", "BEARISH", "ALERT", "A", 11, 4.0), now)
    store.upsert(mk("SYMA_WATCH", "BULLISH", "WATCHLIST", "A", 10, 3.0), now)

    _, swing = _load_alerts_from_store(store)
    names = [s["name"] for s in swing]
    # Priority order: Confirmed A (11) -> Confirmed A (9) -> Confirmed B (8) -> Watchlist A (10) -> Watchlist C (5)
    assert names == ["SYMA_HIGH", "SYMA_LOW", "SYMB", "SYMA_WATCH", "SYMC"]

    from fnoscan.dashboard import DASHBOARD_HTML
    assert "BULLISH" in DASHBOARD_HTML and "BEARISH" in DASHBOARD_HTML
    assert "Priority 1" in DASHBOARD_HTML and "Grade A" in DASHBOARD_HTML
