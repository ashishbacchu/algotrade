"""Telegram price alerts, as a script that runs unattended on the cloud server.

Watches the stocks in strategies/watchlist.csv and sends a Telegram message when one hits its
target or stop loss. Read-only: no orders are placed.

Each level alerts once, ever. Alerts are remembered in the strategy's database, so a stock that is still
above its target tomorrow doesn't alert again. After a target hit the stock is still watched for its
stop loss, and the other way round. When every level of a stock has alerted, the end-of-day summary
lists it as done.

The watchlist is re-read whenever the file changes, so edits apply within a minute without a restart:
- Add a row to watch a new stock, delete it to stop watching.
- Leave target or stop_loss blank to watch only the other one (at least one is needed).
- Change a target or stop loss to watch that level again after it has alerted.
- Start a row with # to pause it.
If an edit has a mistake, the previous watchlist stays in use and Telegram says what's wrong.

At market close (15:30) it stops by itself and sends an end-of-day summary to Telegram:
today's alerts, the stocks still being watched, and your Zerodha holdings. Stopping it early
(Ctrl+C or `pkill -f strategies/price_alerts.py`) sends the same summary.

Prices come from Yahoo Finance (utils.yahoo); messages go through utils.telegram, which
reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from .env. Holdings come from utils.kite.

Each run writes logs/price_alerts/<start time>.log, and saves data for later analysis to
data/price_alerts/price_alerts.db (utils.store), all rows tagged with the run's ID (its start time):
    runs      start and end of each run, and how it ended
    prices    every price check
    alerts    every alert sent (also what stops an alert from repeating)
    holdings  a snapshot of your Zerodha holdings at the end of each run

Run it from the project root:
    .venv/bin/python strategies/price_alerts.py

On the server, cron starts it at 09:10 IST on weekdays (see `crontab -l` for the job and an explanation).
"""

import csv
import logging
import signal
import sqlite3
import time
from datetime import datetime
from datetime import time as clock
from pathlib import Path

from utils.kite import holding_quantity, holdings_summary
from utils.kite import login as kite_login
from utils.logs import setup_logging
from utils.store import query, record
from utils.telegram import send_message
from utils.yahoo import get_price

STRATEGY = 'price_alerts'  # names its log folder (logs/price_alerts/) and database (data/price_alerts/)

# Columns: symbol (NSE), term ('short' or 'long', label only), entry (your buy price), target, stop_loss
WATCHLIST = Path(__file__).with_name('watchlist.csv')
COLUMNS = ['symbol', 'term', 'entry', 'target', 'stop_loss']

# kind -> (alert title, name in messages, short name in the summary)
LEVELS = {
    'target': ('🎯 TARGET HIT', 'target', 'target'),
    'stop_loss': ('🛑 STOP LOSS HIT', 'stop loss', 'SL'),
}

CHECK_EVERY = 60  # seconds between price checks
MARKET_CLOSE = clock(15, 30)  # stop watching and send the end-of-day summary
TELEGRAM_LIMIT = 4096  # Telegram's maximum message length

log = logging.getLogger(STRATEGY)


def number(text):
    """Parse a price, keeping whole numbers as int so messages show 1500, not 1500.0."""
    value = float(text)
    return int(value) if value.is_integer() else value


def load_watchlist(path):
    """Read and check the watchlist CSV. Raises ValueError naming the first bad line."""
    stocks = []
    with open(path, newline='') as f:
        reader = csv.DictReader(f)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"missing columns: {', '.join(missing)}")

        for row in reader:
            symbol = (row['symbol'] or '').strip().upper()
            if not symbol or symbol.startswith('#'):
                continue  # blank or paused row
            where = f'line {reader.line_num} ({symbol})'

            term = (row['term'] or '').strip()
            if term not in ('short', 'long'):
                raise ValueError(f"{where}: term must be 'short' or 'long', got {term!r}")
            try:
                entry = number(row['entry'])
                target, stop_loss = (number(row[c]) if (row[c] or '').strip() else None for c in ('target', 'stop_loss'))
            except (TypeError, ValueError):
                raise ValueError(f'{where}: entry, target and stop_loss must be numbers (target or stop_loss may be blank)') from None
            if target is None and stop_loss is None:
                raise ValueError(f'{where}: fill in a target, a stop_loss, or both')
            if target is not None and stop_loss is not None and stop_loss >= target:
                raise ValueError(f'{where}: stop_loss {stop_loss} must be below target {target}')

            stocks.append({'symbol': symbol, 'term': term, 'entry': entry, 'target': target, 'stop_loss': stop_loss})
    return stocks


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


def alerted_levels():
    """level_key()s of every alert already sent, on any day, so none is sent twice."""
    try:
        return {level_key(r['symbol'], r['kind'], r['level']) for r in query(STRATEGY, 'SELECT symbol, kind, level FROM alerts')}
    except sqlite3.Error as e:
        log.warning('Could not read earlier alerts (%s); levels hit on earlier days may alert again', e)
        return set()


def notify(text):
    """Send a Telegram message, returning False instead of raising if it fails."""
    try:
        send_message(text)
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
    # timeout sends SIGTERM twice (to the script, then to its whole process group); ignore repeats while shutting down
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def seconds_to_close():
    """Seconds left until MARKET_CLOSE today (negative after the close)."""
    now = datetime.now()
    return (datetime.combine(now.date(), MARKET_CLOSE) - now).total_seconds()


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


def holdings_section(run_id):
    """Fetch Zerodha holdings, save a snapshot of them, and return them as summary text."""
    try:
        holdings = kite_login().holdings()
    except Exception as e:  # the summary should still go out if Zerodha login fails
        log.warning('Holdings unavailable (%s)', type(e).__name__)
        return f'unavailable ({type(e).__name__})'

    save('holdings', [
        {
            'run_id': run_id,
            'symbol': h['tradingsymbol'],
            'quantity': holding_quantity(h),
            'average_price': h['average_price'],
            'last_price': h['last_price'],
            'close_price': h['close_price'],  # previous day's close
            'day_change_percentage': h['day_change_percentage'],
        }
        for h in holdings
    ])
    return holdings_summary(holdings)


def day_summary(run_id, reason, watchlist, alerts_today, done, prices):
    """End-of-day Telegram text: today's alerts, stocks still being watched, stocks done, and Zerodha holdings."""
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
    parts.append('💼 Zerodha holdings:\n' + holdings_section(run_id))

    text = '\n\n'.join(parts)
    return text if len(text) <= TELEGRAM_LIMIT else text[:TELEGRAM_LIMIT - 1] + '…'


def main():
    run_id = setup_logging(STRATEGY)
    signal.signal(signal.SIGTERM, stop)
    save('runs', {'run_id': run_id, 'strategy': STRATEGY, 'event': 'started'})

    # Fails fast if Telegram isn't set up; the error is in this run's log file
    send_message('✅ Price alerts started')
    log.info('Watching %s every %ds until %s', WATCHLIST, CHECK_EVERY, MARKET_CLOSE.strftime('%H:%M'))

    watchlist = []
    file_version = None  # modification time of the watchlist last read, to re-read only after edits
    done = alerted_levels()  # level_key()s already alerted, today or on earlier days
    alerts_today = []  # short alert lines for the end-of-day summary
    prices = {}  # symbol -> last price seen, for the end-of-day summary
    reason = 'closed for the day'

    try:
        while seconds_to_close() > 0:
            version = WATCHLIST.stat().st_mtime_ns if WATCHLIST.exists() else 'missing'
            if version != file_version:
                file_version = version
                try:
                    watchlist = load_watchlist(WATCHLIST)
                    log.info('Watchlist loaded: %s', ', '.join(s['symbol'] for s in watchlist) or 'empty')
                except (OSError, ValueError) as e:
                    warning = f'⚠️ Watchlist not updated, still using the previous {len(watchlist)} stocks. {WATCHLIST.name}: {e}'
                    log.warning(warning)
                    notify(warning)

            for stock in [s for s in watchlist if open_levels(s, done)]:
                try:
                    price = round(get_price(stock['symbol']), 2)  # Yahoo returns float noise like 1134.599976
                except Exception as e:
                    log.warning('%s: price fetch failed (%s), retrying next round', stock['symbol'], type(e).__name__)
                    continue  # one failed fetch shouldn't stop the watch
                prices[stock['symbol']] = price
                save('prices', {'run_id': run_id, 'symbol': stock['symbol'], 'price': price})

                hits = [(kind, level) for kind, level in open_levels(stock, done) if is_hit(kind, level, price)]
                log.info('%s (%s) %s', stock['symbol'], stock['term'], f'{price:,.2f}' + ''.join(f'  -> {LEVELS[k][1]} {lvl} hit' for k, lvl in hits))
                for kind, level in hits:
                    if not notify(alert_message(stock, kind, price, done)):
                        continue  # sending failed: the level stays open and alerts next round
                    done.add(level_key(stock['symbol'], kind, level))
                    alerts_today.append(f"{LEVELS[kind][0].split()[0]} {stock['symbol']} {LEVELS[kind][1]} {level} hit at {price:,.2f} ({datetime.now():%H:%M})")
                    save('alerts', {'run_id': run_id, 'kind': kind, 'level': level, 'price': price, **stock})

            time.sleep(max(0, min(CHECK_EVERY, seconds_to_close())))
    except KeyboardInterrupt:
        reason = 'stopped early'

    watching = [s['symbol'] for s in watchlist if open_levels(s, done)]
    log.info('%s. Still watching: %s', reason.capitalize(), ', '.join(watching) or 'none')
    summary = day_summary(run_id, reason, watchlist, alerts_today, done, prices)
    notify(summary)
    save('runs', {'run_id': run_id, 'strategy': STRATEGY, 'event': reason, 'alerts': len(alerts_today)})
    log.info('Summary sent, exiting.\n%s', summary)


if __name__ == '__main__':
    main()
