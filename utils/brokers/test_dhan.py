"""Dhan login, offline: the network and .env are faked."""

import json
from datetime import datetime, timedelta

import pytest

from utils.brokers import dhan

ENV = {'DHAN_CLIENT_ID': '1000000001', 'DHAN_PIN': '9999', 'DHAN_TOTP_SECRET': 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP'}


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(dhan, 'FOLDER', tmp_path)
    monkeypatch.setattr(dhan, 'TOKEN_FILE', tmp_path / 'token.json')
    monkeypatch.setattr(dhan, 'load_env', lambda keys: ENV)
    monkeypatch.setattr(dhan, '_client', None)
    calls = []

    def post(url, timeout, params):
        calls.append(params)
        expiry = (datetime.now() + timedelta(hours=24)).isoformat()
        return FakeResponse({'accessToken': f'token{len(calls)}', 'expiryTime': expiry})

    monkeypatch.setattr(dhan.requests, 'post', post)
    return calls


def test_login_saves_the_token_privately_and_reuses_it(setup):
    assert dhan._token(fresh=False) == ('1000000001', 'token1')
    assert dhan.TOKEN_FILE.stat().st_mode & 0o777 == 0o600
    assert dhan._token(fresh=False) == ('1000000001', 'token1')  # reused, no second login
    assert len(setup) == 1
    assert setup[0]['pin'] == '9999' and len(setup[0]['totp']) == 6


def test_a_token_about_to_expire_is_replaced(setup):
    soon = (datetime.now() + timedelta(minutes=5)).isoformat()
    dhan.TOKEN_FILE.write_text(json.dumps({'client_id': '1000000001', 'token': 'old', 'expiry': soon}))
    assert dhan._token(fresh=False)[1] == 'token1'


def test_fresh_and_another_client_id_force_a_new_token(setup):
    later = (datetime.now() + timedelta(hours=20)).isoformat()
    dhan.TOKEN_FILE.write_text(json.dumps({'client_id': 'someone-else', 'token': 'old', 'expiry': later}))
    assert dhan._token(fresh=False)[1] == 'token1'
    assert dhan._token(fresh=True)[1] == 'token2'


def test_login_returns_one_client(setup):
    client = dhan.login()
    assert dhan.login() is client and len(setup) == 1


def test_failed_login_names_the_reason_but_not_the_pin(setup, monkeypatch):
    monkeypatch.setattr(dhan.requests, 'post', lambda url, timeout, params: FakeResponse({'errorMessage': 'Invalid TOTP'}, 400))
    with pytest.raises(RuntimeError, match='Invalid TOTP') as error:
        dhan._token(fresh=True)
    assert '9999' not in str(error.value)

    def unreachable(url, timeout, params):
        raise dhan.requests.ConnectionError(f'cannot reach {url}?pin=9999')

    monkeypatch.setattr(dhan.requests, 'post', unreachable)
    with pytest.raises(RuntimeError) as error:
        dhan._token(fresh=True)
    assert '9999' not in str(error.value) and 'ConnectionError' in str(error.value)
