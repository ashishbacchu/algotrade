"""Telegram price alerts, as a script that runs unattended on the cloud server.

Control this strategy with the constants below: BROKER, PRICE_SOURCE, EXCHANGE, WATCHLIST,
INCLUDE_HOLDINGS, polling interval and market close. Target and stop prices live in WATCHLIST.

Watches the stocks in watchlist.csv (in this folder) and sends a Telegram message when one hits its
target or stop loss. Read-only: no orders are placed.

Each level alerts once, ever. Alerts are remembered in the strategy's databases, so a stock that is still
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
today's alerts, the stocks still being watched, and the selected broker's holdings. Stopping it early
(Ctrl+C or `pkill -f strategies/price_alerts/main.py`) sends the same summary.

Prices come from Yahoo Finance (utils.market_data.yahoo); messages go through utils.notifications.telegram, which
reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from .env. BROKER selects holdings; PRICE_SOURCE selects Yahoo or broker quotes.
This file is the run loop; the rules and message texts are in alerts.py, and reading the
watchlist is in watchlist.py.

Each run writes data/strategies/price_alerts/<start time>.log, and saves data for later analysis next to it in
data/strategies/price_alerts/<start time>.db (utils.core.run):
    runs      start and end of the run, and how it ended
    prices    every price check
    alerts    every alert sent (also what stops an alert from repeating, read from every run's database)
    holdings  a snapshot of the selected broker's holdings at the end of the run

Run it from the project root:
    .venv/bin/python strategies/price_alerts/main.py

The server's 09:10 IST weekday cron job is currently paused (commented out).
"""

import logging
import sqlite3
import time
from datetime import datetime
from datetime import time as clock
from pathlib import Path

from strategies.price_alerts.alerts import (
    LEVELS,
    alert_line,
    alert_message,
    day_summary,
    holdings_summary,
    is_hit,
    level_key,
    open_levels,
)
from strategies.price_alerts.watchlist import load_watchlist
from utils.brokers.api import get_broker, holding_quantity, require
from utils.core.run import query, start_run, try_record
from utils.market_data import yahoo
from utils.notifications.telegram import send_message, try_send

STRATEGY = 'price_alerts'  # names its folder in data/strategies/
BROKER = 'kite'  # 'kite', 'dhan' or 'fyers': holdings and, if selected, prices
PRICE_SOURCE = 'yahoo'  # 'yahoo' or 'broker'; Kite Personal cannot supply quotes
EXCHANGE = 'NSE'
INCLUDE_HOLDINGS = True
WATCHLIST = Path(__file__).with_name('watchlist.csv')
CHECK_EVERY = 60  # seconds between price checks
MARKET_CLOSE = clock(15, 30)  # stop watching and send the end-of-day summary

log = logging.getLogger(STRATEGY)


def alerted_levels():
    """level_key()s of every alert already sent, on any day, so none is sent twice."""
    try:
        return {level_key(r['symbol'], r['kind'], r['level']) for r in query(STRATEGY, 'SELECT symbol, kind, level FROM alerts')}
    except sqlite3.Error as e:
        log.warning('Could not read earlier alerts (%s); levels hit on earlier days may alert again', e)
        return set()


def seconds_to_close():
    """Seconds left until MARKET_CLOSE today (negative after the close)."""
    now = datetime.now()
    return (datetime.combine(now.date(), MARKET_CLOSE) - now).total_seconds()


def holdings_section(run_id):
    """Fetch the selected broker's normalized holdings and save the snapshot."""
    if not INCLUDE_HOLDINGS:
        return 'Disabled in strategy settings'
    try:
        holdings = get_broker(BROKER).holdings()
    except Exception as e:  # the summary should still go out if login fails
        log.warning('Holdings unavailable (%s)', type(e).__name__)
        return f'unavailable ({type(e).__name__})'

    try_record(STRATEGY, run_id, 'holdings', [
        {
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


def get_price(symbol):
    """Read the configured source; never switch sources silently after a failure."""
    if PRICE_SOURCE == 'yahoo':
        return yahoo.get_price(symbol, exchange=EXCHANGE)
    if PRICE_SOURCE != 'broker':
        raise ValueError("PRICE_SOURCE must be 'yahoo' or 'broker'")
    broker = get_broker(BROKER)
    name = broker.symbol(symbol, exchange=EXCHANGE)
    price = broker.quotes([name]).get(name, {}).get('lp')
    if price is None:
        raise RuntimeError(f'No price for {symbol} from {BROKER}')
    return price


def main():
    run_id = start_run(STRATEGY)  # also turns a stop request (pkill, timeout) into Ctrl+C
    broker = get_broker(BROKER)
    if PRICE_SOURCE not in ('broker', 'yahoo'):
        raise ValueError("PRICE_SOURCE must be 'yahoo' or 'broker'")
    require(broker, *(['holdings'] if INCLUDE_HOLDINGS else []), *(['quotes'] if PRICE_SOURCE == 'broker' else []))
    try_record(STRATEGY, run_id, 'runs', {'event': 'started'})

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
                    try_send(warning)

            for stock in [s for s in watchlist if open_levels(s, done)]:
                try:
                    price = round(get_price(stock['symbol']), 2)  # Yahoo returns float noise like 1134.599976
                except Exception as e:
                    log.warning('%s: price fetch failed (%s), retrying next round', stock['symbol'], type(e).__name__)
                    continue  # one failed fetch shouldn't stop the watch
                prices[stock['symbol']] = price
                try_record(STRATEGY, run_id, 'prices', {'symbol': stock['symbol'], 'price': price})

                hits = [(kind, level) for kind, level in open_levels(stock, done) if is_hit(kind, level, price)]
                log.info('%s (%s) %s', stock['symbol'], stock['term'], f'{price:,.2f}' + ''.join(f'  -> {LEVELS[k][1]} {lvl} hit' for k, lvl in hits))
                for kind, level in hits:
                    if not try_send(alert_message(stock, kind, price, done)):
                        continue  # sending failed: the level stays open and alerts next round
                    done.add(level_key(stock['symbol'], kind, level))
                    alerts_today.append(alert_line(stock, kind, level, price))
                    try_record(STRATEGY, run_id, 'alerts', {'kind': kind, 'level': level, 'price': price, **stock})

            time.sleep(max(0, min(CHECK_EVERY, seconds_to_close())))
    except KeyboardInterrupt:
        reason = 'stopped early'

    watching = [s['symbol'] for s in watchlist if open_levels(s, done)]
    log.info('%s. Still watching: %s', reason.capitalize(), ', '.join(watching) or 'none')
    summary = day_summary(reason, watchlist, alerts_today, done, prices, holdings_section(run_id), broker=BROKER)
    try_send(summary)
    try_record(STRATEGY, run_id, 'runs', {'event': reason, 'alerts': len(alerts_today)})
    log.info('Summary sent, exiting.\n%s', summary)


if __name__ == '__main__':
    main()
