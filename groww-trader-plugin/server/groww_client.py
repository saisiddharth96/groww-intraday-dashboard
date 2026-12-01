"""Shared Groww API client + NSE/BSE market data (with Yahoo fallback) & IST utilities."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

IST = dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")

# Major NSE trading holidays (2026) — weekend check is also enforced.
NSE_HOLIDAYS_2026 = {
    "2026-01-26",  # Republic Day
    "2026-03-03",  # Holi
    "2026-03-26",  # Shri Ram Navami
    "2026-03-31",  # Shri Mahavir Jayanti
    "2026-04-03",  # Good Friday
    "2026-04-14",  # Dr. Baba Saheb Ambedkar Jayanti
    "2026-05-01",  # Maharashtra Day
    "2026-05-28",  # Bakri Id
    "2026-06-26",  # Muharram
    "2026-09-14",  # Ganesh Chaturthi
    "2026-10-02",  # Mahatma Gandhi Jayanti
    "2026-10-20",  # Dussehra
    "2026-11-10",  # Diwali Balipratipada
    "2026-11-24",  # Prakash Gurpurb Sri Guru Nanak Dev
    "2026-12-25",  # Christmas
}

# Liquid NIFTY 50 symbols for quick intraday/daily scans without external symbol scraping
NIFTY50_SYMBOLS = [
    "RELIANCE", "TCS", "HDFCBANK", "BHARTIARTL", "ICICIBANK",
    "INFOSYS", "SBIN", "HINDUNILVR", "ITC", "LT",
    "BAJFINANCE", "HCLTECH", "MARUTI", "SUNPHARMA", "ADANIENT",
    "KOTAKBANK", "TITAN", "ONGC", "TATAMOTORS", "NTPC",
    "AXISBANK", "ADANIPORTS", "ULTRACEMCO", "WIPRO", "COALINDIA",
    "POWERGRID", "M&M", "BAJAJFINSV", "JSWSTEEL", "TATASTEEL",
    "ASIANPAINT", "NESTLEIND", "TRENT", "BEL", "HAL",
    "TECHM", "HINDALCO", "GRASIM", "INDUSINDBK", "CIPLA",
    "DRREDDY", "EICHERMOT", "APOLLOHOSP", "BPCL", "HEROMOTOCO",
    "BRITANNIA", "SHRIRAMFIN", "SBILIFE", "HDFCLIFE", "TATACONSUM",
]
# Fix NSE ticker symbol for Infosys ("INFY")
NIFTY50_SYMBOLS = ["INFY" if s == "INFOSYS" else s for s in NIFTY50_SYMBOLS]


def now_ist(now_override: Optional[str] = None) -> dt.datetime:
    if now_override:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
            try:
                return dt.datetime.strptime(now_override.strip(), fmt).replace(tzinfo=IST)
            except ValueError:
                continue
        raise ValueError(f"Unrecognized IST timestamp: {now_override}")
    return dt.datetime.now(IST)


def market_status_ist(when: Optional[dt.datetime] = None) -> Dict[str, Any]:
    now = when or now_ist()
    dstr = now.strftime("%Y-%m-%d")
    wd = now.weekday()  # 0=Mon .. 6=Sun
    is_weekend = wd >= 5
    is_holiday = dstr in NSE_HOLIDAYS_2026
    t = now.time()
    open_t = dt.time(9, 15)
    close_t = dt.time(15, 30)
    preopen_t = dt.time(9, 0)
    if is_weekend:
        state = "CLOSED_WEEKEND"
    elif is_holiday:
        state = "CLOSED_HOLIDAY"
    elif preopen_t <= t < open_t:
        state = "PRE_OPEN"
    elif open_t <= t < close_t:
        state = "OPEN"
    else:
        state = "CLOSED"
    return {
        "now_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "date": dstr,
        "state": state,
        "is_open": state == "OPEN",
        "market_open": "09:15 IST",
        "market_close": "15:30 IST",
        "recommended_flat_by": "15:15 IST",
        "mis_auto_squareoff_note": "Groww MIS intraday positions auto-square-off around 15:15-15:20 IST.",
    }


def _get_win_user_env(name: str) -> Optional[str]:
    val = os.environ.get(name)
    if val:
        return val
    if os.name == "nt":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                v, _ = winreg.QueryValueEx(key, name)
                if v:
                    return str(v)
        except Exception:
            pass
    return None


def live_orders_enabled() -> bool:
    val = (_get_win_user_env("GROWW_ENABLE_LIVE_ORDERS") or "false").strip().lower()
    return val in ("1", "true", "yes")


class GrowwSession:
    """Lazy-authenticated GrowwAPI wrapper with stdout isolation and Yahoo NSE/BSE fallback."""

    def __init__(self) -> None:
        self._client = None
        self._auth_mode: Optional[str] = None
        self._authed_at: float = 0.0
        self._authed_day_key: Optional[str] = None
        self._token_ttl_sec: float = 3600.0  # refresh hourly

    @staticmethod
    def _groww_session_day_key() -> str:
        """Groww tokens reset daily at 06:00 AM IST; key changes at 06:00 IST each day."""
        shifted = now_ist() - dt.timedelta(hours=6)
        return shifted.strftime("%Y-%m-%d")

    def _authenticate(self):
        from growwapi import GrowwAPI

        mode = (_get_win_user_env("GROWW_AUTH_MODE") or "").strip().lower()
        totp_token = _get_win_user_env("GROWW_TOTP_TOKEN")
        totp_secret = _get_win_user_env("GROWW_TOTP_SECRET")
        api_key = _get_win_user_env("GROWW_API_KEY")
        api_secret = _get_win_user_env("GROWW_API_SECRET")

        use_totp = (mode != "secret") and bool(totp_token and totp_secret)

        # Backoff after rate-limit / auth error so we never hammer Groww's token endpoint
        retry_after = getattr(self, "_auth_retry_after", 0.0)
        if time.time() < retry_after:
            raise RuntimeError(f"Groww auth cooling down for {int(retry_after - time.time())}s")

        with contextlib.redirect_stdout(sys.stderr):
            try:
                if use_totp:
                    import pyotp

                    clean_secret = "".join(ch for ch in totp_secret if ch.isalnum()).upper()
                    otp = pyotp.TOTP(clean_secret).now()
                    token = GrowwAPI.get_access_token(api_key=totp_token.strip(), totp=otp)
                    self._auth_mode = "totp"
                elif api_key and api_secret:
                    token = GrowwAPI.get_access_token(api_key=api_key.strip(), secret=api_secret.strip())
                    self._auth_mode = "secret"
                else:
                    raise RuntimeError(
                        "Groww credentials not found. Set GROWW_API_KEY + GROWW_API_SECRET "
                        "(or GROWW_TOTP_TOKEN + GROWW_TOTP_SECRET) using scripts/rotate_keys.ps1."
                    )
            except Exception:
                self._auth_retry_after = time.time() + 60.0
                raise
            self._auth_retry_after = 0.0
            self._client = GrowwAPI(token)
            self._authed_at = time.time()
            self._authed_day_key = self._groww_session_day_key()
        return self._client

    @property
    def client(self):
        day_changed = self._authed_day_key != self._groww_session_day_key()
        if self._client is None or day_changed or (time.time() - self._authed_at) > self._token_ttl_sec:
            return self._authenticate()
        return self._client

    def call(self, fn_name: str, *args, **kwargs):
        with contextlib.redirect_stdout(sys.stderr):
            fn = getattr(self.client, fn_name)
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                msg = str(exc).lower()
                if "unauthori" in msg or "401" in msg or "token" in msg and "expired" in msg:
                    self._authenticate()
                    fn = getattr(self.client, fn_name)
                    return fn(*args, **kwargs)
                raise

    # --- Market data with automatic Yahoo Finance (.NS / .BO) fallback ---

    @staticmethod
    def yahoo_symbol(trading_symbol: str, exchange: str = "NSE") -> str:
        sym = trading_symbol.strip().upper()
        if sym.endswith(".NS") or sym.endswith(".BO"):
            return sym
        suffix = ".BO" if exchange.strip().upper() == "BSE" else ".NS"
        return f"{sym}{suffix}"

    @staticmethod
    def fetch_yahoo_chart(symbol: str, interval: str = "5m", range_str: str = "5d") -> Dict[str, Any]:
        qs = urllib.parse.urlencode({"interval": interval, "range": range_str, "includePrePost": "false"})
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?{qs}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        chart = raw.get("chart", {})
        if chart.get("error"):
            raise RuntimeError(f"Yahoo chart error for {symbol}: {chart['error']}")
        results = chart.get("result") or []
        if not results:
            raise RuntimeError(f"No Yahoo chart data for {symbol}")
        return results[0]

    def get_quote_with_fallback(self, trading_symbol: str, exchange: str = "NSE", segment: str = "CASH") -> Dict[str, Any]:
        sym = trading_symbol.strip().upper()
        exch = exchange.strip().upper()
        seg = segment.strip().upper()
        # 1. Try Groww live quote first
        try:
            q = self.call("get_quote", sym, exch, seg, timeout=8)
            return {"source": "groww_live", "exchange": exch, "trading_symbol": sym, "quote": q}
        except Exception as groww_err:
            # 2. Fallback to Yahoo Finance for NSE/BSE cash equities
            if seg == "CASH" and exch in ("NSE", "BSE"):
                ysym = self.yahoo_symbol(sym, exch)
                res = self.fetch_yahoo_chart(ysym, interval="1m", range_str="1d")
                meta = res.get("meta", {})
                price = meta.get("regularMarketPrice")
                prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
                change = round(price - prev_close, 2) if (price is not None and prev_close) else None
                change_pct = round((change / prev_close) * 100.0, 2) if (change is not None and prev_close) else None
                return {
                    "source": "yahoo_fallback",
                    "groww_note": f"Groww market data unavailable ({groww_err}); used Yahoo Finance {ysym}.",
                    "exchange": exch,
                    "trading_symbol": sym,
                    "yahoo_symbol": ysym,
                    "currency": meta.get("currency", "INR"),
                    "ltp": price,
                    "previous_close": prev_close,
                    "change": change,
                    "change_pct": change_pct,
                    "day_high": meta.get("regularMarketDayHigh"),
                    "day_low": meta.get("regularMarketDayLow"),
                    "volume": meta.get("regularMarketVolume"),
                    "market_time_ist": (
                        dt.datetime.fromtimestamp(meta["regularMarketTime"], tz=IST).strftime("%Y-%m-%d %H:%M:%S IST")
                        if meta.get("regularMarketTime")
                        else None
                    ),
                }
            raise

    def get_candles_with_fallback(
        self,
        trading_symbol: str,
        exchange: str = "NSE",
        segment: str = "CASH",
        interval: str = "5m",
        range_str: str = "5d",
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
    ) -> Dict[str, Any]:
        sym = trading_symbol.strip().upper()
        exch = exchange.strip().upper()
        seg = segment.strip().upper()

        groww_interval_map = {
            "1m": "1minute",
            "2m": "2minute",
            "3m": "3minute",
            "5m": "5minute",
            "10m": "10minute",
            "15m": "15minute",
            "30m": "30minute",
            "1h": "1hour",
            "1d": "1day",
        }
        groww_err_msg = None
        if start_time and end_time and interval in groww_interval_map:
            try:
                inst = self.call("get_instrument_by_exchange_and_trading_symbol", exch, sym)
                gsym = inst.get("groww_symbol") or f"{exch}-{sym}"
                raw = self.call(
                    "get_historical_candles",
                    exch,
                    seg,
                    gsym,
                    start_time,
                    end_time,
                    groww_interval_map[interval],
                    timeout=10,
                )
                return {
                    "source": "groww_live",
                    "exchange": exch,
                    "trading_symbol": sym,
                    "interval": interval,
                    "candles": raw.get("candles", raw),
                }
            except Exception as e:
                groww_err_msg = str(e)

        # Yahoo fallback
        ysym = self.yahoo_symbol(sym, exch)
        y_interval = interval if interval in ("1m", "2m", "5m", "15m", "30m", "60m", "1h", "1d", "1wk") else "5m"
        res = self.fetch_yahoo_chart(ysym, interval=y_interval, range_str=range_str)
        ts_list = res.get("timestamp") or []
        q = (res.get("indicators", {}).get("quote") or [{}])[0]
        opens = q.get("open") or []
        highs = q.get("high") or []
        lows = q.get("low") or []
        closes = q.get("close") or []
        vols = q.get("volume") or []

        bars: List[Dict[str, Any]] = []
        for i, ts in enumerate(ts_list):
            if i >= len(closes) or closes[i] is None or opens[i] is None:
                continue
            t_ist = dt.datetime.fromtimestamp(ts, tz=IST)
            bars.append({
                "timestamp": ts,
                "time_ist": t_ist.strftime("%Y-%m-%d %H:%M:%S"),
                "date": t_ist.strftime("%Y-%m-%d"),
                "hhmm": t_ist.strftime("%H:%M"),
                "open": round(float(opens[i]), 2),
                "high": round(float(highs[i]), 2),
                "low": round(float(lows[i]), 2),
                "close": round(float(closes[i]), 2),
                "volume": int(vols[i] or 0) if i < len(vols) else 0,
            })

        return {
            "source": "yahoo_fallback",
            "groww_note": (
                f"Groww historical candles unavailable ({groww_err_msg}); used Yahoo Finance {ysym}."
                if groww_err_msg
                else f"Used Yahoo Finance {ysym} ({y_interval}, {range_str})."
            ),
            "exchange": exch,
            "trading_symbol": sym,
            "yahoo_symbol": ysym,
            "interval": y_interval,
            "range": range_str,
            "bar_count": len(bars),
            "bars": bars,
        }


def sanitize_json(obj: Any) -> Any:
    """Replace NaN / non-JSON values from pandas/Groww dicts cleanly."""
    import math

    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {str(k): sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_json(v) for v in obj]
    return obj
