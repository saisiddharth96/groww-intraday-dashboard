"""Real-Time Indian Market News & Sentiment Engine (Zero Paid APIs).

Sources (100% Free):
1. Public Telegram Channels via https://t.me/s/<channel> (default: moneypurseadv + configurable list)
2. Indian Financial Market RSS Feeds:
   - Economic Times Markets
   - Moneycontrol Latest & Market Reports
   - LiveMint Markets
   - Business Standard Markets

Capabilities:
- Maps breaking headlines to NIFTY 500 symbols and macro/index keywords (NIFTY, BANKNIFTY, RBI, SEBI, FII, Fed, Crude).
- Scores directional sentiment (-1.0 Bearish to +1.0 Bullish), severity (HIGH/MEDIUM/LOW), and catalyst tags.
- Exposes `get_symbol_sentiment()` and `get_macro_sentiment()` for paper_engine.py, options_engine.py, and ML scoring.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
NEWS_CACHE_PATH = DATA_DIR / "news_latest.json"
SOURCES_CONFIG_PATH = ROOT / "news_sources.json"

LOCAL_PLUGIN_SERVER = ROOT / "groww-trader-plugin" / "server"
PLUGIN_SERVER = Path(os.path.expanduser("~")) / ".gemini" / "config" / "plugins" / "groww-trader" / "server"
for _srv in (PLUGIN_SERVER, LOCAL_PLUGIN_SERVER):
    if _srv.exists() and str(_srv) not in sys.path:
        sys.path.insert(0, str(_srv))

from groww_client import IST, now_ist

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

DEFAULT_SOURCES = {
    "telegram_channels": [
        "moneypurseadv",
    ],
    "rss_feeds": [
        {"name": "ET Markets", "url": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"},
        {"name": "ET Stocks", "url": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"},
        {"name": "LiveMint Markets", "url": "https://www.livemint.com/rss/markets"},
        {"name": "Moneycontrol Market", "url": "https://www.moneycontrol.com/rss/marketreports.xml"},
        {"name": "Business Standard Markets", "url": "https://www.business-standard.com/rss/markets-106.rss"},
    ],
}

BULLISH_WORDS = {
    "order win": 0.7, "wins order": 0.7, "bags order": 0.7, "contract win": 0.7,
    "profit jumps": 0.8, "profit surges": 0.8, "net profit up": 0.6, "beats estimates": 0.7,
    "strong q": 0.5, "record high": 0.6, "all-time high": 0.6, "breakout": 0.5,
    "upgrade": 0.6, "buy rating": 0.6, "target raised": 0.6, "outperform": 0.5,
    "fii buying": 0.6, "rate cut": 0.7, "rbi cuts": 0.8, "dividend": 0.3,
    "bonus issue": 0.5, "buyback": 0.6, "acquisition": 0.4, "merger": 0.4,
    "rallies": 0.5, "surges": 0.5, "jumps": 0.4, "gains": 0.3, "soars": 0.6,
    "approval": 0.5, "usfda approval": 0.8, "nod": 0.4,
}

BEARISH_WORDS = {
    "penalty": -0.7, "sebi action": -0.8, "sebi ban": -0.9, "fraud": -0.9,
    "raid": -0.8, "ed probe": -0.8, "downgrade": -0.7, "sell rating": -0.6,
    "target cut": -0.6, "profit falls": -0.7, "profit drops": -0.7, "net loss": -0.8,
    "misses estimates": -0.7, "weak q": -0.5, "slumps": -0.6, "plunges": -0.7,
    "crashes": -0.8, "tumbles": -0.6, "falls": -0.3, "drops": -0.3, "declines": -0.3,
    "fii selling": -0.6, "rate hike": -0.7, "tariff": -0.5, "sanction": -0.7,
    "resigns": -0.5, "ceo exits": -0.6, "usfda warning": -0.8, "recall": -0.6,
    "block deal discount": -0.5, "offer for sale": -0.4, "ofs": -0.4, "fire": -0.5,
}

MACRO_KEYWORDS = {
    "NIFTY": ["nifty", "nifty 50", "nifty50", "dalal street", "sensex", "indian markets"],
    "BANKNIFTY": ["bank nifty", "banknifty", "rbi", "repo rate", "psu banks", "private banks"],
    "MACRO": ["rbi", "sebi", "fed", "fomc", "inflation", "cpi", "gdp", "crude oil", "fii", "dii", "rupee", "budget", "tariff"],
}


def load_sources() -> Dict[str, Any]:
    if SOURCES_CONFIG_PATH.exists():
        try:
            return json.loads(SOURCES_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    SOURCES_CONFIG_PATH.write_text(json.dumps(DEFAULT_SOURCES, indent=2), encoding="utf-8")
    return DEFAULT_SOURCES


def _load_nifty500_lookup() -> Dict[str, str]:
    """Return map of lowercase keyword -> NSE trading symbol for fast headline matching."""
    n500 = DATA_DIR / "nifty500.json"
    lookup: Dict[str, str] = {}
    if n500.exists():
        try:
            rows = json.loads(n500.read_text(encoding="utf-8"))
            for r in rows:
                sym = r["symbol"].upper()
                if len(sym) >= 3:
                    lookup[sym.lower()] = sym
                comp = (r.get("company") or "").replace("Ltd.", "").replace("Limited", "").replace("India", "").strip()
                if len(comp) >= 5:
                    lookup[comp.lower()] = sym
        except Exception:
            pass
    # Common aliases
    aliases = {
        "reliance": "RELIANCE", "ril": "RELIANCE", "tcs": "TCS", "infosys": "INFY",
        "hdfc bank": "HDFCBANK", "icici bank": "ICICIBANK", "sbi": "SBIN",
        "state bank": "SBIN", "bajaj finance": "BAJFINANCE", "tata motors": "TATAMOTORS",
        "tata steel": "TATASTEEL", "adani ports": "ADANIPORTS", "larsen": "LT",
        "hindustan aeronautics": "HAL", "bharat electronics": "BEL", "angel one": "ANGELONE",
    }
    lookup.update(aliases)
    return lookup


def _score_text(text: str, sym_lookup: Dict[str, str]) -> Dict[str, Any]:
    low = text.lower()
    score = 0.0
    catalysts: List[str] = []

    for phrase, w in BULLISH_WORDS.items():
        if phrase in low:
            score += w
            catalysts.append(phrase.upper().replace(" ", "_"))
    for phrase, w in BEARISH_WORDS.items():
        if phrase in low:
            score += w
            catalysts.append(phrase.upper().replace(" ", "_"))

    score = round(max(-1.0, min(1.0, score)), 2)
    sentiment = "BULLISH" if score >= 0.25 else ("BEARISH" if score <= -0.25 else "NEUTRAL")
    severity = "HIGH" if abs(score) >= 0.65 else ("MEDIUM" if abs(score) >= 0.30 else "LOW")

    # Match tickers (whole-word match to avoid false positives)
    matched_syms: List[str] = []
    for kw, sym in sym_lookup.items():
        if len(kw) <= 3:
            if re.search(rf"\b{re.escape(kw)}\b", low):
                if sym not in matched_syms:
                    matched_syms.append(sym)
        elif kw in low:
            if sym not in matched_syms:
                matched_syms.append(sym)
        if len(matched_syms) >= 5:
            break

    macro_tags: List[str] = []
    for tag, kws in MACRO_KEYWORDS.items():
        if any(k in low for k in kws):
            macro_tags.append(tag)

    return {
        "sentiment": sentiment,
        "sentiment_score": score,
        "severity": severity,
        "catalysts": catalysts[:4],
        "symbols": matched_syms,
        "macro_tags": macro_tags,
    }


def fetch_telegram_channel(channel: str) -> List[Dict[str, Any]]:
    ch = channel.strip().lstrip("@").replace("https://t.me/", "").replace("t.me/", "").strip("/")
    url = f"https://t.me/s/{ch}"
    items: List[Dict[str, Any]] = []
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        raw = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", errors="ignore")
        msgs = re.findall(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', raw, re.S)
        times = re.findall(r'<time[^>]*datetime="([^"]+)"', raw)
        for m, ts in list(zip(msgs, times))[-12:]:
            clean = re.sub(r"<[^>]+>", " ", m)
            clean = re.sub(r"\s+", " ", html.unescape(clean)).strip()
            if not clean:
                continue
            try:
                t_ist = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
            except Exception:
                t_ist = ts
            items.append({
                "source": f"Telegram @{ch}",
                "source_type": "telegram",
                "title": clean[:240],
                "url": f"https://t.me/{ch}",
                "published_ist": t_ist,
            })
    except Exception:
        pass
    return list(reversed(items))


def fetch_rss_feed(feed_cfg: Dict[str, str]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    try:
        req = urllib.request.Request(feed_cfg["url"], headers=HEADERS)
        raw = urllib.request.urlopen(req, timeout=10).read()
        root = ET.fromstring(raw)
        for item in root.findall(".//item")[:15]:
            title = html.unescape((item.findtext("title") or "").strip())
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            if not title:
                continue
            items.append({
                "source": feed_cfg["name"],
                "source_type": "rss",
                "title": title[:240],
                "url": link,
                "published_ist": pub[:25],
            })
    except Exception:
        pass
    return items


def fetch_all_news(force_refresh: bool = True) -> Dict[str, Any]:
    if not force_refresh and NEWS_CACHE_PATH.exists():
        age = (dt.datetime.now().timestamp() - NEWS_CACHE_PATH.stat().st_mtime)
        if age < 180:
            try:
                return json.loads(NEWS_CACHE_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass

    cfg = load_sources()
    sym_lookup = _load_nifty500_lookup()
    raw_items: List[Dict[str, Any]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(fetch_telegram_channel, ch) for ch in cfg.get("telegram_channels", [])]
        futs += [ex.submit(fetch_rss_feed, rf) for rf in cfg.get("rss_feeds", [])]
        for f in concurrent.futures.as_completed(futs):
            try:
                raw_items.extend(f.result())
            except Exception:
                pass

    # Deduplicate by normalized title prefix & enrich with sentiment/tickers
    seen = set()
    enriched: List[Dict[str, Any]] = []
    for it in raw_items:
        key = it["title"].lower()[:70]
        if key in seen:
            continue
        seen.add(key)
        meta = _score_text(it["title"], sym_lookup)
        it.update(meta)
        enriched.append(it)

    # Sort: high-severity/catalyst items first, then Telegram & RSS
    sev_rank = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
    enriched.sort(key=lambda x: (sev_rank.get(x["severity"], 0), abs(x["sentiment_score"]), 1 if x["source_type"] == "telegram" else 0), reverse=True)

    # Aggregate symbol sentiment & macro sentiment
    sym_scores: Dict[str, List[float]] = {}
    macro_scores: List[float] = []
    for it in enriched:
        if it["sentiment_score"] != 0.0:
            for s in it["symbols"]:
                sym_scores.setdefault(s, []).append(it["sentiment_score"])
            if it["macro_tags"]:
                macro_scores.append(it["sentiment_score"])

    symbol_sentiment = {s: round(sum(v) / len(v), 2) for s, v in sym_scores.items()}
    macro_sentiment = round(sum(macro_scores) / len(macro_scores), 2) if macro_scores else 0.0

    out = {
        "fetched_at_ist": now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "total_items": len(enriched),
        "telegram_channels": cfg.get("telegram_channels", []),
        "macro_sentiment_score": macro_sentiment,
        "macro_sentiment": "BULLISH" if macro_sentiment >= 0.15 else ("BEARISH" if macro_sentiment <= -0.15 else "NEUTRAL"),
        "symbol_sentiment": symbol_sentiment,
        "high_impact_alerts": [x for x in enriched if x["severity"] == "HIGH"][:10],
        "items": enriched[:40],
    }
    NEWS_CACHE_PATH.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    return out


def get_symbol_sentiment(symbol: str) -> float:
    data = fetch_all_news(force_refresh=False)
    return float(data.get("symbol_sentiment", {}).get(symbol.upper(), 0.0))


def check_open_position_news_alerts(open_symbols: List[str]) -> List[Dict[str, Any]]:
    """Return any HIGH-severity bearish headlines matching currently open equity positions."""
    if not open_symbols:
        return []
    data = fetch_all_news(force_refresh=False)
    open_set = {s.upper() for s in open_symbols}
    alerts = []
    for it in data.get("items", []):
        if it["sentiment"] == "BEARISH" and it["severity"] in ("HIGH", "MEDIUM"):
            hit = open_set.intersection(set(it.get("symbols", [])))
            if hit:
                alerts.append({"matched_symbols": sorted(hit), "headline": it["title"], "source": it["source"], "score": it["sentiment_score"]})
    return alerts


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Indian Market News & Sentiment Engine")
    p.add_argument("--refresh", action="store_true")
    args = p.parse_args()
    res = fetch_all_news(force_refresh=args.refresh or True)
    print(f"Fetched {res['total_items']} headlines @ {res['fetched_at_ist']} | Macro: {res['macro_sentiment']} ({res['macro_sentiment_score']:+.2f})")
    print(f"Matched symbols ({len(res['symbol_sentiment'])}): {list(res['symbol_sentiment'].items())[:10]}")
    print("=== TOP 8 HEADLINES ===")
    for it in res["items"][:8]:
        print(f"  [{it['severity']:6s} {it['sentiment']:7s} {it['sentiment_score']:+.2f}] ({it['source']}) {it['title'][:120]} | syms={it['symbols']}")
