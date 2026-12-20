"""Tests for price alerts: the watchlist, the alert rules and texts, and whole fake trading days.

Run: .venv/bin/python -m pytest strategies/price_alerts -q
"""

import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta

import pytest

from strategies.price_alerts import alerts as A
from strategies.price_alerts import main as P
from strategies.price_alerts import watchlist as W
from utils.core import run
from utils.notifications import telegram

HEADER = 'symbol,term,entry,target,stop_loss\n'
STOCK = {'symbol': 'AAA', 'term': 'short', 'entry': 100, 'target': 110, 'stop_loss': 90}


@pytest.mark.parametrize('name', ['kite', 'dhan', 'fyers'])
def test_broker_setting_selects_price_and_holdings(name, monkeypatch):
    from utils.brokers.api import get_broker
    broker = get_broker(name)
    seen = []
    monkeypatch.setattr(P, 'BROKER', name)
    monkeypatch.setattr(P, 'PRICE_SOURCE', 'broker')
    def quotes(names):
        seen.extend(names)
        return {names[0]: {'lp': 123}}
    monkeypatch.setattr(broker, 'quotes', quotes)
    monkeypatch.setattr(broker, 'holdings', lambda: [])
    monkeypatch.setattr(P, 'try_record', lambda *args: True)
    assert P.get_price('AAA') == 123
    assert seen == [broker.symbol('AAA', exchange=P.EXCHANGE)]
    assert P.holdings_section('test') == 'No holdings'


def test_missing_holdings_prices_are_not_reported_as_zero():
    from utils.brokers.api import _holding
    text = A.holdings_summary([_holding('AAA', 5, 100)])
    assert 'valuation unavailable' in text and 'live price unavailable' in text
    assert 'P&L' not in text


def csv_file(tmp_path, rows):
    path = tmp_path / 'watchlist.csv'
    path.write_text(HEADER + rows)
    return path


# ---------------------------------------------------------------- watchlist

def test_the_real_watchlist_loads():
    assert W.load_watchlist(P.WATCHLIST), 'watchlist.csv, which the server watches, must load'


def test_watchlist_reads_rows_and_skips_paused_and_blank_ones(tmp_path):
    path = csv_file(tmp_path, 'aaa,short,100,110.5,90\n#BBB,long,1,2,0\n\nCCC,long,50,,45\n')
    assert W.load_watchlist(path) == [
        {'symbol': 'AAA', 'term': 'short', 'entry': 100, 'target': 110.5, 'stop_loss': 90},
        {'symbol': 'CCC', 'term': 'long', 'entry': 50, 'target': None, 'stop_loss': 45},
    ]


@pytest.mark.parametrize('row, error', [
    ('AAA,medium,100,110,90', "term must be 'short' or 'long'"),
    ('AAA,short,abc,110,90', 'must be finite positive numbers'),
    ('AAA,short,0,110,90', 'must be finite positive numbers'),
    ('AAA,short,nan,110,90', 'must be finite positive numbers'),
    ('AAA,short,100,inf,90', 'must be finite positive numbers'),
    ('AAA,short,100,110,-1', 'must be finite positive numbers'),
    ('AAA,short,100,,', 'fill in a target, a stop_loss, or both'),
    ('AAA,short,100,90,95', 'stop_loss 95 must be below target 90'),
])
def test_watchlist_errors_name_the_line(tmp_path, row, error):
    with pytest.raises(ValueError) as e:
        W.load_watchlist(csv_file(tmp_path, row + '\n'))
    assert str(e.value).startswith('line 2 (AAA): ') and error in str(e.value)


def test_watchlist_needs_every_column(tmp_path):
    path = tmp_path / 'w.csv'
    path.write_text('symbol,term,entry\nAAA,short,100\n')
    with pytest.raises(ValueError, match='missing columns: target, stop_loss'):
        W.load_watchlist(path)


# ---------------------------------------------------------------- levels and texts

def test_levels_hit_and_alert_once():
    assert A.is_hit('target', 110, 110) and not A.is_hit('target', 110, 109.99)
    assert A.is_hit('stop_loss', 90, 90) and not A.is_hit('stop_loss', 90, 90.01)
    done = {A.level_key('AAA', 'target', 110)}
    assert A.open_levels(STOCK, done) == [('stop_loss', 90)]
    assert A.level_key('AAA', 'target', 110) == A.level_key('AAA', 'target', 110.0), 'the same level, written either way'
    assert A.open_levels({**STOCK, 'target': 115}, done) == [('target', 115), ('stop_loss', 90)], 'a changed level is new'


def test_alert_messages():
    assert A.alert_message(STOCK, 'target', 111, set()) == (
        '🎯 TARGET HIT: AAA (short-term) at 111.00 (target 110, +11.00% from entry 100). Still watching stop loss 90.')
    done = {A.level_key('AAA', 'target', 110)}
    assert A.alert_message(STOCK, 'stop_loss', 89.5, done) == (
        '🛑 STOP LOSS HIT: AAA (short-term) at 89.50 (stop loss 90, -10.50% from entry 100)')
    assert A.alert_line(STOCK, 'target', 110, 111).startswith('🎯 AAA target 110 hit at 111.00 (')


def test_watch_lines():
    assert A.watch_line(STOCK, 105, set()) == 'AAA 105.00 (+5.0% from entry) · target 110 (+4.8%) · SL 90 (-14.3%)'
    assert A.watch_line(STOCK, 105, {A.level_key('AAA', 'target', 110)}) == (
        'AAA 105.00 (+5.0% from entry) · target 110 ✓ · SL 90 (-14.3%)')
    assert A.watch_line(STOCK, None, set()) == 'AAA: no price today · target 110 · SL 90'


def test_rupees_use_indian_grouping():
    assert A.rupees(1536539) == '₹15,36,539'
    assert A.rupees(-1536539.4) == '-₹15,36,539'
    assert A.rupees(999) == '₹999'
    assert A.rupees(0, sign=True) == '+₹0'


HOLDINGS = [
    {'tradingsymbol': 'TCS', 'quantity': 10, 'average_price': 3400.0, 'last_price': 3500.5, 'close_price': 3450.0,
     'day_change': 50.5, 'day_change_percentage': 1.46},
    {'tradingsymbol': 'INFY', 'quantity': 0, 't1_quantity': 5, 'average_price': 1500.0, 'last_price': 1450.25,
     'close_price': 1460.0, 'day_change': -9.75, 'day_change_percentage': -0.67},
    {'tradingsymbol': 'SOLD', 'quantity': 0, 'average_price': 10.0, 'last_price': 11.0, 'close_price': 11.0,
     'day_change': 0, 'day_change_percentage': 0},
]


def test_holdings_summary():
    assert A.holdings_summary(HOLDINGS) == '\n'.join([
        'Invested ₹41,500 · Value ₹42,256',
        'P&L +₹756 (+1.8%) · Today +₹456',
        'INFY ×5  1,450.25  P&L -3.3%  today -0.7%',
        'TCS ×10  3,500.50  P&L +3.0%  today +1.5%',
    ])
    assert A.holdings_summary([]) == 'No holdings'


def test_day_summary_fits_one_telegram_message():
    watchlist = [{**STOCK, 'symbol': f'S{n}'} for n in range(200)]
    text = A.day_summary('closed for the day', watchlist, [], set(), {}, 'No holdings')
    assert text.startswith('📊 Price alerts: closed for the day (')
    assert len(text) == telegram.MAX_LENGTH and text.endswith('…')


# ---------------------------------------------------------------- whole fake days

class FakeKite:
    def holdings(self):
        return HOLDINGS


@pytest.fixture
def fake_world(monkeypatch, tmp_path):
    """Run price_alerts.main() offline: a temporary data/ folder, fake Telegram, prices, Kite and clock."""
    sent = []
    clock = [datetime(2026, 12, 14, 9, 10)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            clock[0] += timedelta(seconds=1)  # every run gets its own start time, so its own .log and .db
            return clock[0]

    monkeypatch.setattr(run, 'DATA', tmp_path / 'data')
    monkeypatch.setattr(run, 'datetime', Clock)
    monkeypatch.setattr(sys, 'excepthook', sys.excepthook)  # start_run() replaces it; restore it after the test
    monkeypatch.setattr(telegram, 'send_message', sent.append)
    from utils.brokers import kite
    monkeypatch.setattr(kite, 'holdings', lambda: FakeKite().holdings())
    monkeypatch.setattr(P, 'CHECK_EVERY', 0)
    monkeypatch.setattr(P, 'WATCHLIST', csv_file(tmp_path, 'AAA,short,100,110,90\nBBB,long,200,210,\n#CCC,short,1,2,0\n'))

    def day(prices, rounds=3):
        sent.clear()
        served, ticks = defaultdict(int), [2 * rounds - 1]

        def get_price(symbol):
            served[symbol] += 1
            return prices[symbol][min(served[symbol], len(prices[symbol])) - 1]

        def seconds_to_close():  # called twice a round
            ticks[0] -= 1
            return ticks[0] + 0.5

        monkeypatch.setattr(P, 'get_price', get_price)
        monkeypatch.setattr(P, 'seconds_to_close', seconds_to_close)
        P.main()
        return list(sent)

    return day


def test_a_day_alerts_each_level_once_and_ends_with_a_summary(fake_world):
    sent = fake_world({'AAA': [105, 111, 112], 'BBB': [205, 215, 216]})
    assert sent[0] == '✅ Price alerts started'
    assert [m.split(':')[0] for m in sent[1:3]] == ['🎯 TARGET HIT', '🎯 TARGET HIT']
    assert 'Still watching stop loss 90' in next(m for m in sent if 'HIT: AAA' in m)
    summary = sent[-1]
    assert summary.startswith('📊 Price alerts: closed for the day')
    assert 'AAA 112.00 (+12.0% from entry) · target 110 ✓ · SL 90' in summary
    assert 'Done, every level has alerted' in summary
    assert 'BBB 215.00 (+7.5% from entry) · target 210 ✓' in summary, 'a done stock is no longer checked'
    assert 'TCS ×10' in summary


def test_alerts_are_remembered_across_runs_and_files_mirror_the_strategy(fake_world, tmp_path):
    fake_world({'AAA': [111], 'BBB': [215]})
    second = fake_world({'AAA': [111, 89], 'BBB': [215]})
    hits = [m for m in second if 'HIT:' in m]
    assert hits == ['🛑 STOP LOSS HIT: AAA (short-term) at 89.00 (stop loss 90, -11.00% from entry 100)'], 'only the new level'

    folder = tmp_path / 'data' / 'price_alerts'
    logs, dbs = sorted(folder.glob('*.log')), sorted(folder.glob('*.db'))
    assert len(logs) == 2 and [p.stem for p in logs] == [p.stem for p in dbs], 'one .log and one .db per run'
    tables = {r[0] for r in sqlite3.connect(dbs[0]).execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {'runs', 'prices', 'alerts', 'holdings'}


def test_a_telegram_failure_retries_the_alert_next_round(fake_world, monkeypatch):
    failures = [1]

    def flaky(text):
        if 'HIT:' in text and failures[0]:
            failures[0] -= 1
            raise RuntimeError('Telegram sendMessage failed: Timeout')

    monkeypatch.setattr(telegram, 'send_message', flaky)
    fake_world({'AAA': [111], 'BBB': [205]})
    assert failures == [0]
    assert len(run.query('price_alerts', 'SELECT * FROM alerts')) == 1, 'sent on the second try, saved once'


def test_startup_telegram_failure_does_not_stop_price_monitoring(fake_world, monkeypatch):
    send = telegram.send_message

    def flaky(text):
        if text.startswith('✅'):
            raise RuntimeError('temporary outage')
        return send(text)

    monkeypatch.setattr(telegram, 'send_message', flaky)
    sent = fake_world({'AAA': [111], 'BBB': [205]})
    assert sent[-1].startswith('📊')
    assert len(run.query('price_alerts', 'SELECT * FROM alerts')) == 1
