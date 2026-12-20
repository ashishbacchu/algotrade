"""Dhan login and profile tests, offline: the network and .env are faked."""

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
    monkeypatch.setattr(
        dhan.requests.sessions.Session,
        'request',
        lambda *args, **kwargs: pytest.fail('Tests must not contact Dhan'),
    )
    calls = []

    def post(url, timeout, params, allow_redirects):
        assert allow_redirects is False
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


def test_failed_login_does_not_expose_the_response_or_pin(setup, monkeypatch):
    monkeypatch.setattr(dhan.requests, 'post', lambda *args, **kwargs: FakeResponse({'errorMessage': 'pin=9999'}, 400))
    with pytest.raises(RuntimeError, match='HTTP 400') as error:
        dhan._token(fresh=True)
    assert '9999' not in str(error.value)

    def unreachable(url, timeout, params, allow_redirects):
        raise dhan.requests.ConnectionError(f'cannot reach {url}?pin=9999')

    monkeypatch.setattr(dhan.requests, 'post', unreachable)
    with pytest.raises(RuntimeError) as error:
        dhan._token(fresh=True)
    assert '9999' not in str(error.value) and 'ConnectionError' in str(error.value)


def test_profile_returns_dhans_answer(setup, monkeypatch):
    answer = {'dhanClientId': '1000000001', 'dataPlan': 'Active', 'activeSegment': 'E, D'}
    calls = []

    def get(url, *, timeout, allow_redirects, headers):
        calls.append((url, timeout, allow_redirects, headers))
        return FakeResponse(answer)

    monkeypatch.setattr(dhan.requests, 'get', get)
    assert dhan.profile() == answer
    assert calls == [(dhan.PROFILE_URL, 15, False, {
        'dhanClientId': '1000000001', 'access-token': 'token1',
    })]
    assert len(setup) == 1


@pytest.mark.parametrize('status', [401, 403])
def test_profile_explains_a_rejected_token(setup, monkeypatch, status):
    monkeypatch.setattr(dhan.requests, 'get', lambda *args, **kwargs: FakeResponse({'private': 'do-not-log'}, status))
    with pytest.raises(RuntimeError, match=r'profile\(fresh=True\)'):
        dhan.profile()


@pytest.mark.parametrize('data', [None, [], {}, {'dhanClientId': ''}, {'dhanClientId': 'wrong-account'}])
def test_profile_rejects_malformed_or_wrong_account_responses(setup, monkeypatch, data):
    monkeypatch.setattr(dhan.requests, 'get', lambda *args, **kwargs: FakeResponse(data))
    with pytest.raises(RuntimeError, match='invalid account profile'):
        dhan.profile()


@pytest.mark.parametrize('status', [302, 500])
def test_profile_does_not_expose_error_body(setup, monkeypatch, status):
    monkeypatch.setattr(dhan.requests, 'get', lambda *args, **kwargs: FakeResponse({'private': 'do-not-log'}, status))
    with pytest.raises(RuntimeError, match=f'HTTP {status}') as error:
        dhan.profile()
    assert 'do-not-log' not in str(error.value)


def test_profile_handles_invalid_json_without_exposing_it(setup, monkeypatch):
    class InvalidJSON(FakeResponse):
        def json(self):
            raise ValueError('private response content')
    monkeypatch.setattr(dhan.requests, 'get', lambda *args, **kwargs: InvalidJSON(None))
    with pytest.raises(RuntimeError, match='invalid JSON') as error:
        dhan.profile()
    assert 'private response' not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize('exception', [dhan.requests.Timeout, dhan.requests.ConnectionError])
def test_profile_handles_network_errors_without_exposing_details(setup, monkeypatch, exception):
    def get(*args, **kwargs):
        raise exception('private request content')
    monkeypatch.setattr(dhan.requests, 'get', get)
    with pytest.raises(RuntimeError, match='network error or timeout') as error:
        dhan.profile()
    assert 'private request' not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize('cache', [None, [], {}, {'expiry': None},
    {'client_id': ENV['DHAN_CLIENT_ID'], 'expiry': 'not-a-date', 'token': 'old'},
    {'client_id': ENV['DHAN_CLIENT_ID'], 'expiry': '2099-01-01T00:00:00'},
    {'client_id': ENV['DHAN_CLIENT_ID'], 'expiry': '2099-01-01T00:00:00', 'token': 42},
])
def test_invalid_cache_renews_instead_of_crashing(setup, cache):
    dhan.TOKEN_FILE.write_text(json.dumps(cache))
    assert dhan._token(False)[1] == 'token1'


def test_timezone_aware_cached_expiry_is_supported(setup):
    dhan.TOKEN_FILE.write_text(json.dumps({
        'client_id': ENV['DHAN_CLIENT_ID'], 'token': 'cached', 'expiry': '2099-01-01T00:00:00+05:30',
    }))
    assert dhan._token(False)[1] == 'cached'
    assert setup == []


def test_cached_client_is_replaced_when_its_token_expires(setup):
    first = dhan.login()
    dhan.TOKEN_FILE.write_text(json.dumps({
        'client_id': ENV['DHAN_CLIENT_ID'], 'token': 'token1', 'expiry': '2000-01-01T00:00:00',
    }))
    assert dhan.login() is not first
    assert len(setup) == 2


def test_profile_force_refresh_is_used_by_next_login(setup, monkeypatch):
    first = dhan.login()
    monkeypatch.setattr(dhan.requests, 'get', lambda *args, **kwargs: FakeResponse({'dhanClientId': ENV['DHAN_CLIENT_ID']}))
    dhan.profile(fresh=True)
    assert dhan.login() is not first
    assert len(setup) == 2


@pytest.mark.parametrize('body', [None, [], {'accessToken': 12}, {'accessToken': 'x', 'expiryTime': 'bad'},
                                {'accessToken': 'x', 'expiryTime': '2000-01-01T00:00:00'}])
def test_invalid_token_responses_are_not_cached(setup, monkeypatch, body):
    monkeypatch.setattr(dhan.requests, 'post', lambda *args, **kwargs: FakeResponse(body))
    with pytest.raises(RuntimeError, match='Dhan login failed'):
        dhan.login()
    assert not dhan.TOKEN_FILE.exists()
