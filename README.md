# Groww Intraday MIS Desk (NSE / BSE)

A local real-time trading dashboard, **₹10,000 30-session paper-trading learner**, and **Antigravity plugin + MCP server** built for Indian equities (**NSE / BSE**, **IST**, **₹ INR**) on the [Groww Trade API](https://groww.in/trade-api).

> **Disclaimer:** Informational and educational tooling only — not financial advice. Paper trading / dry-run mode is enabled by default and this app never auto-places live broker orders.

---

## Features

- **Top-500 NSE/BSE Same-Day MIS Scanner:** Scans all 495 NIFTY 500 equities on 5-minute intraday and daily charts, checks **live Groww MIS margin & leverage per stock** (`get_order_margin_details`), and runs Monte Carlo Time Machine replays through `15:15 IST`.
- **Real-Time ₹10,000 Paper Trading & 30-Session Learner:** Continuously scans for forming intraday setups during `09:30–14:45 IST`, monitors live MTM every 15 seconds, enforces **-5% max loss / +10% max profit** per trade on deployed MIS margin, trails stops to breakeven at `+1R`, and exits all positions same day by **`15:15 IST`** (never overnight).
- **Exact Real-Money Indian Equity Intraday Charges:** Models Groww brokerage (`min(₹20, max(₹5, 0.05%))` per leg), STT (`0.025%` sell), NSE transaction charges (`0.00297%`), SEBI (`₹10/Cr`), NSE IPFT (`₹10/Cr`), stamp duty (`0.003%` buy), and `18%` GST on every paper trade and daily HTML/Markdown P&L statement.
- **Bundled Antigravity Plugin (`groww-trader-plugin/`):** Includes a 13-tool local stdio Groww MCP server, safety rules (`AGENTS.md`), and 4 skills (`groww-scanner`, `groww-plan`, `groww-broker`, `groww-paper-desk`).

---

## Quick Start

### 1. Prerequisites
- **Python 3.10+**
- A **Groww Trade API** subscription (recommended: **TOTP API Key + TOTP Secret** from Groww → Settings → Trading APIs so daily 6:00 AM IST token refreshes happen automatically without manual portal approvals)

### 2. Clone & Install Dependencies
```bash
git clone https://github.com/saisiddharth96/groww-intraday-dashboard.git
cd groww-intraday-dashboard
pip install growwapi pyotp
```

### 3. Configure Groww Credentials (Environment Variables Only)
Never hardcode API keys or commit them to Git. Set them in your local environment:

- **Option A — Windows helper (hidden input, recommended):**
  Double-click `switch_to_totp.bat` (or run `groww-trader-plugin\scripts\rotate_keys.ps1`) and choose:
  - `[2]` **TOTP Token + TOTP Secret** (hands-free daily auto-auth, recommended), or
  - `[1]` **API Key + API Secret** (requires daily approval in the Groww portal).

- **Option B — macOS / Linux / manual environment variables:**
  ```bash
  # Recommended (hands-free TOTP flow)
  export GROWW_AUTH_MODE="totp"
  export GROWW_TOTP_TOKEN="your_totp_token"
  export GROWW_TOTP_SECRET="your_base32_totp_secret"

  # Or standard API Key + Secret flow
  # export GROWW_API_KEY="your_api_key"
  # export GROWW_API_SECRET="your_api_secret"
  ```

### 4. Launch the Real-Time Dashboard
```bash
python app.py --open
```
*(On Windows, you can also double-click `start_dashboard.bat`.)*

Open **`http://127.0.0.1:8765`** in your browser.
- Change port if needed via `GROWW_DASHBOARD_PORT=8766 python app.py`.

### 5. Paper Trading CLI (Optional)
```bash
python paper_engine.py tick                 # Monitor active trades + enter forming setups
python paper_engine.py status               # View paper equity, charges & learned weights
python paper_engine.py eod-report           # Generate Markdown + HTML P&L report in data/reports/
python paper_engine.py eod-report --finalize # Close open paper trades & advance 30-session counter
```

---

## Optional: Install the Antigravity Plugin

To expose the 13 Groww MCP tools and 4 skills (`groww-scanner`, `groww-plan`, `groww-broker`, `groww-paper-desk`) inside Antigravity:

1. Copy `groww-trader-plugin/` into your global plugins folder:
   - **Windows:** `%USERPROFILE%\.gemini\config\plugins\groww-trader`
   - **macOS / Linux:** `~/.gemini/config/plugins/groww-trader`
2. In `mcp_config.json`, replace `<USER_HOME>` with your actual home directory path so it points to `server/groww_mcp_server.py`.
3. Restart Antigravity — the plugin and its MCP server load automatically.

---

## Safety & Market Conventions
- **Read-only / Paper-first:** Live order placement in the MCP server is disabled by default (`GROWW_ENABLE_LIVE_ORDERS=false`). The dashboard only prepares risk-checked tickets (`trader_in/orders.json`) and never submits live orders automatically.
- **Data transparency:** Account cash, holdings, and exact MIS leverage per stock come from **`groww_live`**; quotes and 5m/daily candles automatically fall back to free Yahoo Finance (`.NS`/`.BO`) when Groww Market Data API is not enabled.
- **MIS auto-square-off:** NSE/BSE cash hours are `09:15–15:30 IST`. All intraday MIS paper trades exit by **`15:15 IST`** (before Groww's `15:15–15:20 IST` auto-square-off window).
