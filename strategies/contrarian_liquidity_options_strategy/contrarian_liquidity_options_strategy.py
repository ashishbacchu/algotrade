"""Contrarian liquidity options, paper only: records the order books and sends Telegram alerts. No orders are placed.

The strategy is contrarian_liquidity_options_strategy_details.pdf in this folder. Each trading day it watches the most
traded F&O stocks (cash and futures books) and NIFTY futures through the Fyers live feed, and:
1. Records large resting orders, futures book ratios and cash volume (recorder.py), and size histograms that teach
   it what "large" means for each book. Until a book has enough history (θ2 observations from earlier sessions) it
   has no large-order threshold, so the first sessions only record.
2. Every even minute 09:16-12:58 runs the PDF's detection, admission and gates (scan.py, detection.py). At most
   one pick a day, from scans up to 11:00: a call for a BUY pick, a put for a SELL pick (trades.py).
3. Sends a paper BUY alert to Telegram with the option, its premium and the futures target and stop, and a paper
   EXIT alert when the stock future reaches either. Open paper trades carry over to the next days. Our addition:
   a trade still open is closed at 15:15 on the last trading day before the option's expiry.

Differences from the PDF, because of the free Fyers data: 5 depth levels per side instead of 20, and only the
stocks that fit the 100-symbol feed limit (FEED_SYMBOL_LIMIT). Depth messages carry no exchange time, so they are
stamped on arrival. Treat results as a test of the idea, not of the PDF's calibration.

Each run writes data/contrarian_liquidity_options_strategy/<start time>.log and saves to <start time>.db
(utils.core.run):
    runs          start and end of the run
    universe      the stocks watched today
    large_orders  large resting orders, merged per (minute, side, price)
    book          futures book ratio (total buy qty / total sell qty) every 30 s
    volume        cash volume traded so far, per minute
    size_hist     observation counts per size bucket (summed over sessions to set the thresholds)
    records       every detection record formed, with why it could not trade
    positions     paper entries;  exits: paper exits

Run it from the project root (it logs in to Fyers itself):
    .venv/bin/python strategies/contrarian_liquidity_options_strategy/contrarian_liquidity_options_strategy.py
    .venv/bin/python strategies/contrarian_liquidity_options_strategy/contrarian_liquidity_options_strategy.py --check
--check connects for CHECK_SECONDS, reports what the feed sent, and exits: use it to test the setup any time.

On the server, a cron job like this starts it at 09:05 IST on weekdays (setup takes about 2 minutes) and the script
stops by itself at 15:30:
    5 9 * * 1-5 cd /home/ubuntu/algotrade && mkdir -p data && /usr/bin/flock -n /tmp/contrarian.lock /usr/bin/timeout 400m .venv/bin/python strategies/contrarian_liquidity_options_strategy/contrarian_liquidity_options_strategy.py >> data/cron.log 2>&1
"""

import argparse
import logging
import queue
import time
from datetime import date, datetime, timedelta
from datetime import time as clock

import pandas as pd

from strategies.contrarian_liquidity_options_strategy.detection import DECISION_END, PARAMS
from strategies.contrarian_liquidity_options_strategy.recorder import HISTORY_SESSIONS, Recorder, minute_of, thresholds
from strategies.contrarian_liquidity_options_strategy.scan import scan
from strategies.contrarian_liquidity_options_strategy.trades import (
    EXPIRY_EXIT,
    choose_option,
    entry_text,
    exit_reason,
    exit_text,
    expiry_warning_text,
    last_trading_day_before,
    open_position,
)
from strategies.contrarian_liquidity_options_strategy.universe import (
    INDEX,
    fits,
    index_future,
    load_excluded,
    nearest_futures,
    pick_universe,
    symbols_needed,
)
from utils.brokers import fyers
from utils.core.run import query, start_run, try_record
from utils.notifications.telegram import send_message, try_send

STRATEGY = 'contrarian_liquidity_options_strategy'  # names its folder in data/
FEED_SYMBOL_LIMIT = 100  # Fyers Standard plan; 5,000 on Prime (then raise it to fit every F&O stock)
SCAN_START, SCAN_END = clock(9, 16), clock(12, 58)  # scans: every even minute (2.1)
MARKET_CLOSE = clock(15, 30)
HIST_EVERY = 60  # minutes between saves of the size histograms (counts since the last save)
VOLUME_DAYS = 30  # θ28: sessions in the mean daily volume
CHECK_SECONDS = 60

log = logging.getLogger(STRATEGY)


def is_trading_day(day):
    """Weekdays. NSE holidays are not known here: on a holiday the feed is quiet and nothing happens."""
    return day.weekday() < 5


class Session:
    """One day's run: feed messages in, rows and alerts out. save(table, rows), send(text) and last_price(symbol)
    are passed in, so a whole day can be replayed offline in tests."""

    def __init__(self, universe, index_symbol, master, large_size, mean_volume, excluded, positions, picked_today,
                 today, save, send, last_price, consumed=()):
        instruments = {s[venue]: (s['stock'], venue) for s in universe for venue in ('spot', 'fut')}
        instruments[index_symbol] = (INDEX, 'fut')
        self.recorder = Recorder(instruments, large_size)
        self.universe, self.master, self.today = universe, master, today
        self.mean_volume, self.excluded = mean_volume, excluded
        self.positions = {p['position_id']: p for p in positions}  # open paper trades, from any day
        self.picked = picked_today
        self.consumed = set(consumed)
        self.save, self.send, self.last_price = save, send, last_price
        self.last_minute = None
        self.formed = 0
        self.warned = set()

    # ---- messages

    def on_depth(self, msg, now):
        self.recorder.on_depth(msg, now)

    def on_quote(self, msg, now):
        self.recorder.on_quote(msg, now)
        if msg.get('ltp'):
            self.check_exits(msg['symbol'], msg['ltp'], now)

    def check_exits(self, future, price, now):
        for position in [p for p in self.positions.values() if p['future'] == future]:
            reason = exit_reason(position, price)
            if reason:
                self.close(position, reason, price, now)

    # ---- once a minute

    def tick(self, now):
        minute = minute_of(now)
        if minute == self.last_minute:
            return
        self.last_minute = minute
        for table, rows in self.recorder.flush(now).items():
            if rows:
                self.save(table, rows)
        if (minute.hour * 60 + minute.minute) % HIST_EVERY == 0:
            self.save('size_hist', self.recorder.histogram_rows(now))
        if minute.minute % 2 == 0 and SCAN_START <= minute.time() <= SCAN_END and self.recorder.large_size:
            self.scan(minute)
        self.expiry_exits(now)

    def scan(self, scan_time):
        formed, eligible = scan(self.recorder, self.universe, scan_time, self.consumed, self.excluded, self.mean_volume)
        self.formed += len(formed)
        for s, record, why in formed:
            log.info('%s record %s %s, strength %.1f: %s', s['stock'], record.pressure, record.direction,
                     record.strength, why or 'eligible')
            self.save('records', {
                'stock': s['stock'], 'scan_time': f'{scan_time:%H:%M}', 'pressure': record.pressure,
                'direction': record.direction, 'tau': f'{record.tau:%H:%M}', 'strength': round(record.strength, 1),
                'r_sig': record.r_sig, 'nsn': record.nsn, 'ret_dom_pct': round(record.ret_dom_pct, 2),
                'why_not': why,
            })
        if self.picked or scan_time.time() > DECISION_END:
            return
        for s, record in eligible:
            if self.publish(s, record, scan_time):
                return

    def publish(self, s, record, now):
        """The option creation guards (5.2) and the paper entry; False to try the next eligible record."""
        if any(p['stock'] == s['stock'] for p in self.positions.values()):
            return False  # an open option on this underlying already
        cash = self.recorder.quotes.get(s['spot'], {}).get('ltp')
        option = choose_option(self.master, s['stock'], record.direction, cash, self.today) if cash else None
        if option is None:
            log.warning('%s: no option to name (cash price %s)', s['stock'], cash)
            return False
        future = self.barrier_future(s, option['expiry'])
        fut_price = self.recorder.quotes.get(future, {}).get('ltp') if future == s['fut'] else None
        try:
            fut_price = fut_price or self.last_price(future)
            premium = self.last_price(option['symbol'])
        except Exception as e:
            log.warning('%s: quote failed (%s)', s['stock'], e)
            return False
        if not premium or not fut_price:
            return False
        position = open_position(s['stock'], record, option, premium, future, fut_price, now)
        self.positions[position['position_id']] = position
        self.picked = True
        self.save('positions', position)
        self.send(entry_text(position, record, option))
        return True

    def barrier_future(self, s, option_expiry):
        """The stock future the exit watches: the nearest one that lives at least as long as the option."""
        rows = self.master[(self.master['instrument_type'] == 13) & (self.master['underlying'] == s['stock'])]
        lasting = sorted((e, sym) for e, sym in zip(rows['expiry'], rows['symbol'], strict=True)
                         if datetime.fromtimestamp(int(e)).date() >= option_expiry)
        return lasting[0][1] if lasting else s['fut']

    def poll_exits(self, now):
        """Futures not on the feed (a barrier future of a later month) are checked by quote once a minute."""
        watched = {s['fut'] for s in self.universe}
        for future in {p['future'] for p in self.positions.values()} - watched:
            try:
                price = self.last_price(future)
            except Exception as e:
                log.warning('%s quote failed (%s)', future, e)
                continue
            if price:
                self.check_exits(future, price, now)

    def expiry_exits(self, now):
        for position in list(self.positions.values()):
            expiry = date.fromisoformat(position['expiry'])
            exit_day = last_trading_day_before(expiry, is_trading_day)
            if now.date() > exit_day or (now.date() == exit_day and now.time() >= EXPIRY_EXIT):
                self.close(position, 'expiry', None, now)
            elif now.date() == last_trading_day_before(exit_day, is_trading_day) and position['position_id'] not in self.warned:
                self.warned.add(position['position_id'])
                self.send(expiry_warning_text(position, exit_day))

    def close(self, position, reason, fut_price, now):
        try:
            premium = self.last_price(position['option'])
        except Exception as e:
            log.warning('%s premium unavailable (%s)', position['option'], e)
            premium = None
        self.positions.pop(position['position_id'], None)
        self.save('exits', {'position_id': position['position_id'], 'reason': reason, 'future_price': fut_price,
                            'exit_premium': premium, 'exit_time': f'{now:%Y-%m-%d %H:%M:%S}'})
        if premium is None:
            self.send(f"⚠️ PAPER EXIT {position['stock']} {position['type']} ({reason}): premium unavailable, "
                      f"P&L not computed.")
        else:
            self.send(exit_text(position, reason, fut_price, premium))

    def finish(self, now, reason):
        for table, rows in self.recorder.flush(now + timedelta(minutes=1)).items():
            if rows:
                self.save(table, rows)
        self.save('size_hist', self.recorder.histogram_rows(now))
        counts = self.recorder.counts
        ready = len(self.recorder.large_size)
        books = 2 * len(self.universe) * 2 + 2  # (spot, fut) x (bid, ask) per stock, plus NIFTY's two sides
        large = sum(len(v) for v in self.recorder.large.values())
        open_lines = [f"{p['stock']} {p['strike']:g} {p['type']} (from {p['entry_time'][:10]})" for p in self.positions.values()]
        return '\n'.join([
            f"📊 Contrarian options (paper): {reason} ({now:%d %b %H:%M})",
            f"Watched {len(self.universe)} stocks + NIFTY futures. Feed: {counts['depth']:,} depth and "
            f"{counts['quote']:,} quote messages.",
            f"Large-order thresholds ready for {ready} of {books} book sides"
            + ('' if ready else ' (still learning: recording only)') + f"; {large:,} large-order minutes recorded.",
            f"Records formed today: {self.formed}. Pick: {'yes' if self.picked else 'none'}.",
            'Open paper trades: ' + (', '.join(open_lines) or 'none'),
        ])


# ---------------------------------------------------------------- setup

def parse_time(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M:%S')


def mean_daily_volumes(universe, today):
    """{stock: mean cash volume over the last VOLUME_DAYS sessions}, from Fyers daily candles (cached)."""
    out = {}
    for s in universe:
        try:
            df = fyers.candles(s['spot'], 'D', today - timedelta(days=2 * VOLUME_DAYS), today - timedelta(days=1))
        except RuntimeError as e:
            log.warning('%s daily volume: %s', s['stock'], e)
            continue
        volumes = df['volume'].tail(VOLUME_DAYS) if not df.empty else []
        if len(volumes):
            out[s['stock']] = float(pd.Series(volumes).mean())
    return out


def large_order_sizes(today):
    """Thresholds from the size histograms of the last HISTORY_SESSIONS sessions before today."""
    since = today - timedelta(days=45)  # comfortably more than HISTORY_SESSIONS trading days
    rows = query(STRATEGY, 'SELECT day, stock, venue, side, bucket, count FROM size_hist WHERE day >= ? AND day < ?',
                 (f'{since}', f'{today}'))
    recent = sorted({r['day'] for r in rows})[-HISTORY_SESSIONS:]
    return thresholds([r for r in rows if r['day'] in recent], PARAMS['large_quantile'], PARAMS['quantile_min_observations'])


def open_positions():
    exited = {r['position_id'] for r in query(STRATEGY, 'SELECT position_id FROM exits')}
    return [r for r in query(STRATEGY, 'SELECT * FROM positions') if r['position_id'] not in exited]


def todays(table, today, column='time'):
    return [r for r in query(STRATEGY, f'SELECT * FROM {table}') if str(r.get(column, '')).startswith(f'{today}')]


def build_session(run_id, today):
    master = fyers.symbol_master('NSE_FO')
    excluded = load_excluded()
    futures = nearest_futures(master, today)
    candidates = [row['symbol'] for stock, row in futures.items() if stock not in excluded]
    traded = {sym: q.get('lp', 0) * q.get('volume', 0) for sym, q in fyers.quotes(candidates).items()}
    universe = pick_universe(master, today, excluded, fits(len(candidates), FEED_SYMBOL_LIMIT), traded)
    index_symbol = index_future(master, today)
    try_record(STRATEGY, run_id, 'universe', [{**s, 'fut_expiry': s['fut_expiry'].isoformat()} for s in universe])

    def save(table, rows):
        try_record(STRATEGY, run_id, table, rows)

    def last_price(symbol):
        return fyers.quotes([symbol]).get(symbol, {}).get('lp')

    positions = open_positions()
    session = Session(
        universe, index_symbol, master, large_order_sizes(today), mean_daily_volumes(universe, today), excluded,
        positions, picked_today=any(p['entry_time'].startswith(f'{today}') for p in query(STRATEGY, 'SELECT * FROM positions')),
        today=today, save=save, send=try_send, last_price=last_price,
        consumed={r['stock'] for r in query(STRATEGY, 'SELECT stock, scan_time FROM records') if r['run_id'][:10] == f'{today}'},
    )
    session.recorder.load(todays('large_orders', today), todays('book', today), todays('volume', today), parse_time)
    return session, symbols_needed(universe, index_symbol)


def main():
    parser = argparse.ArgumentParser(description='Contrarian liquidity options: recorder and paper alerts')
    parser.add_argument('--check', action='store_true', help=f'connect for {CHECK_SECONDS} s, report, and exit')
    args = parser.parse_args()

    run_id = start_run(STRATEGY)
    today = date.today()
    try_record(STRATEGY, run_id, 'runs', {'event': 'check' if args.check else 'started'})
    session, (depth_symbols, quote_symbols) = build_session(run_id, today)
    messages, errors = queue.Queue(), []
    feed = fyers.live_feed(depth_symbols, quote_symbols, lambda m: messages.put(('depth', m)),
                           lambda m: messages.put(('quote', m)), lambda e: errors.append(e) or log.warning('Feed: %s', e))
    ready = len(session.recorder.large_size)
    log.info('Watching %d stocks (%d feed symbols); thresholds for %d book sides', len(session.universe),
             len(set(depth_symbols) | set(quote_symbols)), ready)
    if not args.check:
        send_message(f"✅ Contrarian options (paper) started: {len(session.universe)} stocks, "
                     + (f'{ready} book sides ready' if ready else 'recording only (learning large-order sizes)'))

    stop_at = datetime.now() + timedelta(seconds=CHECK_SECONDS) if args.check else datetime.combine(today, MARKET_CLOSE)
    reason = 'closed for the day'
    last_poll = None
    try:
        while datetime.now() < stop_at:
            batch = []
            try:
                batch.append(messages.get(timeout=0.5))
                while len(batch) < 10_000:  # everything waiting, stamped with one arrival time
                    batch.append(messages.get_nowait())
            except queue.Empty:
                pass
            now = datetime.now()
            for kind, msg in batch:
                (session.on_depth if kind == 'depth' else session.on_quote)(msg, now)
            session.tick(now)
            if last_poll != minute_of(now):
                last_poll = minute_of(now)
                session.poll_exits(now)
    except KeyboardInterrupt:
        reason = 'stopped early'
    finally:
        feed.close_connection()

    summary = session.finish(datetime.now(), 'feed check' if args.check else reason)
    if errors:
        summary += f"\nFeed errors: {len(errors)}, first: {str(errors[0])[:300]}"
    log.info('%s', summary)
    if args.check:
        print(summary)
    else:
        try_send(summary)
    try_record(STRATEGY, run_id, 'runs', {'event': reason, 'depth_messages': session.recorder.counts['depth'],
                                          'quote_messages': session.recorder.counts['quote'], 'errors': len(errors)})


if __name__ == '__main__':
    main()
