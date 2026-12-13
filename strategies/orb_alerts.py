"""Opening Range Breakout (ORB) alerts, live on Fyers data, paper only: no orders are ever placed.

Follows the same rules as strategies/orb_backtest.py (its constants are imported, so a change there applies
here too) on today's 5-minute candles, and sends each step of every paper trade to Telegram:
    📈 BUY       a stock closed above its opening range and VWAP with Nifty above its open; paper entry at
                 the next candle's open, with the stop, target and quantity for CAPITAL
    🎯 TARGET    half the position booked at TARGET_R x risk, stop moved to breakeven
    🔚 EXIT      the rest closed (stop, below VWAP, back in range, or the 15:10 time exit) with the net P&L
After the last candle it sends a summary of the day's paper trades.

How a round works: 15 seconds after every 5-minute candle closes (09:30 to 15:15), it fetches today's
candles for Nifty and the stocks in orb_universe.csv from Fyers (utils.fyers, about 40 seconds for 100
stocks), replays the whole day through the rules, and sends any alert not sent yet. Because the day is
replayed from its candles, a restart picks up where it left off; sent alerts are remembered in the database.
Stops and targets are checked on completed candles, so an alert can come up to 5 minutes after the price.

Each run writes logs/orb_alerts/<start time>.log and saves to data/orb_alerts/orb_alerts.db:
    runs      start and end of each run
    alerts    every alert sent (also what stops an alert from repeating)
    trades    the day's paper trades, at the end of the run

Run it from the project root:
    .venv/bin/python strategies/orb_alerts.py
On the server, cron starts it at 09:00 IST on weekdays (see `crontab -l`).
"""

import csv
import logging
import signal
import sqlite3
import time
from datetime import date, datetime, timedelta
from datetime import time as clock

import pandas as pd
from orb_backtest import (
    ATR_BARS,
    CAPITAL,
    DAILY_LOSS_LIMIT,
    LAST_ENTRY,
    MARKET_OPEN,
    MAX_POSITION,
    MAX_TRADES_PER_DAY,
    OPENING_BARS,
    RELVOL_DAYS,
    RELVOL_MIN,
    RELVOL_MIN_HISTORY,
    RISK_PER_TRADE,
    SLIPPAGE,
    TARGET_R,
    TIME_EXIT,
    UNIVERSE,
)

from utils import fyers
from utils.costs import intraday_order_charges
from utils.indicators import atr, vwap
from utils.logs import setup_logging
from utils.store import query, record
from utils.telegram import send_message

STRATEGY = 'orb_alerts'
CANDLE = timedelta(minutes=5)
DELAY = 15  # seconds after a candle closes before fetching it, so Fyers has finished it
FIRST_ROUND = clock(9, 30)  # the opening range is complete
LAST_ROUND = clock(15, 15)  # the 15:10 time exits are known
HISTORY_DAYS = 45  # calendar days of candles before today, for relative volume and ATR
NO_DATA_BY = clock(9, 45)  # no Nifty candles by then: a holiday, stop
TELEGRAM_LIMIT = 4096

log = logging.getLogger(STRATEGY)


def fyers_symbol(symbol):
    return 'NSE:NIFTY50-INDEX' if symbol == 'NIFTY' else f'NSE:{symbol}-EQ'


def follow(symbol, g, i, range_high, range_low, relvol, now):
    """The paper trade from signal candle i in today's candles g, as far as the candles go.

    Same rules and fills as orb_backtest._manage, except that it stops at the last completed candle
    (the trade stays open) instead of closing at the end of the data. Returns None if the trade is skipped.
    """
    if i + 1 >= len(g):
        return None  # the entry candle hasn't started yet; next round
    entry_bar = g.iloc[i + 1]
    entry = entry_bar['open'] * (1 + SLIPPAGE)
    stop = max(range_low, entry - g['atr'].iloc[i])
    if pd.isna(stop) or stop >= entry:
        return None
    risk = entry - stop
    qty = int(min(CAPITAL * RISK_PER_TRADE / risk, CAPITAL * MAX_POSITION / entry))
    if qty < 1:
        return None
    target = entry + TARGET_R * risk
    trade = {
        'symbol': symbol, 'day': entry_bar['time'].date().isoformat(), 'signal_time': g['time'].iloc[i],
        'entry_time': entry_bar['time'], 'entry': entry, 'stop': stop, 'target': target, 'qty': qty,
        'relvol': relvol, 'range_low': range_low, 'range_high': range_high, 'vwap': g['vwap'].iloc[i],
        'fills': [], 'exit_time': None, 'net': None,
    }

    remaining, current_stop, half_taken, exit_next = qty, stop, False, None
    for j in range(i + 1, len(g)):
        b = g.iloc[j]
        if exit_next or b['time'].time() >= TIME_EXIT:
            trade['fills'].append((remaining, b['open'] * (1 - SLIPPAGE), b['time'], exit_next or 'time exit'))
            remaining = 0
            break
        if b['time'] + CANDLE > now:
            break  # still forming: its open is known, the rest isn't
        if b['low'] <= current_stop:
            reason = 'breakeven stop' if half_taken else 'stop'
            trade['fills'].append((remaining, min(b['open'], current_stop) * (1 - SLIPPAGE), b['time'], reason))
            remaining = 0
            break
        if not half_taken and b['high'] >= target:
            half = remaining // 2
            if half:
                trade['fills'].append((half, max(b['open'], target) * (1 - SLIPPAGE), b['time'], 'target'))
                remaining -= half
            half_taken, current_stop = True, max(current_stop, entry)
        if b['close'] < b['vwap']:
            exit_next = 'below VWAP'
        elif b['close'] < range_high:
            exit_next = 'back in range'

    if not remaining:
        bought = qty * entry
        sold = sum(q * px for q, px, _, _ in trade['fills'])
        charges = intraday_order_charges(bought, 'BUY') + sum(
            intraday_order_charges(q * px, 'SELL') for q, px, _, _ in trade['fills'])
        trade.update(exit_time=trade['fills'][-1][2], net=sold - bought - charges, charges=charges)
    return trade


def relative_volume(df, day):
    """The first 15 minutes' volume on `day` over its average on earlier days, as the backtest counts it.

    None if the day hasn't opened at MARKET_OPEN with the full opening range, or there isn't enough history.
    """
    opening_volumes, today = [], None
    for d, g in df.groupby(df['time'].dt.date):
        if d < day and len(g) > OPENING_BARS + 1 and g['time'].iloc[0].time() == MARKET_OPEN:
            opening_volumes.append(g['volume'].iloc[:OPENING_BARS].sum())
        elif d == day:
            today = g
    history = opening_volumes[-RELVOL_DAYS:]
    if today is None or len(today) < OPENING_BARS or today['time'].iloc[0].time() != MARKET_OPEN:
        return None
    if len(history) < RELVOL_MIN_HISTORY or not sum(history):
        return None
    return today['volume'].iloc[:OPENING_BARS].sum() / (sum(history) / len(history))


def day_trades(symbol, df, nifty_ok, now):
    """Today's paper trade for one stock (a list with at most one trade), replaying today's candles.

    df holds HISTORY_DAYS of candles up to now, so ATR runs on from earlier days as in the backtest.
    """
    df = df.sort_values('time').reset_index(drop=True)
    df['vwap'] = vwap(df)
    df['atr'] = atr(df, ATR_BARS)
    today = now.date()
    g = df[df['time'].dt.date == today].reset_index(drop=True)
    complete = g[g['time'] + CANDLE <= now]
    relvol = relative_volume(df, today)
    if len(complete) < OPENING_BARS or relvol is None or relvol < RELVOL_MIN:
        return []
    range_high = g['high'].iloc[:OPENING_BARS].max()
    range_low = g['low'].iloc[:OPENING_BARS].min()

    for i in range(OPENING_BARS, len(complete)):
        bar = g.iloc[i]
        if (bar['time'] + CANDLE).time() > LAST_ENTRY:
            break
        if bar['close'] > range_high and bar['close'] > bar['vwap'] and nifty_ok.get(bar['time'], False):
            trade = follow(symbol, g, i, range_high, range_low, relvol, now)
            return [trade] if trade else []  # one trade per stock per day, as in the backtest
    return []


def apply_daily_limits(candidates):
    """Take trades in entry order, respecting the per-day trade count and loss limit (as in the backtest)."""
    taken = []
    for t in sorted(candidates, key=lambda t: t['entry_time']):
        if len(taken) >= MAX_TRADES_PER_DAY:
            continue
        closed_pnl = sum(a['net'] for a in taken if a['net'] is not None and a['exit_time'] <= t['entry_time'])
        if closed_pnl <= -DAILY_LOSS_LIMIT * CAPITAL:
            continue
        taken.append(t)
    return taken


def events(trade):
    """(kind, text) for each step of a paper trade that has happened so far."""
    t, risk = trade, trade['entry'] - trade['stop']
    out = [('buy', (
        f"📈 BUY {t['symbol']} (paper, no order placed) at {t['entry']:,.2f} ({t['entry_time']:%H:%M})\n"
        f"Closed above opening range {t['range_low']:,.2f}-{t['range_high']:,.2f} and VWAP {t['vwap']:,.2f}, "
        f"Nifty above its open, volume {t['relvol']:.1f}x normal\n"
        f"Stop {t['stop']:,.2f} · target {t['target']:,.2f} ({TARGET_R:g}R) · qty {t['qty']} "
        f"(₹{t['qty'] * t['entry']:,.0f}, risk ₹{t['qty'] * risk:,.0f})"
    ))]
    for q, px, when, reason in t['fills']:
        if reason == 'target':
            out.append(('target', (f"🎯 TARGET {t['symbol']}: sold {q} of {t['qty']} at {px:,.2f} ({when:%H:%M}), "
                                  f"stop moved to breakeven {t['entry']:,.2f}")))
    if t['net'] is not None:
        q, px, when, reason = t['fills'][-1]
        out.append(('exit', (f"🔚 EXIT {t['symbol']} ({reason}): sold {q} at {px:,.2f} ({when:%H:%M}). "
                            f"Trade net ₹{t['net']:+,.0f} ({t['net'] / (t['qty'] * risk):+.2f}R) after charges")))
    return out


def notify(text):
    """Send a Telegram message, returning False instead of raising if it fails."""
    try:
        send_message(text[:TELEGRAM_LIMIT])
        return True
    except RuntimeError as e:
        log.warning('%s, retrying next round', e)
        return False


def save(table, rows):
    """Record rows for later analysis; a database problem is logged but never stops the alerts."""
    try:
        record(STRATEGY, table, rows)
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


def summary(trades, skipped, reason):
    lines = [f"📊 ORB paper trades: {reason} ({datetime.now():%d %b %H:%M})"]
    for t in trades:
        result = 'open' if t['net'] is None else f"₹{t['net']:+,.0f} ({t['fills'][-1][3]})"
        lines.append(f"{t['symbol']} {t['entry_time']:%H:%M} qty {t['qty']} at {t['entry']:,.2f}: {result}")
    closed = [t['net'] for t in trades if t['net'] is not None]
    lines.append(f"Net ₹{sum(closed):+,.0f} on {len(closed)} closed trades (capital ₹{CAPITAL:,})" if trades
                 else 'No trades today')
    if skipped:
        lines.append('Signals skipped by the daily limits: ' + ', '.join(t['symbol'] for t in skipped))
    return '\n'.join(lines)


def main():
    run_id = setup_logging(STRATEGY)
    signal.signal(signal.SIGTERM, stop)
    save('runs', {'run_id': run_id, 'strategy': STRATEGY, 'event': 'started'})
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
                    save('alerts', {'run_id': run_id, 'day': t['day'], 'symbol': t['symbol'], 'kind': kind, 'text': text})
                    log.info(text)
            log.info('Round %s: %d trades (%d open), %d skipped by limits, %.0fs', f'{now:%H:%M}', len(trades),
                     sum(t['net'] is None for t in trades), len(skipped), time.time() - started)
    except KeyboardInterrupt:
        reason = 'stopped early'

    text = summary(trades, skipped, reason)
    notify(text)
    save('trades', [
        {'run_id': run_id, 'day': t['day'], 'symbol': t['symbol'], 'entry_time': t['entry_time'].isoformat(sep=' '),
         'exit_time': t['exit_time'].isoformat(sep=' ') if t['exit_time'] is not None else None,
         'entry': round(t['entry'], 2), 'stop': round(t['stop'], 2), 'target': round(t['target'], 2), 'qty': t['qty'],
         'relvol': round(t['relvol'], 2), 'exit_reason': t['fills'][-1][3] if t['net'] is not None else 'open',
         'net': round(t['net'], 2) if t['net'] is not None else None}
        for t in trades
    ])
    save('runs', {'run_id': run_id, 'strategy': STRATEGY, 'event': reason, 'trades': len(trades)})
    log.info('Summary sent, exiting.\n%s', text)


if __name__ == '__main__':
    main()
