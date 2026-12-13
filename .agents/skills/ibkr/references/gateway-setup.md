# Running IB Gateway on the Oracle server

`ib_async` needs a logged-in IB Gateway next to the scripts. This covers running it unattended on the Oracle Cloud server (`ssh algotrade`; see "Server" in `AGENTS.md`).

## Memory: check first

IB Gateway is a Java program. The common Docker image (`ghcr.io/gnzsnz/ib-gateway`) gives Java **768 MB of heap by default** (`JAVA_HEAP_SIZE`, in MB, no unit), and more is suggested for TWS.

The current server is a `VM.Standard.E2.1.Micro`: about **951 MB RAM** plus a 2 GB swap file, with VS Code's server and the price alerts already running. It runs out of memory without the Gateway. Before running the Gateway full time:

- **Recommended:** move to the Always Free `VM.Standard.A1.Flex` (ARM, 6 GB). The gnzsnz images are built for ARM (aarch64) too.
- **Development meanwhile:** run TWS or IB Gateway on the user's Mac (paper account) and run the Python scripts there.

Check memory with `free -h` before and after starting the Gateway, and `sudo dmesg | grep -i "out of memory"` if anything gets killed.

## Ports

| Program | Live | Paper |
|---|---|---|
| IB Gateway | 4001 | 4002 |
| TWS | 7496 | 7497 |

The gnzsnz Gateway image relays its internal ports through 4003 (live) and 4004 (paper); the compose file below maps them back to 4001/4002 on the host.

The API protocol is **unencrypted and unauthenticated**. Bind it to `127.0.0.1` only, never open these ports in the Oracle security list, and use an SSH tunnel for remote access.

## Docker setup

Install Docker (Ubuntu's packages, or Docker's own repository):

```sh
sudo apt install -y docker.io docker-compose-v2
sudo usermod -aG docker ubuntu   # log out and in again afterwards
```

Keep the Gateway outside the project folder, with its own credentials file:

```
~/ib-gateway/
  compose.yml
  .env            # chmod 600: IBKR username and password
```

`compose.yml` (adapted from the gnzsnz/ib-gateway-docker README, MIT licence):

```yaml
name: ib-gateway
services:
  ib-gateway:
    image: ghcr.io/gnzsnz/ib-gateway:stable   # pin an exact version tag once it works (see "Upcoming change")
    restart: always
    environment:
      TWS_USERID: ${TWS_USERID}
      TWS_PASSWORD: ${TWS_PASSWORD}
      TRADING_MODE: ${TRADING_MODE:-paper}       # paper | live | both
      READ_ONLY_API: ${READ_ONLY_API:-yes}       # yes blocks all API orders
      TIME_ZONE: Asia/Kolkata
      AUTO_RESTART_TIME: ${AUTO_RESTART_TIME:-07:00 AM}
      TWOFA_TIMEOUT_ACTION: restart
      RELOGIN_AFTER_TWOFA_TIMEOUT: "yes"
      JAVA_HEAP_SIZE: ${JAVA_HEAP_SIZE:-}
    ports:
      - "127.0.0.1:4001:4003"   # live
      - "127.0.0.1:4002:4004"   # paper
```

`~/ib-gateway/.env`:

```
TWS_USERID=
TWS_PASSWORD=
TRADING_MODE=paper
READ_ONLY_API=yes
```

The user fills these in themselves; never write their IBKR password from chat into a file. Then `chmod 600 ~/ib-gateway/.env` and `docker compose up -d` in that folder. Logs: `docker compose logs -f`.

Settings to keep until the user decides otherwise:
- `TRADING_MODE=paper` and `READ_ONLY_API=yes`. Switching to live or allowing orders is the user's explicit decision.
- `AUTO_RESTART_TIME` at a time when neither market is open. Indian market 09:15–15:30 IST, US market roughly 19:00–02:30 IST, so early morning IST (e.g. 07:00 AM) suits both.

## Login, 2FA and the weekly re-login

- The first login, and the first login after **IBKR's Saturday-night server reset**, need the user's second factor (usually a notification in the IBKR Mobile app). Until it is approved, the API refuses connections.
- With `AUTO_RESTART_TIME`, the Gateway restarts daily without asking for 2FA again, so it can run Sunday to Sunday.
- Scripts can't approve 2FA. Add a weekday check before the first strategy starts (e.g. 09:00 IST) that connects with `utils.brokers.ibkr.connect()` and sends a Telegram message if it fails, so the user knows to approve the login.

## Two accounts (India and global)

`TRADING_MODE=both` runs paper and live for **one** username. IBKR India and IBKR global accounts with different usernames need two Gateway containers, each with its own credentials file and host ports (e.g. 4001/4002 and 4011/4012), and twice the memory. Ask IBKR whether the accounts can be linked under one login first.

## Upcoming change

The gnzsnz images will replace IBC (the login automation) with `ibcontroller`, which changes the compose and environment settings, on the `master` branch "not before 2027-01-10". Pin an exact image version tag once a setup works, and read the release notes before upgrading.

## Before placing API orders from the server

Ask the user to check with IBKR whether API orders need the server's static IP registered (Indian brokers require this for retail algo trading), and whether their account has API trading enabled for each market they want.
