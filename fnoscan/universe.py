"""Build the individual-stock F&O universe from the Angel One instrument master.

Operational proxy for 'eligible F&O stock' = has an active NFO FUTSTK contract. If you supply NSE's official
list (CSV you downloaded under NSE's terms), the two are reconciled and any mismatch is reported.
Index derivatives (FUTIDX/OPTIDX) and option strikes are never treated as separate stocks.
"""
from __future__ import annotations
import json, logging, time, urllib.request
from dataclasses import dataclass, field, asdict
from datetime import date
from pathlib import Path
import pandas as pd

log = logging.getLogger(__name__)


@dataclass
class StockInfo:
    name: str               # underlying, e.g. RELIANCE
    nse_symbol: str         # trading symbol, e.g. RELIANCE-EQ
    eq_token: str
    fut_symbol: str
    fut_token: str
    fut_expiry: date
    next_fut_token: str | None
    lot_size: int
    all_expiries: list = field(default_factory=list)


@dataclass
class Universe:
    stocks: list[StockInfo]
    skipped: dict[str, str]
    discrepancies: dict[str, list[str]]
    built_on: date

    def summary(self) -> str:
        d = self.discrepancies
        return (f"{len(self.stocks)} unique F&O stocks mapped; {len(self.skipped)} skipped at mapping stage; "
                f"vs NSE reference: {len(d.get('in_angel_not_nse', []))} extra in Angel, "
                f"{len(d.get('in_nse_not_angel', []))} missing from Angel")


def load_scrip_master(url: str, cache_path: str = "cache/scrip_master.json", max_age_hours: float = 8) -> list[dict]:
    p = Path(cache_path)
    if p.exists() and (time.time() - p.stat().st_mtime) < max_age_hours * 3600:
        return json.loads(p.read_text())
    p.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "fno-agent/0.1"})
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
            p.write_text(json.dumps(data))
            return data
        except Exception as e:  # network / JSON
            last = e
            time.sleep(2 ** attempt)
    if p.exists():
        log.warning("Scrip master refresh failed (%s); using cached copy (may be stale)", last)
        return json.loads(p.read_text())
    raise RuntimeError(f"Could not load instrument master: {last}")


def _expiry(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, format="%d%b%Y", errors="coerce").dt.date


def build_universe(master: list[dict], today: date, nse_reference: set[str] | None = None,
                   exclude: set[str] | None = None, rollover_days: int = 3) -> Universe:
    df = pd.DataFrame(master)
    need = {"token", "symbol", "name", "expiry", "lotsize", "instrumenttype", "exch_seg"}
    if not need.issubset(df.columns):
        raise ValueError(f"Instrument master schema changed; missing columns: {need - set(df.columns)}")
    exclude = {e.upper() for e in (exclude or set())}
    skipped: dict[str, str] = {}

    fut = df[(df.exch_seg == "NFO") & (df.instrumenttype == "FUTSTK")].copy()
    fut = fut[~fut.name.astype(str).str.contains("TEST", case=False)]
    fut["exp"] = _expiry(fut["expiry"])
    fut = fut.dropna(subset=["exp"]).drop_duplicates("token").sort_values("token", key=lambda c: c.astype(str)).drop_duplicates(["name", "exp"])
    fut = fut[fut.exp >= today]
    eq = df[(df.exch_seg == "NSE") & (df.symbol.astype(str).str.endswith("-EQ"))].drop_duplicates("token")
    eq_by_name = {}
    for r in eq.itertuples():
        eq_by_name.setdefault(str(r.name).upper(), r)
        eq_by_name.setdefault(str(r.symbol)[:-3].upper(), r)

    stocks: list[StockInfo] = []
    for name, g in fut.groupby("name"):
        key = str(name).upper()
        if key in exclude:
            skipped[key] = "excluded by config"
            continue
        g = g.sort_values("exp")
        e = eq_by_name.get(key)
        if e is None:
            skipped[key] = "no matching NSE -EQ instrument (symbol change / suspended?)"
            continue
        front = g.iloc[0]
        nxt = g.iloc[1] if len(g) > 1 else None
        use = front
        if nxt is not None and (front.exp - today).days <= rollover_days:
            use = nxt                                   # contract rollover
        stocks.append(StockInfo(
            name=key, nse_symbol=str(e.symbol), eq_token=str(e.token), fut_symbol=str(use.symbol),
            fut_token=str(use.token), fut_expiry=use.exp,
            next_fut_token=str(nxt.token) if nxt is not None else None,
            lot_size=int(float(use.lotsize)), all_expiries=sorted(set(g.exp))))
    stocks.sort(key=lambda s: s.name)

    disc: dict[str, list[str]] = {}
    if nse_reference:
        ref = {s.upper() for s in nse_reference}
        mine = {s.name for s in stocks}
        disc["in_angel_not_nse"] = sorted(mine - ref)
        disc["in_nse_not_angel"] = sorted(ref - mine - set(skipped))
        for s in disc["in_nse_not_angel"]:
            skipped.setdefault(s, "in NSE list but not found in Angel instrument master")
    return Universe(stocks, skipped, disc, today)


def read_nse_reference(path: str | None) -> set[str] | None:
    if not path or not Path(path).exists():
        return None
    df = pd.read_csv(path)
    col = next((c for c in df.columns if c.strip().upper() in ("SYMBOL", "UNDERLYING")), df.columns[0])
    return {str(s).strip().upper() for s in df[col].dropna()}


def find_index_token(master: list[dict], index_name: str) -> tuple[str, str] | None:
    """Return (exchange, token) for an index by name, e.g. 'Nifty 50' (resolved from the master, not hard-coded)."""
    want = index_name.replace(" ", "").upper()
    for r in master:
        if r.get("exch_seg") == "NSE" and r.get("instrumenttype") == "AMXIDX":
            if str(r.get("name", "")).replace(" ", "").upper() == want or str(r.get("symbol", "")).replace(" ", "").upper() == want:
                return "NSE", str(r["token"])
    return None
