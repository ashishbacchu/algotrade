"""Zerodha Kite login.

Needs these keys in the project's .env:
    KITE_API_KEY, KITE_API_SECRET, KITE_USER_ID, KITE_PASSWORD, KITE_TOTP_KEY
"""

import json
from urllib.parse import parse_qs, urlparse

import pyotp
import requests
from kiteconnect import KiteConnect

from utils.env import load_env

REQUIRED_KEYS = ['KITE_API_KEY', 'KITE_API_SECRET', 'KITE_USER_ID', 'KITE_PASSWORD', 'KITE_TOTP_KEY']


def login():
    """Log in with user ID, password and TOTP, and return a KiteConnect client with an access token."""
    env = load_env(REQUIRED_KEYS)
    api_key = env['KITE_API_KEY']

    http_session = requests.Session()
    url = http_session.get(url=f'https://kite.trade/connect/login?v=3&api_key={api_key}').url

    response = http_session.post(
        url='https://kite.zerodha.com/api/login',
        data={'user_id': env['KITE_USER_ID'], 'password': env['KITE_PASSWORD']},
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
    )
    if json.loads(response.content).get('status') != 'success':
        raise RuntimeError('TOTP step failed: check KITE_TOTP_KEY and your system clock')

    url = url + '&skip_session=true'
    final_url = http_session.get(url=url, allow_redirects=True).url
    request_token = parse_qs(urlparse(final_url).query)['request_token'][0]

    kite = KiteConnect(api_key=api_key)
    data = kite.generate_session(request_token, api_secret=env['KITE_API_SECRET'])
    kite.set_access_token(data['access_token'])
    return kite
