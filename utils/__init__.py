"""Infrastructure shared by strategies, and nothing about any one strategy. One sub-folder per category:

core/           env.py       load_env(): credentials from .env; ROOT, the project folder
                run.py       start_run(), record(), try_record(), query(): each run's log and SQLite database in data/<strategy>/
brokers/        kite.py      Zerodha: login(), holding_quantity()
                dhan.py      Dhan: login() (PIN + TOTP, token saved in data/dhan/ for its 24 hours)
                fyers.py     Fyers: login(), candles() (cached in data/fyers/), quotes(), symbol_master(), live_feed()
market_data/    yahoo.py     get_price(), candles(): free, no login, when a broker can't quote
notifications/  telegram.py  send_message(), try_send(), read_messages(), find_chat_ids(), last_update_id()
costs/          charges.py   intraday_order_charges(): brokerage, STT, exchange, SEBI, stamp duty, GST

Import with the full path, e.g. `from utils.brokers.kite import login`. Keep this list and the one in AGENTS.md
up to date when a module or public function is added, renamed or removed.
"""
