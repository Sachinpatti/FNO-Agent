# NSE F&O Smart Money Alert Agent (read-only)

Scans every individual-stock F&O underlying and produces four independent report sets - **Intraday Bullish, Intraday Bearish,
Swing Bullish, Swing Bearish** - using deterministic Smart-Money-Concepts calculations on Angel One SmartAPI data.
**It never places orders**, makes no profit claims, and prints `No qualifying setup at this time.` when nothing qualifies.

## Honest status (read first)
* Built and tested **offline** (24 unit/integration tests on synthetic data: no-look-ahead property, mirror symmetry of bull/bear
  rules, stale-data blocking, duplicate-contract handling, conservative fill simulation, cost model, dedupe).
  The build sandbox could not reach Angel One, so **nothing here has run against the live API**. Run `preflight` first and expect to fix small
  schema/limit differences. Items to verify against current SmartAPI docs: historical-candle day limits (`angel.hist_max_days`), `getOIData`
  availability in your SDK version, `getMarketData` field names (`ltp`, `exchFeedTime`), instrument-master columns.
* Synthetic tests prove the **mechanics**, not that the strategy has an edge. Thresholds in `config/default.yaml` are unvalidated defaults.
  Validate with `fetch-history` + `backtest` on real data; the system will output "NOT VALIDATED" unless out-of-sample trades >= 100 and
  expectancy/profit-factor clear the configured bar after costs. Even a pass is not a profitability claim.
* **News is not assessed** (no news feed). Every alert carries that warning; check NSE announcements/results before acting.
* NSE: no scraping and no protected endpoints. The F&O universe is derived from Angel's instrument master (active `FUTSTK` contracts) and can be
  reconciled with NSE's official list: download it yourself (per NSE terms) to a CSV with a `SYMBOL` column and set `universe.nse_reference_csv`.
  Mismatches are reported. Same for the F&O ban list (`universe.fo_ban_file`).

## Setup
```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
cp .env.example .env   # fill ANGEL_* ; export them (set -a; . ./.env; set +a) or use a secrets manager
python -m pytest -q    # offline tests
python -m fnoscan.main preflight        # login, universe, candles, OI, quotes, benchmark token
python -m fnoscan.main universe         # out/universe.csv (+ skipped, with reasons)
python -m fnoscan.main scan --mode all  # one-off scan -> out/latest_manual.md/csv
python -m fnoscan.main run              # scheduler: pre-market, every 5 min intraday, swing after close
python -m fnoscan.main dashboard        # live side-by-side web dashboard at http://localhost:8080
```
Override any threshold: `--set intraday.rvol_min=1.5 --set swing.min_rr=2.5` or put a `config/local.yaml` next to `default.yaml`.
Maintain `config/holidays.txt` (NSE holiday list) and `session.special_sessions` (e.g. Muhurat). Verify `session.monthly_expiry_weekday`
against NSE circulars; expiry days are also detected from actual contract expiries in the master.

## Modules (`fnoscan/`)
| file | role |
|---|---|
| `config.py` | YAML config, `--set` overrides, env-only secrets, log redaction filter (secrets/JWTs scrubbed) |
| `auth.py` | SmartConnect + TOTP login, token refresh |
| `universe.py` | instrument master -> unique stock F&O universe, token mapping, rollover, duplicate handling, NSE reconciliation |
| `data.py` | rate-limited/retrying SmartAPI provider (candles, OI, quotes), validation (dupes, malformed, missing ratio, stale), resampling (4h/weekly), incremental cache |
| `stream.py` | optional WebSocket ticks with reconnect + stale-tick suppression |
| `indicators.py`, `smc.py` | ATR, session VWAP, time-of-day RVOL; swings, BOS/CHoCH, sweeps, FVG, order blocks, liquidity (all causal) |
| `context.py` | relative strength vs NIFTY, sector trend, futures basis & OI classification, risk flags |
| `scanners.py` | the four scanners (bearish = identical rules on mirrored prices) |
| `engine.py`, `scheduler.py` | orchestration, coverage accounting, session-aware loop, outcome tracking |
| `store.py`, `notify.py`, `report.py` | alert journal (SQLite), console/Telegram/email, four reports + watchlist + coverage |
| `dashboard.py` | side-by-side local web dashboard (intraday market hours + post-market swing) |
| `outcomes.py`, `backtest.py` | shared fill/exit simulation; walk-forward backtests with costs, regimes, IS/OOS verdict |

## Rules in one place
**Intraday (1h / 15m / 5m).** ALERT only if all hold: 1h structure not opposed; a 15m BOS/CHoCH confirmed by *close* within the current session;
a liquidity sweep (wick beyond a confirmed swing, close back inside) in the window before it; displacement body >= `disp_atr` x ATR; an unmitigated
FVG/order-block zone; a 5m same-direction structure break *after* the 15m bar closed; price on the right side of session VWAP; R:R >= `min_rr` to a structural target;
price not extended beyond the zone; before `last_entry_time`. Entry = zone-edge limit on retest, invalidation = sweep extreme minus ATR buffer.
Anything partially satisfied is a **WATCHLIST** item listing exactly what is missing.
**Swing (weekly / daily / 4h).** Weekly bias not opposed; daily trend aligned; either (A) pullback into an unmitigated daily FVG/OB with 4h structure confirmation after the touch,
or (B) confirmed daily BOS with breakout volume, strong close and 4h closes holding the level; relative strength vs NIFTY (configurable, required by default); R:R >= `min_rr`.
Evaluated on completed daily candles only. Swing-bearish needs futures (cash shorts can't be held overnight); the backtest costs reflect that.
**Quality grade** = share of criteria satisfied (A >= 75%, B >= 55%, C >= 35%), explicitly *not* a probability.

## Data integrity
Alerts are suppressed when: candles are stale (market open and last bar older than ~1.5 intervals), >5% candles missing, malformed/duplicate rows (cleaned and counted),
quote older than `stale_quote_seconds`, market closed/holiday, or the live price already breached invalidation. The still-forming candle is never used.
Every alert shows source, data timestamp and LIVE vs candle-only status. Coverage section reports: universe size, analysed, skipped (with reasons), no-trade, alerts, watchlist.

## Backtesting
```bash
python -m fnoscan.main fetch-history --days 400        # fills cache/ ; intraday depth is limited by what Angel serves - keep accumulating daily
python -m fnoscan.main backtest --mode swing --start 2025-01-01 --end 2026-09-30
python -m fnoscan.main backtest --mode intraday --start 2026-04-01 --end 2026-09-30
```
No look-ahead (decision-time slicing; pivots confirm `right` bars late). Limit entries, stop-before-target in the same bar, no target credit on the fill bar, gap-through-stop exits at the open,
slippage in bps each side, brokerage/STT/exchange/SEBI/stamp/GST per `backtest.costs` (**verify current statutory rates**). Reports: win rate, avg win/loss, expectancy (INR and R),
profit factor, max drawdown, by regime (NIFTY 50DMA state) and grade, in-sample vs out-of-sample. Live alerts are also journaled (`out/alerts.db`; `journal` command) with outcomes (target / stop / expired / invalidated).
Backtests omit historical OI/sector context (no point-in-time data), so they test the core rules only. Do not tune thresholds on the out-of-sample window.

## Deployment
* Docker: `docker build -t fno-agent . && docker run --env-file .env -v $PWD/out:/app/out -v $PWD/cache:/app/cache fno-agent` (use a secrets manager instead of `--env-file` in production).
* systemd: see `deploy/fno-agent.service`. Keep the clock synced (TOTP needs accurate time) and TZ=Asia/Kolkata.
* Monitoring: `out/agent.log` (secrets redacted), `out/*_skipped.csv` for per-stock data failures, coverage block in every report; wire your own alerting on the log for repeated login/API failures.
* Rate limits: default 2 req/s; a full 5-minute cycle costs ~1 candle request per stock (higher timeframes refresh only when a new bar exists) plus batched quotes. If it cannot finish within the interval, raise the interval - never skip validation.
* Tuning guidance, not advice: all outputs are analytical, not investment advice.
