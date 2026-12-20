"""FYERS login, candles, quotes, the public symbol master and the live market feed, using credentials from .env.

    from utils.brokers.fyers import candles, live_feed, login, quotes, symbol_master
    df = candles('NSE:SBIN-EQ', '5', date(2026, 1, 1), date.today())
    quotes(['NSE:SBIN-EQ'])                      # {'NSE:SBIN-EQ': {'lp': ..., 'prev_close_price': ..., 'volume': ...}}
    symbol_master('NSE_FO')                       # every NSE F&O contract: lot size, expiry, strike, option type
    feed = live_feed(depth_symbols, quote_symbols, on_depth, on_quote)   # 5-level depth and full quotes

The Standard (free) plan allows 100 live-feed symbols in total and 50 data requests a minute.

The day's access token is saved to data/historical/fyers/token.json (git-ignored), so scripts log in once a day.
Run `.venv/bin/python -m utils.brokers.fyers` to log in now; a failure goes to Telegram.
"""

import base64
import json
import logging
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
FOLDER = ROOT / "data" / "historical" / "fyers"  # git-ignored: today's token, the candle cache and the SDK's own logs
TOKEN_FILE = FOLDER / "token.json"
CACHE = FOLDER / "candles.db"
MAX_DAYS = 90  # days per history request (Fyers allows 100 for intraday resolutions)
MIN_GAP = 1.25  # seconds between data requests (history, quotes): the Standard plan allows 50 per minute
QUOTES_PER_REQUEST = 50  # Standard plan
MASTER_URL = "https://public.fyers.in/sym_details/{segment}.csv"
# Columns of the public symbol master files, which have no header row
MASTER_COLUMNS = [
    "fytoken", "description", "instrument_type", "lot_size", "tick_size", "isin", "session", "updated", "expiry",
    "symbol", "exchange", "segment", "scrip_code", "underlying", "underlying_scrip_code", "strike", "option_type",
    "underlying_fytoken", "reserved1", "reserved2", "reserved3",
]
DEPTH_LEVELS = 5  # levels per side on the data socket (50-level depth needs the separate TBT socket)

log = logging.getLogger(__name__)
_client = None
_client_key = None
_socket_token = None  # "APPID-100:token", what the websocket authenticates with
_last_request = 0.0


CAPABILITIES = frozenset({'holdings', 'quotes', 'candles', 'symbol_master', 'live_feed'})


def symbol(name, exchange='NSE'):
    """Cash ticker or NIFTY index in Fyers notation."""
    if ':' in name:
        return name
    return f'{exchange}:NIFTY50-INDEX' if name == 'NIFTY' else f'{exchange}:{name}-EQ'


def holdings():
    """Normalized holdings, including unsettled shares in the reported quantity."""
    from utils.brokers.api import _holding
    response = login().holdings()
    if response.get('s') != 'ok':
        raise RuntimeError('Fyers holdings request failed')
    return [_holding(h['symbol'].split(':', 1)[-1].removesuffix('-EQ'), h['quantity'],
                     h['costPrice'], h.get('ltp')) for h in response.get('holdings', [])]


def _encode(value):
    return base64.b64encode(value.encode("ascii")).decode("ascii")


def _post(session, url, payload, step):
    try:
        response = session.post(url, json=payload, timeout=15, allow_redirects=False)
        response.raise_for_status()
        if response.is_redirect:
            raise RuntimeError(f"FYERS {step} failed: unexpected redirect")
        data = response.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError(f"FYERS {step} failed: request or response error") from None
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
    global _client, _client_key, _socket_token
    client_id = load_env(["FYERS_CLIENT_ID"])["FYERS_CLIENT_ID"]
    token = None if fresh else _saved_token(client_id)
    if not token:
        token = _new_token()
        FOLDER.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.touch(mode=0o600)
        os.chmod(TOKEN_FILE, 0o600)
        TOKEN_FILE.write_text(json.dumps({"date": date.today().isoformat(), "client_id": client_id, "token": token}))
    if _client is None or fresh or _client_key != (client_id, token):
        _client = _client_for(client_id, token)
        _client_key = (client_id, token)
    _socket_token = f"{client_id}:{token}"
    return _client


def _saved_token(client_id):
    """Read today's token; invalid or incomplete cache files behave like cache misses."""
    try:
        saved = json.loads(TOKEN_FILE.read_text())
    except (OSError, ValueError):
        return None
    if (isinstance(saved, dict) and saved.get("date") == date.today().isoformat()
            and saved.get("client_id") == client_id and isinstance(saved.get("token"), str)):
        return saved["token"] or None
    return None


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
    except (requests.RequestException, ValueError):
        raise RuntimeError("FYERS access token exchange failed: request or response error") from None
    if not isinstance(response, dict):
        raise RuntimeError("FYERS access token exchange failed: invalid response")
    return _required(response, "access_token", "access token exchange")


def _history(symbol, resolution, start, end):
    """One history request (at most 100 days) as a DataFrame; time is IST without a timezone."""
    for attempt in range(3):
        _wait_turn()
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
    Days before today are cached in data/historical/fyers/candles.db, so asking again costs no requests. Today's candles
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


def _wait_turn():
    """Space data requests MIN_GAP apart, so a script stays under the plan's per-minute limit."""
    global _last_request
    time.sleep(max(0.0, _last_request + MIN_GAP - time.time()))
    _last_request = time.time()


def quotes(symbols):
    """Latest quotes as {symbol: fields}; fields include lp (last price), prev_close_price, volume, bid, ask."""
    out = {}
    symbols = list(symbols)
    for i in range(0, len(symbols), QUOTES_PER_REQUEST):
        _wait_turn()
        response = login().quotes({"symbols": ",".join(symbols[i:i + QUOTES_PER_REQUEST])})
        if response.get("s") != "ok":
            raise RuntimeError(f"FYERS quotes failed: {response.get('code')} {response.get('message')}")
        for item in response.get("d", []):
            if isinstance(item.get("v"), dict) and item["v"].get("s") != "error":
                out[item["n"]] = item["v"]
    return out


def symbol_master(segment):
    """FYERS' public symbol master for a segment ('NSE_FO', 'NSE_CM', ...) as a DataFrame, downloaded once a day.

    Columns are MASTER_COLUMNS; expiry is an epoch in seconds (0 for cash), strike -1 and option_type 'XX'
    for non-options. instrument_type: 11 index future, 13 stock future, 14 index option, 15 stock option.
    """
    if segment not in {'NSE_CM', 'NSE_FO', 'NSE_CD', 'BSE_CM', 'BSE_FO', 'BSE_CD', 'MCX_COM'}:
        raise ValueError('Unsupported FYERS symbol-master segment')
    path = FOLDER / f"{segment}-{date.today():%Y-%m-%d}.csv"
    if not path.exists():
        response = requests.get(MASTER_URL.format(segment=segment), timeout=60)
        response.raise_for_status()
        FOLDER.mkdir(parents=True, exist_ok=True)
        for old in FOLDER.glob(f"{segment}-*.csv"):
            old.unlink()
        path.write_bytes(response.content)
    df = pd.read_csv(path, header=None, names=MASTER_COLUMNS, usecols=range(len(MASTER_COLUMNS)), dtype={"isin": str})
    df["expiry"] = pd.to_numeric(df["expiry"], errors="coerce").fillna(0).astype(int)
    return df


def depth_message(msg):
    """A data-socket depth message as {'symbol', 'bids', 'asks'}, each side [(price, size, orders)] best first."""
    return {
        "symbol": msg["symbol"],
        **{side: [(msg.get(f"{prefix}_price{i}", 0), msg.get(f"{prefix}_size{i}", 0), msg.get(f"{prefix}_order{i}", 0))
                  for i in range(1, DEPTH_LEVELS + 1)]
           for side, prefix in (("bids", "bid"), ("asks", "ask"))},
    }


def quote_message(msg):
    """A data-socket full-mode quote as {'symbol', 'ltp', 'prev_close', 'volume', 'total_buy_qty', 'total_sell_qty'}."""
    return {
        "symbol": msg["symbol"], "ltp": msg.get("ltp"), "prev_close": msg.get("prev_close_price"),
        "volume": msg.get("vol_traded_today"), "total_buy_qty": msg.get("tot_buy_qty"),
        "total_sell_qty": msg.get("tot_sell_qty"),
    }


def live_feed(depth_symbols, quote_symbols, on_depth, on_quote, on_error=None):
    """Start the data socket and return it (call .close_connection() to stop). Runs in the SDK's own threads.

    on_depth gets depth_message() dicts for depth_symbols, on_quote gets quote_message() dicts for quote_symbols.
    on_error gets anything else that reports a problem, such as a token or symbol-limit error.
    Both subscriptions share one channel: subscribing on another channel would pause the first.
    """
    from fyers_apiv3.FyersWebsocket import data_ws

    login()
    report = on_error or (lambda message: log.warning("FYERS feed: %s", message))

    def message(msg):
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "dp":
            on_depth(depth_message(msg))
        elif kind == "sf":
            on_quote(quote_message(msg))
        elif isinstance(msg, dict) and (msg.get("s") == "error" or kind == "msg"):
            report(msg)

    def connected():
        if depth_symbols:
            socket.subscribe(symbols=list(depth_symbols), data_type="DepthUpdate")
        if quote_symbols:
            socket.subscribe(symbols=list(quote_symbols), data_type="SymbolUpdate")

    FOLDER.mkdir(parents=True, exist_ok=True)
    socket = data_ws.FyersDataSocket(
        access_token=_socket_token, log_path=str(FOLDER), litemode=False, write_to_file=False, reconnect=True,
        on_connect=connected, on_message=message, on_error=report, on_close=lambda m: log.info("FYERS feed closed: %s", m),
    )
    socket.connect()
    return socket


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
