"""Zerodha Kite login.

Needs these keys in the project's .env:
    KITE_API_KEY, KITE_API_SECRET, KITE_USER_ID, KITE_PASSWORD, KITE_TOTP_KEY
"""

import json
from urllib.parse import parse_qs, urljoin, urlparse

import pyotp
import requests
from kiteconnect import KiteConnect

from utils.env import load_env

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


def _rupees(amount, sign=False):
    """Format whole rupees with Indian grouping, e.g. 1536539 -> '₹15,36,539' (sign=True adds '+' to gains)."""
    amount = round(amount)
    digits = str(abs(amount))
    head, tail = digits[:-3], digits[-3:]
    groups = [head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]  # pairs of digits above the thousands
    prefix = '-' if amount < 0 else ('+' if sign else '')
    return prefix + '₹' + ','.join(groups + [tail])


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


def holdings_summary(holdings):
    """Return kite.holdings() as short text (for Telegram or logs): totals, then one line per stock."""
    lines, invested, value, today = [], 0, 0, 0
    for h in sorted(holdings, key=lambda h: h['tradingsymbol']):
        qty = holding_quantity(h)
        if not qty:
            continue
        cost = qty * h['average_price']
        invested += cost
        value += qty * h['last_price']
        today += qty * h['day_change']
        pnl = (h['last_price'] / h['average_price'] - 1) * 100 if h['average_price'] else 0
        lines.append(f"{h['tradingsymbol']} ×{qty}  {h['last_price']:,.2f}  P&L {pnl:+.1f}%  today {h['day_change_percentage']:+.1f}%")

    if not lines:
        return 'No holdings'
    pnl = value - invested
    totals = [
        f'Invested {_rupees(invested)} · Value {_rupees(value)}',
        f'P&L {_rupees(pnl, sign=True)} ({pnl / invested * 100 if invested else 0:+.1f}%) · Today {_rupees(today, sign=True)}',
    ]
    return '\n'.join(totals + lines)
