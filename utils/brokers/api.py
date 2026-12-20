"""Select a broker without importing its SDK until needed.

    broker = get_broker('fyers')
    broker.login()
    broker.quotes([broker.symbol('SBIN')])

Every module exposes login(fresh=False), holdings(), symbol(name, exchange='NSE'),
quotes(symbols), candles(symbol, resolution, start, end), symbol_master(segment),
and live_feed(depth_symbols, quote_symbols, on_depth, on_quote, on_error=None).
Symbols are produced by that broker's symbol() or symbol_master(), never copied
between brokers. Cash/index candles use inclusive dates, resolution in minutes or
'D', and time/open/high/low/close/volume columns, with timezone-naive IST times.
Quotes use lp, prev_close_price and volume; missing fields stay None, not zero.
Holdings use the Kite-style fields below, with quantity INCLUDING unsettled shares.
CAPABILITIES lists implemented adapters, not entitlements on the user's account.
Unsupported capabilities fail explicitly; no fallback broker or orders are used.
"""

from importlib import import_module

BROKERS = ('kite', 'dhan', 'fyers')


def get_broker(name):
    """Return the selected module; selection itself never logs in or fetches data."""
    if name not in BROKERS:
        raise ValueError(f'Unknown broker {name!r}; choose one of {BROKERS}')
    return import_module(f'utils.brokers.{name}')


def require(broker, *capabilities):
    """Check adapters before login or starting an unattended loop."""
    missing = set(capabilities) - broker.CAPABILITIES
    if missing:
        raise NotImplementedError(f'{broker.__name__}: unsupported capabilities: {", ".join(sorted(missing))}')


def holding_quantity(holding):
    """Total held shares; also accepts legacy raw Kite holdings with T1 separate."""
    return holding['quantity'] + holding.get('t1_quantity', 0)


def _holding(symbol, quantity, average, last=None, close=None):
    change = last - close if last is not None and close is not None else None
    return {'tradingsymbol': symbol, 'quantity': quantity, 'average_price': average,
            'last_price': last, 'close_price': close, 'day_change': change,
            'day_change_percentage': change / close * 100 if change is not None and close else None}
