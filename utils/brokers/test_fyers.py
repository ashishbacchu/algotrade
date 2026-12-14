"""Tests for utils/brokers/fyers.py live-feed message handling, without contacting Fyers.

Run: .venv/bin/python -m pytest utils -q
"""

from utils.brokers import fyers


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
