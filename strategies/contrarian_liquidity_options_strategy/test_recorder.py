"""Tests for recorder.py: observations, large orders, thresholds, book ratios, volume, and restoring a day.

Run: .venv/bin/python -m pytest strategies/contrarian_liquidity_options_strategy -q
"""

from datetime import datetime, timedelta

import pytest

from strategies.contrarian_liquidity_options_strategy import recorder as rec, main

T0 = datetime(2026, 12, 14, 9, 20, 10)
SPOT, FUT = 'NSE:AAA-EQ', 'NSE:AAA26DECFUT'


def test_main_book_sampling_and_histogram_settings_are_used(monkeypatch):
    monkeypatch.setattr(main, 'BOOK_EVERY', 60)
    monkeypatch.setattr(main, 'BUCKET', 1.1)
    r = recorder()
    assert r.book_every == 60 and r.bucket_base == 1.1
    quote = {'symbol': FUT, 'total_buy_qty': 200, 'total_sell_qty': 100}
    r.on_quote(quote, T0)
    r.on_quote(quote, T0 + timedelta(seconds=30))
    assert len(r.book['AAA']) == 1
    r.on_quote(quote, T0 + timedelta(seconds=60))
    assert len(r.book['AAA']) == 2
    r.on_depth(depth(SPOT, [(100, 500, 2)]), T0)
    rows = r.histogram_rows(T0)
    assert all(row['bucket_base'] == 1.1 for row in rows)
    assert rec.thresholds(rows, 0.85, 1)
    with pytest.raises(ValueError, match='do not mix'):
        rec.thresholds(rows, 0.85, 1, bucket_base=1.05)


def depth(symbol, bids, asks=((99.0, 100, 1),)):
    pad = [(0, 0, 0)] * 5
    return {'symbol': symbol, 'bids': (list(bids) + pad)[:5], 'asks': (list(asks) + pad)[:5]}


def recorder(large=1000):
    return rec.Recorder({SPOT: ('AAA', 'spot'), FUT: ('AAA', 'fut')},
                        {('AAA', v, s): large for v in ('spot', 'fut') for s in ('b', 'a')})


def test_only_new_or_changed_levels_are_observations():
    r = recorder()
    r.on_depth(depth(SPOT, [(100.0, 500, 2), (99.95, 300, 1)]), T0)
    r.on_depth(depth(SPOT, [(100.0, 500, 2), (99.95, 350, 1)]), T0)  # only 99.95 changed
    rows = r.histogram_rows(T0)
    assert sum(row['count'] for row in rows) == 4  # 2 bids + 1 ask, then 1 changed bid
    assert r.histogram_rows(T0) == [], 'counts are deltas: saved once'


def test_large_orders_are_merged_per_minute_and_seen_after_the_minute():
    r = recorder()
    r.on_depth(depth(SPOT, [(100.0, 5000, 3)]), T0)
    r.on_depth(depth(SPOT, [(100.0, 6000, 4)]), T0 + timedelta(seconds=20))  # same minute and price: summed
    r.on_depth(depth(SPOT, [(100.0, 800, 1)]), T0 + timedelta(seconds=30))  # below the threshold
    assert r.flush(T0 + timedelta(seconds=40))['large_orders'] == [], 'the minute is not finished yet'
    rows = r.flush(T0 + timedelta(minutes=1))['large_orders']
    assert rows == [{'time': '2026-12-14 09:20:00', 'stock': 'AAA', 'venue': 'spot', 'side': 'b', 'price': 100.0,
                     'qty': 11000, 'orders': 7}]
    path = r.venue_path('AAA', 'spot', T0 + timedelta(minutes=1))
    assert path.bids == [11000] and path.C == [1.0]
    assert r.venue_path('AAA', 'fut', T0 + timedelta(minutes=1)) is None


def test_no_threshold_no_large_orders():
    r = rec.Recorder({SPOT: ('AAA', 'spot')}, {})
    r.on_depth(depth(SPOT, [(100.0, 10**6, 9)]), T0)
    assert r.flush(T0 + timedelta(minutes=1))['large_orders'] == []
    assert r.histogram_rows(T0), 'still learning sizes'


def test_thresholds_from_histograms():
    rows = [{'stock': 'AAA', 'venue': 'spot', 'side': 'b', 'bucket': rec.bucket(size), 'count': n}
            for size, n in ((100, 850), (10_000, 150))]
    sizes = rec.thresholds(rows, quantile=0.85, min_observations=1000)
    assert 100 < sizes[('AAA', 'spot', 'b')] <= 100 * main.BUCKET ** 2, '85% of levels are at or below ~100'
    assert rec.thresholds(rows, 0.85, min_observations=1001) == {}, 'too little history: no threshold'


def test_book_ratio_every_30_seconds_and_volume_per_minute():
    r = recorder()
    for s in range(0, 70, 10):
        r.on_quote({'symbol': FUT, 'ltp': 101, 'total_buy_qty': 150, 'total_sell_qty': 100}, T0 + timedelta(seconds=s))
        r.on_quote({'symbol': SPOT, 'ltp': 100, 'volume': 1000 + s}, T0 + timedelta(seconds=s))
    assert [round(x, 2) for _, x in r.book['AAA']] == [1.5, 1.5, 1.5]  # at 0, 30 and 60 s
    saved = r.flush(T0 + timedelta(minutes=2))
    assert [(row['time'][11:16], row['volume']) for row in saved['volume']] == [('09:20', 1040), ('09:21', 1060)]
    assert r.flush(T0 + timedelta(minutes=3))['volume'] == [], 'each minute saved once'
    assert r.participation('AAA', 10_000, T0 + timedelta(minutes=2))[-1][1] == 0.106
    assert r.participation('AAA', None, T0 + timedelta(minutes=2)) == [], 'no mean volume, no participation'


def test_a_restart_restores_the_day():
    r = recorder()
    r.load(
        [{'time': '2026-12-14 09:20:00', 'stock': 'AAA', 'venue': 'fut', 'side': 'a', 'qty': 7000}],
        [{'time': '2026-12-14 09:20:00', 'stock': 'AAA', 'ratio': 0.7}],
        [{'time': '2026-12-14 09:20:00', 'stock': 'AAA', 'volume': 5000}],
        lambda text: datetime.strptime(text, '%Y-%m-%d %H:%M:%S'),
    )
    assert r.venue_path('AAA', 'fut', T0).C == [-1.0]
    assert r.book_until('AAA', T0) == [(datetime(2026, 12, 14, 9, 20), 0.7)]
    assert r.flush(T0 + timedelta(minutes=5))['volume'] == [], 'restored minutes are not saved again'
