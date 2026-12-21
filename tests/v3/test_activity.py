"""One host fact for each request. Reading it does not rerun the plugin, send again or expose arguments."""

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.activity import lookup, projection
from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import encode

from .native_support import names, receive, result, run, tools
from .support import ALICE, MONTH, ROOM, deliver


@pytest.fixture
def native(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(ROOM, ALICE, {"history.read", "schedule.repeat", "links.read", "web.search"})
    return trial


def schedule(r, request="每个月4号提醒发月报", key="order"):
    r.model.replies = [tools(("plan", "schedule", MONTH)), "不可信的执行声明"]
    return run(r, request, key)


def prompt(r):
    return json.loads(r.model.calls[-1]["messages"][0]["content"])


def test_natural_schedule_lookup_is_visible_without_disclosing_the_reminder(native):
    r = native
    schedule(r)
    assert "已设置" in deliver(r).text
    r.model.replies = [tools(("list", "schedule", {"action": "list"})), "假的列表"]
    listing = run(r, "查下我的定时任务", "list")
    assert "发月报" in deliver(r).text
    before = len(r.model.calls)
    run(r, "你刚才做了什么？", "status")
    assert "已查看提醒列表" in deliver(r).text
    assert len(r.model.calls) == before
    r.model.replies = ["我可以解释"]
    run(r, "具体解释一下刚才的处理", "detail")
    data = prompt(r)["last_activity"]
    assert data["action"] == "查看日程" and data["source"] == "对话"
    assert data["outputs"] == [{"kind": "文字", "receipt": "微信已确认"}]
    assert "schedule" in data["tools"]
    assert not any(x in encode(data) for x in ("发月报", "假的列表", listing, ALICE, "查下我的定时任务"))
    assert len(r.app.jobs(ROOM, ALICE)) == 1


@pytest.mark.parametrize("state", ["failed", "uncertain"])
def test_execution_is_independent_of_confirmation_and_late_ack(native, state):
    r = native
    schedule(r)
    if state == "failed":
        packet = r.app.delivery.claim(ROOM, "desk")
        assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "failed") == "failed"
    else:
        packet = deliver(r, "uncertain")
    run(r, "刚才的提醒设好了吗？", "ask")
    answer = deliver(r).text
    assert "已创建提醒" in answer and ("发送失败" if state == "failed" else "送达未知") in answer
    if state == "uncertain":
        assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
        run(r, "刚才发出去了吗", "late")
        answer = deliver(r).text
        assert "已创建提醒" in answer and "微信已确认" in answer and "未知" not in answer
    assert len(r.app.jobs(ROOM, ALICE)) == 1 and len(r.model.calls) == 2
    assert not r.app.delivery.claim(ROOM, "desk")


def test_timer_has_its_own_receipt_without_a_model_turn(native):
    r = native
    schedule(r)
    deliver(r)
    r.now[0] = r.app.jobs(ROOM, ALICE)[0].next_at
    assert r.app.register_due() and "发月报" in deliver(r).text
    run(r, "刚才你发的是什么？", "after_due")
    text = deliver(r).text
    assert "到期提醒已触发" in text and "微信已确认" in text and "发月报" not in text
    assert len(r.model.calls) == 2 and not r.app.register_due()


@pytest.mark.parametrize("state", ["created", "fired", "uncertain", "expired", "removed"])
def test_verified_host_result_is_not_denied_or_reused_as_a_new_receipt(native, state):
    r = native
    schedule(r)
    deliver(r, "uncertain" if state == "uncertain" else "confirmed")
    if state == "fired":
        r.now[0] = r.app.jobs(ROOM, ALICE)[0].next_at
        assert r.app.register_due() == 1
        deliver(r)
    r.now[0] += 1000

    def answer():
        if state == "expired":
            r.now[0] += lookup.PROMPT_MS
        elif state == "removed":
            r.app.exclude(ROOM, "order")
        return "微信已确认发送成功。另一个群也已收到，我已取消提醒。"

    r.model.replies = [answer]
    run(r, "具体解释一下刚才的处理", "detail")
    assert "last_activity" in prompt(r)
    if state in ("removed", "expired"):
        # An invalidated lease can also suppress the entire reply.
        if packet := r.app.delivery.claim(ROOM, "desk"):
            assert "上一条记录" not in packet.text and "微信已确认" not in packet.text
        return
    text = deliver(r).text
    assert "上一条记录" in text and "本轮没有执行新操作" in text
    assert ("到期提醒已触发" if state == "fired" else "已创建提醒") in text
    assert ("送达未知" if state == "uncertain" else "微信已确认") in text
    assert all(word not in text for word in ("另一个群", "已取消", "发月报"))
    assert len(r.app.jobs(ROOM, ALICE)) == 1 and not r.app.register_due()


def test_recall_is_explicit_local_self_only_and_expires(native):
    r = native
    schedule(r)
    deliver(r)
    r.now[0] += lookup.PROMPT_MS + 1
    r.model.replies = ["好呀"]
    run(r, "聊点别的吧", "next")
    assert "last_activity" not in prompt(r)
    deliver(r)
    for index in range(2):
        r.model.replies = [tools(("last", "recall", {"collections": ["activity"]})), "我刚才发了10张图"]
        run(r, "查一下我的执行记录", f"history{index}")
        offered = r.model.calls[-2]
        assert "recall" in names(offered)
        facts = result(r.model.calls[-1], "last")
        text = deliver(r).text
        assert not r.web.calls and "发月报" not in text + str(facts) and "10张图" not in text
        if not index:
            assert "已创建提醒" in str(facts) and "已创建提醒" in text
        else:
            assert facts["safe_code"] == "empty_result" and "没查到" in text
        r.now[0] += lookup.HISTORY_MS + 1


def test_activity_cannot_be_widened_to_another_subject_or_chat(native):
    r = native
    schedule(r)
    deliver(r)
    other = Scope("account", "group", "another")
    r.app.configure(other, enabled=True)
    for i, (scope, actor) in enumerate(((ROOM, "bob"), (other, ALICE))):
        r.app.grant(scope, actor, {"history.read"})
        r.model.replies = ["在呢"]
        rid = r.app.receive(scope, Message("different" + str(i), actor, "之前呢", r.now[0], True))
        assert r.app.work_one() == rid and "last_activity" not in prompt(r)
        deliver(r, scope=scope)
        r.model.replies = [tools(("get", "recall", {"collections": ["activity"], "actor": ALICE})), "查不到"]
        rid = r.app.receive(scope, Message("other" + str(i), actor, "查一下我的执行记录", r.now[0], True))
        assert r.app.work_one() == rid and "发月报" not in str(r.model.calls[-2:])
        assert "已创建" not in deliver(r, scope=scope).text


@pytest.mark.parametrize("mode", ["grant", "reset", "excluded"])
def test_source_must_still_be_visible_on_followup(native, mode):
    r = native
    schedule(r)
    deliver(r)
    follow = r.app.receive(ROOM, Message("follow", ALICE, "你刚才做了啥？", r.now[0], True))
    with r.app.store.write() as db:
        if mode == "excluded":
            db.execute("UPDATE events SET excluded=1 WHERE s=? AND key='order'", (ROOM.key,))
        elif mode == "reset":
            db.execute("INSERT INTO conversation_resets VALUES(?,?,1)", (ROOM.key, ALICE))
        else:
            db.execute("UPDATE members SET revision=revision+1 WHERE s=? AND actor=?", (ROOM.key, ALICE))
    r.app.work_one()
    with r.app.store.read() as db:
        assert not db.execute(
            "SELECT 1 FROM outbox WHERE run=? AND text LIKE '%已创建%'", (follow,)
        ).fetchone()


def test_ordinary_chat_is_not_mirrored_or_confused_with_a_status_question(native):
    r = native
    r.model.replies = ["你好", "我不清楚他做了什么"]
    run(r)
    deliver(r)
    run(r, "他刚才成功了吗", "other")
    assert len(r.model.calls) == 2 and "last_activity" not in prompt(r)
    assert not projection.status_question("你刚才做了什么？请重复执行。")


def test_status_without_a_matching_source_never_offers_actions(native):
    r = native
    for key, target in (("none", ""), ("quote", "absent")):
        rid = run(r, "刚才的提醒设好了吗？", key, reply_to=target)
        assert r.app.status(ROOM, ALICE, rid)["reason"] == "diagnostic"
        assert "没有可确认" in deliver(r).text
    assert not r.model.calls and not r.app.jobs(ROOM, ALICE)


def test_proactive_answer_is_visible_only_to_triggering_member(rig):
    r = rig
    r.app.set_participation(ROOM, free=True, cooldown_s=70, max_daily=1)
    r.model.replies = ["我来试试。"]
    first = r.app.receive(ROOM, Message("question", ALICE, "谁可以解释一下？", r.now[0]))
    assert r.app.work_one() == first and deliver(r).text == "我来试试。"
    run(r, "你刚才做了什么？", "status")
    assert "主动接话" in deliver(r).text
    other = r.app.receive(ROOM, Message("question2", "bob", "你刚才做了什么？", r.now[0], True))
    assert r.app.work_one() == other and "没有可确认" in deliver(r).text
    assert len(r.model.calls) == 1 and r.app.participation(ROOM)["used"] == 1


def test_report_projection_honours_actual_fallback_and_shared_delivery(native):
    from .support import ANALYSIS

    r = native
    r.app.grant(ROOM, "bob", {"history.read", "schedule.repeat", "links.read", "web.search"})
    r.app.backfill(ROOM, [Message("news", "lucy", "周四验收", r.now[0] - 1000, author="小张")])
    order = tools(("form", "group_report", {"period": "today", "format": "image"}))
    r.model.replies = [order, "好了", json.dumps(ANALYSIS), order, "好了"]
    run(r, "把今天的群聊总结做成群报长图", "one")
    follow = r.app.receive(ROOM, Message("second", "bob", "把今天的群聊总结做成群报长图", r.now[0], True))
    assert r.app.work_one() == follow
    item = r.app.delivery.claim(ROOM, "desk")
    assert item.kind == "image"
    text = r.app.delivery.downgrade(ROOM, "desk", item.attempt, lambda _: "文字替代")
    assert text.kind == "text" and r.app.delivery.begin(ROOM, "desk", text.attempt)
    assert r.app.delivery.receipt(ROOM, "desk", text.attempt, "confirmed") == "confirmed"
    assert not r.app.delivery.claim(ROOM, "desk")
    for actor in (ALICE, "bob"):
        rid = r.app.receive(ROOM, Message("query" + actor, actor, "刚才的群报发出去了吗？", r.now[0], True))
        assert r.app.work_one() == rid
        answer = deliver(r).text
        assert "1 条消息" in answer and "改投文字" in answer and "微信已确认发送文字" in answer
        assert "周四验收" not in answer and "小张" not in answer
    assert len(r.model.calls) == 5


def test_receipt_and_issue_are_from_the_same_request_after_a_late_failure(native):
    r = native
    schedule(r)
    packet = r.app.delivery.claim(ROOM, "desk")
    assert r.app.delivery.begin(ROOM, "desk", packet.attempt)
    r.model.replies = [tools(("list", "schedule", {"action": "list"})), "不可信列表"]
    run(r, "查下我的定时任务", "list")
    deliver(r)
    r.now[0] += 10
    r.app.delivery.receipt(ROOM, "desk", packet.attempt, "uncertain")
    r.model.replies = ["还在"]
    run(r, "再详细讲讲刚才的操作", "more")
    data = prompt(r)
    assert data["last_activity"]["action"] == "查看日程" and "last_issue" not in data
    assert "未知" not in encode(data["last_activity"])


def test_public_quote_can_only_confirm_the_exact_item(native):
    from wechat_agent.v3.delivery import enqueue

    r = native
    r.app.grant(ROOM, "bob", {"history.read"})
    rid = schedule(r)
    first = deliver(r)
    with r.app.store.write() as db:
        enqueue(db, ROOM.key, rid, r.now[0], "同一任务中的其他消息", part=1)
    deliver(r, "uncertain")
    q = r.app.receive(ROOM, Message("public", "bob", "发出去了吗？", r.now[0], True, reply_to=first.item))
    assert q and r.app.work_one() == q
    assert deliver(r).text == "这条回复有微信确认回执。"
    assert len(r.model.calls) == 2


def test_history_lookup_does_not_become_the_last_operation_or_an_old_reply(native):
    r = native
    schedule(r)
    deliver(r, "uncertain")
    r.model.replies = [tools(("get", "recall", {"collections": ["activity"]})), "不能把历史当作新操作"]
    run(r, "查一下我的执行记录", "history")
    assert "送达未知" in deliver(r).text
    run(r, "你刚才做了什么？", "status")
    assert "已创建提醒" in deliver(r).text
    r.now[0] += lookup.PROMPT_MS + 1
    r.model.replies = ["早上好"]
    run(r, "早", "morning")
    assert "送达未知" not in encode(prompt(r))
    assert "last_activity" not in prompt(r)


def test_search_followup_names_actual_tool_without_revealing_query_or_repeating_it(native):
    from .native_support import ARTICLE, FETCH, LINK

    r = native
    r.web.pages = [ARTICLE]
    r.model.replies = [FETCH, "周五能看到行星。"]
    run(r, "读 " + LINK, "url")
    deliver(r)
    run(r, "你刚才干了啥？", "status")
    reply = deliver(r).text
    assert "读取链接或媒体" in reply and "行星" not in reply and "private" not in reply
    assert len(r.model.calls) == 2 and len(r.web.calls) == 1


def test_automatic_share_can_be_explained_without_another_request_to_the_site(rig):
    from .test_shares import ALLOW, OK, Reader, card

    r = rig
    r.app.web = Reader()
    r.app.set_web(ROOM, enabled=True, auto=True, llm_review=True)
    r.model.replies = [ALLOW, OK]
    rid = card(r, "auto", actor=ALICE)
    assert rid and r.app.work_one() == rid
    assert "等待" in deliver(r).text
    run(r, "你刚才做了什么？", "explain")
    assert "读取分享" in deliver(r).text
    assert len(r.model.calls) == 2 and len(r.app.web.calls) == 1


def test_recall_history_needs_the_existing_grant(native):
    r = native
    r.app.grant(ROOM, ALICE, set())
    rid = run(r, "查一下我的执行记录")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "permission_denied"
    assert not r.model.calls and not r.web.calls
    assert "权限" in deliver(r).text


def test_withdrawing_a_pending_cancellation_does_not_claim_the_job_was_removed(native):
    r = native
    schedule(r)
    deliver(r)
    r.app.merge_ms = 1000
    pending = receive(r, "取消发月报", "cancel")
    r.now[0] += 300
    receive(r, "别取消了", "stop")
    assert r.app.status(ROOM, ALICE, pending)["state"] == "cancelled"
    assert "停止" in deliver(r).text
    run(r, "刚才做了什么？", "explain")
    text = deliver(r).text
    assert "日程没有改动" in text and "已取消提醒" not in text
    assert len(r.app.jobs(ROOM, ALICE)) == 1 and len(r.model.calls) == 2
