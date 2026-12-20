"""Zerodha Kite login.

Needs these keys in the project's .env:
    KITE_API_KEY, KITE_API_SECRET, KITE_USER_ID, KITE_PASSWORD, KITE_TOTP_KEY
"""

import json
import time
from datetime import datetime, time as clock, timedelta
from functools import lru_cache
from urllib.parse import parse_qs, urljoin, urlparse

import pandas as pd
import pyotp
import requests
from kiteconnect import KiteConnect

from utils.core.env import load_env
from utils.brokers.api import _holding

REQUIRED_KEYS = ['KITE_API_KEY', 'KITE_API_SECRET', 'KITE_USER_ID', 'KITE_PASSWORD', 'KITE_TOTP_KEY']
TIMEOUT = 15  # seconds per login request, so a slow Zerodha can't hang a script
CAPABILITIES = frozenset({'holdings', 'quotes', 'candles'})
_client = None
_last_data_request = 0.0


def _wait_turn():
    """Space history/quote calls below Kite's historical-data rate limit."""
    global _last_data_request
    time.sleep(max(0, _last_data_request + 0.4 - time.monotonic()))
    _last_data_request = time.monotonic()


def login(fresh=False):
    """Log in with user ID, password and TOTP, and return a KiteConnect client with an access token."""
    global _client
    if _client is not None and not fresh:
        return _client
    env = load_env(REQUIRED_KEYS)
    try:
        with requests.Session() as http_session:
            _client = _login(env, http_session)
            return _client
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise RuntimeError('Kite login failed: request or response error') from None


def _login(env, http_session):
    """Password, TOTP and token exchange using one scoped HTTP session."""
    api_key = env['KITE_API_KEY']

    url = http_session.get(url=f'https://kite.trade/connect/login?v=3&api_key={api_key}', timeout=TIMEOUT).url

    response = http_session.post(
        url='https://kite.zerodha.com/api/login',
        data={'user_id': env['KITE_USER_ID'], 'password': env['KITE_PASSWORD']},
        timeout=TIMEOUT,
    )
    resp_dict = json.loads(response.content)
    if not isinstance(resp_dict, dict) or resp_dict.get('status') != 'success':
        raise RuntimeError('Kite password step failed: check the login credentials')

    response = http_session.post(
        url='https://kite.zerodha.com/api/twofa',
        data={
            'user_id': env['KITE_USER_ID'],
            'request_id': resp_dict['data']['request_id'],
            'twofa_value': pyotp.TOTP(env['KITE_TOTP_KEY']).now(),
        },
        timeout=TIMEOUT,
    )
    resp_dict = json.loads(response.content)
    if not isinstance(resp_dict, dict) or resp_dict.get('status') != 'success':
        raise RuntimeError('TOTP step failed: check KITE_TOTP_KEY and your system clock')

    request_token = _request_token(http_session, url + '&skip_session=true')

    kite = KiteConnect(api_key=api_key)
    data = kite.generate_session(request_token, api_secret=env['KITE_API_SECRET'])
    kite.set_access_token(data['access_token'])
    return kite


def _request_token(http_session, url):
    """Follow the login redirects until one carries request_token, and return it.

    The redirects end at the Kite app's redirect URL, often a local address such as
    http://127.0.0.1:5000/... with nothing running there, so that last URL is read, not opened.
    """
    for _ in range(10):
        query = parse_qs(urlparse(url).query)
        if 'request_token' in query:
            return query['request_token'][0]
        response = http_session.get(url, allow_redirects=False, timeout=TIMEOUT)
        if not response.is_redirect:
            raise RuntimeError('Login did not return a request token: check the Kite app is active')
        url = urljoin(url, response.headers['Location'])
    raise RuntimeError('Login did not return a request token: too many redirects')


def holding_quantity(h):
    """Shares held, including T1 shares (bought recently, not yet in the demat account)."""
    return h['quantity'] + h.get('t1_quantity', 0)


def holdings():
    """Normalized account holdings; includes T1 once. No market-data subscription needed."""
    return [_holding(h['tradingsymbol'], holding_quantity(h), h['average_price'],
                     h.get('last_price'), h.get('close_price')) for h in login().holdings()]


def symbol(name, exchange='NSE'):
    """Cash ticker or NIFTY index in Kite notation."""
    if ':' in name:
        return name
    return f'{exchange}:{"NIFTY 50" if name == "NIFTY" else name}'


def quotes(symbols):
    """Normalized quotes; requires Kite market-data permissions (not Personal plan)."""
    names = list(symbols)
    if not names:
        return {}
    out = {}
    for i in range(0, len(names), 500):
        _wait_turn()
        rows = login().quote(names[i:i + 500])
        out.update({s: {'lp': q.get('last_price'), 'prev_close_price': q.get('ohlc', {}).get('close'),
                        'volume': q.get('volume')} for s, q in rows.items()})
    return out


@lru_cache(maxsize=16)
def _instruments(exchange, day):
    return login().instruments(exchange)


def candles(symbol, resolution, start, end):
    """Inclusive cash/index history, in the shared candle schema; paid data required."""
    intervals = {'1': 'minute', '3': '3minute', '5': '5minute', '10': '10minute',
                 '15': '15minute', '30': '30minute', '60': '60minute', 'D': 'day'}
    if resolution not in intervals:
        raise ValueError(f'Unsupported Kite candle resolution: {resolution}')
    exchange, name = symbol.split(':', 1)
    rows = [r for r in _instruments(exchange, datetime.now().date()) if r['tradingsymbol'] == name]
    if len(rows) != 1:
        raise ValueError(f'Kite instrument must resolve uniquely: {symbol}')
    data, cursor = [], start
    while cursor <= end:
        last = min(end, cursor + timedelta(days=59))
        _wait_turn()
        data.extend(login().historical_data(rows[0]['instrument_token'], datetime.combine(cursor, clock.min),
                                           datetime.combine(last, clock(23, 59, 59)), intervals[resolution]))
        cursor = last + timedelta(days=1)
    df = pd.DataFrame(data, columns=['date', 'open', 'high', 'low', 'close', 'volume']).rename(columns={'date': 'time'})
    df['time'] = pd.to_datetime(df['time'], utc=True).dt.tz_convert('Asia/Kolkata').dt.tz_localize(None)
    return df.sort_values('time').drop_duplicates('time').reset_index(drop=True)


def symbol_master(segment):
    raise NotImplementedError('Kite normalized derivatives master adapter is not implemented')


def live_feed(depth_symbols, quote_symbols, on_depth, on_quote, on_error=None):
    raise NotImplementedError('Kite normalized depth-feed adapter is not implemented')
