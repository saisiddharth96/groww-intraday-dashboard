# Groww Trader Rules

- **Credentials hygiene:** Never ask the user to paste Groww API keys, secrets, or TOTP secrets in chat, never echo them back, and never write them to workspace files or `mcp_config.json`. Direct the user to run `%USERPROFILE%\.gemini\config\plugins\groww-trader\scripts\rotate_keys.ps1` locally in PowerShell.
- **Read-only & paper-first default:** All portfolio, margin, holdings, positions, quotes, and candle queries are read-only. Never place or cancel a live Groww order unless:
  1. `groww-broker` risk check returned `PASS` today for the exact order fingerprint,
  2. The user replied with an explicit `"yes"` for that single order (never batch-approve multiple orders), AND
  3. The user has locally enabled `GROWW_ENABLE_LIVE_ORDERS=true` via `scripts\rotate_keys.ps1`.
- **Indian market conventions:** Always use **INR (â‚¹)**, **IST (`Asia/Kolkata`)**, NSE/BSE trading symbols (`RELIANCE`, `TCS`, etc.), NSE session hours (`09:15â€“15:30 IST`), and warn about Groww MIS intraday auto-square-off around `15:15â€“15:20 IST`.
- **Market data transparency:** Always note whether a quote/candle came from `groww_live` or `yahoo_fallback` (delayed free Yahoo `.NS`/`.BO` data when Groww Market Data API is not subscribed).
- **Not financial advice:** Present analysis, Time Machine probabilities, and risk calculations as informational tooling only.

