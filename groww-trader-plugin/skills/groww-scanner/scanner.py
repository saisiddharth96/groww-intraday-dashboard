"""NSE/BSE Intraday ORB & Daily Setup Scanner for Groww Trader (IST / INR)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# Import shared Groww/Yahoo/IST client
_PLUGIN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_PLUGIN_ROOT / "server"))
from groww_client import GrowwSession, NIFTY50_SYMBOLS, market_status_ist, now_ist


def ensure_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _load_symbols(args: argparse.Namespace, session: GrowwSession) -> List[str]:
    if args.symbols:
        return [s.strip().upper().replace(".NS", "").replace(".BO", "") for s in args.symbols.split(",") if s.strip()]
    if args.holdings:
        raw = session.call("get_holdings_for_user", timeout=10)
        hs = raw.get("holdings", []) if isinstance(raw, dict) else raw
        syms = [h["trading_symbol"].upper() for h in hs if h.get("trading_symbol")]
        if syms:
            return syms
    syms = list(NIFTY50_SYMBOLS)
    if args.limit and args.limit > 0:
        syms = syms[: args.limit]
    return syms


def scan_orb(args: argparse.Namespace) -> Dict[str, Any]:
    session = GrowwSession()
    symbols = _load_symbols(args, session)
    now = now_ist(args.now)
    target_date = args.date or now.strftime("%Y-%m-%d")
    or_end_hhmm = args.or_end  # default 09:30 (first 15m: 09:15, 09:20, 09:25 bars)
    cutoff_hhmm = args.at or "15:30"

    hits: List[Dict[str, Any]] = []
    scanned = 0
    errors: List[Dict[str, str]] = []

    for sym in symbols:
        try:
            data = session.get_candles_with_fallback(sym, exchange=args.exchange, interval="5m", range_str="5d")
            bars = data.get("bars") or []
            if not bars:
                continue
            # Use requested date if bars exist for it, else latest trading date in bars
            dates = sorted({b["date"] for b in bars})
            use_date = target_date if target_date in dates else dates[-1]
            day_bars = [b for b in bars if b["date"] == use_date and "09:15" <= b["hhmm"] <= cutoff_hhmm]
            if len(day_bars) < 4:
                continue
            scanned += 1

            or_bars = [b for b in day_bars if b["hhmm"] < or_end_hhmm]
            post_bars = [b for b in day_bars if b["hhmm"] >= or_end_hhmm]
            if not or_bars or not post_bars:
                continue

            or_high = max(b["high"] for b in or_bars)
            or_low = min(b["low"] for b in or_bars)
            or_avg_vol = sum(b["volume"] for b in or_bars) / max(len(or_bars), 1)
            last_bar = post_bars[-1]

            # Find first breakout close above OR high
            first_break = next((b for b in post_bars if b["close"] > or_high), None)
            if first_break and last_bar["close"] > or_high:
                above_pct = round(((last_bar["close"] - or_high) / or_high) * 100.0, 2)
                range_pct = round(((or_high - or_low) / or_low) * 100.0, 2) if or_low > 0 else 0.0
                rel_vol = round(last_bar["volume"] / or_avg_vol, 2) if or_avg_vol > 0 else 0.0
                hits.append({
                    "symbol": sym,
                    "exchange": args.exchange,
                    "setup": "ORB_LONG",
                    "date": use_date,
                    "or_low": round(or_low, 2),
                    "or_high": round(or_high, 2),
                    "or_range_pct": range_pct,
                    "trigger_time_ist": first_break["hhmm"],
                    "trigger_close": first_break["close"],
                    "last_time_ist": last_bar["hhmm"],
                    "last_close": last_bar["close"],
                    "above_or_high_pct": above_pct,
                    "rel_vol": rel_vol,
                    "source": data.get("source"),
                })
        except Exception as e:
            errors.append({"symbol": sym, "error": str(e)})

    hits.sort(key=lambda x: (x["above_or_high_pct"], x["rel_vol"]), reverse=True)
    out = {
        "scan_type": "orb",
        "exchange": args.exchange,
        "market_status": market_status_ist(now),
        "or_window_ist": f"09:15-{or_end_hhmm}",
        "scanned": scanned,
        "matches": len(hits),
        "setups": hits,
        "errors": errors[:10],
    }
    return out


def _rsi14(closes: List[float]) -> Optional[float]:
    if len(closes) < 15:
        return None
    gains, losses = [], []
    for i in range(-14, 0):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_g = sum(gains) / 14.0
    avg_l = sum(losses) / 14.0
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def scan_daily(args: argparse.Namespace) -> Dict[str, Any]:
    session = GrowwSession()
    symbols = _load_symbols(args, session)
    now = now_ist(args.now)
    hits: List[Dict[str, Any]] = []
    scanned = 0
    errors: List[Dict[str, str]] = []

    for sym in symbols:
        try:
            data = session.get_candles_with_fallback(sym, exchange=args.exchange, interval="1d", range_str="3mo")
            bars = data.get("bars") or []
            if len(bars) < 22:
                continue
            scanned += 1
            closes = [b["close"] for b in bars]
            last = bars[-1]
            prev = bars[-2]
            prev20_high = max(closes[-21:-1])
            sma20 = sum(closes[-20:]) / 20.0
            prev_sma20 = sum(closes[-21:-1]) / 20.0
            rsi = _rsi14(closes)

            tags: List[str] = []
            if last["close"] > prev20_high:
                tags.append("20D_BREAKOUT")
            if prev["close"] <= prev_sma20 and last["close"] > sma20:
                tags.append("RECLAIMED_20DMA")
            if rsi is not None and rsi < 35.0:
                tags.append("OVERSOLD")
            if rsi is not None and rsi < 42.0 and last["close"] > prev["close"] and last["close"] > last["open"]:
                tags.append("OVERSOLD_BOUNCE")

            if tags:
                day_chg = round(((last["close"] - prev["close"]) / prev["close"]) * 100.0, 2) if prev["close"] else 0.0
                hits.append({
                    "symbol": sym,
                    "exchange": args.exchange,
                    "date": last["date"],
                    "close": last["close"],
                    "day_change_pct": day_chg,
                    "sma20": round(sma20, 2),
                    "prev20_high": round(prev20_high, 2),
                    "rsi14": rsi,
                    "setups": tags,
                    "setup": tags[0],
                    "source": data.get("source"),
                })
        except Exception as e:
            errors.append({"symbol": sym, "error": str(e)})

    hits.sort(key=lambda x: (len(x["setups"]), x["day_change_pct"]), reverse=True)
    return {
        "scan_type": "daily",
        "exchange": args.exchange,
        "market_status": market_status_ist(now),
        "scanned": scanned,
        "matches": len(hits),
        "setups": hits,
        "errors": errors[:10],
    }


def main() -> None:
    p = argparse.ArgumentParser(description="NSE/BSE Day-Trading Chart Scanner (Groww Trader)")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("orb", "daily"):
        sp = sub.add_parser(name)
        sp.add_argument("--symbols", help="Comma-separated NSE symbols (default: NIFTY 50)")
        sp.add_argument("--holdings", action="store_true", help="Scan your Groww demat holdings")
        sp.add_argument("--exchange", default="NSE", choices=["NSE", "BSE"])
        sp.add_argument("--limit", type=int, default=25, help="Max NIFTY 50 symbols to scan (default 25)")
        sp.add_argument("--now", help="Pin IST timestamp (YYYY-MM-DD HH:MM)")
        sp.add_argument("--write", action="store_true", help="Write results to trader_in/watchlist.json")
        sp.add_argument("--out", default="trader_in/watchlist.json")
        sp.add_argument("--json", action="store_true", dest="as_json")
        if name == "orb":
            sp.add_argument("--date", help="Trading date YYYY-MM-DD (default: today or latest available)")
            sp.add_argument("--or-end", default="09:30", help="Opening range end HH:MM IST (default 09:30)")
            sp.add_argument("--at", help="Cut clock at HH:MM IST")

    args = p.parse_args()
    result = scan_orb(args) if args.cmd == "orb" else scan_daily(args)

    if args.write:
        out_path = Path(args.out)
        ensure_dir(out_path)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        ms = result["market_status"]
        print(f"NSE/BSE {result['scan_type'].upper()} Scan | {ms['now_ist']} ({ms['state']})")
        print(f"Scanned: {result['scanned']} | Matches: {result['matches']}")
        if not result["setups"]:
            print("No setups matched right now.")
        for i, s in enumerate(result["setups"][:15], 1):
            if result["scan_type"] == "orb":
                print(
                    f"  {i:2d}. {s['symbol']:12s} OR ₹{s['or_low']:.2f}-₹{s['or_high']:.2f} | "
                    f"last ₹{s['last_close']:.2f} (+{s['above_or_high_pct']:.2f}% over ORH) "
                    f"trig {s['trigger_time_ist']} IST | relVol {s['rel_vol']}x"
                )
            else:
                print(
                    f"  {i:2d}. {s['symbol']:12s} ₹{s['close']:.2f} ({s['day_change_pct']:+.2f}%) | "
                    f"20DMA ₹{s['sma20']:.2f} | RSI {s['rsi14']} | {', '.join(s['setups'])}"
                )
        if args.write:
            print(f"Saved watchlist -> {args.out}")


if __name__ == "__main__":
    main()
