"""M05. Old hash records are useful evidence, never a substitute for a missing image."""

from hashlib import sha256

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.media import library as media

from .support import ALICE, ROOM, ask, deliver, failed_delivery
from .test_media import OTHER, inspect, offer, picture, put
from .test_media import photos as photos  # noqa: PLC0414


def file(r, raw, scope=ROOM):
    return media._path(r.app.store.root, scope.key, sha256(raw).hexdigest())


def setup(r):
    r.app.set_media(ROOM, enabled=True, indexing="all")
    r.app.set_media(OTHER, enabled=True, indexing="all")
    raw = picture()
    put(r, offer(r, "old", actor="bob", ago=5000), raw)
    r.app.receive(ROOM, Message("outcome", "bob", "改好路径就恢复了", r.now[0] - 4000, reply_to="old"))
    put(r, offer(r, "other", scope=OTHER), raw, scope=OTHER)
    put(r, offer(r, "different", ago=2000), picture("#f10000"))
    put(r, offer(r, "new"), raw)
    return raw


@pytest.mark.parametrize("problem", ["lost", "corrupt", "link"])
def test_missing_source_only_returns_confirmed_history_never_another_picture(photos, problem):
    r = photos
    raw = setup(r)
    path = file(r, raw)
    path.unlink()
    if problem == "corrupt":
        path.write_bytes(picture("#fa0000"))
    if problem == "link":
        try:
            path.symlink_to(file(r, raw, OTHER))
        except OSError:
            pytest.skip("symlinks unavailable")
    hits = r.app.media.similar(ROOM, ALICE, "new")
    assert [(h["event"], h["match"], h["readable"]) for h in hits] == [("old", "exact", False)]
    assert not any("sha" in h or "path" in h for h in hits)
    assert r.app.media.status(ROOM)["missing"] == 2
    assert r.app.media.status(ROOM)["indexed"] == 1
    assert r.app.media.status(OTHER)["missing"] == 0
    ask(r, "history", "这图之前有吗？后来如何", {"action": "image_history"})
    response = deliver(r).text
    assert "原图当前不可读" in response and "改好路径" in response and "相似" not in response
    inspect(r, "read", reply="new", done=False)
    failed_delivery(r, "media_unavailable")
    assert "data:image" not in str(r.model.calls)
    put(r, offer(r, "restored"), raw)
    assert r.app.media.status(ROOM)["missing"] == 0
    assert r.app.media.similar(ROOM, ALICE, "restored")[0]["readable"] is True


def test_missing_visual_candidate_is_removed_and_repeated_digest_checked_once(photos, monkeypatch):
    r = photos
    raw = setup(r)
    file(r, picture("#f10000")).unlink()
    load = media.load
    checked = []

    def observed(root, s, sha):
        checked.append((s, sha))
        return load(root, s, sha)

    monkeypatch.setattr(media, "load", observed)
    hits = r.app.media.similar(ROOM, ALICE, "new")
    assert [(h["event"], h["readable"]) for h in hits] == [("old", True)]
    assert checked.count((ROOM.key, sha256(raw).hexdigest())) == 1
    assert not {s for s, _ in checked} - {ROOM.key}
    assert r.app.media.status(ROOM)["missing"] == 1
    ask(r, "history", "这图之前有吗", {"action": "image_history"})
    assert "原图可读" in deliver(r).text


def test_exclusion_during_file_verification_discards_the_whole_result(photos, monkeypatch):
    r = photos
    setup(r)
    load = media.load

    def remove(root, s, sha):
        r.app.exclude(ROOM, "old")
        return load(root, s, sha)

    monkeypatch.setattr(media, "load", remove)
    with pytest.raises(Rejected, match="access_changed"):
        r.app.media.similar(ROOM, ALICE, "new")


def test_same_digest_reupload_while_checking_a_missing_file_must_not_drop_new_index(photos, monkeypatch):
    r = photos
    raw = setup(r)
    file(r, raw).unlink()
    target = sha256(raw).hexdigest()
    load = media.load

    def restore(root, s, sha):
        if sha == target:
            put(r, offer(r, "concurrent"), raw)
            raise Rejected("media_unavailable")
        return load(root, s, sha)

    with monkeypatch.context() as m:
        m.setattr(media, "load", restore)
        r.app.media.similar(ROOM, ALICE, "new")
    assert r.app.media.status(ROOM)["missing"] == 0
    assert r.app.media.status(ROOM)["indexed"] == 2
    assert r.app.media.similar(ROOM, ALICE, "concurrent")[0]["readable"]


def test_explicit_read_records_a_gap_but_authorized_historical_description_survives(photos):
    from .test_archive_images import describe, find

    r = photos
    r.app.set_media(ROOM, enabled=True, indexing="new")
    describe(r, "saved")
    deliver(r)
    file(r, picture()).unlink()
    inspect(r, "missing", reply="saved", done=False)
    failed_delivery(r, "media_unavailable")
    assert r.app.media.status(ROOM)["missing"] == 1
    assert r.app.media.status(ROOM)["indexed"] == 0
    text = find(r, "history", ref="saved")
    assert "月报截止日期" in text and "未重新查看原图" in text
    r.app.exclude(ROOM, "saved")
    assert "月报截止日期" not in find(r, "excluded")


def test_file_verification_uses_one_batch_budget_and_keeps_exact_evidence(photos, monkeypatch):
    r = photos
    raw = setup(r)
    monkeypatch.setattr(media, "MAX_BATCH", len(raw))
    load = media.load
    calls = []

    def observed(root, s, sha):
        calls.append(sha)
        return load(root, s, sha)

    monkeypatch.setattr(media, "load", observed)
    ask(r, "history", "有没有看到这张图", {"action": "image_history"})
    text = deliver(r).text
    assert "同图" in text and "超出本次核验范围" in text and "颜色布局" not in text
    assert calls == [sha256(raw).hexdigest()]
