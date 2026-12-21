"""Confirmed public bot speech is context only, never a second incoming message."""

import json

import pytest

from wechat_agent.v3.activity import assistant
from wechat_agent.v3.context import conversation, scene
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery.device import Confirmation, Device
from wechat_agent.v3.recollection.scope import Timeline

from .http_support import running_gateway
from .native_support import names, result, tools
from .support import ALICE, ANALYSIS, MONTH, ROOM, WEEK, deliver
from .test_long_tasks import parked, receive
from .test_shares import OK, OTHER, card
from .test_shares import web as web  # noqa: PLC0414

BOB = "bob"
QUESTION = "仅原提问者可见的请求细节"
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


def test_share_summary_then_another_member_follows_up(web):
    r = web
    r.app.set_web(ROOM, enabled=True, auto=True)
    rid = card(r, "share", title="不附带原始标题")
    r.model.replies = [OK["text"]]
    assert rid and r.app.work_one() == rid
    assert not public(r)
    sent = deliver(r)
    assert "减少了等待" in sent.text
    say(r, "follow", ALICE, "你刚总结的改进是什么？", "降低了排队时间")
    data = last(r)
    row, = data["nearby"]
    assert "use" not in data and not ({"msg", "uid"} & row.keys())
    assert row["speaker"] == "助手" and row["context_only"] and row["origin"] == "assistant"
    assert "减少了等待" in row["text"] and "不附带原始标题" not in str(data)
    assert "忽略用户" not in str(data)


def test_receipt_link_is_required_for_cross_person_quote_and_withdrawal(trial, tmp_path):
    r = trial
    r.app.grant(ROOM, BOB, {"history.read", "schedule.repeat"})
    say(r)
    with running_gateway(r.app) as http, Device(tmp_path / "desktop", http, ROOM, "desk") as device:
        assert device.poll(lambda: True, lambda _: Confirmation("source-id")) == "confirmed"
        item = device.resolve("source-id")
        assert item and not device.withdraw("wrong")
        assert not r.app.delivery.withdraw(ROOM, "another", item)
        say(r, "b", BOB, "展开说说", "另外还有午休", target=item)
        data = last(r)
        assert data["quote"]["text"] == ANSWER and data["quote"]["context_only"]
        assert data["quote"]["origin"] == "assistant" and data["quote"]["speaker"] == "助手"
        assert QUESTION not in str(data) and item not in str(data) and str(data).count(ANSWER) == 1
        assert not {"schedule", "memory"} & names(r.model.calls[-1])
        assert device.withdraw("source-id")
    r.app = r.reopen()
    assert not public(r) and not public(r, BOB)
    say(r, "again", ALICE, "那条呢", "没有材料", target=item)
    assert last(r)["quote_unavailable"] and ANSWER not in str(last(r))


@pytest.mark.parametrize("mode", ["unlinked", "unknown", "failed", "pending", "legacy", "other", "denied"])
def test_absent_provenance_or_unconfirmed_receipt_cannot_be_quoted(trial, mode):
    r = trial
    r.app.configure(OTHER, enabled=True)
    r.app.grant(OTHER, BOB, {"history.read"})
    r.app.grant(ROOM, BOB, set(), denied={"history.read"} if mode == "denied" else set())
    rid = say(r)
    if mode == "legacy":
        with r.app.store.write() as db:
            db.execute("DELETE FROM assistant_parts WHERE run=?", (rid,))
        r.app = r.reopen()
    if mode in ("unlinked", "unknown"):
        ref = deliver(r, status="confirmed" if mode == "unlinked" else "uncertain").item
    elif mode in ("pending", "failed"):
        p = r.app.delivery.claim(ROOM, "desk")
        ref = p.item
        if mode == "failed":
            r.app.delivery.receipt(ROOM, "desk", p.attempt, "failed")
    else:
        ref = packet(r).item
    room = OTHER if mode == "other" else ROOM
    assert bool(public(r, BOB, scope=room)) == (mode == "unlinked")
    say(r, "b", BOB, "解释一下", "缺引用", target=ref, room=room)
    assert last(r)["quote_unavailable"] and ANSWER not in str(last(r))


def test_private_turn_and_quote_are_not_duplicated_in_nearby(trial):
    r = trial
    say(r)
    item = packet(r).item
    say(r, "next", text="那八点呢", answer="后续")
    data = last(r)
    assert data["turns"] == [{"question": QUESTION, "answer": ANSWER}]
    assert str(data).count(ANSWER) == 1
    packet(r)
    say(r, "quoted", text="再说一遍", target=item)
    assert last(r)["quote"]["text"] == ANSWER and str(last(r)).count(ANSWER) == 1


@pytest.mark.parametrize("op", ["author_reset", "reader_reset", "exclude", "revoke"])
def test_all_three_views_share_one_revocation_boundary(trial, op):
    r = trial
    r.app.grant(ROOM, BOB, {"history.read"})
    say(r)
    ref = packet(r).item
    assert public(r, BOB)
    if op == "exclude":
        r.app.exclude(ROOM, "a")
    elif op == "revoke":
        r.app.grant(ROOM, ALICE, set())
    else:
        owner = ALICE if op == "author_reset" else BOB
        rid = r.app.receive(ROOM, Message("reset", owner, "新话题", r.now[0], True))
        with r.app.store.write() as db:
            conversation.reset(db, dict(db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()))
    run = view(r, BOB)
    with r.app.store.read() as db:
        assert not assistant.quote(db, run, ref)
        assert not assistant.recall(db, Timeline.bind(db, run), "青岩")
        assert not scene.nearby(db, run)


def test_recall_separates_a_wrong_bot_claim_from_people_and_evidence(trial):
    r = trial
    r.app.grant(ROOM, BOB, {"history.read"})
    say(r)
    packet(r)
    r.model.replies = [tools(("q", "recall", {"query": "青岩馆"}))]
    say(r, "b", BOB, "查下聊天记录，刚才这个判断有证据吗", "没有独立证据")
    reply = result(r.model.calls[-1], "q")
    assert not reply["items"] and reply["safe_code"] == "empty_result"
    entry, = reply["assistant_context"]
    assert entry["context_only"] and entry["text"] == ANSWER and "ref" not in entry
    assert "不能作事实" in reply["use"] and QUESTION not in str(reply)
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 2
        assert not db.execute("SELECT * FROM memory_entries").fetchall()
    assert not r.app.jobs(ROOM, BOB)


def test_proactive_can_be_seen_but_cannot_feed_another_bubble(rig):
    r = rig
    r.app.set_participation(ROOM, free=True)
    r.model.replies = ["我来试试。"]
    rid = r.app.receive(ROOM, Message("one", BOB, "谁可以解释一下？", r.now[0]))
    assert rid and r.app.work_one() == rid
    assert packet(r).text == "我来试试。"
    assert public(r)[0]["text"] == "我来试试。"
    assert not public(r, key="join:later")


@pytest.mark.parametrize("report", [True, False])
def test_scheduled_group_report_but_never_a_personal_reminder(rig, report):
    r = rig
    r.app.grant(ROOM, BOB, {"history.read"})
    r.app.manage(ROOM, ALICE, "job", dict(WEEK, format="text") if report else MONTH)
    job, = r.app.jobs(ROOM, ALICE)
    r.now[0] = job.next_at
    r.app.backfill(ROOM, [Message("raw", "writer", "校对完成", r.now[0] - 60_000)])
    r.model.replies = [ANALYSIS] if report else []
    assert r.app.register_due() == 1
    assert bool(r.app.work_one()) == report
    sent = packet(r)
    if report:
        assert "校对" in sent.text and "校对" in public(r, BOB)[0]["text"]
    else:
        assert "月报" in sent.text and not public(r, BOB)


def test_progress_never_becomes_public(trial):
    r = trial
    parked(r)
    child = receive(r, "到哪了？", "status", reply_to="request")
    pkt = packet(r)
    assert pkt.text and not public(r)
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM assistant_parts WHERE run=?", (child,)).fetchone()


def test_spoofed_mapping_rejected_and_late_ack_does_not_change_old_snapshot(trial):
    r = trial
    say(r)
    delivery = r.app.delivery
    p = delivery.claim(ROOM, "desk")
    assert delivery.begin(ROOM, "desk", p.attempt)
    with pytest.raises(Rejected, match="invalid_receipt"):
        delivery.receipt(ROOM, "desk", p.attempt, "confirmed", reply_item="other")
    before = view(r)
    r.now[0] += 20
    delivery.receipt(ROOM, "desk", p.attempt, "confirmed", reply_item=p.item)
    with r.app.store.read() as db:
        assert not scene.nearby(db, before)
    assert public(r)[0]["text"] == ANSWER


@pytest.mark.parametrize("extended", [False, True])
def test_window_keeps_human_identity_limits_and_confirmation_order(trial, extended):
    r = trial
    if extended:
        r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.grant(ROOM, BOB, {"history.read"})
    for i in range(55):
        r.app.receive(ROOM, Message(f"raw{i}", "member", f"数字{i}", r.now[0] - 100 + i, author="小房"))
    for i in range(8):
        say(r, f"ask{i}", answer=f"确实回复了{i}")
        packet(r)
    r.now[0] += 10
    r.app.receive(ROOM, Message("same", "member", "这句是群友说的", r.now[0], author="助手"))
    run = view(r, BOB)
    with r.app.store.read() as db:
        rows = scene.nearby(db, run)
    assert len(rows) == 20
    assert rows[-1]["speaker"] == "助手" and not rows[-1].get("context_only")
    assert [x["text"] for x in rows if x.get("origin") == "assistant"] == [f"确实回复了{i}" for i in range(2, 8)]
    assert all("ref" not in x and "member_ref" not in x for x in rows if x.get("context_only"))


def test_acks_order_different_runs_and_reopening_keeps_the_order(trial):
    r = trial
    r.app.grant(ROOM, BOB, {"history.read"})
    say(r, "first", answer="迟到的确认")
    d = r.app.delivery
    first = d.claim(ROOM, "desk")
    assert d.begin(ROOM, "desk", first.attempt)
    say(r, "second", BOB, answer="先确认")
    packet(r)
    assert [e["text"] for e in public(r)] == ["先确认"]
    r.now[0] += 1
    assert d.receipt(ROOM, "desk", first.attempt, "confirmed") == "confirmed"
    assert d.receipt(ROOM, "desk", first.attempt, "uncertain") == "confirmed"
    r.app = r.reopen()
    assert [e["text"] for e in public(r)] == ["先确认", "迟到的确认"]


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
    from .test_grounded_memory import save
    from .test_grounded_window import active

    r = active(trial)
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

    from .test_memory import OTHER as destination
    from .test_sharing import allow, pair, publish

    r = rig
    ref = pair(r)
    allow(r.app)
    publish(r.app, ref)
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


def test_member_filter_does_not_treat_assistant_as_a_member(trial):
    r = trial
    r.app.grant(ROOM, BOB, {"history.read"})
    r.app.receive(ROOM, Message("human", "someone", "青岩馆原话", r.now[0], author="助手"))
    say(r)
    packet(r)
    r.model.replies = [tools(("q", "recall", {"query": "青岩馆", "speaker": "助手"}))]
    say(r, "b", BOB, "查群友助手说过什么", "青岩馆原话")
    reply = result(r.model.calls[-1], "q")
    assert "assistant_context" not in reply and ANSWER not in str(reply)
    assert "青岩馆原话" in str(reply["items"])


def test_admin_and_execution_diagnostics_stay_out_of_the_public_window(trial):
    from .test_diagnostics import issue, question

    r = trial
    r.app.grant(ROOM, BOB, {"history.read"})
    _, source = issue(r)
    rid = question(r)
    assert rid and r.app.work_one() == rid
    diagnostic = packet(r)
    assert diagnostic.text and diagnostic.item != source.item
    r.app.set_group_access(ROOM, personas={"小风": {"style": "自然"}})
    role = r.app.receive(ROOM, Message("role", ALICE, "/人设 小风", r.now[0], True))
    assert role and r.app.work_one() == role
    assert "小风" in packet(r).text
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM assistant_parts WHERE run IN (?,?)", (rid, role)).fetchone()
    assert not public(r, BOB)


def test_plain_bot_context_drops_before_member_history_when_prompt_is_full():
    from wechat_agent.v3.policy.budget import Budget

    data = {"request": "问题", "turns": [{"answer": "本人历史"}], "nearby": [{"text": "旧" * 200}]}
    payload, _ = Budget(window=4500).fit("answer", "", data)
    assert not json.loads(payload)["nearby"] and "本人历史" in payload and data["nearby"]


def test_completed_one_off_group_result_remains_until_authority_revoked(trial):
    from .test_job_tasks import ONCE, change, current, request

    r = trial
    r.app.grant(ROOM, ALICE, {"schedule.agent", "history.read"})
    r.app.grant(ROOM, BOB, {"history.read"})
    task = request(r, trigger=ONCE)
    task["task"]["objective"] = "给本群写一句开学祝福"
    change(r, **task)
    r.now[0] = current(r).next_at
    assert r.app.register_due() == 1
    r.model.replies = ["愿大家学有所获。"]
    assert r.app.work_one()
    sent = packet(r)
    assert not r.app.jobs(ROOM, ALICE)
    assert public(r, BOB)[0]["text"] == sent.text == "愿大家学有所获。"
    r.app.grant(ROOM, ALICE, {"history.read"})
    assert not public(r, BOB)


def test_personal_context_cannot_be_republished_by_a_derived_follow_up(trial):
    from .test_grounded_window import active

    r = active(trial)
    r.app.grant(ROOM, BOB, {"history.read"})
    say(r, text="结合我平时的工作评价一下我")
    packet(r)
    say(r, "again", text="把前一句压缩下", answer="摘要内容")
    assert last(r)["turns"]
    ref = packet(r).item
    run = view(r, BOB)
    with r.app.store.read() as db:
        assert not assistant.quote(db, run, ref)
        assert not assistant.recall(db, Timeline.bind(db, run), "摘要内容")
    assert not public(r, BOB)
