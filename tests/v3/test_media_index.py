"""Per-scope occurrence search and bounded, resumable local indexing."""
from hashlib import sha256
from types import SimpleNamespace

import pytest

from wechat_agent.v3 import media
from wechat_agent.v3.contracts import Rejected

from .support import ALICE, ROOM
from .test_media import OTHER, offer, photos, picture, put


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
    rig.app.grant(ROOM, ALICE, {"media.read"})
    assert [h["event"] for h in library.similar(ROOM, ALICE, "b")] == ["similar"]
    with pytest.raises(Rejected):
        library.similar(ROOM, ALICE, "a")
    rig.app.exclude(ROOM, "a")
    assert library.status(ROOM)["indexed"] == 3
    rig.app.exclude(ROOM, "b")
    assert library.status(ROOM)["indexed"] == 2
    with pytest.raises(Rejected):
        library.similar(ROOM, ALICE, "b")
    rig.app.grant(ROOM, ALICE, set())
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
