"""Local Stdio MCP Server for Groww Trade API (Antigravity plugin: groww-trader).

Safety defaults:
- All portfolio, margin, holdings, positions, instrument, quote, and candle tools are read-only.
- Order placement and cancellation default to DRY-RUN / PAPER simulation unless
  GROWW_ENABLE_LIVE_ORDERS=true is explicitly set in the user's Windows environment AND
  explicit confirmation text is passed.
- stdout is strictly reserved for JSON-RPC 2.0 frames; all library output is redirected to stderr.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from typing import Any, Dict, List

# Reserve real stdout for JSON-RPC frames BEFORE importing anything that might print.
_RPC_OUT = sys.stdout
sys.stdout = sys.stderr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from groww_client import GrowwSession, live_orders_enabled, market_status_ist, sanitize_json

SERVER_INFO = {"name": "groww-trader-mcp", "version": "1.0.0"}
SESSION = GrowwSession()

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "groww_market_status",
        "description": "Check current IST time and whether NSE/BSE cash market (09:15-15:30 IST) is open, pre-open, or closed, plus MIS auto-square-off guidance.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "groww_get_profile",
        "description": "Read-only: Fetch the connected Groww user profile (UCC, enabled exchanges NSE/BSE, active segments CASH/FNO/COMMODITY, DDPI status).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "groww_get_margin",
        "description": "Read-only: Fetch available cash, equity CNC/MIS balance, F&O margin, and net margin used from Groww.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "groww_get_holdings",
        "description": "Read-only: Fetch demat equity holdings from Groww, optionally enriched with current LTP and unrealized P&L via Groww/Yahoo fallback.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_quotes": {
                    "type": "boolean",
                    "description": "If true, fetch current LTP per holding to compute current value and unrealized P&L.",
                    "default": True,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_get_positions",
        "description": "Read-only: Fetch open intraday/F&O positions from Groww.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "segment": {
                    "type": "string",
                    "enum": ["CASH", "FNO", "COMMODITY"],
                    "description": "Optional segment filter.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_get_orders",
        "description": "Read-only: Fetch today's Groww order book.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "segment": {"type": "string", "enum": ["CASH", "FNO", "COMMODITY"]},
                "page": {"type": "integer", "default": 0},
                "page_size": {"type": "integer", "default": 25},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_get_smart_orders",
        "description": "Read-only: Fetch active/recent GTT and OCO smart orders from Groww.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "smart_order_type": {"type": "string", "enum": ["GTT", "OCO"]},
                "segment": {"type": "string", "enum": ["CASH", "FNO", "COMMODITY"]},
                "status": {"type": "string", "enum": ["ACTIVE", "TRIGGERED", "COMPLETED", "CANCELLED", "EXPIRED", "FAILED"]},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_get_instrument",
        "description": "Read-only: Look up official Groww instrument metadata (groww_symbol, tick_size, lot_size, ISIN, segment) for an NSE/BSE trading symbol.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trading_symbol": {"type": "string", "description": "NSE/BSE trading symbol, e.g. RELIANCE, TCS, INFY, HDFCBANK."},
                "exchange": {"type": "string", "enum": ["NSE", "BSE"], "default": "NSE"},
            },
            "required": ["trading_symbol"],
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_get_quote",
        "description": "Read-only: Fetch latest quote (LTP, day high/low, prev close, change %, volume) for an NSE/BSE stock. Uses Groww live feed if enabled, otherwise automatically falls back to free Yahoo Finance (.NS/.BO).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trading_symbol": {"type": "string", "description": "NSE/BSE trading symbol, e.g. RELIANCE, TCS, SBIN."},
                "exchange": {"type": "string", "enum": ["NSE", "BSE"], "default": "NSE"},
                "segment": {"type": "string", "enum": ["CASH", "FNO", "COMMODITY"], "default": "CASH"},
            },
            "required": ["trading_symbol"],
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_get_candles",
        "description": "Read-only: Fetch OHLCV candles in IST for an NSE/BSE stock. Uses Groww historical API if enabled, otherwise Yahoo Finance (.NS/.BO).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trading_symbol": {"type": "string", "description": "NSE/BSE trading symbol, e.g. RELIANCE."},
                "exchange": {"type": "string", "enum": ["NSE", "BSE"], "default": "NSE"},
                "interval": {"type": "string", "enum": ["1m", "5m", "15m", "30m", "1h", "1d"], "default": "5m"},
                "range": {"type": "string", "enum": ["1d", "5d", "1mo", "60d", "3mo", "6mo", "1y"], "default": "5d"},
                "tail": {"type": "integer", "description": "Return only the last N bars (default 40, max 200).", "default": 40},
            },
            "required": ["trading_symbol"],
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_check_order_margin",
        "description": "Read-only: Preview required margin for a proposed Groww equity/F&O order without placing it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trading_symbol": {"type": "string"},
                "transaction_type": {"type": "string", "enum": ["BUY", "SELL"]},
                "quantity": {"type": "integer", "minimum": 1},
                "price": {"type": "number", "description": "Limit price (or estimated market price) in INR."},
                "order_type": {"type": "string", "enum": ["MARKET", "LIMIT", "SL", "SL_M"], "default": "MARKET"},
                "product": {"type": "string", "enum": ["MIS", "CNC", "NRML"], "default": "MIS"},
                "exchange": {"type": "string", "enum": ["NSE", "BSE"], "default": "NSE"},
                "segment": {"type": "string", "enum": ["CASH", "FNO"], "default": "CASH"},
            },
            "required": ["trading_symbol", "transaction_type", "quantity", "price"],
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_place_order",
        "description": (
            "SAFETY-GATED order executor. Runs in DRY-RUN/PAPER mode by default unless GROWW_ENABLE_LIVE_ORDERS=true "
            "is set in Windows User env vars AND confirm_live_execution='I_CONFIRM_LIVE_ORDER' is passed after explicit user approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "trading_symbol": {"type": "string"},
                "transaction_type": {"type": "string", "enum": ["BUY", "SELL"]},
                "quantity": {"type": "integer", "minimum": 1},
                "order_type": {"type": "string", "enum": ["MARKET", "LIMIT", "SL", "SL_M"], "default": "MARKET"},
                "product": {"type": "string", "enum": ["MIS", "CNC", "NRML"], "default": "MIS"},
                "exchange": {"type": "string", "enum": ["NSE", "BSE"], "default": "NSE"},
                "segment": {"type": "string", "enum": ["CASH", "FNO"], "default": "CASH"},
                "validity": {"type": "string", "enum": ["DAY", "IOC"], "default": "DAY"},
                "price": {"type": "number", "default": 0.0},
                "trigger_price": {"type": "number"},
                "order_reference_id": {"type": "string"},
                "confirm_live_execution": {
                    "type": "string",
                    "description": "Must equal 'I_CONFIRM_LIVE_ORDER' AND GROWW_ENABLE_LIVE_ORDERS must be 'true' to submit a real order. Otherwise runs DRY-RUN simulation.",
                    "default": "",
                },
            },
            "required": ["trading_symbol", "transaction_type", "quantity"],
            "additionalProperties": False,
        },
    },
    {
        "name": "groww_cancel_order",
        "description": "SAFETY-GATED: Cancel an open Groww order. Blocked unless GROWW_ENABLE_LIVE_ORDERS=true and confirm_live_cancel='I_CONFIRM_CANCEL'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "groww_order_id": {"type": "string"},
                "segment": {"type": "string", "enum": ["CASH", "FNO", "COMMODITY"], "default": "CASH"},
                "confirm_live_cancel": {"type": "string", "default": ""},
            },
            "required": ["groww_order_id"],
            "additionalProperties": False,
        },
    },
]


def handle_tool(name: str, args: Dict[str, Any]) -> Any:
    if name == "groww_market_status":
        return market_status_ist()

    if name == "groww_get_profile":
        return {
            "live_orders_enabled": live_orders_enabled(),
            "profile": sanitize_json(SESSION.call("get_user_profile", timeout=10)),
        }

    if name == "groww_get_margin":
        return sanitize_json(SESSION.call("get_available_margin_details", timeout=10))

    if name == "groww_get_holdings":
        raw = sanitize_json(SESSION.call("get_holdings_for_user", timeout=10))
        holdings = raw.get("holdings", []) if isinstance(raw, dict) else raw
        if args.get("include_quotes", True) and isinstance(holdings, list):
            enriched = []
            total_invested = 0.0
            total_current = 0.0
            for h in holdings:
                row = dict(h)
                qty = float(row.get("quantity") or 0)
                avg = float(row.get("average_price") or 0)
                invested = round(qty * avg, 2)
                total_invested += invested
                row["invested_value"] = invested
                sym = row.get("trading_symbol")
                if sym and qty > 0:
                    try:
                        q = SESSION.get_quote_with_fallback(sym, "NSE", "CASH")
                        ltp = q.get("ltp") or (q.get("quote", {}) or {}).get("last_price")
                        if ltp is not None:
                            ltp = float(ltp)
                            cur_val = round(qty * ltp, 2)
                            pnl = round(cur_val - invested, 2)
                            pnl_pct = round((pnl / invested) * 100.0, 2) if invested > 0 else 0.0
                            row["ltp"] = round(ltp, 2)
                            row["quote_source"] = q.get("source")
                            row["current_value"] = cur_val
                            row["unrealized_pnl"] = pnl
                            row["unrealized_pnl_pct"] = pnl_pct
                            total_current += cur_val
                    except Exception as qe:
                        row["quote_error"] = str(qe)
                enriched.append(row)
            return {
                "count": len(enriched),
                "total_invested_inr": round(total_invested, 2),
                "total_current_inr": round(total_current, 2),
                "total_unrealized_pnl_inr": round(total_current - total_invested, 2),
                "holdings": enriched,
            }
        return raw

    if name == "groww_get_positions":
        seg = args.get("segment")
        return sanitize_json(SESSION.call("get_positions_for_user", segment=seg, timeout=10))

    if name == "groww_get_orders":
        return sanitize_json(
            SESSION.call(
                "get_order_list",
                page=int(args.get("page", 0)),
                page_size=int(args.get("page_size", 25)),
                segment=args.get("segment"),
                timeout=10,
            )
        )

    if name == "groww_get_smart_orders":
        return sanitize_json(
            SESSION.call(
                "get_smart_order_list",
                smart_order_type=args.get("smart_order_type"),
                segment=args.get("segment"),
                status=args.get("status"),
                timeout=10,
            )
        )

    if name == "groww_get_instrument":
        sym = args["trading_symbol"].strip().upper()
        exch = args.get("exchange", "NSE").strip().upper()
        return sanitize_json(SESSION.call("get_instrument_by_exchange_and_trading_symbol", exch, sym))

    if name == "groww_get_quote":
        return sanitize_json(
            SESSION.get_quote_with_fallback(
                args["trading_symbol"],
                exchange=args.get("exchange", "NSE"),
                segment=args.get("segment", "CASH"),
            )
        )

    if name == "groww_get_candles":
        res = SESSION.get_candles_with_fallback(
            args["trading_symbol"],
            exchange=args.get("exchange", "NSE"),
            segment="CASH",
            interval=args.get("interval", "5m"),
            range_str=args.get("range", "5d"),
        )
        tail = min(max(int(args.get("tail", 40)), 1), 200)
        if isinstance(res.get("bars"), list) and len(res["bars"]) > tail:
            res["bars"] = res["bars"][-tail:]
            res["returned_bars"] = len(res["bars"])
        return sanitize_json(res)

    if name == "groww_check_order_margin":
        order = {
            "trading_symbol": args["trading_symbol"].strip().upper(),
            "transaction_type": args["transaction_type"].strip().upper(),
            "quantity": int(args["quantity"]),
            "price": float(args["price"]),
            "order_type": args.get("order_type", "MARKET").strip().upper(),
            "product": args.get("product", "MIS").strip().upper(),
            "exchange": args.get("exchange", "NSE").strip().upper(),
        }
        seg = args.get("segment", "CASH").strip().upper()
        return sanitize_json(SESSION.call("get_order_margin_details", seg, [order], timeout=10))

    if name == "groww_place_order":
        sym = args["trading_symbol"].strip().upper()
        exch = args.get("exchange", "NSE").strip().upper()
        seg = args.get("segment", "CASH").strip().upper()
        side = args["transaction_type"].strip().upper()
        qty = int(args["quantity"])
        otype = args.get("order_type", "MARKET").strip().upper()
        product = args.get("product", "MIS").strip().upper()
        validity = args.get("validity", "DAY").strip().upper()
        price = float(args.get("price", 0.0))
        trigger_price = args.get("trigger_price")
        ref_id = args.get("order_reference_id")
        confirm = (args.get("confirm_live_execution") or "").strip()

        payload = {
            "validity": validity,
            "exchange": exch,
            "order_type": otype,
            "product": product,
            "quantity": qty,
            "segment": seg,
            "trading_symbol": sym,
            "transaction_type": side,
            "price": price,
            "trigger_price": trigger_price,
            "order_reference_id": ref_id,
        }

        if not live_orders_enabled() or confirm != "I_CONFIRM_LIVE_ORDER":
            reason = (
                "GROWW_ENABLE_LIVE_ORDERS is not 'true' (paper/dry-run safety mode is ON)"
                if not live_orders_enabled()
                else "confirm_live_execution did not equal 'I_CONFIRM_LIVE_ORDER'"
            )
            inst_info = None
            try:
                inst_info = sanitize_json(SESSION.call("get_instrument_by_exchange_and_trading_symbol", exch, sym))
            except Exception as ie:
                inst_info = {"lookup_error": str(ie)}
            return {
                "mode": "DRY_RUN_PAPER",
                "executed": False,
                "reason": reason,
                "order_payload": payload,
                "instrument": {
                    "groww_symbol": (inst_info or {}).get("groww_symbol"),
                    "tick_size": (inst_info or {}).get("tick_size"),
                    "lot_size": (inst_info or {}).get("lot_size"),
                },
                "how_to_enable_live": "Run scripts/rotate_keys.ps1 (option 3) to set GROWW_ENABLE_LIVE_ORDERS=true, then explicitly confirm the order in chat.",
            }

        res = SESSION.call(
            "place_order",
            validity=validity,
            exchange=exch,
            order_type=otype,
            product=product,
            quantity=qty,
            segment=seg,
            trading_symbol=sym,
            transaction_type=side,
            order_reference_id=ref_id,
            price=price,
            trigger_price=trigger_price,
            timeout=15,
        )
        return {"mode": "LIVE", "executed": True, "order_payload": payload, "broker_response": sanitize_json(res)}

    if name == "groww_cancel_order":
        if not live_orders_enabled() or (args.get("confirm_live_cancel") or "").strip() != "I_CONFIRM_CANCEL":
            return {
                "mode": "DRY_RUN_BLOCKED",
                "cancelled": False,
                "reason": "Live order cancellation requires GROWW_ENABLE_LIVE_ORDERS=true and confirm_live_cancel='I_CONFIRM_CANCEL'.",
            }
        res = SESSION.call(
            "cancel_order",
            groww_order_id=args["groww_order_id"],
            segment=args.get("segment", "CASH").strip().upper(),
            timeout=10,
        )
        return {"mode": "LIVE", "cancelled": True, "broker_response": sanitize_json(res)}

    raise ValueError(f"Unknown tool: {name}")


def send_rpc(msg: Dict[str, Any]) -> None:
    line = json.dumps(msg, ensure_ascii=False)
    _RPC_OUT.write(line + "\n")
    _RPC_OUT.flush()


def main() -> None:
    for raw_line in sys.stdin:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        req_id = None
        try:
            req = json.loads(raw_line)
            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            if method == "initialize":
                proto = params.get("protocolVersion", "2024-11-05")
                send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": SERVER_INFO,
                    },
                })
            elif method in ("notifications/initialized", "notifications/cancelled"):
                continue
            elif method == "ping":
                send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                try:
                    data = handle_tool(tname, targs)
                    send_rpc({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(data, indent=2, ensure_ascii=False)}],
                            "isError": False,
                        },
                    })
                except Exception as te:
                    send_rpc({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Error in {tname}: {type(te).__name__}: {te}"}],
                            "isError": True,
                        },
                    })
            elif req_id is not None:
                send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                })
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            if req_id is not None:
                send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                })


if __name__ == "__main__":
    main()
