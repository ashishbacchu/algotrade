"""Prices from Yahoo Finance: free and no login, close to live for NSE/BSE but not tick-by-tick.

Use this when the broker API can't give quotes (the Kite Personal plan blocks them).
"""

import yfinance as yf

SUFFIXES = {'NSE': '.NS', 'BSE': '.BO'}


def get_price(symbol, exchange='NSE'):
    """Return the last traded price for an NSE or BSE symbol, e.g. get_price('RELIANCE')."""
    return yf.Ticker(symbol + SUFFIXES[exchange]).fast_info['last_price']
