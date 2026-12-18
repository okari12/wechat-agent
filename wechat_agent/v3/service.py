"""V3 foreground worker lifecycle. Timers and receipt recovery never wait on a model."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import sqlite3
from threading import Event, Thread

from . import voice
from .assets import sweep
from .calendar import DAY
from .contracts import Rejected, Scope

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
                    # A disabled group may still have a submission awaiting its final receipt.
                    keys = [scope.key] if scope else [r[0] for r in db.execute(
                        "SELECT s FROM scopes c WHERE enabled OR EXISTS (SELECT 1 FROM outbox o "
                        "WHERE o.s=c.s AND o.state='submitting')")]
                    for s in keys:
                        app.delivery.recover(db, s, now)
                        voice.expire(db, s, now)
            except sqlite3.Error:
                _LOG.warning("v3_timer_storage_busy")
            stop.wait(interval)

    def media_index():
        warned = False
        while not stop.is_set():
            try:
                if scope:
                    targets = [scope]
                else:
                    with app.store.read() as db:
                        targets = [Scope(*r) for r in db.execute(
                            "SELECT account,kind,peer FROM scopes c JOIN media_policy m ON c.s=m.s "
                            "WHERE c.enabled AND m.enabled AND m.indexing='all'")]
                state = "idle"
                for target in targets:
                    if stop.is_set():
                        return
                    try:
                        step = app.media.reindex(target, batch=2)["state"]
                    except Rejected:
                        continue  # Operator disabled this group during the sweep.
                    if step in ("busy", "low_space"):
                        state = step
                        break
                    if step == "batch":
                        state = step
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
