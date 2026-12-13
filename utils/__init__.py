"""Infrastructure shared by strategies, and nothing about any one strategy. Modules by category:

Core            env.py       load_env(): credentials from .env
                run.py       start_run(), record(), query(): each run's log and SQLite database in data/<strategy>/
Brokers         kite.py      Zerodha: login(), holding_quantity()
                dhan.py      Dhan: login()
                fyers.py     Fyers: login(), candles() (cached in data/fyers/)
Market data     yahoo.py     get_price(), candles(): free, no login, when a broker can't quote
Notifications   telegram.py  send_message(), read_messages(), find_chat_ids(), last_update_id()
Trading costs   costs.py     intraday_order_charges(): brokerage, STT, exchange, SEBI, stamp duty, GST

Keep this list and the one in AGENTS.md up to date when a module or public function is added, renamed or removed.
"""
