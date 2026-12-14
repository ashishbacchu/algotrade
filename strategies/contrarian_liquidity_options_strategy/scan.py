"""One scan (Definition 2.1): run the detector on every unconsumed stock, then admission and the signal gates.

A stock is evaluated until its first non-empty record, then consumed for the day whether or not that record is
admitted (Definition 3.1). Within a scan, stocks are visited in the watch list's order (most traded first); the
PDF leaves that order to the implementation.
"""

from strategies.contrarian_liquidity_options_strategy.detection import BUY, PARAMS, SELL, admit, detect, signal_gate
from strategies.contrarian_liquidity_options_strategy.universe import INDEX


def scan(recorder, universe, scan_time, consumed, excluded, mean_volume, p=PARAMS):
    """Returns (formed, eligible).

    formed: [(stock dict, Record, why it can't trade or None)] for every record formed in this scan.
    eligible: [(stock dict, Record)] admitted and through the gates, in visiting order; the first one that can
    be published is the day's pick.
    consumed is updated in place.
    """
    nifty = recorder.venue_path(INDEX, 'fut', scan_time)
    nifty_book = recorder.book_until(INDEX, scan_time)
    slots = {BUY: 0, SELL: 0}
    formed, eligible = [], []
    for s in universe:
        stock = s['stock']
        if stock in consumed:
            continue
        book = recorder.book_until(stock, scan_time)
        record, _ = detect(
            stock, scan_time,
            recorder.venue_path(stock, 'spot', scan_time), recorder.venue_path(stock, 'fut', scan_time),
            book, sum(r for _, r in book) / len(book) if book else None,
            recorder.participation(stock, mean_volume.get(stock), scan_time),
            nifty, nifty_book, p,
        )
        if record is None:
            continue  # stays unconsumed: evaluated again at the next scan
        consumed.add(stock)
        admitted, why = admit(record, p)
        if admitted:
            quote = recorder.quotes.get(s['spot'], {})
            passed, uses_slot, why = signal_gate(record, scan_time, slots, quote.get('ltp'), quote.get('prev_close'),
                                                 excluded, p)
            if uses_slot:
                slots[record.direction] += 1
            if passed:
                eligible.append((s, record))
        formed.append((s, record, why))
    return formed, eligible
