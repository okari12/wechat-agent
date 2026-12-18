"""Pool connections only after ending the snapshot and closing its outstanding cursors."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier

import pytest

from wechat_agent.v3.storage import Store


@pytest.fixture
def readers(tmp_path, monkeypatch):
    store = Store(tmp_path)
    connect = sqlite3.connect
    opened = []

    def track(*args, **kw):
        connection = connect(*args, **kw)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", track)
    with store.write() as db:
        db.execute("CREATE TABLE sample(value INTEGER)")
        db.executemany("INSERT INTO sample VALUES(?)", [(1,), (2,)])
    try:
        yield store, opened
    finally:
        store.close()


def test_reused_connection_reopens_the_snapshot_and_expires_old_handles(readers):
    store, opened = readers
    with store.read() as first:
        rows = first.execute("SELECT value FROM sample")
        assert rows.fetchone()[0] == 1
    with store.write() as db:
        db.execute("UPDATE sample SET value=5")
    with store.read() as second:
        assert len(opened) == 1 and second is not first
        assert second.execute("SELECT SUM(value) FROM sample").fetchone()[0] == 10
        with pytest.raises(sqlite3.ProgrammingError):
            first.execute("SELECT value FROM sample")
        with pytest.raises(sqlite3.ProgrammingError):
            rows.fetchone()
    assert not opened[0].in_transaction
    assert store._writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0


def test_nested_reads_are_independent_and_idle_pool_bounded(readers):
    store, opened = readers
    with store.read() as first:
        assert first.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 2
        with store.write() as db:
            db.execute("DELETE FROM sample")
        with ExitStack() as stack:
            for i in range(7):
                other = stack.enter_context(store.read())
                assert other.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 0
        assert first.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 2
    assert len(opened) == 8
    retained = 0
    for db in opened:
        try:
            db.execute("SELECT 1")
            retained += 1
        except sqlite3.ProgrammingError:
            pass
    assert 1 <= retained <= 2
    store.close()
    for db in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")


def test_two_threads_do_not_share_a_snapshot_and_can_exchange_idle_connections(readers):
    store, opened = readers
    wait = Barrier(2, timeout=3)

    def one():
        with store.read() as db:
            assert db.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 2
            wait.wait()
            wait.wait()
            assert db.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 2

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(one)
        wait.wait()
        with store.write() as db:
            db.execute("DELETE FROM sample")
        with store.read() as db:
            assert db.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 0
        wait.wait()
        future.result(timeout=3)
        with store.read() as db:
            assert db.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 0
    assert len(opened) == 2


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM sample",
        "CREATE TEMP TABLE private(x)",
        "ATTACH DATABASE ':memory:' AS extra",
        "PRAGMA query_only=OFF",
        "PRAGMA foreign_keys=OFF",
    ],
)
def test_a_reader_cannot_leave_connection_state_for_the_next_request(readers, statement):
    store, opened = readers
    with store.read() as reader:
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute(statement)
    with store.read() as reader:
        assert reader.execute("PRAGMA foreign_keys").fetchone()[0]
        assert reader.execute("PRAGMA query_only").fetchone()[0]
        # SQLite can initialize its empty temp schema before rejecting the DDL.
        assert {row[1] for row in reader.execute("PRAGMA database_list")} <= {"main", "temp"}
        assert not reader.execute("SELECT 1 FROM sqlite_temp_master").fetchall()
        assert reader.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 2


def test_exception_discards_reader_and_close_while_checked_out_never_reopens(readers):
    store, opened = readers
    with pytest.raises(RuntimeError), store.read() as db:
        db.execute("SELECT 1")
        raise RuntimeError("cancelled")
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")
    with store.read() as db:
        store.close()
        assert db.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[1].execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError), store.read():
        pass
