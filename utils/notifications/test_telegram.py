"""Tests for utils/notifications/telegram.py, without contacting Telegram.

Run: .venv/bin/python -m pytest utils -q
"""

from utils.notifications import telegram


def test_try_send_cuts_long_text_and_never_raises(monkeypatch):
    sent = []
    monkeypatch.setattr(telegram, 'send_message', sent.append)
    assert telegram.try_send('x' * 5000) is True
    assert sent == ['x' * telegram.MAX_LENGTH]

    def down(text):
        raise RuntimeError('Telegram sendMessage failed: ConnectionError')

    monkeypatch.setattr(telegram, 'send_message', down)
    assert telegram.try_send('hello') is False
