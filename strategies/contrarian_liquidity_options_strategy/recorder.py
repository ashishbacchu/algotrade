"""Turns the live feed into the data the detector reads, and into rows to save (sections 2.3-2.5 of the PDF).

For every depth message it compares each level with the previous snapshot of that book. A level that is new at its
price, or whose size or order count changed, is one observation (change-point admission, Definition 2.3). Every
observation goes into a size histogram, from which later sessions learn what "large" means for that stock, side
and venue. An observation bigger than the large-order threshold is also a large order, stamped to the minute and
merged with others at the same (minute, side, price) by summing quantities, as the PDF's persistence batches do.

Quotes give the futures book ratio r = total buy qty / total sell qty (sampled every BOOK_EVERY seconds) and the
cash volume traded so far today, kept per minute for the participation test.

The feed has 5 levels per side (the PDF uses 20), so orders deeper in the book are not seen.
"""

import math
from collections import Counter, defaultdict

from strategies.contrarian_liquidity_options_strategy.detection import aggregate

def _bucket_base(base):
    if base is None:
        from strategies.contrarian_liquidity_options_strategy.main import BUCKET
        base = BUCKET
    if base <= 1:
        raise ValueError("BUCKET must be greater than one")
    return base


def bucket(size, base=None):
    return math.floor(math.log(size, _bucket_base(base)))


def thresholds(hist_rows, quantile, min_observations, bucket_base=None):
    """{(stock, venue, side): size} above which a displayed level is a large order (θ1, θ2).

    hist_rows are saved histogram rows (stock, venue, side, bucket, count) from earlier sessions. A book with
    fewer than min_observations observations gets no threshold, so it records no large orders yet.
    """
    base = _bucket_base(bucket_base)
    counts = defaultdict(Counter)
    for r in hist_rows:
        if r.get("bucket_base", 1.05) != base:
            raise ValueError("Histogram bucket ratio differs from BUCKET; do not mix calibrations")
        counts[(r['stock'], r['venue'], r['side'])][int(r['bucket'])] += int(r['count'])
    out = {}
    for key, c in counts.items():
        total = sum(c.values())
        if total < min_observations:
            continue
        seen = 0
        for b in sorted(c):
            seen += c[b]
            if seen >= quantile * total:
                out[key] = base ** (b + 1)  # the top of the bucket holding the quantile
                break
    return out


def minute_of(when):
    return when.replace(second=0, microsecond=0)


class Recorder:
    """The session-to-date picture of every watched book. Feed it messages; flush() returns rows to save."""

    def __init__(self, instruments, large_size, bucket_base=None, book_every=None):
        self.bucket_base = _bucket_base(bucket_base)
        if book_every is None:
            from strategies.contrarian_liquidity_options_strategy.main import BOOK_EVERY
            book_every = BOOK_EVERY
        self.book_every = book_every
        self.instruments = instruments  # feed symbol -> (stock, venue)
        self.large_size = large_size  # (stock, venue, side) -> size, from thresholds()
        self.levels = {}  # feed symbol -> {(side, price): (size, orders)} at the last snapshot
        self.hist = Counter()  # (stock, venue, side, bucket) -> observations not saved yet
        self.pending = defaultdict(lambda: [0, 0])  # (minute, stock, venue, side, price) -> [qty, orders]
        self.large = defaultdict(list)  # (stock, venue) -> [(minute, side, qty)], what the detector reads
        self.book = defaultdict(list)  # stock -> [(time, ratio)] of its future's whole book
        self.volume = defaultdict(dict)  # stock -> {minute: cash volume traded so far today}
        self.quotes = {}  # feed symbol -> latest quote
        self.counts = Counter()  # messages seen, for the end-of-day summary
        self._new_book = []
        self._saved_minute = {}  # stock -> last volume minute saved

    def on_depth(self, msg, now):
        inst = self.instruments.get(msg['symbol'])
        if inst is None:
            return
        stock, venue = inst
        self.counts['depth'] += 1
        minute = minute_of(now)
        before, current = self.levels.get(msg['symbol'], {}), {}
        for side, levels in (('b', msg['bids']), ('a', msg['asks'])):
            for price, size, orders in levels:
                if not price or not size or size <= 0:
                    continue
                current[(side, price)] = (size, orders)
                if before.get((side, price)) == (size, orders):
                    continue  # unchanged since the last snapshot: not a new observation
                self.hist[(stock, venue, side, bucket(size, self.bucket_base))] += 1
                limit = self.large_size.get((stock, venue, side))
                if limit and size > limit:
                    merged = self.pending[(minute, stock, venue, side, price)]
                    merged[0] += size
                    merged[1] += orders
        self.levels[msg['symbol']] = current

    def on_quote(self, msg, now):
        inst = self.instruments.get(msg['symbol'])
        if inst is None:
            return
        stock, venue = inst
        self.counts['quote'] += 1
        self.quotes[msg['symbol']] = {**self.quotes.get(msg['symbol'], {}), **{k: v for k, v in msg.items() if v is not None}}
        if venue == 'fut':
            buy, sell = msg.get('total_buy_qty'), msg.get('total_sell_qty')
            last = self.book[stock][-1][0] if self.book[stock] else None
            if buy and sell and (last is None or (now - last).total_seconds() >= self.book_every):
                self.book[stock].append((now, buy / sell))
                self._new_book.append({'time': f'{now:%Y-%m-%d %H:%M:%S}', 'stock': stock, 'ratio': round(buy / sell, 4)})
        elif venue == 'spot' and msg.get('volume'):
            self.volume[stock][minute_of(now)] = msg['volume']

    def flush(self, now):
        """Move finished minutes into the detector's view; return {table: rows} to save."""
        this_minute = minute_of(now)
        large_rows = []
        for key in sorted(k for k in self.pending if k[0] < this_minute):
            minute, stock, venue, side, price = key
            qty, orders = self.pending.pop(key)
            self.large[(stock, venue)].append((minute, side, qty))
            large_rows.append({'time': f'{minute:%Y-%m-%d %H:%M:%S}', 'stock': stock, 'venue': venue, 'side': side,
                               'price': price, 'qty': qty, 'orders': orders})
        volume_rows = []
        for stock, by_minute in self.volume.items():
            last = self._saved_minute.get(stock)
            for minute in sorted(m for m in by_minute if m < this_minute and (last is None or m > last)):
                volume_rows.append({'time': f'{minute:%Y-%m-%d %H:%M:%S}', 'stock': stock, 'volume': by_minute[minute]})
                self._saved_minute[stock] = minute
        book_rows, self._new_book = self._new_book, []
        return {'large_orders': large_rows, 'book': book_rows, 'volume': volume_rows}

    def histogram_rows(self, now):
        """Observations counted since the last call, as rows to save; sessions are summed when thresholds are made."""
        rows = [{'day': f'{now:%Y-%m-%d}', 'stock': s, 'venue': v, 'side': side, 'bucket': b, 'count': n, 'bucket_base': self.bucket_base}
                for (s, v, side, b), n in sorted(self.hist.items())]
        self.hist.clear()
        return rows

    def load(self, large_rows, book_rows, volume_rows, parse):
        """Restore today's picture from rows saved by an earlier run of the same day (after a restart)."""
        for r in large_rows:
            self.large[(r['stock'], r['venue'])].append((parse(r['time']), r['side'], r['qty']))
        for r in book_rows:
            self.book[r['stock']].append((parse(r['time']), r['ratio']))
        for r in volume_rows:
            minute = parse(r['time'])
            self.volume[r['stock']][minute] = r['volume']
            self._saved_minute[r['stock']] = max(self._saved_minute.get(r['stock'], minute), minute)
        for key in self.large:
            self.large[key].sort()
        for key in self.book:
            self.book[key].sort()

    # ---- what the detector reads, as of a scan instant

    def venue_path(self, stock, venue, until):
        records = [r for r in self.large.get((stock, venue), []) if r[0] <= until]
        return aggregate(records) if records else None

    def book_until(self, stock, until):
        return [(t, r) for t, r in self.book.get(stock, []) if t <= until]

    def participation(self, stock, mean_volume, until):
        """[(minute, R)] with R = cash volume so far / mean daily volume (Definition 2.5); [] without a mean."""
        if not mean_volume:
            return []
        return [(m, v / mean_volume) for m, v in sorted(self.volume.get(stock, {}).items()) if m <= until]
