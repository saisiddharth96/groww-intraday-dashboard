---
name: groww-plan
description: >-
  NSE/BSE Trade Planner, Time Machine & INR Position Sizer for Groww. Checks
  intraday 5-minute breakout entries (IST), calculates tick-rounded stop-loss
  and R-multiple targets in ₹ INR, runs 10,000 Monte Carlo replays on the
  stock's last 60 days of NSE 5-minute bars up to 15:15 IST, and sizes whole
  shares to your Groww available cash and max loss per trade in ₹. Writes
  trader_in/orders.json for groww-broker. Never places an order. Use when the
  user asks to "plan a trade on NSE", "check entry for RELIANCE", "set stop and
  target in INR", "run time machine on an Indian stock", or "size this Groww
  trade".
---

# groww-plan (Entry -> Exit -> Time Machine -> INR Sizing)

Plans a long NSE/BSE intraday (MIS) or delivery (CNC) trade end-to-end in INR (₹) and IST (`Asia/Kolkata`).

`${SKILL_DIR}` is the folder containing this `SKILL.md`.

## Workflow

```powershell
# 0. Optional: customize ₹ risk rules (creates trader_in/config.json)
python "${SKILL_DIR}\planner.py" init-config --max-loss 250 --daily-limit 500 --product MIS

# 1. Check opening-range breakout entry on 5-minute NSE bars -> trader_in/entry.json
python "${SKILL_DIR}\planner.py" entry RELIANCE --write

# 2. Compute stop-loss (OR midpoint default) & 2R target -> trader_in/plan.json
python "${SKILL_DIR}\planner.py" exit --write
# Or specify custom entry/stop/target:
python "${SKILL_DIR}\planner.py" exit --symbol RELIANCE --entry 1380 --stop 1368 --r 2 --write

# 3. Run 10,000 Time Machine replays up to 15:15 IST -> trader_in/timemachine.json
python "${SKILL_DIR}\planner.py" timemachine --write

# 4. Size whole shares against live Groww margin + ₹ risk limits -> trader_in/orders.json
python "${SKILL_DIR}\planner.py" size --write
```

## Notes
- Reads your live available cash directly from Groww (`get_available_margin_details`) unless `--capital` or `trader_in/config.json` overrides it.
- Refuses stops at/above entry, targets at/below entry, stops tighter than 0.15%, or trades where 0 whole shares fit your ₹ limits.
- Hands off `trader_in/orders.json` to `groww-broker` for the mandatory risk check and explicit user approval.
