"""Offline V3 snapshot and restore rehearsal. Nothing here schedules or delivers messages."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from .contracts import Rejected, encode
from .media import audio, video
from .media import library as media
from .workspace import assets

DATABASE = "inspection.sqlite3"
MANIFEST = "inventory.json"
ARCHIVE_ID = 0x57585233
_QUERIES = {
    "events": "events", "replies": "events WHERE reply_to!=''", "excluded": "events WHERE excluded",
    "permissions": "grants", "forgotten": "facts WHERE forgotten", "jobs": "jobs",
    "scheduled": "jobs WHERE state='active' AND next_at>0",
    "unresolved": "outbox WHERE state IN ('submitting','uncertain')",
    "receipts": "receipts", "media": "media_files",
}


def _regular(path):
    item = path.lstat()
    if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1 or getattr(item, "st_file_attributes", 0) & 0x400:
        raise Rejected("unsafe_snapshot_file")
    return item


def _stream(path, destination=None, *, limit=None):
    info = _regular(path)
    if limit is not None and not 0 < info.st_size <= limit:
        raise Rejected("invalid_snapshot_size")
    check = sha256()
    output = (destination/path.name).open("xb") if destination else nullcontext()
    with output as target, path.open("rb") as source:
        if not os.path.samestat(info, os.fstat(source.fileno())):
            raise Rejected("changed_snapshot_file")
        while block := source.read(1 << 20):
            check.update(block)
            if target:
                target.write(block)
        if target:
            target.flush()
            os.fsync(target.fileno())
    return check.hexdigest()


@contextmanager
def _reader(path, *, sealed):
    _regular(path)
    if sealed and any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise Rejected("unexpected_snapshot_sidecar")
    uri = path.resolve().as_uri() + "?mode=ro" + ("&immutable=1" if sealed else "")
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if (db.execute("PRAGMA application_id").fetchone()[0] != (ARCHIVE_ID if sealed else 0x57584133)
                or db.execute("PRAGMA user_version").fetchone()[0] != 1):
            raise Rejected("foreign_database")
        if sealed and (db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                       or db.execute("PRAGMA foreign_key_check").fetchone()):
            raise Rejected("invalid_snapshot_database")
        yield db


def _references(db, root):
    for scope, key, size in db.execute("SELECT s,sha,size FROM media_files ORDER BY s,sha"):
        if not re.fullmatch("[0-9a-f]{64}", key) or not 0 < size <= media.MAX_BYTES:
            raise Rejected("invalid_media_record")
        yield media._path(root, scope, key).name, key, size, True
    names = db.execute("SELECT asset FROM outbox UNION SELECT asset FROM share_payloads "
                       "UNION SELECT preview FROM share_payloads ORDER BY 1")
    for name, in names:
        if not name:
            continue
        for pattern, limit in ((assets._NAME, assets.MAX_IMAGE), (assets._VIDEO, video.MAX_SIZE),
                               (assets._VOICE, audio.MAX_WAV)):
            if match := pattern.fullmatch(name):
                yield name, match[1], limit, False
                break
        else:
            raise Rejected("invalid_snapshot_reference")


def _inventory(db, database, root, destination=None):
    scopes = {s: {} for s, in db.execute("SELECT s FROM scopes")}
    if not all(re.fullmatch("[0-9a-f]{64}", s) for s in scopes):
        raise Rejected("invalid_scope")
    for key, source in _QUERIES.items():
        for s, amount in db.execute("SELECT s,COUNT(*) FROM " + source + " GROUP BY s"):
            scopes[s][key] = amount
    files, missing = {}, []
    for name, expected, limit, exact in _references(db, root):
        path = root/name
        if not os.path.lexists(path):
            missing.append(name)
            continue
        if exact and _regular(path).st_size != limit:
            raise Rejected("invalid_snapshot_size")
        if _stream(path, destination, limit=limit) != expected:
            raise Rejected("invalid_attachment_digest")
        files[name] = expected
    return {"format": 1, "database": database, "scopes": scopes, "files": files, "missing": missing}


def _receipt(inventory):
    return {"seal": sha256(encode(inventory).encode()).hexdigest(), "scopes": len(inventory["scopes"]),
            "files": len(inventory["files"]), "missing": len(inventory["missing"])}


@contextmanager
def _stage(target):
    target = Path(target)
    if os.path.lexists(target) or not target.parent.is_dir():
        raise Rejected("snapshot_destination_not_empty")
    with TemporaryDirectory(prefix=".review-", dir=target.parent) as folder:
        work = Path(folder)
        yield work
        if os.path.lexists(target):
            raise Rejected("snapshot_destination_not_empty")
        work.rename(target)


def _publish(work, inventory):
    with (work/MANIFEST).open("xb") as stream:
        stream.write(encode(inventory).encode())
        stream.flush()
        os.fsync(stream.fileno())
    return _receipt(inventory)


def capture(root, target):
    """Freeze a committed WAL snapshot, release the source, then verify immutable media."""
    source = Path(root)/"v3.sqlite3"
    if not source.is_file() or Path(root).is_symlink():
        raise Rejected("invalid_source")
    until = time.monotonic() + 600

    def progress(*_):
        if time.monotonic() > until:
            raise Rejected("snapshot_timeout")

    with _stage(target) as work:
        path = work/DATABASE
        with closing(sqlite3.connect(path)) as dest:
            with _reader(source, sealed=False) as db:
                db.backup(dest, pages=256, progress=progress)
            dest.execute("PRAGMA journal_mode=DELETE")
            dest.execute(f"PRAGMA application_id={ARCHIVE_ID}")
        with _reader(path, sealed=True) as db:
            inventory = _inventory(db, _stream(path), source.parent, work)
        return _publish(work, inventory)


@contextmanager
def _sealed(root, expected):
    root = Path(root)
    path, manifest = root/DATABASE, root/MANIFEST
    if (root.is_symlink() or not path.is_file() or not manifest.is_file()
            or _stream(manifest) != expected):
        raise Rejected("snapshot_mismatch")
    database = _stream(path)
    info = json.loads(manifest.read_bytes())
    if not isinstance(info, dict) or database != info.get("database"):
        raise Rejected("snapshot_mismatch")
    with _reader(path, sealed=True) as db:
        receipt = _receipt(_inventory(db, database, root))
        if receipt["seal"] != expected:
            raise Rejected("snapshot_mismatch")
        yield db, receipt


@contextmanager
def inspect(root, *, expected):
    """Read only a sealed copy. Never take a filesystem path from a manifest."""
    with _sealed(root, expected) as (db, _):
        yield db


def verify(root, *, expected):
    with _sealed(root, expected) as (_, receipt):
        return receipt


def restore(root, target, *, expected):
    """Create a separate, non-runnable review copy. No overwrite and no in-place rollback."""
    with _stage(target) as work:
        with inspect(root, expected=expected) as db:
            database = _stream(Path(root)/DATABASE, work)
            inventory = _inventory(db, database, Path(root), work)
            if _publish(work, inventory)["seal"] != expected:
                raise Rejected("snapshot_mismatch")
        return verify(work, expected=expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choices = parser.add_subparsers(dest="operation", required=True)
    for action in ("capture", "verify", "restore"):
        sub = choices.add_parser(action)
        sub.add_argument("source", type=Path)
        if action != "verify":
            sub.add_argument("destination", type=Path)
        if action != "capture":
            sub.add_argument("--seal", required=True)
    opts = parser.parse_args()
    try:
        if opts.operation == "capture":
            result = capture(opts.source, opts.destination)
        elif opts.operation == "verify":
            result = verify(opts.source, expected=opts.seal)
        else:
            result = restore(opts.source, opts.destination, expected=opts.seal)
    except (OSError, ValueError, sqlite3.Error):
        parser.error("snapshot operation failed, check source, destination, stored seal and available space")
    print(encode(result))


if __name__ == "__main__":
    main()
