"""Dhan login, using credentials from the project's .env.

Needs these keys in .env:
    DHAN_CLIENT_ID, DHAN_PIN, DHAN_TOTP_SECRET

login() makes an access token from the PIN and the current TOTP (Dhan's generateAccessToken endpoint, no browser)
and saves it to data/dhan/token.json (git-ignored, readable by this user only) until shortly before it expires
(tokens last 24 hours), so unattended scripts log in by themselves and only once a day.

Run `.venv/bin/python -m utils.brokers.dhan` to log in now and see the account's data plan (live feed, depth and
option-chain data need an active Data API plan).
"""

import json
import os
from datetime import datetime, timedelta

import pyotp
import requests
from dhanhq import DhanContext, dhanhq

from utils.core.env import ROOT, load_env

REQUIRED_KEYS = ['DHAN_CLIENT_ID', 'DHAN_PIN', 'DHAN_TOTP_SECRET']
FOLDER = ROOT / 'data' / 'dhan'  # git-ignored
TOKEN_FILE = FOLDER / 'token.json'
TOKEN_URL = 'https://auth.dhan.co/app/generateAccessToken'
PROFILE_URL = 'https://api.dhan.co/v2/profile'
RENEW_BEFORE = timedelta(minutes=15)  # make a new token this long before the saved one expires

_client = None


def login(fresh=False):
    """Return a Dhan client, reusing the saved access token while it is valid unless fresh=True."""
    global _client
    if _client is not None and not fresh:
        return _client
    client_id, token = _token(fresh)
    _client = dhanhq(DhanContext(client_id, token))
    return _client


def _token(fresh):
    """(client ID, access token): the saved one if still valid, else a new one, saved."""
    env = load_env(REQUIRED_KEYS)
    client_id = env['DHAN_CLIENT_ID']
    if not fresh and TOKEN_FILE.exists():
        try:
            saved = json.loads(TOKEN_FILE.read_text())
            expiry = datetime.fromisoformat(saved['expiry'])
        except (ValueError, KeyError):
            saved, expiry = {}, datetime.min
        if saved.get('client_id') == client_id and datetime.now() < expiry - RENEW_BEFORE:
            return client_id, saved['token']

    totp = pyotp.TOTP(env['DHAN_TOTP_SECRET']).now()
    try:
        response = requests.post(TOKEN_URL, timeout=15,
                                 params={'dhanClientId': client_id, 'pin': env['DHAN_PIN'], 'totp': totp})
        body = response.json()
    except (requests.RequestException, ValueError) as e:
        raise RuntimeError(f'Dhan login failed: {type(e).__name__}') from None  # the URL holds the PIN: not shown
    token = body.get('accessToken') if isinstance(body, dict) else None
    if not token:
        reason = body.get('errorMessage') or body.get('message') or f'HTTP {response.status_code}' if isinstance(body, dict) else ''
        raise RuntimeError(f'Dhan login failed: {reason}')
    expiry = body.get('expiryTime') or (datetime.now() + timedelta(hours=24)).isoformat()

    FOLDER.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.touch(mode=0o600)
    os.chmod(TOKEN_FILE, 0o600)
    TOKEN_FILE.write_text(json.dumps({'client_id': client_id, 'token': token, 'expiry': expiry}))
    return client_id, token


if __name__ == '__main__':
    client_id, token = _token(fresh=False)
    login()
    profile = requests.get(PROFILE_URL, timeout=15, headers={'access-token': token, 'dhanClientId': client_id}).json()
    print(f"Dhan login ok. Token valid until {profile.get('tokenValidity')}. "
          f"Data plan: {profile.get('dataPlan')} (valid: {profile.get('dataValidity')}). "
          f"Segments: {profile.get('activeSegment')}")
