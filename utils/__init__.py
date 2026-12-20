"""Infrastructure shared by strategies, and nothing about any one strategy. One sub-folder per category:

core/           env.py       load_env(): credentials from .env; ROOT, the project folder
                run.py       start_run(), record(), try_record(), query(): each run's log and SQLite database in data/strategies/<strategy>/
brokers/        api.py       get_broker(), require(), holding_quantity(): selector and shared read-only contract
                kite.py      login(fresh=False), symbol(), holdings(), quotes(), candles(); holding_quantity() for raw SDK rows
                dhan.py      login(fresh=False), profile(fresh=False), symbol(), holdings(), quotes(), candles(); PIN/TOTP token cache in data/historical/dhan/
                fyers.py     login(fresh=False), symbol(), holdings(), quotes(), candles(), symbol_master(), live_feed()
                All expose symbol_master()/live_feed(); Kite/Dhan explicitly reject these unimplemented adapters.
market_data/    yahoo.py     get_price(), candles(): free, no login, when a broker can't quote
notifications/  telegram.py  send_message(), try_send(), read_messages(), find_chat_ids(), last_update_id()
costs/          charges.py   intraday_order_charges(): brokerage, STT, exchange, SEBI, stamp duty, GST

Import with the full path, e.g. `from utils.brokers.kite import login`. Keep this list and the one in AGENTS.md
up to date when a module or public function is added, renamed or removed.
"""
