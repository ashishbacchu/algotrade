# algotrade

Algorithmic trading on Indian exchanges (NSE / BSE / MCX) with Zerodha (`kiteconnect`), Dhan (`dhanhq`) and Fyers (`fyers-apiv3`).

## Project layout

```
utils/                     # infrastructure only, one sub-folder per category; import as `utils.<category>.<module>`
  core/                    #   env.py: load_env(), credentials from .env · run.py: start_run(), record(), try_record(), query(), runs' logs and databases in data/
  brokers/                 #   api.py: get_broker(), require(), holding_quantity(); kite.py dhan.py fyers.py: login(), symbol(), holdings(), quotes(), candles(), symbol_master(), live_feed(); dhan.py also profile()
  market_data/             #   yahoo.py: get_price(), candles() without a broker
  notifications/           #   telegram.py: send_message(), try_send(), read_messages()
  costs/                   #   charges.py: intraday_order_charges()
strategies/
  <strategy>/              # one folder per strategy idea
    <strategy>.ipynb       # practice: try the idea here first; never deployed
    main.py                # main file: settings and main(), the run loop. Start reading and debugging here
    <topic>.py             # the strategy's own functions (rules, signals, messages), used by the main file
    *.csv                  # its inputs (watchlist, universe)
    test_*.py              # its tests, if any
data/                      # git-ignored
  strategies/              #   mirrors strategies/
    <strategy>/            #     <start time>.log and <start time>.db for every run
  historical/              #   brokers' own files: daily tokens, candle cache, symbol masters, SDK logs
    <broker>/              #     data/historical/fyers/candles.db, data/historical/dhan/token.json
  cron.log                 #   crashes before a run's log starts
.env                       # credentials, git-ignored
.env.example               # the same key names without values, committed
requirements.txt           # exact versions of everything in .venv, rewritten on every commit
```

Strategies now: `price_alerts` (Telegram alerts at watchlist levels), `orb_alerts` (opening range breakout paper alerts, plus `backtest.py`; not deployed since its cron job was removed), and `contrarian_liquidity_options_strategy` (paper only: records order books through the free Fyers feed and sends Telegram alerts for the PDF's option pick and its exit; deployed: cron starts it at 09:05 on weekdays; see its docstring for the 5-level / 49-stock limits of free data).

The contrarian entry point owns setup and the feed loop; `session.py` owns the replayable paper session,
with scheduling values supplied by the entry point. Its `--check` mode records feed observations without
creating or closing paper positions. ORB live alerts and backtests share `rules.prepare_candles()` and
`rules.trade_for_day()`; keep entry decisions in that shared replay instead of copying them into a runner.

Keep the project this small:
- Don't add top-level folders or files (docs/, logs/, scripts/, more READMEs or config files). New code goes in a place from the layout above; explanations go in docstrings or this file.
- `utils/` holds infrastructure only: credentials, broker logins and their data, price sources, Telegram, trading costs, and run logs and data. A strategy's own logic (signals, indicators, levels, watchlists, message texts, summaries) goes in that strategy's folder. If a second strategy needs the same logic, ask before moving it to `utils/`.
- Every time you edit a file in `utils/`, check before finishing:
  - The change is infrastructure: no strategy names, rules, parameters or strategy-specific message texts (a failure message says "scripts that use Fyers", not "ORB alerts"). Strategy code goes in its folder instead.
  - It sits in the right category folder from the layout above: broker code in `brokers/<broker>.py`, data sources without a broker in `market_data/`, messaging in `notifications/`, charges in `costs/`, credentials, logs and databases in `core/`. A new module goes in one of these folders, never loose in `utils/`; ask before creating a new category folder.
  - Imports use the full path (`from utils.brokers.kite import login`, `python -m utils.brokers.fyers`), and anything that refers to a moved or renamed module (strategies, notebooks, docstrings, skills, the server's crontab) is updated in the same change.
  - If a module or public function was added, renamed or removed, the category lists here and in `utils/__init__.py` are updated in the same change.
- Every strategy's entry point is `main.py` (`strategies/price_alerts/main.py`). Put all its configurable constants at the top: `BROKER`, inputs, capital/risk, thresholds, timing and paper/backtest settings. It holds `main()`, and reads top to bottom: setup, the loop, the end-of-run summary. Put everything else in topic files next to it (`watchlist.py`, `alerts.py`, `rules.py`) and import them with the full path, `from strategies.price_alerts.watchlist import load_watchlist`, which works from scripts, notebooks, tests and the debugger alike.
- Strategy helpers take settings explicitly; optional defaults resolve `main.py` settings at call time, never copy a second set of constants or capture mutable settings in default arguments. Keep rule explanations in the entry point's docstring so it is the starting point for analysis.
- Select brokers with `from utils.brokers.api import get_broker, require` and `broker = get_broker(BROKER)`. Use the same names and signatures on each broker module: `login(fresh=False)`, `symbol(name, exchange='NSE')`, `holdings()`, `quotes(symbols)`, `candles(symbol, resolution, start, end)`, `symbol_master(segment)`, `live_feed(depth_symbols, quote_symbols, on_depth, on_quote, on_error=None)`. Validate required `CAPABILITIES` before login. The derivatives-master and depth-feed adapters are currently Fyers-only; Kite/Dhan reject those explicitly. Cash/index candles and quotes require the selected broker's data permissions; never silently switch brokers. Holdings share a normalized schema with total quantity (including T1) and unavailable valuation fields set to None. `PRICE_SOURCE = 'yahoo'` remains the explicit default for price alerts because Kite Personal has no quotes.
- Run a strategy from the project root: `.venv/bin/python strategies/<strategy>/main.py`. Its other scripts (such as a backtest) sit in the same folder and run the same way.
- Every run calls `start_run('<strategy>')` first, which logs to `data/strategies/<strategy>/<start time>.log` and returns the run ID. Save anything worth analysing later (prices, signals, alerts, orders) with `record('<strategy>', run_id, table, rows)`, into `data/strategies/<strategy>/<start time>.db`. Read across runs (for example, so an alert is never sent twice) with `query('<strategy>', sql)`. A strategy's other scripts use a sub-folder: `start_run('orb_alerts/backtest')`.
- An unattended strategy must keep running when Telegram or the database hiccups: send with `try_send(text)` and save with `try_record(...)`, which log the problem and return False instead of raising. `start_run()` also turns a stop request (pkill, timeout) into `KeyboardInterrupt`, so one `except KeyboardInterrupt:` handles Ctrl+C and stops alike. Don't copy these helpers into strategies.
- A new idea starts as `strategies/<name>/` holding just `<name>.ipynb` to practise in. It becomes a deployed strategy once it has its main file `main.py` and a cron job on the server; nothing deploys from notebooks. Keep a notebook's own logic out of `utils/` too, and import the strategy's topic files rather than copying them.
- Tests sit next to the code they test, as `test_*.py` (`strategies/<strategy>/`, `utils/<category>/`), and run offline: fake Telegram, brokers, prices and the clock with pytest's `monkeypatch`, and point `utils.core.run.DATA` at `tmp_path`. Run all of them with `.venv/bin/python -m pytest -q` after every change to code and before every commit; a change to a strategy's rules or a `utils/` module comes with a test for it. Never keep tests or check scripts outside the project folder.
- When moving or renaming a strategy or its files, update the paths in its docstrings and the server's crontab in the same change (see Server).
- The project's Python is `.venv/` (`source .venv/bin/activate`), with the project installed in editable mode (`pip install -e .` from `pyproject.toml`), so `utils` and `strategies` import from any folder. Never add `sys.path` hacks. New top-level packages go in `packages` in `pyproject.toml`, then reinstall.
- Install packages with pip into `.venv`, and add the ones the code imports to `dependencies` in `pyproject.toml`. `requirements.txt` holds the exact versions: a git pre-commit hook (`.git/hooks/pre-commit`, set up on this Mac and the server) rewrites it with `pip freeze --exclude-editable` on every commit, so never edit it by hand. After a `git pull`, run `.venv/bin/pip install -r requirements.txt` so the machine matches. On a new clone, copy that hook over first.

## Credentials

- Every key lives in `.env`, with a prefix per broker or service (`KITE_`, `DHAN_`, `FYERS_`, `TELEGRAM_`). `.env` is git-ignored: never commit, print or hardcode its values, and don't create a `config.json`.
- Whenever you add a key to `.env`, add the same key name with no value to `.env.example` in the same change, under the matching comment. `.env.example` is committed and never holds a value.
- VS Code loads `.env` into terminals (`python.terminal.useEnvFile`), so the `dhanhq` skill's helpers also find the Dhan credentials.

## Server

Strategies run unattended on an Oracle Cloud Always Free Ubuntu server: `ssh algotrade`, project in `~/algotrade`, clock in IST. Code reaches it through GitHub: commit and push here, then `git pull` there. Work also happens on the server, so check `git status` there and get its changes pushed before restructuring anything.

`crontab -l` on the server runs this Monday to Friday, from `~/algotrade` with `.venv/bin/python`:
- 09:05 `strategies/contrarian_liquidity_options_strategy/main.py`: paper only, stops by itself at 15:30 (added 14 Dec 2026)
- 09:10 `strategies/price_alerts/main.py`: currently commented out (paused)

The Fyers login (08:45, `-m utils.brokers.fyers`) and `orb_alerts` (09:00) jobs were removed on 13 Dec 2026; their lines are in `~/crontab.bak.20261213-1742` on the server.

Crashes before a run's log starts go to `data/cron.log`. The crontab's comments explain each job.

## Skills

Skills live in `.agents/skills/`; `.claude/skills/` holds symlinks to them so Claude Code finds them (add one for a new skill).

- `dhanhq`: read `.agents/skills/dhanhq/SKILL.md` before writing or running any code that touches Dhan (orders, portfolio, market data, option chains, margin, live feeds, backtests). It covers SDK setup, exchange segments, product types, lot sizes and safety rules. Load its deeper files only when the task needs them: `references/` (detailed docs), `scripts/` (security resolver, order validator, trade logger), `examples/` (runnable reference scripts).
- `kite`: Zerodha's skill for the `kite` CLI (the CLI is not installed yet).
- `broker-integration`: adding a broker module to `utils/` and using it from notebooks and strategies.
- `ibkr`: Interactive Brokers through IB Gateway and `ib_async`: IBKR India (NSE/BSE) and global (US) accounts, contracts, market data, orders, running the Gateway on the server.

## MCP servers

- `kite` (Zerodha's hosted server, `https://mcp.kite.trade/mcp`) is configured in `.vscode/mcp.json`. Log in with its `login` tool, which returns a Kite link for the user to open. It includes order tools (`place_order`, `modify_order`, `cancel_order`, GTT tools) that act on the live account, so the safety rules below apply to them.

## Safety rules

This code can trade a live account with real money.
- Never place, modify or cancel a live order without showing the order details and getting explicit user confirmation.
- Default to LIMIT orders and the minimum quantity (1 share / 1 lot) unless told otherwise.
- Validate F&O quantities against the exchange lot size.
- Prefer backtests, paper trading or the Dhan sandbox before anything runs live.

## Learnings

- Broker APIs return empty lists when there's nothing to show (no positions today, no holdings). `pd.DataFrame([])` has no columns, so check `df.empty` before selecting columns.
- Kite and Dhan access tokens expire daily. Broker `login(fresh=True)` bypasses the cached client; Dhan uses PIN/TOTP and saves its daily token privately in data/historical/dhan/. Data access still requires an active plan.
- Cached Dhan and Fyers clients are rechecked against the on-disk token on every `login()` call. Keep error responses and chained HTTP exceptions out of authentication and Telegram errors: they may contain credentials.
- The Kite API app is on the free Personal plan: `ltp`, `quote`, `ohlc` and historical data raise `PermissionException: Insufficient permission`. Holdings, positions and orders work, and `holdings()` includes a live `last_price`.
- Fyers' Standard plan allows 50 API requests a minute (error -360 above it). `utils.brokers.fyers` spaces history requests 1.25 s apart; scripts that poll many symbols should narrow the list after the first pass.
- Jupyter runs a notebook from the notebook's own folder, so paths relative to the project root break. Import from `utils` and `strategies` instead.
- After `start_run()`, an uncaught exception is written to the run's log, not the terminal. If a strategy stops silently, read the newest `data/strategies/<strategy>/*.log`.
- Printing a huge object (all 40,000 NFO instruments) in a notebook leaves the output blank in VS Code and bloats the `.ipynb`. Show a DataFrame or a filtered slice instead.
