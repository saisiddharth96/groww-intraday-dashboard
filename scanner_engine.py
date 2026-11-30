"""NSE/BSE Top-500 Same-Day MIS Intraday Scanner + Live Groww Leverage + Time Machine."""

from __future__ import annotations

import concurrent.futures
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import random
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

LOCAL_PLUGIN_SERVER = Path(__file__).resolve().parent / "groww-trader-plugin" / "server"
PLUGIN_SERVER = Path(os.path.expanduser("~")) / ".gemini" / "config" / "plugins" / "groww-trader" / "server"
for _srv in (PLUGIN_SERVER, LOCAL_PLUGIN_SERVER):
    if _srv.exists() and str(_srv) not in sys.path:
        sys.path.insert(0, str(_srv))

from groww_client import GrowwSession, IST, market_status_ist, now_ist, sanitize_json

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)


def round_tick(price: float, tick: float = 0.05, down: bool = True) -> float:
    if tick <= 0:
        tick = 0.05
    steps = math.floor(price / tick) if down else math.ceil(price / tick)
    return round(steps * tick, 2)


def load_nifty500_universe(force_refresh: bool = False) -> List[Dict[str, str]]:
    cache_path = DATA_DIR / "nifty500.json"
    if not force_refresh and cache_path.exists():
        age_days = (time.time() - cache_path.stat().st_mtime) / 86400.0
        if age_days < 7.0:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if len(data) >= 400:
                return data

    urls = [
        "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
        "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    ]
    for url in urls:
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                txt = resp.read().decode("utf-8", errors="ignore")
            rows: List[Dict[str, str]] = []
            for row in csv.DictReader(io.StringIO(txt)):
                sym = (row.get("Symbol") or "").strip().upper()
                if sym and row.get("Series", "EQ").strip().upper() == "EQ":
                    rows.append({
                        "symbol": sym,
                        "company": (row.get("Company Name") or "").strip(),
                        "industry": (row.get("Industry") or "").strip(),
                    })
            if len(rows) >= 400:
                cache_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
                return rows
        except Exception:
            continue

    if cache_path.exists():
        return json.loads(cache_path.read_text(encoding="utf-8"))
    raise RuntimeError("Could not download NIFTY 500 symbol list from NSE archives.")


def _fetch_spark_batch(symbols_ns: List[str], interval: str, range_str: str) -> Dict[str, Any]:
    qs = urllib.parse.urlencode({
        "symbols": ",".join(symbols_ns),
        "interval": interval,
        "range": range_str,
        "indicators": "close",
        "includeTimestamps": "true",
        "includePrePost": "false",
    })
    url = f"https://query1.finance.yahoo.com/v7/finance/spark?{qs}"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out: Dict[str, Any] = {}
    for item in data.get("spark", {}).get("result", []) or []:
        sym = item.get("symbol")
        rlist = item.get("response") or []
        if sym and rlist:
            out[sym] = rlist[0]
    return out


def _fetch_all_spark(symbols_ns: List[str], interval: str, range_str: str, batch_size: int = 20) -> Dict[str, Any]:
    batches = [symbols_ns[i : i + batch_size] for i in range(0, len(symbols_ns), batch_size)]
    merged: Dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(_fetch_spark_batch, b, interval, range_str) for b in batches]
        for fut in concurrent.futures.as_completed(futs):
            try:
                merged.update(fut.result())
            except Exception:
                pass
    return merged


def _fetch_chart_5m_60d(symbol_ns: str) -> Optional[Dict[str, Any]]:
    qs = urllib.parse.urlencode({"interval": "5m", "range": "60d", "includePrePost": "false"})
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol_ns)}?{qs}"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        return (raw.get("chart", {}).get("result") or [None])[0]
    except Exception:
        return None


def fetch_groww_mis_margin(session: GrowwSession, symbol: str, ltp: float, exchange: str = "NSE") -> Dict[str, Any]:
    """Query Groww's live get_order_margin_details for 1 MIS share to get exact broker leverage."""
    order = [{
        "trading_symbol": symbol,
        "transaction_type": "BUY",
        "quantity": 1,
        "price": round(ltp, 2),
        "order_type": "MARKET",
        "product": "MIS",
        "exchange": exchange,
    }]
    try:
        res = sanitize_json(session.call("get_order_margin_details", "CASH", order, timeout=10))
        mis_margin = float(res.get("cash_mis_margin_required") or 0.0)
        total_req = float(res.get("total_requirement") or mis_margin)
        charges = float(res.get("brokerage_and_charges") or 0.0)
        if mis_margin > 0:
            lev = round(ltp / mis_margin, 2)
            return {
                "mis_eligible": lev > 1.05,
                "mis_margin_per_share": round(mis_margin, 2),
                "total_req_per_share": round(total_req, 2),
                "charges_per_share_est": round(charges, 4),
                "mis_leverage": lev,
                "margin_source": "groww_live",
            }
    except Exception as e:
        return {
            "mis_eligible": False,
            "mis_margin_per_share": round(ltp, 2),
            "total_req_per_share": round(ltp, 2),
            "charges_per_share_est": 0.0,
            "mis_leverage": 1.0,
            "margin_source": f"fallback_1x ({e})",
        }
    return {
        "mis_eligible": False,
        "mis_margin_per_share": round(ltp, 2),
        "total_req_per_share": round(ltp, 2),
        "charges_per_share_est": 0.0,
        "mis_leverage": 1.0,
        "margin_source": "fallback_1x",
    }


def estimate_intraday_charges(notional: float) -> float:
    """Rough Groww NSE MIS round-trip charges (brokerage min(20, 0.05%)*2 + STT 0.025% sell + txn/SEBI/stamp/GST)."""
    brok_one = min(20.0, max(5.0, notional * 0.0005))
    brok = brok_one * 2.0
    stt = notional * 0.00025
    exch = notional * 2.0 * 0.0000325
    sebi = notional * 2.0 * 0.000001
    stamp = notional * 0.00003
    gst = (brok + exch + sebi) * 0.18
    return round(brok + stt + exch + sebi + stamp + gst, 2)


def _deep_analyze_stock(
    sym: str,
    meta_info: Dict[str, Any],
    daily_info: Dict[str, Any],
    session: GrowwSession,
    available_cash: float,
    max_loss_inr: float,
    cash_buffer_pct: float,
    intraday_mode: bool,
) -> Optional[Dict[str, Any]]:
    res = _fetch_chart_5m_60d(f"{sym}.NS")
    exch = "NSE"
    if not res:
        res = _fetch_chart_5m_60d(f"{sym}.BO")
        exch = "BSE"
    if not res:
        return None

    ts_list = res.get("timestamp") or []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []

    bars: List[Dict[str, Any]] = []
    for i, ts in enumerate(ts_list):
        if i >= len(closes) or closes[i] is None or opens[i] is None or highs[i] is None or lows[i] is None:
            continue
        t = dt.datetime.fromtimestamp(ts, tz=IST)
        bars.append({
            "date": t.strftime("%Y-%m-%d"),
            "hhmm": t.strftime("%H:%M"),
            "open": round(float(opens[i]), 2),
            "high": round(float(highs[i]), 2),
            "low": round(float(lows[i]), 2),
            "close": round(float(closes[i]), 2),
            "volume": int(vols[i] or 0) if i < len(vols) else 0,
        })

    if len(bars) < 50:
        return None

    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for b in bars:
        if "09:15" <= b["hhmm"] <= "15:15":
            by_day.setdefault(b["date"], []).append(b)

    dates = sorted(by_day.keys())
    if not dates:
        return None
    today_date = dates[-1]
    today_bars = by_day[today_date]
    or_bars = [b for b in today_bars if b["hhmm"] < "09:30"]
    post_bars = [b for b in today_bars if b["hhmm"] >= "09:30"]
    if len(or_bars) < 2 or not post_bars:
        return None

    or_high = round(max(b["high"] for b in or_bars), 2)
    or_low = round(min(b["low"] for b in or_bars), 2)
    or_mid = round((or_high + or_low) / 2.0, 2)
    day_vol = sum(b["volume"] for b in today_bars)
    last_bar = post_bars[-1]
    ltp = round(last_bar["close"], 2)
    cur_hhmm = last_bar["hhmm"]

    first_break = next((b for b in post_bars if b["close"] > or_high), None)
    if intraday_mode and (not first_break or ltp <= or_high):
        return None

    # Relative volume vs 20-day same-time average
    past_vols = []
    for d in dates[-21:-1]:
        v = sum(b["volume"] for b in by_day[d] if b["hhmm"] <= cur_hhmm)
        if v > 0:
            past_vols.append(v)
    rel_vol = round(day_vol / (sum(past_vols) / len(past_vols)), 2) if past_vols else 1.0
    turnover_cr = round((day_vol * ltp) / 1e7, 2)

    tick = 0.05 if ltp < 1000 else 0.10
    entry = ltp
    stop = round_tick(or_mid, tick=tick, down=True)
    stop_rule = "OR_MID"
    recent_low = min(b["low"] for b in post_bars[-6:])
    if stop >= entry or (entry - stop) / entry > 0.03:
        cand = round_tick(min(or_high, recent_low), tick=tick, down=True)
        if cand < entry:
            stop = cand
            stop_rule = "SWING_ORH"
        else:
            stop = round_tick(entry * 0.985, tick=tick, down=True)
            stop_rule = "1.5PCT_STOP"

    risk_per_share = round(entry - stop, 2)
    risk_pct = round((risk_per_share / entry) * 100.0, 2)
    if risk_per_share <= 0 or risk_pct < 0.25 or risk_pct > 3.8:
        return None

    target_15r = round_tick(entry + 1.5 * risk_per_share, tick=tick, down=False)
    target_2r = round_tick(entry + 2.0 * risk_per_share, tick=tick, down=False)

    # Time Machine (3,000 Monte Carlo replays from current bar to 15:15 IST)
    step_returns = []
    for d_bars in by_day.values():
        for i in range(1, len(d_bars)):
            pc = d_bars[i - 1]["close"]
            if pc > 0:
                c = d_bars[i]
                step_returns.append((c["high"] / pc, c["low"] / pc, c["close"] / pc))

    eh, em = [int(x) for x in cur_hhmm.split(":")]
    rem_min = max((15 * 60 + 15) - (eh * 60 + em), 15) if intraday_mode else 345
    n_steps = max(rem_min // 5, 3)

    rng = random.Random(19)
    replays = 3000
    hit_t, hit_s, neither = 0, 0, 0
    r_vals: List[float] = []
    for _ in range(replays):
        px = entry
        out_r = None
        for _s in range(n_steps):
            hr, lr, cr = rng.choice(step_returns)
            if px * lr <= stop:
                hit_s += 1
                out_r = -1.0
                break
            if px * hr >= target_2r:
                hit_t += 1
                out_r = 2.0
                break
            px = px * cr
        if out_r is None:
            neither += 1
            out_r = (px - entry) / risk_per_share
        r_vals.append(out_r)

    avg_r = round(sum(r_vals) / len(r_vals), 3)
    p_target = round(hit_t / replays * 100.0, 1)
    p_stop = round(hit_s / replays * 100.0, 1)

    # Historical ORB check
    h_fired, h_win, h_loss = 0, 0, 0
    for d in dates[:-1]:
        db = by_day[d]
        ob = [b for b in db if b["hhmm"] < "09:30"]
        pb = [b for b in db if b["hhmm"] >= "09:30"]
        if len(ob) < 2 or not pb:
            continue
        oh = max(b["high"] for b in ob)
        ol = min(b["low"] for b in ob)
        ti = next((idx for idx, b in enumerate(pb) if b["close"] > oh), None)
        if ti is None:
            continue
        he = pb[ti]["close"]
        hs = (oh + ol) / 2.0
        if hs >= he:
            continue
        ht = he + 2.0 * (he - hs)
        h_fired += 1
        for fb in pb[ti + 1 :]:
            if fb["low"] <= hs:
                h_loss += 1
                break
            if fb["high"] >= ht:
                h_win += 1
                break

    # Live Groww MIS margin & leverage!
    mis_info = fetch_groww_mis_margin(session, sym, entry, exchange=exch)
    spendable_cash = available_cash * (1.0 - cash_buffer_pct)
    margin_per_sh = max(float(mis_info["total_req_per_share"]), 0.01)
    max_shares_margin = int(math.floor(spendable_cash / margin_per_sh))
    max_shares_risk = int(math.floor(max_loss_inr / risk_per_share))
    rec_shares = min(max_shares_margin, max_shares_risk)
    binding = "mis_margin" if max_shares_margin <= max_shares_risk else "max_loss_limit"

    notional = round(rec_shares * entry, 2)
    margin_used = round(rec_shares * margin_per_sh, 2)
    max_loss_pos = round(rec_shares * risk_per_share, 2)
    profit_15r = round(rec_shares * (target_15r - entry), 2)
    profit_2r = round(rec_shares * (target_2r - entry), 2)
    est_charges = estimate_intraday_charges(notional) if rec_shares > 0 else 0.0
    net_profit_2r = round(profit_2r - est_charges, 2)

    above_orh_pct = round(((ltp - or_high) / or_high) * 100.0, 2)
    day_chg_pct = daily_info.get("day_chg_pct", 0.0)
    setups = []
    if first_break and ltp > or_high:
        setups.append("ORB_LONG")
    if daily_info.get("breakout_20d"):
        setups.append("20D_BREAKOUT")
    if daily_info.get("reclaimed_20dma"):
        setups.append("RECLAIMED_20DMA")
    if rel_vol >= 1.5:
        setups.append("HIGH_RVOL")
    if mis_info["mis_leverage"] >= 4.0:
        setups.append(f"{mis_info['mis_leverage']:.0f}X_MIS")
    elif mis_info["mis_eligible"]:
        setups.append(f"{mis_info['mis_leverage']:.1f}X_MIS")

    ext_penalty = max(0.0, above_orh_pct - 2.0) * 0.4
    lev_bonus = 1.0 if mis_info["mis_leverage"] >= 4.0 else (0.4 if mis_info["mis_eligible"] else -1.0)
    fit_bonus = 0.6 if rec_shares >= 1 else -0.8
    score = (
        avg_r * 3.0
        + min(rel_vol, 4.0) * 0.55
        + lev_bonus
        + fit_bonus
        + (0.8 if daily_info.get("breakout_20d") else 0.0)
        + (0.4 if daily_info.get("reclaimed_20dma") else 0.0)
        + (0.4 if turnover_cr >= 20.0 else 0.0)
        - ext_penalty
    )

    groww_payload = {
        "trading_symbol": sym,
        "exchange": exch,
        "segment": "CASH",
        "transaction_type": "BUY",
        "quantity": max(rec_shares, 1),
        "order_type": "MARKET",
        "product": "MIS",
        "validity": "DAY",
        "price": 0.0,
    }
    fp = hashlib.sha256(json.dumps(groww_payload, sort_keys=True).encode()).hexdigest()[:16]

    return {
        "symbol": sym,
        "company": meta_info.get("company", ""),
        "industry": meta_info.get("industry", ""),
        "exchange": exch,
        "date": today_date,
        "last_time_ist": cur_hhmm,
        "setups": setups,
        "or_low": or_low,
        "or_high": or_high,
        "trigger_time_ist": first_break["hhmm"] if first_break else None,
        "entry": entry,
        "above_orh_pct": above_orh_pct,
        "day_chg_pct": day_chg_pct,
        "stop": stop,
        "stop_rule": stop_rule,
        "risk_per_share": risk_per_share,
        "risk_pct": risk_pct,
        "target_15r": target_15r,
        "target_2r": target_2r,
        "reward_risk": 2.0,
        "rel_vol": rel_vol,
        "turnover_cr": turnover_cr,
        "tm_target_pct": p_target,
        "tm_stop_pct": p_stop,
        "tm_avg_r": avg_r,
        "tm_verdict": "POSITIVE_EDGE" if avg_r >= 0.10 else ("COIN_FLIP" if avg_r >= -0.05 else "NEGATIVE_EV"),
        "hist_orb": f"{h_win}W/{h_loss}L of {h_fired}",
        "mis_eligible": mis_info["mis_eligible"],
        "mis_leverage": mis_info["mis_leverage"],
        "mis_margin_per_share": mis_info["mis_margin_per_share"],
        "total_req_per_share": mis_info["total_req_per_share"],
        "margin_source": mis_info["margin_source"],
        "max_shares_margin": max_shares_margin,
        "max_shares_risk": max_shares_risk,
        "recommended_shares": rec_shares,
        "binding_limit": binding,
        "notional_inr": notional,
        "margin_used_inr": margin_used,
        "max_loss_inr": max_loss_pos,
        "profit_15r_inr": profit_15r,
        "profit_2r_inr": profit_2r,
        "est_charges_inr": est_charges,
        "net_profit_2r_inr": net_profit_2r,
        "fits_mis_cash": max_shares_margin >= 1,
        "flat_by_ist": "15:15",
        "fingerprint": fp,
        "groww_place_order": groww_payload,
        "today_bars": today_bars[-60:],
        "score": round(score, 3),
    }


def run_daily_mis_scan(
    session: GrowwSession,
    max_loss_inr: float = 150.0,
    cash_buffer_pct: float = 0.10,
    top_n: int = 24,
) -> Dict[str, Any]:
    t0 = time.time()
    now = now_ist()
    ms = market_status_ist(now)

    # Fetch live Groww cash
    margin = sanitize_json(session.call("get_available_margin_details", timeout=10))
    eq_m = margin.get("equity_margin_details") or {}
    available_cash = float(eq_m.get("mis_balance_available") or margin.get("clear_cash") or 0.0)

    universe = load_nifty500_universe()
    meta_map = {r["symbol"]: r for r in universe}
    syms_ns = [f"{r['symbol']}.NS" for r in universe]

    spark_5m = _fetch_all_spark(syms_ns, interval="5m", range_str="1d")
    spark_1d = _fetch_all_spark(syms_ns, interval="1d", range_str="1mo")

    daily_map: Dict[str, Dict[str, Any]] = {}
    daily_breakouts = []
    for ysym, item in spark_1d.items():
        sym = ysym.replace(".NS", "")
        closes = [c for c in (item.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
        if len(closes) < 15:
            continue
        last_c = float(closes[-1])
        prev_c = float(closes[-2])
        prev_high = max(float(c) for c in closes[:-1])
        sma20 = sum(float(c) for c in closes[-min(20, len(closes)):]) / min(20, len(closes))
        prev_sma = sum(float(c) for c in closes[-min(21, len(closes)):-1]) / max(min(20, len(closes) - 1), 1)
        chg = round(((last_c - prev_c) / prev_c) * 100.0, 2) if prev_c else 0.0
        b20 = last_c > prev_high
        r20 = prev_c <= prev_sma and last_c > sma20
        daily_map[sym] = {
            "last_close": round(last_c, 2),
            "prev_close": round(prev_c, 2),
            "day_chg_pct": chg,
            "breakout_20d": b20,
            "reclaimed_20dma": r20,
        }
        if b20 or r20:
            daily_breakouts.append((sym, last_c, chg, b20, r20))

    # Fast Stage-1 ORB filter
    orb_candidates = []
    for ysym, item in spark_5m.items():
        sym = ysym.replace(".NS", "")
        ts_list = item.get("timestamp") or []
        closes = (item.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
        pairs = []
        for ts, cl in zip(ts_list, closes):
            if cl is None:
                continue
            t = dt.datetime.fromtimestamp(ts, tz=IST)
            pairs.append((t.strftime("%H:%M"), float(cl)))
        if len(pairs) < 5:
            continue
        or_c = [c for hh, c in pairs if "09:15" <= hh < "09:30"]
        post_c = [c for hh, c in pairs if hh >= "09:30"]
        if not or_c or not post_c:
            continue
        or_max_c = max(or_c)
        last_c = post_c[-1]
        if last_c > or_max_c:
            ext_pct = ((last_c - or_max_c) / or_max_c) * 100.0
            if 0.20 <= ext_pct <= 4.5:
                di = daily_map.get(sym, {})
                rank_val = ext_pct + (2.0 if di.get("breakout_20d") else 0.0) + (1.0 if di.get("reclaimed_20dma") else 0.0)
                orb_candidates.append((sym, last_c, ext_pct, rank_val))

    intraday_mode = len(orb_candidates) >= 5
    selected_syms: List[str] = []
    if intraday_mode:
        orb_candidates.sort(key=lambda x: x[3], reverse=True)
        # Prioritize stocks affordable with 5x MIS leverage (~5 * spendable cash) + top overall
        est_5x_cap = max(available_cash * (1.0 - cash_buffer_pct) * 5.0, 2500.0)
        mis_affordable = [x for x in orb_candidates if x[1] <= est_5x_cap]
        for sym, *_ in mis_affordable[:top_n]:
            if sym not in selected_syms:
                selected_syms.append(sym)
        for sym, *_ in orb_candidates[:12]:
            if sym not in selected_syms and len(selected_syms) < top_n + 6:
                selected_syms.append(sym)
    else:
        daily_breakouts.sort(key=lambda x: (x[3], x[2]), reverse=True)
        for sym, *_ in daily_breakouts[:top_n]:
            selected_syms.append(sym)

    # Pre-warm Groww auth once on main thread before fan-out
    _ = session.client

    picks: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [
            ex.submit(
                _deep_analyze_stock,
                sym,
                meta_map.get(sym, {}),
                daily_map.get(sym, {}),
                session,
                available_cash,
                max_loss_inr,
                cash_buffer_pct,
                intraday_mode,
            )
            for sym in selected_syms
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                r = fut.result()
                if r:
                    picks.append(r)
            except Exception:
                pass

    picks.sort(key=lambda x: x["score"], reverse=True)
    result = {
        "scan_time_ist": now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "date": now.strftime("%Y-%m-%d"),
        "elapsed_sec": round(time.time() - t0, 1),
        "mode": "INTRADAY_ORB_MIS" if intraday_mode else "PREMARKET_DAILY_MIS",
        "market_status": ms,
        "account": {
            "available_cash_inr": round(available_cash, 2),
            "spendable_cash_inr": round(available_cash * (1.0 - cash_buffer_pct), 2),
            "est_5x_buying_power_inr": round(available_cash * (1.0 - cash_buffer_pct) * 5.0, 2),
            "max_loss_per_trade_inr": max_loss_inr,
            "cash_buffer_pct": cash_buffer_pct,
        },
        "breadth": {
            "universe_size": len(universe),
            "scanned_intraday": len(spark_5m),
            "scanned_daily": len(spark_1d),
            "orb_breakouts": len(orb_candidates),
            "daily_breakouts": len(daily_breakouts),
            "mis_verified_picks": len(picks),
            "mis_leveraged_picks": sum(1 for p in picks if p["mis_eligible"]),
        },
        "data_sources": {
            "account_and_mis_leverage": "groww_live",
            "quotes_and_candles": "yahoo_fallback",
        },
        "picks": picks,
    }

    out_file = DATA_DIR / f"picks_{now.strftime('%Y-%m-%d')}.json"
    out_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    (DATA_DIR / "picks_latest.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
