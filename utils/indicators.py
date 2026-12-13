"""Technical indicators on candle DataFrames with columns time, open, high, low, close, volume."""

import pandas as pd


def vwap(df):
    """Volume-weighted average price, restarting each day (uses the typical price (high + low + close) / 3)."""
    typical = (df['high'] + df['low'] + df['close']) / 3
    day = df['time'].dt.date
    cum_pv = (typical * df['volume']).groupby(day).cumsum()
    cum_v = df['volume'].groupby(day).cumsum()
    return cum_pv / cum_v.where(cum_v > 0)


def atr(df, n=14):
    """Average True Range with Wilder's smoothing, continuous across days (overnight gaps count)."""
    prev_close = df['close'].shift()
    true_range = pd.concat(
        [df['high'] - df['low'], (df['high'] - prev_close).abs(), (df['low'] - prev_close).abs()], axis=1
    ).max(axis=1)
    return true_range.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
