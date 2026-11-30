---
name: groww-broker
description: >-
  Groww Risk Manager & Order Executor for NSE/BSE (INR, IST). Checks proposed
  orders in trader_in/orders.json against ₹ per-trade loss limits, daily loss
  limits, NSE entry hours (09:30-14:45 IST), and minimum R:R, then renders
  plain INR order tickets, records explicit user 'yes' approvals, prepares
  pre-15:15 IST MIS square-off tickets, and executes ONLY via the safety-gated
  groww_place_order MCP tool (dry-run/paper by default). Use when the user asks
  to "check Groww risk", "show Groww ticket", "place Groww order", "square off
  positions", or "flatten before 15:15 IST".
---

# groww-broker (Risk Gate + Approval + Execution)

Three mandatory gates before ANY order can reach Groww:
1. **Risk PASS today** (`broker.py risk`) matched by SHA-256 fingerprint.
2. **Explicit `"yes"`** from the user for that single order (`broker.py approve`).
3. **Live flag enabled locally** (`GROWW_ENABLE_LIVE_ORDERS=true` via `scripts/rotate_keys.ps1`) + `confirm_live_execution="I_CONFIRM_LIVE_ORDER"` passed to `groww_place_order`. Otherwise `groww_place_order` safely runs in **DRY-RUN / PAPER** mode.

`${SKILL_DIR}` is the folder containing this `SKILL.md`.

## Commands

```powershell
# 1. Run risk check -> trader_in/state/risk.json (PASS or BLOCK)
python "${SKILL_DIR}\broker.py" risk
# For offline/after-hours paper validation:
python "${SKILL_DIR}\broker.py" risk --allow-closed

# 2. Show plain INR ticket & Groww payload
python "${SKILL_DIR}\broker.py" show

# 3. Record user's exact reply ("yes")
python "${SKILL_DIR}\broker.py" approve --index 1 --reply "yes"

# 4. Square off open Groww MIS positions before 15:15 IST
python "${SKILL_DIR}\broker.py" flatten
```

## Key Security & Safety Rules
- Never ask for, read back, or print `GROWW_API_KEY`, `GROWW_API_SECRET`, or `GROWW_TOTP_SECRET` in chat.
- To rotate keys or switch to TOTP / toggle live orders, tell the user to run `scripts\rotate_keys.ps1` locally in PowerShell.
- Groww MIS positions auto-square-off around **15:15–15:20 IST** (with auto-square-off charges), so flatten intraday trades by **15:15 IST**.
