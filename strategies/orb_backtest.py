"""Backtest: Opening Range Breakout (ORB), intraday, long only, on 5-minute candles.

Rules (from the intraday blueprint):
- Stocks: strategies/orb_universe.csv (Nifty 100 members). Each stock trades at most once a day.
- Opening range: high and low of 09:15-09:30 (the first three 5-minute candles).
- Filter: volume in the first 15 minutes at least RELVOL_MIN times its average over the previous 20 days.
- Entry: a 5-minute candle closes above the opening-range high, above VWAP, with Nifty above today's open
  (an index has no volume, so no VWAP). Buy at the next candle's open. No entries after LAST_ENTRY.
- Stop: the opening-range low or entry - 1 ATR(14), whichever is closer to the entry.
- Exits: half at TARGET_R x risk, then the stop moves to breakeven; everything exits at the next open after a
  candle closes below VWAP or back inside the opening range; anything left goes at TIME_EXIT.
  If a candle touches both stop and target, the stop is assumed first (the pessimistic case).
- Risk: RISK_PER_TRADE of capital per trade, position value at most MAX_POSITION x capital,
  at most MAX_TRADES_PER_DAY trades, no new entries after the day's closed trades lose DAILY_LOSS_LIMIT.
- Costs: slippage on every fill, plus brokerage, STT, exchange, SEBI, stamp duty and GST (utils.costs).

Known biases: today's Nifty 100 members are used for the whole period (stocks that left the index are
missing), and fills assume the next candle's open is available at that price.

Run:
    .venv/bin/python strategies/orb_backtest.py                      # Fyers, last 365 days, all stocks
    .venv/bin/python strategies/orb_backtest.py --source yahoo --symbols 10   # quick check, ~60 days
Needs a Fyers login for today (.venv/bin/python -m utils.fyers). Candles are cached in data/fyers/candles.db.
Trades are saved to data/orb_backtest/orb_backtest.db, tagged with the run ID.
"""

import argparse
import csv
import logging
import math
from datetime import date, timedelta
from datetime import time as clock
from pathlib import Path

import pandas as pd

from utils import fyers, yahoo
from utils.costs import intraday_order_charges
from utils.indicators import atr, vwap
from utils.logs import setup_logging
from utils.store import record

STRATEGY = 'orb_backtest'
UNIVERSE = Path(__file__).with_name('orb_universe.csv')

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

log = logging.getLogger(STRATEGY)


def load(symbol, source, start, end):
    """5-minute candles for an NSE stock, or for the Nifty 50 index when symbol is 'NIFTY'."""
    if source == 'fyers':
        name = 'NSE:NIFTY50-INDEX' if symbol == 'NIFTY' else f'NSE:{symbol}-EQ'
        return fyers.candles(name, '5', start, end)
    return yahoo.candles('^NSEI' if symbol == 'NIFTY' else symbol)


def nifty_above_open(nifty):
    """{candle time: True if Nifty's close is above that day's opening price}."""
    day_open = nifty.groupby(nifty['time'].dt.date)['open'].transform('first')
    return dict(zip(nifty['time'], nifty['close'] > day_open, strict=True))


def simulate_symbol(symbol, df, nifty_ok):
    """Every trade the rules would take on this stock, one per day at most, ignoring portfolio limits."""
    df = df.sort_values('time').reset_index(drop=True)
    df['vwap'] = vwap(df)
    df['atr'] = atr(df, ATR_BARS)
    trades, opening_volumes = [], []

    for _, g in df.groupby(df['time'].dt.date):
        g = g.reset_index(drop=True)
        if len(g) <= OPENING_BARS + 1 or g['time'].iloc[0].time() != MARKET_OPEN:
            continue  # missing or partial day
        range_high = g['high'].iloc[:OPENING_BARS].max()
        range_low = g['low'].iloc[:OPENING_BARS].min()
        opening_volume = g['volume'].iloc[:OPENING_BARS].sum()
        history = opening_volumes[-RELVOL_DAYS:]
        opening_volumes.append(opening_volume)
        if len(history) < RELVOL_MIN_HISTORY or not sum(history):
            continue
        relvol = opening_volume / (sum(history) / len(history))
        if relvol < RELVOL_MIN:
            continue

        for i in range(OPENING_BARS, len(g) - 1):
            bar, nxt = g.iloc[i], g.iloc[i + 1]
            if nxt['time'].time() > LAST_ENTRY:
                break
            if not (bar['close'] > range_high and bar['close'] > bar['vwap'] and nifty_ok.get(bar['time'], False)):
                continue
            trade = _manage(symbol, g, i, range_high, range_low, relvol)
            if trade:
                trades.append(trade)
            break  # one trade per stock per day
    return trades


def _manage(symbol, g, i, range_high, range_low, relvol):
    """Enter at the open after signal candle i and follow the exit rules; return the trade, or None if skipped."""
    entry_bar = g.iloc[i + 1]
    entry = entry_bar['open'] * (1 + SLIPPAGE)
    stop = max(range_low, entry - g['atr'].iloc[i])
    if math.isnan(stop) or stop >= entry:
        return None
    risk = entry - stop
    qty = int(min(CAPITAL * RISK_PER_TRADE / risk, CAPITAL * MAX_POSITION / entry))
    if qty < 1:
        return None
    target = entry + TARGET_R * risk

    fills, remaining, current_stop, half_taken, exit_next = [], qty, stop, False, None
    for j in range(i + 1, len(g)):
        b = g.iloc[j]
        if exit_next or b['time'].time() >= TIME_EXIT:
            fills.append((remaining, b['open'] * (1 - SLIPPAGE), b['time'], exit_next or 'time exit'))
            remaining = 0
            break
        if b['low'] <= current_stop:
            reason = 'breakeven stop' if half_taken else 'stop'
            fills.append((remaining, min(b['open'], current_stop) * (1 - SLIPPAGE), b['time'], reason))
            remaining = 0
            break
        if not half_taken and b['high'] >= target:
            half = remaining // 2
            if half:
                fills.append((half, max(b['open'], target) * (1 - SLIPPAGE), b['time'], 'target'))
                remaining -= half
            half_taken, current_stop = True, max(current_stop, entry)
        if b['close'] < b['vwap']:
            exit_next = 'below VWAP'
        elif b['close'] < range_high:
            exit_next = 'back in range'
    if remaining:  # data ended before the time exit
        last = g.iloc[-1]
        fills.append((remaining, last['close'] * (1 - SLIPPAGE), last['time'], 'end of data'))

    bought = qty * entry
    sold = sum(q * px for q, px, _, _ in fills)
    charges = intraday_order_charges(bought, 'BUY') + sum(intraday_order_charges(q * px, 'SELL') for q, px, _, _ in fills)
    net = sold - bought - charges
    return {
        'symbol': symbol, 'day': entry_bar['time'].date().isoformat(),
        'entry_time': entry_bar['time'], 'exit_time': fills[-1][2],
        'entry': round(entry, 2), 'stop': round(stop, 2), 'target': round(target, 2), 'qty': qty,
        'relvol': round(relvol, 2), 'exit_reason': ('target, then ' if len(fills) > 1 else '') + fills[-1][3],
        'gross': round(sold - bought, 2), 'charges': round(charges, 2), 'net': round(net, 2),
        'r': round(net / (qty * risk), 3),
    }


def apply_daily_limits(candidates):
    """Take trades in time order, respecting the per-day trade count and loss limit."""
    taken = []
    for t in sorted(candidates, key=lambda t: t['entry_time']):
        today = [a for a in taken if a['day'] == t['day']]
        if len(today) >= MAX_TRADES_PER_DAY:
            continue
        closed_pnl = sum(a['net'] for a in today if a['exit_time'] <= t['entry_time'])
        if closed_pnl <= -DAILY_LOSS_LIMIT * CAPITAL:
            continue
        taken.append(t)
    return taken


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
        f"  net P&L ₹{df['net'].sum():+,.0f} ({df['net'].sum() / CAPITAL:+.1%} of capital) | "
        f"gross ₹{df['gross'].sum():+,.0f} | charges ₹{df['charges'].sum():,.0f}",
        f"  profit factor {profit_factor:.2f} | worst drawdown ₹{drawdown:,.0f} ({drawdown / CAPITAL:.1%})",
    ]


def main():
    parser = argparse.ArgumentParser(description='Backtest the ORB intraday strategy')
    parser.add_argument('--source', choices=['fyers', 'yahoo'], default='fyers')
    parser.add_argument('--days', type=int, default=365, help='calendar days of history (Fyers free plan: 1 year)')
    parser.add_argument('--symbols', type=int, default=0, help='use only the first N stocks (0 = all)')
    args = parser.parse_args()

    run_id = setup_logging(STRATEGY)
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=args.days)
    with open(UNIVERSE, newline='') as f:
        symbols = [row['symbol'] for row in csv.DictReader(f)]
    if args.symbols:
        symbols = symbols[:args.symbols]
    log.info('ORB backtest: %d stocks, %s data, %s to %s', len(symbols), args.source, start, end)

    nifty = load('NIFTY', args.source, start, end)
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

    trades = apply_daily_limits(candidates)
    days = sorted({t['day'] for t in trades})
    split = days[int(len(days) * 2 / 3)] if len(days) >= 3 else None
    lines = ['', f'Capital ₹{CAPITAL:,} | risk {RISK_PER_TRADE:.1%} per trade | slippage {SLIPPAGE:.2%} per fill', '']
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

    record(STRATEGY, 'trades', [
        {**t, 'run_id': run_id, 'source': args.source,
         'entry_time': t['entry_time'].isoformat(sep=' '), 'exit_time': t['exit_time'].isoformat(sep=' ')}
        for t in trades
    ])


if __name__ == '__main__':
    main()
