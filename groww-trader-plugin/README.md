# Groww Trader (NSE/BSE) Plugin for Antigravity

Connects Antigravity to the **Groww Trade API** (`growwapi`) with an Indian-market day-trading workflow tailored for **NSE/BSE (`09:15–15:30 IST`, `₹ INR`)**.

## Components
- **MCP Server (`groww-trader`):** 13 tools covering IST market status, profile, margin, holdings (with live/fallback LTP & P&L), positions, orders, GTT/OCO smart orders, instrument lookup, quotes/candles (with automatic Yahoo `.NS`/`.BO` fallback), order margin preview, and safety-gated order execution/cancellation.
- **Skills:**
  - `groww-scanner` — NSE/BSE Opening-Range Breakout (`09:15–09:30 IST`) & daily breakout/bounce scanner (`trader_in/watchlist.json`)
  - `groww-plan` — Entry timer, tick-rounded exit planner, 10,000-replay NSE Time Machine (to `15:15 IST`), and INR position sizer (`trader_in/orders.json`)
  - `groww-broker` — Risk gate (`PASS`/`BLOCK`), plain INR order tickets, explicit approval logging, and pre-`15:15 IST` MIS square-off
- **Local Key Rotation Helper:** `scripts\rotate_keys.ps1` — Rotate `GROWW_API_KEY`/`GROWW_API_SECRET`, switch to auto-TOTP (`GROWW_TOTP_TOKEN`/`GROWW_TOTP_SECRET`), or toggle `GROWW_ENABLE_LIVE_ORDERS` locally without pasting secrets into chat.
