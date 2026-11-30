---
name: groww-paper-desk
description: >-
  Groww NSE/BSE Intraday MIS Dashboard & ₹10,000 30-Session Paper Trading
  Learner. Launches the real-time local dashboard (http://127.0.0.1:8765),
  scans all 495 NIFTY 500 stocks with live Groww MIS leverage, runs the
  real-time ₹10,000 paper trading engine (-5% max loss / +10% max profit per
  trade, same-day exit by 15:15 IST, never overnight), models exact Indian
  equity intraday statutory charges (Groww brokerage, STT, NSE txn, SEBI, IPFT,
  stamp duty, 18% GST), adapts stock-selection weights across 30 trading
  sessions, and generates/emails daily HTML P&L statements. Use when the user
  asks to "open the Groww dashboard", "check my paper trades", "run paper
  trading tick", "show paper P&L", "email today's P&L statement", or "check
  what the learner learned".
---

# groww-paper-desk (Intraday MIS Dashboard & ₹10,000 Paper Learner)

Manages the live NSE/BSE Intraday MIS Dashboard (`app.py`), the NIFTY 500 + live Groww MIS leverage scanner (`scanner_engine.py`), and the 30-session ₹10,000 paper trading & adaptive learning engine (`paper_engine.py`).

## Dashboard Project Location

Default workspace path: `groww-intraday-dashboard/` (contains `app.py`, `scanner_engine.py`, `paper_engine.py`, `static/`, `start_dashboard.bat`, `switch_to_totp.bat`).

## Core Rules & Guardrails

- **Same-day MIS only (never overnight):** Enter during `09:30–14:45 IST`; every open paper trade is force-closed by **`15:15 IST`** (before Groww's `15:15–15:20 IST` MIS auto-square-off). No 60-minute hard time-stop.
- **Per-trade risk/reward caps (on deployed MIS margin):**
  - **Max loss:** `-5.0%` (`MAX_LOSS_5PCT_CAP`)
  - **Max profit:** `+10.0%` (`TARGET_10PCT_CAP`)
  - **Trailing stop:** Moves to breakeven (+estimated charges) once a trade reaches `+1.0R`.
- **Real-money Groww NSE MIS charges modeled on every trade:**
  - Brokerage: `min(₹20, max(₹5, 0.05% of leg value))` per buy & sell leg
  - STT: `0.025%` on sell value
  - NSE Exchange Txn: `0.00297%` on total turnover
  - SEBI Turnover Fee & NSE IPFT: `0.0001%` (`₹10/Cr`) each on total turnover
  - Stamp Duty: `0.003%` on buy value
  - GST: `18%` on `(Brokerage + Exchange Txn + SEBI + IPFT)`
- **Paper-first & credentials hygiene:** Never auto-places live Groww orders. Reads Groww credentials (`GROWW_TOTP_TOKEN`/`GROWW_TOTP_SECRET` or `GROWW_API_KEY`/`GROWW_API_SECRET`) strictly from Windows User environment variables (updated locally via `switch_to_totp.bat` / `rotate_keys.ps1`).
- **Data source transparency:** Account cash, holdings, and exact MIS leverage per stock come from `groww_live` (`get_order_margin_details`); quotes and 5m/daily candles use `yahoo_fallback` (`.NS`/`.BO`).

## Commands

```powershell
# 1. Start the real-time dashboard (15s live UI + 15s MTM monitor + 3m NIFTY 500 scanner)
python app.py --open
# Dashboard URL: http://127.0.0.1:8765

# 2. Run one paper-trading cycle (monitor stops/-5%/+10%/15:15 IST + enter forming setups)
python paper_engine.py tick

# 3. Monitor open paper trades only (live MTM & exits)
python paper_engine.py monitor

# 4. Inspect full paper equity, open/closed trades, statutory charges & learned weights
python paper_engine.py status

# 5. Generate daily Markdown + inline-CSS HTML P&L statement (data/reports/pnl_YYYY-MM-DD.*)
python paper_engine.py eod-report
# At 15:15+ IST end-of-day (closes any open paper positions & increments the 30-session counter):
python paper_engine.py eod-report --finalize
```

## Daily Email Delivery (Gmail CLI)

After running `python paper_engine.py eod-report --finalize`, send the generated HTML report (`data/reports/pnl_YYYY-MM-DD.html`) using the installed `gmail` CLI:

```powershell
# Interactive session (after user confirmation):
gmail mutate send --to "<user-email>" --subject "Groww Paper P&L Statement - <YYYY-MM-DD> (Session <N>/30)" --html --body-file "data\reports\pnl_<YYYY-MM-DD>.html"

# Unattended scheduled run (AGY_UNATTENDED blocks direct send -> save ready HTML draft):
gmail mutate create-draft --to "<user-email>" --subject "Groww Paper P&L Statement - <YYYY-MM-DD> (Session <N>/30)" --html --body-file "data\reports\pnl_<YYYY-MM-DD>.html"
```

## Runtime State Files (Git-Ignored)

- `data/paper_ledger.json` — ₹10,000 paper cash, open/closed trades, session counter (`1..30`)
- `data/learning_state.json` — Adaptive stock-selection weights, bucket win-rates, and trade lessons
- `data/picks_latest.json` — Latest NIFTY 500 MIS-leveraged scan snapshot
- `data/reports/pnl_YYYY-MM-DD.{md,html}` — Daily itemized P&L and real-money charges statements
