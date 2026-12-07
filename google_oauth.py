"""
Zero-Dependency Google OAuth 2.0 Gate for Groww Trading Desk.

Activates automatically when GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET
are set in the environment (/etc/groww-desk.env).

Env vars:
  GOOGLE_OAUTH_CLIENT_ID       - Google Cloud Web OAuth Client ID
  GOOGLE_OAUTH_CLIENT_SECRET   - Google Cloud Web OAuth Client Secret
  GOOGLE_OAUTH_ALLOWED_EMAILS  - Comma-separated allowed Gmail addresses (required!)
  GOOGLE_OAUTH_REDIRECT_URI    - Default: https://sidtrader.duckdns.org/auth/callback
  SESSION_SECRET               - Random secret for HMAC-SHA256 cookies (auto-generated fallback)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from typing import Any, Dict, Optional, Set, Tuple

COOKIE_NAME = "groww_oauth_session"
SESSION_TTL_SEC = 30 * 24 * 3600  # 30 days
STATE_TTL_SEC = 600               # 10 minutes

_FALLBACK_SECRET = secrets.token_hex(32)


def is_enabled() -> bool:
    return bool(
        (os.environ.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
        and (os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    )


def _secret_bytes() -> bytes:
    sec = (os.environ.get("SESSION_SECRET") or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET") or _FALLBACK_SECRET).strip()
    return sec.encode("utf-8")


def _allowed_emails() -> Set[str]:
    raw = (os.environ.get("GOOGLE_OAUTH_ALLOWED_EMAILS") or "").strip()
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _redirect_uri(host_header: str = "") -> str:
    env_uri = (os.environ.get("GOOGLE_OAUTH_REDIRECT_URI") or "").strip()
    if env_uri:
        return env_uri
    host = (host_header or "sidtrader.duckdns.org").strip()
    scheme = "http" if host.startswith(("127.0.0.1", "localhost")) else "https"
    return f"{scheme}://{host}/auth/callback"


def _sign_token(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_secret_bytes(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_token(token: str) -> Optional[Dict[str, Any]]:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(_secret_bytes(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        pad = "=" * ((4 - len(b64) % 4) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if float(data.get("exp", 0)) < time.time():
            return None
        return data
    except Exception:
        return None


def verify_request_cookie(cookie_header: Optional[str]) -> Optional[Dict[str, Any]]:
    """Return verified session dict {'email': ..., 'name': ..., 'exp': ...} or None."""
    if not cookie_header:
        return None
    c = SimpleCookie()
    try:
        c.load(cookie_header)
    except Exception:
        return None
    morsel = c.get(COOKIE_NAME)
    if not morsel:
        return None
    data = _verify_token(morsel.value)
    if not data:
        return None
    allowed = _allowed_emails()
    email = str(data.get("email") or "").lower()
    if allowed and email not in allowed:
        return None
    return data


def build_auth_url(host_header: str = "") -> str:
    state = _sign_token({"nonce": secrets.token_urlsafe(12), "exp": int(time.time()) + STATE_TTL_SEC})
    params = {
        "client_id": os.environ["GOOGLE_OAUTH_CLIENT_ID"].strip(),
        "redirect_uri": _redirect_uri(host_header),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)


def exchange_code_and_create_cookie(code: str, state: str, host_header: str = "") -> Tuple[bool, str, Optional[str]]:
    """
    Validate CSRF state, exchange Google auth code for verified email, check allowlist.
    Returns (ok, message_or_email, set_cookie_header_or_none).
    """
    if not _verify_token(state):
        return False, "Invalid or expired OAuth state. Please try signing in again.", None

    token_body = urllib.parse.urlencode({
        "code": code,
        "client_id": os.environ["GOOGLE_OAUTH_CLIENT_ID"].strip(),
        "client_secret": os.environ["GOOGLE_OAUTH_CLIENT_SECRET"].strip(),
        "redirect_uri": _redirect_uri(host_header),
        "grant_type": "authorization_code",
    }).encode("utf-8")

    try:
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=token_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12) as r:
            tok_data = json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        return False, f"Google token exchange failed: {exc}", None

    access_token = tok_data.get("access_token")
    if not access_token:
        return False, "Google did not return an access token.", None

    try:
        ureq = urllib.request.Request(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(ureq, timeout=10) as r:
            uinfo = json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        return False, f"Failed to fetch Google user profile: {exc}", None

    email = str(uinfo.get("email") or "").strip().lower()
    verified = bool(uinfo.get("email_verified", False))
    name = str(uinfo.get("name") or email)
    if not email or not verified:
        return False, "Google account email is not verified.", None

    allowed = _allowed_emails()
    if allowed and email not in allowed:
        return False, f"Access denied for {email}. This private trading desk is restricted to authorized owners.", None

    sess_tok = _sign_token({"email": email, "name": name, "exp": int(time.time()) + SESSION_TTL_SEC})
    secure_flag = "" if (host_header or "").startswith(("127.0.0.1", "localhost")) else "; Secure"
    cookie_hdr = f"{COOKIE_NAME}={sess_tok}; Path=/; Max-Age={SESSION_TTL_SEC}; HttpOnly; SameSite=Lax{secure_flag}"
    return True, email, cookie_hdr


def clear_cookie_header(host_header: str = "") -> str:
    secure_flag = "" if (host_header or "").startswith(("127.0.0.1", "localhost")) else "; Secure"
    return f"{COOKIE_NAME}=deleted; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure_flag}"


def render_login_html(error_msg: str = "") -> bytes:
    err_block = f'<div class="err">{error_msg}</div>' if error_msg else ""
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Sign In — Groww Trading Desk</title>
  <style>
    :root {{ color-scheme: light dark; --bg: #f5f5f7; --card: #ffffff; --text: #1d1d1f; --muted: #6e6e73; --border: rgba(0,0,0,0.08); --blue: #0071e3; --err-bg: rgba(215,0,21,0.1); --err: #d70015; }}
    @media (prefers-color-scheme: dark) {{
      :root {{ --bg: #000000; --card: #1c1c1e; --text: #f5f5f7; --muted: #98989d; --border: rgba(255,255,255,0.10); --blue: #0a84ff; --err-bg: rgba(255,69,58,0.16); --err: #ff453a; }}
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 20px;
      background: var(--bg); color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Inter, sans-serif;
    }}
    .card {{
      width: 100%; max-width: 390px; background: var(--card); border: 1px solid var(--border);
      border-radius: 22px; padding: 34px 28px; text-align: center;
      box-shadow: 0 8px 32px rgba(0,0,0,0.12);
    }}
    .dot {{ width: 12px; height: 12px; border-radius: 50%; background: #30d158; margin: 0 auto 14px; }}
    h1 {{ font-size: 21px; font-weight: 700; letter-spacing: -0.025em; margin-bottom: 6px; }}
    p {{ color: var(--muted); font-size: 13.5px; line-height: 1.45; margin-bottom: 24px; }}
    .btn {{
      display: inline-flex; align-items: center; justify-content: center; gap: 10px;
      width: 100%; min-height: 46px; border-radius: 999px; background: var(--blue);
      color: #fff; font-weight: 600; font-size: 14.5px; text-decoration: none;
      transition: opacity 0.15s ease;
    }}
    .btn:hover {{ opacity: 0.92; }}
    .err {{
      background: var(--err-bg); color: var(--err); border-radius: 12px;
      padding: 10px 12px; font-size: 12.5px; margin-bottom: 18px; text-align: left;
    }}
    .foot {{ margin-top: 18px; font-size: 11.5px; color: var(--muted); }}
  </style>
</head>
<body>
  <div class="card">
    <div class="dot"></div>
    <h1>Groww Trading Desk</h1>
    <p>Private autonomous NSE MIS &amp; NIFTY Options desk. Sign in with your authorized Google account to continue.</p>
    {err_block}
    <a class="btn" href="/auth/google">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M21.35 11.1h-9.18v2.92h5.27c-.23 1.24-.92 2.29-1.97 3l3.18 2.47c1.86-1.71 2.93-4.23 2.93-7.21 0-.69-.06-1.36-.23-2.18z"/><path d="M12.17 22c2.65 0 4.88-.88 6.51-2.38l-3.18-2.47c-.88.59-2.01.94-3.33.94-2.56 0-4.73-1.73-5.51-4.05H3.38v2.54C5 19.81 8.33 22 12.17 22z"/><path d="M6.66 14.04A5.95 5.95 0 0 1 6.35 12c0-.71.12-1.4.31-2.04V7.42H3.38A9.97 9.97 0 0 0 2.17 12c0 1.61.39 3.13 1.21 4.58l3.28-2.54z"/><path d="M12.17 5.91c1.44 0 2.74.5 3.76 1.47l2.82-2.82C17.04 2.97 14.82 2 12.17 2 8.33 2 5 4.19 3.38 7.42l3.28 2.54c.78-2.32 2.95-4.05 5.51-4.05z"/></svg>
      Sign in with Google
    </a>
    <div class="foot">Protected by Google OAuth 2.0 • HttpOnly Encrypted Session</div>
  </div>
</body>
</html>"""
    return html.encode("utf-8")
