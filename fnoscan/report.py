"""Four reports + watchlist + coverage/data-failure summary (Markdown and CSV)."""
from __future__ import annotations
from pathlib import Path
import pandas as pd

SECTIONS = [("INTRADAY", "BULLISH", "1. Intraday Bullish"), ("INTRADAY", "BEARISH", "2. Intraday Bearish"),
            ("SWING", "BULLISH", "3. Swing Bullish"), ("SWING", "BEARISH", "4. Swing Bearish")]
DISCLAIMER = ("Analytical output from deterministic rules; not investment advice, not a guarantee of profit. "
              "No orders are placed by this system. Quality grade = share of rule-criteria satisfied, not a probability.")


def _fmt(v, d=2):
    return "n/a" if v is None else f"{v:.{d}f}"


def setup_block(s) -> str:
    z = f"{s.entry_zone[0]:.2f} - {s.entry_zone[1]:.2f}" if s.entry_zone else "n/a"
    tg = "; ".join(f"{l} {v:.2f}" if l == "Liquidity" else f"{l} = {v:.2f}" for l, v in s.targets) or "n/a"
    ev = "\n".join(f"  - {e}" for e in s.evidence)
    ms = "\n".join(f"  - {m}" for m in s.missing) or "  - none"
    rk = "\n".join(f"  - {r}" for r in s.risks) or "  - n/a"
    bd = ", ".join(f"{k}:{v}" for k, v in s.score_breakdown.items())
    return (f"#### {s.name} ({s.symbol}) - {s.category} {s.direction}{' (lean ' + s.lean + ')' if s.direction == 'WATCHLIST' else ''}\n"
            f"- Price {_fmt(s.price)} | data time {s.data_ts} | {s.data_source} | {s.live_status}\n"
            f"- HTF bias {s.htf_bias} | sector bias {s.sector_bias}\n"
            f"- Confirmed evidence:\n{ev}\n"
            f"- Entry: {s.entry_trigger or 'n/a'} (zone {z})\n"
            f"- Technical invalidation: {_fmt(s.invalidation)}\n- Targets: {tg}\n"
            f"- R:R {_fmt(s.rr)} - {s.rr_assumptions}\n"
            f"- Quality: grade {s.grade} ({s.score}/{s.max_score}) [{bd}]\n"
            f"- Missing confirmation:\n{ms}\n- Risks:\n{rk}\n")


def coverage_block(results: list) -> str:
    out = ["## Coverage and data failures"]
    for r in results:
        out.append(f"**{r.kind}** @ {r.ts:%Y-%m-%d %H:%M %Z}: universe {r.total} unique stocks | analysed {r.analysed} | "
                   f"skipped (missing/invalid data) {len(r.skipped)} | no-trade {r.no_trade} | alerts {sum(s.status=='ALERT' for s in r.setups)} | "
                   f"watchlist {sum(s.status=='WATCHLIST' for s in r.setups)}")
        for n in r.notes:
            out.append(f"- NOTE: {n}")
        for sym, why in sorted(r.skipped.items())[:60]:
            out.append(f"- skipped {sym}: {why}")
        if len(r.skipped) > 60:
            out.append(f"- ... and {len(r.skipped) - 60} more (see CSV)")
    return "\n".join(out)


def render(results: list, universe_summary: str = "") -> str:
    allset = [s for r in results for s in r.setups]
    md = ["# NSE F&O Smart Money Alerts", f"_{DISCLAIMER}_", f"Universe: {universe_summary}", ""]
    for cat, d, title in SECTIONS:
        items = sorted([s for s in allset if s.category == cat and s.direction == d], key=lambda s: -s.score)
        md.append(f"## {title}")
        md.append("\n".join(setup_block(s) for s in items) if items else "No qualifying setup at this time.")
        md.append("")
    wl = sorted([s for s in allset if s.direction == "WATCHLIST"], key=lambda s: -s.score)
    md.append("## Watchlist (developing setups; NOT confirmed)")
    md.append("\n".join(setup_block(s) for s in wl) if wl else "No developing setups at this time.")
    md.append("")
    md.append(coverage_block(results))
    return "\n".join(md)


def to_csv(results: list, path: str) -> None:
    rows = []
    for r in results:
        for s in r.setups:
            rows.append(dict(category=s.category, direction=s.direction, lean=s.lean, symbol=s.symbol, name=s.name,
                             price=s.price, data_ts=s.data_ts, htf=s.htf_bias, sector=s.sector_bias, entry_ref=s.entry_ref,
                             invalidation=s.invalidation, target1=s.targets[0][1] if s.targets else None, rr=s.rr,
                             grade=s.grade, score=s.score, missing="; ".join(s.missing), live=s.live_status))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(path, index=False)


def save(results: list, universe_summary: str, outdir="out", stem="report") -> str:
    Path(outdir).mkdir(parents=True, exist_ok=True)
    md = render(results, universe_summary)
    Path(outdir, f"{stem}.md").write_text(md)
    to_csv(results, f"{outdir}/{stem}.csv")
    skipped = [(r.kind, k, v) for r in results for k, v in r.skipped.items()]
    pd.DataFrame(skipped, columns=["scan", "symbol", "reason"]).to_csv(f"{outdir}/{stem}_skipped.csv", index=False)
    return md
