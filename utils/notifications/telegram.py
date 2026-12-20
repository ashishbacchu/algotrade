"""Telegram notifications through a bot.

Needs these keys in the project's .env:
    TELEGRAM_BOT_TOKEN   from @BotFather (/newbot)
    TELEGRAM_CHAT_ID     from find_chat_ids(), after you message the bot once
"""

import logging

import requests

from utils.core.env import load_env

MAX_LENGTH = 4096  # Telegram's limit for one message

log = logging.getLogger(__name__)


def _call(method, token, http_timeout=10, **params):
    """Call a Telegram Bot API method and return its result.

    Errors are re-raised without the request URL, because the URL contains the bot token.
    """
    try:
        response = requests.post(f'https://api.telegram.org/bot{token}/{method}', data=params,
                                 timeout=http_timeout, allow_redirects=False)
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError) as e:
        raise RuntimeError(f'Telegram {method} failed: {type(e).__name__}') from None

    if not isinstance(body, dict) or not body.get('ok') or 'result' not in body:
        raise RuntimeError(f'Telegram {method} failed: invalid or rejected response')
    return body['result']


def send_message(text):
    """Send a text message to TELEGRAM_CHAT_ID."""
    env = load_env(['TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'])
    _call('sendMessage', env['TELEGRAM_BOT_TOKEN'], chat_id=env['TELEGRAM_CHAT_ID'], text=text)


def try_send(text):
    """Send like send_message(), for scripts that must keep running: text past Telegram's limit is cut, and a
    failure is logged and returns False instead of raising, so the caller can try again later."""
    try:
        send_message(text[:MAX_LENGTH])
        return True
    except (RuntimeError, OSError, ValueError) as e:
        log.warning('Telegram message not sent (%s)', type(e).__name__)
        return False


def find_chat_ids():
    """Return {chat_id: name} for chats that recently messaged the bot. Use once to fill TELEGRAM_CHAT_ID."""
    token = load_env(['TELEGRAM_BOT_TOKEN'])['TELEGRAM_BOT_TOKEN']
    updates = _call('getUpdates', token)
    return {
        u['message']['chat']['id']: u['message']['chat'].get('first_name', '')
        for u in updates
        if 'message' in u
    }


def read_messages(after=None, wait=30):
    """Return new text messages from TELEGRAM_CHAT_ID as a list of (update_id, text), oldest first.

    Waits up to `wait` seconds for at least one. Pass the last update_id you handled as `after` to get only
    newer messages (this also tells Telegram to drop the older ones). Messages from other chats are ignored,
    so nobody else can talk to a script through the bot.
    """
    env = load_env(['TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'])
    params = {'timeout': wait, 'allowed_updates': '["message"]'}
    if after is not None:
        params['offset'] = after + 1
    updates = _call('getUpdates', env['TELEGRAM_BOT_TOKEN'], http_timeout=wait + 10, **params)
    return [
        (u['update_id'], u['message']['text'])
        for u in updates
        if 'message' in u and 'text' in u['message'] and str(u['message']['chat']['id']) == env['TELEGRAM_CHAT_ID']
    ]


def last_update_id():
    """The update_id of the newest message waiting for the bot (any chat), or None; to skip old messages."""
    token = load_env(['TELEGRAM_BOT_TOKEN'])['TELEGRAM_BOT_TOKEN']
    updates = _call('getUpdates', token, offset=-1)
    return updates[-1]['update_id'] if updates else None
