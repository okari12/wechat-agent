"""V3 foreground worker lifecycle. Timers and receipt recovery never wait on a model."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import sqlite3
from threading import Event, Thread

from .assets import sweep
from .calendar import DAY

_LOG = logging.getLogger(__name__)


@contextmanager
def workers(app, scope, *, interval=0.5):
    stop = Event()

    def generate():
        while not stop.is_set():
            try:
                if app.work_one() is not None:
                    continue
            except sqlite3.Error:
                _LOG.warning("v3_worker_storage_busy")
            stop.wait(interval)

    def timers():
        while not stop.is_set():
            try:
                app.register_due()
                with app.store.write() as db:
                    app.delivery.recover(db, scope.key, app.clock())
            except sqlite3.Error:
                _LOG.warning("v3_timer_storage_busy")
            stop.wait(interval)

    # Housekeeping is deliberately outside the scheduler and the write transaction.
    try:
        sweep(app.store, before_ms=app.clock() - 30 * DAY)
    except (OSError, sqlite3.Error):
        _LOG.warning("v3_cache_sweep_failed")
    threads = [Thread(target=generate, name="v3-worker"), Thread(target=timers, name="v3-timer")]
    try:
        for thread in threads:
            thread.start()
        yield
    finally:
        stop.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join()
