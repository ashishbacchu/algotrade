"""Kite login orchestration and failure handling, with no account access."""

from types import SimpleNamespace

import pytest

from utils.brokers import kite


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(kite, '_client', None)
    env = dict.fromkeys(kite.REQUIRED_KEYS, 'test-only')
    monkeypatch.setattr(kite, 'load_env', lambda keys: env)

    class Session:
        closed = False
        response = b'{"status": "success", "data": {"request_id": "request"}}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

        def get(self, *args, **kwargs):
            return SimpleNamespace(url='https://kite.trade/connect/login?api_key=test-only')

        def post(self, *args, **kwargs):
            return SimpleNamespace(content=self.response)

    session = Session()
    monkeypatch.setattr(kite.requests, 'Session', lambda: session)
    return session


def test_login_closes_http_session_and_returns_authenticated_client(http, monkeypatch):
    monkeypatch.setattr(kite.pyotp, 'TOTP', lambda key: SimpleNamespace(now=lambda: '123456'))
    monkeypatch.setattr(kite, '_request_token', lambda *args: 'request-token')

    class Client:
        def __init__(self, api_key):
            self.api_key = api_key

        def generate_session(self, request_token, api_secret):
            assert request_token == 'request-token'
            return {'access_token': 'session-token'}

        def set_access_token(self, token):
            self.token = token

    monkeypatch.setattr(kite, 'KiteConnect', Client)
    client = kite.login()
    assert client.token == 'session-token'
    assert kite.login() is client
    assert kite.login(fresh=True) is not client
    assert http.closed


@pytest.mark.parametrize('body', [b'[]', b'null', b'bad json', b'{"status": "error", "message": "private-token"}'])
def test_bad_login_responses_are_sanitized_and_close_session(http, body):
    http.response = body
    with pytest.raises(RuntimeError) as error:
        kite.login()
    assert 'private-token' not in str(error.value)
    assert http.closed


def test_network_errors_suppress_private_url(http):
    def broken(*args, **kwargs):
        raise kite.requests.ConnectionError('https://example.invalid?request_token=private-token')
    http.get = broken
    with pytest.raises(RuntimeError) as error:
        kite.login()
    assert error.value.__suppress_context__ and 'private-token' not in str(error.value)
    assert http.closed


def test_redirect_token_is_read_without_opening_the_callback():
    class Session:
        def get(self, *args, **kwargs):
            pytest.fail('The callback URL must not be opened')
    assert kite._request_token(Session(), 'http://127.0.0.1:5000/?request_token=abc') == 'abc'
