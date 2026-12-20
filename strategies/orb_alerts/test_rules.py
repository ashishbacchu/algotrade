"""Tests for the ORB rules, the backtest and the live alerts, on a hand-built breakout day.

The day: 20 flat days of history, then today's opening range 99.80-101.00 on 5x normal volume, a 09:30 close
above it, a steady climb that books half at the target, and the rest out at the 15:10 time exit.
Run: .venv/bin/python -m pytest strategies/orb_alerts -q
"""

import sys
from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

from strategies.orb_alerts import backtest as B
from strategies.orb_alerts import main as O
from strategies.orb_alerts import rules as R
from strategies.orb_alerts.indicators import atr, vwap
from utils.brokers import fyers
from utils.core import run
from utils.notifications import telegram

TODAY = date(2026, 12, 11)
BARS = 75  # 09:15 to 15:25


def at(day, k):
    return datetime.combine(day, time(9, 15)) + k * O.CANDLE


def day_bars(day, rows):
    return pd.DataFrame([{'time': at(day, k), 'open': o, 'high': h, 'low': lo, 'close': c, 'volume': v}
                         for k, (o, h, lo, c, v) in enumerate(rows)])


def history(price):
    days = [d.date() for d in pd.bdate_range(end=TODAY - timedelta(1), periods=20)]
    return [day_bars(d, [(price, price + 0.5, price - 0.5, price, 1000)] * BARS) for d in days]


def breakout_day(opening_volume=5000):
    rows = [(100, 101, 99.8, 100.5, opening_volume)] * 3  # the opening range, 09:15-09:30
    rows.append((100.5, 101.6, 100.4, 101.5, 3000))  # 09:30 closes above the range and VWAP
    for k in range(4, BARS):  # a steady climb from 101.60, 0.10 a candle
        o = 101.6 + 0.1 * (k - 4)
        rows.append((o, o + 0.3, o - 0.2, o + 0.1, 1000))
    return day_bars(TODAY, rows)


def stock(opening_volume=5000):
    return pd.concat(history(100) + [breakout_day(opening_volume)], ignore_index=True)


def nifty(rising=True):
    step = 1 if rising else -1
    today = day_bars(TODAY, [(20000 + step * k, 20001 + step * k + 1, 19999 + step * k - 1, 20000 + step * (k + 1), 0)
                             for k in range(BARS)])
    return pd.concat(history(20000) + [today], ignore_index=True)


def nifty_ok(df):
    today = df[df['time'].dt.date == TODAY]
    return dict(zip(today['time'], today['close'] > today['open'].iloc[0], strict=True))


def live(now, df=None, index=None):
    return R.day_trades('AAA', (stock() if df is None else df), nifty_ok(nifty() if index is None else index), now)


# ---------------------------------------------------------------- the rules, live

def test_relative_volume():
    assert R.relative_volume(stock(), TODAY) == 5.0
    assert R.relative_volume(stock(opening_volume=1000), TODAY) == 1.0


def test_a_breakout_enters_at_the_next_open_with_stop_target_and_size():
    [t] = live(at(TODAY, 77))
    df = stock().copy()
    df['atr'] = atr(df, O.ATR_BARS)
    signal = df[df['time'] == at(TODAY, 3)].index[0]
    assert t['entry_time'] == at(TODAY, 4) and t['entry'] == pytest.approx(101.6 * (1 + O.SLIPPAGE))
    assert t['stop'] == pytest.approx(max(99.8, t['entry'] - df['atr'].iloc[signal]))
    risk = t['entry'] - t['stop']
    assert t['target'] == pytest.approx(t['entry'] + O.TARGET_R * risk)
    assert t['qty'] == int(min(O.CAPITAL * O.RISK_PER_TRADE / risk, O.CAPITAL * O.MAX_POSITION / t['entry']))


def test_the_trade_books_half_at_target_and_the_rest_at_the_time_exit():
    [t] = live(at(TODAY, 77))
    assert [f[3] for f in t['fills']] == ['target', 'time exit']
    assert t['fills'][0][0] == t['qty'] // 2 and t['fills'][1][2] == datetime.combine(TODAY, O.TIME_EXIT)
    assert t['net'] is not None and t['net'] > 0


def test_mid_morning_the_trade_is_still_open():
    [t] = live(at(TODAY, 9))
    assert t['fills'] == [] and t['net'] is None


def test_no_trade_on_normal_volume_or_with_nifty_below_its_open():
    assert live(at(TODAY, 77), df=stock(opening_volume=1000)) == []
    assert live(at(TODAY, 77), index=nifty(rising=False)) == []


def test_alert_texts():
    [t] = live(at(TODAY, 77))
    kinds = R.events(t)
    assert [k for k, _ in kinds] == ['buy', 'target', 'exit']
    assert kinds[0][1].startswith('📈 BUY AAA (paper, no order placed) at 101.62 (09:35)')
    assert kinds[1][1].startswith('🎯 TARGET AAA: sold ')
    assert kinds[2][1].startswith('🔚 EXIT AAA (time exit): sold ') and kinds[2][1].endswith('after charges')
    assert R.summary([t], [], 'closed for the day').splitlines()[-1].startswith('Net ₹+')


def trade(day, entry_minute, net, exit_minute=None):
    entry = datetime.combine(day, time(10)) + timedelta(minutes=entry_minute)
    exit_time = None if net is None else datetime.combine(day, time(10)) + timedelta(minutes=exit_minute)
    return {'symbol': f'S{entry_minute}', 'day': day.isoformat(), 'entry_time': entry, 'exit_time': exit_time, 'net': net}


def test_daily_limits():
    four = [trade(TODAY, m, 100, m + 1) for m in range(4)]
    assert len(R.apply_daily_limits(four)) == O.MAX_TRADES_PER_DAY
    loss = -O.DAILY_LOSS_LIMIT * O.CAPITAL / 2
    losers = [trade(TODAY, 0, loss, 5), trade(TODAY, 1, loss, 6), trade(TODAY, 30, 100, 40)]
    assert [t['symbol'] for t in R.apply_daily_limits(losers)] == ['S0', 'S1'], 'no entries after the loss limit'
    open_losers = [trade(TODAY, 0, None), trade(TODAY, 1, None), trade(TODAY, 30, 100, 40)]
    assert len(R.apply_daily_limits(open_losers)) == 3, 'open trades are not losses yet'
    two_days = four + [trade(TODAY - timedelta(1), m, 100, m + 1) for m in range(4)]
    assert len(R.apply_daily_limits(two_days)) == 2 * O.MAX_TRADES_PER_DAY, 'each day has its own limits'


# ---------------------------------------------------------------- backtest

def test_the_backtest_takes_the_same_trade_as_the_live_alerts():
    [t] = live(at(TODAY, 77))
    [b] = B.simulate_symbol('AAA', stock(), B.nifty_above_open(nifty()))
    assert (b['day'], b['entry_time'], b['qty']) == (t['day'], t['entry_time'], t['qty'])
    assert (b['entry'], b['stop'], b['target'], b['net']) == tuple(round(t[k], 2) for k in ('entry', 'stop', 'target', 'net'))
    assert b['exit_reason'] == 'target, then time exit'


def test_a_backtest_trade_still_open_at_the_end_of_the_data_closes_there():
    df = stock()
    df = df[df['time'] <= at(TODAY, 30)]  # the data stops at 11:45
    [b] = B.simulate_symbol('AAA', df, B.nifty_above_open(nifty()))
    assert b['exit_reason'].endswith('end of data')


def test_live_replay_does_not_enter_on_a_future_candle():
    assert live(at(TODAY, 3) + timedelta(minutes=4)) == []
    assert len(live(at(TODAY, 4))) == 1


def test_missing_candles_cannot_move_entry_past_the_cutoff():
    df = stock()
    keep = (df['time'].dt.date < TODAY) | (df['time'] <= at(TODAY, 3)) | (df['time'].dt.time > O.LAST_ENTRY)
    partial = df[keep]
    assert live(at(TODAY, 77), df=partial) == []
    assert B.simulate_symbol('AAA', partial, B.nifty_above_open(nifty())) == []


# ---------------------------------------------------------------- the live loop, a whole fake day

@pytest.fixture
def fake_day(monkeypatch, tmp_path):
    """Run orb_alerts.main() offline from 09:00 to 15:15: fake clock, candles, Fyers login and Telegram."""
    clock, sent, starts = [at(TODAY, 0)], [], [datetime(2026, 12, 11, 9)]
    data = {'NSE:NIFTY50-INDEX': nifty(), 'NSE:AAA-EQ': stock()}

    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    class Today(date):
        @classmethod
        def today(cls):
            return TODAY

    class Sleep:
        time = staticmethod(lambda: 0.0)

        @staticmethod
        def sleep(seconds):
            clock[0] += timedelta(seconds=seconds)

    class RunClock(datetime):
        @classmethod
        def now(cls, tz=None):
            starts[0] += timedelta(seconds=1)  # every run gets its own start time
            return starts[0]

    def candles(symbol, resolution, start, end):
        df = data[symbol]
        return df[(df['time'].dt.date >= start) & (df['time'].dt.date <= end) & (df['time'] <= clock[0])].reset_index(drop=True)

    universe = tmp_path / 'universe.csv'
    universe.write_text('symbol\nAAA\n')
    monkeypatch.setattr(run, 'DATA', tmp_path / 'data')
    monkeypatch.setattr(run, 'datetime', RunClock)
    monkeypatch.setattr(sys, 'excepthook', sys.excepthook)
    monkeypatch.setattr(fyers, 'candles', candles)
    monkeypatch.setattr(fyers, 'login', lambda fresh=False: None)
    monkeypatch.setattr(telegram, 'send_message', sent.append)
    for name, value in [('datetime', Now), ('date', Today), ('time', Sleep), ('UNIVERSE', universe)]:
        monkeypatch.setattr(O, name, value)

    def day():
        clock[0], sent[:] = datetime.combine(TODAY, time(9)), []
        O.main()
        return list(sent)

    return day


def test_a_live_day_sends_each_step_once(fake_day):
    sent = fake_day()
    assert [m.split()[0] for m in sent] == ['✅', '📈', '🎯', '🔚', '📊']
    assert sent[-1].startswith('📊 ORB paper trades: closed for the day')
    again = fake_day()
    assert [m.split()[0] for m in again] == ['✅', '📊'], 'a restart the same day repeats no alert'
    assert len(run.query('orb_alerts', 'SELECT * FROM alerts')) == 3


def test_startup_telegram_failure_does_not_stop_the_orb_day(fake_day, monkeypatch):
    send = telegram.send_message

    def flaky(text):
        if text.startswith('✅'):
            raise RuntimeError('temporary outage')
        return send(text)

    monkeypatch.setattr(telegram, 'send_message', flaky)
    sent = fake_day()
    assert sent[-1].startswith('📊')
    assert len(run.query('orb_alerts', 'SELECT * FROM alerts')) == 3


def test_main_settings_drive_both_paper_alerts_and_backtest(monkeypatch):
    [original] = live(at(TODAY, 77))
    monkeypatch.setattr(O, 'CAPITAL', O.CAPITAL / 2)
    monkeypatch.setattr(O, 'TARGET_R', 3.0)
    [changed] = live(at(TODAY, 77))
    [backtest] = B.simulate_symbol('AAA', stock(), B.nifty_above_open(nifty()))
    assert changed['qty'] == original['qty'] // 2
    assert changed['target'] == pytest.approx(changed['entry'] + 3 * (changed['entry'] - changed['stop']))
    assert backtest['qty'] == changed['qty']
    assert backtest['net'] == round(changed['net'], 2)
    monkeypatch.setattr(O, 'LAST_ENTRY', time(9, 30))
    assert live(at(TODAY, 77)) == []
    assert B.simulate_symbol('AAA', stock(), B.nifty_above_open(nifty())) == []


@pytest.mark.parametrize('name', ['kite', 'dhan', 'fyers'])
def test_round_uses_only_the_selected_broker(name, monkeypatch):
    from utils.brokers.api import get_broker
    broker = get_broker(name)
    seen = []
    def candles(symbol, resolution, start, end):
        seen.append((symbol, resolution))
        return nifty() if symbol == broker.symbol(O.INDEX) else stock()
    monkeypatch.setattr(O, 'BROKER', name)
    monkeypatch.setattr(broker, 'candles', candles)
    taken, skipped, passed = O.run_round(['AAA'], None, TODAY - timedelta(days=45), at(TODAY, 77))
    assert len(taken) == 1 and not skipped and passed == {'AAA'}
    assert seen == [(broker.symbol(O.INDEX), O.RESOLUTION), (broker.symbol('AAA'), O.RESOLUTION)]
