"""Groww Risk Manager & Order Ticket / Approval Gate (NSE/BSE, IST, INR).

Enforces:
  1. Risk check PASS today with matching order SHA-256 fingerprint
  2. Explicit user 'yes' recorded word-for-word per individual order
  3. Paper/dry-run default (live orders only via groww_place_order MCP tool with
     GROWW_ENABLE_LIVE_ORDERS=true and confirm_live_execution='I_CONFIRM_LIVE_ORDER')
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

_PLUGIN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_PLUGIN_ROOT / "server"))
from groww_client import GrowwSession, live_orders_enabled, market_status_ist, now_ist

_PLANNER_DIR = _PLUGIN_ROOT / "skills" / "groww-plan"
sys.path.insert(0, str(_PLANNER_DIR))
from planner import load_config


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _fingerprint(order: Dict[str, Any]) -> str:
    payload = order.get("groww_place_order") or order
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def cmd_risk(args: argparse.Namespace) -> None:
    cfg = load_config()
    orders_doc = _read_json(Path("trader_in/orders.json"))
    if not orders_doc or not orders_doc.get("orders"):
        raise SystemExit("No proposed orders found in trader_in/orders.json.")

    now = now_ist(args.now)
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    ms = market_status_ist(now)

    broker_log = _read_json(Path("trader_in/state/broker.json"), {"events": []})
    today_entries = [
        e for e in broker_log.get("events", [])
        if e.get("date") == today and e.get("type") == "placed" and e.get("side") == "BUY"
    ]
    risked_today = sum(float(e.get("max_loss_inr") or 0.0) for e in today_entries)
    trades_today = len(today_entries)

    verdicts: List[Dict[str, Any]] = []
    for o in orders_doc["orders"]:
        fp = o.get("fingerprint") or _fingerprint(o)
        sym = o["symbol"].upper()
        side = o["side"].upper()
        is_exit = bool(o.get("is_flatten")) or side == "SELL"
        reasons: List[str] = []

        if sym in [s.upper() for s in cfg.get("blocked_symbols", [])]:
            reasons.append(f"Symbol {sym} is on blocked_symbols list")

        seg = (o.get("groww_place_order", {}).get("segment") or "CASH").upper()
        if seg == "FNO" and not cfg.get("allow_fno", False):
            reasons.append("F&O segment blocked (allow_fno is false)")

        if not is_exit:
            if not args.allow_closed and not ms["is_open"]:
                reasons.append(f"NSE market is {ms['state']} ({ms['now_ist']}); pass --allow-closed for offline paper check")
            win_start = cfg.get("entry_window_start_ist", "09:30")
            win_end = cfg.get("entry_window_end_ist", "14:45")
            if not args.allow_closed and not (win_start <= hhmm <= win_end):
                reasons.append(f"Outside entry window {win_start}-{win_end} IST (now {hhmm} IST; MIS square-off risk)")

            stop = o.get("stop_loss")
            entry = float(o.get("entry") or 0)
            if not stop or float(stop) >= entry:
                reasons.append("Missing or invalid stop_loss (must be strictly below entry)")

            rr = float(o.get("reward_risk") or 0)
            min_rr = float(cfg.get("min_rr", 1.5))
            if rr < min_rr:
                reasons.append(f"Reward:Risk {rr:.2f} below minimum {min_rr:.2f}")

            max_loss = float(o.get("max_loss_inr") or 0)
            limit_trade = float(cfg.get("max_loss_per_trade_inr", 250.0))
            if max_loss > limit_trade + 0.01:
                reasons.append(f"Max loss ₹{max_loss:.2f} exceeds per-trade limit ₹{limit_trade:.2f}")

            daily_limit = float(cfg.get("daily_loss_limit_inr", 500.0))
            if risked_today + max_loss > daily_limit + 0.01:
                reasons.append(f"Daily risk ₹{risked_today + max_loss:.2f} exceeds daily limit ₹{daily_limit:.2f}")

            max_trades = int(cfg.get("max_trades_per_day", 3))
            if trades_today >= max_trades:
                reasons.append(f"Daily trade limit reached ({trades_today}/{max_trades})")

            notional = float(o.get("notional_inr") or 0)
            max_ord = float(cfg.get("max_order_inr", 25000.0))
            if notional > max_ord + 0.01:
                reasons.append(f"Order notional ₹{notional:,.2f} exceeds max_order_inr ₹{max_ord:,.2f}")

        status = "PASS" if not reasons else "BLOCK"
        verdicts.append({
            "index": o.get("index", 1),
            "symbol": sym,
            "side": side,
            "fingerprint": fp,
            "status": status,
            "reasons": reasons,
            "checked_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
            "date": today,
            "is_exit": is_exit,
        })

    out = {
        "date": today,
        "checked_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "risked_today_inr": round(risked_today, 2),
        "trades_today": trades_today,
        "verdicts": verdicts,
    }
    if not args.no_write:
        _write_json(Path("trader_in/state/risk.json"), out)

    if args.as_json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Groww Risk Check | {out['checked_at_ist']} | Risked today: ₹{risked_today:.2f} ({trades_today} trades)")
        for v in verdicts:
            tag = "PASS" if v["status"] == "PASS" else "BLOCK"
            print(f"  Order {v['index']} ({v['side']} {v['symbol']}, fp={v['fingerprint']}): {tag}")
            for r in v["reasons"]:
                print(f"    - {r}")


def cmd_show(args: argparse.Namespace) -> None:
    orders_doc = _read_json(Path("trader_in/orders.json"))
    if not orders_doc or not orders_doc.get("orders"):
        raise SystemExit("No orders in trader_in/orders.json.")
    risk_doc = _read_json(Path("trader_in/state/risk.json"), {})
    today = now_ist(args.now).strftime("%Y-%m-%d")
    verdict_map = {
        v["fingerprint"]: v
        for v in risk_doc.get("verdicts", [])
        if v.get("date") == today
    }
    mode_label = "LIVE (GROWW_ENABLE_LIVE_ORDERS=true)" if live_orders_enabled() else "PAPER / DRY-RUN (live disabled)"

    for o in orders_doc["orders"]:
        fp = o.get("fingerprint") or _fingerprint(o)
        v = verdict_map.get(fp)
        ready = bool(v and v.get("status") == "PASS")
        print(f"ORDER {o.get('index', 1)} of {len(orders_doc['orders'])} | {mode_label} | Groww ({o['exchange']})")
        print(f"  {o['side']} {o['quantity']} {o['symbol']} ({o['product']}, {o['groww_place_order']['order_type']}, DAY)")
        if o.get("stop_loss"):
            print(f"  stop-loss  : ₹{o['stop_loss']:.2f}  | take-profit: ₹{o['take_profit']:.2f}")
            print(f"  notional   : ₹{o['notional_inr']:,.2f} | max loss at stop: ₹{o['max_loss_inr']:,.2f}")
        print(f"  flat-by    : {o.get('flat_by_ist', '15:15')} IST")
        if o.get("why"):
            print(f"  why        : {o['why']}")
        if ready:
            print(f"  STATUS     : READY (risk PASS today, fp={fp}) — waiting for explicit 'yes'")
        else:
            why_not = "; ".join(v["reasons"]) if v and v.get("reasons") else "not checked by risk today"
            print(f"  STATUS     : NOT READY ({why_not})")
        print("  groww_place_order JSON:")
        print("    " + json.dumps(o["groww_place_order"]))


def cmd_approve(args: argparse.Namespace) -> None:
    orders_doc = _read_json(Path("trader_in/orders.json"))
    if not orders_doc or not orders_doc.get("orders"):
        raise SystemExit("No orders in trader_in/orders.json.")
    order = next((o for o in orders_doc["orders"] if int(o.get("index", 1)) == int(args.index)), None)
    if not order:
        raise SystemExit(f"Order index {args.index} not found.")

    fp = order.get("fingerprint") or _fingerprint(order)
    today = now_ist(args.now).strftime("%Y-%m-%d")
    risk_doc = _read_json(Path("trader_in/state/risk.json"), {})
    v = next((x for x in risk_doc.get("verdicts", []) if x.get("fingerprint") == fp and x.get("date") == today), None)
    if not v or v.get("status") != "PASS":
        raise SystemExit("Not recorded: order does not have a risk PASS from today.")

    reply = args.reply.strip()
    norm = reply.lower().strip(".! ")
    valid_yes = norm in ("yes", f"yes {order['symbol'].lower()}", f"yes order {args.index}", "yes place it")
    if not valid_yes:
        print(f"Not recorded: reply {reply!r} is not an explicit yes for this single order.")
        sys.exit(2)

    log_path = Path("trader_in/state/broker.json")
    log = _read_json(log_path, {"events": []})
    log["events"].append({
        "type": "approved",
        "date": today,
        "at_ist": now_ist(args.now).strftime("%Y-%m-%d %H:%M:%S IST"),
        "index": order.get("index", 1),
        "symbol": order["symbol"],
        "side": order["side"],
        "fingerprint": fp,
        "reply": reply,
    })
    _write_json(log_path, log)
    print(f"Recorded your yes for ORDER {args.index} ({order['side']} {order['quantity']} {order['symbol']}, fp={fp}).")


def cmd_flatten(args: argparse.Namespace) -> None:
    session = GrowwSession()
    orders: List[Dict[str, Any]] = []
    if args.symbol and args.qty:
        targets = [{"trading_symbol": args.symbol.upper(), "quantity": int(args.qty), "exchange": args.exchange, "product": args.product}]
    else:
        raw = session.call("get_positions_for_user", segment="CASH", timeout=10)
        positions = raw.get("positions", []) if isinstance(raw, dict) else raw
        targets = [p for p in positions if int(p.get("quantity") or 0) != 0]

    if not targets:
        print("No open intraday CASH positions on Groww to flatten.")
        return

    for idx, pos in enumerate(targets, 1):
        qty = int(pos.get("quantity", 0))
        side = "SELL" if qty > 0 else "BUY"
        abs_qty = abs(qty)
        sym = pos["trading_symbol"].upper()
        exch = (pos.get("exchange") or args.exchange).upper()
        prod = (pos.get("product") or args.product).upper()
        payload = {
            "trading_symbol": sym,
            "exchange": exch,
            "segment": "CASH",
            "transaction_type": side,
            "quantity": abs_qty,
            "order_type": "MARKET",
            "product": prod,
            "validity": "DAY",
            "price": 0.0,
        }
        fp = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
        orders.append({
            "index": idx,
            "fingerprint": fp,
            "symbol": sym,
            "exchange": exch,
            "side": side,
            "quantity": abs_qty,
            "product": prod,
            "is_flatten": True,
            "flat_by_ist": "15:15",
            "groww_place_order": payload,
            "why": "Intraday square-off before 15:15 IST MIS auto-square-off",
        })

    doc = {
        "generated_at_ist": now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "currency": "INR",
        "paper": not live_orders_enabled(),
        "orders": orders,
    }
    _write_json(Path("trader_in/orders.json"), doc)
    print(f"Prepared {len(orders)} flatten order(s) in trader_in/orders.json. Run `risk` then `show` next.")


def main() -> None:
    p = argparse.ArgumentParser(description="Groww Risk Manager & Order Approval Gate")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_r = sub.add_parser("risk")
    sp_r.add_argument("--now")
    sp_r.add_argument("--allow-closed", action="store_true", help="Allow offline/after-hours paper check")
    sp_r.add_argument("--no-write", action="store_true")
    sp_r.add_argument("--json", action="store_true", dest="as_json")

    sp_s = sub.add_parser("show")
    sp_s.add_argument("--now")

    sp_a = sub.add_parser("approve")
    sp_a.add_argument("--index", type=int, default=1)
    sp_a.add_argument("--reply", required=True)
    sp_a.add_argument("--now")

    sp_f = sub.add_parser("flatten")
    sp_f.add_argument("--symbol")
    sp_f.add_argument("--qty", type=int)
    sp_f.add_argument("--exchange", default="NSE")
    sp_f.add_argument("--product", default="MIS")

    args = p.parse_args()
    {"risk": cmd_risk, "show": cmd_show, "approve": cmd_approve, "flatten": cmd_flatten}[args.cmd](args)


if __name__ == "__main__":
    main()
