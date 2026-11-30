"""Standalone Daily HTML P&L Emailer via Gmail SMTP (for 24/7 Cloud / Oracle VM).

Reads credentials strictly from environment variables:
  GMAIL_ADDRESS       — sender & default recipient Gmail address
  GMAIL_APP_PASSWORD  — 16-char Google App Password (never your main Gmail password)
  EMAIL_TO            — optional override recipient (defaults to GMAIL_ADDRESS)
"""

from __future__ import annotations

import argparse
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional


def send_html_report(html_path: str, subject: str, to_addr: Optional[str] = None) -> bool:
    sender = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    app_pw = (os.environ.get("GMAIL_APP_PASSWORD") or "").strip()
    recipient = (to_addr or os.environ.get("EMAIL_TO") or sender).strip()
    if not sender or not app_pw or not recipient:
        return False

    body_html = Path(html_path).read_text(encoding="utf-8")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(sender, app_pw)
        smtp.sendmail(sender, [recipient], msg.as_string())
    return True


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--html", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--to")
    args = p.parse_args()
    ok = send_html_report(args.html, args.subject, args.to)
    print("Email sent:" if ok else "Skipped (set GMAIL_ADDRESS and GMAIL_APP_PASSWORD env vars).", ok)
