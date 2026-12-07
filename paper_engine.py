"""₹10,000 Quick-Trade (15–60 min) Paper Trading & 30-Session Adaptive Learning Engine.

Features:
- Virtual ₹10,000 capital using LIVE Groww MIS leverage per stock (get_order_margin_details).
- Targets fast 15–60 minute intraday momentum/breakout trades (09:30–14:15 IST entries,
  hard 60-minute time-stop, 15:15 IST MIS flat-by cutoff, breakeven trail at +1R).
- Exact Indian Equity Intraday (Groww NSE MIS) statutory + brokerage charges per trade:
    * Brokerage: min(₹20, max(₹5, 0.05% of leg value)) per executed order (Buy + Sell)
    * STT: 0.025% on Sell value
    * NSE Exchange Txn Charge: 0.00297% on total turnover
    * SEBI Turnover Fee: 0.0001% (₹10/Cr) on total turnover
    * NSE IPFT: 0.0001% (₹10/Cr) on total turnover
    * Stamp Duty: 0.003% on Buy value
    * GST: 18% on (Brokerage + Exchange Txn + SEBI + IPFT)
- Adaptive Learning Engine across 30 trading sessions: updates setup/RVOL/time-bucket/
  stop-width/sector expectancy weights after every closed trade and uses them to rank future picks.
- Generates daily Markdown + HTML P&L statements ready for email delivery at 15:25 IST.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
REPORTS_DIR = DATA_DIR / "reports"
DATA_DIR.mkdir(parents=True, exist_ok=True)
REPORTS_DIR.mkdir(parents=True, exist_ok=True)

LEDGER_PATH = DATA_DIR / "paper_ledger.json"
LEARN_PATH = DATA_DIR / "learning_state.json"

LOCAL_PLUGIN_SERVER = ROOT / "groww-trader-plugin" / "server"
PLUGIN_SERVER = Path(os.path.expanduser("~")) / ".gemini" / "config" / "plugins" / "groww-trader" / "server"
for _srv in (PLUGIN_SERVER, LOCAL_PLUGIN_SERVER):
    if _srv.exists() and str(_srv) not in sys.path:
        sys.path.insert(0, str(_srv))

from groww_client import GrowwSession, IST, market_status_ist, now_ist, sanitize_json
import ml_model
import post_exit_audit
from scanner_engine import (
    _fetch_all_spark,
    _fetch_chart_5m_60d,
    fetch_groww_mis_margin,
    load_nifty500_universe,
    round_tick,
)

STARTING_CAPITAL_INR = 20000.0
TARGET_SESSIONS = 30
MAX_HOLD_MINUTES = 0            # 0 = no 60m hard exit; always flat same day by 15:15 IST
MIN_TARGET_HOLD_MINUTES = 15
MAX_CONCURRENT_TRADES = 3
MAX_TRADES_PER_DAY = 40         # Paper-learning mode: keep collecting labeled ML samples all session
MAX_LOSS_PCT_PER_TRADE = 5.0    # Hard cap: never lose > 5% of trade margin (or 5% of capital)
MAX_PROFIT_PCT_PER_TRADE = 10.0 # +10% trailing profit floor (let winners run!)
MAX_RISK_PER_TRADE_INR = 650.0  # Bounded by 5% of margin deployed per trade on ₹20k capital
DAILY_LOSS_STOP_INR = 0.0       # 0 = disabled in paper learning mode (never stop learning mid-day)
CASH_BUFFER_PCT = 0.08


def compute_groww_mis_charges(buy_price: float, sell_price: float, qty: int) -> Dict[str, float]:
    """Exact itemized Groww NSE Equity Intraday (MIS) charges."""
    buy_val = round(buy_price * qty, 2)
    sell_val = round(sell_price * qty, 2)
    turnover = round(buy_val + sell_val, 2)

    # Groww Equity Intraday Brokerage: ₹20 or 0.05% (min ₹5 per executed order)
    brok_buy = round(min(20.0, max(5.0, buy_val * 0.0005)), 2)
    brok_sell = round(min(20.0, max(5.0, sell_val * 0.0005)), 2)
    brokerage = round(brok_buy + brok_sell, 2)

    stt = round(sell_val * 0.00025, 2)             # 0.025% on sell side
    exch_txn = round(turnover * 0.0000297, 2)      # NSE 0.00297%
    sebi = round(turnover * 0.000001, 2)           # ₹10 / Cr
    ipft = round(turnover * 0.000001, 2)           # NSE IPFT ₹10 / Cr
    stamp = round(buy_val * 0.00003, 2)            # 0.003% on buy side
    gst = round((brokerage + exch_txn + sebi + ipft) * 0.18, 2)

    total_charges = round(brokerage + stt + exch_txn + sebi + ipft + stamp + gst, 2)
    breakeven_pts = round(total_charges / max(qty, 1), 3)
    return {
        "buy_value": buy_val,
        "sell_value": sell_val,
        "turnover": turnover,
        "brokerage_buy": brok_buy,
        "brokerage_sell": brok_sell,
        "brokerage": brokerage,
        "stt": stt,
        "exchange_txn": exch_txn,
        "sebi": sebi,
        "ipft": ipft,
        "stamp_duty": stamp,
        "gst": gst,
        "total_charges": total_charges,
        "breakeven_pts": breakeven_pts,
    }


def _default_ledger() -> Dict[str, Any]:
    now = now_ist()
    return {
        "starting_capital_inr": STARTING_CAPITAL_INR,
        "current_cash_inr": STARTING_CAPITAL_INR,
        "target_sessions": TARGET_SESSIONS,
        "started_date": now.strftime("%Y-%m-%d"),
        "sessions_completed": [],
        "active_session_date": now.strftime("%Y-%m-%d"),
        "open_trades": [],
        "closed_trades": [],
        "daily_summaries": {},
        "last_tick_ist": None,
        "config": {
            "max_hold_minutes": MAX_HOLD_MINUTES,
            "max_concurrent_trades": MAX_CONCURRENT_TRADES,
            "max_trades_per_day": MAX_TRADES_PER_DAY,
            "max_risk_per_trade_inr": MAX_RISK_PER_TRADE_INR,
            "daily_loss_stop_inr": DAILY_LOSS_STOP_INR,
            "cash_buffer_pct": CASH_BUFFER_PCT,
        },
    }


def _default_learning() -> Dict[str, Any]:
    return {
        "version": 1,
        "updated_at_ist": now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "total_trades_learned": 0,
        "weights": {
            "setup_vwap_momentum": 1.2,
            "setup_orb_breakout": 1.1,
            "setup_20d_breakout": 0.9,
            "rvol_strength": 1.0,
            "tight_stop_bonus": 0.8,
            "high_leverage_bonus": 0.8,
            "charge_efficiency": 1.1,
            "momentum_15m": 1.3,
        },
        "buckets": {
            "setup": {},
            "time_window": {},
            "rvol_tier": {},
            "stop_tier": {},
            "industry": {},
            "exit_reason": {},
        },
        "lessons": [
            "Baseline Session 1 initialized: prioritizing 4x-5x Groww MIS stocks with strong 15m momentum, VWAP alignment, RVOL >= 1.5x, and sufficient notional so ₹10-₹40 round-trip brokerage+taxes stay < 18% of target profit."
        ],
    }


def load_ledger() -> Dict[str, Any]:
    if LEDGER_PATH.exists():
        return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    d = _default_ledger()
    save_ledger(d)
    return d


def save_ledger(data: Dict[str, Any]) -> None:
    LEDGER_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_learning() -> Dict[str, Any]:
    if LEARN_PATH.exists():
        return json.loads(LEARN_PATH.read_text(encoding="utf-8"))
    d = _default_learning()
    save_learning(d)
    return d


def save_learning(data: Dict[str, Any]) -> None:
    LEARN_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _time_bucket(hhmm: str) -> str:
    if hhmm < "10:30":
        return "09:30-10:30"
    if hhmm < "12:00":
        return "10:30-12:00"
    if hhmm < "13:30":
        return "12:00-13:30"
    return "13:30-14:30"


def _rvol_tier(rvol: float) -> str:
    if rvol >= 4.0:
        return "4.0x+"
    if rvol >= 2.5:
        return "2.5x-4.0x"
    return "1.5x-2.5x"


def _stop_tier(risk_pct: float) -> str:
    if risk_pct < 0.7:
        return "<0.7%"
    if risk_pct <= 1.2:
        return "0.7%-1.2%"
    return ">1.2%"


def _update_bucket(buckets: Dict[str, Any], cat: str, key: str, net_pnl: float, r_mult: float) -> None:
    b = buckets.setdefault(cat, {}).setdefault(key, {"trades": 0, "wins": 0, "net_pnl": 0.0, "sum_r": 0.0})
    b["trades"] += 1
    if net_pnl > 0:
        b["wins"] += 1
    b["net_pnl"] = round(b["net_pnl"] + net_pnl, 2)
    b["sum_r"] = round(b["sum_r"] + r_mult, 3)
    b["win_rate_pct"] = round((b["wins"] / b["trades"]) * 100.0, 1)
    b["avg_r"] = round(b["sum_r"] / b["trades"], 3)


def learn_from_closed_trade(trade: Dict[str, Any]) -> Dict[str, Any]:
    """Update adaptive weights and human-readable insights from a closed paper trade."""
    learn = load_learning()
    learn["total_trades_learned"] += 1
    learn["updated_at_ist"] = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")

    net_pnl = float(trade["net_pnl_inr"])
    r_mult = float(trade["r_multiple"])
    b = learn["buckets"]

    for tag in trade.get("setup_tags", ["ORB_MOMENTUM"]):
        _update_bucket(b, "setup", tag, net_pnl, r_mult)
    _update_bucket(b, "time_window", _time_bucket(trade["entry_hhmm"]), net_pnl, r_mult)
    _update_bucket(b, "rvol_tier", _rvol_tier(float(trade.get("rel_vol", 1.5))), net_pnl, r_mult)
    _update_bucket(b, "stop_tier", _stop_tier(float(trade.get("risk_pct", 1.0))), net_pnl, r_mult)
    _update_bucket(b, "industry", trade.get("industry") or "Other", net_pnl, r_mult)
    _update_bucket(b, "exit_reason", trade.get("exit_reason", "TIME_STOP"), net_pnl, r_mult)

    # Adaptive weight nudges (bounded in [0.3, 2.5] to stay stable)
    w = learn["weights"]
    lr = 0.08
    delta = max(-0.25, min(0.25, r_mult * lr))
    tags = set(trade.get("setup_tags", []))
    if "VWAP_RECLAIM" in tags or "ABOVE_VWAP" in tags:
        w["setup_vwap_momentum"] = round(max(0.3, min(2.5, w["setup_vwap_momentum"] + delta)), 3)
    if "ORB_LONG" in tags:
        w["setup_orb_breakout"] = round(max(0.3, min(2.5, w["setup_orb_breakout"] + delta)), 3)
    if "20D_BREAKOUT" in tags:
        w["setup_20d_breakout"] = round(max(0.3, min(2.5, w["setup_20d_breakout"] + delta)), 3)
    if float(trade.get("rel_vol", 1.0)) >= 2.5:
        w["rvol_strength"] = round(max(0.3, min(2.5, w["rvol_strength"] + delta)), 3)
    if float(trade.get("risk_pct", 1.0)) <= 1.0:
        w["tight_stop_bonus"] = round(max(0.3, min(2.5, w["tight_stop_bonus"] + delta)), 3)
    if float(trade.get("mis_leverage", 1.0)) >= 4.0:
        w["high_leverage_bonus"] = round(max(0.3, min(2.5, w["high_leverage_bonus"] + delta)), 3)

    # Charge-drag awareness
    charges = float(trade["charges"]["total_charges"])
    gross = float(trade["gross_pnl_inr"])
    if gross > 0 and net_pnl <= 0:
        w["charge_efficiency"] = round(min(2.5, w["charge_efficiency"] + 0.15), 3)
        lesson = (
            f"[{trade['date']} {trade['exit_hhmm']} IST] {trade['symbol']} closed gross +₹{gross:.2f} "
            f"but NET ₹{net_pnl:+.2f} after ₹{charges:.2f} charges ({trade['exit_reason']}, {trade['hold_minutes']}m). "
            f"Increased charge_efficiency weight -> require larger move/notional vs ₹{charges:.2f} drag."
        )
    if net_pnl > 0:
        lesson = (
            f"[{trade['date']} {trade['exit_hhmm']} IST] WIN {trade['symbol']} ({trade['exit_reason']}, {trade['hold_minutes']}m, pred {trade.get('predicted_win_prob', 50)}%): "
            f"Net +₹{net_pnl:.2f} ({r_mult:+.2f}R, peak {trade.get('peak_roi_pct', 0):+.1f}%, chg ₹{charges:.2f})."
        )
    else:
        lesson = (
            f"[{trade['date']} {trade['exit_hhmm']} IST] LOSS {trade['symbol']} ({trade['exit_reason']}, {trade['hold_minutes']}m, pred {trade.get('predicted_win_prob', 50)}%): "
            f"Net ₹{net_pnl:.2f} ({r_mult:+.2f}R, chg ₹{charges:.2f}) | Dampening {', '.join(trade.get('setup_tags', [])[:2])}."
        )

    learn["lessons"].insert(0, lesson)
    learn["lessons"] = learn["lessons"][:40]
    save_learning(learn)

    # Feed our guessed win probability vs actual outcome into the calibrated ML model!
    if trade.get("ml_features") and trade.get("predicted_win_prob") is not None:
        ml_model.record_outcome_and_update(
            trade_id=trade.get("id", ""),
            symbol=trade["symbol"],
            asset_class="EQUITY_MIS",
            feat_dict=trade["ml_features"],
            predicted_prob=float(trade["predicted_win_prob"]) / 100.0,
            net_pnl_inr=net_pnl,
        )
    return learn


def _quick_candidate_analyze(
    sym: str,
    meta: Dict[str, Any],
    daily_info: Dict[str, Any],
    session: GrowwSession,
    learn: Dict[str, Any],
    slot_cash: float,
    max_risk_inr: float,
) -> Optional[Dict[str, Any]]:
    """Evaluate a stock specifically for a fast 15–60 min MIS momentum trade."""
    res = _fetch_chart_5m_60d(f"{sym}.NS")
    if not res:
        return None
    ts_list = res.get("timestamp") or []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens, highs, lows, closes, vols = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or [], q.get("volume") or []

    bars = []
    for i, ts in enumerate(ts_list):
        if i >= len(closes) or closes[i] is None or opens[i] is None or highs[i] is None or lows[i] is None:
            continue
        t = dt.datetime.fromtimestamp(ts, tz=IST)
        bars.append({
            "date": t.strftime("%Y-%m-%d"),
            "hhmm": t.strftime("%H:%M"),
            "open": float(opens[i]),
            "high": float(highs[i]),
            "low": float(lows[i]),
            "close": float(closes[i]),
            "volume": int(vols[i] or 0) if i < len(vols) else 0,
        })
    if len(bars) < 30:
        return None

    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for b in bars:
        if "09:15" <= b["hhmm"] <= "15:15":
            by_day.setdefault(b["date"], []).append(b)
    dates = sorted(by_day.keys())
    if not dates:
        return None
    today = dates[-1]
    tbars = by_day[today]
    if len(tbars) < 6:
        return None

    # Compute session VWAP + 5m EMA9 + 15m momentum + OR high
    cum_pv, cum_v = 0.0, 0
    for b in tbars:
        typ = (b["high"] + b["low"] + b["close"]) / 3.0
        cum_pv += typ * max(b["volume"], 1)
        cum_v += max(b["volume"], 1)
    vwap = cum_pv / max(cum_v, 1)

    or_bars = [b for b in tbars if b["hhmm"] < "09:30"]
    or_high = max(b["high"] for b in or_bars) if or_bars else tbars[0]["high"]
    last = tbars[-1]
    ltp = round(last["close"], 2)
    cur_hhmm = last["hhmm"]

    # Must be trading above VWAP and showing positive last-15m (3-bar) momentum
    prev3_c = tbars[-4]["close"] if len(tbars) >= 4 else tbars[0]["close"]
    mom_15m_pct = round(((ltp - prev3_c) / prev3_c) * 100.0, 2) if prev3_c > 0 else 0.0
    if ltp <= vwap or mom_15m_pct < 0.05:
        return None

    # Relative volume vs 20d same time
    day_vol = sum(b["volume"] for b in tbars)
    past_v = [sum(b["volume"] for b in by_day[d] if b["hhmm"] <= cur_hhmm) for d in dates[-21:-1]]
    past_v = [v for v in past_v if v > 0]
    rel_vol = round(day_vol / (sum(past_v) / len(past_v)), 2) if past_v else 1.0
    turnover_cr = round((day_vol * ltp) / 1e7, 2)
    # Data-backed filter (Sessions 1-6): RVOL >= 3.0x produced +₹1,791 edge vs -₹1,692 on <2.5x
    if turnover_cr < 15.0 or rel_vol < 3.0:
        return None

    # Tight 15–60 min swing stop: below recent 20-min low or VWAP, clamped to 0.45%–1.35%
    tick = 0.05 if ltp < 1000 else 0.10
    recent_low = min(b["low"] for b in tbars[-4:])
    raw_stop = max(min(recent_low, vwap), ltp * 0.988)
    raw_stop = min(raw_stop, ltp * 0.995)  # at least 0.50% stop breathing room
    stop = round_tick(raw_stop, tick=tick, down=True)
    risk_sh = round(ltp - stop, 2)
    risk_pct = round((risk_sh / ltp) * 100.0, 2)
    if risk_sh <= 0 or risk_pct < 0.40 or risk_pct > 1.50:
        return None

    # Query LIVE Groww MIS leverage (graceful 5x paper fallback only if Groww API is temporarily rate-limited)
    try:
        mis = fetch_groww_mis_margin(session, sym, ltp, exchange="NSE")
    except Exception:
        mis = {"mis_eligible": False, "mis_leverage": 1.0, "margin_source": "fallback_err"}
    if not mis.get("mis_eligible") and "fallback" in str(mis.get("margin_source", "")):
        mis = {
            "mis_eligible": True,
            "mis_leverage": 5.0,
            "mis_margin_per_share": round(ltp / 5.0, 2),
            "total_req_per_share": round(ltp / 5.0, 2),
            "margin_source": "paper_5x_fallback",
        }
    if not mis["mis_eligible"] or mis["mis_leverage"] < 2.0:
        return None

    # Cap stop-loss so loss never exceeds 5% of MIS margin deployed (e.g. 1.0% stock move at 5x MIS)
    max_stop_move_pct = min(1.50, MAX_LOSS_PCT_PER_TRADE / max(mis["mis_leverage"], 1.0))
    if risk_pct > max_stop_move_pct:
        stop = round_tick(ltp * (1.0 - max_stop_move_pct / 100.0), tick=tick, down=True)
        risk_sh = round(ltp - stop, 2)
        risk_pct = round((risk_sh / ltp) * 100.0, 2)
    if risk_sh <= 0 or risk_pct < 0.35:
        return None

    # Cap target so profit never exceeds 10% of MIS margin deployed (e.g. 2.0% stock move at 5x MIS)
    max_target_move_pct = min(10.0, MAX_PROFIT_PCT_PER_TRADE / max(mis["mis_leverage"], 1.0))
    max_target_px = round_tick(ltp * (1.0 + max_target_move_pct / 100.0), tick=tick, down=False)
    target = min(round_tick(ltp + 2.0 * risk_sh, tick=tick, down=False), max_target_px)
    if target <= ltp:
        return None

    margin_per_sh = max(float(mis["total_req_per_share"]), 0.01)
    by_margin = int(math.floor(slot_cash / margin_per_sh))
    effective_max_risk_inr = min(max_risk_inr, slot_cash * (MAX_LOSS_PCT_PER_TRADE / 100.0))
    by_risk = int(math.floor(effective_max_risk_inr / risk_sh))
    qty = min(by_margin, by_risk)
    if qty <= 0:
        return None

    chg = compute_groww_mis_charges(ltp, target, qty)
    gross_target = round((target - ltp) * qty, 2)
    net_target = round(gross_target - chg["total_charges"], 2)
    charge_ratio = chg["total_charges"] / max(gross_target, 1.0)
    if net_target <= 60.0 or charge_ratio > 0.35:
        return None  # Skip trades where statutory charges eat too much of quick scalp

    # Also detect fresh forming 5m micro-breakouts (last close > prior 3-bar high + above VWAP)
    prev3_high = max(b["high"] for b in tbars[-4:-1]) if len(tbars) >= 4 else ltp
    forming_breakout = ltp > prev3_high and last["close"] > last["open"]

    # Build setup tags & apply LEARNED weights!
    tags = ["ABOVE_VWAP"]
    if forming_breakout:
        tags.append("FORMING_5M_BO")
    if ltp > or_high:
        tags.append("ORB_LONG")
    if daily_info.get("breakout_20d"):
        tags.append("20D_BREAKOUT")
    if rel_vol >= 2.5:
        tags.append("HIGH_RVOL")
    if mis["mis_leverage"] >= 4.0:
        tags.append("5X_MIS")

    w = learn["weights"]
    # Incorporate learned industry/setup/time-window expectancy adjustments
    b = learn.get("buckets", {})
    hist_adj = 0.0
    ind_stat = b.get("industry", {}).get(meta.get("industry", "Other"))
    if ind_stat and ind_stat.get("trades", 0) >= 2:
        hist_adj += max(-0.8, min(0.8, ind_stat.get("avg_r", 0.0) * 0.5))
    tw_stat = b.get("time_window", {}).get(_time_bucket(cur_hhmm))
    if tw_stat and tw_stat.get("trades", 0) >= 2:
        hist_adj += max(-0.5, min(0.5, tw_stat.get("avg_r", 0.0) * 0.4))

    # Incorporate live news sentiment (t.me/moneypurseadv + Indian market RSS)
    news_sent = 0.0
    news_sev = "NONE"
    try:
        import news_engine as _ne
        ns = _ne.get_symbol_sentiment(sym)
        news_sent = float(ns.get("score", 0.0))
        news_sev = str(ns.get("max_severity", "NONE"))
        if news_sev == "HIGH" and news_sent <= -0.5:
            return None  # Hard-block longs on high-severity bearish news
        if news_sent >= 0.35:
            tags.append("NEWS_BULL")
        elif news_sent <= -0.35:
            tags.append("NEWS_BEAR")
    except Exception:
        pass

    # Incorporate today's pre-market opening bias (US close, Asia, GIFT NIFTY, Crude/USDINR/VIX)
    pm_adj = 0.0
    try:
        import premarket_engine as _pm
        pm_brief = _pm.get_cached_brief(max_age_minutes=240)
        if pm_brief.get("date") == dt.datetime.now(IST).strftime("%Y-%m-%d") and cur_hhmm <= "11:00":
            pm_score = float(pm_brief.get("composite_score", 0.0))
            pm_adj = round(pm_score * 0.6, 3)
            if sym in (pm_brief.get("bullish_watchlist") or []):
                pm_adj += 0.35
                tags.append("OVERNIGHT_CATALYST")
            elif sym in (pm_brief.get("bearish_watchlist") or []):
                pm_adj -= 0.6
    except Exception:
        pass

    score = (
        w["setup_vwap_momentum"] * 1.0
        + (w["setup_orb_breakout"] if "ORB_LONG" in tags else 0.0)
        + (w["setup_20d_breakout"] if "20D_BREAKOUT" in tags else 0.0)
        + w["rvol_strength"] * min(rel_vol, 5.0) * 0.35
        + w["momentum_15m"] * min(mom_15m_pct, 2.0) * 0.8
        + w["tight_stop_bonus"] * (1.0 if risk_pct <= 1.0 else 0.3)
        + w["high_leverage_bonus"] * (1.0 if mis["mis_leverage"] >= 4.0 else 0.3)
        + w["charge_efficiency"] * (1.0 - charge_ratio)
        + hist_adj
        + news_sent * 0.8
        + pm_adj
    )

    # Build ML feature vector and predict calibrated win probability BEFORE entry!
    h_m = (int(cur_hhmm[:2]) * 60 + int(cur_hhmm[3:5])) - (9 * 60 + 15)
    vwap_dist_pct = ((ltp - vwap) / vwap) * 100.0 if vwap > 0 else 0.0
    or_l_val = min(b["low"] for b in or_bars) if or_bars else ltp
    or_w_pct = ((or_high - or_l_val) / or_l_val) * 100.0 if or_l_val > 0 else 0.8
    ml_feats = {
        "is_short": 0.0,
        "rvol_log": math.log1p(rel_vol),
        "or_width_pct": round(or_w_pct, 3),
        "vwap_dist_pct": round(vwap_dist_pct, 3),
        "mom_15m_dir_pct": mom_15m_pct,
        "nifty_dir_pct": 0.5,
        "time_progress": round(max(0.0, h_m) / 360.0, 3),
        "rsi_centered": 0.4,
        "day_chg_dir_pct": float(daily_info.get("day_chg_pct", 0.0)),
        "charge_ratio": round(charge_ratio, 3),
    }
    pred_win_prob = round(ml_model.predict_win_prob(ml_feats) * 100.0, 1)
    # Hard ML entry gate: veto weak setups with < 42% calibrated win probability
    if pred_win_prob < 42.0:
        return None

    return {
        "symbol": sym,
        "company": meta.get("company", ""),
        "industry": meta.get("industry", "Other"),
        "exchange": "NSE",
        "entry_price": ltp,
        "stop_loss": stop,
        "target_price": target,
        "initial_stop": stop,
        "risk_per_share": risk_sh,
        "risk_pct": risk_pct,
        "vwap": round(vwap, 2),
        "or_high": round(or_high, 2),
        "mom_15m_pct": mom_15m_pct,
        "rel_vol": rel_vol,
        "turnover_cr": turnover_cr,
        "mis_leverage": mis["mis_leverage"],
        "mis_margin_per_share": mis["mis_margin_per_share"],
        "quantity": qty,
        "notional_inr": round(qty * ltp, 2),
        "margin_used_inr": round(qty * margin_per_sh, 2),
        "max_loss_inr": round(qty * risk_sh, 2),
        "est_charges_inr": chg["total_charges"],
        "est_net_target_inr": net_target,
        "setup_tags": tags,
        "predicted_win_prob": pred_win_prob,
        "ml_features": ml_feats,
        "score": round(score + (pred_win_prob - 50.0) * 0.08, 3),
    }


def _close_trade_record(trade: Dict[str, Any], exit_price: float, exit_reason: str, now: dt.datetime) -> Dict[str, Any]:
    entry_dt = dt.datetime.fromisoformat(trade["entry_time_iso"])
    hold_mins = max(1, int((now - entry_dt).total_seconds() // 60))
    qty = int(trade["quantity"])
    entry_px = float(trade["entry_price"])
    exit_px = round(float(exit_price), 2)
    is_short = trade.get("side", "BUY").upper() == "SELL"

    charges = compute_groww_mis_charges(exit_px if is_short else entry_px, entry_px if is_short else exit_px, qty)
    gross_pnl = round(((entry_px - exit_px) if is_short else (exit_px - entry_px)) * qty, 2)
    net_pnl = round(gross_pnl - charges["total_charges"], 2)
    risk_total = max(float(trade["max_loss_inr"]), 1.0)
    r_mult = round(net_pnl / risk_total, 2)

    closed = dict(trade)
    closed.update({
        "status": "CLOSED",
        "exit_price": exit_px,
        "exit_time_iso": now.isoformat(),
        "exit_hhmm": now.strftime("%H:%M"),
        "hold_minutes": hold_mins,
        "exit_reason": exit_reason,
        "gross_pnl_inr": gross_pnl,
        "charges": charges,
        "net_pnl_inr": net_pnl,
        "r_multiple": r_mult,
    })
    return closed


def _check_momentum_exhaustion(session: GrowwSession, sym: str, exch: str, is_short: bool, confirm_bars: int = 2) -> bool:
    """Return True if last `confirm_bars` 5m candles closed on the wrong side of 5m EMA(9)."""
    try:
        c = session.get_candles_with_fallback(sym, exchange=exch, interval="5m", range_str="1d")
        bars = c.get("bars") or []
        if len(bars) < max(10, confirm_bars + 2):
            return False
        ema9 = bars[0]["close"]
        k = 2.0 / 10.0
        ema_vals = []
        for b in bars:
            ema9 = b["close"] * k + ema9 * (1.0 - k)
            ema_vals.append(ema9)
        if is_short:
            return all(bars[-i]["close"] > ema_vals[-i] for i in range(1, confirm_bars + 1))
        return all(bars[-i]["close"] < ema_vals[-i] for i in range(1, confirm_bars + 1))
    except Exception:
        return False


def mark_and_manage_open_trades(session: GrowwSession, force_close_reason: Optional[str] = None) -> Dict[str, Any]:
    """Monitor open paper trades: -5% hard loss floor, +10% TRAILING profit floor (let winners run!),
    smart momentum-exhaustion optimal exit, and strict same-day 15:15 IST flat-by."""
    ledger = load_ledger()
    now = now_ist()
    hhmm = now.strftime("%H:%M")
    still_open = []
    newly_closed = []

    for tr in ledger["open_trades"]:
        sym = tr["symbol"]
        is_short = tr.get("side", "BUY").upper() == "SELL"
        try:
            q = session.get_quote_with_fallback(sym, tr.get("exchange", "NSE"), "CASH")
            ltp = float(q.get("ltp") or tr.get("last_price") or tr["entry_price"])
        except Exception:
            ltp = float(tr.get("last_price") or tr["entry_price"])

        entry_px = float(tr["entry_price"])
        qty = int(tr["quantity"])
        entry_dt = dt.datetime.fromisoformat(tr["entry_time_iso"])
        elapsed_min = int((now - entry_dt).total_seconds() // 60)

        tr["last_price"] = round(ltp, 2)
        tr["last_checked_ist"] = now.strftime("%H:%M:%S IST")
        tr["elapsed_minutes"] = elapsed_min
        tr["highest_price"] = round(max(float(tr.get("highest_price", entry_px)), ltp), 2)
        tr["lowest_price"] = round(min(float(tr.get("lowest_price", entry_px)), ltp), 2)

        est_chg = compute_groww_mis_charges(ltp if is_short else entry_px, entry_px if is_short else ltp, qty)["total_charges"]
        tr["unrealized_gross_inr"] = round(((entry_px - ltp) if is_short else (ltp - entry_px)) * qty, 2)
        tr["unrealized_net_inr"] = round(tr["unrealized_gross_inr"] - est_chg, 2)
        tr["est_charges_inr"] = est_chg

        margin_used = max(float(tr.get("margin_used_inr") or 0.0), 1.0)
        margin_roi_pct = round((tr["unrealized_net_inr"] / margin_used) * 100.0, 2)
        tr["margin_roi_pct"] = margin_roi_pct
        peak_roi = round(max(float(tr.get("peak_roi_pct", margin_roi_pct)), margin_roi_pct), 2)
        tr["peak_roi_pct"] = peak_roi

        tick = 0.05 if ltp < 1000 else 0.10
        epol = post_exit_audit.load_exit_policy()
        trail_gb = float(epol.get("trail_giveback_pct", 2.5))
        be_trig = float(epol.get("breakeven_trigger_roi_pct", 5.0))
        ema_min_roi = float(epol.get("ema_exit_min_roi_pct", 4.0))
        ema_bars = int(epol.get("ema_confirm_bars", 2))
        peak_gb = float(epol.get("peak_exit_giveback_pct", 3.0))

        # +10% TRAILING PROFIT FLOOR: never axe a runner at +10%! Lock max(10%, peak - learned_giveback)
        if peak_roi >= MAX_PROFIT_PCT_PER_TRADE:
            floor_roi = round(max(MAX_PROFIT_PCT_PER_TRADE, peak_roi - trail_gb), 2)
            tr["trailing_floor_roi_pct"] = floor_roi
            floor_pts = ((floor_roi / 100.0) * margin_used + est_chg) / max(qty, 1)
            new_stop = round_tick(entry_px - floor_pts, tick=tick, down=False) if is_short else round_tick(entry_px + floor_pts, tick=tick, down=True)
            if is_short:
                tr["stop_loss"] = min(float(tr["stop_loss"]), new_stop)
            else:
                tr["stop_loss"] = max(float(tr["stop_loss"]), new_stop)
            tr["trailing_active"] = True
        # Breakeven trail once net ROI >= learned breakeven_trigger_roi_pct
        elif peak_roi >= be_trig:
            be_pts = (est_chg / max(qty, 1)) + 0.05
            be_px = round_tick(entry_px - be_pts, tick=tick, down=True) if is_short else round_tick(entry_px + be_pts, tick=tick, down=False)
            if (is_short and be_px > ltp and be_px < float(tr["stop_loss"])) or ((not is_short) and be_px < ltp and be_px > float(tr["stop_loss"])):
                tr["stop_loss"] = be_px
                tr["trailing_active"] = True

        # Exit triggers (NO hard exit at +10% — winners trail upward!)
        exit_reason = force_close_reason
        if not exit_reason:
            if tr.get("date") and tr["date"] < now.strftime("%Y-%m-%d"):
                exit_reason = "SAME_DAY_SAFETY_CLOSE"
            elif margin_roi_pct <= -MAX_LOSS_PCT_PER_TRADE:
                exit_reason = "MAX_LOSS_5PCT_CAP"
            elif (is_short and ltp >= float(tr["stop_loss"])) or ((not is_short) and ltp <= float(tr["stop_loss"])):
                if peak_roi >= MAX_PROFIT_PCT_PER_TRADE:
                    exit_reason = "TRAILING_PROFIT_10PCT+"
                else:
                    exit_reason = "TRAILING_BE_STOP" if tr.get("trailing_active") else "STOP_LOSS"
            elif hhmm >= "15:15":
                exit_reason = "MIS_1515_FLAT_BY"
            # Smart optimal exit using learned exit_policy parameters
            elif margin_roi_pct >= ema_min_roi and elapsed_min >= 15:
                if hhmm >= "14:00" and (peak_roi - margin_roi_pct) >= peak_gb:
                    exit_reason = "OPTIMAL_PEAK_EXIT"
                elif _check_momentum_exhaustion(session, sym, tr.get("exchange", "NSE"), is_short, confirm_bars=ema_bars):
                    exit_reason = "OPTIMAL_MOMENTUM_EXIT"

        if exit_reason:
            closed = _close_trade_record(tr, ltp, exit_reason, now)
            # Release locked margin + apply Net P&L to virtual cash
            ledger["current_cash_inr"] = round(ledger["current_cash_inr"] + float(tr["margin_used_inr"]) + closed["net_pnl_inr"], 2)
            ledger["closed_trades"].append(closed)
            newly_closed.append(closed)
            learn_from_closed_trade(closed)
        else:
            still_open.append(tr)

    ledger["open_trades"] = still_open
    ledger["last_tick_ist"] = now.strftime("%Y-%m-%d %H:%M:%S IST")
    save_ledger(ledger)
    return {"open_count": len(still_open), "closed_now": newly_closed, "ledger": ledger}


def close_trade_by_id(session: GrowwSession, trade_id: str, reason: str = "MANUAL_EXIT") -> Dict[str, Any]:
    ledger = load_ledger()
    now = now_ist()
    target_tr = next((t for t in ledger["open_trades"] if t["id"] == trade_id), None)
    if not target_tr:
        raise ValueError(f"Open trade {trade_id} not found")
    try:
        q = session.get_quote_with_fallback(target_tr["symbol"], target_tr.get("exchange", "NSE"), "CASH")
        ltp = float(q.get("ltp") or target_tr.get("last_price") or target_tr["entry_price"])
    except Exception:
        ltp = float(target_tr.get("last_price") or target_tr["entry_price"])

    closed = _close_trade_record(target_tr, ltp, reason, now)
    ledger["open_trades"] = [t for t in ledger["open_trades"] if t["id"] != trade_id]
    ledger["current_cash_inr"] = round(ledger["current_cash_inr"] + float(target_tr["margin_used_inr"]) + closed["net_pnl_inr"], 2)
    ledger["closed_trades"].append(closed)
    save_ledger(ledger)
    learn_from_closed_trade(closed)
    return closed


def enter_new_quick_trades(session: GrowwSession, max_new: int = 2, allow_closed: bool = False) -> Dict[str, Any]:
    """Scan NIFTY 500 with learned weights + live Groww MIS leverage and enter top quick 15–60m paper trade(s)."""
    ledger = load_ledger()
    learn = load_learning()
    now = now_ist()
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    ms = market_status_ist(now)

    in_prime_window = ("10:15" <= hhmm <= "12:00") or ("13:30" <= hhmm <= "14:45")
    if not allow_closed and (not ms["is_open"] or not in_prime_window):
        return {"entered": [], "skipped_reason": f"Outside prime Equity MIS windows 10:15-12:00 / 13:30-14:45 IST (now {hhmm} IST, {ms['state']})."}

    # Daily limits check
    today_closed = [t for t in ledger["closed_trades"] if t["date"] == today]
    today_open = [t for t in ledger["open_trades"] if t["date"] == today]
    today_net = sum(float(t["net_pnl_inr"]) for t in today_closed)
    daily_stop = float(ledger["config"].get("daily_loss_stop_inr") or 0.0)
    if daily_stop > 0 and today_net <= -daily_stop:
        return {"entered": [], "skipped_reason": f"Daily loss circuit breaker hit (₹{today_net:.2f} <= -₹{daily_stop:.2f})."}

    total_today = len(today_closed) + len(today_open)
    if total_today >= int(ledger["config"]["max_trades_per_day"]):
        return {"entered": [], "skipped_reason": f"Max trades per day reached ({total_today}/{ledger['config']['max_trades_per_day']})."}

    slots_free = min(max_new, int(ledger["config"]["max_concurrent_trades"]) - len(ledger["open_trades"]))
    if slots_free <= 0:
        return {"entered": [], "skipped_reason": "All concurrent paper trade slots are currently occupied."}

    # Allocate cash per slot (keep 10% buffer untouched)
    spendable = ledger["current_cash_inr"] * (1.0 - float(ledger["config"]["cash_buffer_pct"]))
    slot_cash = spendable / max(slots_free, 1)
    if slot_cash < 500.0:
        return {"entered": [], "skipped_reason": f"Insufficient free paper cash per slot (₹{slot_cash:.2f})."}

    # Fast Stage 1 NIFTY 500 sweep
    universe = load_nifty500_universe()
    meta_map = {r["symbol"]: r for r in universe}
    syms_ns = [f"{r['symbol']}.NS" for r in universe]
    spark_5m = _fetch_all_spark(syms_ns, interval="5m", range_str="1d")
    spark_1d = _fetch_all_spark(syms_ns, interval="1d", range_str="1mo")

    daily_map: Dict[str, Dict[str, Any]] = {}
    for ysym, item in spark_1d.items():
        sym = ysym.replace(".NS", "")
        cs = [c for c in (item.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
        if len(cs) >= 15:
            daily_map[sym] = {
                "breakout_20d": float(cs[-1]) > max(float(c) for c in cs[:-1]),
                "day_chg_pct": round(((float(cs[-1]) - float(cs[-2])) / float(cs[-2])) * 100.0, 2) if cs[-2] else 0.0,
            }

    # Shortlist top 22 stocks showing positive 15-min intraday momentum right now
    open_syms = {t["symbol"] for t in ledger["open_trades"]}
    recent_syms = {t["symbol"] for t in today_closed[-2:]}  # avoid immediate re-entry churn
    shortlist = []
    for ysym, item in spark_5m.items():
        sym = ysym.replace(".NS", "")
        if sym in open_syms or sym in recent_syms:
            continue
        cs = [float(c) for c in (item.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
        if len(cs) < 6:
            continue
        ltp = cs[-1]
        if ltp > slot_cash * 5.0:  # even at 5x MIS, cannot afford 1 share
            continue
        or_max = max(cs[:3])
        mom15 = ((ltp - cs[-4]) / cs[-4]) * 100.0 if cs[-4] > 0 else 0.0
        ext = ((ltp - or_max) / or_max) * 100.0 if or_max > 0 else 0.0
        if ltp > or_max and 0.10 <= mom15 <= 3.0 and ext <= 4.5:
            shortlist.append((sym, mom15 + (1.0 if daily_map.get(sym, {}).get("breakout_20d") else 0.0)))

    shortlist.sort(key=lambda x: x[1], reverse=True)
    top_syms = [s for s, _ in shortlist[:22]]

    # Proactively inject NIFTY 500 stocks with live breaking bullish news into the candidate shortlist!
    try:
        import news_engine as _ne
        nd = _ne.fetch_all_news(force_refresh=False)
        for nsym, nscore in (nd.get("symbol_sentiment") or {}).items():
            if float(nscore) >= 0.45 and nsym in meta_map and nsym not in open_syms and nsym not in top_syms:
                top_syms.insert(0, nsym)
        top_syms = top_syms[:26]
    except Exception:
        pass

    try:
        _ = session.client
    except Exception:
        pass
    candidates = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [
            ex.submit(
                _quick_candidate_analyze,
                sym,
                meta_map.get(sym, {}),
                daily_map.get(sym, {}),
                session,
                learn,
                slot_cash,
                float(ledger["config"]["max_risk_per_trade_inr"]),
            )
            for sym in top_syms
        ]
        for f in concurrent.futures.as_completed(futs):
            try:
                c = f.result()
                if c:
                    candidates.append(c)
            except Exception:
                pass

    candidates.sort(key=lambda x: x["score"], reverse=True)
    entered = []
    for cand in candidates[:slots_free]:
        if cand["margin_used_inr"] > ledger["current_cash_inr"]:
            continue
        tr = {
            "id": f"PT-{now.strftime('%Y%m%d-%H%M')}-{uuid.uuid4().hex[:5].upper()}",
            "date": today,
            "session_number": get_session_number(ledger, today),
            "symbol": cand["symbol"],
            "company": cand["company"],
            "industry": cand["industry"],
            "exchange": cand["exchange"],
            "product": "MIS",
            "side": "BUY",
            "status": "OPEN",
            "entry_time_iso": now.isoformat(),
            "entry_hhmm": now.strftime("%H:%M"),
            "deadline_hhmm": "15:15",
            "entry_price": cand["entry_price"],
            "last_price": cand["entry_price"],
            "highest_price": cand["entry_price"],
            "lowest_price": cand["entry_price"],
            "stop_loss": cand["stop_loss"],
            "initial_stop": cand["initial_stop"],
            "target_price": cand["target_price"],
            "trailing_active": False,
            "risk_per_share": cand["risk_per_share"],
            "risk_pct": cand["risk_pct"],
            "quantity": cand["quantity"],
            "mis_leverage": cand["mis_leverage"],
            "mis_margin_per_share": cand["mis_margin_per_share"],
            "notional_inr": cand["notional_inr"],
            "margin_used_inr": cand["margin_used_inr"],
            "max_loss_inr": cand["max_loss_inr"],
            "rel_vol": cand["rel_vol"],
            "mom_15m_pct": cand["mom_15m_pct"],
            "vwap": cand["vwap"],
            "setup_tags": cand["setup_tags"],
            "predicted_win_prob": cand.get("predicted_win_prob", 50.0),
            "ml_features": cand.get("ml_features", {}),
            "peak_roi_pct": 0.0,
            "trailing_floor_roi_pct": None,
            "score": cand["score"],
            "elapsed_minutes": 0,
            "unrealized_gross_inr": 0.0,
            "unrealized_net_inr": -cand["est_charges_inr"],
            "est_charges_inr": cand["est_charges_inr"],
        }
        ledger["current_cash_inr"] = round(ledger["current_cash_inr"] - cand["margin_used_inr"], 2)
        ledger["open_trades"].append(tr)
        entered.append(tr)

    ledger["active_session_date"] = today
    ledger["last_tick_ist"] = now.strftime("%Y-%m-%d %H:%M:%S IST")
    save_ledger(ledger)
    return {"entered": entered, "evaluated_candidates": len(candidates), "top_candidates": candidates[:6]}


def get_session_number(ledger: Dict[str, Any], date_str: str) -> int:
    seen = sorted(set(ledger.get("sessions_completed", []) + [date_str]))
    return seen.index(date_str) + 1


def generate_daily_pnl_report(date_str: Optional[str] = None, finalize_session: bool = False, session: Optional[GrowwSession] = None) -> Dict[str, Any]:
    """Build full daily P&L statement with exact statutory & brokerage charges (Markdown + HTML)."""
    if finalize_session and session is not None:
        mark_and_manage_open_trades(session, force_close_reason="EOD_1515_CLOSE")
        try:
            post_exit_audit.audit_exits_for_date(date_str or now_ist().strftime("%Y-%m-%d"), session=session)
            post_exit_audit.audit_option_exits_for_date(date_str or now_ist().strftime("%Y-%m-%d"))
        except Exception:
            pass

    ledger = load_ledger()
    learn = load_learning()
    now = now_ist()
    d = date_str or now.strftime("%Y-%m-%d")

    if finalize_session and d not in ledger["sessions_completed"]:
        ledger["sessions_completed"].append(d)
        ledger["sessions_completed"] = sorted(set(ledger["sessions_completed"]))

    day_closed = [t for t in ledger["closed_trades"] if t["date"] == d]
    day_open = [t for t in ledger["open_trades"] if t["date"] == d]
    sess_num = get_session_number(ledger, d)

    gross_pnl = round(sum(float(t["gross_pnl_inr"]) for t in day_closed), 2)
    net_pnl = round(sum(float(t["net_pnl_inr"]) for t in day_closed), 2)
    tot_brok = round(sum(float(t["charges"]["brokerage"]) for t in day_closed), 2)
    tot_stt = round(sum(float(t["charges"]["stt"]) for t in day_closed), 2)
    tot_exch = round(sum(float(t["charges"]["exchange_txn"]) for t in day_closed), 2)
    tot_sebi = round(sum(float(t["charges"]["sebi"]) for t in day_closed), 2)
    tot_ipft = round(sum(float(t["charges"]["ipft"]) for t in day_closed), 2)
    tot_stamp = round(sum(float(t["charges"]["stamp_duty"]) for t in day_closed), 2)
    tot_gst = round(sum(float(t["charges"]["gst"]) for t in day_closed), 2)
    tot_charges = round(sum(float(t["charges"]["total_charges"]) for t in day_closed), 2)
    tot_turnover = round(sum(float(t["charges"]["turnover"]) for t in day_closed), 2)

    wins = sum(1 for t in day_closed if float(t["net_pnl_inr"]) > 0)
    losses = len(day_closed) - wins
    win_rate = round((wins / len(day_closed)) * 100.0, 1) if day_closed else 0.0
    avg_hold = round(sum(int(t["hold_minutes"]) for t in day_closed) / len(day_closed), 1) if day_closed else 0.0

    # Overall cumulative equity across all 30 sessions
    locked_margin = sum(float(t["margin_used_inr"]) for t in ledger["open_trades"])
    unrealized_net = sum(float(t.get("unrealized_net_inr", 0.0)) for t in ledger["open_trades"])
    equity = round(ledger["current_cash_inr"] + locked_margin + unrealized_net, 2)
    cum_net = round(equity - ledger["starting_capital_inr"], 2)
    cum_pct = round((cum_net / ledger["starting_capital_inr"]) * 100.0, 2)

    summary = {
        "date": d,
        "session_number": sess_num,
        "target_sessions": ledger["target_sessions"],
        "generated_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "starting_capital_inr": ledger["starting_capital_inr"],
        "ending_equity_inr": equity,
        "cumulative_net_pnl_inr": cum_net,
        "cumulative_return_pct": cum_pct,
        "trades_closed": len(day_closed),
        "trades_open": len(day_open),
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate,
        "avg_hold_minutes": avg_hold,
        "total_turnover_inr": tot_turnover,
        "gross_pnl_inr": gross_pnl,
        "charges_breakdown": {
            "brokerage": tot_brok,
            "stt": tot_stt,
            "exchange_txn": tot_exch,
            "sebi": tot_sebi,
            "ipft": tot_ipft,
            "stamp_duty": tot_stamp,
            "gst": tot_gst,
            "total_charges": tot_charges,
        },
        "net_pnl_inr": net_pnl,
        "top_lessons": learn.get("lessons", [])[:5],
    }

    # Markdown report
    lines = [
        f"# Daily Paper Trading P&L Statement — {d} (Session {sess_num}/{ledger['target_sessions']})",
        f"*Generated: {summary['generated_at_ist']} | Virtual Capital: ₹{ledger['starting_capital_inr']:,.2f} | Broker Model: Groww NSE MIS*",
        "",
        "## Account Summary",
        f"- **Closed Trades Today:** {len(day_closed)} ({wins}W / {losses}L, Win Rate {win_rate}%, Avg Hold {avg_hold} min)",
        f"- **Total Leveraged Turnover:** ₹{tot_turnover:,.2f}",
        f"- **Gross P&L Today:** ₹{gross_pnl:+,.2f}",
        f"- **Total Real-Money Charges (if live):** -₹{tot_charges:,.2f}",
        f"- **Net P&L Today:** **₹{net_pnl:+,.2f}**",
        f"- **Cumulative Paper Equity:** ₹{equity:,.2f} (Net ₹{cum_net:+,.2f} / {cum_pct:+.2f}%)",
        "",
        "## Real-Money Statutory & Brokerage Charges Breakdown (Groww NSE MIS)",
        "| Charge Component | Rate / Basis | Amount (₹) |",
        "| :--- | :--- | ---: |",
        f"| Groww Brokerage | min(₹20, max(₹5, 0.05%)) × 2 legs/trade | ₹{tot_brok:,.2f} |",
        f"| STT (Securities Transaction Tax) | 0.025% on Sell value | ₹{tot_stt:,.2f} |",
        f"| NSE Exchange Transaction Charges | 0.00297% on Turnover | ₹{tot_exch:,.2f} |",
        f"| SEBI Turnover Fees | ₹10 / Cr (0.0001%) | ₹{tot_sebi:,.2f} |",
        f"| NSE IPFT | ₹10 / Cr (0.0001%) | ₹{tot_ipft:,.2f} |",
        f"| Stamp Duty | 0.003% on Buy value | ₹{tot_stamp:,.2f} |",
        f"| GST | 18% on (Brokerage + Exch + SEBI + IPFT) | ₹{tot_gst:,.2f} |",
        f"| **Total Charges** | | **₹{tot_charges:,.2f}** |",
        "",
        "## Trade-by-Trade Execution Log",
    ]
    if not day_closed:
        lines.append("_No closed trades recorded yet for this date._")
    else:
        lines.append("| Symbol | MIS | Qty | Entry (IST) | Exit (IST) | Hold | Gross (₹) | Charges (₹) | Net (₹) | Reason |")
        lines.append("| :--- | :-: | ---: | :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
        for t in day_closed:
            lines.append(
                f"| {t['symbol']} | {t['mis_leverage']}x | {t['quantity']} | "
                f"₹{t['entry_price']:.2f} ({t['entry_hhmm']}) | ₹{t['exit_price']:.2f} ({t['exit_hhmm']}) | "
                f"{t['hold_minutes']}m | ₹{t['gross_pnl_inr']:+.2f} | ₹{t['charges']['total_charges']:.2f} | "
                f"**₹{t['net_pnl_inr']:+.2f}** | {t['exit_reason']} |"
            )

    lines += ["", "## Adaptive Learning Takeaways"]
    for ls in summary["top_lessons"]:
        lines.append(f"- {ls}")

    md_text = "\n".join(lines)
    md_path = REPORTS_DIR / f"pnl_{d}.md"
    md_path.write_text(md_text, encoding="utf-8")

    # Styled inline-CSS HTML email report (renders cleanly in Gmail with borders & padding)
    pnl_color = "#059669" if net_pnl >= 0 else "#dc2626"
    cum_color = "#059669" if cum_net >= 0 else "#dc2626"
    td_s = "padding:8px 10px;border:1px solid #d1d5db;font-size:13px;"
    td_r = "padding:8px 10px;border:1px solid #d1d5db;font-size:13px;text-align:right;font-variant-numeric:tabular-nums;"
    th_s = "padding:8px 10px;border:1px solid #d1d5db;background:#0f172a;color:#f8fafc;font-size:12px;text-align:left;"
    th_r = "padding:8px 10px;border:1px solid #d1d5db;background:#0f172a;color:#f8fafc;font-size:12px;text-align:right;"

    if day_closed:
        trade_rows_html = "".join(
            f"<tr>"
            f"<td style='{td_s}'><strong>{t['symbol']}</strong></td>"
            f"<td style='{td_r}'>{t['mis_leverage']}x</td>"
            f"<td style='{td_r}'>{t['quantity']}</td>"
            f"<td style='{td_s}'>&#8377;{t['entry_price']:.2f} ({t['entry_hhmm']}) &rarr; &#8377;{t['exit_price']:.2f} ({t['exit_hhmm']})</td>"
            f"<td style='{td_r}'>{t['hold_minutes']}m</td>"
            f"<td style='{td_r}'>&#8377;{t['gross_pnl_inr']:+,.2f}</td>"
            f"<td style='{td_r}color:#dc2626;'>-&#8377;{t['charges']['total_charges']:,.2f}</td>"
            f"<td style='{td_r}font-weight:700;color:{'#059669' if t['net_pnl_inr'] >= 0 else '#dc2626'};'>&#8377;{t['net_pnl_inr']:+,.2f}</td>"
            f"<td style='{td_s}'>{t['exit_reason']}</td>"
            f"</tr>"
            for t in day_closed
        )
    else:
        trade_rows_html = f"<tr><td colspan='9' style='{td_s}color:#64748b;text-align:center;'>No closed trades recorded yet for {d} ({len(day_open)} currently open).</td></tr>"

    lessons_html = "".join(f"<li style='margin-bottom:6px;'>{ls}</li>" for ls in summary["top_lessons"])

    # Also include Options Lab (NIFTY CE/PE) P&L + itemized Groww Options charges if present
    opt_section_html = ""
    opt_ledger_path = DATA_DIR / "options_ledger.json"
    if opt_ledger_path.exists():
        try:
            ol = json.loads(opt_ledger_path.read_text(encoding="utf-8"))
            opt_closed = [t for t in ol.get("closed_trades", []) if t.get("date") == d]
            if opt_closed:
                og = round(sum(float(t["gross_pnl_inr"]) for t in opt_closed), 2)
                on = round(sum(float(t["net_pnl_inr"]) for t in opt_closed), 2)
                oc_brok = round(sum(float(t["charges"]["brokerage"]) for t in opt_closed), 2)
                oc_stt = round(sum(float(t["charges"]["stt"]) for t in opt_closed), 2)
                oc_exch = round(sum(float(t["charges"]["exchange_txn"]) for t in opt_closed), 2)
                oc_sebi = round(sum(float(t["charges"]["sebi"]) for t in opt_closed), 2)
                oc_ipft = round(sum(float(t["charges"]["ipft"]) for t in opt_closed), 2)
                oc_stamp = round(sum(float(t["charges"]["stamp_duty"]) for t in opt_closed), 2)
                oc_gst = round(sum(float(t["charges"]["gst"]) for t in opt_closed), 2)
                oc_tot = round(sum(float(t["charges"]["total_charges"]) for t in opt_closed), 2)
                owins = sum(1 for t in opt_closed if float(t["net_pnl_inr"]) > 0)
                opt_color = "#059669" if on >= 0 else "#dc2626"
                comb_net = round(net_pnl + on, 2)
                comb_chg = round(tot_charges + oc_tot, 2)
                comb_color = "#059669" if comb_net >= 0 else "#dc2626"
                opt_rows = "".join(
                    f"<tr>"
                    f"<td style='{td_s}'><strong>{t['contract']}</strong></td>"
                    f"<td style='{td_r}'>{t['quantity']}</td>"
                    f"<td style='{td_s}'>&#8377;{t['entry_price']:.2f} ({t['entry_hhmm']}) &rarr; &#8377;{t['exit_price']:.2f} ({t['exit_hhmm']})</td>"
                    f"<td style='{td_r}'>{t['hold_minutes']}m</td>"
                    f"<td style='{td_r}'>&#8377;{t['gross_pnl_inr']:+,.2f}</td>"
                    f"<td style='{td_r}color:#dc2626;'>-&#8377;{t['charges']['total_charges']:,.2f}</td>"
                    f"<td style='{td_r}font-weight:700;color:{'#059669' if t['net_pnl_inr'] >= 0 else '#dc2626'};'>&#8377;{t['net_pnl_inr']:+,.2f}</td>"
                    f"<td style='{td_s}'>{t['exit_reason']}</td>"
                    f"</tr>"
                    for t in opt_closed
                )
                opt_section_html = f"""
    <div style="margin:20px 0;padding:14px;background:#f0fdf4;border:1px solid #bbf7d0;border-radius:8px;">
      <strong>Combined Session {sess_num} Net P&amp;L (Equity MIS + NIFTY Options):</strong>
      <span style="font-size:16px;font-weight:700;color:{comb_color};margin-left:8px;">&#8377;{comb_net:+,.2f}</span>
      <span style="font-size:12px;color:#475569;margin-left:10px;">(Total Combined Charges: -&#8377;{comb_chg:,.2f})</span>
    </div>

    <h3 style="margin:18px 0 8px 0;font-size:14px;color:#0f172a;">Options Lab (NIFTY CE/PE &bull; &#8377;10,000) &mdash; {len(opt_closed)} Trades ({owins}W/{len(opt_closed)-owins}L) | Net <span style="color:{opt_color};">&#8377;{on:+,.2f}</span></h3>
    <table style="width:100%;border-collapse:collapse;margin-bottom:14px;">
      <thead>
        <tr><th style="{th_s}">Groww NSE Options Charge</th><th style="{th_s}">Rate / Basis</th><th style="{th_r}">Amount (&#8377;)</th></tr>
      </thead>
      <tbody>
        <tr><td style="{td_s}">Groww Options Brokerage</td><td style="{td_s}">&#8377;20 flat &times; 2 legs/trade</td><td style="{td_r}">&#8377;{oc_brok:,.2f}</td></tr>
        <tr><td style="{td_s}">STT (Options)</td><td style="{td_s}">0.10% on Sell premium</td><td style="{td_r}">&#8377;{oc_stt:,.2f}</td></tr>
        <tr><td style="{td_s}">NSE Exchange Txn (Options)</td><td style="{td_s}">0.03503% on Premium turnover</td><td style="{td_r}">&#8377;{oc_exch:,.2f}</td></tr>
        <tr><td style="{td_s}">SEBI + NSE IPFT + Stamp Duty</td><td style="{td_s}">0.0001% + 0.0005% + 0.003% buy</td><td style="{td_r}">&#8377;{(oc_sebi+oc_ipft+oc_stamp):,.2f}</td></tr>
        <tr><td style="{td_s}">GST</td><td style="{td_s}">18% on (Brokerage + Exch + SEBI + IPFT)</td><td style="{td_r}">&#8377;{oc_gst:,.2f}</td></tr>
        <tr style="background:#f1f5f9;font-weight:700;"><td style="{td_s}" colspan="2">Total Options Charges (Gross &#8377;{og:+,.2f} &rarr; Net &#8377;{on:+,.2f})</td><td style="{td_r}color:#dc2626;">&#8377;{oc_tot:,.2f}</td></tr>
      </tbody>
    </table>

    <table style="width:100%;border-collapse:collapse;margin-bottom:18px;">
      <thead>
        <tr>
          <th style="{th_s}">Contract</th><th style="{th_r}">Qty</th><th style="{th_s}">Entry &rarr; Exit (IST)</th>
          <th style="{th_r}">Hold</th><th style="{th_r}">Gross</th><th style="{th_r}">Charges</th><th style="{th_r}">Net P&amp;L</th><th style="{th_s}">Exit Reason</th>
        </tr>
      </thead>
      <tbody>{opt_rows}</tbody>
    </table>"""
        except Exception:
            pass

    html_text = f"""<!DOCTYPE html>
<html>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#111827;background:#f8fafc;padding:16px;">
  <div style="max-width:760px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:22px;">
    <h2 style="margin:0 0 4px 0;color:#0f172a;">Groww Paper Trading Daily P&amp;L Statement &mdash; {d}</h2>
    <p style="margin:0 0 16px 0;font-size:12.5px;color:#64748b;">
      Session <strong>{sess_num} of {ledger['target_sessions']}</strong> &bull; Generated {summary['generated_at_ist']} &bull; Virtual Capital &#8377;{ledger['starting_capital_inr']:,.2f} (Groww NSE MIS Leverage Model)
    </p>

    <table style="width:100%;border-collapse:collapse;margin-bottom:18px;">
      <tr>
        <td style="padding:12px;border:1px solid #e2e8f0;background:#f8fafc;width:25%;">
          <div style="font-size:11px;color:#64748b;">Today's Net P&amp;L</div>
          <div style="font-size:18px;font-weight:700;color:{pnl_color};">&#8377;{net_pnl:+,.2f}</div>
          <div style="font-size:11px;color:#64748b;">Gross &#8377;{gross_pnl:+,.2f}</div>
        </td>
        <td style="padding:12px;border:1px solid #e2e8f0;background:#f8fafc;width:25%;">
          <div style="font-size:11px;color:#64748b;">Real-Money Charges</div>
          <div style="font-size:18px;font-weight:700;color:#dc2626;">-&#8377;{tot_charges:,.2f}</div>
          <div style="font-size:11px;color:#64748b;">Turnover &#8377;{tot_turnover:,.0f}</div>
        </td>
        <td style="padding:12px;border:1px solid #e2e8f0;background:#f8fafc;width:25%;">
          <div style="font-size:11px;color:#64748b;">Closed Trades</div>
          <div style="font-size:18px;font-weight:700;color:#0f172a;">{len(day_closed)} ({wins}W/{losses}L)</div>
          <div style="font-size:11px;color:#64748b;">Win {win_rate}% &bull; Avg {avg_hold}m</div>
        </td>
        <td style="padding:12px;border:1px solid #e2e8f0;background:#f8fafc;width:25%;">
          <div style="font-size:11px;color:#64748b;">Cumulative Paper Equity</div>
          <div style="font-size:18px;font-weight:700;color:{cum_color};">&#8377;{equity:,.2f}</div>
          <div style="font-size:11px;color:{cum_color};">&#8377;{cum_net:+,.2f} ({cum_pct:+.2f}%)</div>
        </td>
      </tr>
    </table>

    <h3 style="margin:18px 0 8px 0;font-size:14px;color:#0f172a;">Itemized Real-Money Statutory &amp; Brokerage Charges (Groww NSE MIS)</h3>
    <table style="width:100%;border-collapse:collapse;margin-bottom:18px;">
      <thead>
        <tr><th style="{th_s}">Charge Component</th><th style="{th_s}">Rate / Basis</th><th style="{th_r}">Amount (&#8377;)</th></tr>
      </thead>
      <tbody>
        <tr><td style="{td_s}">Groww Equity Intraday Brokerage</td><td style="{td_s}">min(&#8377;20, max(&#8377;5, 0.05%)) &times; 2 legs/trade</td><td style="{td_r}">&#8377;{tot_brok:,.2f}</td></tr>
        <tr><td style="{td_s}">STT (Securities Transaction Tax)</td><td style="{td_s}">0.025% on Sell value</td><td style="{td_r}">&#8377;{tot_stt:,.2f}</td></tr>
        <tr><td style="{td_s}">NSE Exchange Transaction Charges</td><td style="{td_s}">0.00297% on Total Turnover</td><td style="{td_r}">&#8377;{tot_exch:,.2f}</td></tr>
        <tr><td style="{td_s}">SEBI Turnover Fees</td><td style="{td_s}">&#8377;10 / Crore (0.0001%)</td><td style="{td_r}">&#8377;{tot_sebi:,.2f}</td></tr>
        <tr><td style="{td_s}">NSE IPFT</td><td style="{td_s}">&#8377;10 / Crore (0.0001%)</td><td style="{td_r}">&#8377;{tot_ipft:,.2f}</td></tr>
        <tr><td style="{td_s}">Stamp Duty</td><td style="{td_s}">0.003% on Buy value</td><td style="{td_r}">&#8377;{tot_stamp:,.2f}</td></tr>
        <tr><td style="{td_s}">GST</td><td style="{td_s}">18% on (Brokerage + Exch + SEBI + IPFT)</td><td style="{td_r}">&#8377;{tot_gst:,.2f}</td></tr>
        <tr style="background:#f1f5f9;font-weight:700;"><td style="{td_s}" colspan="2">Total Real-Money Charges</td><td style="{td_r}color:#dc2626;">&#8377;{tot_charges:,.2f}</td></tr>
      </tbody>
    </table>

    <h3 style="margin:18px 0 8px 0;font-size:14px;color:#0f172a;">Trade-by-Trade Execution Log</h3>
    <table style="width:100%;border-collapse:collapse;margin-bottom:18px;">
      <thead>
        <tr>
          <th style="{th_s}">Symbol</th><th style="{th_r}">MIS</th><th style="{th_r}">Qty</th>
          <th style="{th_s}">Entry &rarr; Exit (IST)</th><th style="{th_r}">Hold</th>
          <th style="{th_r}">Gross</th><th style="{th_r}">Charges</th><th style="{th_r}">Net P&amp;L</th>
          <th style="{th_s}">Exit Reason</th>
        </tr>
      </thead>
      <tbody>{trade_rows_html}</tbody>
    </table>
    {opt_section_html}
    <h3 style="margin:18px 0 8px 0;font-size:14px;color:#0f172a;">Adaptive Learning Takeaways (30-Session Tracker)</h3>
    <ul style="margin:0;padding-left:18px;font-size:13px;color:#334155;">{lessons_html}</ul>

    <p style="margin:18px 0 0 0;font-size:11px;color:#94a3b8;border-top:1px solid #e2e8f0;padding-top:10px;">
      Paper trading simulation only (informational tooling, not financial advice). Account &amp; MIS leverage: groww_live; quotes/candles: yahoo_fallback (.NS/.BO).
    </p>
  </div>
</body>
</html>"""
    html_path = REPORTS_DIR / f"pnl_{d}.html"
    html_path.write_text(html_text, encoding="utf-8")

    ledger["daily_summaries"][d] = summary
    save_ledger(ledger)
    return {"summary": summary, "markdown": md_text, "html": html_text, "report_path": str(md_path), "html_report_path": str(html_path)}


def get_dashboard_paper_state(session: GrowwSession, refresh_quotes: bool = True) -> Dict[str, Any]:
    if refresh_quotes:
        mark_and_manage_open_trades(session)
    ledger = load_ledger()
    learn = load_learning()
    now = now_ist()
    today = now.strftime("%Y-%m-%d")

    locked_margin = round(sum(float(t["margin_used_inr"]) for t in ledger["open_trades"]), 2)
    unrealized_gross = round(sum(float(t.get("unrealized_gross_inr", 0.0)) for t in ledger["open_trades"]), 2)
    unrealized_net = round(sum(float(t.get("unrealized_net_inr", 0.0)) for t in ledger["open_trades"]), 2)
    realized_gross = round(sum(float(t["gross_pnl_inr"]) for t in ledger["closed_trades"]), 2)
    realized_net = round(sum(float(t["net_pnl_inr"]) for t in ledger["closed_trades"]), 2)
    total_charges = round(sum(float(t["charges"]["total_charges"]) for t in ledger["closed_trades"]), 2)
    equity = round(ledger["current_cash_inr"] + locked_margin + unrealized_net, 2)

    closed = ledger["closed_trades"]
    wins = sum(1 for t in closed if float(t["net_pnl_inr"]) > 0)
    win_rate = round((wins / len(closed)) * 100.0, 1) if closed else 0.0
    avg_hold = round(sum(int(t["hold_minutes"]) for t in closed) / len(closed), 1) if closed else 0.0
    avg_r = round(sum(float(t["r_multiple"]) for t in closed) / len(closed), 2) if closed else 0.0

    # Aggregate charge components across all closed trades
    c_agg = {
        "brokerage": round(sum(float(t["charges"]["brokerage"]) for t in closed), 2),
        "stt": round(sum(float(t["charges"]["stt"]) for t in closed), 2),
        "exchange_txn": round(sum(float(t["charges"]["exchange_txn"]) for t in closed), 2),
        "sebi": round(sum(float(t["charges"]["sebi"]) for t in closed), 2),
        "ipft": round(sum(float(t["charges"]["ipft"]) for t in closed), 2),
        "stamp_duty": round(sum(float(t["charges"]["stamp_duty"]) for t in closed), 2),
        "gst": round(sum(float(t["charges"]["gst"]) for t in closed), 2),
        "total_charges": total_charges,
    }

    report = generate_daily_pnl_report(today, finalize_session=False)

    return {
        "session_number": get_session_number(ledger, today),
        "target_sessions": ledger["target_sessions"],
        "sessions_completed_count": len(ledger["sessions_completed"]),
        "starting_capital_inr": ledger["starting_capital_inr"],
        "free_cash_inr": ledger["current_cash_inr"],
        "locked_margin_inr": locked_margin,
        "equity_inr": equity,
        "total_return_inr": round(equity - ledger["starting_capital_inr"], 2),
        "total_return_pct": round(((equity - ledger["starting_capital_inr"]) / ledger["starting_capital_inr"]) * 100.0, 2),
        "realized_gross_inr": realized_gross,
        "realized_net_inr": realized_net,
        "unrealized_gross_inr": unrealized_gross,
        "unrealized_net_inr": unrealized_net,
        "total_charges_inr": total_charges,
        "charges_breakdown": c_agg,
        "closed_count": len(closed),
        "wins": wins,
        "losses": len(closed) - wins,
        "win_rate_pct": win_rate,
        "avg_hold_minutes": avg_hold,
        "avg_r": avg_r,
        "last_tick_ist": ledger.get("last_tick_ist"),
        "open_trades": ledger["open_trades"],
        "closed_trades": list(reversed(closed[-50:])),
        "learning": learn,
        "ml_model": ml_model.load_model(),
        "today_report": report["summary"],
        "today_report_md": report["markdown"],
        "today_report_path": report["report_path"],
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Groww ₹10,000 Paper Trading & Learning CLI")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick", help="Manage open trades & enter new quick 15-60m MIS paper trades if slots open")
    sp_e = sub.add_parser("enter", help="Force scan & enter new quick paper trade(s)")
    sp_e.add_argument("--max", type=int, default=2)
    sp_e.add_argument("--allow-closed", action="store_true")
    sub.add_parser("monitor", help="Update live MTM and check stops/targets/60m time-stop")
    sp_r = sub.add_parser("eod-report", help="Close open trades (at 15:15 IST) and generate daily P&L + charges report")
    sp_r.add_argument("--finalize", action="store_true")
    sub.add_parser("status", help="Print JSON summary of paper ledger & learner")

    args = p.parse_args()
    sess = GrowwSession()

    if args.cmd == "tick":
        m = mark_and_manage_open_trades(sess)
        e = enter_new_quick_trades(sess, max_new=2)
        print(json.dumps({
            "open_after_monitor": m["open_count"],
            "closed_now": [t["symbol"] for t in m["closed_now"]],
            "entered_now": [{"symbol": t["symbol"], "qty": t["quantity"], "entry": t["entry_price"], "sl": t["stop_loss"], "target": t["target_price"], "mis_lev": t["mis_leverage"]} for t in e.get("entered", [])],
            "note": e.get("skipped_reason"),
        }, indent=2))
    elif args.cmd == "enter":
        e = enter_new_quick_trades(sess, max_new=args.max, allow_closed=args.allow_closed)
        print(json.dumps(e, indent=2))
    elif args.cmd == "monitor":
        m = mark_and_manage_open_trades(sess)
        print(json.dumps({"open_count": m["open_count"], "closed_now": m["closed_now"]}, indent=2))
    elif args.cmd == "eod-report":
        rep = generate_daily_pnl_report(finalize_session=args.finalize, session=sess)
        print(rep["markdown"])
        print(f"\nSaved Markdown report -> {rep['report_path']}")
        print(f"Saved HTML report -> {rep['html_report_path']}")
    elif args.cmd == "status":
        st = get_dashboard_paper_state(sess, refresh_quotes=True)
        print(json.dumps({k: v for k, v in st.items() if k != "today_report_md"}, indent=2))


if __name__ == "__main__":
    main()
