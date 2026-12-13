"""Opening Range Breakout (ORB) alerts, live on Fyers data, paper only: no orders are ever placed.

Follows the rules in rules.py (shared with backtest.py, so a change there applies to both) on today's
5-minute candles, and sends each step of every paper trade to Telegram:
    📈 BUY       a stock closed above its opening range and VWAP with Nifty above its open; paper entry at
                 the next candle's open, with the stop, target and quantity for CAPITAL
    🎯 TARGET    half the position booked at TARGET_R x risk, stop moved to breakeven
    🔚 EXIT      the rest closed (stop, below VWAP, back in range, or the 15:10 time exit) with the net P&L
After the last candle it sends a summary of the day's paper trades.

How a round works: 15 seconds after every 5-minute candle closes (09:30 to 15:15), it fetches today's
candles for Nifty and the stocks in universe.csv from Fyers (utils.brokers.fyers, about 40 seconds for 100
stocks), replays the whole day through the rules, and sends any alert not sent yet. Because the day is
replayed from its candles, a restart picks up where it left off; sent alerts are remembered in the databases.
Stops and targets are checked on completed candles, so an alert can come up to 5 minutes after the price.

This file is the run loop; the rules, the trade replay and the alert texts are in rules.py.

Each run writes data/orb_alerts/<start time>.log, and saves to <start time>.db next to it (utils.core.run):
    runs      start and end of the run
    alerts    every alert sent (also what stops an alert from repeating, read from every run's database)
    trades    the day's paper trades, at the end of the run

Run it from the project root:
    .venv/bin/python strategies/orb_alerts/orb_alerts.py
On the server, cron starts it at 09:00 IST on weekdays (see `crontab -l`).
"""

import csv
import logging
import signal
import sqlite3
import time
from datetime import date, datetime, timedelta
from datetime import time as clock

from strategies.orb_alerts.rules import (
    CANDLE,
    RELVOL_MIN,
    UNIVERSE,
    apply_daily_limits,
    day_trades,
    events,
    fyers_symbol,
    relative_volume,
    summary,
)
from utils.brokers import fyers
from utils.core.run import query, record, start_run
from utils.notifications.telegram import send_message

STRATEGY = 'orb_alerts'  # names its folder in data/
DELAY = 15  # seconds after a candle closes before fetching it, so Fyers has finished it
FIRST_ROUND = clock(9, 30)  # the opening range is complete
LAST_ROUND = clock(15, 15)  # the 15:10 time exits are known
HISTORY_DAYS = 45  # calendar days of candles before today, for relative volume and ATR
NO_DATA_BY = clock(9, 45)  # no Nifty candles by then: a holiday, stop
TELEGRAM_LIMIT = 4096

log = logging.getLogger(STRATEGY)


def notify(text):
    """Send a Telegram message, returning False instead of raising if it fails."""
    try:
        send_message(text[:TELEGRAM_LIMIT])
        return True
    except RuntimeError as e:
        log.warning('%s, retrying next round', e)
        return False


def save(run_id, table, rows):
    """Record rows for later analysis; a database problem is logged but never stops the alerts."""
    try:
        record(STRATEGY, run_id, table, rows)
    except sqlite3.Error as e:
        log.warning('Could not save to %s (%s)', table, e)


def stop(signum, frame):
    """Turn a stop request (SIGTERM from pkill or timeout) into the same clean exit as Ctrl+C."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def next_round(now):
    """When the next round starts: DELAY seconds after the next 5-minute candle closes, from FIRST_ROUND."""
    first = datetime.combine(now.date(), FIRST_ROUND) + timedelta(seconds=DELAY)
    if now < first:
        return first
    steps = int((now - first) / CANDLE) + 1
    return first + steps * CANDLE


def run_round(symbols, watch, start, now):
    """Fetch today's candles and return (taken trades, trades skipped by the daily limits, watch), or None on a holiday.

    watch is None in the first round, so every stock is fetched; the returned watch is the set of stocks that
    passed the relative volume filter, the only ones that can trade today. Later rounds fetch only those:
    Fyers' Standard plan allows 50 requests a minute.
    """
    nifty = fyers.candles(fyers_symbol('NIFTY'), '5', now.date(), now.date())
    if nifty.empty:
        return None
    day_open = nifty['open'].iloc[0]
    nifty_ok = dict(zip(nifty['time'], nifty['close'] > day_open, strict=True))

    candidates, passed = [], set()
    for symbol in symbols if watch is None else [s for s in symbols if s in watch]:
        try:
            df = fyers.candles(fyers_symbol(symbol), '5', start, now.date())
        except RuntimeError as e:
            if 'token' in str(e) or 'rate limit' in str(e):
                raise
            log.warning('%s: %s', symbol, e)
            continue
        if df.empty:
            continue
        relvol = relative_volume(df, now.date())
        if relvol is not None and relvol >= RELVOL_MIN:
            passed.add(symbol)
        candidates += day_trades(symbol, df, nifty_ok, now)
    taken = apply_daily_limits(candidates)
    return taken, [t for t in candidates if t not in taken], passed


def main():
    run_id = start_run(STRATEGY)
    signal.signal(signal.SIGTERM, stop)
    save(run_id, 'runs', {'event': 'started'})
    today = date.today()
    start = today - timedelta(days=HISTORY_DAYS)
    with open(UNIVERSE, newline='') as f:
        symbols = [row['symbol'] for row in csv.DictReader(f)]

    try:
        fyers.login()
    except Exception as e:
        send_message(f'⚠️ ORB alerts not started: Fyers login failed ({e})')
        raise
    send_message(f'✅ ORB alerts started (paper only, no orders): {len(symbols)} stocks, Fyers 5-minute candles')

    # Fill the candle cache for the earlier days now, so the rounds only fetch today
    for n, symbol in enumerate(symbols, 1):
        try:
            fyers.candles(fyers_symbol(symbol), '5', start, today - timedelta(1))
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
                result = run_round(symbols, watch, start, now)
            except RuntimeError as e:
                log.warning('Round %s failed: %s', f'{now:%H:%M}', e)
                if 'token' in str(e):
                    fyers.login(fresh=True)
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
                for kind, text in events(t):
                    if (t['symbol'], kind) in sent:
                        continue
                    if not notify(text):
                        break  # keep the trade's alerts in order: retry from this one next round
                    sent.add((t['symbol'], kind))
                    save(run_id, 'alerts', {'day': t['day'], 'symbol': t['symbol'], 'kind': kind, 'text': text})
                    log.info(text)
            log.info('Round %s: %d trades (%d open), %d skipped by limits, %.0fs', f'{now:%H:%M}', len(trades),
                     sum(t['net'] is None for t in trades), len(skipped), time.time() - started)
    except KeyboardInterrupt:
        reason = 'stopped early'

    text = summary(trades, skipped, reason)
    notify(text)
    save(run_id, 'trades', [
        {'day': t['day'], 'symbol': t['symbol'], 'entry_time': t['entry_time'].isoformat(sep=' '),
         'exit_time': t['exit_time'].isoformat(sep=' ') if t['exit_time'] is not None else None,
         'entry': round(t['entry'], 2), 'stop': round(t['stop'], 2), 'target': round(t['target'], 2), 'qty': t['qty'],
         'relvol': round(t['relvol'], 2), 'exit_reason': t['fills'][-1][3] if t['net'] is not None else 'open',
         'net': round(t['net'], 2) if t['net'] is not None else None}
        for t in trades
    ])
    save(run_id, 'runs', {'event': reason, 'trades': len(trades)})
    log.info('Summary sent, exiting.\n%s', text)


if __name__ == '__main__':
    main()
