# Oracle Cloud for algotrade

A focused guide to running this project on Oracle Cloud's Always Free tier: one small Linux server in India with a fixed (reserved) public IP, running your scripts automatically on market days.

Oracle's console layout and free-tier terms change. If a screen looks different, the names below are still the right things to look for. Check the official **Always Free Resources** page before you start.

## What you're building

```
Oracle Cloud (Mumbai or Hyderabad)
└── Ubuntu server (Always Free) with a reserved public IP
    └── ~/algotrade  (this project, its .venv and .env)
        └── price alerts script, started 09:10 and stopped 15:35 IST, Monday to Friday
              ├── outbound → Yahoo Finance (prices)
              ├── outbound → Telegram (alerts)
              └── outbound → Zerodha / Dhan APIs (portfolio, later orders from the whitelisted IP)
```

Everything the server does is **outbound**. Nothing needs to connect *in* to it except you over SSH, which keeps the security setup simple.

## 1. Account

1. Sign up at oracle.com/cloud/free. A card is needed for verification.
2. **Home region: choose India West (Mumbai) or India South (Hyderabad).** It can't be changed later, and Always Free servers only run in the home region.
3. After sign-up, **upgrade to Pay As You Go** (Billing → Upgrade). Always Free resources stay free, but they are no longer reclaimed when idle. A price-alert script uses so little CPU that a free-only account could lose its server.
4. **Create a budget alert** (Billing & Cost Management → Budgets): a tiny amount, emailed at 1% usage. Any accidental paid resource is then caught on the first day.
5. When creating anything, look for the **"Always Free-eligible"** label.

## 2. Network

Use **Networking → Virtual Cloud Networks → Start VCN Wizard → "Create VCN with Internet Connectivity"**. The defaults are fine.

- The default security list allows inbound SSH (port 22) from anywhere. Tighten it to **your home IP only** if your home IP is stable.
- Don't open any other inbound ports. Trading needs none.
- Oracle's Ubuntu images also have their own firewall (iptables) that allows only SSH. Leave it as is.

## 3. Server

**Compute → Instances → Create instance**:

| Setting | Choose |
|---|---|
| Image | Canonical Ubuntu 24.04 |
| Shape | `VM.Standard.A1.Flex` (ARM), 1 OCPU, 6 GB memory |
| If "Out of capacity" | Retry later, or use `VM.Standard.E2.1.Micro` (1 GB memory, also free) |
| Network | The VCN from step 2, public subnet, assign a public IPv4 address |
| SSH keys | Upload your Mac's public key (`~/.ssh/id_ed25519.pub`; create one with `ssh-keygen -t ed25519` if missing) |
| Boot volume | Default (about 50 GB) |

Connect from your Mac:

```sh
ssh ubuntu@<server-ip>
```

## 4. Reserved (static) public IP

The IP assigned at creation is temporary and changes if the server is recreated. Brokers whitelist one fixed IP for API orders, so swap it for a reserved one:

1. Instance → **Attached VNICs** → the VNIC → **IPv4 Addresses**.
2. Edit the primary private IP: set public IP to **No public IP**, then save.
3. Edit again: choose **Reserved public IP** → create a new one, and save.
4. Reconnect using the new IP.

Then whitelist that IP with your brokers, which is needed only before placing orders through the API:
- **Dhan:** web.dhan.co → My Profile → Access DhanHQ APIs → static IP.
- **Zerodha:** Kite developer console → your app's IP whitelist settings, if your app shows them.

## 5. Server setup

```sh
# Indian time, so market-hours schedules are correct
sudo timedatectl set-timezone Asia/Kolkata

# Updates, Python, and automatic security patches
sudo apt update && sudo apt -y upgrade
sudo apt -y install python3-venv python3-pip unattended-upgrades

# Clock sync: Kite's TOTP login fails if the clock drifts
timedatectl status   # "System clock synchronized: yes"
```

SSH on Oracle's Ubuntu images is key-only by default. Keep it that way: never enable password login.

## 6. Copy the project

From your **Mac**, in the project folder:

```sh
rsync -av --exclude .venv --exclude __pycache__ ./ ubuntu@<server-ip>:~/algotrade/
```

This also copies `.env`, encrypted over SSH. On the **server**:

```sh
cd ~/algotrade
chmod 600 .env
python3 -m venv .venv
.venv/bin/pip install -e .

# Quick checks
.venv/bin/python -c "from utils.yahoo import get_price; print(get_price('RELIANCE'))"
.venv/bin/python -c "from utils.telegram import send_message; send_message('Hello from Oracle Cloud')"
```

`.env` on the server holds your Zerodha password and TOTP key. Anyone who gets into the server can log in to your account, so protect your SSH key and the server like your trading login.

## 7. Run it automatically on market days

Notebooks need someone to run them, so the server runs `strategies/price_alerts.py`, the script version of `strategies/notebooks/price_alerts.ipynb`. The stocks to watch are in `strategies/watchlist.csv`. Edit it any time, even while the script runs; changes apply within a minute (details at the top of the script). Try it by hand first (Ctrl+C to stop):

```sh
.venv/bin/python strategies/price_alerts.py
```

Create the service:

```sh
sudo tee /etc/systemd/system/price-alerts.service > /dev/null <<'EOF'
[Unit]
Description=algotrade price alerts
After=network-online.target
Wants=network-online.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/algotrade
ExecStart=/home/ubuntu/algotrade/.venv/bin/python strategies/price_alerts.py
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
```

Start and stop it around market hours, Monday to Friday. Run `sudo crontab -e` and add:

```
10 9 * * 1-5  systemctl start price-alerts
35 15 * * 1-5 systemctl stop price-alerts
```

This runs on NSE holidays too, which is harmless (prices just don't move). Skipping holidays needs the NSE holiday list in the script.

## 8. Day-to-day

| Task | Command |
|---|---|
| Is it running? | `systemctl status price-alerts` |
| Live log | `journalctl -u price-alerts -f` |
| Today's log | `journalctl -u price-alerts --since today` |
| Restart after changing code | `sudo systemctl restart price-alerts` |
| Update code from your Mac | rerun the `rsync` command from step 6 |

**Daily tokens:** Kite logs in automatically with the password and TOTP in `.env`. The Dhan access token expires daily and must be refreshed in `.env` by hand.

## 9. Checklist

- [ ] Home region is Mumbai or Hyderabad
- [ ] Account upgraded to Pay As You Go, with a budget alert
- [ ] Only port 22 open, SSH key login only
- [ ] Reserved public IP attached, and whitelisted with the broker before any API orders
- [ ] Time zone is Asia/Kolkata and the clock is synchronized
- [ ] `.env` is `chmod 600`
- [ ] Service starts 09:10 and stops 15:35 IST on weekdays
- [ ] A Telegram test message arrives from the server

## Official pages to read

Search docs.oracle.com for these, in this order:
1. **Always Free Resources**: what's free and the limits
2. **Launching Your First Linux Instance**: steps 2 and 3 in more detail
3. **Reserved Public IP Addresses**: step 4
4. **Security Lists**: step 2
