"""Per-scope occurrence search and bounded, resumable local indexing."""
from hashlib import sha256
from types import SimpleNamespace

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.media import library as media

from .support import ALICE, ROOM
from .test_media import OTHER, offer, picture, put
from .test_media import photos as photos  # noqa: PLC0414 - shared pytest fixture


def test_exact_reuses_vector_but_not_occurrences_and_similar_never_crosses_groups(photos, monkeypatch):
    rig = photos
    for s in (ROOM, OTHER):
        rig.app.set_media(s, enabled=True, indexing="new")
    indexed = []
    inspect = media.inspect_bytes

    def observe(data, *, vector=False):
        if vector:
            indexed.append(1)
        return inspect(data, vector=vector)

    monkeypatch.setattr(media, "inspect_bytes", observe)
    red = picture()
    put(rig, offer(rig, "a", actor="bob"), red)
    put(rig, offer(rig, "b", ago=100), red)
    put(rig, offer(rig, "similar"), picture("#f20000"))
    put(rig, offer(rig, "different"), picture("blue"))
    put(rig, offer(rig, "outside", scope=OTHER), red, OTHER)
    assert len(indexed) == 4
    library = rig.app.media
    stats = library.status(ROOM)
    assert (stats["indexed"], stats["distinct"], stats["ready"]) == (3, 3, 4)
    assert not rig.model.calls
    hits = library.similar(ROOM, ALICE, "b")
    assert [(h["event"], h["match"]) for h in hits] == [("a", "exact"), ("similar", "visual")]
    assert not library.similar(OTHER, ALICE, "outside")
    rig.app.grant(ROOM, ALICE, {"media.read"}, denied={"history.read"})
    assert [h["event"] for h in library.similar(ROOM, ALICE, "b")] == ["similar"]
    with pytest.raises(Rejected):
        library.similar(ROOM, ALICE, "a")
    rig.app.exclude(ROOM, "a")
    assert library.status(ROOM)["indexed"] == 3
    rig.app.exclude(ROOM, "b")
    assert library.status(ROOM)["indexed"] == 2
    with pytest.raises(Rejected):
        library.similar(ROOM, ALICE, "b")
    rig.app.grant(ROOM, ALICE, set(), denied={"media.read"})
    with pytest.raises(Rejected):
        library.similar(ROOM, ALICE, "similar")


def test_index_opt_in_restart_disk_pressure_gaps_and_disable(photos, monkeypatch):
    rig = photos
    red = picture()
    put(rig, offer(rig, "old"), red)
    put(rig, offer(rig, "lost"), picture("green"))
    ticket = offer(rig, "unknown")
    rig.app.media.unavailable(ROOM, ticket)
    rig.app.set_media(ROOM, enabled=True, indexing="new")
    put(rig, offer(rig, "new"), picture("blue"))
    assert rig.app.media.reindex(ROOM)["state"] == "disabled"
    assert rig.app.media.status(ROOM)["indexed"] == 1
    rig.app.set_media(ROOM, enabled=True, indexing="all")
    path = media._path(rig.app.store.root, ROOM.key, sha256(picture("green")).hexdigest())
    path.unlink()
    with monkeypatch.context() as ctx:
        ctx.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=0))
        assert rig.app.media.reindex(ROOM, batch=1)["state"] == "low_space"
        assert rig.app.media.status(ROOM)["indexed"] == 1
    first = rig.app.media.reindex(ROOM, batch=1)
    assert first["processed"] == 1
    rig.app = rig.reopen()
    assert rig.app.media.reindex(ROOM, batch=1)["processed"] == 1
    assert rig.app.media.reindex(ROOM)["state"] == "idle"
    stats = rig.app.media.status(ROOM)
    assert stats["indexed"] == 2 and stats["missing"] == 2
    put(rig, offer(rig, "again"), picture("green"))
    stats = rig.app.media.status(ROOM)
    assert stats["indexed"] == 3 and stats["missing"] == 1
    rig.app.set_media(ROOM, enabled=True, indexing="off")
    assert not rig.app.media.status(ROOM)["indexed"]
    assert media.load(rig.app.store.root, ROOM.key, sha256(red).hexdigest()) == red
    assert not rig.model.calls


def test_exclusion_during_background_work_cannot_resurrect_an_index(photos, monkeypatch):
    rig = photos
    put(rig, offer(rig, "old"), picture())
    rig.app.set_media(ROOM, enabled=True, indexing="all")
    inspect = media.inspect_bytes

    def withdraw(data, *, vector):
        rig.app.exclude(ROOM, "old")
        return inspect(data, vector=vector)

    monkeypatch.setattr(media, "inspect_bytes", withdraw)
    rig.app.media.reindex(ROOM)
    with rig.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM media_vectors").fetchone()


def test_old_ticket_invalid_when_reenabled_and_excluded_photo_never_exported(photos):
    rig = photos
    ticket = offer(rig, "pending")
    rig.app.configure(ROOM, enabled=False)
    rig.app.configure(ROOM, enabled=True)
    rig.app.set_media(ROOM, enabled=True)
    with pytest.raises(Rejected):
        put(rig, ticket, picture())
    hidden = offer(rig, "hidden")
    rig.app.exclude(ROOM, "hidden")
    with pytest.raises(Rejected):
        put(rig, hidden, picture())
    assert not rig.app.media.tickets(ROOM, "hidden")
    assert not rig.app.media.tickets(ROOM, "pending")


def test_reference_finds_prior_discussion_without_sending_the_picture(photos):
    from wechat_agent.v3.contracts import Message

    from .support import ask, deliver

    rig = photos
    rig.app.set_media(ROOM, enabled=True, indexing="new")
    rig.now[0] -= 24*60*60*1000
    old = offer(rig, "old", actor="bob")
    put(rig, old, picture())
    rig.now[0] += 24*60*60*1000
    rig.app.receive(ROOM, Message("outcome", "bob", "调整导出路径就好了", rig.now[0]-2000, reply_to="old"))
    put(rig, offer(rig, "current"), picture())
    ask(rig, "query", "这图以前发过吗？后来怎么解决的", {"action": "image_history"})
    reply = deliver(rig).text
    assert "同图" in reply and "调整导出路径" in reply and "data:image" not in str(rig.model.calls)
    rig.app.exclude(ROOM, "old")
    ask(rig, "repeat", "这图以前发过吗", {"action": "image_history"})
    assert "没有找到" in deliver(rig).text


def test_backfill_yields_to_a_foreground_transaction_and_can_resume(photos):
    from concurrent.futures import ThreadPoolExecutor

    rig = photos
    put(rig, offer(rig, "old"), picture())
    rig.app.set_media(ROOM, enabled=True, indexing="all")
    with ThreadPoolExecutor(max_workers=1) as pool, rig.app.store.write():
        future = pool.submit(rig.app.media.reindex, ROOM)
        assert future.result(timeout=1) == {"state":"busy", "processed":0}
    assert rig.app.media.status(ROOM)["indexed"] == 0
    assert rig.app.media.reindex(ROOM) == {"state":"batch", "processed":1}


def test_index_rechecks_space_after_decoding_and_commits_only_completed_work(photos, monkeypatch):
    from wechat_agent.v3.media import image_index

    rig = photos
    for i, color in enumerate(["blue", "green", "red"]):
        put(rig, offer(rig, f"old-{i}"), picture(color))
    rig.app.set_media(ROOM, enabled=True, indexing="all")
    decode = media.inspect_bytes
    free = SimpleNamespace(free=image_index.MIN_FREE*2)
    decoded = []

    def inspect(raw, *, vector=False):
        decoded.append(sha256(raw).hexdigest())
        if len(decoded) == 2:
            free.free = 1
        return decode(raw, vector=vector)

    with monkeypatch.context() as patch:
        patch.setattr(media, "inspect_bytes", inspect)
        patch.setattr("shutil.disk_usage", lambda _: free)
        assert rig.app.media.reindex(ROOM) == {"state":"low_space", "processed":1}
        assert rig.app.media.status(ROOM)["indexed"] == 1
        assert rig.app.media.reindex(ROOM) == {"state":"low_space", "processed":0}
        assert len(decoded) == 2
    app = rig.reopen()
    assert app.media.reindex(ROOM) == {"state":"batch", "processed":2}
    assert app.media.status(ROOM)["indexed"] == 3


def test_rebuild_does_not_hold_the_writer_behind_an_external_busy_database(photos):
    from concurrent.futures import ThreadPoolExecutor

    rig = photos
    put(rig, offer(rig, "old"), picture())
    rig.app.set_media(ROOM, enabled=True, indexing="all")
    peer = rig.reopen()
    with rig.app.store.write() as db:
        initial = db.execute("PRAGMA busy_timeout").fetchone()[0]
    with ThreadPoolExecutor(max_workers=1) as pool, peer.store.write():
        assert pool.submit(rig.app.media.reindex, ROOM).result(timeout=1) == {"state":"busy", "processed":0}
    with rig.app.store.write() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == initial
    assert rig.app.media.reindex(ROOM)["processed"] == 1
