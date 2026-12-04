"""Telegram notifications through a bot.

Needs these keys in the project's .env:
    TELEGRAM_BOT_TOKEN   from @BotFather (/newbot)
    TELEGRAM_CHAT_ID     from find_chat_ids(), after you message the bot once
"""

import requests

from utils.env import load_env


def _call(method, token, **params):
    """Call a Telegram Bot API method and return its result.

    Errors are re-raised without the request URL, because the URL contains the bot token.
    """
    try:
        response = requests.post(f'https://api.telegram.org/bot{token}/{method}', data=params, timeout=10)
        body = response.json()
    except (requests.RequestException, ValueError) as e:
        raise RuntimeError(f'Telegram {method} failed: {type(e).__name__}') from None

    if not body.get('ok'):
        raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")
    return body['result']


def send_message(text):
    """Send a text message to TELEGRAM_CHAT_ID."""
    env = load_env(['TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'])
    _call('sendMessage', env['TELEGRAM_BOT_TOKEN'], chat_id=env['TELEGRAM_CHAT_ID'], text=text)


def find_chat_ids():
    """Return {chat_id: name} for chats that recently messaged the bot. Use once to fill TELEGRAM_CHAT_ID."""
    token = load_env(['TELEGRAM_BOT_TOKEN'])['TELEGRAM_BOT_TOKEN']
    updates = _call('getUpdates', token)
    return {
        u['message']['chat']['id']: u['message']['chat'].get('first_name', '')
        for u in updates
        if 'message' in u
    }
