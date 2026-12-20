"""Opening Range Breakout (ORB) alerts, selected-broker data, paper only: no orders are ever placed.

Control this strategy here: BROKER and all settings below drive both this loop and backtest.py.
Entry: after OPENING_BARS, relative volume must pass RELVOL_MIN; a candle must close above the
opening high and VWAP, with the index above its open. Enter at the next open before LAST_ENTRY.
Stop: the closer of opening low and one ATR below entry. Size by capital, risk and position cap.
Exit: half at TARGET_R, then move the stop to breakeven; exit the rest below VWAP, back in range,
or at TIME_EXIT. A candle touching stop and target assumes stop first. Daily trade/loss caps apply.
Every fill includes SLIPPAGE and transaction charges. Helper files implement these rules.

Follows the rules in rules.py (shared with backtest.py, so a change there applies to both) on today's
5-minute candles, and sends each step of every paper trade to Telegram:
    📈 BUY       a stock closed above its opening range and VWAP with Nifty above its open; paper entry at
                 the next candle's open, with the stop, target and quantity for CAPITAL
    🎯 TARGET    half the position booked at TARGET_R x risk, stop moved to breakeven
    🔚 EXIT      the rest closed (stop, below VWAP, back in range, or the 15:10 time exit) with the net P&L
After the last candle it sends a summary of the day's paper trades.

How a round works with the defaults: 15 seconds after every 5-minute candle closes (09:30 to 15:15), it fetches
candles for Nifty and the stocks in universe.csv from BROKER (Fyers by default), replays the whole day
through the rules, and sends any alert not sent yet. Because the day is
replayed from its candles, a restart picks up where it left off; sent alerts are remembered in the databases.
Stops and targets are checked on completed candles, so an alert can come up to 5 minutes after the price.

This file is the run loop; the rules, the trade replay and the alert texts are in rules.py.

Each run writes data/strategies/orb_alerts/<start time>.log, and saves to <start time>.db next to it (utils.core.run):
    runs      start and end of the run
    alerts    every alert sent (also what stops an alert from repeating, read from every run's database)
    trades    the day's paper trades, at the end of the run

Run it from the project root:
    .venv/bin/python strategies/orb_alerts/main.py
Not scheduled on the server; run manually for paper alerts.
"""

import csv
import logging
import time
from datetime import date, datetime, timedelta
from datetime import time as clock
from pathlib import Path

from strategies.orb_alerts.rules import (
    apply_daily_limits,
    day_trades,
    events,
    relative_volume,
    summary,
)
from utils.brokers.api import get_broker, require
from utils.core.run import query, start_run, try_record
from utils.notifications.telegram import send_message, try_send

BROKER = 'fyers'  # 'fyers', 'kite' or 'dhan'; candle access requires the broker data plan
UNIVERSE = Path(__file__).with_name('universe.csv')

CAPITAL = 200_000  # ₹
RISK_PER_TRADE = 0.005  # 0.5% of capital lost if the stop is hit
MAX_POSITION = 1.0  # position value at most 1x capital (intraday margin allows more)
MAX_TRADES_PER_DAY = 3
DAILY_LOSS_LIMIT = 0.015  # stop taking new trades after closed trades lose 1.5% of capital in a day
SLIPPAGE = 0.0002  # 0.02% worse price on every fill
OPENING_BARS = 3  # 09:15-09:30 on 5-minute candles
RELVOL_MIN = 1.5
RELVOL_DAYS = 20
RELVOL_MIN_HISTORY = 10  # days of history needed before relative volume counts
ATR_BARS = 14
TARGET_R = 2.0
MARKET_OPEN = clock(9, 15)
LAST_ENTRY = clock(14, 30)
TIME_EXIT = clock(15, 10)
CANDLE = timedelta(minutes=5)

RESOLUTION = '5'  # must match CANDLE
INDEX = 'NIFTY'
BACKTEST_SOURCE = BROKER  # or 'yahoo' for limited recent data
BACKTEST_DAYS = 365
BACKTEST_SYMBOLS = 0  # 0 = all

STRATEGY = 'orb_alerts'  # names its folder in data/strategies/
DELAY = 15  # seconds after a candle closes before fetching it, so Fyers has finished it
FIRST_ROUND = clock(9, 30)  # the opening range is complete
LAST_ROUND = clock(15, 15)  # the 15:10 time exits are known
HISTORY_DAYS = 45  # calendar days of candles before today, for relative volume and ATR
NO_DATA_BY = clock(9, 45)  # no Nifty candles by then: a holiday, stop

log = logging.getLogger(STRATEGY)


def rule_settings():
    """Snapshot passed to rules and the backtest; edit only the constants above."""
    return {
        'CAPITAL': CAPITAL,
        'RISK_PER_TRADE': RISK_PER_TRADE,
        'MAX_POSITION': MAX_POSITION,
        'MAX_TRADES_PER_DAY': MAX_TRADES_PER_DAY,
        'DAILY_LOSS_LIMIT': DAILY_LOSS_LIMIT,
        'SLIPPAGE': SLIPPAGE,
        'OPENING_BARS': OPENING_BARS,
        'RELVOL_MIN': RELVOL_MIN,
        'RELVOL_DAYS': RELVOL_DAYS,
        'RELVOL_MIN_HISTORY': RELVOL_MIN_HISTORY,
        'ATR_BARS': ATR_BARS,
        'TARGET_R': TARGET_R,
        'MARKET_OPEN': MARKET_OPEN,
        'LAST_ENTRY': LAST_ENTRY,
        'TIME_EXIT': TIME_EXIT,
        'CANDLE': CANDLE,
    }


def next_round(now):
    """When the next round starts: DELAY seconds after the next 5-minute candle closes, from FIRST_ROUND."""
    first = datetime.combine(now.date(), FIRST_ROUND) + timedelta(seconds=DELAY)
    if now < first:
        return first
    steps = int((now - first) / CANDLE) + 1
    return first + steps * CANDLE


def run_round(symbols, watch, start, now, broker=None):
    """Fetch today's candles and return (taken trades, trades skipped by the daily limits, watch), or None on a holiday.

    watch is None in the first round, so every stock is fetched; the returned watch is the set of stocks that
    passed the relative volume filter, the only ones that can trade today. Later rounds fetch only those:
    Fyers' Standard plan allows 50 requests a minute.
    """
    broker = broker or get_broker(BROKER)
    p = rule_settings()
    nifty = broker.candles(broker.symbol(INDEX), RESOLUTION, now.date(), now.date())
    if nifty.empty:
        return None
    day_open = nifty['open'].iloc[0]
    nifty_ok = dict(zip(nifty['time'], nifty['close'] > day_open, strict=True))

    candidates, passed = [], set()
    for symbol in symbols if watch is None else [s for s in symbols if s in watch]:
        try:
            df = broker.candles(broker.symbol(symbol), RESOLUTION, start, now.date())
        except RuntimeError as e:
            if 'token' in str(e) or 'rate limit' in str(e):
                raise
            log.warning('%s: %s', symbol, e)
            continue
        if df.empty:
            continue
        relvol = relative_volume(df, now.date(), p=p)
        if relvol is not None and relvol >= RELVOL_MIN:
            passed.add(symbol)
        candidates += day_trades(symbol, df, nifty_ok, now, p=p)
    taken = apply_daily_limits(candidates, p=p)
    return taken, [t for t in candidates if t not in taken], passed


def main():
    run_id = start_run(STRATEGY)  # also turns a stop request (pkill, timeout) into Ctrl+C
    try_record(STRATEGY, run_id, 'runs', {'event': 'started'})
    broker = get_broker(BROKER)
    require(broker, 'candles')
    if RESOLUTION != str(int(CANDLE.total_seconds() // 60)):
        raise ValueError('RESOLUTION must match CANDLE in minutes')
    today = date.today()
    start = today - timedelta(days=HISTORY_DAYS)
    with open(UNIVERSE, newline='') as f:
        symbols = [row['symbol'] for row in csv.DictReader(f)]

    try:
        broker.login()
    except Exception as e:
        send_message(f'⚠️ ORB alerts not started: {BROKER} login failed ({e})')
        raise
    send_message(f'✅ ORB alerts started (paper only, no orders): {len(symbols)} stocks, {BROKER} {RESOLUTION}-minute candles')

    # Fill the candle cache for the earlier days now, so the rounds only fetch today
    for n, symbol in enumerate(symbols, 1):
        try:
            broker.candles(broker.symbol(symbol), RESOLUTION, start, today - timedelta(1))
        except RuntimeError as e:
            log.warning('%s history: %s', symbol, e)
    log.info('History loaded for %d stocks', len(symbols))

    sent = {(r['symbol'], r['kind']) for r in query(
        STRATEGY, 'SELECT symbol, kind FROM alerts WHERE day = ?', (today.isoformat(),))}
    trades, skipped, reason = [], [], 'closed for the day'
    watch = None  # stocks that passed the relative volume filter, after the first round
    try:
        while True:
            at = next_round(datetime.now())
            if at.time() > (datetime.combine(today, LAST_ROUND) + timedelta(seconds=DELAY)).time():
                break
            time.sleep(max(0.0, (at - datetime.now()).total_seconds()))
            now = datetime.now()
            started = time.time()
            try:
                result = run_round(symbols, watch, start, now, broker)
            except RuntimeError as e:
                log.warning('Round %s failed: %s', f'{now:%H:%M}', e)
                if 'token' in str(e):
                    broker.login(fresh=True)
                continue
            if result is None:
                if now.time() >= NO_DATA_BY:
                    reason = 'no market data today (holiday?)'
                    break
                continue
            trades, skipped, passed = result
            if watch is None:
                watch = passed
                log.info('Volume filter passed by %d stocks: %s', len(watch), ', '.join(sorted(watch)) or 'none')
            for t in trades:
                for kind, text in events(t, p=rule_settings()):
                    if (t['symbol'], kind) in sent:
                        continue
                    if not try_send(text):
                        break  # keep the trade's alerts in order: retry from this one next round
                    sent.add((t['symbol'], kind))
                    try_record(STRATEGY, run_id, 'alerts', {'day': t['day'], 'symbol': t['symbol'], 'kind': kind, 'text': text})
                    log.info(text)
            log.info('Round %s: %d trades (%d open), %d skipped by limits, %.0fs', f'{now:%H:%M}', len(trades),
                     sum(t['net'] is None for t in trades), len(skipped), time.time() - started)
    except KeyboardInterrupt:
        reason = 'stopped early'

    text = summary(trades, skipped, reason, p=rule_settings())
    try_send(text)
    try_record(STRATEGY, run_id, 'trades', [
        {'day': t['day'], 'symbol': t['symbol'], 'entry_time': t['entry_time'].isoformat(sep=' '),
         'exit_time': t['exit_time'].isoformat(sep=' ') if t['exit_time'] is not None else None,
         'entry': round(t['entry'], 2), 'stop': round(t['stop'], 2), 'target': round(t['target'], 2), 'qty': t['qty'],
         'relvol': round(t['relvol'], 2), 'exit_reason': t['fills'][-1][3] if t['net'] is not None else 'open',
         'net': round(t['net'], 2) if t['net'] is not None else None}
        for t in trades
    ])
    try_record(STRATEGY, run_id, 'runs', {'event': reason, 'trades': len(trades)})
    log.info('Summary sent, exiting.\n%s', text)


if __name__ == '__main__':
    main()
