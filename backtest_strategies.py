"""Multi-Strategy 60-Day NSE 5-Minute Intraday MIS Backtester (Net of Exact Groww Charges).

Tests 6 distinct same-day MIS strategies across 30 diverse NSE tickers over ~60 sessions:
  1. S1_ORB_15M        - 15-minute Opening-Range Breakout (09:30-11:30 IST) + volume
  2. S2_VWAP_PULLBACK  - Uptrend pullback to VWAP + green reclaim candle (09:45-13:30 IST)
  3. S3_EMA_9_21_VWAP  - 5m EMA(9) crossing above EMA(21) above VWAP + vol (09:45-13:45 IST)
  4. S4_RSI_OVERSOLD   - Intraday mean-reversion: RSI(14)<30 bullish reversal (10:00-14:00 IST)
  5. S5_BB_SQUEEZE_BO  - Tight 12-bar BB squeeze (<0.75%) + upper breakout above VWAP
  6. S6_FIRST_HOUR_BO  - 1-Hour Range Breakout (post 10:15 IST, avoids open whipsaw)

Uniform Risk & Cost Model (matches user's ₹10,000 MIS rules):
  - ₹5,000 MIS margin/trade @ 5x leverage (~₹25,000 notional, whole shares)
  - -5.0% max loss on margin (-1.0% stock move) / +10.0% max profit on margin (+2.0% stock move)
  - Trailing breakeven stop (+charges) once trade reaches +1.0R (+1.0% stock move)
  - Strictly same-day exit by 15:15 IST (never overnight), conservative SL-before-TP tie-break
  - Exact Groww NSE Equity Intraday charges deducted on every single trade.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import math
import statistics
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from paper_engine import compute_groww_mis_charges

IST = dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

TEST_UNIVERSE = [
    ("HDFCBANK", "Banking"), ("ICICIBANK", "Banking"), ("SBIN", "Banking"),
    ("AXISBANK", "Banking"), ("BAJFINANCE", "Financials"), ("ANGELONE", "Financials"),
    ("TCS", "IT"), ("INFY", "IT"), ("HCLTECH", "IT"), ("COFORGE", "IT"),
    ("HAL", "Defence/CapGoods"), ("BEL", "Defence/CapGoods"), ("BEML", "Defence/CapGoods"), ("LT", "CapGoods"),
    ("RELIANCE", "Energy"), ("TATAPOWER", "Power"), ("NTPC", "Power"), ("ADANIPORTS", "Infra"),
    ("M&M", "Auto"), ("EICHERMOT", "Auto"), ("MARUTI", "Auto"),
    ("TATASTEEL", "Metals"), ("HINDALCO", "Metals"), ("JSWSTEEL", "Metals"),
    ("SUNPHARMA", "Pharma"), ("LUPIN", "Pharma"), ("CIPLA", "Pharma"),
    ("TRENT", "Retail"), ("EIHOTEL", "Hotels"), ("VMM", "Retail"),
]

MARGIN_PER_TRADE = 5000.0
MIS_LEVERAGE = 5.0
NOTIONAL_BUDGET = MARGIN_PER_TRADE * MIS_LEVERAGE  # ₹25,000
STOP_PCT = 0.010   # -1.0% stock = -5.0% on 5x MIS margin
TARGET_PCT = 0.020 # +2.0% stock = +10.0% on 5x MIS margin


def fetch_5m_60d(symbol: str) -> Dict[str, List[Dict[str, Any]]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol + '.NS')}?interval=5m&range=60d&includePrePost=false"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    res = (raw.get("chart", {}).get("result") or [None])[0]
    if not res:
        return {}
    ts_list = res.get("timestamp") or []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens, highs, lows, closes, vols = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or [], q.get("volume") or []

    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for i, ts in enumerate(ts_list):
        if i >= len(closes) or closes[i] is None or opens[i] is None or highs[i] is None or lows[i] is None:
            continue
        t = dt.datetime.fromtimestamp(ts, tz=IST)
        hhmm = t.strftime("%H:%M")
        if "09:15" <= hhmm <= "15:15":
            by_day.setdefault(t.strftime("%Y-%m-%d"), []).append({
                "hhmm": hhmm,
                "open": float(opens[i]),
                "high": float(highs[i]),
                "low": float(lows[i]),
                "close": float(closes[i]),
                "volume": int(vols[i] or 0) if i < len(vols) else 0,
            })
    return by_day


def add_indicators(bars: List[Dict[str, Any]]) -> None:
    cum_pv, cum_v = 0.0, 0
    ema9 = bars[0]["close"]
    ema21 = bars[0]["close"]
    k9, k21 = 2.0 / 10.0, 2.0 / 22.0
    gains, losses = [], []

    for i, b in enumerate(bars):
        typ = (b["high"] + b["low"] + b["close"]) / 3.0
        v = max(b["volume"], 1)
        cum_pv += typ * v
        cum_v += v
        b["vwap"] = cum_pv / cum_v

        if i > 0:
            ema9 = b["close"] * k9 + ema9 * (1.0 - k9)
            ema21 = b["close"] * k21 + ema21 * (1.0 - k21)
            diff = b["close"] - bars[i - 1]["close"]
            gains.append(max(diff, 0.0))
            losses.append(max(-diff, 0.0))
        b["ema9"] = ema9
        b["ema21"] = ema21

        # RSI(14)
        if len(gains) >= 14:
            ag = sum(gains[-14:]) / 14.0
            al = sum(losses[-14:]) / 14.0
            b["rsi14"] = 100.0 if al == 0 else (100.0 - 100.0 / (1.0 + ag / al))
        else:
            b["rsi14"] = 50.0

        # 10-bar avg volume
        v_slice = [x["volume"] for x in bars[max(0, i - 10) : i]]
        b["avg_vol10"] = (sum(v_slice) / len(v_slice)) if v_slice else max(b["volume"], 1)

        # 12-bar Bollinger width & upper band
        if i >= 12:
            cs = [x["close"] for x in bars[i - 12 : i]]
            mean_c = sum(cs) / 12.0
            std_c = statistics.pstdev(cs)
            b["bb_upper"] = mean_c + 2.0 * std_c
            b["bb_width_pct"] = (4.0 * std_c / mean_c) * 100.0 if mean_c > 0 else 99.0
        else:
            b["bb_upper"] = b["close"] * 1.05
            b["bb_width_pct"] = 99.0


def simulate_trade(bars: List[Dict[str, Any]], entry_idx: int) -> Optional[Dict[str, Any]]:
    entry_bar = bars[entry_idx]
    entry_px = entry_bar["close"]
    qty = int(math.floor(NOTIONAL_BUDGET / entry_px))
    if qty <= 0 or entry_idx >= len(bars) - 1:
        return None

    stop_px = entry_px * (1.0 - STOP_PCT)
    target_px = entry_px * (1.0 + TARGET_PCT)
    one_r_px = entry_px * (1.0 + STOP_PCT)
    trailing = False

    est_chg = compute_groww_mis_charges(entry_px, entry_px, qty)["total_charges"]
    be_px = entry_px + (est_chg / qty) + 0.05

    exit_px = bars[-1]["close"]
    exit_reason = "EOD_1515"
    hold_bars = len(bars) - 1 - entry_idx

    for j in range(entry_idx + 1, len(bars)):
        b = bars[j]
        # Conservative tie-break: stop checked before target on same bar
        if b["low"] <= stop_px:
            exit_px = stop_px
            exit_reason = "TRAIL_BE" if trailing else "STOP_5PCT"
            hold_bars = j - entry_idx
            break
        if b["high"] >= target_px:
            exit_px = target_px
            exit_reason = "TARGET_10PCT"
            hold_bars = j - entry_idx
            break
        # Activate breakeven trail after bar closes/reaches +1R
        if not trailing and b["high"] >= one_r_px and b["close"] > be_px:
            stop_px = be_px
            trailing = True

    chg = compute_groww_mis_charges(entry_px, exit_px, qty)
    gross = (exit_px - entry_px) * qty
    net = gross - chg["total_charges"]
    return {
        "entry_px": entry_px,
        "exit_px": exit_px,
        "qty": qty,
        "gross": gross,
        "charges": chg["total_charges"],
        "net": net,
        "reason": exit_reason,
        "hold_min": hold_bars * 5,
    }


def find_signals_for_day(bars: List[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    """Return first valid entry bar index for each of the 6 strategies on a given day."""
    if len(bars) < 20:
        return {}
    add_indicators(bars)

    or15 = [b for b in bars if b["hhmm"] < "09:30"]
    or60 = [b for b in bars if b["hhmm"] < "10:15"]
    orh15 = max(b["high"] for b in or15) if len(or15) >= 2 else None
    orh60 = max(b["high"] for b in or60) if len(or60) >= 8 else None

    sigs: Dict[str, Optional[int]] = {
        "S1_ORB_15M": None,
        "S2_VWAP_PULLBACK": None,
        "S3_EMA_9_21_VWAP": None,
        "S4_RSI_OVERSOLD": None,
        "S5_BB_SQUEEZE_BO": None,
        "S6_FIRST_HOUR_BO": None,
    }

    for i in range(3, len(bars) - 2):
        b = bars[i]
        prev = bars[i - 1]
        hh = b["hhmm"]
        rvol = b["volume"] / max(b["avg_vol10"], 1.0)

        # S1: 15-min Opening-Range Breakout (09:30-11:30 IST)
        if sigs["S1_ORB_15M"] is None and orh15 and "09:30" <= hh <= "11:30":
            if b["close"] > orh15 and b["close"] > b["vwap"] and rvol >= 1.3:
                sigs["S1_ORB_15M"] = i

        # S2: VWAP Pullback & Reclaim (09:45-13:30 IST)
        if sigs["S2_VWAP_PULLBACK"] is None and "09:45" <= hh <= "13:30":
            above_earlier = bars[i - 2]["close"] > bars[i - 2]["vwap"]
            pulled_near_vwap = prev["low"] <= prev["vwap"] * 1.0015
            green_reclaim = b["close"] > b["open"] and b["close"] > b["vwap"] and b["close"] > prev["high"]
            if above_earlier and pulled_near_vwap and green_reclaim:
                sigs["S2_VWAP_PULLBACK"] = i

        # S3: EMA 9/21 Bullish Crossover above VWAP + Volume (09:45-13:45 IST)
        if sigs["S3_EMA_9_21_VWAP"] is None and "09:45" <= hh <= "13:45":
            crossed = prev["ema9"] <= prev["ema21"] and b["ema9"] > b["ema21"]
            if crossed and b["close"] > b["vwap"] and rvol >= 1.3:
                sigs["S3_EMA_9_21_VWAP"] = i

        # S4: Intraday Oversold RSI(<30) Reversal (10:00-14:00 IST)
        if sigs["S4_RSI_OVERSOLD"] is None and "10:00" <= hh <= "14:00":
            if prev["rsi14"] < 30.0 and b["close"] > b["open"] and b["close"] > prev["high"]:
                sigs["S4_RSI_OVERSOLD"] = i

        # S5: Bollinger Squeeze Breakout above VWAP (10:00-14:00 IST)
        if sigs["S5_BB_SQUEEZE_BO"] is None and "10:00" <= hh <= "14:00":
            if prev["bb_width_pct"] < 0.75 and b["close"] > prev["bb_upper"] and b["close"] > b["vwap"] and rvol >= 1.4:
                sigs["S5_BB_SQUEEZE_BO"] = i

        # S6: First-Hour High Breakout (10:15-14:00 IST)
        if sigs["S6_FIRST_HOUR_BO"] is None and orh60 and "10:15" <= hh <= "14:00":
            if b["close"] > orh60 and b["close"] > b["vwap"] and rvol >= 1.2:
                sigs["S6_FIRST_HOUR_BO"] = i

    return sigs


def main() -> None:
    t0 = time.time()
    print(f"Downloading 60-day 5m NSE data for {len(TEST_UNIVERSE)} tickers...", file=sys.stderr)
    data_map: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(fetch_5m_60d, sym): (sym, sec) for sym, sec in TEST_UNIVERSE}
        for fut in concurrent.futures.as_completed(futs):
            sym, sec = futs[fut]
            try:
                d = fut.result()
                if d:
                    data_map[sym] = d
            except Exception as e:
                print(f"Skip {sym}: {e}", file=sys.stderr)

    print(f"Loaded {len(data_map)} tickers in {time.time() - t0:.1f}s. Running 6-strategy backtest...", file=sys.stderr)
    sector_of = dict(TEST_UNIVERSE)

    strat_trades: Dict[str, List[Dict[str, Any]]] = {
        k: [] for k in ("S1_ORB_15M", "S2_VWAP_PULLBACK", "S3_EMA_9_21_VWAP", "S4_RSI_OVERSOLD", "S5_BB_SQUEEZE_BO", "S6_FIRST_HOUR_BO")
    }

    for sym, by_day in data_map.items():
        for dstr, bars in sorted(by_day.items()):
            sigs = find_signals_for_day(bars)
            for sname, idx in sigs.items():
                if idx is None:
                    continue
                tr = simulate_trade(bars, idx)
                if tr:
                    tr["symbol"] = sym
                    tr["sector"] = sector_of[sym]
                    tr["date"] = dstr
                    strat_trades[sname].append(tr)

    summary = []
    for sname, trades in strat_trades.items():
        if not trades:
            continue
        n = len(trades)
        wins = [t for t in trades if t["net"] > 0]
        losses = [t for t in trades if t["net"] <= 0]
        gross_tot = sum(t["gross"] for t in trades)
        chg_tot = sum(t["charges"] for t in trades)
        net_tot = sum(t["net"] for t in trades)
        gross_wins = sum(t["net"] for t in wins)
        gross_losses = abs(sum(t["net"] for t in losses))
        pf = round(gross_wins / gross_losses, 2) if gross_losses > 0 else 9.99
        avg_net = net_tot / n
        avg_hold = sum(t["hold_min"] for t in trades) / n

        # Max drawdown across chronological equity curve
        trades_chrono = sorted(trades, key=lambda x: (x["date"], x["symbol"]))
        eq, peak, max_dd = 0.0, 0.0, 0.0
        for t in trades_chrono:
            eq += t["net"]
            peak = max(peak, eq)
            max_dd = max(max_dd, peak - eq)

        # Best & worst tickers for this strategy
        by_sym: Dict[str, float] = {}
        for t in trades:
            by_sym[t["symbol"]] = by_sym.get(t["symbol"], 0.0) + t["net"]
        top_syms = sorted(by_sym.items(), key=lambda x: x[1], reverse=True)[:3]
        bot_syms = sorted(by_sym.items(), key=lambda x: x[1])[:2]

        # Exit reason breakdown
        reasons: Dict[str, int] = {}
        for t in trades:
            reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1

        summary.append({
            "strategy": sname,
            "trades": n,
            "win_rate_pct": round(len(wins) / n * 100.0, 1),
            "gross_pnl_inr": round(gross_tot, 2),
            "charges_inr": round(chg_tot, 2),
            "net_pnl_inr": round(net_tot, 2),
            "avg_net_per_trade_inr": round(avg_net, 2),
            "profit_factor": pf,
            "max_dd_inr": round(max_dd, 2),
            "avg_hold_min": round(avg_hold, 1),
            "exit_reasons": reasons,
            "top_tickers": [(s, round(v, 1)) for s, v in top_syms],
            "worst_tickers": [(s, round(v, 1)) for s, v in bot_syms],
        })

    summary.sort(key=lambda x: x["net_pnl_inr"], reverse=True)
    out = {
        "tickers_tested": len(data_map),
        "elapsed_sec": round(time.time() - t0, 1),
        "model": "₹5,000 MIS margin/trade @ 5x (₹25k notional), -5% SL / +10% TP, +1R trail, 15:15 IST flat-by, exact Groww MIS charges",
        "results": summary,
    }
    out_path = ROOT / "data" / "strategy_backtest_60d.json"
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
