---
name: ibkr
description: >
  Use when the user mentions Interactive Brokers, IBKR, IB, TWS, IB Gateway,
  ib_async or ib_insync, or wants to trade US/global markets, or NSE/BSE
  through IBKR India. Triggers for: connect to IB Gateway or TWS; fetch IBKR
  account values, positions, portfolio or P&L; get market data or historical
  bars from IBKR; resolve IBKR contracts (stocks, futures, options) for
  NSE/BSE or US exchanges; place, modify or cancel IBKR orders; run IB Gateway
  on the cloud server; add utils/brokers/ibkr.py to this project.
compatibility: >
  Python 3.11+ and ib_async (pip install ib_async). Needs TWS or IB Gateway
  running and logged in, with API access enabled. Live market data needs
  IBKR market data subscriptions; delayed data is free.
---

# Interactive Brokers (IBKR) in algotrade

IBKR works differently from Zerodha and Dhan. There is no REST login: a desktop Java program, **IB Gateway** (or TWS), logs in to IBKR, and Python talks to it over a local socket with `ib_async`. If the Gateway isn't running and logged in, nothing works.

```
strategy.py --ib_async--> IB Gateway (127.0.0.1:4002 paper / 4001 live) --> IBKR servers
```

Use `ib_async` (maintained). `ib_insync` is its unmaintained predecessor (last release 2023); the API is the same, so ib_insync examples work after changing the import.

Load these only when needed:
- `references/gateway-setup.md`: running IB Gateway on the Oracle server (memory, Docker, 2FA, weekly re-login, ports).
- `references/contracts-and-data.md`: NSE/BSE and US contracts, option chains, lot sizes, market data, historical bars.

## Accounts and markets

The user trades both Indian and US markets through IBKR. These are normally **two different accounts**:

| | IBKR India | IBKR global |
|---|---|---|
| Markets | NSE / BSE stocks and F&O | US and other global exchanges |
| Currency | INR | USD (funded from India under LRS) |
| Hours (IST) | 09:15–15:30 | 19:00–01:30 (US summer) or 20:00–02:30 (US winter) |
| Limits | SEBI rules, as with other Indian brokers | LRS: resident individuals generally may not use margin or derivatives abroad. Have the user confirm with IBKR or their CA before any US F&O or margin. |

- One Gateway session logs in to one username. Two separate accounts mean two Gateways (more memory, see the setup reference) unless IBKR links them under one login.
- Always check which accounts the session can trade with `ib.managedAccounts()`, and pass `account=` on every order when there is more than one.
- Never assume a market, symbol or product is enabled on the user's account: ask, or check with `reqContractDetails` and `whatIfOrder`.

## Setup in this project

1. `pip install ib_async` into `.venv` and add `ib_async` to `dependencies` in `pyproject.toml`.
2. `.env` keys for Python (prefix `IBKR_`; add the same names, without values, to `.env.example`):
   ```
   IBKR_HOST=127.0.0.1
   IBKR_PORT=4002          # 4002 Gateway paper, 4001 Gateway live, 7497 TWS paper, 7496 TWS live
   IBKR_CLIENT_ID=1        # each connected script needs its own number
   IBKR_ACCOUNT=           # e.g. DU1234567 (paper) or U1234567; blank = the only account
   ```
   The IBKR username and password are used by the Gateway only (see the setup reference), never by Python.
3. Create `utils/brokers/ibkr.py` following the `broker-integration` skill. It connects instead of logging in:

```python
"""Interactive Brokers connection through a running IB Gateway or TWS.

Needs these keys in the project's .env:
    IBKR_HOST, IBKR_PORT, IBKR_CLIENT_ID (IBKR_ACCOUNT optional)
"""

from ib_async import IB

from utils.core.env import load_env

REQUIRED_KEYS = ['IBKR_HOST', 'IBKR_PORT', 'IBKR_CLIENT_ID']
PAPER_PORTS = {4002, 7497}


def connect(readonly=False):
    """Return a connected IB client.

    Set readonly=True only when the Gateway's "Read-Only API" setting is on: it skips start-up requests
    that read-only mode refuses. It does NOT block orders; only the Gateway setting does.
    """
    env = load_env(REQUIRED_KEYS)
    port = int(env['IBKR_PORT'])
    ib = IB()
    try:
        ib.connect(env['IBKR_HOST'], port, clientId=int(env['IBKR_CLIENT_ID']), timeout=10, readonly=readonly)
    except (ConnectionRefusedError, TimeoutError) as e:
        raise RuntimeError(f'IB Gateway is not reachable on port {port}: is it running and logged in?') from e
    ib.paper = port in PAPER_PORTS  # handy for safety checks before orders
    return ib
```

Always `ib.disconnect()` when a script finishes, after `ib.sleep(1)` so pending messages are sent.

## Scripts and notebooks

- `ib_async` runs an event loop. In scripts, wait with `ib.sleep(seconds)`, **never `time.sleep()`**, which freezes all updates.
- In Jupyter, call `util.startLoop()` once before connecting.
- Unattended strategies follow `AGENTS.md`: `start_run('<strategy>')` first, and `utils.core.run.record` for prices, signals and orders.
- The Gateway restarts daily. Long-running scripts must handle disconnects: check `ib.isConnected()` each loop and reconnect, or exit and let the scheduler restart them.

## Account data (read-only)

```python
from utils.brokers.ibkr import connect

ib = connect()
print(ib.managedAccounts())
summary = {v.tag: (v.value, v.currency) for v in ib.accountSummary() if v.tag in ('NetLiquidation', 'AvailableFunds', 'BuyingPower')}
for item in ib.portfolio():   # positions with market price and P&L
    print(item.contract.symbol, item.contract.currency, item.position, item.averageCost, item.marketPrice, item.unrealizedPNL)
ib.disconnect()
```

`ib.portfolio()` and `ib.positions()` return empty lists when there is nothing to show; check before building a DataFrame (see Learnings in `AGENTS.md`). Amounts are in each contract's currency: never add INR and USD values together.

## Orders

Follow the safety rules in `AGENTS.md`. For IBKR in particular:

1. **Paper account first.** Test every strategy on port 4002 (paper) before 4001 (live). Paper account IDs start with `DU`.
2. **Qualify the contract** (`ib.qualifyContracts`) so it has a `conId`. Never send an unqualified contract.
3. **Limit orders, minimum size:** `LimitOrder('BUY', quantity, price, tif='DAY')`. Set `tif` explicitly (it is blank by default, leaving it to account presets) and keep `outsideRth=False` unless asked.
4. **Preview with `whatIfOrder`** (no order is placed). It returns margin impact and estimated charges:
   ```python
   state = ib.whatIfOrder(contract, order)
   print(state.initMarginChange, state.maintMarginChange, state.marginCurrency,
         state.commissionAndFees, state.commissionCurrency, state.warningText)
   ```
   A non-empty `warningText` or `whatIfErrorString` must be shown to the user.
5. **Show the user** the account, contract (symbol, exchange, currency, expiry/strike for F&O), side, quantity, limit price and the what-if result, and get explicit confirmation before `placeOrder`.
6. **Place and follow up:**
   ```python
   order.account = account          # when more than one account
   trade = ib.placeOrder(contract, order)
   ib.sleep(2)
   print(trade.orderStatus.status, trade.orderStatus.filled, trade.orderStatus.avgFillPrice, trade.log[-1].message)
   ```
   Statuses: `PendingSubmit`, `PreSubmitted`, `Submitted`, `Filled`, `Cancelled`, `ApiCancelled`, `Inactive` (rejected or not tradable; read `trade.log`), `ValidationError`.
7. **Cancel:** `ib.cancelOrder(trade.order)`. Open orders: `ib.openTrades()`. Today's fills: `ib.fills()`.
8. Record every order and fill with `utils.core.run.record(strategy, run_id, 'orders', ...)`.

For F&O, validate quantity against the contract's lot size before ordering (see the contracts reference). Keep the Gateway's "Read-Only API" setting on until the user is ready to trade through the API: it is the only switch that actually blocks orders.

## Limits

- At most **50 messages per second** from all connected clients combined (requests, orders, cancels).
- Historical data pacing for bars of 30 seconds or less: no identical request within 15 s, no 6+ requests for the same contract within 2 s, at most 60 requests per 10 minutes. Larger bars are throttled more softly. Details in the contracts reference.
- At most 50 simultaneous open historical data requests.

## Common messages

| Code | Meaning | What to do |
|---|---|---|
| 200 | No security definition found | Wrong symbol, exchange or currency. Resolve the contract (contracts reference). |
| 326 | Client ID already in use | Another script uses the same `IBKR_CLIENT_ID`. Use a different number per script. |
| 354 | Market data not subscribed | Use delayed data (`ib.reqMarketDataType(3)`) or ask the user to subscribe. |
| 162 | Historical data error, e.g. pacing violation | Slow down; see the limits above. |
| 10197 | No market data during competing live session | The user is logged in to IBKR elsewhere (app or website) with live data. |
| 1100 / 1102 | Connection to IBKR lost / restored | Expected around the daily restart; wait or reconnect. |
| 2104, 2106, 2158 | Data farm connection is OK | Informational, not errors. |

## Pitfalls

- **Gateway not logged in** looks like a connection refused or timeout, not a login error. Check the Gateway first.
- **NaN prices.** Without data (closed market, no subscription), ticker fields are `nan`, not `None`. Check with `util.isNan(x)` or `math.isnan(x)` before comparing.
- **Weekly re-login.** After IBKR's Saturday-night reset the Gateway needs the user's 2FA again. Monday's first run must check the connection and alert the user on Telegram if it fails.
- **Time zones.** The server runs in IST; US sessions span midnight IST. Schedule US jobs in IST and treat the trading date as the US date.
- **Symbols differ from NSE.** IBKR may use a different symbol than NSE for some stocks and indices. Resolve, don't guess.
