"""Notifications (console / Telegram / SMTP email). Messages never contain credentials."""
from __future__ import annotations
import logging, os, smtplib, urllib.parse, urllib.request
from email.message import EmailMessage

log = logging.getLogger(__name__)


def format_setup(s) -> str:
    z = f"{s.entry_zone[0]:.2f}-{s.entry_zone[1]:.2f}" if s.entry_zone else "n/a"
    tg = ", ".join(f"{l} {v:.2f}" if l == "Liquidity" else f"{l} = {v:.2f}" for l, v in s.targets) or "n/a"
    inv = f"{s.invalidation:.2f}" if s.invalidation is not None else "n/a"
    rr = f"{s.rr:.2f}" if s.rr is not None else "n/a"
    return (f"[{s.category} {s.direction}] {s.name} ({s.symbol}) px {s.price:.2f} @ {s.data_ts}\n"
            f"Grade {s.grade} ({s.score}/{s.max_score}) | HTF {s.htf_bias} | sector {s.sector_bias}\n"
            f"Entry zone {z} | invalidation {inv} | targets {tg} | R:R {rr}\n"
            f"Missing: {'; '.join(s.missing) or 'none'}\nSource: {s.data_source} [{s.live_status}]\n"
            f"Analytical alert only; not investment advice; no orders are placed.")


class Notifier:
    def __init__(self, cfg: dict):
        self.cfg = cfg["notify"]
        self.min_grade = self.cfg["min_grade"]

    def _ok(self, s) -> bool:
        return "ABCD".index(s.grade) <= "ABCD".index(self.min_grade)

    def send_setups(self, setups: list, header: str = "") -> None:
        sel = [s for s in setups if self._ok(s)]
        if not sel:
            return
        body = (header + "\n\n" if header else "") + "\n\n".join(format_setup(s) for s in sel)
        self.send(f"F&O alerts: {len(sel)} setup(s)", body)

    def send(self, subject: str, body: str) -> None:
        if self.cfg["console"]:
            print(f"\n=== {subject} ===\n{body}\n")
        if self.cfg["telegram"]:
            try:
                tok, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
                data = urllib.parse.urlencode({"chat_id": chat, "text": f"{subject}\n\n{body}"[:4000]}).encode()
                urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data), timeout=15)
            except Exception as e:
                log.error("telegram notify failed: %s", type(e).__name__)   # never log URL (contains token)
        if self.cfg["email"]:
            try:
                m = EmailMessage(); m["Subject"], m["From"], m["To"] = subject, os.environ["SMTP_USER"], os.environ["EMAIL_TO"]
                m.set_content(body)
                with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 587)), timeout=20) as s:
                    s.starttls(); s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"]); s.send_message(m)
            except Exception as e:
                log.error("email notify failed: %s", type(e).__name__)
