"""Zerodha Kite login.

Needs these keys in the project's .env:
    KITE_API_KEY, KITE_API_SECRET, KITE_USER_ID, KITE_PASSWORD, KITE_TOTP_KEY
"""

import json
from urllib.parse import parse_qs, urljoin, urlparse

import pyotp
import requests
from kiteconnect import KiteConnect

from utils.core.env import load_env

REQUIRED_KEYS = ['KITE_API_KEY', 'KITE_API_SECRET', 'KITE_USER_ID', 'KITE_PASSWORD', 'KITE_TOTP_KEY']
TIMEOUT = 15  # seconds per login request, so a slow Zerodha can't hang a script


def login():
    """Log in with user ID, password and TOTP, and return a KiteConnect client with an access token."""
    env = load_env(REQUIRED_KEYS)
    api_key = env['KITE_API_KEY']

    http_session = requests.Session()
    url = http_session.get(url=f'https://kite.trade/connect/login?v=3&api_key={api_key}', timeout=TIMEOUT).url

    response = http_session.post(
        url='https://kite.zerodha.com/api/login',
        data={'user_id': env['KITE_USER_ID'], 'password': env['KITE_PASSWORD']},
        timeout=TIMEOUT,
    )
    resp_dict = json.loads(response.content)
    if resp_dict.get('status') != 'success':
        raise RuntimeError(f"Password step failed: {resp_dict.get('message')}")

    response = http_session.post(
        url='https://kite.zerodha.com/api/twofa',
        data={
            'user_id': env['KITE_USER_ID'],
            'request_id': resp_dict['data']['request_id'],
            'twofa_value': pyotp.TOTP(env['KITE_TOTP_KEY']).now(),
        },
        timeout=TIMEOUT,
    )
    if json.loads(response.content).get('status') != 'success':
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
