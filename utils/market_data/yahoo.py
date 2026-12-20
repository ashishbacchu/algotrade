"""Prices from Yahoo Finance: free and no login, close to live for NSE/BSE but not tick-by-tick.

Use this when the broker API can't give quotes (the Kite Personal plan blocks them).
"""

import yfinance as yf

SUFFIXES = {'NSE': '.NS', 'BSE': '.BO'}


def get_price(symbol, exchange='NSE'):
    """Return the last traded price for an NSE or BSE symbol, e.g. get_price('RELIANCE')."""
    return yf.Ticker(symbol + SUFFIXES[exchange]).fast_info['last_price']


def candles(symbol, interval='5m', period='60d', exchange='NSE'):
    """Recent candles as a DataFrame (time in IST, open, high, low, close, volume).

    Yahoo keeps only about 60 days of 5-minute data and has gaps, so use this for quick checks, not real
    backtests. symbol is an NSE/BSE symbol ('INFY') or a Yahoo ticker starting with ^ ('^NSEI' for Nifty 50).
    """
    ticker = symbol if symbol.startswith('^') else symbol + SUFFIXES[exchange]
    df = yf.Ticker(ticker).history(interval=interval, period=period, auto_adjust=False)
    if df.empty:
        return df
    df = df.reset_index().rename(columns=str.lower).rename(columns={'datetime': 'time', 'date': 'time'})
    df['time'] = df['time'].dt.tz_convert('Asia/Kolkata').dt.tz_localize(None)
    return df[['time', 'open', 'high', 'low', 'close', 'volume']]
