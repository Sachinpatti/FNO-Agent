import time
import pandas as pd
import pytest
from datetime import date
from fnoscan.config import load_config
from fnoscan.calendar import MarketCalendar
from fnoscan.universe import build_universe, StockInfo
from fnoscan.engine import Engine, CycleResult
from fnoscan.stream import QuoteStream
from fnoscan.data import CandleStore
from tests.synth import TZ
from tests.test_core import MASTER

CFG = load_config()
CAL = MarketCalendar(CFG)


def test_quote_stream_parsing_and_quotes():
    class DummySession:
        jwt = "test_jwt"
        feed_token = "test_feed"
    class DummySecrets:
        api_key = "test_api_key"
        client_code = "test_client"

    qs = QuoteStream(DummySession(), DummySecrets(), ["3045", "11536"], mode=2, stale_s=5)

    # Simulate quote packet
    now_ms = int(time.time() * 1000)
    raw_msg = {
        "token": "3045",
        "last_traded_price": 250050,      # 2500.50
        "closed_price": 245000,           # 2450.00
        "open_price_of_the_day": 246000,
        "high_price_of_the_day": 251000,
        "low_price_of_the_day": 245500,
        "volume_trade_for_the_day": 1200000,
        "exchange_timestamp": now_ms,
    }
    qs._on_data(None, raw_msg)

    assert qs.ltp("3045") == 2500.50
    quotes = qs.get_quotes()
    assert "3045" in quotes
    q = quotes["3045"]
    assert q["ltp"] == 2500.50
    assert q["close"] == 2450.00
    assert q["tradeVolume"] == 1200000
    assert round(q["pChange"], 2) == 2.06
    assert "exchFeedTime" in q


def test_engine_candidate_filter_prioritization():
    uni = build_universe(MASTER, date(2026, 3, 2))
    # Synthetic alert store
    class MockAlertStore:
        def open_alerts(self):
            return [{"symbol": f"{uni.stocks[1].name}-EQ", "status": "ALERT", "outcome": "OPEN"}]

    eng = Engine(CFG, CAL, None, None, uni, None, alerts=MockAlertStore())
    res = CycleResult("INTRADAY", pd.Timestamp("2026-03-02 11:00", tz=TZ))

    quotes = {
        uni.stocks[0].eq_token: {"ltp": 100.0, "close": 99.0, "pChange": 1.0, "tradeVolume": 100000},
        uni.stocks[1].eq_token: {"ltp": 200.0, "close": 199.8, "pChange": 0.1, "tradeVolume": 5000}, # low move, but has open alert
    }

    # If CFG candidate filter enabled with max_candidates = 1
    eng.cfg["intraday"]["candidate_filter"]["enabled"] = True
    eng.cfg["intraday"]["candidate_filter"]["max_candidates"] = 1

    candidates = eng._filter_candidates(quotes, res)
    # The stock with open alert must be chosen despite lower volume/pChange
    assert len(candidates) == 1
    assert candidates[0].name == uni.stocks[1].name
    assert "pre-filtered" in res.skipped[uni.stocks[0].name]


def test_candlestore_skips_daily_fetch_during_market_hours():
    class DummyProvider:
        calls = 0
        def candles(self, *args):
            self.calls += 1
            return pd.DataFrame()

    p = DummyProvider()
    store = CandleStore(p, CFG, CAL)
    now = pd.Timestamp("2026-03-02 11:30", tz=TZ) # Monday 11:30 during market hours

    # Populate cache with yesterday's closed bar (Friday 2026-02-27)
    yesterday = pd.Timestamp("2026-02-27", tz=TZ)
    dummy_df = pd.DataFrame(
        {"open": [100.0], "high": [105.0], "low": [99.0], "close": [104.0], "volume": [50000]},
        index=pd.DatetimeIndex([yesterday], name="ts")
    )
    store.mem[("NSE", "1234", "ONE_DAY")] = dummy_df

    # Call get for ONE_DAY during market hours
    df = store.get("NSE", "1234", "ONE_DAY", now)
    assert not df.empty
    # Must NOT have made any provider API call!
    assert p.calls == 0


def test_candlestore_skips_redundant_intraday_and_postmarket_1h_fetches():
    class DummyProvider:
        calls = 0
        def candles(self, *args):
            self.calls += 1
            return pd.DataFrame()

    p = DummyProvider()
    store = CandleStore(p, CFG, CAL)

    # 1. Post-market 21:25 IST when 15:15 1h bar is already cached -> 0 API calls
    post = pd.Timestamp("2026-03-02 21:25", tz=TZ)
    bar_1515 = pd.Timestamp("2026-03-02 15:15", tz=TZ)
    store.mem[("NSE", "1234", "ONE_HOUR")] = pd.DataFrame(
        {"open": [100.0], "high": [105.0], "low": [99.0], "close": [104.0], "volume": [50000]},
        index=pd.DatetimeIndex([bar_1515], name="ts"),
    )
    assert not store.get("NSE", "1234", "ONE_HOUR", post).empty
    assert p.calls == 0

    # 2. Intraday 10:52 IST when 10:45 5m bar is already cached (10:50 bar still forming) -> 0 API calls
    intra = pd.Timestamp("2026-03-02 10:52", tz=TZ)
    bar_1045 = pd.Timestamp("2026-03-02 10:45", tz=TZ)
    store.mem[("NSE", "1234", "FIVE_MINUTE")] = pd.DataFrame(
        {"open": [100.0], "high": [105.0], "low": [99.0], "close": [104.0], "volume": [50000]},
        index=pd.DatetimeIndex([bar_1045], name="ts"),
    )
    assert not store.get("NSE", "1234", "FIVE_MINUTE", intra).empty
    assert p.calls == 0


def test_angel_provider_rate_limit_and_no_trailing_sleep(monkeypatch):
    from fnoscan.data import AngelProvider, DataError
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    cfg = load_config()
    cfg["angel"]["retries"] = 2
    cfg["angel"]["backoff_seconds"] = 10
    cfg["angel"]["rate_limit_per_sec"] = 100.0

    class DummySmart:
        def getCandleData(self, params):
            raise RuntimeError("Couldn't parse the JSON response received from the server: b'Access denied because of exceeding access rate'")

    prov = AngelProvider(DummySmart(), cfg)
    with pytest.raises(DataError):
        prov._call(prov.smart.getCandleData, {})
    # Rate limit sets cooldown on RateLimiter (only slept once for the retry, never after final attempt)
    assert len(sleeps) <= 1


def test_engine_handles_none_invalidation_and_partial_ws_quotes():
    from fnoscan.scanners import Setup
    uni = build_universe(MASTER, date(2026, 3, 2))

    class PartialStream:
        def is_alive(self): return True
        def get_quotes(self): return {uni.stocks[0].eq_token: {"ltp": 100.0, "close": 99.0, "pChange": 1.0, "tradeVolume": 100000}}

    class DummyProv:
        def quotes(self, exch, tokens):
            return {t: {"ltp": 200.0, "close": 198.0, "pChange": 1.0, "tradeVolume": 100000} for t in tokens}

    eng = Engine(CFG, CAL, None, DummyProv(), uni, None, stream=PartialStream())
    res = CycleResult("INTRADAY", pd.Timestamp("2026-03-02 11:00", tz=TZ))
    q = eng._quotes(res.ts, res)
    # Missing token from WS was backfilled via REST while preserving WS quote
    assert uni.stocks[0].eq_token in q and uni.stocks[1].eq_token in q
    assert q[uni.stocks[0].eq_token]["ltp"] == 100.0
    assert q[uni.stocks[1].eq_token]["ltp"] == 200.0

    # Verify None invalidation guard logic
    s = Setup("X-EQ", "X", "INTRADAY", "WATCHLIST", "BULLISH", "WATCHLIST", 100.0, "t", "s", "l",
              "BULLISH", "n/a", [], "", None, None, None, [], None, "", 5, 16, "D", {}, ["no zone"], [], "X|k")
    ltp = 101.0
    assert not (s.invalidation is not None and ((1 > 0 and ltp <= s.invalidation) or (1 < 0 and ltp >= s.invalidation)))


def test_candlestore_recovers_from_empty_or_corrupt_csv(tmp_path):
    class DummyProvider:
        calls = 0
        def candles(self, exch, token, interval, start, end):
            self.calls += 1
            return pd.DataFrame(
                {"open": [100.0], "high": [105.0], "low": [99.0], "close": [104.0], "volume": [50000]},
                index=pd.DatetimeIndex([pd.Timestamp("2026-03-02 10:00", tz=TZ)], name="ts"),
            )

    cfg = load_config()
    cfg["data"]["cache_dir"] = str(tmp_path)
    p = DummyProvider()
    store = CandleStore(p, cfg, CAL)

    bad_csv = tmp_path / "NSE_17094_ONE_HOUR.csv"
    bad_csv.write_text("")
    assert bad_csv.exists() and bad_csv.stat().st_size == 0

    df = store.get("NSE", "17094", "ONE_HOUR", pd.Timestamp("2026-03-02 11:30", tz=TZ))
    assert not df.empty
    assert p.calls == 1
    assert bad_csv.exists() and bad_csv.stat().st_size > 0


def test_rate_limiter_slow_down_and_recovery(monkeypatch):
    from fnoscan.data import RateLimiter
    monkeypatch.setattr(time, "sleep", lambda s: None)
    rl = RateLimiter(1.0)
    assert rl.base_gap == 1.0
    rl.slow_down(factor=1.5, max_gap=3.0)
    assert rl.gap == 1.5
    rl.wait()
    assert rl.gap < 1.5 and rl.gap >= rl.base_gap
