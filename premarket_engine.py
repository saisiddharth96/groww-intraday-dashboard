"""
Overnight & Pre-Market Intelligence Engine (IST, NSE/BSE).

Runs automatically overnight and at 08:45 IST (30 minutes before the 09:15 IST
NSE market open) so the trading desk enters the session fully briefed on:
  1. US Overnight Close (S&P 500, Nasdaq 100, Dow Jones, CBOE VIX)
  2. Live Asian Session (Nikkei 225, Hang Seng, KOSPI) — trading live at 08:45 IST
  3. GIFT NIFTY cues extracted from Indian pre-market news & Telegram feeds
  4. Macro & Sector Drivers (Brent Crude, USD/INR, DXY, US 10Y Yield, Gold, India VIX)
  5. Overnight Stock Catalysts (NIFTY 500 earnings, orders, SEBI/FDA, upgrades/downgrades)

Produces `data/premarket_brief.json` with a composite opening bias score (-1.0 to +1.0)
that `paper_engine.py` and `options_engine.py` read before entering 09:15–09:45 IST trades,
plus a formatted Telegram Morning Briefing sent automatically at 08:45 IST.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
BRIEF_FILE = DATA_DIR / "premarket_brief.json"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

# Global & Macro symbols on free Yahoo Finance chart API
GLOBAL_TICKERS: List[Tuple[str, str, str, float]] = [
    # (key, yahoo_symbol, label, sign_for_india_bullish)
    ("sp500", "^GSPC", "S&P 500 (US)", 1.0),
    ("nasdaq", "^NDX", "Nasdaq 100 (US)", 1.0),
    ("dow", "^DJI", "Dow Jones (US)", 1.0),
    ("us_vix", "^VIX", "US VIX", -1.0),
    ("nikkei", "^N225", "Nikkei 225 (Japan)", 1.0),
    ("hangseng", "^HSI", "Hang Seng (HK)", 1.0),
    ("kospi", "^KS11", "KOSPI (Korea)", 1.0),
    ("nifty_prev", "^NSEI", "NIFTY 50 (Prev)", 0.0),
    ("india_vix", "^INDIAVIX", "India VIX", -1.0),
    ("brent", "BZ=F", "Brent Crude ($)", -1.0),
    ("usdinr", "INR=X", "USD / INR (₹)", -1.0),
    ("dxy", "DX-Y.NYB", "US Dollar Index", -1.0),
    ("us10y", "^TNX", "US 10Y Yield (%)", -1.0),
    ("gold", "GC=F", "Gold ($/oz)", -0.3),
]

GIFT_NIFTY_PAT = re.compile(
    r"(?:gift\s*nifty|sgx\s*nifty)[^.\n]{0,120}",
    re.IGNORECASE,
)
PTS_PAT = re.compile(
    r"(up|higher|gains?|rises?|jumps?|surges?|down|lower|falls?|drops?|slips?|slides?|flat)\s*(?:by\s*)?(?:nearly\s*|over\s*|around\s*)?(\d+(?:\.\d+)?)\s*(?:pts|points|%)",
    re.IGNORECASE,
)


def _now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def _fetch_yahoo_quote(yahoo_sym: str) -> Optional[Dict[str, Any]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(yahoo_sym)}?interval=1d&range=5d"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
        res = (data.get("chart") or {}).get("result") or []
        if not res:
            return None
        meta = res[0].get("meta") or {}
        closes = [
            float(c) for c in (((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
            if c is not None
        ]
        price = meta.get("regularMarketPrice")
        if price is None and closes:
            price = closes[-1]
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        if len(closes) >= 2:
            # Prefer last two valid daily closes for clean 1-session % change
            prev_c = closes[-2]
            if prev_c and prev_c > 0:
                prev = prev_c
        if price is None or not prev:
            return None
        price = float(price)
        prev = float(prev)
        chg = price - prev
        chg_pct = (chg / prev) * 100.0 if prev else 0.0
        return {
            "price": round(price, 2),
            "prev_close": round(prev, 2),
            "change": round(chg, 2),
            "change_pct": round(chg_pct, 2),
        }
    except Exception:
        return None


def _extract_gift_nifty_cue(news_items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Scan overnight Indian news & Telegram items for GIFT NIFTY opening gap cues."""
    matches = []
    score = 0.0
    for it in news_items:
        txt = f"{it.get('title', '')} {it.get('summary', '')}"
        m = GIFT_NIFTY_PAT.search(txt)
        if not m:
            continue
        snippet = m.group(0).strip()
        pm = PTS_PAT.search(snippet)
        direction = "FLAT"
        pts = 0.0
        if pm:
            word = pm.group(1).lower()
            pts = float(pm.group(2))
            if word.startswith(("up", "high", "gain", "rise", "jump", "surg")):
                direction = "UP"
                score += min(1.0, pts / 120.0) if "pt" in pm.group(0).lower() or "point" in pm.group(0).lower() else min(1.0, pts / 1.0)
            elif word.startswith(("down", "low", "fall", "drop", "slip", "slid")):
                direction = "DOWN"
                score -= min(1.0, pts / 120.0) if "pt" in pm.group(0).lower() or "point" in pm.group(0).lower() else min(1.0, pts / 1.0)
        else:
            s_val = float(it.get("sentiment_score", 0.0))
            if s_val > 0.15:
                direction = "UP"
                score += 0.35
            elif s_val < -0.15:
                direction = "DOWN"
                score -= 0.35
        matches.append({
            "source": it.get("source", ""),
            "headline": it.get("title", "")[:140],
            "direction": direction,
            "magnitude": pts,
        })
    if matches:
        avg_score = max(-1.0, min(1.0, score / len(matches)))
        return {
            "found": True,
            "score": round(avg_score, 3),
            "direction": "GAP_UP" if avg_score >= 0.2 else ("GAP_DOWN" if avg_score <= -0.2 else "FLAT"),
            "mentions": matches[:3],
        }
    return {
        "found": False,
        "score": 0.0,
        "direction": "NO_HEADLINE_YET",
        "mentions": [],
    }


def _sector_implications(quotes: Dict[str, Dict[str, Any]]) -> List[str]:
    notes: List[str] = []
    brent = quotes.get("brent", {}).get("change_pct", 0.0)
    usdinr = quotes.get("usdinr", {}).get("change_pct", 0.0)
    nasdaq = quotes.get("nasdaq", {}).get("change_pct", 0.0)
    us10y = quotes.get("us10y", {}).get("change_pct", 0.0)
    ivix = quotes.get("india_vix", {}).get("price", 0.0)

    if nasdaq >= 0.8 or usdinr >= 0.25:
        notes.append("IT & Pharma tailwind (strong Nasdaq / softer INR)")
    elif nasdaq <= -0.8:
        notes.append("IT caution (overnight Nasdaq weakness)")

    if brent >= 1.8:
        notes.append("Crude spike: watch ONGC/OIL (+), caution on Paints/Aviation/OMCs (-)")
    elif brent <= -1.8:
        notes.append("Crude drop: tailwind for Paints, Aviation, OMCs & broader India")

    if us10y >= 1.5:
        notes.append("US 10Y yield up: watch FII pressure in large-cap Banks/NBFCs")

    if ivix >= 17.0:
        notes.append(f"Elevated India VIX ({ivix:.1f}): wider swings — tighter stops, favor momentum options")
    elif 0 < ivix <= 12.5:
        notes.append(f"Low India VIX ({ivix:.1f}): compressed option premiums — avoid OTM theta traps")

    return notes[:4]


def run_premarket_brief(force_news_refresh: bool = True) -> Dict[str, Any]:
    """Fetch all global cues, macro drivers, GIFT NIFTY signals, and overnight news."""
    now = _now_ist()

    # 1. Fetch global & macro quotes in parallel
    quotes: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_fetch_yahoo_quote, sym): (key, sym, label, sign) for key, sym, label, sign in GLOBAL_TICKERS}
        for fut in as_completed(futs):
            key, sym, label, sign = futs[fut]
            q = fut.result()
            if q:
                q["symbol"] = sym
                q["label"] = label
                q["india_sign"] = sign
                quotes[key] = q

    # 2. Refresh overnight news (Telegram @moneypurseadv + 5 Indian market RSS feeds)
    news_data: Dict[str, Any] = {}
    try:
        import news_engine
        news_data = news_engine.fetch_all_news(force_refresh=force_news_refresh)
    except Exception:
        news_data = {"items": [], "macro_sentiment_score": 0.0, "macro_sentiment": "NEUTRAL", "symbol_sentiment": {}, "high_impact_alerts": []}

    items = news_data.get("items") or []
    gift_nifty = _extract_gift_nifty_cue(items)

    # 3. Compute composite Pre-Market Opening Bias (-1.0 to +1.0)
    def _norm(pct: float, scale: float = 1.5) -> float:
        return max(-1.0, min(1.0, pct / scale))

    us_vals = [quotes[k]["change_pct"] for k in ("sp500", "nasdaq", "dow") if k in quotes]
    us_score = _norm(sum(us_vals) / len(us_vals), 1.2) if us_vals else 0.0

    asia_vals = [quotes[k]["change_pct"] for k in ("nikkei", "hangseng", "kospi") if k in quotes]
    asia_score = _norm(sum(asia_vals) / len(asia_vals), 1.3) if asia_vals else 0.0

    macro_parts = []
    if "brent" in quotes:
        macro_parts.append(-_norm(quotes["brent"]["change_pct"], 2.5))
    if "usdinr" in quotes:
        macro_parts.append(-_norm(quotes["usdinr"]["change_pct"], 0.6))
    if "us10y" in quotes:
        macro_parts.append(-_norm(quotes["us10y"]["change_pct"], 2.5))
    if "us_vix" in quotes:
        macro_parts.append(-_norm(quotes["us_vix"]["change_pct"], 8.0))
    macro_score = (sum(macro_parts) / len(macro_parts)) if macro_parts else 0.0

    news_macro_score = float(news_data.get("macro_sentiment_score", 0.0))

    if gift_nifty["found"]:
        composite = (
            0.25 * us_score
            + 0.25 * asia_score
            + 0.25 * gift_nifty["score"]
            + 0.15 * macro_score
            + 0.10 * news_macro_score
        )
    else:
        composite = (
            0.35 * us_score
            + 0.30 * asia_score
            + 0.20 * macro_score
            + 0.15 * news_macro_score
        )
    composite = round(max(-1.0, min(1.0, composite)), 3)

    if composite >= 0.35:
        regime = "BULLISH_OPEN"
        options_lean = "CE"
    elif composite >= 0.12:
        regime = "CAUTIOUS_BULLISH"
        options_lean = "CE"
    elif composite <= -0.35:
        regime = "BEARISH_OPEN"
        options_lean = "PE"
    elif composite <= -0.12:
        regime = "CAUTIOUS_BEARISH"
        options_lean = "PE"
    else:
        regime = "NEUTRAL"
        options_lean = "NEUTRAL"

    # Top overnight stock catalysts (sorted by abs sentiment)
    sym_sent = news_data.get("symbol_sentiment") or {}
    catalysts = sorted(sym_sent.items(), key=lambda kv: abs(float(kv[1])), reverse=True)[:10]
    bullish_stocks = [s for s, v in catalysts if float(v) >= 0.3][:5]
    bearish_stocks = [s for s, v in catalysts if float(v) <= -0.3][:5]

    brief = {
        "date": now.strftime("%Y-%m-%d"),
        "updated_at_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "regime": regime,
        "composite_score": composite,
        "options_open_lean": options_lean,
        "components": {
            "us_close_score": round(us_score, 3),
            "asia_live_score": round(asia_score, 3),
            "gift_nifty_score": gift_nifty["score"],
            "macro_score": round(macro_score, 3),
            "overnight_news_score": round(news_macro_score, 3),
        },
        "gift_nifty": gift_nifty,
        "quotes": quotes,
        "sector_notes": _sector_implications(quotes),
        "bullish_watchlist": bullish_stocks,
        "bearish_watchlist": bearish_stocks,
        "top_overnight_alerts": (news_data.get("high_impact_alerts") or [])[:5],
        "total_overnight_headlines": int(news_data.get("total_items", len(items))),
    }

    BRIEF_FILE.write_text(json.dumps(brief, indent=2), encoding="utf-8")
    return brief


def get_cached_brief(max_age_minutes: int = 30) -> Dict[str, Any]:
    if BRIEF_FILE.exists():
        try:
            d = json.loads(BRIEF_FILE.read_text(encoding="utf-8"))
            ts = d.get("updated_at_ist", "").replace(" IST", "")
            if ts:
                dt_obj = dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
                if (_now_ist() - dt_obj).total_seconds() <= max_age_minutes * 60:
                    return d
        except Exception:
            pass
    return run_premarket_brief(force_news_refresh=False)


def format_telegram_briefing(brief: Dict[str, Any]) -> str:
    """Format a crisp 08:45 IST Pre-Market Game Plan for Telegram (HTML)."""
    q = brief.get("quotes") or {}
    def _fmt(k: str, name: str) -> str:
        if k not in q:
            return f"• {name}: N/A"
        v = q[k]
        sign = "+" if v["change_pct"] >= 0 else ""
        return f"• {name}: {v['price']:,.2f} ({sign}{v['change_pct']:.2f}%)"

    reg = brief.get("regime", "NEUTRAL")
    sc = float(brief.get("composite_score", 0.0))
    icon = "🟢" if sc >= 0.12 else ("🔴" if sc <= -0.12 else "🟡")

    lines = [
        f"{icon} <b>PRE-MARKET BRIEF ({brief.get('date')})</b>",
        f"Opening Bias: <b>{reg}</b> (<code>{sc:+.2f}</code>) | Options Lean: <b>{brief.get('options_open_lean', 'NEUTRAL')}</b>",
        "",
        "<b>US Overnight &amp; Live Asia:</b>",
        _fmt("sp500", "S&amp;P 500"),
        _fmt("nasdaq", "Nasdaq 100"),
        _fmt("nikkei", "Nikkei 225"),
        _fmt("hangseng", "Hang Seng"),
        "",
        "<b>Macro &amp; Volatility:</b>",
        _fmt("brent", "Brent Crude"),
        _fmt("usdinr", "USD/INR"),
        _fmt("us10y", "US 10Y Yield"),
        _fmt("india_vix", "India VIX"),
    ]

    gn = brief.get("gift_nifty") or {}
    if gn.get("found") and gn.get("mentions"):
        lines.append("")
        lines.append(f"<b>GIFT NIFTY Cue ({gn.get('direction')}):</b>")
        lines.append(f"• {gn['mentions'][0]['headline']}")

    notes = brief.get("sector_notes") or []
    if notes:
        lines.append("")
        lines.append("<b>Sector / Risk Notes:</b>")
        for n in notes[:3]:
            lines.append(f"• {n}")

    bull = brief.get("bullish_watchlist") or []
    bear = brief.get("bearish_watchlist") or []
    if bull or bear:
        lines.append("")
        lines.append("<b>Overnight Stock Catalysts:</b>")
        if bull:
            lines.append(f"🟢 Bullish: {', '.join(bull)}")
        if bear:
            lines.append(f"🔴 Caution: {', '.join(bear)}")

    lines.append("")
    lines.append("<i>Bot ready for 09:15 IST open (₹20k Equity + ₹20k Options).</i>")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    b = run_premarket_brief(force_news_refresh="--refresh" in sys.argv)
    print(f"Pre-Market Brief @ {b['updated_at_ist']} | Regime: {b['regime']} ({b['composite_score']:+.3f}) | Lean: {b['options_open_lean']}")
    print("Quotes loaded:", len(b["quotes"]), "| GIFT NIFTY found:", b["gift_nifty"]["found"])
    print("Bullish stocks:", b["bullish_watchlist"], "| Bearish:", b["bearish_watchlist"])
    print("Sector notes:", b["sector_notes"])
