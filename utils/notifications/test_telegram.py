"""Tests for utils/notifications/telegram.py, without contacting Telegram.

Run: .venv/bin/python -m pytest utils -q
"""

import pytest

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


@pytest.mark.parametrize('error', [PermissionError('unreadable'), ValueError('missing credentials')])
def test_try_send_survives_configuration_failures(monkeypatch, error):
    def broken(*args):
        raise error
    monkeypatch.setattr(telegram, 'load_env', broken)
    assert telegram.try_send('hello') is False


@pytest.mark.parametrize('body', [None, [], {}, {'ok': True}, {'ok': False, 'description': 'private-token'}])
def test_malformed_or_rejected_response_is_sanitized(monkeypatch, body):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return body

    def post(url, **kwargs):
        assert kwargs['allow_redirects'] is False
        return Response()

    monkeypatch.setattr(telegram.requests, 'post', post)
    with pytest.raises(RuntimeError) as error:
        telegram._call('sendMessage', 'private-token')
    assert 'private-token' not in str(error.value)


def test_network_errors_do_not_leak_bot_url(monkeypatch):
    def post(url, **kwargs):
        raise telegram.requests.ConnectionError(url)
    monkeypatch.setattr(telegram.requests, 'post', post)
    with pytest.raises(RuntimeError) as error:
        telegram._call('sendMessage', 'private-token')
    assert error.value.__suppress_context__ and 'private-token' not in str(error.value)
