"""Contrarian liquidity options, paper only: records the order books and sends Telegram alerts. No orders are placed.

Control this strategy here: BROKER, inputs, session/recorder settings and every PARAMS threshold below.
The normalized derivatives master and depth feed currently support Fyers only; unsupported brokers fail before login.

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

Session logic lives in session.py; this file owns setup, scheduling and the feed loop.

Differences from the PDF, because of the free Fyers data: 5 depth levels per side instead of 20, and only the
stocks that fit the 100-symbol feed limit (FEED_SYMBOL_LIMIT). Depth messages carry no exchange time, so they are
stamped on arrival. Treat results as a test of the idea, not of the PDF's calibration.

Each run writes data/strategies/contrarian_liquidity_options_strategy/<start time>.log and saves to <start time>.db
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
    .venv/bin/python strategies/contrarian_liquidity_options_strategy/main.py
    .venv/bin/python strategies/contrarian_liquidity_options_strategy/main.py --check
--check connects for CHECK_SECONDS, reports what the feed sent, and exits: use it to test the setup any time.
It records feed observations but does not scan for trades, close positions or send paper trade alerts.

On the server, a cron job like this starts it at 09:05 IST on weekdays (setup takes about 2 minutes) and the script
stops by itself at 15:30:
    5 9 * * 1-5 cd /home/ubuntu/algotrade && mkdir -p data && /usr/bin/flock -n /tmp/contrarian.lock /usr/bin/timeout 400m .venv/bin/python strategies/contrarian_liquidity_options_strategy/main.py >> data/cron.log 2>&1
"""

import argparse
import logging
import queue
from datetime import date, datetime, timedelta
from datetime import time as clock
from pathlib import Path

import pandas as pd

from strategies.contrarian_liquidity_options_strategy.recorder import minute_of, thresholds
from strategies.contrarian_liquidity_options_strategy.session import Session
from strategies.contrarian_liquidity_options_strategy.trades import is_trading_day
from strategies.contrarian_liquidity_options_strategy.universe import (
    fits,
    index_future,
    load_excluded,
    nearest_futures,
    pick_universe,
    symbols_needed,
)
from utils.brokers.api import get_broker, require
from utils.core.run import query, start_run, try_record
from utils.notifications.telegram import try_send

BROKER = 'fyers'  # currently the only implemented normalized depth-feed / derivatives-master adapter
INDEX = 'NIFTY'
EXCLUDED = Path(__file__).with_name('excluded.csv')
MARKET_OPEN = clock(9, 15)
DECISION_END = clock(11, 0)  # only one paper pick per day, no entries after this time
EXPIRY_EXIT = clock(15, 15)
BOOK_EVERY = 30  # seconds between futures book-ratio samples
BUCKET = 1.05  # histogram bucket ratio; historical rows must use the same ratio
HISTORY_SESSIONS = 20
HISTORY_LOOKBACK_DAYS = 45
SCAN_EVERY_MINUTES = 2
FEED_POLL_SECONDS = 0.5
FEED_BATCH_SIZE = 10_000

PARAMS = {
    # Large-order streams (2.3)
    'large_quantile': 0.85,  # θ1
    'quantile_min_observations': 150_000,  # θ2
    # Cumulative imbalance path (4.1-4.5)
    'primary_threshold': 12,  # θ3
    'secondary_level': 7,  # θ4
    'dead_band': 3,  # θ5
    'min_series_length': 14,  # θ6
    'one_sided_floor': 0.70,  # θ7
    'retracement_ceiling': 35,  # θ8, percent
    'monotonicity_floor': 0.55,  # θ9
    'zero_crossing_allowance': 4,  # θ10
    'major_reversal_allowance': 4,  # θ11
    'major_reversal_magnitude': 3.5,  # θ12
    'smoothness_floor': 0.35,  # θ13
    'zero_crossing_half_band': 0.8,  # θ14
    'onset_level': 4,  # θ15
    'smoothness_scale': 3,  # θ16
    'opposition_floor': 6,  # θ17
    'overcome_multiplier': 8,  # θ18
    'small_opposition_ceiling': 12,  # θ19
    'alt_overcome_multiplier': 3,  # θ20
    'min_paired_length': 8,  # θ21
    # Stock-futures book and participation (4.7)
    'book_upper': 1.25,  # θ22
    'book_lower': 0.78,  # θ23
    'recency_tilt': 1.5,  # θ24
    'alignment_grace_min': 12,  # θ25
    'participation_floor': 0.18,  # θ26
    'participation_pace': 2,  # θ27
    'participation_lookback_days': 30,  # θ28
    'participation_window_min': 25,  # θ29
    # NIFTY futures regime (4.8)
    'index_dominance': 6,  # θ30
    'index_min_observations': 5,  # θ31
    # Admission (4.10)
    'strength_admit': 72,  # θ32
    'strength_tolerance': 68,  # θ33
    'lenient_long': 0.85,  # θ34
    'lenient_short': 1.18,  # θ35
    # Gates (5.1)
    'price_band_pct': 7,  # θ36
    'slots_per_direction': 3,  # θ38
    # Option and exit (3.6, 8.1)
    'expiry_roll_days': 3,  # θ39
    'futures_target': 0.013,  # θ59
    'futures_stop': 0.021,  # θ60
}

STRATEGY = 'contrarian_liquidity_options_strategy'  # names its folder in data/strategies/
FEED_SYMBOL_LIMIT = 100  # Fyers Standard plan; 5,000 on Prime (then raise it to fit every F&O stock)
SCAN_START, SCAN_END = clock(9, 16), clock(12, 58)  # scans: every even minute (2.1)
MARKET_CLOSE = clock(15, 30)
HIST_EVERY = 60  # minutes between saves of the size histograms (counts since the last save)
CHECK_SECONDS = 60

log = logging.getLogger(STRATEGY)


def rule_parameters():
    """One snapshot for detection, option selection and exit barriers."""
    return {**PARAMS, "market_open": MARKET_OPEN, "decision_end": DECISION_END, "index": INDEX,
            "session_minutes": (MARKET_CLOSE.hour * 60 + MARKET_CLOSE.minute) - (MARKET_OPEN.hour * 60 + MARKET_OPEN.minute)}


def session_settings():
    """Runtime settings for a session; no second set of defaults in the session module."""
    return {name: globals()[name] for name in (
        'SCAN_START', 'SCAN_END', 'SCAN_EVERY_MINUTES', 'HIST_EVERY', 'EXPIRY_EXIT', 'BUCKET', 'BOOK_EVERY',
    )}


# ---------------------------------------------------------------- setup

def parse_time(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M:%S')


def mean_daily_volumes(universe, today, broker=None):
    """{stock: mean cash volume over the last volume_days sessions}, from Fyers daily candles (cached)."""
    broker = broker or get_broker(BROKER)
    volume_days = PARAMS['participation_lookback_days']
    out = {}
    for s in universe:
        try:
            df = broker.candles(s['spot'], 'D', today - timedelta(days=2 * volume_days), today - timedelta(days=1))
        except RuntimeError as e:
            log.warning('%s daily volume: %s', s['stock'], e)
            continue
        volumes = df['volume'].tail(volume_days) if not df.empty else []
        if len(volumes):
            out[s['stock']] = float(pd.Series(volumes).mean())
    return out


def large_order_sizes(today):
    """Thresholds from the size histograms of the last HISTORY_SESSIONS sessions before today."""
    since = today - timedelta(days=HISTORY_LOOKBACK_DAYS)  # comfortably more than HISTORY_SESSIONS trading days
    rows = query(STRATEGY, 'SELECT * FROM size_hist WHERE day >= ? AND day < ?',
                 (f'{since}', f'{today}'))
    recent = sorted({r['day'] for r in rows})[-HISTORY_SESSIONS:]
    return thresholds([r for r in rows if r['day'] in recent], PARAMS['large_quantile'], PARAMS['quantile_min_observations'], bucket_base=BUCKET)


def open_positions():
    exited = {r['position_id'] for r in query(STRATEGY, 'SELECT position_id FROM exits')}
    return [r for r in query(STRATEGY, 'SELECT * FROM positions') if r['position_id'] not in exited]


def todays(table, today, column='time'):
    return [r for r in query(STRATEGY, f'SELECT * FROM {table}') if str(r.get(column, '')).startswith(f'{today}')]


def build_session(run_id, today, broker=None, *, paper_trading=True):
    broker = broker or get_broker(BROKER)
    require(broker, 'candles', 'quotes', 'symbol_master', 'live_feed')
    master = broker.symbol_master('NSE_FO')
    excluded = load_excluded(EXCLUDED)
    futures = nearest_futures(master, today)
    candidates = [row['symbol'] for stock, row in futures.items() if stock not in excluded]
    traded = {sym: q.get('lp', 0) * q.get('volume', 0) for sym, q in broker.quotes(candidates).items()}
    universe = pick_universe(master, today, excluded, fits(len(candidates), FEED_SYMBOL_LIMIT), traded)
    index_symbol = index_future(master, today, index=INDEX)
    try_record(STRATEGY, run_id, 'universe', [{**s, 'fut_expiry': s['fut_expiry'].isoformat()} for s in universe])

    def save(table, rows):
        try_record(STRATEGY, run_id, table, rows)

    def last_price(symbol):
        return broker.quotes([symbol]).get(symbol, {}).get('lp')

    positions = open_positions()
    session = Session(
        universe, index_symbol, master, large_order_sizes(today), mean_daily_volumes(universe, today, broker), excluded,
        positions, picked_today=any(p['entry_time'].startswith(f'{today}') for p in query(STRATEGY, 'SELECT * FROM positions')),
        today=today, save=save, send=try_send, last_price=last_price,
        p=rule_parameters(), runtime=session_settings(),
        paper_trading=paper_trading,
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
    broker = get_broker(BROKER)
    require(broker, 'candles', 'quotes', 'symbol_master', 'live_feed')
    broker.login()
    session, (depth_symbols, quote_symbols) = build_session(run_id, today, broker, paper_trading=not args.check)
    messages, errors = queue.Queue(), []
    feed = broker.live_feed(depth_symbols, quote_symbols, lambda m: messages.put(('depth', m)),
                           lambda m: messages.put(('quote', m)), lambda e: errors.append(e) or log.warning('Feed: %s', e))
    ready = len(session.recorder.large_size)
    log.info('Watching %d stocks (%d feed symbols); thresholds for %d book sides', len(session.universe),
             len(set(depth_symbols) | set(quote_symbols)), ready)
    if not args.check:
        try_send(f"✅ Contrarian options (paper) started: {len(session.universe)} stocks, "
                 + (f'{ready} book sides ready' if ready else 'recording only (learning large-order sizes)'))

    stop_at = datetime.now() + timedelta(seconds=CHECK_SECONDS) if args.check else datetime.combine(today, MARKET_CLOSE)
    reason = 'closed for the day'
    last_poll = None
    try:
        while datetime.now() < stop_at:
            batch = []
            try:
                batch.append(messages.get(timeout=FEED_POLL_SECONDS))
                while len(batch) < FEED_BATCH_SIZE:  # everything waiting, stamped with one arrival time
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
