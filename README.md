# Groww Intraday MIS Desk (NSE / BSE)

A local daily trading dashboard connected to your **Groww Trade API** that scans all **495 NIFTY 500** stocks (NSE/BSE) for **same-day MIS intraday setups**, verifies exact **Groww MIS leverage per stock** (`get_order_margin_details`), runs **Time Machine replays to 15:15 IST**, and prepares risk-checked INR order tickets.

## Quick Start
Double-click `start_dashboard.bat` or run:
```powershell
cd "c:\Users\saisi\Desktop\Sid Projects\groww-intraday-dashboard"
python app.py --open
```
Then open `http://127.0.0.1:8765`.

## Safety & Rules
- **Read-only / Paper-first:** The dashboard never auto-places live orders. Clicking **Run Risk Check & Prepare Ticket** writes `trader_in/orders.json` and `trader_in/state/risk.json` for review and explicit confirmation.
- **Same-day MIS discipline:** New entries are gated to `09:30–14:45 IST` with a live countdown to `15:15 IST` (before Groww's `15:15–15:20 IST` MIS auto-square-off).
- **Credentials:** Reads `GROWW_API_KEY`/`GROWW_API_SECRET` (or `GROWW_TOTP_TOKEN`/`GROWW_TOTP_SECRET`) from your Windows User environment variables — no keys are stored in this project.
