"""Price alert rules and texts: which levels are hit or done, and the Telegram messages.

A level is a stock's target or stop loss. Each level alerts once, ever: level_key() identifies it,
so a changed level counts as a new one and is watched again.
"""

from datetime import datetime

from utils.brokers.api import holding_quantity
from utils.notifications.telegram import MAX_LENGTH

# kind -> (alert title, name in messages, short name in the summary)
LEVELS = {
    'target': ('🎯 TARGET HIT', 'target', 'target'),
    'stop_loss': ('🛑 STOP LOSS HIT', 'stop loss', 'SL'),
}


def level_key(symbol, kind, level):
    """Identifies one alert. The same symbol, kind and level never alerts twice; a changed level is a new alert."""
    return symbol, kind, float(level)


def open_levels(stock, done):
    """The stock's filled-in levels that haven't alerted yet, as (kind, level) pairs."""
    return [
        (kind, stock[kind])
        for kind in LEVELS
        if stock[kind] is not None and level_key(stock['symbol'], kind, stock[kind]) not in done
    ]


def is_hit(kind, level, price):
    return price >= level if kind == 'target' else price <= level


def alert_message(stock, kind, price, done):
    """The Telegram alert for one level, saying which other level (if any) is still being watched."""
    title, name, _ = LEVELS[kind]
    change = (price / stock['entry'] - 1) * 100  # % gain or loss from entry
    text = f"{title}: {stock['symbol']} ({stock['term']}-term) at {price:,.2f} ({name} {stock[kind]}, {change:+.2f}% from entry {stock['entry']})"
    others = [f'{LEVELS[k][1]} {level}' for k, level in open_levels(stock, done) if k != kind]
    return text + (f'. Still watching {others[0]}.' if others else '')


def alert_line(stock, kind, level, price):
    """One short line for an alert, for the end-of-day summary."""
    return f"{LEVELS[kind][0].split()[0]} {stock['symbol']} {LEVELS[kind][1]} {level} hit at {price:,.2f} ({datetime.now():%H:%M})"


def watch_line(stock, price, done):
    """One summary line: price, % from entry, then each level with its distance, or ✓ if it has alerted."""
    if price is None:  # done stocks aren't checked; for others the price fetch failed all day
        parts = [stock['symbol'] if not open_levels(stock, done) else f"{stock['symbol']}: no price today"]
    else:
        parts = [f"{stock['symbol']} {price:,.2f} ({(price / stock['entry'] - 1) * 100:+.1f}% from entry)"]
    for kind in LEVELS:
        level, short = stock[kind], LEVELS[kind][2]
        if level is None:
            continue
        if level_key(stock['symbol'], kind, level) in done:
            parts.append(f'{short} {level} ✓')
        elif price is None:
            parts.append(f'{short} {level}')
        else:
            parts.append(f'{short} {level} ({(level / price - 1) * 100:+.1f}%)')
    return ' · '.join(parts)


def rupees(amount, sign=False):
    """Format whole rupees with Indian grouping, e.g. 1536539 -> '₹15,36,539' (sign=True adds '+' to gains)."""
    amount = round(amount)
    digits = str(abs(amount))
    head, tail = digits[:-3], digits[-3:]
    groups = [head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]  # pairs of digits above the thousands
    prefix = '-' if amount < 0 else ('+' if sign else '')
    return prefix + '₹' + ','.join(groups + [tail])


def holdings_summary(holdings):
    """Normalized holdings as text; never invent prices a broker does not supply."""
    lines, invested, value, today = [], 0, 0, 0
    missing_prices = missing_change = False
    for h in sorted(holdings, key=lambda h: h['tradingsymbol']):
        qty = holding_quantity(h)
        if not qty:
            continue
        cost = qty * h['average_price']
        invested += cost
        if h['last_price'] is None:
            missing_prices = True
            lines.append(f"{h['tradingsymbol']} ×{qty}  average {h['average_price']:,.2f} · live price unavailable")
            continue
        value += qty * h['last_price']
        missing_change |= h['day_change'] is None
        today += qty * (h['day_change'] or 0)
        pnl = (h['last_price'] / h['average_price'] - 1) * 100 if h['average_price'] else 0
        change = f"{h['day_change_percentage']:+.1f}%" if h['day_change_percentage'] is not None else 'unavailable'
        lines.append(f"{h['tradingsymbol']} ×{qty}  {h['last_price']:,.2f}  P&L {pnl:+.1f}%  today {change}")

    if not lines:
        return 'No holdings'
    if missing_prices:
        return '\n'.join([f'Invested {rupees(invested)} · Total valuation unavailable (missing prices)'] + lines)
    pnl = value - invested
    totals = [
        f'Invested {rupees(invested)} · Value {rupees(value)}',
        f'P&L {rupees(pnl, sign=True)} ({pnl / invested * 100 if invested else 0:+.1f}%) · Today '
        + ('unavailable' if missing_change else rupees(today, sign=True)),
    ]
    return '\n'.join(totals + lines)


def day_summary(reason, watchlist, alerts_today, done, prices, holdings, broker='kite'):
    """End-of-day Telegram text: today's alerts, stocks still being watched, stocks done, and the holdings text."""
    watching = [s for s in watchlist if open_levels(s, done)]
    finished = [s for s in watchlist if not open_levels(s, done)]
    parts = [f"📊 Price alerts: {reason} ({datetime.now():%d %b %H:%M})"]
    parts.append('Alerts today:\n' + ('\n'.join(alerts_today) or 'none'))
    parts.append('Still watching:\n' + ('\n'.join(watch_line(s, prices.get(s['symbol']), done) for s in watching) or 'none'))
    if finished:
        parts.append(
            'Done, every level has alerted (change a level to watch it again, or remove the row):\n'
            + '\n'.join(watch_line(s, prices.get(s['symbol']), done) for s in finished)
        )
    label = {'kite': 'Zerodha', 'dhan': 'Dhan', 'fyers': 'Fyers'}[broker]
    parts.append(f'💼 {label} holdings:\n' + holdings)

    text = '\n\n'.join(parts)
    return text if len(text) <= MAX_LENGTH else text[:MAX_LENGTH - 1] + '…'
