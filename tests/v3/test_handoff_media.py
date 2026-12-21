"""Read only pre-staged, per-conversation image files. Any hole keeps its ordinal."""

import json
import os
from hashlib import sha256

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.media import library as media

from .test_handoff import OLD, OTHER, ROOM, SEC, add, imported, rows
from .test_handoff import legacy as legacy  # noqa: PLC0414 - shared pytest fixture
from .test_media import picture


def test_files_are_opt_in_deduplicated_without_indexing_or_implicit_authorization(legacy):
    old, source = legacy
    root = old.parent / "group"
    root.mkdir()
    data = picture()
    checksum = sha256(data).hexdigest()
    path = root / "one.png"
    path.write_bytes(data)
    with source.transaction() as db:
        add(db, "pic", "325", "[图片]", kind="image", path=str(path))
        add(db, "record", "326", "转发", kind="forward")
        db.execute(
            "INSERT INTO forward_media VALUES('record',3,?)",
            (json.dumps([None, ["file", str(path)], ["file", "missing"]]),),
        )
    with imported(legacy, name="plain") as (db, receipt):
        assert receipt["files"] == 0
        assert not rows(db, "SELECT sha FROM media_files")
    with imported(legacy, media_roots={ROOM: root}) as (db, receipt):
        assert receipt["files"] == 1 and receipt["missing"] == 0
        assert rows(db, "SELECT sha,mime FROM media_files") == [(checksum, "image/png")]
        assert rows(
            db,
            "SELECT m.ordinal,m.state,m.sha FROM media m JOIN events e ON e.s=m.s AND e.key=m.event "
            "ORDER BY e.seq,m.ordinal",
        ) == [(1, "ready", checksum), (1, "missing", ""), (2, "ready", checksum), (3, "missing", "")]
        assert not media.enabled(db, ROOM.key)
        assert not rows(db, "SELECT * FROM media_vectors")
        assert not rows(db, "SELECT * FROM grants WHERE capability='media.read'")
        assert media.load(old.parent / "review", ROOM.key, checksum) == data
        assert not any(str(root) in line for line in db.iterdump())
    assert path.read_bytes() == data


def test_wrong_scope_path_links_corrupt_files_and_forgotten_media_never_enter_library(legacy):
    old, source = legacy
    root = old.parent / "scope"
    root.mkdir()
    secret = old.parent / "private.png"
    secret.write_bytes(picture("blue"))
    (root / "bad").write_bytes(b"invalid")
    (root / "forgotten").write_bytes(picture())
    cases = [secret, root / ".." / secret.name, root / "bad", root / "forgotten"]
    try:
        (root / "link").symlink_to(secret.parent, target_is_directory=True)
        cases.append(root / "link" / secret.name)
    except OSError:
        pass
    try:
        os.link(secret, root / "hard")
        cases.append(root / "hard")
    except OSError:
        pass
    with source.transaction() as db:
        for i, path in enumerate(cases):
            add(db, "pic" + str(i), str(810 + i), "[图片]", kind="image", path=str(path))
        db.execute("INSERT INTO forgotten_sources VALUES(?,?,?)", (OLD, "pic3", SEC))
        add(db, "forward", "999", "转发", kind="forward")
        db.execute("INSERT INTO forward_media VALUES('forward',999999999,'[bad')")
    with imported(legacy, media_roots={ROOM: root}) as (db, receipt):
        assert receipt["files"] == 0
        assert not rows(db, "SELECT * FROM media_files")
        assert not rows(db, "SELECT * FROM media WHERE state IN ('ready','pending')")
        assert len(rows(db, "SELECT * FROM media")) <= len(cases) + 24
        assert not any(str(secret) in line for line in db.iterdump())
    assert secret.read_bytes() == picture("blue")
    for roots in ({OTHER: root}, {ROOM: root, OTHER: root / "inner"}):
        with pytest.raises(Rejected, match="media_root"), imported(legacy, name="wrong", media_roots=roots):
            pass


def test_two_bound_rooms_cannot_share_image_roots_and_forward_length_is_bounded(legacy):
    old, source = legacy
    root = old.parent / "staged"
    child = root / "inner"
    child.mkdir(parents=True)
    with (
        pytest.raises(Rejected, match="overlap"),
        imported(legacy, scopes=(ROOM, OTHER), media_roots={ROOM: root, OTHER: child}),
    ):
        pass
    data = picture("green")
    (child / "file").write_bytes(data)
    with source.transaction() as db:
        add(db, "many", "120", "转发", kind="forward")
        db.execute("INSERT INTO forward_media VALUES('many',10000,?)", (json.dumps([["id", "inner/file"]]),))
    with imported(legacy, media_roots={ROOM: root}) as (db, receipt):
        assert receipt["files"] == 1
        assert rows(db, "SELECT count(*),sum(incomplete),max(ordinal),sum(state='ready') FROM media") == [
            (24, 24, 24, 1)
        ]
        assert not rows(db, "SELECT * FROM media WHERE expires>0")
