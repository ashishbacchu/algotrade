"""Charges on Indian equity trades, for backtests.

Rates are the published ones as of late 2024 to 2026 (NSE cash market). They change; check a recent contract
note before relying on the exact numbers.
"""

# Intraday (MIS) equity, per executed order
BROKERAGE_FLAT = 20.0  # ₹ per order, or
BROKERAGE_PCT = 0.0003  # 0.03% of order value, whichever is lower (Fyers, Zerodha, Dhan)
STT_SELL = 0.00025  # 0.025% on the sell side
EXCHANGE = 0.0000297  # NSE transaction charge, 0.00297%
SEBI = 0.000001  # ₹10 per crore
STAMP_BUY = 0.00003  # 0.003% on the buy side
GST = 0.18  # on brokerage + exchange + SEBI charges


def intraday_order_charges(value, side):
    """All charges for one executed intraday equity order of `value` rupees; side is 'BUY' or 'SELL'."""
    brokerage = min(BROKERAGE_FLAT, value * BROKERAGE_PCT)
    exchange = value * EXCHANGE
    sebi = value * SEBI
    stt = value * STT_SELL if side == 'SELL' else 0.0
    stamp = value * STAMP_BUY if side == 'BUY' else 0.0
    return brokerage + exchange + sebi + stt + stamp + GST * (brokerage + exchange + sebi)
