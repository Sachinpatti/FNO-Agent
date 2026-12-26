"""Angel One SmartAPI login (read-only usage). Uses documented SmartConnect + TOTP flow."""
from __future__ import annotations
import logging
from dataclasses import dataclass
from .config import Secrets, register_secret

log = logging.getLogger(__name__)


class AuthError(RuntimeError):
    pass


@dataclass
class Session:
    smart: object
    jwt: str
    refresh_token: str
    feed_token: str


def login(secrets: Secrets) -> Session:
    try:
        from SmartApi import SmartConnect  # pip install smartapi-python
        import pyotp
    except ImportError as e:
        raise AuthError("Install dependencies: pip install smartapi-python pyotp") from e
    smart = SmartConnect(api_key=secrets.api_key, timeout=30)
    totp = pyotp.TOTP(secrets.totp_secret).now()
    data = smart.generateSession(secrets.client_code, secrets.pin, totp)
    if not data or not data.get("status"):
        raise AuthError(f"Login failed: {(data or {}).get('message', 'no response')}")
    d = data["data"]
    for tok in (d.get("jwtToken"), d.get("refreshToken")):
        if tok:
            register_secret(tok.replace("Bearer ", ""))
    feed = smart.getfeedToken()
    register_secret(feed or "")
    log.info("Angel One session established")
    return Session(smart, d["jwtToken"], d["refreshToken"], feed)


def refresh(sess: Session) -> Session:
    r = sess.smart.generateToken(sess.refresh_token)
    if not r or not r.get("status"):
        raise AuthError("Token refresh failed; re-login required")
    sess.jwt = r["data"]["jwtToken"]
    sess.refresh_token = r["data"]["refreshToken"]
    sess.feed_token = r["data"].get("feedToken", sess.feed_token)
    register_secret(sess.jwt.replace("Bearer ", ""))
    return sess
