"""Tests for utils/core/run.py: each run's log and database in data/strategies/<strategy>/.

Run: .venv/bin/python -m pytest utils -q
"""

import os
import signal
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import pytest

from utils.core import run


@pytest.fixture
def data(monkeypatch, tmp_path):
    starts = [datetime(2026, 12, 14, 9, 10)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            starts[0] += timedelta(seconds=1)
            return starts[0]

    monkeypatch.setattr(run, 'DATA', tmp_path / 'data')
    monkeypatch.setattr(run, 'datetime', Clock)
    monkeypatch.setattr(sys, 'excepthook', sys.excepthook)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)  # tests don't replace pytest's own handlers
    return tmp_path / 'data'


def test_a_run_writes_a_log_and_a_database_named_by_its_start(data):
    run_id = run.start_run('demo')
    run.record('demo', run_id, 'prices', [{'symbol': 'TCS', 'price': 3500.0}, {'symbol': 'INFY', 'price': 1500.5, 'note': 'x'}])
    assert sorted(p.name for p in (data / 'demo').iterdir()) == [f'{run_id}.db', f'{run_id}.log']
    rows = run.query('demo', 'SELECT symbol, price, note FROM prices')
    assert rows == [{'run_id': run_id, 'symbol': 'TCS', 'price': 3500.0, 'note': None},
                    {'run_id': run_id, 'symbol': 'INFY', 'price': 1500.5, 'note': 'x'}]


def test_query_reads_every_run_and_old_single_databases(data):
    first, second = run.start_run('demo'), run.start_run('demo')
    run.record('demo', first, 'alerts', {'symbol': 'A'})
    run.record('demo', second, 'other', {'x': 1})  # a run without the table is skipped
    old = sqlite3.connect(data / 'demo' / 'demo.db')  # the pre-split layout: one database, run_id in the rows
    old.execute('CREATE TABLE alerts (id INTEGER PRIMARY KEY, run_id, symbol)')
    old.execute("INSERT INTO alerts (run_id, symbol) VALUES ('2026-12-01_09-10-00', 'OLD')")
    old.commit()
    old.close()
    assert [(r['run_id'], r['symbol']) for r in run.query('demo', 'SELECT * FROM alerts')] == [
        (first, 'A'), ('2026-12-01_09-10-00', 'OLD')]
    assert run.query('never_ran', 'SELECT * FROM alerts') == []


def test_sub_folders_and_odd_names(data):
    run.start_run('demo/backtest')
    assert (data / 'demo' / 'backtest').is_dir()
    for bad in ('../escape', 'a b', ''):
        with pytest.raises(ValueError):
            run.folder(bad)
    with pytest.raises(ValueError):
        run.record('demo', 'x', 'drop table', {'a': 1})


def test_old_logs_are_deleted_and_databases_kept(data):
    folder = data / 'demo'
    folder.mkdir(parents=True)
    for name in ('2026-01-01_09-10-00.log', '2026-01-01_09-10-00.db'):
        (folder / name).write_text('')
        os.utime(folder / name, (time.time() - 100 * 86400,) * 2)
    run.start_run('demo')
    assert not (folder / '2026-01-01_09-10-00.log').exists() and (folder / '2026-01-01_09-10-00.db').exists()


@pytest.mark.parametrize('error', [sqlite3.OperationalError('disk I/O error'), PermissionError('read only')])
def test_try_record_never_raises(data, monkeypatch, error):
    def broken(*args):
        raise error

    monkeypatch.setattr(run, 'record', broken)
    assert run.try_record('demo', 'x', 'prices', {'a': 1}) is False


@pytest.mark.parametrize('run_id', ['../outside', '/tmp/outside', 'a/b', 'a\\b', '..', ''])
def test_run_id_cannot_escape_the_strategy_folder(data, run_id):
    with pytest.raises(ValueError, match='run_id'):
        run.record('demo', run_id, 'prices', {'price': 1})


def test_sql_keywords_work_as_table_and_column_names(data):
    run.record('demo', 'test', 'order', {'select': 3})
    assert run.query('demo', 'SELECT "select" FROM "order"') == [{'run_id': 'test', 'select': 3}]


def test_failed_write_closes_connection_and_rolls_back(data, monkeypatch):
    connections = []
    connect = sqlite3.connect

    def opened(*args, **kwargs):
        db = connect(*args, **kwargs)
        connections.append(db)
        return db

    monkeypatch.setattr(run.sqlite3, 'connect', opened)
    with pytest.raises(sqlite3.ProgrammingError):
        run.record('demo', 'test', 'prices', [{'value': 1}, {'value': object()}])
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        connections[0].execute('SELECT 1')
    assert run.query('demo', 'SELECT * FROM prices') == []


def test_a_stop_request_becomes_ctrl_c(monkeypatch):
    ignored = []
    monkeypatch.setattr(signal, 'signal', lambda sig, handler: ignored.append(handler))
    with pytest.raises(KeyboardInterrupt):
        run._stop(signal.SIGTERM, None)
    assert ignored == [signal.SIG_IGN], 'a second SIGTERM while shutting down is ignored'
