"""Broker contract tests: fake SDK clients, never credentials or network calls."""

from datetime import date, datetime
from types import SimpleNamespace
import inspect

import pandas as pd
import pytest

from utils.brokers import api, dhan, fyers, kite


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Broker contract tests must not access credentials or the network')
    for broker in (kite, dhan, fyers):
        monkeypatch.setattr(broker, 'load_env', forbidden)
    monkeypatch.setattr(dhan.requests.sessions.Session, 'request', forbidden)
    monkeypatch.setattr(dhan, '_wait_turn', lambda: None)
    monkeypatch.setattr(fyers, '_wait_turn', lambda: None)
    monkeypatch.setattr(kite, '_wait_turn', lambda: None)


@pytest.mark.parametrize('name', api.BROKERS)
def test_selection_is_lazy_and_method_signatures_match(name):
    broker = api.get_broker(name)
    for method in ('login', 'holdings', 'symbol', 'quotes', 'candles', 'symbol_master', 'live_feed'):
        assert inspect.signature(getattr(broker, method)) == inspect.signature(getattr(fyers, method))
    api.require(broker, 'holdings', 'quotes', 'candles')


def test_unknown_brokers_and_unsupported_feeds_fail_without_login():
    with pytest.raises(ValueError, match='Unknown broker'):
        api.get_broker('utils.brokers.fyers')
    for broker in (kite, dhan):
        with pytest.raises(NotImplementedError, match='live_feed'):
            api.require(broker, 'live_feed')
        with pytest.raises(NotImplementedError):
            broker.live_feed([], [], None, None)
        with pytest.raises(NotImplementedError):
            broker.symbol_master('NSE_FO')


def test_holdings_share_schema_and_never_double_count_t1(monkeypatch):
    monkeypatch.setattr(kite, 'login', lambda: SimpleNamespace(holdings=lambda: [
        {'tradingsymbol': 'AAA', 'quantity': 2, 't1_quantity': 3, 'average_price': 90,
         'last_price': 110, 'close_price': 100}]))
    monkeypatch.setattr(dhan, 'login', lambda: SimpleNamespace(get_holdings=lambda: {
        'status': 'success', 'data': [{'tradingSymbol': 'AAA', 'totalQty': 5, 't1Qty': 3, 'avgCostPrice': 90}]}))
    monkeypatch.setattr(fyers, 'login', lambda: SimpleNamespace(holdings=lambda: {
        's': 'ok', 'holdings': [{'symbol': 'NSE:AAA-EQ', 'quantity': 5, 'costPrice': 90, 'ltp': 110}]}))
    rows = [b.holdings()[0] for b in (kite, dhan, fyers)]
    assert all(api.holding_quantity(h) == 5 and h.keys() == rows[0].keys() for h in rows)
    assert rows[0]['day_change_percentage'] == 10
    assert rows[1]['last_price'] is None  # no made-up valuation or extra paid quote call
    assert rows[2]['day_change'] is None


@pytest.mark.parametrize('broker,payload', [(kite, []), (dhan, {'status': 'success', 'data': []}),
                                          (fyers, {'s': 'ok', 'holdings': []})])
def test_empty_holdings(broker, payload, monkeypatch):
    monkeypatch.setattr(broker, 'login', lambda: SimpleNamespace(holdings=lambda: payload, get_holdings=lambda: payload))
    assert broker.holdings() == []


@pytest.mark.parametrize('broker', [kite, dhan, fyers])
def test_empty_quotes_do_not_log_in(broker, monkeypatch):
    monkeypatch.setattr(broker, 'login', lambda: pytest.fail('Empty quote request must not log in'))
    assert broker.quotes([]) == {}


def test_quote_normalization_and_symbol_conversion(monkeypatch):
    monkeypatch.setattr(kite, 'login', lambda: SimpleNamespace(quote=lambda names: {
        names[0]: {'last_price': 101, 'ohlc': {'close': 100}, 'volume': 500}}))
    monkeypatch.setattr(dhan, '_resolve', lambda name: ('123', 'NSE_EQ', 'EQUITY'))
    requests = []
    def quote_data(request):
        requests.append(request)
        return {'status': 'success', 'data': {'data': {'NSE_EQ': {'123': {
            'last_price': 101, 'ohlc': {'close': 100}, 'volume': 500}}}, 'status': 'success'}}
    monkeypatch.setattr(dhan, 'login', lambda: SimpleNamespace(quote_data=quote_data))
    for broker in (kite, dhan):
        name = broker.symbol('AAA')
        assert broker.quotes([name])[name] == {'lp': 101, 'prev_close_price': 100, 'volume': 500}
    assert requests == [{'NSE_EQ': [123]}]
    assert kite.symbol('NIFTY') == 'NSE:NIFTY 50'
    assert fyers.symbol('NIFTY') == 'NSE:NIFTY50-INDEX'
    assert dhan.symbol('AAA', 'BSE') == 'BSE:AAA'


def test_dhan_resolves_exact_exchange_and_rejects_ambiguous_symbols(monkeypatch):
    columns = ['SEM_EXM_EXCH_ID', 'SEM_INSTRUMENT_NAME', 'SEM_TRADING_SYMBOL', 'SEM_SMST_SECURITY_ID']
    master = pd.DataFrame([['NSE', 'EQUITY', 'AAA', '123'], ['BSE', 'EQUITY', 'AAA', '456'],
                           ['NSE', 'INDEX', 'NIFTY', '13']], columns=columns)
    monkeypatch.setattr(dhan, '_security_master', lambda day: master)
    assert dhan._resolve('BSE:AAA') == ('456', 'BSE_EQ', 'EQUITY')
    assert dhan._resolve('NSE:NIFTY') == ('13', 'IDX_I', 'INDEX')
    with pytest.raises(ValueError, match='uniquely'):
        dhan._resolve('NSE:UNKNOWN')
    master.loc[len(master)] = ['NSE', 'EQUITY', 'AAA', '789']
    with pytest.raises(ValueError, match='uniquely'):
        dhan._resolve('NSE:AAA')


def test_dhan_candles_chunk_dates_convert_ist_and_filter_end(monkeypatch):
    monkeypatch.setattr(dhan, '_resolve', lambda name: ('123', 'NSE_EQ', 'EQUITY'))
    calls = []
    def history(**kwargs):
        calls.append(kwargs)
        return {'status': 'success', 'data': {'timestamp': [1735790100],
                'open': [100], 'high': [102], 'low': [99], 'close': [101], 'volume': [500]}}
    monkeypatch.setattr(dhan, 'login', lambda: SimpleNamespace(intraday_minute_data=history))
    df = dhan.candles('NSE:AAA', '5', date(2025, 1, 1), date(2025, 5, 1))
    assert len(calls) == 2 and calls[0]['interval'] == 5
    assert calls[-1]['to_date'] == '2025-05-02'
    assert list(df.columns) == ['time', 'open', 'high', 'low', 'close', 'volume']
    assert len(df) == 1 and df['time'].dt.tz is None
    assert df.iloc[0]['time'] == pd.to_datetime(1735790100, unit='s', utc=True).tz_convert('Asia/Kolkata').tz_localize(None)


def test_kite_candles_resolve_token_and_normalize_empty_history(monkeypatch):
    monkeypatch.setattr(kite, '_instruments', lambda exchange, day: [{'tradingsymbol': 'AAA', 'instrument_token': 1}])
    calls = []
    def history(token, start, end, interval):
        calls.append((token, start, end, interval))
        return []
    monkeypatch.setattr(kite, 'login', lambda: SimpleNamespace(historical_data=history))
    df = kite.candles('NSE:AAA', '5', date(2025, 1, 1), date(2025, 4, 1))
    assert len(calls) == 2 and calls[0][0] == 1 and calls[0][3] == '5minute'
    assert calls[-1][2] == datetime(2025, 4, 1, 23, 59, 59)
    assert df.empty and list(df.columns) == ['time', 'open', 'high', 'low', 'close', 'volume']


def test_provider_errors_are_not_empty_successes(monkeypatch):
    monkeypatch.setattr(dhan, 'login', lambda: SimpleNamespace(get_holdings=lambda: {'status': 'failure'}))
    monkeypatch.setattr(fyers, 'login', lambda: SimpleNamespace(holdings=lambda: {'s': 'error'}))
    for broker in (dhan, fyers):
        with pytest.raises(RuntimeError, match='holdings'):
            broker.holdings()
