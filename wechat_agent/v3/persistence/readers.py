"""Independent SQLite WAL snapshots. Limit idle memory, never queue readers behind one another."""

import sqlite3
import threading
from contextlib import contextmanager
from weakref import ref


def _policy(action, name, arg, database, source):
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    if (
        action == sqlite3.SQLITE_PRAGMA
        and arg is not None
        and name.lower() not in ("table_info", "table_xinfo", "index_info")
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class Snapshot:
    def __init__(self, db):
        self._db = db
        self._cursors = []

    def execute(self, statement, parameters=()):
        if self._db is None:
            raise sqlite3.ProgrammingError("expired read snapshot")
        cursor = self._db.execute(statement, parameters)
        self._cursors.append(ref(cursor))
        return cursor

    def _release(self):
        self._db = None
        for pointer in self._cursors:
            if (cursor := pointer()) is not None:
                cursor.close()
        self._cursors.clear()


class Readers:
    def __init__(self, path):
        self._uri = path.as_uri() + "?mode=ro"
        self._idle = []
        self._closed = False
        self._lock = threading.Lock()

    def _take(self):
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("closed store")
            if self._idle:
                return self._idle.pop()
        db = sqlite3.connect(self._uri, uri=True, isolation_level=None, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA foreign_keys=ON")
            db.set_authorizer(_policy)
            return db
        except BaseException:
            db.close()
            raise

    @contextmanager
    def read(self):
        db = self._take()
        view = Snapshot(db)
        try:
            db.execute("BEGIN")
            try:
                yield view
            finally:
                view._release()
            db.rollback()
        except BaseException:
            db.close()
            raise
        with self._lock:
            if not self._closed and len(self._idle) < 2:
                self._idle.append(db)
                return
        db.close()

    def close(self):
        with self._lock:
            self._closed = True
            while self._idle:
                self._idle.pop().close()
