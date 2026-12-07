"""Groww NSE/BSE Intraday MIS Dashboard Server (localhost:8765).

Read-only & paper-first by default:
- Pulls live Groww cash, margin, MIS leverage per stock, holdings, and open positions.
- Scans all 495 NIFTY 500 stocks (NSE/BSE) for same-day MIS intraday trade setups.
- Evaluates risk gates and writes trader_in/orders.json + trader_in/state/risk.json on demand,
  but NEVER auto-submits live broker orders from the dashboard.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

LOCAL_PLUGIN_SERVER = ROOT / "groww-trader-plugin" / "server"
PLUGIN_SERVER = Path(os.path.expanduser("~")) / ".gemini" / "config" / "plugins" / "groww-trader" / "server"
for _srv in (PLUGIN_SERVER, LOCAL_PLUGIN_SERVER):
    if _srv.exists() and str(_srv) not in sys.path:
        sys.path.insert(0, str(_srv))

from groww_client import GrowwSession, live_orders_enabled, market_status_ist, now_ist, sanitize_json
import email_sender
import news_engine
from options_engine import (
    close_opt_trade_by_id,
    enter_option_paper_trade,
    get_options_dashboard_state,
    manage_open_option_trades,
)
from paper_engine import (
    close_trade_by_id,
    enter_new_quick_trades,
    generate_daily_pnl_report,
    get_dashboard_paper_state,
    mark_and_manage_open_trades,
)
from scanner_engine import estimate_intraday_charges, fetch_groww_mis_margin, run_daily_mis_scan
import telegram_bot

SESSION = GrowwSession()
SCAN_LOCK = threading.Lock()
PAPER_LOCK = threading.Lock()


def get_account_bundle(include_holdings_quotes: bool = True) -> Dict[str, Any]:
    ms = market_status_ist()
    profile = sanitize_json(SESSION.call("get_user_profile", timeout=10))
    margin = sanitize_json(SESSION.call("get_available_margin_details", timeout=10))
    positions_raw = sanitize_json(SESSION.call("get_positions_for_user", timeout=10))
    orders_raw = sanitize_json(SESSION.call("get_order_list", page=0, page_size=25, timeout=10))
    holdings_raw = sanitize_json(SESSION.call("get_holdings_for_user", timeout=10))

    eq_m = margin.get("equity_margin_details") or {}
    cash = float(eq_m.get("mis_balance_available") or margin.get("clear_cash") or 0.0)

    holdings = holdings_raw.get("holdings", []) if isinstance(holdings_raw, dict) else holdings_raw
    enriched = []
    tot_inv, tot_cur = 0.0, 0.0
    if include_holdings_quotes and isinstance(holdings, list):
        import concurrent.futures

        def _enrich(h: Dict[str, Any]) -> Dict[str, Any]:
            sym = h.get("trading_symbol", "")
            qty = float(h.get("quantity") or 0)
            avg = float(h.get("average_price") or 0)
            inv = round(qty * avg, 2)
            ltp, chg_pct, src = None, None, "none"
            try:
                q = SESSION.get_quote_with_fallback(sym, "NSE", "CASH")
                ltp = q.get("ltp")
                chg_pct = q.get("change_pct")
                src = q.get("source", "yahoo_fallback")
            except Exception:
                try:
                    q = SESSION.get_quote_with_fallback(sym, "BSE", "CASH")
                    ltp = q.get("ltp")
                    chg_pct = q.get("change_pct")
                    src = q.get("source", "yahoo_fallback")
                except Exception:
                    pass
            cur = round(qty * float(ltp), 2) if ltp is not None else inv
            pnl = round(cur - inv, 2)
            pnl_pct = round((pnl / inv) * 100.0, 2) if inv > 0 else 0.0
            return {
                "symbol": sym,
                "qty": qty,
                "avg_price": round(avg, 2),
                "ltp": round(float(ltp), 2) if ltp is not None else None,
                "day_chg_pct": chg_pct,
                "invested": inv,
                "current": cur,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "source": src,
            }

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            enriched = list(ex.map(_enrich, holdings))
        enriched.sort(key=lambda x: x["current"], reverse=True)
        tot_inv = round(sum(x["invested"] for x in enriched), 2)
        tot_cur = round(sum(x["current"] for x in enriched), 2)

    positions = positions_raw.get("positions", []) if isinstance(positions_raw, dict) else positions_raw
    orders = orders_raw.get("order_list", []) if isinstance(orders_raw, dict) else orders_raw

    return {
        "market_status": ms,
        "live_orders_enabled": live_orders_enabled(),
        "profile": profile,
        "margin": {
            "clear_cash": round(cash, 2),
            "net_margin_used": round(float(margin.get("net_margin_used") or 0.0), 2),
            "mis_available": round(cash, 2),
            "est_5x_buying_power": round(cash * 0.90 * 5.0, 2),
        },
        "positions": positions,
        "orders": orders,
        "holdings_summary": {
            "count": len(enriched),
            "total_invested": tot_inv,
            "total_current": tot_cur,
            "total_pnl": round(tot_cur - tot_inv, 2),
            "total_pnl_pct": round(((tot_cur - tot_inv) / tot_inv) * 100.0, 2) if tot_inv else 0.0,
        },
        "holdings": enriched,
    }


def evaluate_risk_and_ticket(body: Dict[str, Any]) -> Dict[str, Any]:
    sym = str(body.get("symbol", "")).strip().upper()
    exch = str(body.get("exchange", "NSE")).strip().upper()
    entry = float(body.get("entry") or 0.0)
    stop = float(body.get("stop") or 0.0)
    target = float(body.get("target") or 0.0)
    qty = int(body.get("quantity") or 0)
    max_loss_limit = float(body.get("max_loss_limit_inr") or 200.0)
    daily_limit = float(body.get("daily_loss_limit_inr") or 400.0)
    product = str(body.get("product", "MIS")).strip().upper()
    allow_closed = bool(body.get("allow_closed", False))

    now = now_ist()
    ms = market_status_ist(now)
    hhmm = now.strftime("%H:%M")
    today = now.strftime("%Y-%m-%d")

    margin = sanitize_json(SESSION.call("get_available_margin_details", timeout=10))
    eq_m = margin.get("equity_margin_details") or {}
    cash = float(eq_m.get("mis_balance_available") or margin.get("clear_cash") or 0.0)

    mis = fetch_groww_mis_margin(SESSION, sym, entry, exchange=exch) if product == "MIS" else {
        "mis_eligible": False,
        "mis_margin_per_share": entry,
        "total_req_per_share": entry,
        "mis_leverage": 1.0,
        "margin_source": "cnc_1x",
    }

    reasons = []
    if not sym:
        reasons.append("Missing trading symbol")
    if qty <= 0:
        reasons.append("Quantity must be at least 1 whole share")
    if stop <= 0 or stop >= entry:
        reasons.append(f"Stop ₹{stop:.2f} must be strictly below entry ₹{entry:.2f}")
    if target <= entry:
        reasons.append(f"Target ₹{target:.2f} must be strictly above entry ₹{entry:.2f}")

    risk_per_sh = max(entry - stop, 0.0)
    reward_per_sh = max(target - entry, 0.0)
    rr = round(reward_per_sh / risk_per_sh, 2) if risk_per_sh > 0 else 0.0
    if rr < 1.5:
        reasons.append(f"Reward:Risk {rr:.2f}:1 is below minimum 1.50:1")

    max_loss_pos = round(qty * risk_per_sh, 2)
    if max_loss_pos > max_loss_limit + 0.01:
        reasons.append(f"Max loss ₹{max_loss_pos:.2f} exceeds per-trade limit ₹{max_loss_limit:.2f}")
    if max_loss_pos > daily_limit + 0.01:
        reasons.append(f"Max loss ₹{max_loss_pos:.2f} exceeds daily limit ₹{daily_limit:.2f}")

    req_margin = round(qty * float(mis["total_req_per_share"]), 2)
    if req_margin > cash:
        reasons.append(f"Required {product} margin ₹{req_margin:,.2f} exceeds live Groww cash ₹{cash:,.2f}")

    if not allow_closed and not ms["is_open"]:
        reasons.append(f"NSE market is {ms['state']} ({ms['now_ist']})")
    if not allow_closed and not ("09:30" <= hhmm <= "14:45"):
        reasons.append(f"Outside NSE MIS entry window 09:30-14:45 IST (now {hhmm} IST)")

    payload = {
        "trading_symbol": sym,
        "exchange": exch,
        "segment": "CASH",
        "transaction_type": "BUY",
        "quantity": qty,
        "order_type": "MARKET",
        "product": product,
        "validity": "DAY",
        "price": 0.0,
    }
    fp = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
    status = "PASS" if not reasons else "BLOCK"
    notional = round(qty * entry, 2)
    est_charges = estimate_intraday_charges(notional) if qty > 0 else 0.0
    gross_profit = round(qty * reward_per_sh, 2)

    # Persist to workspace trader_in/orders.json + trader_in/state/risk.json for groww-broker handoff
    if body.get("save_ticket", True):
        t_dir = ROOT / "trader_in"
        (t_dir / "state").mkdir(parents=True, exist_ok=True)
        order_doc = {
            "generated_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
            "currency": "INR",
            "paper": not live_orders_enabled(),
            "orders": [{
                "index": 1,
                "fingerprint": fp,
                "symbol": sym,
                "exchange": exch,
                "side": "BUY",
                "quantity": qty,
                "product": product,
                "entry": entry,
                "stop_loss": stop,
                "take_profit": target,
                "notional_inr": notional,
                "margin_required_inr": req_margin,
                "mis_leverage": mis["mis_leverage"],
                "max_loss_inr": max_loss_pos,
                "target_profit_inr": gross_profit,
                "est_charges_inr": est_charges,
                "reward_risk": rr,
                "flat_by_ist": "15:15",
                "groww_place_order": payload,
                "why": f"Same-day {product} ({mis['mis_leverage']}x) setup from dashboard",
            }],
        }
        (t_dir / "orders.json").write_text(json.dumps(order_doc, indent=2), encoding="utf-8")
        risk_doc = {
            "date": today,
            "checked_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
            "verdicts": [{
                "index": 1,
                "symbol": sym,
                "side": "BUY",
                "fingerprint": fp,
                "status": status,
                "reasons": reasons,
                "checked_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
                "date": today,
                "is_exit": False,
            }],
        }
        (t_dir / "state" / "risk.json").write_text(json.dumps(risk_doc, indent=2), encoding="utf-8")

    return {
        "status": status,
        "reasons": reasons,
        "fingerprint": fp,
        "checked_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "mode": "LIVE_ENABLED_MANUAL_CONFIRM" if live_orders_enabled() else "PAPER_DRY_RUN",
        "live_orders_enabled": live_orders_enabled(),
        "notional_inr": notional,
        "margin_required_inr": req_margin,
        "available_cash_inr": round(cash, 2),
        "mis_leverage": mis["mis_leverage"],
        "max_loss_inr": max_loss_pos,
        "gross_profit_inr": gross_profit,
        "est_charges_inr": est_charges,
        "net_profit_inr": round(gross_profit - est_charges, 2),
        "reward_risk": rr,
        "flat_by_ist": "15:15 IST",
        "groww_place_order": payload,
    }


class DashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    def log_message(self, format: str, *args) -> None:
        pass

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, raw: bytes, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _redirect(self, location: str, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _check_auth(self) -> bool:
        """Enforce Google OAuth 2.0 (preferred) or HTTP Basic Auth for external requests."""
        # Allow direct internal VM localhost calls (no X-Forwarded-For proxy header)
        is_direct_local = (not self.headers.get("X-Forwarded-For")) and (self.client_address[0] in ("127.0.0.1", "::1"))
        if is_direct_local:
            return True

        import google_oauth
        if google_oauth.is_enabled():
            sess = google_oauth.verify_request_cookie(self.headers.get("Cookie"))
            if sess:
                return True
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/"):
                self._send_json({"error": "Google OAuth login required"}, status=401)
            else:
                self._redirect("/auth/login")
            return False

        expected_pw = (os.environ.get("DASHBOARD_PASSWORD") or "").strip()
        if not expected_pw:
            return True
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode("utf-8", errors="ignore")
                _, pw = decoded.split(":", 1) if ":" in decoded else ("", decoded)
                if pw == expected_pw:
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Groww Intraday MIS Desk"')
        self.end_headers()
        self.wfile.write(b"Authentication required")
        return False

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        host_hdr = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""

        # Public Google OAuth endpoints
        if parsed.path == "/auth/login":
            import google_oauth
            self._send_html(google_oauth.render_login_html())
            return
        if parsed.path == "/auth/google":
            import google_oauth
            if not google_oauth.is_enabled():
                self._redirect("/")
                return
            self._redirect(google_oauth.build_auth_url(host_hdr))
            return
        if parsed.path == "/auth/callback":
            import google_oauth
            qs = parse_qs(parsed.query)
            err = (qs.get("error", [""])[0] or "").strip()
            if err:
                self._send_html(google_oauth.render_login_html(f"Google sign-in cancelled ({err})."), status=403)
                return
            code = (qs.get("code", [""])[0] or "").strip()
            state = (qs.get("state", [""])[0] or "").strip()
            ok, msg, cookie_hdr = google_oauth.exchange_code_and_create_cookie(code, state, host_hdr)
            if not ok or not cookie_hdr:
                self._send_html(google_oauth.render_login_html(msg), status=403)
                return
            self._redirect("/", {"Set-Cookie": cookie_hdr})
            return
        if parsed.path == "/auth/logout":
            import google_oauth
            self._redirect("/auth/login", {"Set-Cookie": google_oauth.clear_cookie_header(host_hdr)})
            return

        if not self._check_auth():
            return
        if parsed.path == "/api/news":
            qs = parse_qs(parsed.query)
            refresh = qs.get("refresh", ["false"])[0].lower() == "true"
            try:
                self._send_json(news_engine.fetch_all_news(force_refresh=refresh))
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/status":
            self._send_json({"market_status": market_status_ist(), "live_orders_enabled": live_orders_enabled()})
            return

        if parsed.path == "/api/account":
            qs = parse_qs(parsed.query)
            inc = qs.get("quotes", ["true"])[0].lower() != "false"
            try:
                self._send_json(get_account_bundle(include_holdings_quotes=inc))
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/picks":
            qs = parse_qs(parsed.query)
            refresh = qs.get("refresh", ["false"])[0].lower() == "true"
            max_loss = float(qs.get("max_loss", ["150"])[0])
            buf = float(qs.get("buffer", ["0.10"])[0])
            latest_file = DATA_DIR / "picks_latest.json"
            today_str = now_ist().strftime("%Y-%m-%d")
            try:
                if not refresh and latest_file.exists():
                    cached = json.loads(latest_file.read_text(encoding="utf-8"))
                    if cached.get("date") == today_str:
                        self._send_json(cached)
                        return
                with SCAN_LOCK:
                    res = run_daily_mis_scan(SESSION, max_loss_inr=max_loss, cash_buffer_pct=buf)
                self._send_json(res)
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/paper/status":
            qs = parse_qs(parsed.query)
            refresh = qs.get("refresh", ["true"])[0].lower() != "false"
            try:
                with PAPER_LOCK:
                    self._send_json(get_dashboard_paper_state(SESSION, refresh_quotes=refresh))
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/options/status":
            qs = parse_qs(parsed.query)
            refresh = qs.get("refresh", ["false"])[0].lower() == "true"
            try:
                with PAPER_LOCK:
                    self._send_json(get_options_dashboard_state(refresh_scan=refresh))
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/premarket":
            qs = parse_qs(parsed.query)
            refresh = qs.get("refresh", ["false"])[0].lower() == "true"
            try:
                import premarket_engine
                brief = premarket_engine.run_premarket_brief(force_news_refresh=refresh) if refresh else premarket_engine.get_cached_brief()
                self._send_json(brief)
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/learnings":
            try:
                data_dir = Path(__file__).resolve().parent / "data"
                def _rd(name: str, default: Any) -> Any:
                    p = data_dir / name
                    if p.exists():
                        try:
                            return json.loads(p.read_text(encoding="utf-8"))
                        except Exception:
                            return default
                    return default

                eq_led = _rd("paper_ledger.json", {})
                opt_led = _rd("options_ledger.json", {})
                eq_learn = _rd("learning_state.json", {})
                opt_learn = _rd("options_learning.json", {})
                ml_state = _rd("ml_winprob_model.json", {})
                exit_pol = _rd("exit_policy.json", {})

                eq_closed = eq_led.get("closed_trades") or []
                opt_closed = opt_led.get("closed_trades") or []

                # Group combined session progression by date
                by_date: Dict[str, Dict[str, Any]] = {}
                for t in eq_closed:
                    d = t.get("date", "unknown")
                    row = by_date.setdefault(d, {"date": d, "eq_trades": 0, "eq_wins": 0, "eq_net": 0.0, "opt_trades": 0, "opt_wins": 0, "opt_net": 0.0, "charges": 0.0})
                    row["eq_trades"] += 1
                    pnl = float(t.get("net_pnl_inr") or 0.0)
                    row["eq_net"] = round(row["eq_net"] + pnl, 2)
                    if pnl > 0:
                        row["eq_wins"] += 1
                    row["charges"] = round(row["charges"] + float((t.get("charges") or {}).get("total_charges") or 0.0), 2)
                for t in opt_closed:
                    d = t.get("date", "unknown")
                    row = by_date.setdefault(d, {"date": d, "eq_trades": 0, "eq_wins": 0, "eq_net": 0.0, "opt_trades": 0, "opt_wins": 0, "opt_net": 0.0, "charges": 0.0})
                    row["opt_trades"] += 1
                    pnl = float(t.get("net_pnl_inr") or 0.0)
                    row["opt_net"] = round(row["opt_net"] + pnl, 2)
                    if pnl > 0:
                        row["opt_wins"] += 1
                    row["charges"] = round(row["charges"] + float((t.get("charges") or {}).get("total_charges") or 0.0), 2)

                sessions = []
                cum_pnl = 0.0
                for idx, d in enumerate(sorted(by_date.keys()), start=1):
                    r = by_date[d]
                    tot_net = round(r["eq_net"] + r["opt_net"], 2)
                    tot_tr = r["eq_trades"] + r["opt_trades"]
                    tot_w = r["eq_wins"] + r["opt_wins"]
                    cum_pnl = round(cum_pnl + tot_net, 2)
                    sessions.append({
                        **r,
                        "session_num": idx,
                        "total_trades": tot_tr,
                        "win_rate_pct": round((tot_w / tot_tr) * 100.0, 1) if tot_tr else 0.0,
                        "combined_net_inr": tot_net,
                        "cumulative_net_inr": cum_pnl,
                    })

                # Unified chronological lessons feed
                lessons = []
                for l in (eq_learn.get("lessons") or [])[:25]:
                    lessons.append({"category": "Equity MIS", "text": l})
                for l in (opt_learn.get("lessons") or [])[:25]:
                    lessons.append({"category": "Options", "text": l})
                for l in (exit_pol.get("audit_notes") or [])[:15]:
                    lessons.append({"category": "Post-Exit Audit", "text": l})
                opt_pol = exit_pol.get("options_policy") or {}
                for l in (opt_pol.get("audit_notes") or [])[:15]:
                    lessons.append({"category": "Options Audit", "text": l})

                # ML summary (reads both live_calibration/live_updates and legacy live_history)
                live_cal = ml_state.get("live_calibration") or {}
                live_hist = ml_state.get("live_history") or []
                live_cnt = int(ml_state.get("live_updates") or live_cal.get("count") or len(live_hist))
                avg_brier = live_cal.get("avg_brier")
                if avg_brier is None and live_hist:
                    briers = [float(x["brier"]) for x in live_hist if "brier" in x]
                    avg_brier = round(sum(briers) / len(briers), 4) if briers else None
                feat_names = ml_state.get("feature_names") or []
                feat_w = ml_state.get("weights") or []
                top_features = sorted(
                    [{"name": n, "weight": round(float(w), 3)} for n, w in zip(feat_names, feat_w)],
                    key=lambda x: abs(x["weight"]),
                    reverse=True,
                )[:8]

                ep_stats = exit_pol.get("stats") or {}
                tot_aud = int(ep_stats.get("total_audited") or exit_pol.get("audited_trades") or 0)
                tot_saved = int(ep_stats.get("good_exits_loss_avoided") or exit_pol.get("saved_downside_count") or 0)
                tot_missed = int(ep_stats.get("premature_exits") or exit_pol.get("missed_upside_count") or 0)

                self._send_json({
                    "sessions_completed": len(sessions),
                    "target_sessions": 30,
                    "total_trades": len(eq_closed) + len(opt_closed),
                    "combined_net_inr": cum_pnl,
                    "sessions": list(reversed(sessions)),
                    "ml_model": {
                        "bootstrap_samples": int(ml_state.get("bootstrap_samples") or 0),
                        "live_samples": live_cnt,
                        "avg_brier": avg_brier,
                        "avg_pred_prob": live_cal.get("avg_pred_prob"),
                        "actual_win_rate": live_cal.get("actual_win_rate"),
                        "top_features": top_features,
                    },
                    "exit_audit": {
                        "total_audited": tot_aud,
                        "total_saved": tot_saved,
                        "total_missed": tot_missed,
                        "equity": {
                            "audited": tot_aud,
                            "missed_upside": tot_missed,
                            "saved_downside": tot_saved,
                            "trail_drop_pct": exit_pol.get("trail_giveback_pct", exit_pol.get("trail_drop_from_peak_pct", 2.3)),
                            "breakeven_roi_pct": exit_pol.get("breakeven_trigger_roi_pct", 5.0),
                        },
                        "options": {
                            "audited": 0,
                            "missed_upside": 0,
                            "saved_downside": 0,
                            "trail_drop_pct": opt_pol.get("trail_giveback_pct", opt_pol.get("trail_drop_from_peak_pct", 2.2)),
                            "breakeven_roi_pct": opt_pol.get("breakeven_trigger_roi_pct", 7.0),
                        },
                    },
                    "equity_weights": eq_learn.get("weights") or {},
                    "options_weights": opt_learn.get("weights") or {},
                    "lessons": lessons[:50],
                })
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/quote":
            qs = parse_qs(parsed.query)
            sym = (qs.get("symbol", [""])[0] or "").strip().upper()
            if not sym:
                self._send_json({"error": "symbol required"}, status=400)
                return
            try:
                q = SESSION.get_quote_with_fallback(sym, "NSE", "CASH")
                ltp = float(q.get("ltp") or 0.0)
                mis = fetch_groww_mis_margin(SESSION, sym, ltp) if ltp > 0 else {}
                candles = SESSION.get_candles_with_fallback(sym, "NSE", "CASH", interval="5m", range_str="1d")
                self._send_json({"quote": q, "mis": mis, "bars": (candles.get("bars") or [])[-60:]})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        super().do_GET()

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json({"error": "Invalid JSON body"}, status=400)
            return

        if parsed.path == "/api/risk-check":
            try:
                self._send_json(evaluate_risk_and_ticket(body))
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/paper/enter":
            try:
                with PAPER_LOCK:
                    mark_and_manage_open_trades(SESSION)
                    res = enter_new_quick_trades(
                        SESSION,
                        max_new=int(body.get("max_new", 2)),
                        allow_closed=bool(body.get("allow_closed", False)),
                    )
                    st = get_dashboard_paper_state(SESSION, refresh_quotes=False)
                self._send_json({"action": res, "state": st})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/paper/close":
            try:
                tid = str(body.get("trade_id", "")).strip()
                with PAPER_LOCK:
                    closed = close_trade_by_id(SESSION, tid, reason="MANUAL_EXIT")
                    st = get_dashboard_paper_state(SESSION, refresh_quotes=False)
                self._send_json({"closed": closed, "state": st})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/paper/eod":
            try:
                with PAPER_LOCK:
                    rep = generate_daily_pnl_report(finalize_session=bool(body.get("finalize", False)), session=SESSION)
                self._send_json(rep)
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/options/enter":
            try:
                with PAPER_LOCK:
                    manage_open_option_trades()
                    res = enter_option_paper_trade(
                        allow_closed=bool(body.get("allow_closed", False)),
                        prefer_type=body.get("prefer_type"),
                    )
                    st = get_options_dashboard_state(refresh_scan=False)
                self._send_json({"action": res, "state": st})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if parsed.path == "/api/options/close":
            try:
                tid = str(body.get("trade_id", "")).strip()
                with PAPER_LOCK:
                    closed = close_opt_trade_by_id(tid, reason="MANUAL_EXIT")
                    st = get_options_dashboard_state(refresh_scan=False)
                self._send_json({"closed": closed, "state": st})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        self._send_json({"error": "Not found"}, status=404)


def _background_paper_monitor() -> None:
    """Every 15s during NSE hours: monitor equity + option trades, scan news/setups, send Telegram alerts & EOD email."""
    import time

    last_auto_entry_ts = 0.0
    last_news_ts = 0.0
    last_overnight_news_ts = 0.0
    premarket_sent_date = None
    eod_sent_date = None
    seen_news_alerts = set()

    while True:
        try:
            ms = market_status_ist()
            now = now_ist()
            today = now.strftime("%Y-%m-%d")
            hhmm = now.strftime("%H:%M")

            # Refresh Indian market + Telegram news every 2 min during market hours,
            # and every 30 min overnight so we never miss breaking catalysts!
            if ms["is_open"] and (time.time() - last_news_ts) >= 120:
                news_engine.fetch_all_news(force_refresh=True)
                last_news_ts = time.time()
            elif (not ms["is_open"]) and (time.time() - last_overnight_news_ts) >= 1800:
                news_engine.fetch_all_news(force_refresh=True)
                last_overnight_news_ts = time.time()

            # Pre-Market Intelligence Brief at 08:45 IST (Mon-Fri, 30 min before 09:15 open):
            # Scans US close, live Asia (Nikkei/HSI/KOSPI), GIFT NIFTY cues, Crude/USDINR/US10Y/VIX & overnight news!
            if now.weekday() < 5 and "08:45" <= hhmm <= "09:14" and premarket_sent_date != today:
                try:
                    import premarket_engine
                    brief = premarket_engine.run_premarket_brief(force_news_refresh=True)
                    telegram_bot.send_alert(premarket_engine.format_telegram_briefing(brief))
                    premarket_sent_date = today
                except Exception:
                    pass

            if ms["is_open"]:
                with PAPER_LOCK:
                    res = mark_and_manage_open_trades(SESSION)
                    ores = manage_open_option_trades()

                    # Instant Telegram push on every closed Equity / Option trade
                    for c in res.get("closed_now", []):
                        icon = "🟢" if c["net_pnl_inr"] > 0 else "🔴"
                        telegram_bot.send_alert(
                            f"{icon} <b>EQUITY EXIT: {c['symbol']}</b> ({c['exit_reason']})\n"
                            f"₹{c['entry_price']:.2f} → ₹{c['exit_price']:.2f} ({c['hold_minutes']}m) | "
                            f"Net <b>₹{c['net_pnl_inr']:+.2f}</b> (Chg ₹{c['charges']['total_charges']:.2f})"
                        )
                    for c in ores.get("closed_now", []):
                        icon = "🟢" if c["net_pnl_inr"] > 0 else "🔴"
                        telegram_bot.send_alert(
                            f"{icon} <b>OPTION EXIT: {c['contract']}</b> ({c['exit_reason']})\n"
                            f"₹{c['entry_price']:.2f} → ₹{c['exit_price']:.2f} ({c['hold_minutes']}m) | "
                            f"Net <b>₹{c['net_pnl_inr']:+.2f}</b> ({c['roi_pct']:+.1f}%, Chg ₹{c['charges']['total_charges']:.2f})"
                        )

                    # Alert on breaking bearish news hitting open equity positions
                    open_syms = [t["symbol"] for t in res.get("ledger", {}).get("open_trades", [])]
                    for na in news_engine.check_open_position_news_alerts(open_syms):
                        nkey = (today, na["headline"][:60])
                        if nkey not in seen_news_alerts:
                            seen_news_alerts.add(nkey)
                            telegram_bot.send_alert(
                                f"⚠️ <b>BEARISH NEWS ALERT</b> [{','.join(na['matched_symbols'])}]\n"
                                f"{na['headline']} ({na['source']})"
                            )

                    # Autonomous entries every 3 minutes (or immediately after a trade closes) unless /pause active
                    just_closed = bool(res.get("closed_now")) or bool(ores.get("closed_now"))
                    if (not telegram_bot.is_paused()) and "09:30" <= hhmm <= "14:45" and (just_closed or (time.time() - last_auto_entry_ts) >= 180):
                        try:
                            en_eq = enter_new_quick_trades(SESSION, max_new=3)
                            for t in en_eq.get("entered", []):
                                telegram_bot.send_alert(
                                    f"⚡ <b>EQUITY ENTRY: {t['symbol']}</b> ({t['mis_leverage']}x MIS)\n"
                                    f"Qty {t['quantity']} @ ₹{t['entry_price']:.2f} | SL ₹{t['stop_loss']:.2f} | ML WinP {t.get('predicted_win_prob', 50)}%"
                                )
                        except Exception as eq_err:
                            print(f"[AUTO-ENTRY EQUITY ERR] {eq_err}", file=sys.stderr, flush=True)
                        try:
                            en_opt = enter_option_paper_trade()
                            if en_opt.get("entered"):
                                ot = en_opt["entered"]
                                telegram_bot.send_alert(
                                    f"⚡ <b>OPTION ENTRY: {ot['contract']}</b>\n"
                                    f"1 lot ({ot['quantity']}) @ ₹{ot['entry_price']:.2f} (₹{ot['lot_cost_inr']:,.0f}) | SL ₹{ot['stop_loss']:.2f} | ML WinP {ot.get('predicted_win_prob', 50)}%"
                                )
                        except Exception as opt_err:
                            print(f"[AUTO-ENTRY OPTION ERR] {opt_err}", file=sys.stderr, flush=True)
                        last_auto_entry_ts = time.time()

                    # At 15:16+ IST, finalize daily session, run post-exit audits, email HTML report & push Telegram summary
                    if hhmm >= "15:16" and eod_sent_date != today:
                        manage_open_option_trades(force_close_reason="EOD_1515_CLOSE")
                        rep = generate_daily_pnl_report(finalize_session=True, session=SESSION)
                        subj = f"Groww Paper P&L Statement - {today} (Session {rep['summary']['session_number']}/30 Final)"
                        email_sender.send_html_report(rep["html_report_path"], subj)
                        telegram_bot.send_alert(
                            f"📊 <b>Session {rep['summary']['session_number']}/30 Closed Flat ({today})</b>\n"
                            f"Equity Net: ₹{rep['summary']['net_pnl_inr']:+.2f} (Charges ₹{rep['summary']['charges_breakdown']['total_charges']:.2f})\n"
                            f"Full HTML report saved &amp; emailed."
                        )
                        eod_sent_date = today
        except Exception:
            pass
        time.sleep(15)


def main() -> None:
    host = os.environ.get("GROWW_DASHBOARD_HOST", "127.0.0.1")
    port = int(os.environ.get("GROWW_DASHBOARD_PORT", "8765"))
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    threading.Thread(target=_background_paper_monitor, daemon=True).start()
    telegram_bot.start_polling_thread()
    url = f"http://{host}:{port}"
    print(f"Groww NSE/BSE Intraday MIS Dashboard running at {url}")
    print(f"Auth: {'ENABLED (DASHBOARD_PASSWORD)' if os.environ.get('DASHBOARD_PASSWORD') else 'LOCAL OPEN'} | Telegram: {'ACTIVE' if telegram_bot.is_configured() else 'NOT CONFIGURED'}")
    print("Background 15s Paper + Options + News Monitor: ACTIVE")
    if "--open" in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard server...")
        server.server_close()


if __name__ == "__main__":
    main()
