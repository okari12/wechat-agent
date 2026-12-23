"""Confirmed public bot speech is context only, never a second incoming message."""

import json

import pytest

from wechat_agent.v3.activity import assistant
from wechat_agent.v3.context import conversation, scene
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.recollection.scope import Timeline

from .native_support import tools
from .support import ALICE, ROOM, deliver
from .test_read_assets import gallery as gallery  # noqa: PLC0414
from .test_shares import OTHER

BOB = "bob"
QUESTION = "青岩馆几点开门？"
ANSWER = "青岩馆开门时间是八点"


def say(r, key="a", actor=ALICE, text=QUESTION, answer=ANSWER, *, target="", room=ROOM):
    r.now[0] += 10
    r.model.replies.append(answer)
    rid = r.app.receive(room, Message(key, actor, text, r.now[0], True, reply_to=target))
    assert rid and r.app.work_one() == rid
    return rid


def last(r):
    return json.loads(r.model.calls[-1]["messages"][0]["content"])


def packet(r, status="confirmed"):
    delivery = r.app.delivery
    item = delivery.claim(ROOM, "desk")
    assert delivery.begin(ROOM, "desk", item.attempt)
    r.now[0] += 10
    delivery.receipt(ROOM, "desk", item.attempt, status, reply_item=item.item if status == "confirmed" else None)
    return item


def view(r, actor=ALICE, *, scope=ROOM, key="event:probe"):
    with r.app.store.read() as db:
        seq = db.execute("SELECT coalesce(max(seq),0) FROM events WHERE s=?", (scope.key,)).fetchone()[0]
        return {"s": scope.key, "actor": actor, "anchor": r.now[0], "through_seq": seq, "request_key": key}


def public(r, actor=ALICE, **kwargs):
    run = view(r, actor, **kwargs)
    with r.app.store.read() as db:
        return [e for e in scene.nearby(db, run) if e.get("context_only")]


@pytest.mark.parametrize("mode", ["unlinked", "unknown", "failed", "pending", "legacy", "other", "denied"])
def test_absent_provenance_or_unconfirmed_receipt_cannot_be_quoted(trial, mode):
    trial.app.configure(OTHER, enabled=True)
    trial.app.grant(OTHER, BOB, {"history.read"})
    trial.app.grant(ROOM, BOB, set(), denied={"history.read"} if mode == "denied" else set())
    rid = say(trial)
    if mode == "legacy":
        with trial.app.store.write() as db:
            db.execute("DELETE FROM assistant_parts WHERE run=?", (rid,))
        trial.app = trial.reopen()
    if mode in ("unlinked", "unknown"):
        ref = deliver(trial, status="confirmed" if mode == "unlinked" else "uncertain").item
    elif mode in ("pending", "failed"):
        p = trial.app.delivery.claim(ROOM, "desk")
        ref = p.item
        if mode == "failed":
            trial.app.delivery.receipt(ROOM, "desk", p.attempt, "failed")
    else:
        ref = packet(trial).item
    room = OTHER if mode == "other" else ROOM
    assert bool(public(trial, BOB, scope=room)) == (mode == "unlinked")
    say(trial, "b", BOB, "解释一下", "缺引用", target=ref, room=room)
    assert last(trial)["quote_unavailable"] and ANSWER not in str(last(trial))


@pytest.mark.parametrize("op", ["author_reset", "reader_reset", "exclude", "revoke"])
def test_all_three_views_share_one_revocation_boundary(trial, op):
    trial.app.grant(ROOM, BOB, {"history.read"})
    say(trial)
    ref = packet(trial).item
    assert public(trial, BOB)
    if op == "exclude":
        trial.app.exclude(ROOM, "a")
    elif op == "revoke":
        trial.app.grant(ROOM, ALICE, set())
    else:
        owner = ALICE if op == "author_reset" else BOB
        rid = trial.app.receive(ROOM, Message("reset", owner, "新话题", trial.now[0], True))
        with trial.app.store.write() as db:
            conversation.reset(db, dict(db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()))
    run = view(trial, BOB)
    with trial.app.store.read() as db:
        assert not assistant.quote(db, run, ref)
        assert not assistant.recall(db, Timeline.bind(db, run), "青岩")
        assert [e["text"] for e in scene.nearby(db, run)] == ([QUESTION] if op == "revoke" else [])


@pytest.mark.parametrize("state", ["uncertain", "confirmed"])
def test_multipart_uses_only_confirmed_parts_and_no_fallback_text(trial, monkeypatch, state):
    from wechat_agent.v3 import runner
    from wechat_agent.v3.delivery.outbox import enqueue

    r = trial
    r.app.grant(ROOM, BOB, {"history.read"})
    submit = runner.submit

    def multipart(db, run, now, plan, reply, rows, **options):
        submit(db, run, now, plan, reply, rows, **options)
        enqueue(db, run["s"], run["id"], now, "不可见的备用文案", "pictures/test.png", part=1)

    monkeypatch.setattr(runner, "submit", multipart)
    say(r)
    first = packet(r)
    assert [e["text"] for e in public(r, BOB)] == [first.text]
    second = packet(r, state)
    before = public(r, BOB)
    run = view(r, BOB)
    with r.app.store.read() as db:
        quote = assistant.quote(db, run, second.item)
    if state == "confirmed":
        assert len(before) == 2 and before[1] == quote
        assert quote["kind"] == "image" and quote["count"] == 1
        assert not {"asset", "asset_id", "text", "ref", "author"} & quote.keys()
        assert first.text not in str(quote)
    else:
        assert len(before) == 1 and not quote
    assert "备用文案" not in str(before) and "test.png" not in str(before)


@pytest.mark.parametrize("mode", ["lookup", "personal", "group", "restricted"])
def test_actual_private_inputs_veto_all_parts_but_group_default_is_public(trial, mode):
    from dataclasses import replace

    from .test_grounded_memory import save

    r = trial
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.grant(ROOM, BOB, {"history.read"})
    if mode == "personal":
        save(r, "pref", "记住我喜欢短回复")
        r.now[0] += 310_000
    elif mode == "group":
        r.app.set_group_access(ROOM, defaults={"length": "简短"})
    elif mode == "lookup":
        r.model.replies = [tools(("private", "recall", {"collections": ["memory"]}))]
    request = "评价一下我的工作表现" if mode == "restricted" else "说说青岩馆"
    rid = say(r, text=request)
    item = packet(r)
    if mode in ("personal", "group"):
        assert last(r)["style"]["usual_length"] == "简短"
    run = view(r, BOB)
    with r.app.store.read() as db:
        if mode == "lookup":
            assert db.execute("SELECT 1 FROM memory_lookups WHERE run=?", (rid,)).fetchone()
        if mode == "personal":
            assert db.execute("SELECT 1 FROM memory_uses WHERE run=?", (rid,)).fetchone()
        assert bool(assistant.quote(db, run, item.item)) == (mode == "group")
        assert bool(assistant.recall(db, Timeline.bind(db, run), "青岩")) == (mode == "group")
    assert bool(public(r, BOB)) == (mode == "group")


def test_profile_and_private_chat_never_publish(rig):
    from wechat_agent.v3.contracts import Scope

    from .support import ask

    r = rig
    destination = Scope(ROOM.account, "group", "other")
    r.app.configure(destination, enabled=True)
    for room in (ROOM, destination):
        r.app.receive(room, Message("seen", ALICE, "在", r.now[0] - 200, author="小周"))
        r.app.allow_profile(room, enabled=True)
    value = "以后叫我小周，平时我喜欢喝茶"
    ask(r, "p", "记住" + value, {"action": "remember", "text": value})
    assert "记住" in deliver(r).text
    ref = r.app.memories(ROOM, ALICE)[0]["ref"]
    r.app.share_preference(ROOM, destination, ALICE, ref, field="nickname", value="小周", revision=0)
    r.app.grant(destination, BOB, {"history.read"})
    rid = say(r, room=destination)
    assert last(r)["profile"] == {"nickname": "小周"}
    deliver(r, scope=destination)
    dm = Scope(ROOM.account, "dm", ALICE)
    r.app.configure(dm, enabled=True)
    personal = say(r, "dm", room=dm)
    deliver(r, scope=dm)
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM assistant_parts WHERE run IN (?,?)", (rid, personal)).fetchall()
    assert not public(r, BOB, scope=destination)


@pytest.mark.parametrize("relay", ["direct", "quote", "free"])
def test_public_relay_keeps_order_without_disclosing_personal_notes(trial, relay):
    from dataclasses import replace

    from .test_grounded_memory import save

    r = trial
    r.app.set_persona(ROOM, name="小夏", style="先给结论")
    if relay == "free":
        r.app.set_participation(ROOM, free=True)
    if relay == "quote":
        r.app.set_skill(ROOM, "grounded_memory", enabled=True)
        r.app.native_read = replace(r.app.native_read, actions=True)
        r.app.set_group_access(ROOM, defaults={"length": "简短"})
        save(r, "private", "记住我喜欢红茶")
        r.now[0] += 310_000
    history = []
    for key, actor, name, text, answer in (
        ("373", ALICE, "okari", "给我找奶蛋照片", "和奶蛙一起的那个？"),
        ("374", BOB, "lzz", "和奶蛙一起的那个奶蛋", "认得了。"),
        ("375", ALICE, "okari", "在找了吗", "我接着找。"),
    ):
        r.model.replies = [answer]
        target = "373" if relay == "quote" and actor == BOB else ""
        direct = actor == ALICE or relay != "free"
        rid = r.app.receive(ROOM, Message(key, actor, text, r.now[0], direct, author=name, reply_to=target))
        assert rid and r.app.work_one() == rid
        data = last(r)
        assert [(m["speaker"], m["text"]) for m in data.get("nearby", ())] == history
        assert data["request" if direct else "text"] == text and not data.get("turns") and "红茶" not in str(data)
        assert deliver(r).text == answer
        history.extend([(name, text), ("助手", answer)])


def test_public_group_reply_after_prior_activity_remains_quotable(trial):
    r = trial
    r.app.grant(ROOM, BOB, {"history.read"})
    say(r, "first", ALICE, "先查个东西", "查到了。")
    packet(r)
    r.now[0] += 5_000
    say(r, "second", ALICE, "再找点", "又找到一份资料。")
    second = packet(r)
    r.now[0] += 5_000
    say(r, "third", BOB, "刚才说的是哪份", "就是第二份。", target=second.item)
    data = last(r)
    assert "quote_unavailable" not in data and data["quote"]["text"] == "又找到一份资料。"


def test_quoting_assistant_image_loads_pixels_and_asset_link_repairs(gallery):
    from dataclasses import replace

    from wechat_agent.v3.contracts import native_media

    from .test_read_assets import ARTICLE, FETCH, MEDIA, PICTURES, approved

    r = gallery
    r.app.grant(ROOM, BOB, {"chat.mention", "history.read", "media.read"})
    r.app.set_media(ROOM, enabled=True)
    r.app.verified_original_devices = {(ROOM.key, "desk", "original_image")}
    r.web.pages = [replace(ARTICLE, images=PICTURES[:1])]
    # First model reply leaks asset:// without attach -> must repair -> then attaches cleanly.
    r.model.replies = [FETCH, "看这张 ![图](asset://fakeid)", approved(r, (0,)), ""]
    rid = r.app.receive(ROOM, Message("ask", ALICE, MEDIA, r.now[0], True))
    assert rid and r.app.work_one() == rid
    assert any("asset://" in c["instructions"] for c in r.model.calls)
    delivery = r.app.delivery
    img = delivery.claim(ROOM, "desk")
    assert img.kind == "image"
    assert delivery.begin(ROOM, "desk", img.attempt)
    r.now[0] += 10
    assert delivery.receipt(
        ROOM, "desk", img.attempt, "confirmed", reply_item=img.item, digests=[img.parts[0][1]],
    ) == "confirmed"
    r.now[0] += 5_000
    r.model.replies = ["不是我画的，是搜到的原图。"]
    qrid = r.app.receive(ROOM, Message("qimg", BOB, "这是你自己画的图吗", r.now[0], True, reply_to=img.item))
    assert qrid and r.app.work_one() == qrid
    content = r.model.calls[-1]["messages"][0]["content"]
    assert isinstance(content, list) and len(content) == 2 and content[1]["type"] == "image_url"
    payload = json.loads(content[0]["text"])
    assert "quote_unavailable" not in payload and payload["quote"]["kind"] == "image"
