"""SQLite alert journal: every alert, timestamp, price at alert time, and subsequent outcome."""
from __future__ import annotations
import json, sqlite3, threading
from dataclasses import asdict
from pathlib import Path


class AlertStore:
    def __init__(self, path="out/alerts.db"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30.0)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS alerts(
            id INTEGER PRIMARY KEY, setup_key TEXT, created_ts TEXT, symbol TEXT, category TEXT, direction TEXT,
            status TEXT, price REAL, entry REAL, stop REAL, target1 REAL, rr REAL, grade TEXT, payload TEXT,
            outcome TEXT DEFAULT 'OPEN', outcome_ts TEXT, outcome_price REAL)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_key ON alerts(setup_key)")
        self.db.commit()

    def upsert(self, s, now) -> str:
        """NEW | UPGRADED (watchlist->alert) | UNCHANGED. Unchanged setups never re-notify."""
        with self._lock:
            row = self.db.execute("SELECT status, outcome FROM alerts WHERE setup_key=? ORDER BY id DESC LIMIT 1", (s.setup_key,)).fetchone()
            if row and (row[0] == s.status or (row[0] == "ALERT" and s.status == "WATCHLIST")):
                return "UNCHANGED"
            kind = "UPGRADED" if row else "NEW"
            t1 = s.targets[0][1] if s.targets else None
            self.db.execute("""INSERT INTO alerts(setup_key,created_ts,symbol,category,direction,status,price,entry,stop,target1,rr,grade,payload)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (s.setup_key, now.isoformat(), s.symbol, s.category, s.lean if s.status == "ALERT" else "WATCHLIST",
                             s.status, s.price, s.entry_ref, s.invalidation, t1, s.rr, s.grade, json.dumps(asdict(s), default=str)))
            self.db.commit()
            return kind

    def open_alerts(self):
        with self._lock:
            cur = self.db.execute("SELECT id, setup_key, created_ts, symbol, category, direction, price, entry, stop, target1 FROM alerts WHERE status='ALERT' AND outcome='OPEN'")
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def list_alerts(self, limit: int = 500) -> list[dict]:
        """Thread-safe read of recent alert rows for the dashboard."""
        with self._lock:
            cur = self.db.execute(
                "SELECT id, setup_key, created_ts, symbol, category, direction, status, price, entry, stop, target1, rr, grade, payload, outcome "
                "FROM alerts ORDER BY id DESC LIMIT ?",
                (limit,),
            )
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def set_outcome(self, id_, outcome, ts, price):
        with self._lock:
            self.db.execute("UPDATE alerts SET outcome=?, outcome_ts=?, outcome_price=? WHERE id=?", (outcome, str(ts), price, id_))
            self.db.commit()

    def history(self):
        import pandas as pd
        with self._lock:
            return pd.read_sql_query("SELECT * FROM alerts ORDER BY id", self.db)
