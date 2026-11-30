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
    "options_policy": {
        "breakeven_trigger_roi_pct": 5.0,   # Bounded [4.0, 8.0]
        "trail_giveback_pct": 2.5,          # Bounded [1.8, 5.0] once peak_roi >= 10%
        "peak_exit_min_roi_pct": 6.0,       # Bounded [5.0, 9.0]
        "peak_exit_giveback_pct": 3.0,      # Bounded [2.0, 5.5]
    },
    "stats": {
        "total_audited": 0,
        "premature_exits": 0,
        "good_exits_loss_avoided": 0,
        "neutral_exits": 0,
        "by_reason": {},
    },
}


def load_options_exit_policy() -> Dict[str, Any]:
    pol = load_exit_policy()
    opt_p = dict(DEFAULT_EXIT_POLICY["options_policy"])
    opt_p.update(pol.get("options_policy") or {})
    return opt_p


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


def audit_option_exits_for_date(date_str: Optional[str] = None) -> Dict[str, Any]:
    """Post-exit counterfactual audit for NIFTY CE/PE option trades using NIFTY 5m spot follow-through."""
    import urllib.parse
    import urllib.request
    import datetime as dt
    from groww_client import IST

    d = date_str or now_ist().strftime("%Y-%m-%d")
    opt_path = DATA_DIR / "options_ledger.json"
    if not opt_path.exists():
        return {"date": d, "audited": [], "lessons": []}

    ol = json.loads(opt_path.read_text(encoding="utf-8"))
    day_closed = [t for t in ol.get("closed_trades", []) if t.get("date") == d and t.get("exit_hhmm", "15:15") < "15:10"]
    if not day_closed:
        return {"date": d, "audited": [], "lessons": []}

    # Fetch NIFTY 5m intraday bars for date `d`
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote('^NSEI')}?interval=5m&range=5d&includePrePost=false"
    raw = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=12).read().decode())
    res = raw["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    spot_bars = []
    for ts, h, l, c in zip(res.get("timestamp") or [], q.get("high") or [], q.get("low") or [], q.get("close") or []):
        if c is None:
            continue
        t = dt.datetime.fromtimestamp(ts, tz=IST)
        if t.strftime("%Y-%m-%d") == d and "09:15" <= t.strftime("%H:%M") <= "15:15":
            spot_bars.append({"hhmm": t.strftime("%H:%M"), "high": float(h or c), "low": float(l or c), "close": float(c)})

    if not spot_bars:
        return {"date": d, "audited": [], "lessons": []}

    policy = load_exit_policy()
    opt_pol = dict(DEFAULT_EXIT_POLICY["options_policy"])
    opt_pol.update(policy.get("options_policy") or {})
    existing_log = json.loads(EXIT_AUDIT_PATH.read_text(encoding="utf-8")) if EXIT_AUDIT_PATH.exists() else []
    already_ids = {row["trade_id"] for row in existing_log}

    audits = []
    lessons = []
    premature_cnt = good_cnt = neutral_cnt = 0

    for tr in day_closed:
        if tr["id"] in already_ids:
            continue
        ex_hh = tr["exit_hhmm"]
        is_ce = tr.get("option_type", "CE") == "CE"
        delta = 0.52 if tr.get("moneyness") == "ATM" else 0.35
        qty = int(tr["quantity"])
        ex_px = float(tr["exit_price"])
        reason = tr.get("exit_reason", "EXIT")

        # Find spot at exit bar and all bars after exit up to 15:15 IST
        at_or_before = [b for b in spot_bars if b["hhmm"] <= ex_hh]
        after = [b for b in spot_bars if b["hhmm"] > ex_hh]
        if not at_or_before or not after:
            continue

        spot_at_exit = at_or_before[-1]["close"]
        spot_max = max(b["high"] for b in after)
        spot_min = min(b["low"] for b in after)
        spot_1515 = after[-1]["close"]

        if is_ce:
            fav_spot_pts = max(0.0, spot_max - spot_at_exit)
            adv_spot_pts = max(0.0, spot_at_exit - spot_min)
            end_spot_diff = spot_1515 - spot_at_exit
        else:
            fav_spot_pts = max(0.0, spot_at_exit - spot_min)
            adv_spot_pts = max(0.0, spot_max - spot_at_exit)
            end_spot_diff = spot_at_exit - spot_1515

        est_missed_opt_pts = round(fav_spot_pts * delta, 2)
        est_avoided_opt_pts = round(adv_spot_pts * delta, 2)
        est_missed_inr = round(est_missed_opt_pts * qty, 2)
        est_avoided_inr = round(est_avoided_opt_pts * qty, 2)

        if fav_spot_pts >= 35.0 and end_spot_diff > 10.0:
            outcome = "PREMATURE_EXIT"
            premature_cnt += 1
            policy["stats"]["premature_exits"] += 1
            if reason in ("TRAILING_BE_STOP", "TRAILING_STOP"):
                opt_pol["breakeven_trigger_roi_pct"] = round(min(8.0, float(opt_pol["breakeven_trigger_roi_pct"]) + 0.5), 2)
            elif reason == "TRAILING_PROFIT_10PCT+":
                opt_pol["trail_giveback_pct"] = round(min(5.0, float(opt_pol["trail_giveback_pct"]) + 0.4), 2)
            elif reason == "OPTIMAL_PEAK_EXIT":
                opt_pol["peak_exit_giveback_pct"] = round(min(5.5, float(opt_pol["peak_exit_giveback_pct"]) + 0.4), 2)
                opt_pol["peak_exit_min_roi_pct"] = round(min(9.0, float(opt_pol["peak_exit_min_roi_pct"]) + 0.4), 2)
            note = f"NIFTY moved +{fav_spot_pts:.1f} pts favorably after exit (est. +₹{est_missed_inr:.0f} missed on {tr['contract']})"
        elif adv_spot_pts >= 25.0 or end_spot_diff <= -10.0:
            outcome = "GOOD_EXIT_LOSS_AVOIDED"
            good_cnt += 1
            policy["stats"]["good_exits_loss_avoided"] += 1
            if reason == "TRAILING_PROFIT_10PCT+":
                opt_pol["trail_giveback_pct"] = round(max(1.8, float(opt_pol["trail_giveback_pct"]) - 0.2), 2)
            elif reason == "OPTIMAL_PEAK_EXIT":
                opt_pol["peak_exit_giveback_pct"] = round(max(2.0, float(opt_pol["peak_exit_giveback_pct"]) - 0.2), 2)
            note = f"NIFTY dropped -{adv_spot_pts:.1f} pts after exit (est. ₹{est_avoided_inr:.0f} loss avoided on {tr['contract']})"
        else:
            outcome = "NEUTRAL_EXIT"
            neutral_cnt += 1
            policy["stats"]["neutral_exits"] += 1
            note = f"NIFTY drifted {end_spot_diff:+.1f} pts into 15:15 close"

        policy["stats"]["total_audited"] += 1
        row = {
            "trade_id": tr["id"],
            "date": d,
            "asset_class": "OPTIONS_FNO",
            "contract": tr["contract"],
            "exit_hhmm": ex_hh,
            "exit_price": ex_px,
            "net_pnl_inr": tr["net_pnl_inr"],
            "exit_reason": reason,
            "spot_at_exit": round(spot_at_exit, 2),
            "spot_1515": round(spot_1515, 2),
            "fav_spot_pts": round(fav_spot_pts, 1),
            "adv_spot_pts": round(adv_spot_pts, 1),
            "est_missed_inr": est_missed_inr,
            "est_avoided_inr": est_avoided_inr,
            "outcome": outcome,
            "note": note,
        }
        audits.append(row)
        existing_log.insert(0, row)

    policy["options_policy"] = opt_pol
    policy["updated_at_ist"] = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
    save_exit_policy(policy)
    EXIT_AUDIT_PATH.write_text(json.dumps(existing_log[:300], indent=2), encoding="utf-8")

    if premature_cnt > good_cnt:
        summary_lesson = (
            f"[OPTIONS POST-EXIT {d}] {premature_cnt} premature vs {good_cnt} good exits: NIFTY trended higher into 15:15 IST — "
            f"letting +10%+ trailing profit floor breathe instead of hard-capping/tight trailing captures bigger trend moves."
        )
    else:
        summary_lesson = (
            f"[OPTIONS POST-EXIT {d}] {good_cnt} good exits (loss avoided) vs {premature_cnt} premature exits: "
            f"protective -5% / trailing stops prevented drawdown during intraday pullbacks."
        )
    lessons.append(summary_lesson)
    ol.setdefault("lessons", []).insert(0, summary_lesson)
    ol["lessons"] = ol["lessons"][:30]
    opt_path.write_text(json.dumps(ol, indent=2), encoding="utf-8")

    return {
        "date": d,
        "summary": {"audited": len(audits), "premature": premature_cnt, "good_loss_avoided": good_cnt, "neutral": neutral_cnt},
        "lesson": summary_lesson,
        "audits": audits,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="End-of-Day Post-Exit Counterfactual Audit")
    p.add_argument("--date", help="Date YYYY-MM-DD (default today IST)")
    p.add_argument("--options", action="store_true", help="Run post-exit audit on Options Lab trades")
    args = p.parse_args()
    if args.options:
        print(json.dumps(audit_option_exits_for_date(args.date), indent=2))
    else:
        print(json.dumps(audit_exits_for_date(args.date), indent=2))
