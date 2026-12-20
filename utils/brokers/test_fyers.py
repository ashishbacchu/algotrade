"""Tests for utils/brokers/fyers.py live-feed message handling, without contacting Fyers.

Run: .venv/bin/python -m pytest utils -q
"""

import json
from datetime import date, timedelta

import pytest

from utils.brokers import fyers


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(fyers, 'FOLDER', tmp_path)
    monkeypatch.setattr(fyers, 'TOKEN_FILE', tmp_path / 'token.json')
    monkeypatch.setattr(fyers, '_client', None)
    monkeypatch.setattr(fyers, '_client_key', None)
    monkeypatch.setattr(fyers, '_socket_token', None)
    monkeypatch.setattr(fyers.requests.sessions.Session, 'request',
                        lambda *a, **k: pytest.fail('Tests must not contact Fyers'))


def test_depth_message_lists_levels_best_first():
    raw = {'type': 'dp', 'symbol': 'NSE:SBIN-EQ',
           **{f'bid_price{i}': 100 - i * 0.05 for i in range(1, 6)}, **{f'bid_size{i}': 10 * i for i in range(1, 6)},
           **{f'bid_order{i}': i for i in range(1, 6)}, **{f'ask_price{i}': 100 + i * 0.05 for i in range(1, 6)},
           **{f'ask_size{i}': 20 * i for i in range(1, 6)}, **{f'ask_order{i}': i for i in range(1, 6)}}
    msg = fyers.depth_message(raw)
    assert msg['symbol'] == 'NSE:SBIN-EQ'
    assert msg['bids'][0] == (99.95, 10, 1) and msg['asks'][4] == (100.25, 100, 5)
    assert len(msg['bids']) == len(msg['asks']) == fyers.DEPTH_LEVELS


def test_quote_message_keeps_what_strategies_use():
    raw = {'type': 'sf', 'symbol': 'NSE:SBIN26DECFUT', 'ltp': 1127.9, 'prev_close_price': 1141.5,
           'vol_traded_today': 8957250, 'tot_buy_qty': 150, 'tot_sell_qty': 100, 'OI': 1}
    assert fyers.quote_message(raw) == {'symbol': 'NSE:SBIN26DECFUT', 'ltp': 1127.9, 'prev_close': 1141.5,
                                        'volume': 8957250, 'total_buy_qty': 150, 'total_sell_qty': 100}


def test_live_feed_routes_messages_and_reports_errors(monkeypatch):
    from fyers_apiv3.FyersWebsocket import data_ws

    made = {}

    class FakeSocket:
        def __init__(self, **kwargs):
            made.update(kwargs)
            self.subscribed = []

        def connect(self):
            made['on_connect']()

        def subscribe(self, symbols, data_type):
            self.subscribed.append((data_type, symbols))

    monkeypatch.setattr(fyers, 'login', lambda fresh=False: None)
    monkeypatch.setattr(data_ws, 'FyersDataSocket', FakeSocket)
    depth, quotes, errors = [], [], []
    socket = fyers.live_feed(['A'], ['A', 'B'], depth.append, quotes.append, errors.append)
    assert socket.subscribed == [('DepthUpdate', ['A']), ('SymbolUpdate', ['A', 'B'])]
    made['on_message']({'type': 'dp', 'symbol': 'A'})
    made['on_message']({'type': 'sf', 'symbol': 'B', 'ltp': 1})
    made['on_message']({'type': 'msg', 'code': 51001, 'message': 'symbol limit'})
    made['on_message']({'type': 'sub', 's': 'ok'})  # an acknowledgement: ignored
    assert [m['symbol'] for m in depth] == ['A'] and [m['symbol'] for m in quotes] == ['B']
    assert errors == [{'type': 'msg', 'code': 51001, 'message': 'symbol limit'}]


@pytest.mark.parametrize('cache', [None, [], {}, {'date': date.today().isoformat(), 'client_id': 'test-100'},
    {'date': date.today().isoformat(), 'client_id': 'test-100', 'token': 2},
    {'date': date.today().isoformat(), 'client_id': 'other-100', 'token': 'old'},
])
def test_invalid_token_cache_is_replaced(monkeypatch, cache):
    fyers.TOKEN_FILE.write_text(json.dumps(cache))
    monkeypatch.setattr(fyers, 'load_env', lambda keys: {'FYERS_CLIENT_ID': 'test-100'})
    monkeypatch.setattr(fyers, '_new_token', lambda: 'new')
    monkeypatch.setattr(fyers, '_client_for', lambda client_id, token: (client_id, token))
    assert fyers.login() == ('test-100', 'new')
    assert fyers.TOKEN_FILE.stat().st_mode & 0o777 == 0o600


def test_client_reused_today_but_renewed_after_date_rollover(monkeypatch):
    today = [date(2026, 12, 14)]

    class Clock(date):
        @classmethod
        def today(cls):
            return today[0]

    tokens = iter(['one', 'two', 'three'])
    monkeypatch.setattr(fyers, 'date', Clock)
    monkeypatch.setattr(fyers, 'load_env', lambda keys: {'FYERS_CLIENT_ID': 'test-100'})
    monkeypatch.setattr(fyers, '_new_token', lambda: next(tokens))
    monkeypatch.setattr(fyers, '_client_for', lambda *args: object())
    first = fyers.login()
    assert fyers.login() is first
    today[0] += timedelta(days=1)
    second = fyers.login()
    assert second is not first and fyers._socket_token == 'test-100:two'
    assert fyers.login(fresh=True) is not second
    assert fyers._socket_token == 'test-100:three'


def test_login_errors_suppress_private_request_details():
    class Session:
        def post(self, *args, **kwargs):
            assert kwargs['allow_redirects'] is False
            raise fyers.requests.ConnectionError('private token in request')

    with pytest.raises(RuntimeError) as error:
        fyers._post(Session(), 'https://example.invalid', {}, 'PIN')
    assert error.value.__suppress_context__
    assert 'private token' not in str(error.value)


@pytest.mark.parametrize('segment', ['../outside', '*', 'NSE_FO/../../outside', ''])
def test_symbol_master_rejects_paths_and_globs(segment):
    with pytest.raises(ValueError, match='segment'):
        fyers.symbol_master(segment)
