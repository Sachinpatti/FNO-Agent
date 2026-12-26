"""WebSocket tick stream (SmartWebSocketV2) with reconnection, quote normalization, and stale detection.
Provides live tick and quote feeds to eliminate REST getMarketData rate-limits during market hours.
"""
from __future__ import annotations
import logging, threading, time
from datetime import datetime, timezone
import pandas as pd

log = logging.getLogger(__name__)


def _patch_smart_websocket():
    """Patch SmartWebSocketV2._on_close to support websocket-client >= 1.0 multi-argument callback."""
    try:
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        def _safe_on_close(self, wsapp, *args):
            if hasattr(self, "on_close") and callable(self.on_close):
                try:
                    self.on_close(wsapp, *args)
                except TypeError:
                    self.on_close(wsapp)
        SmartWebSocketV2._on_close = _safe_on_close
    except Exception:
        pass

_patch_smart_websocket()


class QuoteStream:
    def __init__(self, session, secrets, tokens: list[str], exch_type: int = 1, mode: int = 2, stale_s: float = 30):
        self.sess, self.sec, self.tokens, self.exch_type, self.mode, self.stale_s = session, secrets, tokens, exch_type, mode, stale_s
        self.ticks: dict[str, tuple[float, float]] = {}          # token -> (ltp, recv_time)
        self.quotes: dict[str, dict] = {}                        # token -> normalized quote dict
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._ws = None
        self._t = None

    def _on_data(self, _, msg):
        try:
            raw_token = str(msg.get("token", "")).strip('"\x00 ')
            if not raw_token:
                return
            ltp_raw = msg.get("last_traded_price")
            if ltp_raw is None:
                return
            ltp = float(ltp_raw) / 100.0
            recv = time.time()

            # Exchange timestamp from ms epoch if present
            exch_ts = msg.get("exchange_timestamp")
            if exch_ts:
                feed_time = datetime.fromtimestamp(exch_ts / 1000.0, tz=timezone.utc).isoformat()
            else:
                feed_time = datetime.fromtimestamp(recv, tz=timezone.utc).isoformat()

            close_raw = msg.get("closed_price")
            close_p = float(close_raw) / 100.0 if close_raw is not None else 0.0
            open_raw = msg.get("open_price_of_the_day")
            open_p = float(open_raw) / 100.0 if open_raw is not None else 0.0
            high_raw = msg.get("high_price_of_the_day")
            high_p = float(high_raw) / 100.0 if high_raw is not None else 0.0
            low_raw = msg.get("low_price_of_the_day")
            low_p = float(low_raw) / 100.0 if low_raw is not None else 0.0
            vol = int(msg.get("volume_trade_for_the_day", 0))

            p_change = ((ltp - close_p) / close_p * 100.0) if close_p > 0 else 0.0

            q = {
                "symbolToken": raw_token,
                "ltp": ltp,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "tradeVolume": vol,
                "pChange": p_change,
                "exchFeedTime": feed_time,
                "recv_time": recv,
                "oi": msg.get("open_interest"),
            }

            with self._lock:
                self.ticks[raw_token] = (ltp, recv)
                self.quotes[raw_token] = q
        except Exception as e:
            log.debug("quote parse error: %s", e)

    def _run(self):
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        backoff = 1
        while not self._stop.is_set():
            try:
                ws = SmartWebSocketV2(self.sess.jwt, self.sec.api_key, self.sec.client_code, self.sess.feed_token,
                                      max_retry_attempt=3, retry_delay=3)
                self._ws = ws

                def on_open(_):
                    self._connected.set()
                    log.info("WebSocket connected. Subscribing to %d tokens (mode=%d)", len(self.tokens), self.mode)
                    # subscribe up to 1000 tokens per call
                    for i in range(0, max(len(self.tokens), 1), 500):
                        chunk = self.tokens[i:i + 500]
                        if chunk:
                            ws.subscribe("fno-agent", self.mode, [{"exchangeType": self.exch_type, "tokens": chunk}])

                def on_close(*args):
                    self._connected.clear()
                    log.info("WebSocket connection closed (routine reconnect or off-market reset)")

                def on_error(*args):
                    msg = " ".join(str(a) for a in args)
                    if "10054" in msg or "Connection closed" in msg or "Max retry" in msg:
                        log.info("WebSocket reset by host (%s); reconnecting in background", args[0] if args else "disconnected")
                    else:
                        log.warning("WebSocket notice: %s", args)

                ws.on_open = on_open
                ws.on_data = self._on_data
                ws.on_error = on_error
                ws.on_close = on_close
                ws.connect()                                 # blocks until closed
                backoff = 1
            except Exception as e:
                self._connected.clear()
                log.warning("WebSocket failure (%s); reconnecting in %ss", type(e).__name__, backoff)
            if not self._stop.wait(backoff):
                backoff = min(backoff * 2, 60)

    def start(self):
        if self._t is None or not self._t.is_alive():
            self._stop.clear()
            self._t = threading.Thread(target=self._run, daemon=True, name="QuoteStream")
            self._t.start()

    def stop(self):
        self._stop.set()
        self._connected.clear()
        if self._ws:
            try:
                self._ws.close_connection()
            except Exception:
                pass

    def is_alive(self) -> bool:
        return self._connected.is_set() and (self._t is not None and self._t.is_alive())

    def ltp(self, token: str) -> float | None:
        with self._lock:
            v = self.ticks.get(str(token))
        return v[0] if v and (time.time() - v[1] <= self.stale_s) else None

    def get_quotes(self) -> dict[str, dict]:
        """Returns snapshot of latest quotes that are not stale."""
        now = time.time()
        with self._lock:
            return {
                tok: dict(q)
                for tok, q in self.quotes.items()
                if (now - q.get("recv_time", 0)) <= self.stale_s
            }
