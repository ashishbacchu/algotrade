"""Data for later analysis: one SQLite file per strategy, data/<strategy>/<strategy>.db.

The same layout as the logs (logs/<strategy>/), except that data is one file for all of a strategy's runs,
so questions across days are a single query. Rows carry the run ID to tell runs apart.

It holds your prices, alerts and holdings, so it is git-ignored. Back it up off the server now and then.
Tables and columns are created on first use, so a strategy just records what it has:

    record('price_alerts', 'alerts', {'run_id': run_id, 'symbol': 'TCS', 'price': 3500.0})

Read it with pandas:

    import sqlite3, pandas as pd
    from utils.store import db_path
    alerts = pd.read_sql('SELECT * FROM alerts', sqlite3.connect(db_path('price_alerts')))
"""

import sqlite3
from datetime import datetime

from utils.env import ROOT

DATA = ROOT / 'data'


def _check_name(name):
    """Strategy, table and column names come from code, never from outside input; refuse anything unusual."""
    if not name.isidentifier():
        raise ValueError(f'Not a valid strategy, table or column name: {name!r}')
    return name


def db_path(strategy):
    """The strategy's database file, data/<strategy>/<strategy>.db (it may not exist yet)."""
    strategy = _check_name(strategy)
    return DATA / strategy / f'{strategy}.db'


def record(strategy, table, rows):
    """Append one row (a dict) or several (a list of dicts) to `table` in the strategy's database.

    Each row gets a `time` column (now, IST) unless it has one. Missing folders, tables and columns are added.
    """
    rows = [rows] if isinstance(rows, dict) else list(rows)
    if not rows:
        return
    now = f'{datetime.now():%Y-%m-%d %H:%M:%S}'
    rows = [{'time': now, **row} for row in rows]
    table = _check_name(table)
    columns = list(dict.fromkeys(_check_name(c) for row in rows for c in row))  # every column, first-seen order

    path = db_path(strategy)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, timeout=30) as db:  # commits on success
        db.execute(f'CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY)')
        existing = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
        for column in columns:
            if column not in existing:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
        placeholders = ', '.join('?' for _ in columns)
        db.executemany(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
            [[row.get(c) for c in columns] for row in rows],
        )
    db.close()


def query(strategy, sql, params=()):
    """Run a SELECT on the strategy's database and return rows as dicts; [] if the database or table doesn't exist yet."""
    path = db_path(strategy)
    if not path.exists():
        return []
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in db.execute(sql, params)]
    except sqlite3.OperationalError as e:
        if 'no such table' in str(e):
            return []
        raise
    finally:
        db.close()
