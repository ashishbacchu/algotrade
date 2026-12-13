# algotrade

Algorithmic trading on Indian exchanges (NSE / BSE / MCX) with Dhan (`dhanhq` SDK) and Zerodha (`kiteconnect` SDK).

## DhanHQ skill

Before writing or running any code that touches Dhan (orders, portfolio, market data, option chains, margin, live feeds, backtests), read `.agents/skills/dhanhq/SKILL.md`. It covers SDK setup, exchange segments, product types, lot sizes and safety rules.

Load the deeper files only when the task needs them:
- `.agents/skills/dhanhq/references/` — detailed docs (orders, market data, live feed, backtesting, error codes, etc.)
- `.agents/skills/dhanhq/scripts/` — helpers: security resolver, order validator, trade logger
- `.agents/skills/dhanhq/examples/` — runnable reference scripts

## Other skills

- `.agents/skills/kite/` — Zerodha's official skill for the `kite` CLI (the CLI is not installed yet).
- `.agents/skills/broker-integration/` — how to add a broker module to `utils/` and write notebooks against it.
- `.agents/skills/ibkr/` — Interactive Brokers through IB Gateway and `ib_async`: IBKR India (NSE/BSE) and global (US) accounts, contracts, market data, orders, running the Gateway on the server.

## MCP servers

- `kite` (Zerodha's hosted server, `https://mcp.kite.trade/mcp`) is configured in `.vscode/mcp.json`. Log in with its `login` tool, which returns a Kite link for the user to open. It includes order tools (`place_order`, `modify_order`, `cancel_order`, GTT tools) that act on the live account, so the safety rules below apply to them.

## Project layout

```
utils/                 # shared code, imported as `utils.*`
  env.py               # load_env(): reads credentials from .env
  kite.py              # Zerodha login()
  dhan.py              # Dhan login()
  fyers.py             # Fyers login() (token saved for the day), candles() (cached in data/fyers/candles.db)
  telegram.py          # send_message(), find_chat_ids()
  yahoo.py             # get_price(): free prices when the broker API can't quote
  logs.py              # setup_logging(strategy): per-run log file, returns the run ID
  store.py             # record(strategy, table, rows): data for analysis, one SQLite file per strategy
  <broker>.py          # one module per broker
strategies/            # strategy code
  notebooks/           # notebooks
logs/<strategy>/       # one log per run, <start time>.log; kept 90 days (git-ignored)
data/<strategy>/       # <strategy>.db: all runs' data (prices, alerts, holdings, later orders); git-ignored
docs/
  oracle-cloud.md      # running this project on an Oracle Cloud Always Free server
```

- Put reusable code (login, data loading, indicators, helpers) in `utils/`, not in notebooks or strategy files. Notebooks and strategies should only import and call it.
- The project is installed in editable mode (`pip install -e .` from `pyproject.toml`), so `from utils.kite import login` works from any folder. Never add `sys.path` hacks.
- New top-level packages must be added to `packages` in `pyproject.toml`, then reinstall.
- Each broker's or service's credentials go in `.env` with a prefix (`KITE_`, `DHAN_`, `TELEGRAM_`, ...).
- If code is likely to be reused, put it in `utils/` from the start and say so, rather than waiting to be asked.
- Strategies that run unattended call `setup_logging('<strategy>')` first, and save anything worth analysing later (prices, signals, alerts, orders) with `utils.store.record(strategy, ...)`, tagged with the run ID.

## Environment

- Python virtualenv: `.venv/` (activate with `source .venv/bin/activate`)
- Credentials: all broker keys live in the git-ignored `.env` (`KITE_*`, `DHAN_*`). VS Code loads it into terminals (`python.terminal.useEnvFile`), so the `dhanhq` skill's helpers also find `DHAN_CLIENT_ID` / `DHAN_ACCESS_TOKEN`. Never hardcode, print or commit them, and don't create a `config.json`.

## Safety rules

This code can trade a live account with real money.
- Never place, modify or cancel a live order without showing the order details and getting explicit user confirmation.
- Default to LIMIT orders and the minimum quantity (1 share / 1 lot) unless told otherwise.
- Validate F&O quantities against the exchange lot size.
- Prefer backtests, paper trading or the Dhan sandbox before anything runs live.

## Learnings

- Broker APIs return empty lists when there's nothing to show (no positions today, no holdings). `pd.DataFrame([])` has no columns, so check `df.empty` before selecting columns.
- Kite and Dhan access tokens expire daily. Dhan reports this as `DH-901 Invalid_Authentication`; ask the user to refresh the token rather than debugging the code.
- The Kite API app is on the free Personal plan: `ltp`, `quote`, `ohlc` and historical data raise `PermissionException: Insufficient permission`. Holdings, positions and orders work, and `holdings()` includes a live `last_price`.
- Jupyter runs a notebook from the notebook's own folder, so paths relative to the project root break. Import from `utils` instead.
- Fyers' Standard plan allows 50 API requests a minute (error -360 above it). `utils.fyers` spaces history requests 1.25 s apart; scripts that poll many symbols should narrow the list after the first pass.
