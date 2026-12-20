"""Dhan login and account profile, using credentials from the project's .env.

Needs these keys in .env:
    DHAN_CLIENT_ID, DHAN_PIN, DHAN_TOTP_SECRET

login() makes an access token from the PIN and the current TOTP (Dhan's generateAccessToken endpoint, no browser)
and saves it to data/historical/dhan/token.json (git-ignored, readable by this user only) until shortly before it expires
(tokens last 24 hours), so unattended scripts log in by themselves and only once a day.

Run `.venv/bin/python -m utils.brokers.dhan` to log in now and see the account's data plan (live feed, depth and
option-chain data need an active Data API plan).
"""

import json
import os
import time
from datetime import datetime, timedelta
from functools import lru_cache
from io import StringIO

import pandas as pd
import pyotp
import requests
from dhanhq import DhanContext, dhanhq

from utils.core.env import ROOT, load_env
from utils.brokers.api import _holding

REQUIRED_KEYS = ['DHAN_CLIENT_ID', 'DHAN_PIN', 'DHAN_TOTP_SECRET']
FOLDER = ROOT / 'data' / 'historical' / 'dhan'  # git-ignored
TOKEN_FILE = FOLDER / 'token.json'
TOKEN_URL = 'https://auth.dhan.co/app/generateAccessToken'
PROFILE_URL = 'https://api.dhan.co/v2/profile'
RENEW_BEFORE = timedelta(minutes=15)  # make a new token this long before the saved one expires
TIMEOUT = 15

_client = None
_client_key = None
CAPABILITIES = frozenset({'holdings', 'quotes', 'candles'})
_last_data_request = 0.0


def _wait_turn():
    global _last_data_request
    time.sleep(max(0, _last_data_request + 1.05 - time.monotonic()))
    _last_data_request = time.monotonic()


def _data(response, operation):
    if not isinstance(response, dict) or response.get('status') != 'success':
        raise RuntimeError(f'Dhan {operation} failed; check token validity and Data API plan')
    return response.get('data')


def holdings():
    """Normalized account holdings. Dhan does not provide valuation prices here."""
    return [_holding(h['tradingSymbol'], h['totalQty'], h['avgCostPrice'])
            for h in (_data(login().get_holdings(), 'holdings') or [])]


def symbol(name, exchange='NSE'):
    """Cash ticker or NIFTY; security IDs are resolved internally from the daily master."""
    return name if ':' in name else f'{exchange}:{name}'


@lru_cache(maxsize=2)
def _security_master(day):
    response = requests.get('https://images.dhan.co/api-data/api-scrip-master.csv', timeout=60)
    response.raise_for_status()
    return pd.read_csv(StringIO(response.text), dtype=str).fillna('')


def _resolve(name):
    exchange, ticker = name.split(':', 1)
    if exchange not in ('NSE', 'BSE'):
        raise ValueError('Dhan cash/index adapter supports NSE and BSE only')
    df = _security_master(datetime.now().date())
    index = ticker == 'NIFTY' and exchange == 'NSE'
    if index:
        match = df[(df['SEM_SMST_SECURITY_ID'] == '13') & (df['SEM_INSTRUMENT_NAME'] == 'INDEX')]
    else:
        match = df[(df['SEM_EXM_EXCH_ID'] == exchange) & (df['SEM_INSTRUMENT_NAME'] == 'EQUITY')
                   & (df['SEM_TRADING_SYMBOL'] == ticker)]
    ids = match['SEM_SMST_SECURITY_ID'].unique()
    if len(ids) != 1:
        raise ValueError(f'Dhan instrument must resolve uniquely: {name}')
    return str(ids[0]), 'IDX_I' if index else f'{exchange}_EQ', 'INDEX' if index else 'EQUITY'


def quotes(symbols):
    """Normalized quotes; an active Dhan Data API plan is required."""
    names = list(dict.fromkeys(symbols))
    out = {}
    for i in range(0, len(names), 1000):
        instruments = {s: _resolve(s) for s in names[i:i + 1000]}
        request = {}
        for security, segment, _ in instruments.values():
            request.setdefault(segment, []).append(int(security))
        _wait_turn()
        payload = _data(login().quote_data(request), 'quotes') or {}
        # The SDK can retain the API's inner data/status envelope.
        payload = payload.get('data', payload)
        for name, (security, segment, _) in instruments.items():
            q = payload.get(segment, {}).get(security)
            if q is not None:
                out[name] = {'lp': q.get('last_price'), 'prev_close_price': q.get('ohlc', {}).get('close'),
                             'volume': q.get('volume')}
    return out


def candles(symbol, resolution, start, end):
    """Inclusive cash/index history, IST candle schema, with 90-day request chunks."""
    if resolution not in ('D', '1', '5', '15', '25', '60'):
        raise ValueError(f'Unsupported Dhan candle resolution: {resolution}')
    security, segment, instrument = _resolve(symbol)
    frames, cursor = [], start
    while cursor <= end:
        last = min(end, cursor + timedelta(days=89))
        args = dict(security_id=security, exchange_segment=segment, instrument_type=instrument,
                    from_date=cursor.isoformat(), to_date=(last + timedelta(days=1)).isoformat())
        _wait_turn()
        response = (login().historical_daily_data(**args) if resolution == 'D'
                    else login().intraday_minute_data(**args, interval=int(resolution)))
        data = _data(response, 'candles') or {}
        frames.append(pd.DataFrame({key: data.get(key, []) for key in
                                    ('timestamp', 'open', 'high', 'low', 'close', 'volume')}))
        cursor = last + timedelta(days=1)
    df = (pd.concat(frames, ignore_index=True) if frames else
          pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume']))
    df = df.rename(columns={'timestamp': 'time'})
    df['time'] = pd.to_datetime(df['time'], unit='s', utc=True).dt.tz_convert('Asia/Kolkata').dt.tz_localize(None)
    df = df[(df['time'].dt.date >= start) & (df['time'].dt.date <= end)]
    return df.sort_values('time').drop_duplicates('time').reset_index(drop=True)


def symbol_master(segment):
    raise NotImplementedError('Dhan normalized derivatives master adapter is not implemented')


def live_feed(depth_symbols, quote_symbols, on_depth, on_quote, on_error=None):
    raise NotImplementedError('Dhan normalized depth-feed adapter is not implemented')


def login(fresh=False):
    """Return a Dhan client, reusing the saved access token while it is valid unless fresh=True."""
    global _client, _client_key
    client_id, token = _token(fresh)
    if _client is None or fresh or _client_key != (client_id, token):
        _client = dhanhq(DhanContext(client_id, token))
        _client_key = (client_id, token)
    return _client


def _saved_token(client_id):
    """A valid cached token, or None for a missing, malformed, expired or wrong-account cache."""
    try:
        saved = json.loads(TOKEN_FILE.read_text())
        if not isinstance(saved, dict) or saved.get('client_id') != client_id:
            return None
        expiry = datetime.fromisoformat(saved['expiry'])
        token = saved['token']
        if isinstance(token, str) and token and datetime.now(expiry.tzinfo) < expiry - RENEW_BEFORE:
            return token
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _new_token(env):
    """Request a token without exposing credentials from the response body or request URL."""
    totp = pyotp.TOTP(env['DHAN_TOTP_SECRET']).now()
    try:
        response = requests.post(TOKEN_URL, timeout=TIMEOUT, allow_redirects=False,
                                 params={'dhanClientId': env['DHAN_CLIENT_ID'], 'pin': env['DHAN_PIN'], 'totp': totp})
        if response.status_code != 200:
            raise RuntimeError(f'Dhan login failed (HTTP {response.status_code}); check the PIN and TOTP setup')
        body = response.json()
    except (requests.RequestException, ValueError) as e:
        raise RuntimeError(f'Dhan login failed: {type(e).__name__}') from None  # the URL holds the PIN: not shown
    token = body.get('accessToken') if isinstance(body, dict) else None
    if not isinstance(token, str) or not token:
        raise RuntimeError('Dhan login failed: missing access token; check the PIN and TOTP setup')
    expiry = body.get('expiryTime') or (datetime.now() + timedelta(hours=24)).isoformat()
    try:
        expires = datetime.fromisoformat(expiry)
        if expires <= datetime.now(expires.tzinfo) + RENEW_BEFORE:
            raise ValueError('Expired token')
    except (TypeError, ValueError):
        raise RuntimeError('Dhan login failed: invalid token expiry') from None
    return token, expiry


def _token(fresh):
    """(client ID, access token): the saved one if still valid, else a new one, saved."""
    env = load_env(REQUIRED_KEYS)
    client_id = env['DHAN_CLIENT_ID']
    token = None if fresh else _saved_token(client_id)
    if token:
        return client_id, token
    token, expiry = _new_token(env)

    FOLDER.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.touch(mode=0o600)
    os.chmod(TOKEN_FILE, 0o600)
    TOKEN_FILE.write_text(json.dumps({'client_id': client_id, 'token': token, 'expiry': expiry}))
    return client_id, token


def profile(fresh=False):
    """Return token validity, active segments, data plan, DDPI and MTF account settings.

    The cached access token is reused unless fresh=True. Raw responses and exception details are
    omitted from errors because they may contain account data.
    """
    client_id, token = _token(fresh)
    try:
        response = requests.get(PROFILE_URL, timeout=TIMEOUT, allow_redirects=False, headers={
            'dhanClientId': client_id, 'access-token': token,
        })
    except requests.RequestException:
        raise RuntimeError('Dhan profile request failed: network error or timeout; try again later') from None
    if response.status_code in (401, 403):
        raise RuntimeError('Dhan profile request rejected; retry with profile(fresh=True)')
    if response.status_code != 200:
        raise RuntimeError(f'Dhan profile request failed (HTTP {response.status_code})')
    try:
        result = response.json()
    except ValueError:
        raise RuntimeError('Dhan profile request failed: invalid JSON response') from None
    if (not isinstance(result, dict)
            or str(result.get('dhanClientId', '')) != str(client_id)):
        raise RuntimeError('Dhan profile request failed: invalid account profile')
    return result


if __name__ == '__main__':
    result = profile()
    print(f"Dhan login ok. Token valid until {result.get('tokenValidity')}. "
          f"Data plan: {result.get('dataPlan')} (valid: {result.get('dataValidity')}). "
          f"Segments: {result.get('activeSegment')}")
