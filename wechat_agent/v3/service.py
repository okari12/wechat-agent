"""V3 foreground worker lifecycle. Timers and receipt recovery never wait on a model."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import sqlite3
from threading import Event, Thread

from . import voice
from .assets import sweep
from .calendar import DAY
from .contracts import Rejected

_LOG = logging.getLogger(__name__)


@contextmanager
def workers(app, scope, *, interval=0.5):
    stop = Event()

    def generate(lane):
        while not stop.is_set():
            try:
                if app.work_one(lane=lane) is not None:
                    continue
            except sqlite3.Error:
                _LOG.warning("v3_worker_storage_busy")
            stop.wait(interval)

    def timers():
        while not stop.is_set():
            try:
                app.register_due()
                with app.store.write() as db:
                    now = app.clock()
                    app.delivery.recover(db, scope.key, now)
                    voice.expire(db, scope.key, now)
            except sqlite3.Error:
                _LOG.warning("v3_timer_storage_busy")
            stop.wait(interval)

    def media_index():
        warned = False
        while not stop.is_set():
            try:
                state = app.media.reindex(scope, batch=2)["state"]
                if state == "low_space" and not warned:
                    _LOG.warning("v3_image_index_low_space")
                warned = state == "low_space"
            except (OSError, sqlite3.Error, Rejected, ImportError):
                state = "blocked"
                _LOG.warning("v3_image_index_paused")
            stop.wait({"batch": 0.25, "busy": 1}.get(state, 30))

    # Housekeeping is deliberately outside the scheduler and the write transaction.
    try:
        sweep(app.store, before_ms=app.clock() - 30 * DAY)
    except (OSError, sqlite3.Error):
        _LOG.warning("v3_cache_sweep_failed")
    threads = [Thread(target=generate, args=("chat",), name="v3-worker"),
               Thread(target=generate, args=("share",), name="v3-shares"),
               Thread(target=timers, name="v3-timer"),
               Thread(target=media_index, name="v3-image-index")]
    try:
        for thread in threads:
            thread.start()
        yield
    finally:
        stop.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join()
