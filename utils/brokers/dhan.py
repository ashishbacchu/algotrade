"""Dhan login.

Needs these keys in the project's .env:
    DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN
"""

from dhanhq import DhanContext, dhanhq

from utils.core.env import load_env

REQUIRED_KEYS = ['DHAN_CLIENT_ID', 'DHAN_ACCESS_TOKEN']


def login():
    """Return a Dhan client. The access token expires daily; regenerate it on web.dhan.co."""
    env = load_env(REQUIRED_KEYS)
    context = DhanContext(env['DHAN_CLIENT_ID'], env['DHAN_ACCESS_TOKEN'])
    return dhanhq(context)
