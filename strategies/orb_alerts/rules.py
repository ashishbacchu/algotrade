"""The ORB rules: Opening Range Breakout, intraday, long only, on 5-minute candles. Paper only.

The parameters below are used by both the live alerts (orb_alerts.py) and the backtest (backtest.py), so a
change here applies to both. The functions replay today's candles through the rules for the live alerts
and describe each step of a paper trade; the backtest runs its own simulation over many days.

Rules (from the intraday blueprint):
- Stocks: universe.csv in this folder (Nifty 100 members). Each stock trades at most once a day.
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
- Costs: slippage on every fill, plus brokerage, STT, exchange, SEBI, stamp duty and GST (utils.costs.charges).
"""

from datetime import datetime, timedelta
from datetime import time as clock
from pathlib import Path

import pandas as pd

from strategies.orb_alerts.indicators import atr, vwap
from utils.costs.charges import intraday_order_charges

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


def fyers_symbol(symbol):
    return 'NSE:NIFTY50-INDEX' if symbol == 'NIFTY' else f'NSE:{symbol}-EQ'


def follow(symbol, g, i, range_high, range_low, relvol, now=None):
    """The paper trade from signal candle i in one day's candles g: entry, stop, target, quantity and fills.

    Live (now given) it stops at the candle still forming at `now`, and the trade stays open (net None).
    In the backtest (now None) it runs to the end of the day, closing anything left at the last close.
    Returns None if the rules skip the trade.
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
        if now is not None and b['time'] + CANDLE > now:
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

    if remaining and now is None:  # the day's candles ended before the time exit
        last = g.iloc[-1]
        trade['fills'].append((remaining, last['close'] * (1 - SLIPPAGE), last['time'], 'end of data'))
        remaining = 0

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

    df holds the candles of the days before up to now, so ATR runs on from earlier days as in the backtest.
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
    """Take trades in entry order, respecting each day's trade count and loss limit. Used live and in the backtest."""
    taken = []
    for t in sorted(candidates, key=lambda t: t['entry_time']):
        today = [a for a in taken if a['day'] == t['day']]
        if len(today) >= MAX_TRADES_PER_DAY:
            continue
        closed_pnl = sum(a['net'] for a in today if a['net'] is not None and a['exit_time'] <= t['entry_time'])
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
