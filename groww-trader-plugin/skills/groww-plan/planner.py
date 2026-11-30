"""NSE/BSE Entry Timer, Exit Planner, Time Machine (10,000 replays) & INR Position Sizer."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_PLUGIN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_PLUGIN_ROOT / "server"))
from groww_client import GrowwSession, market_status_ist, now_ist

DEFAULT_CONFIG: Dict[str, Any] = {
    "broker": "groww",
    "currency": "INR",
    "exchange": "NSE",
    "segment": "CASH",
    "product": "MIS",
    "paper": True,
    "capital_inr": None,  # If None, fetched live from Groww available margin (fallback 10000)
    "max_loss_per_trade_inr": 250.0,
    "daily_loss_limit_inr": 500.0,
    "max_position_pct": 0.80,
    "max_order_inr": 25000.0,
    "cash_buffer_pct": 0.10,
    "min_rr": 1.5,
    "max_trades_per_day": 3,
    "entry_window_start_ist": "09:30",
    "entry_window_end_ist": "14:45",
    "flat_by_ist": "15:15",
    "allow_short": False,
    "allow_fno": False,
    "blocked_symbols": [],
}


def load_config(path: Path = Path("trader_in/config.json")) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        user_cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg.update(user_cfg)
    return cfg


def round_tick(price: float, tick: float = 0.05, down: bool = True) -> float:
    if tick <= 0:
        tick = 0.05
    steps = math.floor(price / tick) if down else math.ceil(price / tick)
    return round(steps * tick, 2)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def cmd_init_config(args: argparse.Namespace) -> None:
    path = Path(args.config)
    cfg = load_config(path)
    if args.capital is not None:
        cfg["capital_inr"] = float(args.capital)
    if args.max_loss is not None:
        cfg["max_loss_per_trade_inr"] = float(args.max_loss)
    if args.daily_limit is not None:
        cfg["daily_loss_limit_inr"] = float(args.daily_limit)
    if args.product:
        cfg["product"] = args.product.upper()
    _write_json(path, cfg)
    print(f"Saved NSE/BSE trading config -> {path}")
    print(json.dumps(cfg, indent=2))


def cmd_entry(args: argparse.Namespace) -> None:
    session = GrowwSession()
    sym = args.symbol.strip().upper().replace(".NS", "").replace(".BO", "")
    data = session.get_candles_with_fallback(sym, exchange=args.exchange, interval="5m", range_str="5d")
    bars = data.get("bars") or []
    if not bars:
        raise SystemExit(f"No 5m bars returned for {sym}")

    dates = sorted({b["date"] for b in bars})
    use_date = args.date if (args.date and args.date in dates) else dates[-1]
    day_bars = [b for b in bars if b["date"] == use_date and "09:15" <= b["hhmm"] <= (args.at or "15:30")]
    or_bars = [b for b in day_bars if b["hhmm"] < args.or_end]
    post_bars = [b for b in day_bars if b["hhmm"] >= args.or_end]

    if not or_bars:
        raise SystemExit(f"Opening range bars (09:15-{args.or_end} IST) not available for {sym} on {use_date}")

    or_high = round(max(b["high"] for b in or_bars), 2)
    or_low = round(min(b["low"] for b in or_bars), 2)
    level = float(args.level) if args.level is not None else or_high

    trigger = next((b for b in post_bars if b["close"] > level), None)
    last_bar = day_bars[-1]

    entry_obj: Dict[str, Any] = {
        "symbol": sym,
        "exchange": args.exchange,
        "date": use_date,
        "setup": "LEVEL_BREAKOUT" if args.level is not None else "ORB_LONG",
        "or_low": or_low,
        "or_high": or_high,
        "breakout_level": round(level, 2),
        "status": "TRIGGERED" if trigger else "WAITING",
        "entry_price": trigger["close"] if trigger else None,
        "entry_time_ist": trigger["hhmm"] if trigger else None,
        "last_price": last_bar["close"],
        "last_time_ist": last_bar["hhmm"],
        "distance_to_level_inr": round(level - last_bar["close"], 2),
        "source": data.get("source"),
    }

    if args.write:
        _write_json(Path("trader_in/entry.json"), entry_obj)

    if args.as_json:
        print(json.dumps(entry_obj, indent=2))
    else:
        print(f"Entry Timer: {sym} ({args.exchange}) | Date {use_date} | OR ₹{or_low:.2f}-₹{or_high:.2f}")
        if trigger:
            print(f"  STATUS: TRIGGERED at {trigger['hhmm']} IST | Close ₹{trigger['close']:.2f} > ₹{level:.2f}")
        else:
            print(f"  STATUS: WAITING | Last ₹{last_bar['close']:.2f} ({last_bar['hhmm']} IST), ₹{entry_obj['distance_to_level_inr']:.2f} below ₹{level:.2f}")


def cmd_exit(args: argparse.Namespace) -> None:
    cfg = load_config()
    entry_data: Dict[str, Any] = {}
    entry_path = Path("trader_in/entry.json")
    if entry_path.exists():
        entry_data = json.loads(entry_path.read_text(encoding="utf-8"))

    sym = (args.symbol or entry_data.get("symbol") or "").strip().upper()
    if not sym:
        raise SystemExit("Provide --symbol or run `entry --write` first.")
    exch = args.exchange or entry_data.get("exchange") or cfg["exchange"]
    entry_price = float(args.entry if args.entry is not None else (entry_data.get("entry_price") or entry_data.get("last_price") or 0))
    if entry_price <= 0:
        raise SystemExit("Entry price missing or invalid. Pass --entry <price> or run `entry --write`.")

    tick = float(args.tick)
    or_low = entry_data.get("or_low")
    or_high = entry_data.get("or_high")

    if args.stop is not None:
        raw_stop = float(args.stop)
        stop_rule = "custom_price"
    elif args.stop_pct is not None:
        raw_stop = entry_price * (1.0 - float(args.stop_pct) / 100.0)
        stop_rule = f"{args.stop_pct}%_below_entry"
    elif args.stop_mode == "or_low" and or_low:
        raw_stop = float(or_low)
        stop_rule = "or_low"
    elif or_low and or_high:
        raw_stop = (float(or_low) + float(or_high)) / 2.0
        stop_rule = "or_midpoint"
    else:
        raw_stop = entry_price * 0.99
        stop_rule = "default_1pct"

    stop_price = round_tick(raw_stop, tick=tick, down=True)
    if stop_price >= entry_price:
        raise SystemExit(f"REFUSED: Stop ₹{stop_price:.2f} must be strictly below entry ₹{entry_price:.2f}.")

    risk_per_share = round(entry_price - stop_price, 2)
    if risk_per_share / entry_price < 0.0015:
        raise SystemExit(f"REFUSED: Stop too tight (₹{risk_per_share:.2f} = {risk_per_share/entry_price*100:.2f}% < 0.15% spread/slippage floor).")

    if args.target is not None:
        target_price = round_tick(float(args.target), tick=tick, down=False)
        target_rule = "custom_price"
    else:
        r_mult = float(args.r)
        target_price = round_tick(entry_price + r_mult * risk_per_share, tick=tick, down=False)
        target_rule = f"{r_mult:g}R"

    if target_price <= entry_price:
        raise SystemExit(f"REFUSED: Target ₹{target_price:.2f} must be above entry ₹{entry_price:.2f}.")

    reward_per_share = round(target_price - entry_price, 2)
    rr = round(reward_per_share / risk_per_share, 2)

    plan = {
        "symbol": sym,
        "exchange": exch,
        "side": "BUY",
        "date": entry_data.get("date") or now_ist().strftime("%Y-%m-%d"),
        "entry_time_ist": args.entry_time or entry_data.get("entry_time_ist") or "09:35",
        "entry": round(entry_price, 2),
        "stop": stop_price,
        "target": target_price,
        "tick_size": tick,
        "risk_per_share": risk_per_share,
        "reward_per_share": reward_per_share,
        "reward_risk": rr,
        "stop_rule": stop_rule,
        "target_rule": target_rule,
        "flat_by_ist": cfg["flat_by_ist"],
        "or_low": or_low,
        "or_high": or_high,
    }

    if args.write:
        _write_json(Path("trader_in/plan.json"), plan)

    if args.as_json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"Exit Plan: {sym} ({exch}) | Long")
        print(f"  Entry  : ₹{plan['entry']:.2f} ({plan['entry_time_ist']} IST)")
        print(f"  Stop   : ₹{plan['stop']:.2f} ({stop_rule}, risk ₹{risk_per_share:.2f}/sh)")
        print(f"  Target : ₹{plan['target']:.2f} ({target_rule}, reward ₹{reward_per_share:.2f}/sh, R:R {rr:.2f}:1)")
        print(f"  Flat by: {plan['flat_by_ist']} IST")


def cmd_timemachine(args: argparse.Namespace) -> None:
    plan_path = Path("trader_in/plan.json")
    if not plan_path.exists():
        raise SystemExit("trader_in/plan.json not found. Run `exit --write` first.")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))

    sym = plan["symbol"]
    exch = plan.get("exchange", "NSE")
    entry = float(plan["entry"])
    stop = float(plan["stop"])
    target = float(plan["target"])
    risk = entry - stop
    flat_by = args.until or plan.get("flat_by_ist", "15:15")

    session = GrowwSession()
    data = session.get_candles_with_fallback(sym, exchange=exch, interval="5m", range_str="60d")
    bars = data.get("bars") or []
    if len(bars) < 50:
        raise SystemExit(f"Insufficient 5m history for {sym} ({len(bars)} bars).")

    # Build intraday 5m bar-return pool (high_rel, low_rel, close_rel)
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for b in bars:
        if "09:15" <= b["hhmm"] <= flat_by:
            by_day.setdefault(b["date"], []).append(b)

    step_returns = []
    for d_bars in by_day.values():
        for i in range(1, len(d_bars)):
            prev_c = d_bars[i - 1]["close"]
            if prev_c <= 0:
                continue
            cur = d_bars[i]
            step_returns.append((cur["high"] / prev_c, cur["low"] / prev_c, cur["close"] / prev_c))

    if len(step_returns) < 20:
        raise SystemExit("Not enough intraday bar transitions for replay.")

    # Compute remaining 5m bars from entry_time_ist to flat_by
    eh, em = [int(x) for x in plan.get("entry_time_ist", "09:35").split(":")[:2]]
    fh, fm = [int(x) for x in flat_by.split(":")[:2]]
    rem_minutes = max((fh * 60 + fm) - (eh * 60 + em), 5)
    n_steps = max(rem_minutes // 5, 1)

    rng = random.Random(int(args.seed))
    replays = int(args.replays)
    hit_target = 0
    hit_stop = 0
    neither = 0
    r_outcomes: List[float] = []

    for _ in range(replays):
        px = entry
        outcome_r = None
        for _step in range(n_steps):
            h_r, l_r, c_r = rng.choice(step_returns)
            bar_h = px * h_r
            bar_l = px * l_r
            bar_c = px * c_r
            # Conservative tie-break: stop checked before target if same bar spans both
            if bar_l <= stop:
                hit_stop += 1
                outcome_r = -1.0
                break
            if bar_h >= target:
                hit_target += 1
                outcome_r = (target - entry) / risk
                break
            px = bar_c
        if outcome_r is None:
            neither += 1
            outcome_r = (px - entry) / risk
        r_outcomes.append(outcome_r)

    avg_r = round(sum(r_outcomes) / len(r_outcomes), 3)
    p_target = round(hit_target / replays * 100.0, 1)
    p_stop = round(hit_stop / replays * 100.0, 1)
    p_neither = round(neither / replays * 100.0, 1)

    # Historical ORB check across past sessions
    hist_trades = 0
    hist_target = 0
    hist_stop = 0
    for d, d_bars in sorted(by_day.items()):
        or_b = [b for b in d_bars if b["hhmm"] < "09:30"]
        post_b = [b for b in d_bars if b["hhmm"] >= "09:30"]
        if not or_b or not post_b:
            continue
        orh = max(b["high"] for b in or_b)
        orl = min(b["low"] for b in or_b)
        trig_idx = next((idx for idx, b in enumerate(post_b) if b["close"] > orh), None)
        if trig_idx is None:
            continue
        he = post_b[trig_idx]["close"]
        hs = (orh + orl) / 2.0
        if hs >= he:
            continue
        ht = he + plan["reward_risk"] * (he - hs)
        hist_trades += 1
        for fb in post_b[trig_idx + 1 :]:
            if fb["low"] <= hs:
                hist_stop += 1
                break
            if fb["high"] >= ht:
                hist_target += 1
                break

    if avg_r >= 0.15:
        verdict = "POSITIVE_EDGE"
    elif avg_r >= -0.05:
        verdict = "COIN_FLIP"
    else:
        verdict = "NEGATIVE_EV"

    res = {
        "symbol": sym,
        "exchange": exch,
        "replays": replays,
        "seed": int(args.seed),
        "remaining_5m_bars": n_steps,
        "flat_by_ist": flat_by,
        "history_days": len(by_day),
        "odds_target_first_pct": p_target,
        "odds_stop_first_pct": p_stop,
        "odds_neither_pct": p_neither,
        "avg_r": avg_r,
        "historical_orb_sessions": hist_trades,
        "historical_target_hits": hist_target,
        "historical_stop_hits": hist_stop,
        "verdict": verdict,
        "plan": plan,
    }
    if args.write:
        _write_json(Path("trader_in/timemachine.json"), res)

    if args.as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Time Machine: {sym} ({exch}) | {replays:,} replays ({len(by_day)} NSE sessions, {n_steps} bars to {flat_by} IST)")
        print(f"  Target first (₹{target:.2f}): {p_target:.1f}%")
        print(f"  Stop first   (₹{stop:.2f}): {p_stop:.1f}%")
        print(f"  Neither by {flat_by} IST  : {p_neither:.1f}%")
        print(f"  Average R                 : {avg_r:+.3f}R")
        print(f"  Past ORB setups ({len(by_day)}d)   : {hist_trades} fired | {hist_target} target, {hist_stop} stop")
        print(f"  Verdict                   : {verdict}")


def cmd_size(args: argparse.Namespace) -> None:
    cfg = load_config()
    plan_path = Path("trader_in/plan.json")
    if not plan_path.exists():
        raise SystemExit("trader_in/plan.json not found. Run `exit --write` first.")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))

    capital = args.capital if args.capital is not None else cfg.get("capital_inr")
    capital_source = "config_or_arg"
    if capital is None:
        try:
            session = GrowwSession()
            m = session.call("get_available_margin_details", timeout=10)
            eq = m.get("equity_margin_details") or {}
            capital = float(eq.get("mis_balance_available") or m.get("clear_cash") or 0.0)
            capital_source = "groww_live_margin"
        except Exception:
            capital = 10000.0
            capital_source = "fallback_default"
    capital = float(capital)

    max_loss = float(args.max_loss if args.max_loss is not None else cfg["max_loss_per_trade_inr"])
    entry = float(plan["entry"])
    stop = float(plan["stop"])
    target = float(plan["target"])
    risk_per_sh = float(plan["risk_per_share"])

    # Four limits in whole shares
    by_risk = int(math.floor(max_loss / risk_per_sh))
    by_pos_cap = int(math.floor((capital * float(cfg["max_position_pct"])) / entry))
    by_max_order = int(math.floor(float(cfg["max_order_inr"]) / entry))
    spendable_cash = capital * (1.0 - float(cfg["cash_buffer_pct"]))
    by_cash = int(math.floor(spendable_cash / entry))

    limits = {
        "max_loss_per_trade": by_risk,
        "position_cap": by_pos_cap,
        "max_order": by_max_order,
        "cash_after_buffer": by_cash,
    }
    qty = min(limits.values())
    binding = [k for k, v in limits.items() if v == qty][0]

    if qty <= 0:
        raise SystemExit(
            f"REFUSED: 0 whole shares fit your INR limits for {plan['symbol']} @ ₹{entry:.2f} "
            f"(capital ₹{capital:.2f} [{capital_source}], spendable ₹{spendable_cash:.2f}, risk/sh ₹{risk_per_sh:.2f}). "
            f"Binding limit: {binding} -> {limits}"
        )

    notional = round(qty * entry, 2)
    est_max_loss = round(qty * risk_per_sh, 2)
    est_profit = round(qty * (target - entry), 2)
    product = (args.product or cfg.get("product") or "MIS").upper()
    otype = (args.order_type or "MARKET").upper()

    groww_payload = {
        "trading_symbol": plan["symbol"],
        "exchange": plan["exchange"],
        "segment": cfg.get("segment", "CASH"),
        "transaction_type": "BUY",
        "quantity": qty,
        "order_type": otype,
        "product": product,
        "validity": "DAY",
        "price": round(entry, 2) if otype == "LIMIT" else 0.0,
    }
    fp = hashlib.sha256(json.dumps(groww_payload, sort_keys=True).encode()).hexdigest()[:16]

    order_entry = {
        "index": 1,
        "fingerprint": fp,
        "symbol": plan["symbol"],
        "exchange": plan["exchange"],
        "side": "BUY",
        "quantity": qty,
        "product": product,
        "entry": entry,
        "stop_loss": stop,
        "take_profit": target,
        "notional_inr": notional,
        "max_loss_inr": est_max_loss,
        "target_profit_inr": est_profit,
        "reward_risk": plan["reward_risk"],
        "binding_limit": binding,
        "limits_shares": limits,
        "capital_inr": round(capital, 2),
        "capital_source": capital_source,
        "flat_by_ist": plan["flat_by_ist"],
        "groww_place_order": groww_payload,
        "why": f"{plan['stop_rule']} stop ₹{stop:.2f}, {plan['target_rule']} target ₹{target:.2f}, bound by {binding}",
    }

    doc = {
        "generated_at_ist": now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "currency": "INR",
        "paper": bool(cfg.get("paper", True)),
        "orders": [order_entry],
    }
    if args.write:
        _write_json(Path("trader_in/orders.json"), doc)

    if args.as_json:
        print(json.dumps(doc, indent=2))
    else:
        print(f"Position Sizing: {plan['symbol']} ({plan['exchange']}, {product})")
        print(f"  Capital : ₹{capital:,.2f} ({capital_source}) | Spendable (after buffer): ₹{spendable_cash:,.2f}")
        print(f"  Shares  : {qty} (binding limit: {binding}; limits={limits})")
        print(f"  Notional: ₹{notional:,.2f} | Max loss at stop ₹{stop:.2f}: ₹{est_max_loss:,.2f} | Target ₹{target:.2f}: +₹{est_profit:,.2f}")
        if args.write:
            print("  Wrote -> trader_in/orders.json (run groww-broker risk check next)")


def main() -> None:
    p = argparse.ArgumentParser(description="NSE/BSE Trade Planner, Time Machine & INR Sizer")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_cfg = sub.add_parser("init-config")
    sp_cfg.add_argument("--config", default="trader_in/config.json")
    sp_cfg.add_argument("--capital", type=float)
    sp_cfg.add_argument("--max-loss", type=float)
    sp_cfg.add_argument("--daily-limit", type=float)
    sp_cfg.add_argument("--product", choices=["MIS", "CNC"])

    sp_en = sub.add_parser("entry")
    sp_en.add_argument("symbol")
    sp_en.add_argument("--exchange", default="NSE", choices=["NSE", "BSE"])
    sp_en.add_argument("--date")
    sp_en.add_argument("--or-end", default="09:30")
    sp_en.add_argument("--at")
    sp_en.add_argument("--level", type=float)
    sp_en.add_argument("--write", action="store_true")
    sp_en.add_argument("--json", action="store_true", dest="as_json")

    sp_ex = sub.add_parser("exit")
    sp_ex.add_argument("--symbol")
    sp_ex.add_argument("--exchange", choices=["NSE", "BSE"])
    sp_ex.add_argument("--entry", type=float)
    sp_ex.add_argument("--entry-time")
    sp_ex.add_argument("--stop", type=float)
    sp_ex.add_argument("--stop-pct", type=float)
    sp_ex.add_argument("--stop-mode", default="or_midpoint", choices=["or_midpoint", "or_low"])
    sp_ex.add_argument("--target", type=float)
    sp_ex.add_argument("--r", type=float, default=2.0)
    sp_ex.add_argument("--tick", type=float, default=0.05)
    sp_ex.add_argument("--write", action="store_true")
    sp_ex.add_argument("--json", action="store_true", dest="as_json")

    sp_tm = sub.add_parser("timemachine")
    sp_tm.add_argument("--replays", type=int, default=10000)
    sp_tm.add_argument("--seed", type=int, default=19)
    sp_tm.add_argument("--until", help="End replay at HH:MM IST (default 15:15)")
    sp_tm.add_argument("--write", action="store_true")
    sp_tm.add_argument("--json", action="store_true", dest="as_json")

    sp_sz = sub.add_parser("size")
    sp_sz.add_argument("--capital", type=float, help="Override capital in INR (default: live Groww margin)")
    sp_sz.add_argument("--max-loss", type=float, help="Override max loss per trade in INR")
    sp_sz.add_argument("--product", choices=["MIS", "CNC"])
    sp_sz.add_argument("--order-type", choices=["MARKET", "LIMIT"], default="MARKET")
    sp_sz.add_argument("--write", action="store_true")
    sp_sz.add_argument("--json", action="store_true", dest="as_json")

    args = p.parse_args()
    {
        "init-config": cmd_init_config,
        "entry": cmd_entry,
        "exit": cmd_exit,
        "timemachine": cmd_timemachine,
        "size": cmd_size,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
