"""O04. Point-in-time recovery remains offline until later changes have been reconciled."""
import os
import sqlite3
from hashlib import sha256

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.media import library as media
from wechat_agent.v3.persistence.storage import Store

from .support import ALICE, MONTH, ROOM, ask, deliver
from .test_media import OTHER, offer, picture, put
from .test_memory import remember


def rehearsal(rig):
    app = rig.app
    app.configure(OTHER, enabled=True)
    app.set_media(ROOM, enabled=True)
    remember(rig)
    fact, = app.memories(ROOM, ALICE)
    ask(rig, "forget", "把偏好忘掉", {"action": "forget", "ref": fact["ref"]})
    deliver(rig)
    original = picture()
    put(rig, offer(rig, "a"), original)
    app.receive(ROOM, Message("b", "bob", "私有样本", rig.now[0], reply_to="a"))
    app.receive(OTHER, Message("a", "bob", "另一个群", rig.now[0]))
    ask(rig, "m", "每个月4号提醒发月报", MONTH)
    deliver(rig, status="uncertain")
    return original


def test_backup_includes_committed_wal_and_scoped_references_but_never_starts_a_sender(rig):
    from wechat_agent.v3 import backup

    original = rehearsal(rig)
    root = rig.app.store.root
    source, target = root/"copy", root/"restore"
    (root/"private.txt").write_text("private fixture")
    calls = len(rig.model.calls)
    with rig.app.store.write() as db:
        db.execute("UPDATE events SET body='uncommitted' WHERE key='b'")
        receipt = backup.capture(root, source)
    assert receipt["scopes"] == 2 and receipt["files"] == 1
    rig.app.grant(ROOM, ALICE, set())
    result = backup.restore(source, target, expected=receipt["seal"])
    assert result == receipt == backup.verify(target, expected=receipt["seal"])
    assert not (target/"private.txt").exists() and not (target/"v3.sqlite3").exists()
    manifest = (target/"inventory.json").read_text("utf8")
    assert all(key not in manifest for key in ("私有样本", "alice", "另一个群", str(root)))
    with backup.inspect(target, expected=receipt["seal"]) as db:
        def values(stmt):
            return [tuple(row) for row in db.execute(stmt, (ROOM.key,))]
        assert values("SELECT body,reply_to FROM events WHERE s=? AND key='b'") == [("私有样本", "a")]
        assert values("SELECT count(*) FROM events WHERE s=? AND excluded") == [(1,)]
        assert values("SELECT count(*) FROM facts WHERE s=? AND forgotten") == [(1,)]
        assert values("SELECT count(*) FROM jobs WHERE s=? AND next_at>0 AND state='active'") == [(1,)]
        assert values("SELECT count(*) FROM grants WHERE s=?") == [(3,)]
        assert values("SELECT count(*) FROM receipts WHERE s=? AND result='uncertain'") == [(1,)]
        assert db.execute("SELECT count(*) FROM grants WHERE s=?", (OTHER.key,)).fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM events")
    assert media.load(target, ROOM.key, sha256(original).hexdigest()) == original
    for archived in (source, target):
        with pytest.raises(Rejected, match="isolated"):
            Store(archived)
    assert calls == len(rig.model.calls)
    with pytest.raises(Rejected):
        backup.restore(source, target, expected=receipt["seal"])
    assert backup.verify(target, expected=receipt["seal"]) == receipt


@pytest.mark.parametrize("damaged", ["db", "manifest", "attachment", "missing", "link", "seal", "wal"])
def test_no_publication_of_changed_or_missing_sealed_material(rig, damaged):
    from wechat_agent.v3 import backup

    data = rehearsal(rig)
    root = rig.app.store.root
    source, target = root/"sealed", root/"target"
    result = backup.capture(root, source)
    path = media._path(source, ROOM.key, sha256(data).hexdigest())
    seal = result["seal"]
    if damaged == "attachment":
        path.write_bytes(b"forged")
    if damaged == "manifest":
        (source/"inventory.json").write_text("{}")
    if damaged == "db":
        with (source/"inspection.sqlite3").open("ab") as stream:
            stream.write(b"extra")
    if damaged == "wal":
        (source/"inspection.sqlite3-wal").write_bytes(b"extra")
    if damaged in ("link", "missing"):
        path.unlink()
        if damaged == "link":
            os.link(root/path.name, path)
    if damaged == "seal":
        seal = "f"*64
    with pytest.raises(Rejected):
        backup.restore(source, target, expected=seal)
    assert not target.exists()
    assert media.load(root, ROOM.key, sha256(data).hexdigest()) == data


def test_missing_before_capture_is_a_reported_gap_and_must_not_change_later(rig):
    from wechat_agent.v3 import backup

    data = rehearsal(rig)
    root = rig.app.store.root
    asset = media._path(root, ROOM.key, sha256(data).hexdigest())
    asset.unlink()
    first = backup.capture(root, root/"sealed")
    assert first["missing"] == 1 and first["files"] == 0
    assert backup.restore(root/"sealed", root/"copy", expected=first["seal"])["missing"] == 1
    (root/"copy"/asset.name).write_bytes(data)
    with pytest.raises(Rejected):
        backup.verify(root/"copy", expected=first["seal"])


def test_never_initialize_a_source_or_follow_an_invalid_output_name(rig):
    from wechat_agent.v3 import backup

    root = rig.app.store.root
    path = root/"not-a-backup"
    with pytest.raises(Rejected):
        backup.capture(path, root/"target")
    assert not path.exists()
    path.mkdir()
    with pytest.raises(Rejected):
        backup.capture(root, path)
    assert not list(path.iterdir())
    ask(rig, "m", "每个月4号提醒发月报", MONTH)
    with rig.app.store.write() as db:
        db.execute("UPDATE outbox SET asset='../unexpected-name'")
    with pytest.raises(Rejected):
        backup.capture(root, root/"invalid")
    assert not (root/"invalid").exists()


def test_pending_generated_media_preserves_relative_names_and_content_without_sending(rig):
    from wechat_agent.v3 import backup
    from wechat_agent.v3.workspace import assets

    from .test_speech import wav

    app, root = rig.app, rig.app.store.root
    source = root/"source"
    source.mkdir()
    movie = source/"video.mp4"
    movie.write_bytes(b"synthetic-stream"*20)
    original = [assets.publish_video(root, movie), assets.render_share(root, picture()),
                assets.render_voice(root, wav(), 30)]
    for i, kind in enumerate(("video", "image", "voice")):
        run = ask(rig, f"job-{i}", "查看提醒", {"action": "list"})
        with app.store.write() as db:
            db.execute("UPDATE outbox SET kind=?,asset=? WHERE run=?", (kind, original[i], run))
    first = backup.capture(root, root/"backup")
    assert first["files"] == 3 and not first["missing"]
    backup.restore(root/"backup", root/"recovered", expected=first["seal"])
    for name in original:
        assert (root/name).read_bytes() == (root/"recovered"/name).read_bytes()
    for target in (root/"backup", root/"recovered"):
        with backup.inspect(target, expected=first["seal"]) as db:
            assert db.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0] == 3
            assert not db.execute("SELECT count(*) FROM attempts").fetchone()[0]


def test_corrupt_inbound_size_or_interrupted_copy_leaves_source_alone(rig, monkeypatch):
    from wechat_agent.v3 import backup

    original = rehearsal(rig)
    root = rig.app.store.root
    with rig.app.store.write() as db:
        db.execute("UPDATE media_files SET size=size+1")
    with pytest.raises(Rejected):
        backup.capture(root, root/"inconsistent")
    assert not (root/"inconsistent").exists()
    with rig.app.store.write() as db:
        db.execute("UPDATE media_files SET size=size-1")
    with monkeypatch.context() as patch:
        def unavailable(*_):
            raise OSError("full")
        patch.setattr(backup, "_publish", unavailable)
        with pytest.raises(OSError):
            backup.capture(root, root/"aborted")
    assert not list(root.glob(".review-*")) and not (root/"aborted").exists()
    assert media.load(root, ROOM.key, sha256(original).hexdigest()) == original
