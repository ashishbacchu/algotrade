"""FYERS login and candles, using credentials from the project's .env.

    from utils.brokers.fyers import candles, login
    df = candles('NSE:SBIN-EQ', '5', date(2026, 1, 1), date.today())

The day's access token is saved to data/fyers/token.json (git-ignored), so scripts log in once a day.
Run `.venv/bin/python -m utils.brokers.fyers` to log in now (cron does this at 08:45); a failure goes to Telegram.
"""

import base64
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pandas as pd
import pyotp
import requests
from fyers_apiv3 import fyersModel

from utils.core.env import ROOT, load_env

REQUIRED_KEYS = [
    "FYERS_ID", "FYERS_PIN", "FYERS_TOTP_SECRET", "FYERS_CLIENT_ID",
    "FYERS_SECRET_KEY", "FYERS_REDIRECT_URI",
]
FOLDER = ROOT / "data" / "fyers"  # git-ignored: today's token, the candle cache and the SDK's own logs
TOKEN_FILE = FOLDER / "token.json"
CACHE = FOLDER / "candles.db"
MAX_DAYS = 90  # days per history request (Fyers allows 100 for intraday resolutions)
MIN_GAP = 1.25  # seconds between history requests: the Standard plan allows 50 per minute

_client = None
_last_request = 0.0


def _encode(value):
    return base64.b64encode(value.encode("ascii")).decode("ascii")


def _post(session, url, payload, step):
    try:
        response = session.post(url, json=payload, timeout=15)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"FYERS {step} failed: request or response error") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"FYERS {step} failed: invalid response")
    return data


def _required(data, key, step):
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"FYERS {step} failed: missing {key} in response")
    return value


def _client_for(client_id, token):
    FOLDER.mkdir(parents=True, exist_ok=True)  # the SDK writes fyersApi.log and fyersRequests.log here
    return fyersModel.FyersModel(client_id=client_id, is_async=False, token=token, log_path=str(FOLDER) + "/")


def login(fresh=False):
    """Return a FYERS client, reusing today's saved access token unless fresh=True."""
    global _client
    if _client is not None and not fresh:
        return _client
    client_id = load_env(["FYERS_CLIENT_ID"])["FYERS_CLIENT_ID"]
    if not fresh and TOKEN_FILE.exists():
        try:
            saved = json.loads(TOKEN_FILE.read_text())
        except ValueError:
            saved = {}
        if saved.get("date") == date.today().isoformat() and saved.get("client_id") == client_id:
            _client = _client_for(client_id, saved["token"])
            return _client
    token = _new_token()
    FOLDER.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.touch(mode=0o600)
    os.chmod(TOKEN_FILE, 0o600)
    TOKEN_FILE.write_text(json.dumps({"date": date.today().isoformat(), "client_id": client_id, "token": token}))
    _client = _client_for(client_id, token)
    return _client


def _new_token():
    """Log in with ID, TOTP and PIN and return a new access token.

    The TOTP/PIN endpoints are not part of FYERS' documented OAuth flow and may
    change; confirm their use with FYERS before relying on unattended login.
    """
    env = load_env(REQUIRED_KEYS)
    client_id = env["FYERS_CLIENT_ID"]
    parts = client_id.rsplit("-", 1)
    if len(parts) != 2 or not all(parts):
        raise ValueError("FYERS_CLIENT_ID must include the app type suffix, e.g. ABC123-100")
    app_id, app_type = parts

    with requests.Session() as session:
        response = _post(session, "https://api-t2.fyers.in/vagator/v2/send_login_otp_v2", {
            "fy_id": _encode(env["FYERS_ID"]), "app_id": "2",
        }, "login OTP")
        request_key = _required(response, "request_key", "login OTP")

        if time.time() % 30 > 27:
            time.sleep(5)
        response = _post(session, "https://api-t2.fyers.in/vagator/v2/verify_otp", {
            "request_key": request_key, "otp": pyotp.TOTP(env["FYERS_TOTP_SECRET"]).now(),
        }, "TOTP verification")
        request_key = _required(response, "request_key", "TOTP verification")

        response = _post(session, "https://api-t2.fyers.in/vagator/v2/verify_pin_v2", {
            "request_key": request_key, "identity_type": "pin",
            "identifier": _encode(env["FYERS_PIN"]),
        }, "PIN verification")
        data = response.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("FYERS PIN verification failed: missing data in response")
        session.headers.update({"authorization": f"Bearer {_required(data, 'access_token', 'PIN verification')}"})

        response = _post(session, "https://api-t1.fyers.in/api/v3/token", {
            "fyers_id": env["FYERS_ID"], "app_id": app_id,
            "redirect_uri": env["FYERS_REDIRECT_URI"], "appType": app_type,
            "code_challenge": "", "state": "None", "scope": "", "nonce": "",
            "response_type": "code", "create_cookie": True,
        }, "authorization code")
        redirect_url = _required(response, "Url", "authorization code")
        auth_codes = parse_qs(urlparse(redirect_url).query).get("auth_code")
        if not auth_codes:
            raise RuntimeError("FYERS authorization code failed: missing auth_code in redirect")

    oauth = fyersModel.SessionModel(
        client_id=client_id, secret_key=env["FYERS_SECRET_KEY"],
        redirect_uri=env["FYERS_REDIRECT_URI"], response_type="code",
        grant_type="authorization_code",
    )
    oauth.set_token(auth_codes[0])
    try:
        response = oauth.generate_token()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError("FYERS access token exchange failed: request or response error") from exc
    if not isinstance(response, dict):
        raise RuntimeError("FYERS access token exchange failed: invalid response")
    return _required(response, "access_token", "access token exchange")


def _history(symbol, resolution, start, end):
    """One history request (at most 100 days) as a DataFrame; time is IST without a timezone."""
    global _last_request
    for attempt in range(3):
        time.sleep(max(0.0, _last_request + MIN_GAP - time.time()))
        _last_request = time.time()
        response = login().history({
            "symbol": symbol, "resolution": resolution, "date_format": "1",
            "range_from": start.isoformat(), "range_to": end.isoformat(), "cont_flag": "1",
        })
        if response.get("s") in ("ok", "no_data"):
            break
        code, message = response.get("code"), response.get("message")
        rate_limited = code in (429, -360)  # -360: the plan's per-minute limit
        if rate_limited and attempt < 2:
            time.sleep(60)  # wait out the minute
            continue
        if rate_limited:
            raise RuntimeError(f"FYERS history {symbol}: rate limit ({message})")
        if code in (-8, -15, -16, -17):
            raise RuntimeError(f"FYERS history {symbol}: token rejected ({message})")
        raise RuntimeError(f"FYERS history {symbol}: {code} {message}")
    df = pd.DataFrame(response.get("candles") or [], columns=["time", "open", "high", "low", "close", "volume"])
    df["time"] = pd.to_datetime(df["time"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    return df


def candles(symbol, resolution, start, end):
    """Candles from start to end (dates, both included) as a DataFrame: time, open, high, low, close, volume.

    symbol is a Fyers symbol ('NSE:SBIN-EQ', 'NSE:NIFTY50-INDEX'); resolution '1', '5', '15', '60', 'D', ...
    Days before today are cached in data/fyers/candles.db, so asking again costs no requests. Today's candles
    are always fetched fresh and include the candle still forming.
    """
    today = date.today()
    cached_end = min(end, today - timedelta(1))  # only finished days are cached
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(CACHE, timeout=30)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS candles (symbol, resolution, time, open, high, low, close, volume,"
                       " PRIMARY KEY (symbol, resolution, time))")
            db.execute("CREATE TABLE IF NOT EXISTS fetched (symbol, resolution, day, PRIMARY KEY (symbol, resolution, day))")
        have = {r[0] for r in db.execute(
            "SELECT day FROM fetched WHERE symbol = ? AND resolution = ? AND day BETWEEN ? AND ?",
            (symbol, resolution, start.isoformat(), cached_end.isoformat()))}
        missing = [d for d in (start + timedelta(n) for n in range((cached_end - start).days + 1))
                   if d.isoformat() not in have]
        while missing:  # fetch the missing days, MAX_DAYS of calendar at a time
            chunk = [d for d in missing if d < missing[0] + timedelta(MAX_DAYS)]
            missing = missing[len(chunk):]
            df = _history(symbol, resolution, chunk[0], chunk[-1])
            with db:
                db.executemany("INSERT OR REPLACE INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
                    (symbol, resolution, t.isoformat(sep=" "), o, h, lo, c, v)
                    for t, o, h, lo, c, v in df.itertuples(index=False)])
                db.executemany("INSERT OR IGNORE INTO fetched VALUES (?, ?, ?)",
                               [(symbol, resolution, d.isoformat()) for d in chunk])
        cached = pd.read_sql(
            "SELECT time, open, high, low, close, volume FROM candles"
            " WHERE symbol = ? AND resolution = ? AND time >= ? AND time < ? ORDER BY time",
            db, params=(symbol, resolution, start.isoformat(), (cached_end + timedelta(1)).isoformat()))
    finally:
        db.close()
    cached["time"] = pd.to_datetime(cached["time"])
    if end < today:
        return cached
    fresh = _history(symbol, resolution, max(start, today), today)
    return fresh if cached.empty else pd.concat([cached, fresh], ignore_index=True)


if __name__ == "__main__":
    try:
        profile = login(fresh=True).get_profile()
        if profile.get("s") != "ok":
            raise RuntimeError(f"FYERS profile check failed: {profile.get('message')}")
        print(f"{datetime.now():%Y-%m-%d %H:%M} FYERS login ok")
    except Exception as exc:
        from utils.notifications.telegram import send_message
        send_message(f"⚠️ FYERS login failed, scripts that use Fyers data will not run today: {exc}")
        raise
