"""Tests for the watch list, the option choice, and a whole offline trading day of the paper strategy.

The day: stock AAA's share and futures books both fill with large bids, minute after minute, with a small dip every
7th minute; its futures book holds 1.5x more buyers than sellers; cash volume runs fast; NIFTY futures show large
bids all morning. By the PDF's rules that is BULLISH pressure, a contrarian SELL, so a paper put, which exits when
the future falls 1.3%.
Run: .venv/bin/python -m pytest strategies/contrarian_liquidity_options_strategy -q
"""

from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

from strategies.contrarian_liquidity_options_strategy import main as main
from strategies.contrarian_liquidity_options_strategy import trades, universe

TODAY = date(2026, 12, 14)  # a Monday


def test_main_parameters_drive_detection_and_barriers(monkeypatch):
    from strategies.contrarian_liquidity_options_strategy import detection
    before = detection.futures_barriers(100, detection.BUY)
    monkeypatch.setitem(main.PARAMS, 'futures_target', 0.05)
    monkeypatch.setitem(main.PARAMS, 'futures_stop', 0.02)
    assert detection.futures_barriers(100, detection.BUY) == (105, 98)
    assert before != (105, 98)
    monkeypatch.setattr(main, 'DECISION_END', time(10, 0))
    assert main.rule_parameters()['decision_end'] == time(10, 0)


@pytest.mark.parametrize('name', ['kite', 'dhan'])
def test_unsupported_broker_fails_before_fetching_or_login(name, monkeypatch):
    from utils.brokers.api import get_broker
    broker = get_broker(name)
    monkeypatch.setattr(main, 'BROKER', name)
    monkeypatch.setattr(broker, 'login', lambda: pytest.fail('Must validate before login'))
    with pytest.raises(NotImplementedError, match='live_feed'):
        main.build_session('test', TODAY)
DEC, JAN = date(2026, 12, 29), date(2027, 1, 25)


def epoch(day):
    return int(datetime.combine(day, time(15, 30)).timestamp())


def master():
    rows = []
    for stock, lot in (('AAA', 500), ('BBB', 900), ('TCS', 175), ('CCC', 1000)):
        for expiry in (DEC, JAN):
            rows.append({'instrument_type': 13, 'underlying': stock, 'symbol': f'NSE:{stock}{expiry:%y%b}FUT'.upper(),
                         'expiry': epoch(expiry), 'lot_size': lot, 'strike': -1.0, 'option_type': 'XX'})
    for expiry in (DEC, JAN):
        rows.append({'instrument_type': 11, 'underlying': 'NIFTY', 'symbol': f'NSE:NIFTY{expiry:%y%b}FUT'.upper(),
                     'expiry': epoch(expiry), 'lot_size': 65, 'strike': -1.0, 'option_type': 'XX'})
        for strike in range(1200, 1310, 10):
            for opt in ('CE', 'PE'):
                rows.append({'instrument_type': 15, 'underlying': 'AAA', 'symbol': f'NSE:AAA{expiry:%y%b}{strike}{opt}'.upper(),
                             'expiry': epoch(expiry), 'lot_size': 500, 'strike': float(strike), 'option_type': opt})
    return pd.DataFrame(rows)


def test_the_watch_list_ranks_by_traded_value_and_skips_excluded_sectors():
    traded = {'NSE:AAA26DECFUT': 3e9, 'NSE:BBB26DECFUT': 2e9, 'NSE:TCS26DECFUT': 9e9, 'NSE:CCC26DECFUT': 1e9}
    watch = universe.pick_universe(master(), TODAY, {'TCS'}, size=2, traded_value=traded)
    assert [s['stock'] for s in watch] == ['AAA', 'BBB']
    assert watch[0] == {'stock': 'AAA', 'spot': 'NSE:AAA-EQ', 'fut': 'NSE:AAA26DECFUT', 'lot': 500, 'fut_expiry': DEC}
    assert universe.index_future(master(), TODAY) == 'NSE:NIFTY26DECFUT'
    assert universe.fits(200, 100) == 49, 'two symbols a stock plus NIFTY futures in 100'
    assert 'TCS' in universe.load_excluded() and 'MARUTI' in universe.load_excluded()


def test_option_choice():
    put = trades.choose_option(master(), 'AAA', 'SELL', 1244.0, TODAY)
    assert (put['type'], put['strike'], put['expiry'], put['symbol'], put['otm_strike']) == ('PE', 1240.0, DEC, 'NSE:AAA26DEC1240PE', 1230.0)
    call = trades.choose_option(master(), 'AAA', 'BUY', 1244.0, date(2026, 12, 27))
    assert (call['type'], call['expiry']) == ('CE', JAN), 'expiry 2 days away: roll to the next one'


def test_expiry_exit_day_skips_weekends():
    assert trades.last_trading_day_before(date(2026, 12, 28), trades.is_trading_day) == date(2026, 12, 25)


# ---------------------------------------------------------------- a whole day

SPOT, FUT, NIFTY = 'NSE:AAA-EQ', 'NSE:AAA26DECFUT', 'NSE:NIFTY26DECFUT'
OPTION = 'NSE:AAA26DEC1240PE'


def depth(symbol, large_side, size):
    big, small = (100.0, size, 4), (100.5, 100 + size % 7, 1)
    pad = [(0, 0, 0)] * 4
    bids, asks = ([big], [small]) if large_side == 'b' else ([small], [big])
    return {'symbol': symbol, 'bids': bids + pad, 'asks': asks + pad}


@pytest.fixture
def day():
    saved, sent = {}, []
    prices = {OPTION: 25.65}
    session = main.Session(
        universe=[{'stock': 'AAA', 'spot': SPOT, 'fut': FUT, 'lot': 500, 'fut_expiry': DEC}], index_symbol=NIFTY,
        master=master(), large_size={(s, v, side): 1000 for s, v in (('AAA', 'spot'), ('AAA', 'fut'), ('NIFTY', 'fut'))
                                     for side in ('b', 'a')},
        mean_volume={'AAA': 1_000_000}, excluded=set(), positions=[], picked_today=False, today=TODAY,
        save=lambda table, rows: saved.setdefault(table, []).extend([rows] if isinstance(rows, dict) else rows),
        send=sent.append, last_price=prices.get,
    )
    return session, saved, sent, prices


def play_morning(session, until=time(10, 20), fut_ltp=1248.6):
    """Minute by minute from 09:16: one depth snapshot per book, quotes, then the minute's tick."""
    minute = datetime.combine(TODAY, time(9, 16))
    while minute.time() <= until:
        k = int((minute - datetime.combine(TODAY, time(9, 16))).total_seconds() // 60)
        now = minute + timedelta(seconds=20)
        side = 'a' if k % 7 == 3 else 'b'  # a small dip every 7th minute
        session.on_depth(depth(SPOT, side, 5000 + k), now)
        session.on_depth(depth(FUT, side, 6000 + k), now)
        session.on_depth(depth(NIFTY, 'b', 9000 + k), now)
        m = (minute - datetime.combine(TODAY, time(9, 15))).total_seconds() / 60
        session.on_quote({'symbol': SPOT, 'ltp': 1244.0, 'prev_close': 1222.0, 'volume': int(12_000 * m)}, now)
        session.on_quote({'symbol': FUT, 'ltp': fut_ltp, 'total_buy_qty': 150_000, 'total_sell_qty': 100_000}, now)
        session.on_quote({'symbol': NIFTY, 'ltp': 26_000, 'total_buy_qty': 1, 'total_sell_qty': 1}, now)
        session.tick(minute + timedelta(seconds=40))
        minute += timedelta(minutes=1)


def test_a_day_with_bid_accumulation_buys_a_paper_put_and_exits_at_the_futures_target(day):
    session, saved, sent, prices = day
    play_morning(session)
    [record] = saved['records']
    assert (record['pressure'], record['direction'], record['nsn'], record['why_not']) == ('BULLISH', 'SELL', 'SELL', None)
    assert record['strength'] >= 72
    [position] = saved['positions']
    assert (position['option'], position['entry_premium'], position['entry_future']) == (OPTION, 25.65, 1248.6)
    assert position['target'] == round(1248.6 * (1 - 0.013), 2) and position['stop'] == round(1248.6 * 1.021, 2)
    assert sent[0].startswith('📉 PAPER BUY AAA 1240 PE (expiry 29 Dec) at ₹25.65 × 500 = ₹12,825. Paper only')

    prices[OPTION] = 34.25
    session.on_quote({'symbol': FUT, 'ltp': 1240.0}, datetime.combine(TODAY, time(11, 30)))
    assert len(sent) == 1, 'not at the target yet'
    session.on_quote({'symbol': FUT, 'ltp': 1232.0}, datetime.combine(TODAY, time(13, 47)))
    assert sent[1] == ('🎯 PAPER EXIT AAA 1240 PE: future hit the target at ₹1,232.00. '
                       'Premium ₹34.25 (paid ₹25.65): ₹+4,300 per lot (+33.5%).')
    assert saved['exits'][0]['reason'] == 'target' and session.positions == {}
    for table in ('large_orders', 'book', 'volume', 'size_hist'):
        assert saved[table], f'{table} recorded'


def test_only_one_pick_a_day_and_none_without_thresholds(day):
    session, saved, sent, _ = day
    session.picked = True
    play_morning(session)
    assert saved['records'] and 'positions' not in saved and sent == []

    learning = main.Session(
        universe=session.universe, index_symbol=NIFTY, master=master(), large_size={}, mean_volume={'AAA': 1e6},
        excluded=set(), positions=[], picked_today=False, today=TODAY, save=lambda t, r: None, send=sent.append,
        last_price=lambda s: 1.0,
    )
    play_morning(learning)
    assert sent == [] and learning.formed == 0, 'recording only until large-order sizes are known'


def test_a_quiet_futures_book_means_no_trade(day):
    session, saved, sent, _ = day
    session.recorder.on_quote = lambda msg, now: None  # no book ratios, no volume, no quotes at all
    play_morning(session)
    assert 'positions' not in saved and sent == []


def test_feed_check_records_data_without_creating_trades(day):
    session, saved, sent, _ = day
    session.paper_trading = False
    play_morning(session)
    assert saved['large_orders'] and saved['book'] and saved['volume']
    assert 'records' not in saved and 'positions' not in saved
    assert not session.consumed and sent == []


def test_feed_check_does_not_close_existing_positions(day):
    session, saved, sent, _ = day
    play_morning(session)
    assert session.positions
    session.paper_trading = False
    session.on_quote({'symbol': FUT, 'ltp': 1200.0}, datetime.combine(TODAY, time(13)))
    session.tick(datetime(2026, 12, 28, 15, 15))
    session.universe = []  # would force REST exit polling in a trading session
    session.poll_exits(datetime(2026, 12, 28, 15, 16))
    assert session.positions and 'exits' not in saved and len(sent) == 1


def test_an_open_trade_closes_before_expiry(day):
    session, saved, sent, prices = day
    play_morning(session)
    prices[OPTION] = 20.0
    session.tick(datetime(2026, 12, 24, 10, 0))
    assert sent[-1].startswith('📉 PAPER BUY'), 'no warning yet'
    session.tick(datetime(2026, 12, 25, 10, 0))  # Friday: the trading day before the exit day (Monday 28th)
    assert sent[-1].startswith('⏰ AAA 1240 PE expires 2026-12-29 and is still open'), 'warning the trading day before'
    session.tick(datetime(2026, 12, 28, 15, 15))
    assert sent[-1].startswith('⏰ PAPER EXIT AAA 1240 PE: last trading day before expiry. Premium ₹20.00')


def test_thresholds_use_earlier_sessions_only(monkeypatch, tmp_path):
    from strategies.contrarian_liquidity_options_strategy import recorder
    from utils.core import run

    monkeypatch.setattr(run, 'DATA', tmp_path / 'data')
    rows = lambda day, size, n: [{'day': day, 'stock': 'AAA', 'venue': 'fut', 'side': 'b',
                                  'bucket': recorder.bucket(size), 'count': n}]
    run.record(main.STRATEGY, '2026-12-11_09-05-00', 'size_hist', rows('2026-12-11', 100, 200_000))
    run.record(main.STRATEGY, '2026-12-14_09-05-00', 'size_hist', rows('2026-12-14', 10**6, 10**6))  # today: ignored
    sizes = main.large_order_sizes(TODAY)
    assert list(sizes) == [('AAA', 'fut', 'b')] and sizes[('AAA', 'fut', 'b')] < 200
