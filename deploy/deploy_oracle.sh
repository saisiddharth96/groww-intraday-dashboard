#!/usr/bin/env bash
# 1-Command Setup for Oracle Cloud Always Free (Ubuntu 22.04/24.04 — Mumbai / Hyderabad)
# Usage:
#   git clone https://github.com/saisiddharth96/groww-intraday-dashboard.git
#   cd groww-intraday-dashboard
#   chmod +x deploy/deploy_oracle.sh && sudo ./deploy/deploy_oracle.sh

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="${SUDO_USER:-ubuntu}"

echo "=== 1. Installing Python 3, venv, and Caddy (auto-HTTPS reverse proxy) ==="
apt-get update -y
apt-get install -y python3 python3-venv python3-pip debian-keyring debian-archive-keyring apt-transport-https curl
if ! command -v caddy >/dev/null 2>&1; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y && apt-get install -y caddy
fi

echo "=== 2. Creating Python venv & installing dependencies ==="
sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --upgrade pip
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "=== 3. Creating /etc/groww-desk.env (chmod 600) ==="
if [ ! -f /etc/groww-desk.env ]; then
  cat > /etc/groww-desk.env <<'EOF'
# Groww TOTP Auth (recommended for 24/7 hands-free 06:00 AM IST token refresh)
GROWW_AUTH_MODE=totp
GROWW_TOTP_TOKEN=PASTE_YOUR_GROWW_TOTP_TOKEN
GROWW_TOTP_SECRET=PASTE_YOUR_GROWW_TOTP_SECRET
GROWW_ENABLE_LIVE_ORDERS=false

# Dashboard Server & Login Protection
GROWW_DASHBOARD_HOST=127.0.0.1
GROWW_DASHBOARD_PORT=8765
DASHBOARD_PASSWORD=CHANGE_THIS_STRONG_PASSWORD

# Telegram Bot Bridge (from @BotFather)
TELEGRAM_BOT_TOKEN=PASTE_YOUR_TELEGRAM_BOT_TOKEN
TELEGRAM_CHAT_ID=PASTE_YOUR_NUMERIC_CHAT_ID

# Daily 15:25 IST Gmail HTML Statement (use a 16-char Google App Password)
GMAIL_ADDRESS=your_email@gmail.com
GMAIL_APP_PASSWORD=xxxx_xxxx_xxxx_xxxx
EMAIL_TO=your_email@gmail.com
EOF
  chmod 600 /etc/groww-desk.env
  echo "Created /etc/groww-desk.env — edit it with: sudo nano /etc/groww-desk.env"
fi

echo "=== 4. Installing systemd service (groww-desk.service) ==="
cat > /etc/systemd/system/groww-desk.service <<EOF
[Unit]
Description=Groww Intraday MIS Desk (24/7 Autonomous Paper Trader & Dashboard)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=/etc/groww-desk.env
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/app.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable groww-desk.service

echo "=== 5. Opening Oracle Ubuntu firewall ports 80 & 443 ==="
iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT || true
iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT || true

echo ""
echo "=== DONE! Next 3 steps: ==="
echo "  1. Fill in your secrets:   sudo nano /etc/groww-desk.env"
echo "  2. Start the 24/7 service: sudo systemctl restart groww-desk && sudo systemctl status groww-desk"
echo "  3. Point Caddy to your domain (or IP) in /etc/caddy/Caddyfile:"
echo "       :80 { reverse_proxy 127.0.0.1:8765 }"
echo "     (Or replace ':80' with 'yourdomain.com' for automatic free Let's Encrypt HTTPS!)"
echo "     Then run: sudo systemctl reload caddy"
