# Deploying on Oracle Cloud Always Free (Mumbai / Hyderabad — ₹0 Forever)

## Step 1: Create Your Free-Forever Oracle Cloud VM (~5 mins)
1. Sign up at [cloud.oracle.com](https://cloud.oracle.com) and choose **Home Region: India West (Mumbai)** or **India South (Hyderabad)**.
2. Go to **Compute → Instances → Create Instance**:
   - **Image:** Ubuntu 22.04 or 24.04
   - **Shape:** `VM.Standard.A1.Flex` (Always Free ARM: 1–4 OCPUs, 6–24 GB RAM) — or if Mumbai ARM is temporarily out of capacity, pick **`VM.Standard.E2.1.Micro`** (Always Free AMD, 1 GB RAM — immediately available and plenty for this app).
   - **Boot Volume:** 50–200 GB (Always Free includes 200 GB total).
   - **Networking:** Assign a **Public IPv4 Address** (free static IP!).
   - Download the SSH private key (`ssh-key-*.key`).
3. In **Networking → Virtual Cloud Networks → Default Security List → Ingress Rules**, add:
   - Source `0.0.0.0/0`, TCP Destination Port `80` (and `443` if using a domain with HTTPS).

## Step 2: Run the 1-Command Installer on Your VM
```bash
ssh -i ssh-key-*.key ubuntu@<YOUR_ORACLE_PUBLIC_IP>
git clone https://github.com/saisiddharth96/groww-intraday-dashboard.git
cd groww-intraday-dashboard
chmod +x deploy/deploy_oracle.sh
sudo ./deploy/deploy_oracle.sh
```

## Step 3: Add Your Secrets & Start 24/7
```bash
sudo nano /etc/groww-desk.env
sudo systemctl restart groww-desk
sudo journalctl -u groww-desk -f
```
- **Telegram Bot:** Open Telegram → message `@BotFather` → `/newbot` → copy token into `TELEGRAM_BOT_TOKEN`, message your new bot `"hi"`, run `.venv/bin/python telegram_bot.py --discover-chat-id`, copy your numeric `chat_id` into `TELEGRAM_CHAT_ID`, then test with `.venv/bin/python telegram_bot.py --test`.
- **Daily 3:25 PM IST Email:** Create a 16-char Google App Password at [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) and put it in `GMAIL_APP_PASSWORD`.
