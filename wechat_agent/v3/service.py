"""V3 foreground worker lifecycle. Timers and receipt recovery never wait on a model."""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from threading import Condition, Event, Thread

from . import dispatch, progress, voice
from .calendar import DAY
from .contracts import Rejected, Scope
from .delivery import enqueue
from .workspace import Workspace

_LOG = logging.getLogger(__name__)


class _Permits:
    """FIFO admission before claiming any run, lease or billable request."""

    def __init__(self, capacity):
        self.changed = Condition()
        self.available = capacity
        self.queue = []

    @contextmanager
    def acquire(self, clock):
        ticket = object()
        with self.changed:
            start = clock() if self.queue or not self.available else None
            self.queue.append(ticket)
            self.changed.notify_all()
            self.changed.wait_for(lambda: self.available and self.queue[0] is ticket)
            self.queue.pop(0)
            self.available -= 1
            self.changed.notify_all()
        try:
            wait = (start, clock()) if start is not None else None
            token = dispatch.connection_wait.set(wait)
            try:
                yield
            finally:
                dispatch.connection_wait.reset(token)
        finally:
            with self.changed:
                self.available += 1
                self.changed.notify_all()


@contextmanager
def workers(app, scope, chat_workers=2, connection_limit=None, *, interval=0.5):
    if type(chat_workers) is not int or chat_workers < 1:
        raise ValueError("invalid_chat_workers")
    if connection_limit is not None and (type(connection_limit) is not int or connection_limit < 1):
        raise ValueError("invalid_connection_limit")
    permits = _Permits(connection_limit or chat_workers + 1)
    stop = Event()

    def generate(lane):
        while not stop.is_set():
            try:
                with permits.acquire(app.clock):
                    if stop.is_set():
                        return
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
                        progress.tick(db, s, now, enqueue)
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
        with app.store.write() as db:
            db.execute("DELETE FROM group_files WHERE expires<=?", (app.clock(),))
        Workspace.collect(app.store, before_ms=app.clock() - 30 * DAY)
    except (OSError, sqlite3.Error):
        _LOG.warning("v3_cache_sweep_failed")
    threads = [Thread(target=generate, args=("chat",), name=f"v3-worker-{i}")
               for i in range(chat_workers)]
    threads += [Thread(target=generate, args=("share",), name="v3-shares"),
                Thread(target=timers, name="v3-timer"),
                Thread(target=media_index, name="v3-image-index")]
    from .recollection import indexing
    threads.append(Thread(target=indexing.worker, args=(app, scope, stop), kwargs={"archive": True}, name="v3-topics"))
    if getattr(app, "history_encoder", None) is not None:
        threads.append(Thread(target=indexing.worker, args=(app, scope, stop), name="v3-text-index"))
    try:
        for thread in threads:
            thread.start()
        yield
    finally:
        stop.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join()
