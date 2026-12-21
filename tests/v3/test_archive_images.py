"""U26. A saved description is an optional derived observation, never a user's words."""

from wechat_agent.v3.contracts import Message

from .support import ALICE, ROOM, bind, deliver
from .test_media import OTHER, offer, picture, put
from .test_media import photos as photos  # noqa: PLC0414 - shared pytest fixture


def describe(rig, key, *, reply=None, caption="白板上写着月报截止日期", scope=ROOM):
    ticket = offer(rig, key, scope=scope)
    put(rig, ticket, picture(), scope=scope)
    bind(rig.app, scope, ALICE, "ask-" + key, {"action": "inspect"})
    rig.model.replies.extend([reply or {"text": "一块白板。", "caption": caption}])
    rid = rig.app.receive(scope, Message("ask-" + key, ALICE, "看下我刚发的图", rig.now[0], True, reply_to=key))
    assert rig.app.work_one() == rid
    return rid


def find(rig, key, *, ref="", keyword="月报", actor=ALICE):
    args = {"action": "history", "keyword": keyword}
    rid = rig.app.receive(ROOM, Message(key, actor, "谁发过" + keyword + "相关的图？", rig.now[0], True, reply_to=ref))
    bind(rig.app, ROOM, actor, key, args)
    assert rig.app.work_one() == rid
    return deliver(rig).text


def notes(rig):
    with rig.app.store.read() as db:
        return [tuple(r) for r in db.execute("SELECT event,ordinal,caption FROM image_notes WHERE s=?", (ROOM.key,))]


def test_only_indexed_single_image_observations_are_searchable_without_reopening_it(photos):
    rig = photos
    rig.app.set_media(ROOM, enabled=True, indexing="new")
    describe(rig, "first")
    assert deliver(rig).text == "一块白板。"
    assert notes(rig) == [("first", 1, "白板上写着月报截止日期")]
    assert len(rig.model.calls) == 1
    rig.app.set_media(OTHER, enabled=True, indexing="new")
    describe(rig, "foreign", scope=OTHER, caption="其他群的月报")
    deliver(rig, scope=OTHER)
    reply = find(rig, "search", ref="first")
    assert "命中 1 条" in reply and "图片描述" in reply and "白板上写着月报截止日期" in reply
    assert "未重新查看原图" in reply and "其他群" not in reply and "一块白板" not in reply
    assert len(rig.model.calls) == 2
    assert "命中 0 条" in find(rig, "no", ref="missing")


def test_no_caption_retention_without_opt_in_or_when_authorization_is_lost(photos):
    rig = photos
    describe(rig, "unindexed", reply={"text": "月报图片。"})
    deliver(rig)
    assert notes(rig) == []
    rig.app.set_media(ROOM, enabled=True, indexing="new")
    describe(rig, "good")
    deliver(rig)
    assert len(notes(rig)) == 1
    rig.app.grant(ROOM, "bob", {"history.read"}, denied={"media.read"})
    assert "命中 0 条" in find(rig, "bob", actor="bob")
    rig.app.set_skill(ROOM, "image_history", enabled=False)
    assert "命中 0 条" in find(rig, "blocked")
    rig.app.set_skill(ROOM, "image_history", enabled=True)
    rig.app.exclude(ROOM, "ask-good")
    assert not notes(rig)
    assert "命中 0 条" in find(rig, "erased")
    describe(rig, "remove")
    deliver(rig)
    rig.app.exclude(ROOM, "remove")
    assert not notes(rig)
    describe(rig, "disable")
    deliver(rig)
    rig.app.set_media(ROOM, enabled=True, indexing="off")
    assert not notes(rig)


def test_caption_validation_never_turns_private_or_stale_material_into_an_index_entry(photos):
    rig = photos
    rig.app.set_media(ROOM, enabled=True, indexing="new")
    for i, invalid in enumerate(([], "图中写着 https://example.org/", "长" * 301, "   ")):
        describe(rig, "bad" + str(i), reply={"text": "读图成功。", "caption": invalid})
        assert deliver(rig).text == "读图成功。"
        assert not notes(rig)

    def revoke():
        rig.app.grant(ROOM, ALICE, set())
        return {"text": "迟到", "caption": "迟到的月报"}

    describe(rig, "revoked", reply=revoke)
    assert not notes(rig) and rig.app.delivery.claim(ROOM, "desk") is None


def test_long_description_is_labelled_even_when_the_first_words_are_clipped(photos):
    rig = photos
    rig.app.set_media(ROOM, enabled=True, indexing="new")
    describe(rig, "long", caption="前面的背景" * 20 + "月报在白板上")
    deliver(rig)
    text = find(rig, "tail")
    assert "图片描述" in text and "月报在白板上" in text


def test_late_policy_change_does_not_publish_or_save_observation(photos):
    rig = photos
    rig.app.set_media(ROOM, enabled=True, indexing="new")

    def stop():
        rig.app.set_media(ROOM, enabled=True, indexing="off")
        return {"text": "应丢弃。", "caption": "新的月报"}

    describe(rig, "never", reply=stop)
    assert not notes(rig) and rig.app.delivery.claim(ROOM, "desk") is None
