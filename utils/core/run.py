"""A strategy run's log and data, side by side in data/strategies/<strategy>/ and named by the run's start time:

    data/strategies/price_alerts/2026-12-14_09-10-00.log   what happened during the run, to read
    data/strategies/price_alerts/2026-12-14_09-10-00.db    what it saw and did (prices, alerts, orders), as SQLite tables

data/strategies/ mirrors strategies/ and is git-ignored, because it holds your prices, alerts and holdings. Back it up
off the server now and then. Logs older than 90 days are deleted at the start of each run; databases are
kept, because strategies read their earlier runs (for example, so an alert is never sent twice).

    run_id = start_run('price_alerts')   # first thing in main(): logging goes to the run's .log from here on
    record('price_alerts', run_id, 'alerts', {'symbol': 'TCS', 'price': 3500.0})
    try_record('price_alerts', run_id, 'prices', rows)   # the same, but a database problem never stops the script
    query('price_alerts', 'SELECT symbol, price FROM alerts')   # every run's database, oldest first

A strategy's other scripts keep their runs in a sub-folder: start_run('orb_alerts/backtest') writes to
data/strategies/orb_alerts/backtest/. Read the data with pandas:

    import pandas as pd
    from utils.core.run import query
    alerts = pd.DataFrame(query('price_alerts', 'SELECT * FROM alerts'))
"""

import logging
import signal
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from utils.core.env import ROOT

DATA = ROOT / 'data' / 'strategies'  # each strategy's runs; brokers' files are in data/historical/
KEEP_LOG_DAYS = 90  # older log files of the same strategy are deleted at the start of each run

log = logging.getLogger(__name__)


def _check_name(name):
    """Strategy, table and column names come from code, never from outside input; refuse anything unusual."""
    if not name.isidentifier():
        raise ValueError(f'Not a valid strategy, table or column name: {name!r}')
    return name


def folder(strategy):
    """data/strategies/<strategy>/ for a name like 'price_alerts' or 'orb_alerts/backtest' (it may not exist yet)."""
    return DATA.joinpath(*(_check_name(part) for part in strategy.split('/')))


def start_run(strategy, keep_days=KEEP_LOG_DAYS):
    """Start logging a run of `strategy` and return its run ID: the start time, which names its .log and .db.

    Lines go to the run's log file, and to the terminal too when run by hand. Under cron only crashes
    from before this call reach the cron output (data/cron.log); later crashes are written to the run's log.
    A stop request (SIGTERM from pkill or timeout) becomes a KeyboardInterrupt, so a script that handles
    Ctrl+C (for example, to send an end-of-day summary) handles both. Call it from the main thread.
    """
    path = folder(strategy)
    path.mkdir(parents=True, exist_ok=True)

    cutoff = time.time() - keep_days * 86400
    for old in path.glob('*.log'):
        if old.stat().st_mtime < cutoff:
            old.unlink()

    run_id = f'{datetime.now():%Y-%m-%d_%H-%M-%S}'
    handlers = [logging.FileHandler(path / f'{run_id}.log', encoding='utf-8')]
    if sys.stderr.isatty():
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        format='%(asctime)s %(levelname)s %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        level=logging.INFO,
        handlers=handlers,
        force=True,
    )
    sys.excepthook = lambda *exc: logging.critical('Crashed', exc_info=exc)
    signal.signal(signal.SIGTERM, _stop)
    return run_id


def _stop(signum, frame):
    """Turn a stop request into the same clean exit as Ctrl+C."""
    # timeout sends SIGTERM twice (to the script, then to its whole process group); ignore repeats while shutting down
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def record(strategy, run_id, table, rows):
    """Append one row (a dict) or several (a list of dicts) to `table` in the run's database, data/strategies/<strategy>/<run_id>.db.

    Each row gets a `time` column (now, IST) unless it has one. Missing folders, tables and columns are added.
    """
    rows = [rows] if isinstance(rows, dict) else list(rows)
    if not rows:
        return
    now = f'{datetime.now():%Y-%m-%d %H:%M:%S}'
    rows = [{'time': now, **row} for row in rows]
    table = _check_name(table)
    columns = list(dict.fromkeys(_check_name(c) for row in rows for c in row))  # every column, first-seen order

    if not run_id or Path(run_id).name != run_id or '\\' in run_id or run_id in ('.', '..'):
        raise ValueError('run_id must be a filename, not a path')
    path = folder(strategy) / f'{run_id}.db'
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:  # close even on rollback
        db.execute(f'CREATE TABLE IF NOT EXISTS "{table}" (id INTEGER PRIMARY KEY)')
        existing = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
        for column in columns:
            if column not in existing:
                db.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}"')
        placeholders = ', '.join('?' for _ in columns)
        names = ', '.join(f'"{column}"' for column in columns)
        db.executemany(
            f'INSERT INTO "{table}" ({names}) VALUES ({placeholders})',
            [[row.get(c) for c in columns] for row in rows],
        )


def try_record(strategy, run_id, table, rows):
    """record() for scripts that must keep running: a database problem is logged and returns False instead of raising."""
    try:
        record(strategy, run_id, table, rows)
        return True
    except (sqlite3.Error, OSError) as e:
        log.warning('Could not save to %s (%s)', table, e)
        return False


def query(strategy, sql, params=()):
    """Run a SELECT on each of the strategy's run databases, oldest first, and return all rows as dicts.

    Each row gets the `run_id` of the database it came from, unless it has its own. Databases without the
    table are skipped, so a strategy that has never run returns [].
    """
    rows = []
    for path in sorted(folder(strategy).glob('*.db')):
        db = sqlite3.connect(path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            rows += [{'run_id': path.stem, **dict(row)} for row in db.execute(sql, params)]
        except sqlite3.OperationalError as e:
            if 'no such table' not in str(e):
                raise
        finally:
            db.close()
    return rows
