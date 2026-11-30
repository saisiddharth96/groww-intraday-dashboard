---
name: groww-scanner
description: >-
  NSE/BSE Chart Scanner for Groww (Indian markets, IST, INR). Scans NIFTY 50,
  custom NSE/BSE symbols, or your Groww demat holdings for 15-minute opening-range
  breakouts (09:15-09:30 IST) and daily setups (20-day breakouts, reclaimed
  20-DMA, oversold bounces), then writes trader_in/watchlist.json for groww-plan.
  Use when the user asks to "scan NSE", "find Indian stock setups", "scan NIFTY
  for breakouts", "opening range breakout on NSE", "check my Groww holdings for
  setups", or at the start of the Indian trading session (09:15-15:30 IST).
---

# groww-scanner (NSE / BSE)

Scans Indian equities on NSE/BSE in IST (`Asia/Kolkata`) using Groww market data (with automatic free Yahoo Finance `.NS`/`.BO` fallback).

`${SKILL_DIR}` is the folder containing this `SKILL.md`.

## Commands

```powershell
# Intraday Opening-Range Breakout (09:15-09:30 IST) across NIFTY 50 (default top 25)
python "${SKILL_DIR}\scanner.py" orb --write

# Scan full NIFTY 50 or specific symbols
python "${SKILL_DIR}\scanner.py" orb --limit 50 --write
python "${SKILL_DIR}\scanner.py" orb --symbols RELIANCE,TCS,SBIN,INFY,HDFCBANK --write

# Pre-market / EOD daily setup scan (20-day breakout, reclaimed 20-DMA, oversold bounce)
python "${SKILL_DIR}\scanner.py" daily --limit 30 --write

# Scan your live Groww demat holdings
python "${SKILL_DIR}\scanner.py" daily --holdings --write
```

## Outputs
- Writes `trader_in/watchlist.json` with INR prices, IST timestamps, and setup tags.
- Hand off the user's chosen symbol to `groww-plan` (`entry` -> `exit` -> `timemachine` -> `size`), then `groww-broker` (`risk` -> `show` -> `approve`).

## Market Hours (IST)
- NSE/BSE cash session: **09:15 – 15:30 IST**
- Default opening range: **09:15 – 09:30 IST** (first three 5-minute candles)
- Recommended intraday flat-by cutoff: **15:15 IST** (Groww MIS auto-square-off runs around 15:15–15:20 IST)
