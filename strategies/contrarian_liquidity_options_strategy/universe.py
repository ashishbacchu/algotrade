"""Which instruments to watch: the F&O stocks, their futures and options, and NIFTY futures.

The strategy scans F&O stocks on two order books each: the cash share (venue 'spot') and the nearest stock future
(venue 'fut'). NIFTY futures are watched for the index regime only. Automobile and IT stocks (excluded.csv) are
never traded (gate 5.1), so they are left out of the watch list to save feed symbols.

The free Fyers plan streams 100 symbols in total, so the watch list is the most traded stocks that fit:
two symbols per stock plus NIFTY futures.
"""

import csv
from datetime import datetime

STOCK_FUTURE, INDEX_FUTURE, STOCK_OPTION = 13, 11, 15  # instrument_type in the symbol master


def load_excluded(path=None):
    """The sector exclusion set 𝔅: symbols that are recorded but never traded."""
    if path is None:
        from strategies.contrarian_liquidity_options_strategy.main import EXCLUDED
        path = EXCLUDED
    with open(path, newline='') as f:
        return {row['symbol'].strip().upper() for row in csv.DictReader(f) if row['symbol'].strip()}


def expiry_date(epoch):
    return datetime.fromtimestamp(int(epoch)).date()


def nearest_futures(master, today, instrument_type=STOCK_FUTURE):
    """{underlying: master row (dict) of its nearest future that hasn't expired}."""
    rows = master[(master['instrument_type'] == instrument_type) & (master['expiry'] > 0)]
    nearest = {}
    for row in rows.to_dict('records'):
        if expiry_date(row['expiry']) < today:
            continue
        best = nearest.get(row['underlying'])
        if best is None or row['expiry'] < best['expiry']:
            nearest[row['underlying']] = row
    return nearest


def cash_symbol(stock):
    return f'NSE:{stock}-EQ'


def pick_universe(master, today, excluded, size, traded_value, keep=()):
    """The stocks to watch today, most traded first, as dicts with stock, spot and fut symbols, lot and fut expiry.

    traded_value: {future symbol: rupees traded on the last session}, used only to rank.
    keep: stocks that must be watched whatever their rank (open positions, so their exits are seen).
    """
    futures = nearest_futures(master, today)
    candidates = [s for s in futures if s not in excluded or s in keep]
    ranked = sorted(candidates, key=lambda s: (s not in keep, -traded_value.get(futures[s]['symbol'], 0), s))
    return [
        {'stock': s, 'spot': cash_symbol(s), 'fut': futures[s]['symbol'], 'lot': int(futures[s]['lot_size']),
         'fut_expiry': expiry_date(futures[s]['expiry'])}
        for s in ranked[:size]
    ]


def index_future(master, today, index=None):
    """The nearest NIFTY future's symbol."""
    if index is None:
        from strategies.contrarian_liquidity_options_strategy.main import INDEX
        index = INDEX
    return nearest_futures(master, today, INDEX_FUTURE)[index]['symbol']


def option_contracts(master, stock, opt_type, expiry):
    """{strike: (symbol, lot size)} of a stock's options of one type and expiry."""
    rows = master[(master['instrument_type'] == STOCK_OPTION) & (master['underlying'] == stock)
                  & (master['option_type'] == opt_type)]
    return {float(r['strike']): (r['symbol'], int(r['lot_size']))
            for r in rows.to_dict('records') if expiry_date(r['expiry']) == expiry}


def option_expiries(master, stock):
    rows = master[(master['instrument_type'] == STOCK_OPTION) & (master['underlying'] == stock)]
    return sorted({expiry_date(e) for e in rows['expiry']})


def symbols_needed(universe, index_symbol):
    """(depth symbols, quote symbols): both books of every stock plus NIFTY futures, depth and quotes for each."""
    symbols = [s[venue] for s in universe for venue in ('spot', 'fut')] + [index_symbol]
    return symbols, symbols


def fits(n_stocks, limit):
    """How many stocks fit a feed limit counted in symbols: two per stock plus NIFTY futures."""
    return min(n_stocks, max(0, (limit - 1) // 2))
