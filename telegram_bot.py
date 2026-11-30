"""Non-Blocking Telegram Bot Bridge for Groww Intraday MIS Desk (Zero Extra Dependencies).

Reads credentials strictly from environment variables (never hardcoded):
  TELEGRAM_BOT_TOKEN  — from @BotFather
  TELEGRAM_CHAT_ID    — your personal Telegram numeric chat ID (locks commands exclusively to you)

Capabilities:
- Push notifications (`send_alert`) on trade entries, exits (Net P&L + Groww charges),
  breaking negative news on open positions, and daily 15:25 IST wrap-up.
- Two-way commands via background long-polling thread:
    /status   — Live Equity MIS + Options Lab P&L, open trades & ML Brier calibration
    /picks    — Top live NIFTY 500 MIS & NIFTY CE/PE setups
    /news     — Latest Indian market & Telegram channel headlines + sentiment
    /pause    — Emergency pause for autonomous paper entries
    /resume   — Resume autonomous paper entries
    /flatten  — Emergency close all open Equity & Option paper trades
    /pnl      — Today's itemized P&L + Groww statutory charges summary
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
PAUSE_FLAG_PATH = DATA_DIR / "bot_paused.flag"


def _get_env(name: str) -> Optional[str]:
    v = os.environ.get(name)
    if v:
        return v.strip()
    if os.name == "nt":
        try:
            import winreg  # type: ignore
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                val, _ = winreg.QueryValueEx(k, name)
                if val:
                    return str(val).strip()
        except Exception:
            pass
    return None


def is_configured() -> bool:
    return bool(_get_env("TELEGRAM_BOT_TOKEN") and _get_env("TELEGRAM_CHAT_ID"))


def is_paused() -> bool:
    return PAUSE_FLAG_PATH.exists()


def _tg_api(method: str, payload: Optional[Dict[str, Any]] = None, timeout: int = 15) -> Dict[str, Any]:
    token = _get_env("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set in environment.")
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_alert(text: str, parse_mode: str = "HTML", chat_id: Optional[str] = None) -> bool:
    cid = chat_id or _get_env("TELEGRAM_CHAT_ID")
    if not cid or not _get_env("TELEGRAM_BOT_TOKEN"):
        return False
    try:
        _tg_api("sendMessage", {
            "chat_id": cid,
            "text": text[:4000],
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }, timeout=10)
        return True
    except Exception:
        return False


def _format_status() -> str:
    pl = json.loads((DATA_DIR / "paper_ledger.json").read_text(encoding="utf-8")) if (DATA_DIR / "paper_ledger.json").exists() else {}
    ol = json.loads((DATA_DIR / "options_ledger.json").read_text(encoding="utf-8")) if (DATA_DIR / "options_ledger.json").exists() else {}
    ml = json.loads((DATA_DIR / "ml_winprob_model.json").read_text(encoding="utf-8")) if (DATA_DIR / "ml_winprob_model.json").exists() else {}

    eq_open = pl.get("open_trades", [])
    opt_open = ol.get("open_trades", [])
    eq_cash = float(pl.get("current_cash_inr", 20000))
    opt_cash = float(ol.get("current_cash_inr", 20000))
    lc = ml.get("live_calibration") or {}

    lines = [
        f"<b>Groww Intraday MIS Desk</b> {'⏸ PAUSED' if is_paused() else '🟢 AUTONOMOUS'}",
        f"<b>Equity MIS:</b> Cash ₹{eq_cash:,.2f} | Open: {len(eq_open)} | Closed: {len(pl.get('closed_trades', []))}",
    ]
    for t in eq_open:
        lines.append(f"  • {t['symbol']} ({t['quantity']} sh) @ ₹{t['entry_price']} → ₹{t.get('last_price', t['entry_price'])} | Net ₹{t.get('unrealized_net_inr', 0):+.2f} ({t.get('margin_roi_pct', 0):+.1f}%)")
    lines.append(f"<b>Options (CE/PE):</b> Cash ₹{opt_cash:,.2f} | Open: {len(opt_open)} | Closed: {len(ol.get('closed_trades', []))}")
    for t in opt_open:
        lines.append(f"  • {t['contract']} @ ₹{t['entry_price']} → ₹{t.get('last_price', t['entry_price'])} | Net ₹{t.get('unrealized_net_inr', 0):+.2f} ({t.get('roi_pct', 0):+.1f}%)")
    lines.append(f"<b>ML Calibration:</b> Live {lc.get('count', 0)} trades | Brier {lc.get('avg_brier', '—')}")
    return "\n".join(lines)


def _format_news() -> str:
    import news_engine
    res = news_engine.fetch_all_news(force_refresh=False)
    lines = [f"<b>Live Indian Market News</b> (Macro: {res['macro_sentiment']} {res['macro_sentiment_score']:+.2f})"]
    for it in res.get("items", [])[:6]:
        syms = f" [{','.join(it['symbols'])}]" if it.get("symbols") else ""
        lines.append(f"• <b>{it['sentiment']}</b> ({it['source']}){syms}: {it['title'][:130]}")
    return "\n".join(lines)


def _format_picks() -> str:
    lines = ["<b>Top Live Setups</b>"]
    pfile = DATA_DIR / "picks_latest.json"
    if pfile.exists():
        d = json.loads(pfile.read_text(encoding="utf-8"))
        lines.append("<b>Equity MIS (5x):</b>")
        for p in d.get("picks", [])[:4]:
            lines.append(f"  • {p['symbol']} ({p['mis_leverage']}x) ₹{p['entry']} | SL ₹{p['stop']} | 2R ₹{p['target_2r']} | RVOL {p['rel_vol']}x")
    ofile = DATA_DIR / "options_scan_latest.json"
    if ofile.exists():
        od = json.loads(ofile.read_text(encoding="utf-8"))
        lines.append(f"<b>NIFTY Options (Bias {od.get('bias')}, Spot {od.get('spot')}):</b>")
        for c in od.get("top_picks", [])[:3]:
            lines.append(f"  • {c['contract']} @ ₹{c['ltp']} (Lot ₹{c['lot_cost_inr']:,.0f}) | SL ₹{c['stop_loss']}")
    return "\n".join(lines)


def _handle_command(cmd_text: str, chat_id: str) -> None:
    cmd = cmd_text.strip().split()[0].lower()
    if cmd in ("/start", "/help"):
        send_alert(
            "<b>Groww Intraday MIS Bot Commands</b>\n"
            "/status — Live Equity + Options P&amp;L &amp; open trades\n"
            "/picks — Top live NIFTY 500 MIS &amp; NIFTY CE/PE setups\n"
            "/news — Latest breaking Indian market &amp; Telegram news\n"
            "/premarket — Global cues, GIFT NIFTY, Crude/USDINR &amp; opening bias\n"
            "/pause — Emergency pause autonomous entries\n"
            "/resume — Resume autonomous entries\n"
            "/flatten — Close all open paper equity &amp; option positions",
            chat_id=chat_id,
        )
    elif cmd == "/status":
        send_alert(_format_status(), chat_id=chat_id)
    elif cmd == "/news":
        send_alert(_format_news(), chat_id=chat_id)
    elif cmd == "/premarket":
        import premarket_engine
        brief = premarket_engine.run_premarket_brief(force_news_refresh=True)
        send_alert(premarket_engine.format_telegram_briefing(brief), chat_id=chat_id)
    elif cmd == "/picks":
        send_alert(_format_picks(), chat_id=chat_id)
    elif cmd == "/pause":
        PAUSE_FLAG_PATH.write_text("paused", encoding="utf-8")
        send_alert("⏸ <b>Autonomous entries PAUSED.</b> Existing open positions will still be monitored for stops &amp; 15:15 IST flat-by.", chat_id=chat_id)
    elif cmd == "/resume":
        PAUSE_FLAG_PATH.unlink(missing_ok=True)
        send_alert("🟢 <b>Autonomous entries RESUMED.</b>", chat_id=chat_id)
    elif cmd == "/flatten":
        import options_engine
        import paper_engine
        from groww_client import GrowwSession
        sess = GrowwSession()
        em = paper_engine.mark_and_manage_open_trades(sess, force_close_reason="TELEGRAM_FLATTEN")
        om = options_engine.manage_open_option_trades(force_close_reason="TELEGRAM_FLATTEN")
        send_alert(
            f"🛑 <b>Flattened all paper positions:</b> Closed {len(em['closed_now'])} equity + {len(om['closed_now'])} option trade(s).",
            chat_id=chat_id,
        )


def start_polling_thread() -> Optional[threading.Thread]:
    """Start non-blocking background Telegram command listener if configured."""
    if not is_configured():
        return None
    allowed_chat = str(_get_env("TELEGRAM_CHAT_ID"))

    def _loop() -> None:
        offset = 0
        while True:
            try:
                res = _tg_api("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
                for upd in res.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message") or {}
                    cid = str((msg.get("chat") or {}).get("id") or "")
                    txt = (msg.get("text") or "").strip()
                    if cid == allowed_chat and txt.startswith("/"):
                        _handle_command(txt, cid)
            except Exception:
                time.sleep(5)

    t = threading.Thread(target=_loop, daemon=True, name="telegram-bot-poller")
    t.start()
    return t


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Groww Desk Telegram Bot Bridge")
    p.add_argument("--test", action="store_true", help="Send a test status + news message to Telegram")
    p.add_argument("--discover-chat-id", action="store_true", help="Print recent chat IDs that messaged your bot")
    args = p.parse_args()

    if args.discover_chat_id:
        res = _tg_api("getUpdates", {"timeout": 5})
        for u in res.get("result", []):
            ch = (u.get("message") or {}).get("chat") or {}
            print(f"chat_id={ch.get('id')} user={ch.get('username')} name={ch.get('first_name')}")
    elif args.test:
        ok1 = send_alert("🚀 <b>Groww Intraday MIS Desk Connected!</b>\nAutonomous paper trading, ML win-prob calibration, and live news alerts are online.")
        ok2 = send_alert(_format_status())
        ok3 = send_alert(_format_news())
        print(f"Test messages sent: welcome={ok1}, status={ok2}, news={ok3}")
