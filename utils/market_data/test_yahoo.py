"""Yahoo adapter schema tests, with no price requests."""

import pandas as pd
import pytest

from utils.market_data import yahoo


@pytest.mark.parametrize('index_name, interval', [('Date', '1d'), ('Datetime', '5m')])
def test_candles_normalizes_daily_and_intraday_timestamps(monkeypatch, index_name, interval):
    frame = pd.DataFrame({'Open': [1], 'High': [2], 'Low': [1], 'Close': [2], 'Volume': [10]},
                         index=pd.DatetimeIndex(['2026-12-14 09:15'], tz='Asia/Kolkata', name=index_name))

    class Ticker:
        def history(self, **kwargs):
            return frame

    monkeypatch.setattr(yahoo.yf, 'Ticker', lambda symbol: Ticker())
    result = yahoo.candles('AAA', interval=interval)
    assert list(result) == ['time', 'open', 'high', 'low', 'close', 'volume']
    assert result['time'].iloc[0] == pd.Timestamp('2026-12-14 09:15')
