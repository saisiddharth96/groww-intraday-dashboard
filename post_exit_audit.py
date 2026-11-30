"""End-of-Day Post-Exit Counterfactual Audit & Exit-Policy Learner.

After market close (15:20+ IST), inspects every trade exited before 15:15 IST and checks
what the price actually did from `exit_hhmm` to `15:15 IST`:

  Outcome 1 — PREMATURE_EXIT (price moved further in our favor after exit):
    Logs missed profit (₹ & %) and adapts `data/exit_policy.json` to reduce premature shakeouts
    (e.g., widening trail_giveback_pct, raising breakeven_trigger_roi, or requiring more
    confirmation bars for OPTIMAL_MOMENTUM_EXIT) — while NEVER relaxing the hard -5% loss cap.

  Outcome 2 — GOOD_EXIT_LOSS_AVOIDED (price dropped further after exit):
    Logs avoided loss (₹ & %) and reinforces the exit trigger that protected capital.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

EXIT_POLICY_PATH = DATA_DIR / "exit_policy.json"
EXIT_AUDIT_PATH = DATA_DIR / "post_exit_audit_log.json"

LOCAL_PLUGIN_SERVER = ROOT / "groww-trader-plugin" / "server"
PLUGIN_SERVER = Path(os.path.expanduser("~")) / ".gemini" / "config" / "plugins" / "groww-trader" / "server"
for _srv in (PLUGIN_SERVER, LOCAL_PLUGIN_SERVER):
    if _srv.exists() and str(_srv) not in sys.path:
        sys.path.insert(0, str(_srv))

from groww_client import GrowwSession, now_ist

DEFAULT_EXIT_POLICY: Dict[str, Any] = {
    "updated_at_ist": None,
    "breakeven_trigger_roi_pct": 5.0,   # Bounded [4.0, 7.5]
    "trail_giveback_pct": 2.5,          # Bounded [1.8, 4.5] once peak_roi >= 10%
    "ema_exit_min_roi_pct": 4.0,        # Bounded [3.0, 7.0]
    "ema_confirm_bars": 2,              # Bounded [2, 4]
    "peak_exit_giveback_pct": 3.0,      # Bounded [2.0, 5.0]
    "stats": {
        "total_audited": 0,
        "premature_exits": 0,
        "good_exits_loss_avoided": 0,
        "neutral_exits": 0,
        "by_reason": {},
    },
}


def load_exit_policy() -> Dict[str, Any]:
    if EXIT_POLICY_PATH.exists():
        try:
            d = json.loads(EXIT_POLICY_PATH.read_text(encoding="utf-8"))
            merged = dict(DEFAULT_EXIT_POLICY)
            merged.update(d)
            return merged
        except Exception:
            pass
    d = dict(DEFAULT_EXIT_POLICY)
    d["updated_at_ist"] = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
    save_exit_policy(d)
    return d


def save_exit_policy(policy: Dict[str, Any]) -> None:
    EXIT_POLICY_PATH.write_text(json.dumps(policy, indent=2), encoding="utf-8")


def audit_exits_for_date(date_str: Optional[str] = None, session: Optional[GrowwSession] = None) -> Dict[str, Any]:
    """Audit all pre-15:15 closed equity paper trades for `date_str` and adapt exit_policy.json."""
    sess = session or GrowwSession()
    d = date_str or now_ist().strftime("%Y-%m-%d")
    ledger_path = DATA_DIR / "paper_ledger.json"
    learn_path = DATA_DIR / "learning_state.json"

    if not ledger_path.exists():
        return {"date": d, "audited": [], "lessons": []}

    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    policy = load_exit_policy()
    existing_log = json.loads(EXIT_AUDIT_PATH.read_text(encoding="utf-8")) if EXIT_AUDIT_PATH.exists() else []
    already_ids = {row["trade_id"] for row in existing_log}

    day_closed = [
        t for t in ledger.get("closed_trades", [])
        if t.get("date") == d and t.get("exit_hhmm", "15:15") < "15:10"
    ]

    new_audits: List[Dict[str, Any]] = []
    lessons: List[str] = []

    for tr in day_closed:
        tid = tr.get("id", f"{d}-{tr['symbol']}-{tr.get('exit_hhmm')}")
        if tid in already_ids:
            continue

        sym = tr["symbol"]
        exch = tr.get("exchange", "NSE")
        is_short = tr.get("side", "BUY").upper() == "SELL"
        exit_px = float(tr["exit_price"])
        exit_hhmm = tr.get("exit_hhmm", "15:15")
        qty = int(tr["quantity"])
        reason = tr.get("exit_reason", "EXIT")

        try:
            candles = sess.get_candles_with_fallback(sym, exchange=exch, interval="5m", range_str="5d")
            bars = [
                b for b in (candles.get("bars") or [])
                if b["date"] == d and exit_hhmm < b["hhmm"] <= "15:15"
            ]
        except Exception:
            bars = []

        if not bars:
            continue

        close_1515 = float(bars[-1]["close"])
        max_high = max(float(b["high"]) for b in bars)
        min_low = min(float(b["low"]) for b in bars)

        if is_short:
            favorable_px = min_low
            adverse_px = max_high
            fav_move_pct = round(((exit_px - favorable_px) / exit_px) * 100.0, 2)
            adv_move_pct = round(((adverse_px - exit_px) / exit_px) * 100.0, 2)
            close_diff_inr = round((exit_px - close_1515) * qty, 2)
            missed_profit_inr = round(max(0.0, (exit_px - favorable_px) * qty), 2)
            avoided_loss_inr = round(max(0.0, (adverse_px - exit_px) * qty), 2)
        else:
            favorable_px = max_high
            adverse_px = min_low
            fav_move_pct = round(((favorable_px - exit_px) / exit_px) * 100.0, 2)
            adv_move_pct = round(((exit_px - adverse_px) / exit_px) * 100.0, 2)
            close_diff_inr = round((close_1515 - exit_px) * qty, 2)
            missed_profit_inr = round(max(0.0, (favorable_px - exit_px) * qty), 2)
            avoided_loss_inr = round(max(0.0, (exit_px - adverse_px) * qty), 2)

        # Classify Outcome 1 (Premature Exit) vs Outcome 2 (Good Exit — Avoided Loss)
        if fav_move_pct >= 0.60 and close_diff_inr > 0:
            outcome = "PREMATURE_EXIT"
            policy["stats"]["premature_exits"] += 1
            # Adapt exit policy conservatively based on which exit trigger fired too early
            if reason == "OPTIMAL_MOMENTUM_EXIT":
                policy["ema_confirm_bars"] = min(4, int(policy["ema_confirm_bars"]) + 1)
                policy["ema_exit_min_roi_pct"] = round(min(7.0, float(policy["ema_exit_min_roi_pct"]) + 0.5), 2)
                action_note = f"Increased ema_confirm_bars→{policy['ema_confirm_bars']}, ema_exit_min_roi→{policy['ema_exit_min_roi_pct']}%"
            elif reason == "TRAILING_PROFIT_10PCT+":
                policy["trail_giveback_pct"] = round(min(4.5, float(policy["trail_giveback_pct"]) + 0.4), 2)
                action_note = f"Widened trail_giveback_pct→{policy['trail_giveback_pct']}% to let +10%+ runners breathe"
            elif reason in ("TRAILING_BE_STOP", "TRAILING_STOP"):
                policy["breakeven_trigger_roi_pct"] = round(min(7.5, float(policy["breakeven_trigger_roi_pct"]) + 0.5), 2)
                action_note = f"Raised breakeven_trigger_roi→{policy['breakeven_trigger_roi_pct']}% to avoid early breakeven shakeout"
            elif reason == "OPTIMAL_PEAK_EXIT":
                policy["peak_exit_giveback_pct"] = round(min(5.0, float(policy["peak_exit_giveback_pct"]) + 0.4), 2)
                action_note = f"Widened peak_exit_giveback_pct→{policy['peak_exit_giveback_pct']}%"
            else:
                action_note = f"Hard -5% stop preserved; entry timing on {sym} needs review (moved +{fav_move_pct}% after stop)"
            lesson = (
                f"[POST-EXIT REGRET {d}] {sym} exited @ ₹{exit_px:.2f} ({exit_hhmm} IST, {reason}) then moved "
                f"+{fav_move_pct}% to ₹{favorable_px:.2f} (15:15 close ₹{close_1515:.2f}, missed up to ₹{missed_profit_inr:.2f}). "
                f"Learned: {action_note}."
            )
        elif adv_move_pct >= 0.35 or close_diff_inr <= 0:
            outcome = "GOOD_EXIT_LOSS_AVOIDED"
            policy["stats"]["good_exits_loss_avoided"] += 1
            # Reinforce protective exit rule (slight tightening toward responsive defaults)
            if reason == "OPTIMAL_MOMENTUM_EXIT":
                policy["ema_exit_min_roi_pct"] = round(max(3.0, float(policy["ema_exit_min_roi_pct"]) - 0.2), 2)
            elif reason == "TRAILING_PROFIT_10PCT+":
                policy["trail_giveback_pct"] = round(max(1.8, float(policy["trail_giveback_pct"]) - 0.2), 2)
            action_note = f"Validated {reason} — protected against -{adv_move_pct}% post-exit drop (avoided up to ₹{avoided_loss_inr:.2f} extra loss)"
            lesson = (
                f"[POST-EXIT VALIDATED {d}] {sym} exited @ ₹{exit_px:.2f} ({exit_hhmm} IST, {reason}) and subsequently dropped "
                f"-{adv_move_pct}% to ₹{adverse_px:.2f} (15:15 close ₹{close_1515:.2f}). Learned: {action_note}."
            )
        else:
            outcome = "NEUTRAL_EXIT"
            policy["stats"]["neutral_exits"] += 1
            action_note = "Flat post-exit drift; exit timing was reasonable"
            lesson = f"[POST-EXIT NEUTRAL {d}] {sym} exited @ ₹{exit_px:.2f} ({exit_hhmm} IST, {reason}); closed 15:15 @ ₹{close_1515:.2f}."

        policy["stats"]["total_audited"] += 1
        br = policy["stats"]["by_reason"].setdefault(reason, {"premature": 0, "good": 0, "neutral": 0})
        if outcome == "PREMATURE_EXIT":
            br["premature"] += 1
        elif outcome == "GOOD_EXIT_LOSS_AVOIDED":
            br["good"] += 1
        else:
            br["neutral"] += 1

        row = {
            "trade_id": tid,
            "date": d,
            "symbol": sym,
            "side": tr.get("side", "BUY"),
            "exit_hhmm": exit_hhmm,
            "exit_price": exit_px,
            "exit_reason": reason,
            "post_exit_best_px": round(favorable_px, 2),
            "post_exit_worst_px": round(adverse_px, 2),
            "close_1515_px": round(close_1515, 2),
            "fav_move_pct": fav_move_pct,
            "adv_move_pct": adv_move_pct,
            "missed_profit_inr": missed_profit_inr,
            "avoided_loss_inr": avoided_loss_inr,
            "outcome": outcome,
            "adaptation": action_note,
        }
        new_audits.append(row)
        lessons.append(lesson)
        existing_log.insert(0, row)

    policy["updated_at_ist"] = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
    save_exit_policy(policy)
    EXIT_AUDIT_PATH.write_text(json.dumps(existing_log[:300], indent=2), encoding="utf-8")

    # Append post-exit lessons into learning_state.json
    if lessons and learn_path.exists():
        learn = json.loads(learn_path.read_text(encoding="utf-8"))
        for ls in reversed(lessons):
            learn.setdefault("lessons", []).insert(0, ls)
        learn["lessons"] = learn["lessons"][:40]
        learn_path.write_text(json.dumps(learn, indent=2), encoding="utf-8")

    return {
        "date": d,
        "newly_audited": new_audits,
        "all_today_audits": [r for r in existing_log if r.get("date") == d],
        "exit_policy": policy,
        "lessons": lessons,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="End-of-Day Post-Exit Counterfactual Audit")
    p.add_argument("--date", help="Date YYYY-MM-DD (default today IST)")
    args = p.parse_args()
    print(json.dumps(audit_exits_for_date(args.date), indent=2))
