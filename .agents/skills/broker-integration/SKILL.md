---
name: broker-integration
description: Use when adding a new broker (Upstox, Angel One, Fyers, etc.) to this algotrade project, writing a broker login module in utils/, or creating a notebook or strategy that fetches portfolio or market data from a broker.
---

# Broker integration in algotrade

Every broker gets one module in `utils/brokers/` that returns a logged-in client, plus the broker's data (for example `utils/brokers/fyers.py`: `login()` and `candles()`). That module is infrastructure only: anything about one strategy's logic belongs in that strategy's folder. Notebooks and strategies only import it. See "Project layout" in `AGENTS.md` for the folder structure.

## Adding a broker

1. Read the broker's skill in `.agents/skills/` if one exists (`dhanhq`, `kite`, `ibkr`), plus its SDK docs.
2. Install the SDK into `.venv` and add it to `dependencies` in `pyproject.toml`.
3. Add the broker's credentials to `.env` as empty, prefixed keys (`UPSTOX_API_KEY=`), and the same key names, still empty, to `.env.example` under a comment naming the broker. Ask the user to fill in `.env`; never write real secrets from chat into files, and never put a value in `.env.example`.
4. Create `utils/brokers/<broker>.py`, following `utils/brokers/kite.py`:

```python
"""Upstox login.

Needs these keys in the project's .env:
    UPSTOX_API_KEY, UPSTOX_API_SECRET
"""

from utils.core.env import load_env

REQUIRED_KEYS = ['UPSTOX_API_KEY', 'UPSTOX_API_SECRET']


def login(fresh=False):
    """Return a logged-in Upstox client."""
    env = load_env(REQUIRED_KEYS)
    ...
    return client
```

5. Check that each auth step succeeded and raise a `RuntimeError` naming the step. Don't let it fail later with an unrelated `KeyError`.
6. Test without logging in: import the module from outside the project (`cd /tmp && .venv/bin/python -c "from utils.brokers.upstox import login"`) and call `load_env(REQUIRED_KEYS)`. Only call `login()` with the user's go-ahead.

## Notebooks and strategies

Each strategy idea gets its own folder, `strategies/<name>/`, with a practice notebook `<name>.ipynb` and, once it's built, its main file `main.py` (see `AGENTS.md`). All strategy constants live at the top of main.py; helper functions receive settings explicitly. Keep broker SDK details in the broker module. Every broker implements the signatures and normalized shapes documented in utils/brokers/api.py, declares CAPABILITIES, and raises NotImplementedError for unimplemented adapters. Do not silently fall back to another broker. The setup is just:

```python
from utils.brokers.api import get_broker, require

BROKER = 'kite'  # strategy setting at the top of main.py
broker = get_broker(BROKER)
require(broker, 'holdings')
broker.login()
rows = broker.holdings()
```

Wrong: `sys.path.insert(...)`, finding the project root, or reading `.env` in the notebook. The editable install (`pip install -e .`) already makes `utils` and `strategies` importable, and Jupyter runs from the notebook's own folder, so relative paths like `Path('.env')` break.

## Pitfalls

- **Empty API results.** `pd.DataFrame([])` has no columns, so `df['quantity']` raises `KeyError: 'quantity'`. Check `df.empty` before selecting columns. This happens for `kite.positions()['net']` on a day with no trades, and for `kite.holdings()` on an empty account.
- **Tokens expire daily.** Kite access tokens and Dhan access tokens both expire. Kite's `request_token` lasts only minutes. Dhan reports an expired token as `DH-901 Invalid_Authentication`.
- **Read-only by default.** Practice notebooks and strategies fetch data only. Placing, modifying or cancelling orders follows the safety rules in `AGENTS.md`.
