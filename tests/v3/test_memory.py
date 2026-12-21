"""A statement belongs to one scope and one subject. Only metadata enters trace."""
import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope

from .support import ALICE, MONTH, ROOM, ask, bind, deliver, failed_delivery

OTHER = Scope(ROOM.account, "group", "other")
PREFERENCE = "我喜欢短回复"


def remember(rig, key="p", text=PREFERENCE, actor=ALICE):
    run = ask(rig, key, "记住" + text, {"action": "remember", "text": text}, actor)
    assert "记住" in deliver(rig).text
    return run


def test_natural_preference_and_list_are_scoped_sourced_and_idempotent(rig):
    run = remember(rig)
    for scope in (OTHER, Scope("second", "group", ROOM.peer)):
        rig.app.configure(scope, enabled=True)
        assert not rig.app.memories(scope, ALICE)
    assert not rig.app.memories(ROOM, "bob")
    fact, = rig.app.memories(ROOM, ALICE)
    assert fact["text"] == PREFERENCE and fact["source"] == "p" and fact["revision"] == 1
    assert rig.app.receive(ROOM, Message("p", ALICE, "记住" + PREFERENCE, rig.now[0], True)) == run
    assert rig.app.work_one() is None
    remember(rig, "same")
    assert len(rig.reopen().memories(ROOM, ALICE)) == 1
    ask(rig, "q", "你在这儿记得我什么", {"action": "memories"})
    text = deliver(rig).text
    assert PREFERENCE in text and fact["ref"] in text and "alice" not in text
    assert PREFERENCE not in json.dumps(rig.app.status(ROOM, ALICE, run), ensure_ascii=False)


def test_correction_links_versions_stale_ref_cannot_erase_new_preference(rig):
    remember(rig)
    first, = rig.app.memories(ROOM, ALICE)
    update = {"action": "remember", "text": "先讲原因再给结论", "ref": first["ref"]}
    ask(rig, "edit", "以后换成先讲原因再给结论", update)
    assert "更新" in deliver(rig).text
    current, = rig.app.memories(ROOM, ALICE)
    assert current["revision"] == 2 and current["ref"] != first["ref"]
    assert current["text"] == update["text"] and current["source"] == "edit"
    ask(rig, "erase", "忘掉旧的那条", {"action": "forget", "ref": first["ref"]})
    assert "忘掉了" not in deliver(rig).text and rig.app.memories(ROOM, ALICE) == [current]
    ask(rig, "erase-new", "忘掉我的回复偏好", {"action": "forget", "ref": current["ref"]})
    assert "忘掉" in deliver(rig).text and not rig.app.memories(ROOM, ALICE)
    with rig.app.store.read() as db:
        rows = db.execute("SELECT body,excluded FROM events WHERE s=? AND key IN ('p','edit')", (ROOM.key,)).fetchall()
        assert len(rows) == 2 and all(r["body"] and r["excluded"] for r in rows)
    rig.app.backfill(ROOM, [Message("p", ALICE, "记住" + PREFERENCE, rig.now[0], True)])
    assert not rig.app.memories(ROOM, ALICE)


def test_forgotten_data_cannot_be_delivered_or_restored_from_duplicate_source(rig):
    remember(rig)
    remember(rig, "again")
    fact, = rig.app.memories(ROOM, ALICE)
    listed = ask(rig, "q", "看一下偏好", {"action": "memories"})
    packet = rig.app.delivery.claim(ROOM, "desk")
    assert PREFERENCE in packet.text
    ask(rig, "d", "把偏好忘掉", {"action": "forget", "ref": fact["ref"]})
    assert not rig.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert rig.app.status(ROOM, ALICE, listed)["delivery"] == ["cancelled"]
    assert PREFERENCE not in deliver(rig).text
    with rig.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM events WHERE key IN ('p','again') AND excluded").fetchone()[0] == 2
    assert not rig.app.memories(ROOM, ALICE)


def test_explicit_removal_of_one_source_keeps_other_independent_evidence(rig):
    remember(rig)
    remember(rig, "again")
    rig.app.exclude(ROOM, "p")
    assert rig.app.memories(ROOM, ALICE)[0]["source"] == "again"
    rig.app.exclude(ROOM, "again")
    assert not rig.app.memories(ROOM, ALICE)


@pytest.mark.parametrize("command", [
    {"action": "remember", "text": "别人喜欢的东西"},
    {"action": "remember", "text": "你好", "actor": ALICE},
    {"action": "remember", "text": "你好", "scope": "a"},
    {"action": "pin", "text": "你好"},
    {"action": "remember", "text": "你好", "ref": []},
])
def test_model_cannot_invent_reassign_or_promote_personal_facts(rig, command):
    ask(rig, "test", "你好", command, "bob")
    assert not rig.app.memories(ROOM, ALICE) and not rig.app.memories(ROOM, "bob")
    assert not rig.app.memories(ROOM, "bob", shared=True)


def test_manager_can_pin_group_facts_but_cannot_mutate_a_private_fact(rig):
    remember(rig)
    own, = rig.app.memories(ROOM, ALICE)
    rig.app.grant(ROOM, "manager", {"memory.manage"})
    ask(rig, "pin", "记住我们群周三复盘", {"action": "pin", "text": "周三复盘"}, "manager")
    assert "本群" in deliver(rig).text
    shared, = rig.app.memories(ROOM, ALICE, shared=True)
    assert shared["text"] == "周三复盘" and not rig.app.jobs(ROOM, "manager")
    ask(rig, "attack", "删掉别人的偏好", {"action": "unpin", "ref": own["ref"]}, "manager")
    deliver(rig)
    assert rig.app.memories(ROOM, ALICE) == [own]
    rig.app.grant(ROOM, "manager", set())
    ask(rig, "revoked", "删掉群里的复盘", {"action": "unpin", "ref": shared["ref"]}, "manager")
    assert rig.app.memories(ROOM, ALICE, shared=True) == [shared]


def test_member_pins_use_a_unique_current_author_name_and_require_group_access(rig):
    rig.app.grant(ROOM, ALICE, {"history.read", "memory.manage"})
    stamp = rig.now[0] - 1
    rig.app.receive(ROOM, Message("one", "person-a", "在", stamp, author="小明"))
    ask(rig, "p", "记一下小明负责排期", {"action": "pin", "member": "小明", "text": "负责排期"})
    assert "小明" in deliver(rig).text
    rig.app.receive(ROOM, Message("two", "person-b", "在", stamp, author="小明"))
    ask(rig, "x", "记一下小明也负责出图", {"action": "pin", "member": "小明", "text": "负责出图"})
    failed_delivery(rig, "unknown_member")
    assert len(rig.app.memories(ROOM, ALICE, shared=True)) == 1
    with pytest.raises(Rejected):
        rig.app.grant(ROOM, "bob", {"memory.admin"})


def test_forgetting_does_not_cancel_an_independent_schedule(rig):
    from evals.v3.scenarios import MONTHLY
    ask(rig, "job", MONTHLY, MONTH)
    deliver(rig)
    remember(rig)
    fact, = rig.app.memories(ROOM, ALICE)
    ask(rig, "erase", "忘掉我的偏好", {"action": "forget", "ref": fact["ref"]})
    assert len(rig.app.jobs(ROOM, ALICE)) == 1 and not rig.app.memories(ROOM, ALICE)


def test_following_unprocessed_question_is_replanned_after_forget(rig):
    remember(rig)
    fact, = rig.app.memories(ROOM, ALICE)
    bind(rig.app, ROOM, ALICE, "d", {"action": "forget", "ref": fact["ref"]})
    rig.model.replies.append("你好")
    erase, question = (rig.app.receive(ROOM, Message(k, ALICE, t, rig.now[0], True))
                       for k, t in (("d", "忘了我的偏好"), ("q", "我们重新认识一下好吗")))
    assert rig.app.work_one() == erase
    assert rig.app.work_one() == question
    assert "忘掉" in deliver(rig).text and deliver(rig).text == "你好"
    assert "短回复" not in json.dumps(rig.model.calls[-1], ensure_ascii=False)


def test_memory_addition_is_atomic_with_outbox_and_has_a_single_logical_version(rig):
    with rig.app.store.write() as db:
        db.execute("CREATE TRIGGER fail_reply BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT,'test'); END")
    run = ask(rig, "p", "记住我喜欢短回复", {"action": "remember", "text": "我喜欢短回复"})
    assert not rig.app.memories(ROOM, ALICE)
    with rig.app.store.write() as db:
        db.execute("DROP TRIGGER fail_reply")
    rig.now[0] += 1100
    assert rig.app.work_one() == run and "记住" in deliver(rig).text
    assert len(rig.app.memories(ROOM, ALICE)) == 1 and not rig.model.calls
