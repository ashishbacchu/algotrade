# Contracts and market data

## Resolve contracts, never guess

IBKR identifies every instrument by a `conId`. Build a contract, then qualify it to fill in the `conId` and other fields:

```python
from ib_async import Stock

contract = Stock('RELIANCE', 'NSE', 'INR')
[qualified] = ib.qualifyContracts(contract)   # None (and error 200) if IBKR doesn't recognise it
```

If qualifying fails, search:

```python
for d in ib.reqMatchingSymbols('RELIANCE') or []:
    c = d.contract
    print(c.symbol, c.secType, c.primaryExchange, c.currency, c.conId, d.derivativeSecTypes)
```

`reqContractDetails(contract)` lists every match for a partly filled contract (for example all futures expiries) with details such as `longName`, `minTick`, `tradingHours`, `timeZoneId`, `minSize`, `sizeIncrement` and `contract.multiplier`.

## Indian markets (IBKR India)

- Stocks: exchange `'NSE'` or `'BSE'`, currency `'INR'`: `Stock('INFY', 'NSE', 'INR')`.
- **IBKR's symbol can differ from the NSE symbol** for some stocks and for indices. Always resolve with `reqMatchingSymbols` the first time and keep the IBKR symbol (or `conId`) that worked.
- Index F&O: find the index first (`secType == 'IND'` in `reqMatchingSymbols('NIFTY')`), then its derivatives:

```python
from ib_async import Future, Index, Option

[index] = ib.qualifyContracts(Index('<IBKR index symbol>', 'NSE', 'INR'))

# Futures: every listed expiry
futures = sorted(
    (d.contract for d in ib.reqContractDetails(Future(index.symbol, exchange='NSE', currency='INR'))),
    key=lambda c: c.lastTradeDateOrContractMonth,
)

# Options: expiries, strikes, trading class and multiplier
for chain in ib.reqSecDefOptParams(index.symbol, '', index.secType, index.conId):
    print(chain.exchange, chain.tradingClass, chain.multiplier, sorted(chain.expirations)[:3], len(chain.strikes))

option = Option(index.symbol, '<YYYYMMDD>', 24000, 'C', 'NSE', currency='INR', tradingClass='<from chain>')
[option] = ib.qualifyContracts(option)
```

- **Lot size and quantity: verify per contract.** Read `multiplier`, `minSize` and `sizeIncrement` from `reqContractDetails`, then check with `whatIfOrder` at the smallest size how the quantity is interpreted (number of lots vs number of units) and that the notional matches the NSE lot size. Only then place an order, and cross-check the lot size against NSE's current lot size, which changes periodically.
- NSE hours: 09:15–15:30 IST. `tradingHours` in the contract details gives the exact sessions and holidays.

## US markets (IBKR global)

```python
from ib_async import Option, Stock

aapl = Stock('AAPL', 'SMART', 'USD', primaryExchange='NASDAQ')  # SMART routing; primaryExchange removes ambiguity
[aapl] = ib.qualifyContracts(aapl)

chains = ib.reqSecDefOptParams(aapl.symbol, '', aapl.secType, aapl.conId)
chain = next(c for c in chains if c.exchange == 'SMART')
call = Option('AAPL', sorted(chain.expirations)[0], 200, 'C', 'SMART', multiplier=chain.multiplier, currency='USD', tradingClass=chain.tradingClass)
```

US equity options usually have multiplier 100. US hours are 09:30–16:00 New York time, which is 19:00–01:30 IST during US daylight saving time (roughly March to November) and 20:00–02:30 IST otherwise. Remember the LRS limits in `SKILL.md` before anything involving US options, futures or margin.

## Market data

Live data needs a subscription per exchange; **delayed data is free (15–20 minutes late)**. Set the type once after connecting:

| `ib.reqMarketDataType(n)` | Meaning |
|---|---|
| 1 | Live (needs subscription) |
| 2 | Frozen: last value at the close (needs subscription) |
| 3 | Delayed, used automatically when there is no subscription |
| 4 | Delayed frozen |

```python
ib.reqMarketDataType(3)

[ticker] = ib.reqTickers(contract)           # one snapshot
price = ticker.marketPrice()                  # last if valid, else midpoint; may be nan

ticker = ib.reqMktData(contract)              # streaming; fields update while you ib.sleep()
ib.sleep(2)
print(ticker.bid, ticker.ask, ticker.last, ticker.close)
ib.cancelMktData(contract)                    # streams use up a limited number of market data lines
```

Missing values are `nan`: check with `util.isNan(...)` before comparing prices.

## Historical bars

```python
from ib_async import util

bars = ib.reqHistoricalData(
    contract,
    endDateTime='',          # '' = now
    durationStr='30 D',
    barSizeSetting='1 day',  # '1 min', '5 mins', '1 hour', '1 day', ...
    whatToShow='TRADES',     # MIDPOINT for forex; ADJUSTED_LAST for split/dividend-adjusted daily bars
    useRTH=True,             # regular trading hours only
    formatDate=1,
)
df = util.df(bars)           # None if no bars came back
```

Convert intraday timestamps to `Asia/Kolkata` explicitly before mixing them with this project's IST data.

Keep each request to a few thousand bars (e.g. 1 day of 1-minute bars, 1 year of daily bars). For longer history, step `endDateTime` backwards to the first bar's date, request again, and stop when no bars come back.

### Pacing (from IBKR's TWS API docs)

For bars of 30 seconds or less, a pacing violation (error 162) happens when:
- the same request is repeated within 15 seconds,
- 6 or more requests for the same contract, exchange and tick type come within 2 seconds (`BID_ASK` counts twice),
- more than 60 requests come within any 10 minutes.

Bars of 1 minute or larger have no hard limit but are throttled, and very heavy use can disconnect the client. At most 50 historical requests may be open at once.

Not available from IBKR: bars of 30 seconds or less older than 6 months, expired options, and expired futures more than 2 years after expiry. Use another source (for example the Dhan skill's historical or expired-options data) for those.
