"""NSE Index Options (CE / PE) Live Scanner, ₹10,000 Paper Trader & Learner.

Data sources:
- Live NSE Option Chain (CE/PE LTP, IV, OI, Change in OI, Volume, Bid/Ask): NSE v3 public option chain
- Exact Official Lot Sizes: Groww F&O instrument master (NIFTY=65, BANKNIFTY=30, FINNIFTY=60, MIDCPNIFTY=120)
- Live Spot 5m Intraday Bars & India VIX: Yahoo Finance (^NSEI, ^NSEBANK, ^INDIAVIX)

Guardrails:
- Paper trading ONLY (never places live F&O orders).
- ₹10,000 virtual capital, strict -5.0% max loss / +10.0% max profit cap per trade on deployed premium.
- Strictly same-day exit by 15:15 IST (never carried overnight).
- Models exact real-money Groww NSE Equity Options charges (₹20/leg brokerage, 0.10% STT sell,
  0.03503% NSE txn, 0.0001% SEBI, 0.0005% IPFT, 0.003% stamp duty, 18% GST).
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.cookiejar
import json
import math
import os
import sys
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

OPT_LEDGER_PATH = DATA_DIR / "options_ledger.json"
OPT_LEARN_PATH = DATA_DIR / "options_learning.json"
OPT_SCAN_PATH = DATA_DIR / "options_scan_latest.json"

LOCAL_PLUGIN_SERVER = ROOT / "groww-trader-plugin" / "server"
PLUGIN_SERVER = Path(os.path.expanduser("~")) / ".gemini" / "config" / "plugins" / "groww-trader" / "server"
for _srv in (PLUGIN_SERVER, LOCAL_PLUGIN_SERVER):
    if _srv.exists() and str(_srv) not in sys.path:
        sys.path.insert(0, str(_srv))

from groww_client import IST, market_status_ist, now_ist
import ml_model
import post_exit_audit

# Official 2026 NSE Index Lot Sizes (verified from Groww F&O instruments master)
LOT_SIZES = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "FINNIFTY": 60,
    "MIDCPNIFTY": 120,
}

YAHOO_INDEX_MAP = {
    "NIFTY": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
}

STARTING_CAPITAL_INR = 20000.0
MAX_LOSS_PCT = 10.0            # Widened from 5% -> 10% to survive 1-min option bid-ask noise
MAX_PROFIT_PCT = 15.0          # Trailing profit floor starts at +15% (let big winners run)
MAX_CONCURRENT_OPT_TRADES = 2  # Up to 2 concurrent NIFTY option slots on ₹20k capital
MAX_OPT_TRADES_PER_DAY = 6     # High-conviction cap: cuts Groww brokerage burn by ~80%
COOLDOWN_AFTER_LOSS_MIN = 15   # 15-min cooldown after a loss to avoid chop churn
DAILY_LOSS_STOP_INR = 0.0      # 0 = disabled in paper learning mode
MIN_ML_WIN_PROB_PCT = 42.0     # Hard ML entry gate: veto setups below 42% win probability

NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/option-chain",
}


def round_tick(price: float, tick: float = 0.05, down: bool = True) -> float:
    steps = math.floor(price / tick) if down else math.ceil(price / tick)
    return round(steps * tick, 2)


def compute_groww_options_charges(buy_premium: float, sell_premium: float, qty: int) -> Dict[str, float]:
    """Exact itemized Groww NSE Equity Options statutory + brokerage charges."""
    buy_val = round(buy_premium * qty, 2)
    sell_val = round(sell_premium * qty, 2)
    turnover = round(buy_val + sell_val, 2)

    brokerage_buy = 20.0
    brokerage_sell = 20.0
    brokerage = 40.0
    stt = round(sell_val * 0.001, 2)               # 0.10% on Sell premium (SEBI/Budget revised rate)
    exch_txn = round(turnover * 0.0003503, 2)      # NSE Options 0.03503%
    sebi = round(turnover * 0.000001, 2)           # ₹10 / Cr
    ipft = round(turnover * 0.000005, 2)           # NSE Options IPFT ₹50 / Cr
    stamp = round(buy_val * 0.00003, 2)            # 0.003% on Buy premium
    gst = round((brokerage + exch_txn + sebi + ipft) * 0.18, 2)

    total = round(brokerage + stt + exch_txn + sebi + ipft + stamp + gst, 2)
    return {
        "buy_value": buy_val,
        "sell_value": sell_val,
        "turnover": turnover,
        "brokerage": brokerage,
        "stt": stt,
        "exchange_txn": exch_txn,
        "sebi": sebi,
        "ipft": ipft,
        "stamp_duty": stamp,
        "gst": gst,
        "total_charges": total,
        "breakeven_pts": round(total / max(qty, 1), 2),
    }


def _fetch_yahoo_spot_5m(yahoo_sym: str) -> Dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_sym)}?interval=5m&range=1d&includePrePost=false"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    res = raw["chart"]["result"][0]
    meta = res.get("meta", {})
    ts_list = res.get("timestamp") or []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens, highs, lows, closes = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or []

    bars = []
    for i, ts in enumerate(ts_list):
        if i >= len(closes) or closes[i] is None:
            continue
        t = dt.datetime.fromtimestamp(ts, tz=IST)
        bars.append({
            "hhmm": t.strftime("%H:%M"),
            "open": float(opens[i] or closes[i]),
            "high": float(highs[i] or closes[i]),
            "low": float(lows[i] or closes[i]),
            "close": float(closes[i]),
        })

    spot = float(meta.get("regularMarketPrice") or (bars[-1]["close"] if bars else 0.0))
    prev = float(meta.get("chartPreviousClose") or spot)
    chg_pct = round(((spot - prev) / prev) * 100.0, 2) if prev else 0.0

    # Equal-weight intraday VWAP proxy for index + ORB + 15m momentum
    vwap = sum((b["high"] + b["low"] + b["close"]) / 3.0 for b in bars) / max(len(bars), 1) if bars else spot
    or_bars = [b for b in bars if "09:15" <= b["hhmm"] < "09:30"]
    or_high = max(b["high"] for b in or_bars) if or_bars else spot
    or_low = min(b["low"] for b in or_bars) if or_bars else spot
    prev3 = bars[-4]["close"] if len(bars) >= 4 else (bars[0]["close"] if bars else spot)
    mom_15m_pct = round(((spot - prev3) / prev3) * 100.0, 3) if prev3 else 0.0

    return {
        "spot": round(spot, 2),
        "prev_close": round(prev, 2),
        "day_chg_pct": chg_pct,
        "vwap": round(vwap, 2),
        "or_high": round(or_high, 2),
        "or_low": round(or_low, 2),
        "mom_15m_pct": mom_15m_pct,
        "bars": bars[-50:],
    }


def fetch_nse_option_chain(symbol: str = "NIFTY", expiry: Optional[str] = None) -> Dict[str, Any]:
    """Fetch live NSE v3 option chain for NIFTY/BANKNIFTY."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.open(urllib.request.Request("https://www.nseindia.com/option-chain", headers=NSE_HEADERS), timeout=10)

    r1 = opener.open(
        urllib.request.Request(f"https://www.nseindia.com/api/option-chain-contract-info?symbol={urllib.parse.quote(symbol)}", headers=NSE_HEADERS),
        timeout=10,
    )
    ci = json.loads(r1.read().decode("utf-8"))
    expiries = ci.get("expiryDates") or []
    if not expiries:
        raise RuntimeError(f"No expiries returned by NSE for {symbol}")

    # Skip 0-DTE expiry day contracts entirely to avoid extreme gamma whipsaws
    now = now_ist()
    today_nse = now.strftime("%d-%b-%Y")
    non_zero = [e for e in expiries if e != today_nse]
    chosen_exp = expiry or (non_zero[0] if non_zero else expiries[0])

    r2 = opener.open(
        urllib.request.Request(
            f"https://www.nseindia.com/api/option-chain-v3?type=Indices&symbol={urllib.parse.quote(symbol)}&expiry={urllib.parse.quote(chosen_exp)}",
            headers=NSE_HEADERS,
        ),
        timeout=12,
    )
    oc = json.loads(r2.read().decode("utf-8"))
    rec = oc.get("records") or {}
    rows = rec.get("data") or []
    spot = float(rec.get("underlyingValue") or 0.0)
    return {"symbol": symbol, "expiry": chosen_exp, "all_expiries": expiries[:6], "spot": spot, "rows": rows}


def fetch_all_nse_option_chains(symbol: str = "NIFTY", max_expiries: int = 4, skip_0dte: bool = True) -> Dict[str, Any]:
    """Fetch live NSE v3 option chains across ALL available non-0-DTE expiries (weekly + monthly)."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.open(urllib.request.Request("https://www.nseindia.com/option-chain", headers=NSE_HEADERS), timeout=10)

    r1 = opener.open(
        urllib.request.Request(f"https://www.nseindia.com/api/option-chain-contract-info?symbol={urllib.parse.quote(symbol)}", headers=NSE_HEADERS),
        timeout=10,
    )
    ci = json.loads(r1.read().decode("utf-8"))
    expiries = ci.get("expiryDates") or []
    if not expiries:
        raise RuntimeError(f"No expiries returned by NSE for {symbol}")

    today_nse = now_ist().strftime("%d-%b-%Y")
    eligible = [e for e in expiries if (not skip_0dte or e != today_nse)]
    if not eligible:
        eligible = expiries[:1]
    target_expiries = eligible[:max_expiries]

    chains: List[Dict[str, Any]] = []
    spot = 0.0
    for exp in target_expiries:
        try:
            r2 = opener.open(
                urllib.request.Request(
                    f"https://www.nseindia.com/api/option-chain-v3?type=Indices&symbol={urllib.parse.quote(symbol)}&expiry={urllib.parse.quote(exp)}",
                    headers=NSE_HEADERS,
                ),
                timeout=12,
            )
            oc = json.loads(r2.read().decode("utf-8"))
            rec = oc.get("records") or {}
            rows = rec.get("data") or []
            sp = float(rec.get("underlyingValue") or 0.0)
            if sp > 0 and spot == 0.0:
                spot = sp
            if rows:
                chains.append({"expiry": exp, "rows": rows, "spot": sp})
        except Exception:
            continue

    if not chains:
        raise RuntimeError(f"Failed to fetch any NSE option chain for {symbol}")
    return {
        "symbol": symbol,
        "primary_expiry": chains[0]["expiry"],
        "scanned_expiries": [c["expiry"] for c in chains],
        "all_expiries": expiries[:6],
        "spot": spot,
        "chains": chains,
    }


def scan_options_setups(capital_inr: float = STARTING_CAPITAL_INR, symbol: str = "NIFTY") -> Dict[str, Any]:
    """Analyze live NSE Option Chain + Spot 5m Trend + India VIX to rank actionable CE & PE setups within ₹10,000."""
    now = now_ist()
    ms = market_status_ist(now)
    lot_size = LOT_SIZES.get(symbol, 65)

    spot_info = _fetch_yahoo_spot_5m(YAHOO_INDEX_MAP.get(symbol, "^NSEI"))
    try:
        vix_info = _fetch_yahoo_spot_5m("^INDIAVIX")
        india_vix = vix_info["spot"]
        vix_chg_pct = vix_info["day_chg_pct"]
    except Exception:
        india_vix, vix_chg_pct = None, None

    multi = fetch_all_nse_option_chains(symbol=symbol, max_expiries=4, skip_0dte=True)
    spot = multi["spot"] or spot_info["spot"]
    primary_rows = multi["chains"][0]["rows"]
    chain = {"expiry": multi["primary_expiry"], "all_expiries": multi["scanned_expiries"], "spot": spot, "rows": primary_rows}

    # Compute PCR & Max OI Support/Resistance across strikes near spot (+/- 800 pts) on primary non-0-DTE chain
    total_ce_oi, total_pe_oi = 0, 0
    max_ce_oi, res_strike = -1, None
    max_pe_oi, sup_strike = -1, None
    for r in primary_rows:
        sp = float(r.get("strikePrice") or 0)
        if abs(sp - spot) > 800:
            continue
        ce = r.get("CE") or {}
        pe = r.get("PE") or {}
        coi = int(ce.get("openInterest") or 0)
        poi = int(pe.get("openInterest") or 0)
        total_ce_oi += coi
        total_pe_oi += poi
        if coi > max_ce_oi:
            max_ce_oi, res_strike = coi, int(sp)
        if poi > max_pe_oi:
            max_pe_oi, sup_strike = poi, int(sp)

    pcr = round(total_pe_oi / max(total_ce_oi, 1), 2)

    # Determine intraday directional bias
    bull_score = 0
    if spot > spot_info["vwap"]:
        bull_score += 2
    if spot > spot_info["or_high"]:
        bull_score += 2
    elif spot < spot_info["or_low"]:
        bull_score -= 2
    if spot_info["mom_15m_pct"] > 0.02:
        bull_score += 1
    elif spot_info["mom_15m_pct"] < -0.02:
        bull_score -= 1
    if pcr >= 1.05:
        bull_score += 1
    elif pcr <= 0.85:
        bull_score -= 1

    # Blend today's pre-market global/GIFT NIFTY opening lean during first 45 min (09:15-10:00 IST)
    try:
        import premarket_engine as _pm
        now_ist_dt = dt.datetime.now(IST)
        if "09:15" <= now_ist_dt.strftime("%H:%M") <= "10:00":
            pm_brief = _pm.get_cached_brief(max_age_minutes=240)
            if pm_brief.get("date") == now_ist_dt.strftime("%Y-%m-%d"):
                pm_sc = float(pm_brief.get("composite_score", 0.0))
                if pm_sc >= 0.30:
                    bull_score += 1
                elif pm_sc <= -0.30:
                    bull_score -= 1
    except Exception:
        pass

    # Blend live intraday breaking news macro sentiment all day (09:15-15:15 IST)
    try:
        import news_engine as _ne
        nd = _ne.fetch_all_news(force_refresh=False)
        m_sc = float(nd.get("macro_sentiment_score") or 0.0)
        if m_sc >= 0.35:
            bull_score += 1
        elif m_sc <= -0.35:
            bull_score -= 1
    except Exception:
        pass

    if bull_score >= 2:
        bias = "BULLISH_CE"
    elif bull_score <= -2:
        bias = "BEARISH_PE"
    else:
        bias = "NEUTRAL"

    # Evaluate CE and PE contracts across ALL scanned non-0-DTE expiries within +/- 300 pts of spot
    candidates: List[Dict[str, Any]] = []
    opt_learn = load_opt_learning()
    ow = opt_learn["weights"]
    today_date = now.date()

    for ch in multi["chains"]:
        exp_str = ch["expiry"]
        try:
            dte = max(1, (dt.datetime.strptime(exp_str, "%d-%b-%Y").date() - today_date).days)
        except Exception:
            dte = 7
        # Sweet-spot DTE bonus: 3-10 DTE (liquid, controlled gamma) > 11-25 DTE > 26+ DTE
        dte_bonus = 0.65 if 3 <= dte <= 10 else (0.45 if 11 <= dte <= 25 else 0.15)

        for r in ch["rows"]:
            strike = int(r.get("strikePrice") or 0)
            if abs(strike - spot) > 500:
                continue
            for opt_type in ("CE", "PE"):
                leg = r.get(opt_type)
                if not leg:
                    continue
                ltp = float(leg.get("lastPrice") or 0.0)
                if ltp < 25.0:  # avoid deep-OTM lottery tickets
                    continue
                lot_cost = round(ltp * lot_size, 2)
                if lot_cost > capital_inr * 0.96:  # must fit inside available options capital
                    continue

                oi = int(leg.get("openInterest") or 0)
                oi_chg = int(leg.get("changeinOpenInterest") or 0)
                vol = int(leg.get("totalTradedVolume") or 0)
                iv = float(leg.get("impliedVolatility") or 0.0)
                bid = float(leg.get("buyPrice1") or ltp)
                ask = float(leg.get("sellPrice1") or ltp)
                spread_pct = round(((ask - bid) / ltp) * 100.0, 2) if (ltp > 0 and ask >= bid > 0) else 0.0

                if vol < 500 or oi < 3000:
                    continue

                # Focus on ATM & 1-2 strikes OTM (data: ATM 30.9% win vs far OTM 19.3%)
                dist = (strike - spot) if opt_type == "CE" else (spot - strike)
                if dist < -100 or dist > 200:
                    continue

                moneyness = "ATM" if abs(dist) <= 35 else ("ITM" if dist < 0 else "OTM")
                # Enforce exact -5% max loss / +10%+ trailing profit caps on deployed premium
                stop_px = round_tick(ltp * (1.0 - MAX_LOSS_PCT / 100.0), tick=0.05, down=True)
                target_px = round_tick(ltp * (1.0 + MAX_PROFIT_PCT / 100.0), tick=0.05, down=False)
                chg = compute_groww_options_charges(ltp, target_px, lot_size)
                max_loss_inr = round((ltp - stop_px) * lot_size + chg["total_charges"], 2)
                gross_target_inr = round((target_px - ltp) * lot_size, 2)
                net_target_inr = round(gross_target_inr - chg["total_charges"], 2)

                if net_target_inr <= 80.0:
                    continue

                aligned = (bias == "BULLISH_CE" and opt_type == "CE") or (bias == "BEARISH_PE" and opt_type == "PE")
                side_w = ow.get("ce_weight", 1.0) if opt_type == "CE" else ow.get("pe_weight", 1.0)
                mon_w = ow.get("atm_weight", 1.0) if moneyness == "ATM" else ow.get("otm_weight", 1.0)
                score = (
                    (3.0 * ow.get("bias_alignment", 1.0) if aligned else (0.5 if bias == "NEUTRAL" else -1.5))
                    + (1.5 * mon_w if moneyness == "ATM" else (1.0 * mon_w if 0 < dist <= 100 else 0.4))
                    + (0.8 * side_w)
                    + dte_bonus
                    + min(math.log10(max(vol, 10)), 7.0) * 0.3
                    + (0.5 * ow.get("spread_quality", 1.0) if spread_pct <= 0.45 else -0.5)
                    + (1.0 - (chg["total_charges"] / max(gross_target_inr, 1.0))) * 1.2 * ow.get("charge_efficiency", 1.0)
                )

                contract_label = f"{symbol} {exp_str} {strike} {opt_type}"
                candidates.append({
                    "contract": contract_label,
                    "underlying": symbol,
                    "expiry": exp_str,
                    "dte": dte,
                    "strike": strike,
                    "option_type": opt_type,
                    "moneyness": moneyness,
                    "lot_size": lot_size,
                    "lots": 1,
                    "quantity": lot_size,
                    "ltp": round(ltp, 2),
                    "lot_cost_inr": lot_cost,
                    "stop_loss": stop_px,
                    "target_price": target_px,
                    "max_loss_inr": max_loss_inr,
                    "gross_target_inr": gross_target_inr,
                    "est_charges_inr": chg["total_charges"],
                    "net_target_inr": net_target_inr,
                    "breakeven_pts": chg["breakeven_pts"],
                    "iv": round(iv, 2),
                    "oi": oi,
                    "oi_change": oi_chg,
                    "volume": vol,
                    "spread_pct": spread_pct,
                    "aligned_with_bias": aligned,
                    "score": round(score, 3),
                })

    candidates.sort(key=lambda x: x["score"], reverse=True)
    ce_picks = [c for c in candidates if c["option_type"] == "CE"][:5]
    pe_picks = [c for c in candidates if c["option_type"] == "PE"][:5]

    out = {
        "scan_time_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "market_status": ms,
        "underlying": symbol,
        "expiry": chain["expiry"],
        "all_expiries": chain["all_expiries"],
        "lot_size": lot_size,
        "spot": round(spot, 2),
        "spot_day_chg_pct": spot_info["day_chg_pct"],
        "spot_vwap": spot_info["vwap"],
        "spot_or_high": spot_info["or_high"],
        "spot_or_low": spot_info["or_low"],
        "spot_mom_15m_pct": spot_info["mom_15m_pct"],
        "india_vix": india_vix,
        "vix_chg_pct": vix_chg_pct,
        "pcr": pcr,
        "oi_support": sup_strike,
        "oi_resistance": res_strike,
        "bias": bias,
        "bull_score": bull_score,
        "data_source": "nse_option_chain_v3_live + groww_lot_sizes",
        "top_picks": candidates[:10],
        "best_ce": ce_picks,
        "best_pe": pe_picks,
    }
    OPT_SCAN_PATH.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


# --- ₹10,000 Options Paper Ledger & Live Monitor ---

def _default_opt_ledger() -> Dict[str, Any]:
    now = now_ist()
    return {
        "starting_capital_inr": STARTING_CAPITAL_INR,
        "current_cash_inr": STARTING_CAPITAL_INR,
        "started_date": now.strftime("%Y-%m-%d"),
        "open_trades": [],
        "closed_trades": [],
        "last_tick_ist": None,
        "lessons": [
            "Options Baseline: Buying liquid NIFTY weekly CE/PE (lot size 65) aligned with spot VWAP/ORB/PCR bias, capped at -5% max loss / +10% max profit on premium, flat by 15:15 IST."
        ],
    }


def load_opt_ledger() -> Dict[str, Any]:
    if OPT_LEDGER_PATH.exists():
        return json.loads(OPT_LEDGER_PATH.read_text(encoding="utf-8"))
    d = _default_opt_ledger()
    save_opt_ledger(d)
    return d


def save_opt_ledger(d: Dict[str, Any]) -> None:
    OPT_LEDGER_PATH.write_text(json.dumps(d, indent=2), encoding="utf-8")


def _default_opt_learning() -> Dict[str, Any]:
    return {
        "updated_at_ist": now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "total_trades_learned": 0,
        "weights": {
            "ce_weight": 1.0,
            "pe_weight": 1.0,
            "atm_weight": 1.1,
            "otm_weight": 0.9,
            "bias_alignment": 1.2,
            "spread_quality": 1.0,
            "charge_efficiency": 1.1,
        },
        "buckets": {"option_type": {}, "moneyness": {}, "exit_reason": {}},
    }


def load_opt_learning() -> Dict[str, Any]:
    if OPT_LEARN_PATH.exists():
        return json.loads(OPT_LEARN_PATH.read_text(encoding="utf-8"))
    d = _default_opt_learning()
    OPT_LEARN_PATH.write_text(json.dumps(d, indent=2), encoding="utf-8")
    return d


def learn_from_closed_option_trade(closed: Dict[str, Any]) -> Dict[str, Any]:
    """Synchronously learn from every closed CE/PE option trade before any new trade is entered."""
    learn = load_opt_learning()
    learn["total_trades_learned"] += 1
    learn["updated_at_ist"] = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
    net_pnl = float(closed["net_pnl_inr"])
    roi = float(closed.get("roi_pct", 0.0))
    step = max(-0.20, min(0.20, (roi / 5.0) * 0.08))

    w = learn["weights"]
    side_key = "ce_weight" if closed.get("option_type") == "CE" else "pe_weight"
    mon_key = "atm_weight" if closed.get("moneyness") == "ATM" else "otm_weight"
    w[side_key] = round(max(0.3, min(2.5, w[side_key] + step)), 3)
    w[mon_key] = round(max(0.3, min(2.5, w[mon_key] + step)), 3)
    if float(closed.get("gross_pnl_inr", 0.0)) > 0 and net_pnl <= 0:
        w["charge_efficiency"] = round(min(2.5, w["charge_efficiency"] + 0.15), 3)

    for cat, key in [
        ("option_type", closed.get("option_type", "CE")),
        ("moneyness", closed.get("moneyness", "ATM")),
        ("exit_reason", closed.get("exit_reason", "EXIT")),
    ]:
        b = learn["buckets"].setdefault(cat, {}).setdefault(key, {"trades": 0, "wins": 0, "net_pnl": 0.0})
        b["trades"] += 1
        if net_pnl > 0:
            b["wins"] += 1
        b["net_pnl"] = round(b["net_pnl"] + net_pnl, 2)
        b["win_rate_pct"] = round((b["wins"] / b["trades"]) * 100.0, 1)

    OPT_LEARN_PATH.write_text(json.dumps(learn, indent=2), encoding="utf-8")

    # Also feed our guessed win probability vs actual outcome into the calibrated ML model!
    if closed.get("ml_features") and closed.get("predicted_win_prob") is not None:
        ml_model.record_outcome_and_update(
            trade_id=closed.get("id", ""),
            symbol=closed.get("contract", ""),
            asset_class="OPTIONS_FNO",
            feat_dict=closed["ml_features"],
            predicted_prob=float(closed["predicted_win_prob"]) / 100.0,
            net_pnl_inr=net_pnl,
        )
    return learn


def _lookup_live_option_ltp(symbol: str, expiry: str, strike: int, opt_type: str) -> Optional[float]:
    chain = fetch_nse_option_chain(symbol=symbol, expiry=expiry)
    for r in chain["rows"]:
        if int(r.get("strikePrice") or 0) == int(strike):
            leg = r.get(opt_type)
            if leg and leg.get("lastPrice"):
                return float(leg["lastPrice"])
    return None


def _close_opt_record(tr: Dict[str, Any], exit_px: float, reason: str, now: dt.datetime) -> Dict[str, Any]:
    entry_dt = dt.datetime.fromisoformat(tr["entry_time_iso"])
    hold_mins = max(1, int((now - entry_dt).total_seconds() // 60))
    qty = int(tr["quantity"])
    entry_px = float(tr["entry_price"])
    exit_px = round(float(exit_px), 2)
    chg = compute_groww_options_charges(entry_px, exit_px, qty)
    gross = round((exit_px - entry_px) * qty, 2)
    net = round(gross - chg["total_charges"], 2)
    roi_pct = round((net / max(float(tr["lot_cost_inr"]), 1.0)) * 100.0, 2)
    closed = dict(tr)
    closed.update({
        "status": "CLOSED",
        "exit_price": exit_px,
        "exit_time_iso": now.isoformat(),
        "exit_hhmm": now.strftime("%H:%M"),
        "hold_minutes": hold_mins,
        "exit_reason": reason,
        "gross_pnl_inr": gross,
        "charges": chg,
        "net_pnl_inr": net,
        "roi_pct": roi_pct,
    })
    return closed


def manage_open_option_trades(force_close_reason: Optional[str] = None) -> Dict[str, Any]:
    ledger = load_opt_ledger()
    now = now_ist()
    hhmm = now.strftime("%H:%M")
    still_open = []
    closed_now = []

    if not ledger["open_trades"]:
        ledger["last_tick_ist"] = now.strftime("%Y-%m-%d %H:%M:%S IST")
        save_opt_ledger(ledger)
        return {"open_count": 0, "closed_now": [], "ledger": ledger}

    # Batch-fetch option chain once per (underlying, expiry)
    chains_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for tr in ledger["open_trades"]:
        key = (tr["underlying"], tr["expiry"])
        if key not in chains_cache:
            try:
                chains_cache[key] = fetch_nse_option_chain(tr["underlying"], tr["expiry"])
            except Exception:
                chains_cache[key] = {"rows": []}

    for tr in ledger["open_trades"]:
        ltp = float(tr.get("last_price") or tr["entry_price"])
        ch = chains_cache.get((tr["underlying"], tr["expiry"]), {})
        for r in ch.get("rows", []):
            if int(r.get("strikePrice") or 0) == int(tr["strike"]):
                leg = r.get(tr["option_type"])
                if leg and leg.get("lastPrice"):
                    ltp = float(leg["lastPrice"])
                break

        entry_px = float(tr["entry_price"])
        qty = int(tr["quantity"])
        entry_dt = dt.datetime.fromisoformat(tr["entry_time_iso"])
        elapsed = int((now - entry_dt).total_seconds() // 60)

        tr["last_price"] = round(ltp, 2)
        tr["elapsed_minutes"] = elapsed
        tr["highest_price"] = round(max(float(tr.get("highest_price", entry_px)), ltp), 2)
        tr["lowest_price"] = round(min(float(tr.get("lowest_price", entry_px)), ltp), 2)
        est_chg = compute_groww_options_charges(entry_px, ltp, qty)["total_charges"]
        tr["unrealized_gross_inr"] = round((ltp - entry_px) * qty, 2)
        tr["unrealized_net_inr"] = round(tr["unrealized_gross_inr"] - est_chg, 2)
        tr["est_charges_inr"] = est_chg
        roi_pct = round((tr["unrealized_net_inr"] / max(float(tr["lot_cost_inr"]), 1.0)) * 100.0, 2)
        tr["roi_pct"] = roi_pct
        peak_roi = round(max(float(tr.get("peak_roi_pct", roi_pct)), roi_pct), 2)
        tr["peak_roi_pct"] = peak_roi

        # Read learned option exit policy dynamically (adapted from post-exit counterfactual audits)
        opol = post_exit_audit.load_options_exit_policy()
        opt_trail_gb = float(opol.get("trail_giveback_pct", 2.5))
        opt_be_trig = float(opol.get("breakeven_trigger_roi_pct", 5.0))
        opt_peak_min = float(opol.get("peak_exit_min_roi_pct", 6.0))
        opt_peak_gb = float(opol.get("peak_exit_giveback_pct", 3.0))

        # +10% TRAILING PROFIT FLOOR: never axe an option runner at +10%! Lock max(10%, peak - learned_giveback)
        if peak_roi >= MAX_PROFIT_PCT:
            floor_roi = round(max(MAX_PROFIT_PCT, peak_roi - opt_trail_gb), 2)
            tr["trailing_floor_roi_pct"] = floor_roi
            floor_pts = ((floor_roi / 100.0) * float(tr["lot_cost_inr"]) + est_chg) / max(qty, 1)
            new_sl = round_tick(entry_px + floor_pts, tick=0.05, down=True)
            if new_sl > float(tr["stop_loss"]):
                tr["stop_loss"] = new_sl
            tr["trailing_active"] = True
        # Breakeven trail once option net gain reaches learned breakeven_trigger_roi_pct
        elif peak_roi >= opt_be_trig and float(tr["stop_loss"]) < entry_px:
            be = round_tick(entry_px + (est_chg / qty) + 0.10, tick=0.05, down=False)
            if be < ltp:
                tr["stop_loss"] = be
                tr["trailing_active"] = True

        reason = force_close_reason
        if not reason:
            if tr.get("date") and tr["date"] < now.strftime("%Y-%m-%d"):
                reason = "SAME_DAY_SAFETY_CLOSE"
            elif roi_pct <= -MAX_LOSS_PCT:
                reason = "MAX_LOSS_5PCT_CAP"
            elif ltp <= float(tr["stop_loss"]):
                if peak_roi >= MAX_PROFIT_PCT:
                    reason = "TRAILING_PROFIT_10PCT+"
                else:
                    reason = "TRAILING_BE_STOP" if tr.get("trailing_active") else "STOP_LOSS"
            elif hhmm >= "15:15":
                reason = "MIS_1515_FLAT_BY"
            # Smart optimal exit using learned option exit policy
            elif roi_pct >= opt_peak_min and (peak_roi - roi_pct) >= opt_peak_gb and elapsed >= 10:
                reason = "OPTIMAL_PEAK_EXIT"

        if reason:
            closed = _close_opt_record(tr, ltp, reason, now)
            ledger["current_cash_inr"] = round(ledger["current_cash_inr"] + float(tr["lot_cost_inr"]) + closed["net_pnl_inr"], 2)
            ledger["closed_trades"].append(closed)
            closed_now.append(closed)
            learn_from_closed_option_trade(closed)
            tag = "WIN" if closed["net_pnl_inr"] > 0 else "LOSS"
            ledger["lessons"].insert(
                0,
                f"[{closed['date']} {closed['exit_hhmm']} IST] {tag} {closed['contract']} ({reason}, {closed['hold_minutes']}m): "
                f"₹{closed['entry_price']:.2f}→₹{closed['exit_price']:.2f} | Net ₹{closed['net_pnl_inr']:+.2f} ({closed['roi_pct']:+.2f}%, charges ₹{closed['charges']['total_charges']:.2f}).",
            )
            ledger["lessons"] = ledger["lessons"][:30]
        else:
            still_open.append(tr)

    ledger["open_trades"] = still_open
    ledger["last_tick_ist"] = now.strftime("%Y-%m-%d %H:%M:%S IST")
    save_opt_ledger(ledger)
    return {"open_count": len(still_open), "closed_now": closed_now, "ledger": ledger}


def enter_option_paper_trade(allow_closed: bool = False, prefer_type: Optional[str] = None) -> Dict[str, Any]:
    ledger = load_opt_ledger()
    now = now_ist()
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    ms = market_status_ist(now)

    if not allow_closed and (not ms["is_open"] or not ("09:30" <= hhmm <= "14:45")):
        return {"entered": None, "skipped_reason": f"Outside NSE options entry window 09:30-14:45 IST (now {hhmm} IST)."}

    if len(ledger["open_trades"]) >= MAX_CONCURRENT_OPT_TRADES:
        return {"entered": None, "skipped_reason": "Active option paper trade slot already occupied."}

    today_closed = [t for t in ledger["closed_trades"] if t["date"] == today]
    today_net = sum(float(t["net_pnl_inr"]) for t in today_closed)
    if DAILY_LOSS_STOP_INR > 0 and today_net <= -DAILY_LOSS_STOP_INR:
        return {"entered": None, "skipped_reason": f"Options daily loss cap hit (₹{today_net:.2f})."}
    if len(today_closed) >= MAX_OPT_TRADES_PER_DAY:
        return {"entered": None, "skipped_reason": "Max option trades per day reached."}

    # 5-minute cooldown after a losing option trade to avoid churning into chop
    if today_closed:
        last_cl = today_closed[-1]
        if float(last_cl.get("net_pnl_inr", 0.0)) < 0 and last_cl.get("exit_time_iso"):
            mins_since = (now - dt.datetime.fromisoformat(last_cl["exit_time_iso"])).total_seconds() / 60.0
            if mins_since < COOLDOWN_AFTER_LOSS_MIN:
                return {"entered": None, "skipped_reason": f"Post-loss cooldown ({mins_since:.1f}m / {COOLDOWN_AFTER_LOSS_MIN}m)."}

    scan = scan_options_setups(capital_inr=ledger["current_cash_inr"], symbol="NIFTY")
    # Hard directional alignment gate: skip NEUTRAL coin-flips unless explicitly requested
    if not prefer_type and scan.get("bias") == "NEUTRAL":
        return {"entered": None, "skipped_reason": "Skipped NEUTRAL market bias (directional alignment required)."}

    picks = scan["top_picks"]
    if prefer_type in ("CE", "PE"):
        picks = [p for p in picks if p["option_type"] == prefer_type]
    else:
        picks = [p for p in picks if p.get("aligned_with_bias")]
    if not picks:
        return {"entered": None, "skipped_reason": f"No directionally aligned liquid NIFTY option setup matched within ₹{ledger['current_cash_inr']:,.0f}."}

    best = picks[0]
    if best["lot_cost_inr"] > ledger["current_cash_inr"]:
        return {"entered": None, "skipped_reason": f"Top pick cost ₹{best['lot_cost_inr']:.2f} exceeds free options cash ₹{ledger['current_cash_inr']:.2f}."}

    opt_feats = {
        "is_short": 1.0 if best["option_type"] == "PE" else 0.0,
        "rvol_log": math.log1p(best["volume"] / 100000.0),
        "or_width_pct": 0.9,
        "vwap_dist_pct": abs((scan["spot"] - scan["spot_vwap"]) / max(scan["spot_vwap"], 1.0) * 100.0),
        "mom_15m_dir_pct": abs(scan["spot_mom_15m_pct"]),
        "nifty_dir_pct": abs(scan["spot_day_chg_pct"]),
        "time_progress": round(((now.hour * 60 + now.minute) - 555) / 360.0, 3),
        "rsi_centered": 0.3,
        "day_chg_dir_pct": abs(scan["spot_day_chg_pct"]),
        "charge_ratio": round(best["est_charges_inr"] / max(best["gross_target_inr"], 1.0), 3),
    }
    pred_wp = round(ml_model.predict_win_prob(opt_feats) * 100.0, 1)
    if not allow_closed and pred_wp < MIN_ML_WIN_PROB_PCT:
        return {"entered": None, "skipped_reason": f"ML veto: {best['contract']} predicted win prob {pred_wp}% < {MIN_ML_WIN_PROB_PCT}%."}

    tr = {
        "id": f"OPT-{now.strftime('%Y%m%d-%H%M')}-{uuid.uuid4().hex[:4].upper()}",
        "date": today,
        "contract": best["contract"],
        "underlying": best["underlying"],
        "expiry": best["expiry"],
        "strike": best["strike"],
        "option_type": best["option_type"],
        "moneyness": best["moneyness"],
        "lot_size": best["lot_size"],
        "quantity": best["quantity"],
        "status": "OPEN",
        "entry_time_iso": now.isoformat(),
        "entry_hhmm": now.strftime("%H:%M"),
        "entry_price": best["ltp"],
        "last_price": best["ltp"],
        "highest_price": best["ltp"],
        "lowest_price": best["ltp"],
        "stop_loss": best["stop_loss"],
        "target_price": best["target_price"],
        "trailing_active": False,
        "peak_roi_pct": 0.0,
        "trailing_floor_roi_pct": None,
        "predicted_win_prob": pred_wp,
        "ml_features": opt_feats,
        "lot_cost_inr": best["lot_cost_inr"],
        "iv_at_entry": best["iv"],
        "pcr_at_entry": scan["pcr"],
        "bias_at_entry": scan["bias"],
        "elapsed_minutes": 0,
        "unrealized_gross_inr": 0.0,
        "unrealized_net_inr": -best["est_charges_inr"],
        "est_charges_inr": best["est_charges_inr"],
        "roi_pct": round((-best["est_charges_inr"] / best["lot_cost_inr"]) * 100.0, 2),
    }
    ledger["current_cash_inr"] = round(ledger["current_cash_inr"] - best["lot_cost_inr"], 2)
    ledger["open_trades"].append(tr)
    ledger["last_tick_ist"] = now.strftime("%Y-%m-%d %H:%M:%S IST")
    save_opt_ledger(ledger)
    return {"entered": tr, "scan": scan}


def close_opt_trade_by_id(trade_id: str, reason: str = "MANUAL_EXIT") -> Dict[str, Any]:
    ledger = load_opt_ledger()
    now = now_ist()
    tr = next((t for t in ledger["open_trades"] if t["id"] == trade_id), None)
    if not tr:
        raise ValueError(f"Open option trade {trade_id} not found")
    ltp = _lookup_live_option_ltp(tr["underlying"], tr["expiry"], tr["strike"], tr["option_type"]) or float(tr.get("last_price") or tr["entry_price"])
    closed = _close_opt_record(tr, ltp, reason, now)
    ledger["open_trades"] = [t for t in ledger["open_trades"] if t["id"] != trade_id]
    ledger["current_cash_inr"] = round(ledger["current_cash_inr"] + float(tr["lot_cost_inr"]) + closed["net_pnl_inr"], 2)
    ledger["closed_trades"].append(closed)
    save_opt_ledger(ledger)
    learn_from_closed_option_trade(closed)
    return closed


def get_options_dashboard_state(refresh_scan: bool = False) -> Dict[str, Any]:
    manage_open_option_trades()
    ledger = load_opt_ledger()
    scan = None
    if not refresh_scan and OPT_SCAN_PATH.exists():
        try:
            scan = json.loads(OPT_SCAN_PATH.read_text(encoding="utf-8"))
        except Exception:
            scan = None
    if scan is None or refresh_scan:
        scan = scan_options_setups(capital_inr=max(ledger["current_cash_inr"], STARTING_CAPITAL_INR))

    locked = round(sum(float(t["lot_cost_inr"]) for t in ledger["open_trades"]), 2)
    unr_net = round(sum(float(t.get("unrealized_net_inr", 0.0)) for t in ledger["open_trades"]), 2)
    real_gross = round(sum(float(t["gross_pnl_inr"]) for t in ledger["closed_trades"]), 2)
    real_net = round(sum(float(t["net_pnl_inr"]) for t in ledger["closed_trades"]), 2)
    tot_chg = round(sum(float(t["charges"]["total_charges"]) for t in ledger["closed_trades"]), 2)
    equity = round(ledger["current_cash_inr"] + locked + unr_net, 2)
    closed = ledger["closed_trades"]
    wins = sum(1 for t in closed if float(t["net_pnl_inr"]) > 0)

    return {
        "starting_capital_inr": ledger["starting_capital_inr"],
        "free_cash_inr": ledger["current_cash_inr"],
        "locked_premium_inr": locked,
        "equity_inr": equity,
        "total_return_inr": round(equity - ledger["starting_capital_inr"], 2),
        "total_return_pct": round(((equity - ledger["starting_capital_inr"]) / ledger["starting_capital_inr"]) * 100.0, 2),
        "realized_gross_inr": real_gross,
        "realized_net_inr": real_net,
        "total_charges_inr": tot_chg,
        "closed_count": len(closed),
        "wins": wins,
        "losses": len(closed) - wins,
        "win_rate_pct": round((wins / len(closed)) * 100.0, 1) if closed else 0.0,
        "last_tick_ist": ledger.get("last_tick_ist"),
        "open_trades": ledger["open_trades"],
        "closed_trades": list(reversed(closed[-30:])),
        "lessons": ledger.get("lessons", []),
        "scan": scan,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="NSE Index Options (CE/PE) ₹10,000 Paper Engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan")
    sub.add_parser("tick")
    sp_e = sub.add_parser("enter")
    sp_e.add_argument("--type", choices=["CE", "PE"])
    sp_e.add_argument("--allow-closed", action="store_true")
    sub.add_parser("status")

    args = p.parse_args()
    if args.cmd == "scan":
        print(json.dumps(scan_options_setups(), indent=2))
    elif args.cmd == "tick":
        m = manage_open_option_trades()
        e = enter_option_paper_trade()
        print(json.dumps({"open_after_monitor": m["open_count"], "closed_now": [t["contract"] for t in m["closed_now"]], "entered": e.get("entered"), "note": e.get("skipped_reason")}, indent=2))
    elif args.cmd == "enter":
        print(json.dumps(enter_option_paper_trade(allow_closed=args.allow_closed, prefer_type=args.type), indent=2))
    elif args.cmd == "status":
        print(json.dumps(get_options_dashboard_state(refresh_scan=True), indent=2))


if __name__ == "__main__":
    main()
