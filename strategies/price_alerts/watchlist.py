"""The watchlist: which stocks price alerts watches and at what levels, read from watchlist.csv in this folder.

Columns: symbol (NSE), term ('short' or 'long', label only), entry (your buy price), target, stop_loss.
Leave target or stop_loss blank to watch only the other one (at least one is needed), and start a row
with # to pause it.
"""

import csv
import math

COLUMNS = ['symbol', 'term', 'entry', 'target', 'stop_loss']


def number(text):
    """Parse a price, keeping whole numbers as int so messages show 1500, not 1500.0."""
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise ValueError('Prices must be finite and positive')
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
                raise ValueError(f'{where}: entry, target and stop_loss must be finite positive numbers (target or stop_loss may be blank)') from None
            if target is None and stop_loss is None:
                raise ValueError(f'{where}: fill in a target, a stop_loss, or both')
            if target is not None and stop_loss is not None and stop_loss >= target:
                raise ValueError(f'{where}: stop_loss {stop_loss} must be below target {target}')

            stocks.append({'symbol': symbol, 'term': term, 'entry': entry, 'target': target, 'stop_loss': stop_loss})
    return stocks
