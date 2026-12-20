"""The paper trade: which option to name, when it exits, and the Telegram texts. No orders are ever placed.

Entry (sections 3.5-3.8): a call for a BUY pick, a put for a SELL pick, at the strike nearest the cash price, on the
nearest expiry unless it is θ39 days away or less. Exit (8.1): when the stock future reaches its target (θ59 in
favour) or stop (θ60 against) from its price at the signal; the PDF has no time stop.

Our addition, not in the PDF: stock options are physically settled, so an open paper trade is closed at
EXPIRY_EXIT on the last trading day before its expiry, and a warning goes out the day before that.
"""

from datetime import timedelta

from strategies.contrarian_liquidity_options_strategy.detection import (
    BUY,
    parameters,
    atm_strike,
    barrier_hit,
    choose_expiry,
    first_otm_strike,
    futures_barriers,
    option_type,
)
from strategies.contrarian_liquidity_options_strategy.universe import option_contracts, option_expiries



def is_trading_day(day):
    """Weekdays only; an exchange holiday calendar is not available yet."""
    return day.weekday() < 5


def choose_option(master, stock, direction, cash_price, today, p=None):
    """The option to name: {'type', 'expiry', 'strike', 'symbol', 'lot', 'otm_strike', 'otm_symbol'}, or None."""
    p = parameters(p)
    opt = option_type(direction)
    expiry = choose_expiry(option_expiries(master, stock), today, p)
    if expiry is None:
        return None
    contracts = option_contracts(master, stock, opt, expiry)
    if not contracts:
        return None
    atm = atm_strike(contracts, cash_price)
    otm = first_otm_strike(contracts, atm, opt)
    return {'type': opt, 'expiry': expiry, 'strike': atm, 'symbol': contracts[atm][0], 'lot': contracts[atm][1],
            'otm_strike': otm, 'otm_symbol': contracts[otm][0] if otm is not None else None}


def open_position(stock, record, option, premium, fut_symbol, fut_price, now, p=None):
    """The paper position as a row to save."""
    p = parameters(p)
    target, stop = futures_barriers(fut_price, record.direction, p)
    return {
        'position_id': f'{now:%Y-%m-%d}-{stock}', 'stock': stock, 'direction': record.direction,
        'option': option['symbol'], 'type': option['type'], 'strike': option['strike'],
        'expiry': option['expiry'].isoformat(), 'lot': option['lot'], 'entry_premium': premium,
        'future': fut_symbol, 'entry_future': fut_price, 'target': round(target, 2), 'stop': round(stop, 2),
        'strength': round(record.strength, 1), 'r_sig': record.r_sig, 'pressure': record.pressure,
        'signal_time': f'{record.tau:%H:%M}', 'entry_time': f'{now:%Y-%m-%d %H:%M:%S}',
    }


def exit_reason(position, fut_price):
    """'target', 'stop' or None for one futures print."""
    return barrier_hit(fut_price, position['target'], position['stop'], position['direction'])


def last_trading_day_before(expiry, is_trading_day):
    day = expiry - timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def pnl(position, premium):
    """(rupees per lot, percent of the premium paid)."""
    paid = position['entry_premium']
    return (premium - paid) * position['lot'], (premium / paid - 1) * 100 if paid else 0.0


# ---------------------------------------------------------------- Telegram texts

def entry_text(position, record, option):
    side = 'bids' if record.pressure == 'BULLISH' else 'asks'
    fall = position['direction'] != BUY
    return (
        f"{'📉' if fall else '📈'} PAPER BUY {position['stock']} {position['strike']:g} {position['type']} "
        f"(expiry {option['expiry']:%d %b}) at ₹{position['entry_premium']:,.2f} × {position['lot']} "
        f"= ₹{position['entry_premium'] * position['lot']:,.0f}. Paper only, no order placed.\n"
        f"Why: large {side} piled up on {position['stock']} (pressure {record.pressure}), so the contrarian trade is "
        f"{record.direction}. Strength {record.strength:.0f}, futures book {record.r_sig:.2f}, NIFTY regime {record.nsn}.\n"
        f"Exit when {position['future']} reaches ₹{position['target']:,.2f} (target) or ₹{position['stop']:,.2f} (stop); "
        f"it was ₹{position['entry_future']:,.2f}."
        + (f"\nFirst OTM: {option['otm_strike']:g} {option['type']}" if option.get('otm_strike') is not None else '')
    )


def exit_text(position, reason, fut_price, premium):
    rupees, pct = pnl(position, premium)
    why = ('last trading day before expiry' if reason == 'expiry'
           else f'future hit the {reason} at ₹{fut_price:,.2f}')
    icon = '🎯' if reason == 'target' else '🛑' if reason == 'stop' else '⏰'
    return (f"{icon} PAPER EXIT {position['stock']} {position['strike']:g} {position['type']}: {why}. "
            f"Premium ₹{premium:,.2f} (paid ₹{position['entry_premium']:,.2f}): ₹{rupees:+,.0f} per lot ({pct:+.1f}%).")


def expiry_warning_text(position, exit_day, expiry_exit=None):
    if expiry_exit is None:
        from strategies.contrarian_liquidity_options_strategy.main import EXPIRY_EXIT
        expiry_exit = EXPIRY_EXIT
    return (f"⏰ {position['stock']} {position['strike']:g} {position['type']} expires {position['expiry']} and is still "
            f"open. The paper trade closes at {expiry_exit:%H:%M} on {exit_day:%d %b} unless the future reaches a barrier first.")
