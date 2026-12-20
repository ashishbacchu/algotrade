"""Replayable paper session, with rules and runtime settings supplied by main.py."""

import logging
from datetime import date, datetime, timedelta

from strategies.contrarian_liquidity_options_strategy.detection import parameters
from strategies.contrarian_liquidity_options_strategy.recorder import Recorder, minute_of
from strategies.contrarian_liquidity_options_strategy.scan import scan
from strategies.contrarian_liquidity_options_strategy.trades import (
    choose_option, entry_text, exit_reason, exit_text, expiry_warning_text,
    is_trading_day, last_trading_day_before, open_position,
)

log = logging.getLogger(__name__)


class Session:
    """One day's run: feed messages in, rows and alerts out. save(table, rows), send(text) and last_price(symbol)
    are passed in, so a whole day can be replayed offline in tests."""

    def __init__(self, universe, index_symbol, master, large_size, mean_volume, excluded, positions, picked_today,
                 today, save, send, last_price, consumed=(), p=None, *, runtime=None, paper_trading=True):
        from strategies.contrarian_liquidity_options_strategy.main import session_settings
        self.p = parameters(p)
        self.runtime = session_settings() if runtime is None else runtime
        self.paper_trading = paper_trading
        instruments = {s[venue]: (s['stock'], venue) for s in universe for venue in ('spot', 'fut')}
        instruments[index_symbol] = (self.p['index'], 'fut')
        self.recorder = Recorder(instruments, large_size, bucket_base=self.runtime['BUCKET'], book_every=self.runtime['BOOK_EVERY'])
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
        if self.paper_trading and msg.get('ltp'):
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
        if (minute.hour * 60 + minute.minute) % self.runtime['HIST_EVERY'] == 0:
            self.save('size_hist', self.recorder.histogram_rows(now))
        if self.paper_trading and minute.minute % self.runtime['SCAN_EVERY_MINUTES'] == 0 and self.runtime['SCAN_START'] <= minute.time() <= self.runtime['SCAN_END'] and self.recorder.large_size:
            self.scan(minute)
        if self.paper_trading:
            self.expiry_exits(now)

    def scan(self, scan_time):
        formed, eligible = scan(self.recorder, self.universe, scan_time, self.consumed, self.excluded, self.mean_volume, p=self.p)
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
        if self.picked or scan_time.time() > self.p['decision_end']:
            return
        for s, record in eligible:
            if self.publish(s, record, scan_time):
                return

    def publish(self, s, record, now):
        """The option creation guards (5.2) and the paper entry; False to try the next eligible record."""
        if any(p['stock'] == s['stock'] for p in self.positions.values()):
            return False  # an open option on this underlying already
        cash = self.recorder.quotes.get(s['spot'], {}).get('ltp')
        option = choose_option(self.master, s['stock'], record.direction, cash, self.today, p=self.p) if cash else None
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
        position = open_position(s['stock'], record, option, premium, future, fut_price, now, p=self.p)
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
        if not self.paper_trading:
            return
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
            if now.date() > exit_day or (now.date() == exit_day and now.time() >= self.runtime['EXPIRY_EXIT']):
                self.close(position, 'expiry', None, now)
            elif now.date() == last_trading_day_before(exit_day, is_trading_day) and position['position_id'] not in self.warned:
                self.warned.add(position['position_id'])
                self.send(expiry_warning_text(position, exit_day, expiry_exit=self.runtime['EXPIRY_EXIT']))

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
