"""Backtest of the ORB rules (rules.py) over many days of 5-minute candles.

Parameters and broker selection are in main.py; rules.py is shared with paper alerts.

Known biases: today's Nifty 100 members are used for the whole period (stocks that left the index are
missing), and fills assume the next candle's open is available at that price.

Run:
    .venv/bin/python strategies/orb_alerts/backtest.py                      # Fyers, last 365 days, all stocks
    .venv/bin/python strategies/orb_alerts/backtest.py --source yahoo --symbols 10   # quick check, ~60 days
Needs a Fyers login for today (.venv/bin/python -m utils.brokers.fyers). Candles are cached in data/historical/fyers/candles.db.
Each run writes data/strategies/orb_alerts/backtest/<start time>.log, and its trades to <start time>.db next to it.
"""

import argparse
import csv
import logging
from datetime import date, timedelta

import pandas as pd

from strategies.orb_alerts.indicators import atr, vwap
from strategies.orb_alerts import main as settings
from strategies.orb_alerts.rules import apply_daily_limits, follow
from utils.brokers.api import get_broker
from utils.core.run import record, start_run
from utils.market_data import yahoo

STRATEGY = 'orb_alerts/backtest'  # its runs go in data/strategies/orb_alerts/backtest/

log = logging.getLogger(STRATEGY)


def load(symbol, source, start, end):
    """5-minute candles for an NSE stock, or for the Nifty 50 index when symbol is 'NIFTY'."""
    if source == 'yahoo':
        df = yahoo.candles('^NSEI' if symbol == 'NIFTY' else symbol, interval=f'{settings.RESOLUTION}m')
        if df.empty:
            return df
        return df[(df['time'].dt.date >= start) & (df['time'].dt.date <= end)]
    broker = get_broker(source)
    return broker.candles(broker.symbol(symbol), settings.RESOLUTION, start, end)


def nifty_above_open(nifty):
    """{candle time: True if Nifty's close is above that day's opening price}."""
    day_open = nifty.groupby(nifty['time'].dt.date)['open'].transform('first')
    return dict(zip(nifty['time'], nifty['close'] > day_open, strict=True))


def simulate_symbol(symbol, df, nifty_ok):
    """Every trade the rules would take on this stock, one per day at most, ignoring portfolio limits."""
    df = df.sort_values('time').reset_index(drop=True)
    df['vwap'] = vwap(df)
    df['atr'] = atr(df, settings.ATR_BARS)
    trades, opening_volumes = [], []

    for _, g in df.groupby(df['time'].dt.date):
        g = g.reset_index(drop=True)
        if len(g) <= settings.OPENING_BARS + 1 or g['time'].iloc[0].time() != settings.MARKET_OPEN:
            continue  # missing or partial day
        range_high = g['high'].iloc[:settings.OPENING_BARS].max()
        range_low = g['low'].iloc[:settings.OPENING_BARS].min()
        opening_volume = g['volume'].iloc[:settings.OPENING_BARS].sum()
        history = opening_volumes[-settings.RELVOL_DAYS:]
        opening_volumes.append(opening_volume)
        if len(history) < settings.RELVOL_MIN_HISTORY or not sum(history):
            continue
        relvol = opening_volume / (sum(history) / len(history))
        if relvol < settings.RELVOL_MIN:
            continue

        for i in range(settings.OPENING_BARS, len(g) - 1):
            bar, nxt = g.iloc[i], g.iloc[i + 1]
            if nxt['time'].time() > settings.LAST_ENTRY:
                break
            if not (bar['close'] > range_high and bar['close'] > bar['vwap'] and nifty_ok.get(bar['time'], False)):
                continue
            trade = _manage(symbol, g, i, range_high, range_low, relvol)
            if trade:
                trades.append(trade)
            break  # one trade per stock per day
    return trades


def _manage(symbol, g, i, range_high, range_low, relvol):
    """The rules' trade from signal candle i (rules.follow, to the end of the day) as a row of results, or None."""
    t = follow(symbol, g, i, range_high, range_low, relvol, p=settings.rule_settings())
    if t is None:
        return None
    bought = t['qty'] * t['entry']
    sold = sum(q * px for q, px, _, _ in t['fills'])
    return {
        'symbol': symbol, 'day': t['day'],
        'entry_time': t['entry_time'], 'exit_time': t['exit_time'],
        'entry': round(t['entry'], 2), 'stop': round(t['stop'], 2), 'target': round(t['target'], 2), 'qty': t['qty'],
        'relvol': round(relvol, 2), 'exit_reason': ('target, then ' if len(t['fills']) > 1 else '') + t['fills'][-1][3],
        'gross': round(sold - bought, 2), 'charges': round(t['charges'], 2), 'net': round(t['net'], 2),
        'r': round(t['net'] / (t['qty'] * (t['entry'] - t['stop'])), 3),
    }


def summary(trades, label):
    """Key results as text lines."""
    if not trades:
        return [f'{label}: no trades']
    df = pd.DataFrame(trades)
    wins, losses = df[df['net'] > 0], df[df['net'] <= 0]
    equity = df['net'].cumsum()
    drawdown = (equity - equity.cummax().clip(lower=0)).min()
    profit_factor = wins['net'].sum() / -losses['net'].sum() if len(losses) and losses['net'].sum() else float('inf')
    days = df['day'].nunique()
    return [
        f"{label}: {len(df)} trades on {days} days ({df['day'].min()} to {df['day'].max()})",
        f"  win rate {len(wins) / len(df):.0%} | avg win {wins['r'].mean() if len(wins) else 0:+.2f}R | "
        f"avg loss {losses['r'].mean() if len(losses) else 0:+.2f}R | expectancy {df['r'].mean():+.3f}R per trade",
        f"  net P&L ₹{df['net'].sum():+,.0f} ({df['net'].sum() / settings.CAPITAL:+.1%} of capital) | "
        f"gross ₹{df['gross'].sum():+,.0f} | charges ₹{df['charges'].sum():,.0f}",
        f"  profit factor {profit_factor:.2f} | worst drawdown ₹{drawdown:,.0f} ({drawdown / settings.CAPITAL:.1%})",
    ]


def main():
    parser = argparse.ArgumentParser(description='Backtest the ORB intraday strategy')
    parser.add_argument('--source', choices=['fyers', 'kite', 'dhan', 'yahoo'], default=settings.BACKTEST_SOURCE)
    parser.add_argument('--days', type=int, default=settings.BACKTEST_DAYS, help='calendar days of history (Fyers free plan: 1 year)')
    parser.add_argument('--symbols', type=int, default=settings.BACKTEST_SYMBOLS, help='use only the first N stocks (0 = all)')
    args = parser.parse_args()

    run_id = start_run(STRATEGY)
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=args.days)
    with open(settings.UNIVERSE, newline='') as f:
        symbols = [row['symbol'] for row in csv.DictReader(f)]
    if args.symbols:
        symbols = symbols[:args.symbols]
    log.info('ORB backtest: %d stocks, %s data, %s to %s', len(symbols), args.source, start, end)

    nifty = load(settings.INDEX, args.source, start, end)
    if nifty.empty:
        raise RuntimeError('No Nifty candles: check the data source')
    nifty_ok = nifty_above_open(nifty)

    candidates = []
    for n, symbol in enumerate(symbols, 1):
        try:
            df = load(symbol, args.source, start, end)
        except RuntimeError as e:
            log.warning('%s: %s', symbol, e)
            if 'rate limit' in str(e) or 'token' in str(e):
                raise  # stop rather than risk a day-long API block
            continue
        if df.empty:
            log.warning('%s: no candles', symbol)
            continue
        found = simulate_symbol(symbol, df, nifty_ok)
        candidates.extend(found)
        log.info('[%d/%d] %s: %d candles, %d signals', n, len(symbols), symbol, len(df), len(found))

    trades = apply_daily_limits(candidates, p=settings.rule_settings())
    days = sorted({t['day'] for t in trades})
    split = days[int(len(days) * 2 / 3)] if len(days) >= 3 else None
    lines = ['', f'Capital ₹{settings.CAPITAL:,} | risk {settings.RISK_PER_TRADE:.1%} per trade | slippage {settings.SLIPPAGE:.2%} per fill', '']
    lines += summary(trades, 'All trades')
    if split:
        lines += summary([t for t in trades if t['day'] < split], 'First two-thirds')
        lines += summary([t for t in trades if t['day'] >= split], 'Last third (check it holds up)')
    if trades:
        reasons = pd.Series([t['exit_reason'] for t in trades]).value_counts()
        lines += ['', 'Exit reasons: ' + ', '.join(f'{k} {v}' for k, v in reasons.items())]
    nifty_change = nifty['close'].iloc[-1] / nifty['open'].iloc[0] - 1
    lines += [f'Nifty 50 over the same period: {nifty_change:+.1%}']
    log.info('\n'.join(lines))

    record(STRATEGY, run_id, 'trades', [
        {**t, 'source': args.source,
         'entry_time': t['entry_time'].isoformat(sep=' '), 'exit_time': t['exit_time'].isoformat(sep=' ')}
        for t in trades
    ])


if __name__ == '__main__':
    main()
