"""Per-run log files: logs/<strategy>/<start time>.log, e.g. logs/price_alerts/2026-12-08_09-10-00.log.

Logs are for reading what happened during a run. For data to analyse later, use utils.store.
"""

import logging
import sys
import time
from datetime import datetime

from utils.env import ROOT

LOGS = ROOT / 'logs'
KEEP_DAYS = 90  # older log files of the same strategy are deleted at the start of each run


def setup_logging(strategy, keep_days=KEEP_DAYS):
    """Start logging a run of `strategy` and return its run ID (the start time, also the log file's name).

    Lines go to the run's log file, and to the terminal too when run by hand. Under cron only crashes
    from before this call reach the cron output (logs/cron.log); later crashes are written to the run's file.
    """
    folder = LOGS / strategy
    folder.mkdir(parents=True, exist_ok=True)

    cutoff = time.time() - keep_days * 86400
    for old in folder.glob('*.log'):
        if old.stat().st_mtime < cutoff:
            old.unlink()

    run_id = f'{datetime.now():%Y-%m-%d_%H-%M-%S}'
    handlers = [logging.FileHandler(folder / f'{run_id}.log', encoding='utf-8')]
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
    return run_id
