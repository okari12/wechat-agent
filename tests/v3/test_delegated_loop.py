"""Golden calendar cases through the real Runner, durable dispatcher and WeChat Outbox."""

import json
from datetime import datetime

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.context import scene
from wechat_agent.v3.scheduling.calendar import CN, stamp
from wechat_agent.v3.web.reader import Page
from wechat_agent.v3.workspace import assets

from .native_support import names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_workbench import GRANTS, bench, calc, drawing, pick, preview  # noqa: F401


def day(d, h=0):
    return stamp(datetime(2026, 12, d, h, tzinfo=CN))


def context(r):
    return json.loads(r.model.calls[-1]["messages"][0]["content"])


@pytest.mark.parametrize("conflict", [False, True])
def test_x07_edit_pair_by_verified_receipt(bench, conflict):  # noqa: F811
    r = bench
    r.now[0] = day(20, 16)
    a, b = "明早八点提醒我带书", "明早十点提醒我带水"
    r.model.replies = [
        tools(
            ("a", "schedule", {"op": "create", "text": "带书", "evidence": a}),
            ("b", "schedule", {"op": "create", "text": "带水", "evidence": b}),
        ),
        "等待确认。",
    ]
    run(r, a + "，" + b)
    sent = deliver(r).text
    assert "带书" in sent and "带水" in sent
    before = r.app.jobs(ROOM, ALICE)
    assert [j.next_at for j in before] == [day(21, 8), day(21, 10)]

    def propose():
        refs = context(r)["confirmed_schedule_refs"]
        assert len(set(refs)) == 2
        return tools(
            ("later", "schedule", {"op": "edit", "refs": refs, "changes": {"local": "2026-12-21 09:00", "hour": 0, "day": 0}})
        )

    def finish():
        assert result(r.model.calls[-1], "later")["count"] == 2
        if conflict:
            r.app.manage(
                ROOM,
                ALICE,
                "console",
                {"action": "edit", "ref": before[-1].ref, "changes": {"local": "2026-12-21 11:00"}},
            )
        return "两条都改好了。"

    r.now[0] += 1000
    r.model.replies = [propose, finish]
    key = run(r, "把刚才那两条都改到明早九点，各保留一次。", "both")
    jobs = r.app.jobs(ROOM, ALICE)
    assert {j.id for j in jobs} == {j.id for j in before}
    assert {j.text: j.next_at for j in jobs} == {
        "带书": day(21, 8 if conflict else 9),
        "带水": day(21, 11 if conflict else 9),
    }
    packet = deliver(r)
    if conflict:
        assert jobs[0] == before[0] and "改好了" not in packet.text and "已修改" not in packet.text
    else:
        assert packet.text.count("09:00") == 2
    assert not r.app.delivery.claim(ROOM, "desk")
    profile = r.app.native_read
    r.app.close()
    r.app = r.reopen(profile)
    assert not r.app.work_one() and r.app.jobs(ROOM, ALICE) == jobs
    assert len(r.app.status(ROOM, ALICE, key)["delivery"]) == 1


OBJECTIVE = "看看上周群里讨论过的显卡，查一下现在公开售价，按预算画个对比图发群里。没确认的型号先别算。"
ORDER = {
    "op": "create",
    "task": {"objective": OBJECTIVE, "window": "previous_week", "sources": "both", "output": "chart"},
    "trigger": {"kind": "weekly", "weekday": 1, "hour": 9},
}


def assigned(r):
    r.now[0] = day(20, 16)
    r.app.backfill(
        ROOM,
        [
            Message(f"m{d}", "member", text, day(d))
            for d, text in [
                (13, "显卡过期型号 X98"),
                (15, "显卡先看 A17、B24，预算 3200。"),
                (18, "显卡 B24 更正为 C31。"),
                (19, "显卡确认 A17 和 C31，D40 待定。"),
            ]
        ],
    )
    r.app.grant(ROOM, ALICE, GRANTS | {"schedule.agent"})
    r.model.replies = [tools(("weekly", "schedule", ORDER)), "这里只是暂存。"]
    run(r, "每周一早上九点，" + OBJECTIVE)
    (job,) = r.app.jobs(ROOM, ALICE)
    assert job.next_at == day(21, 9) and job.format == "agent" and not r.web.calls
    assert "09:00" in deliver(r).text
    r.now[0] = job.next_at
    r.app.backfill(ROOM, [Message("future", "bob", "显卡新消息 X99", day(21))])
    r.model.calls.clear()
    return job


@pytest.mark.parametrize("blocked", ["", "revoke", "disable"])
def test_x08_scheduled_history_search_compute_publish(drawing, blocked):  # noqa: F811
    r = drawing
    r.app.grant(ROOM, "other", {"history.read"})
    assigned(r)
    if blocked:
        if blocked == "revoke":
            r.app.grant(ROOM, ALICE, GRANTS)
        else:
            r.app.set_skill(ROOM, "schedules", enabled=False)
        r.app.register_due()
        r.app.work_one()
        assert not r.web.calls and not r.model.calls and not r.app.delivery.claim(ROOM, "desk")
        return
    assert r.app.register_due() == 1

    def history():
        view = context(r)
        assert (view["window_start"], view["window_end_exclusive"]) == (day(14), day(21))
        assert not {"schedule", "memory", "voice"} & names(r.model.calls[-1])
        return tools(("e", "recall", {"query": "显卡", "collections": ["chat"]}))

    def quotes():
        rows = str(result(r.model.calls[-1], "e")["items"])
        assert all(t in rows for t in ("更正", "预算", "3200", "A17", "C31", "待定"))
        assert "X98" not in rows and "X99" not in rows
        return tools(
            ("qa", "web_search", {"query": "A17 显卡 价格"}),
            ("qc", "web_search", {"query": "C31 显卡 价格"}),
        )

    desc = {"kind": "bar", "title": "显卡售价减去群预算", "unit": "元"}

    def compute():
        ids = [result(r.model.calls[-1], k)["evidence_id"] for k in ("e", "a", "c")]
        return calc(
            "import re\nrows, a, c = sources\n"
            "budget = int(re.search('预算 *([0-9]+)', ' '.join(p['text'] for p in rows))[1])\n"
            "[[label,int(re.search('[0-9]+', page[0]['text'])[0])-budget] "
            "for label,page in [('A17',a),('C31',c)]]",
            inputs=ids,
            outputs=desc,
        )

    a, c = [
        Page("ok", f"https://shop.example/{m}", m, p + " 元。")
        for m, p in (("A17", "2999"), ("C31", "3399"))
    ]
    r.web.pages = [[a], [c], a, c]
    fetch = tools(("a", "web_fetch", {"target": "hit1"}), ("c", "web_fetch", {"target": "hit2"}))
    r.model.replies = [
        history,
        quotes,
        fetch,
        compute,
        preview(r),
        pick(r),
        "A17 为 2999 元，低于预算 201 元。C31 为 3399 元，超 199 元。\n[参考来源]",
    ]
    rid = r.app.work_one()
    assert rid and len(r.model.calls) == 7
    assert sorted(c[1] for c in r.web.calls if c[0] == "search") == ["A17 显卡 价格", "C31 显卡 价格"]
    assert result(r.model.calls[-1], "calc")["value"] == [["A17", -201], ["C31", 199]]
    msg = deliver(r).text
    assert all(s in msg for s in ("低于预算 201", "超 199", "shop.example/A17", "shop.example/C31"))
    chart = deliver(r)
    assert chart.kind == "image"
    assert assets.load_image(r.app.store.root, chart.asset).startswith(b"\x89PNG")
    assert not r.app.register_due() and not r.app.work_one() and not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed", "confirmed"]
    with r.app.store.read() as db:
        through = db.execute("SELECT max(seq) FROM events WHERE s=?", (ROOM.key,)).fetchone()[0]
        viewer = {"s": ROOM.key, "actor": "other", "anchor": r.now[0], "through_seq": through}
        text, image = [row for row in scene.nearby(db, viewer) if row.get("context_only")]
        assert "低于预算 201" in text["text"] and OBJECTIVE not in str(text)
        assert image["kind"] == "image" and image["count"] == 1 and "text" not in image


def test_new_grants_do_not_expand_a_scheduled_loop(bench):  # noqa: F811
    r = bench
    r.now[0] = day(20, 16)
    grants = {"schedule.agent", "schedule.repeat", "history.read"}
    r.app.grant(ROOM, ALICE, grants, denied={"web.search", "links.read"})
    objective = "给大家讲个科学小故事"
    order = {"op": "create", "task": {"objective": objective, "output": "text"}, "trigger": ORDER["trigger"]}
    r.model.replies = [tools(("j", "schedule", order)), "等回执。"]
    run(r, "每周一早上九点，" + objective)
    (job,) = r.app.jobs(ROOM, ALICE)
    deliver(r)
    r.app.grant(ROOM, ALICE, grants | GRANTS, denied=set())
    r.now[0] = job.next_at
    assert r.app.register_due() == 1
    r.model.replies = ["我来讲个科学故事。"]
    assert r.app.work_one()
    assert not ({"web_search", "sandbox", "memory", "schedule"} & names(r.model.calls[-1]))
    assert "科学故事" in deliver(r).text and not r.web.calls


@pytest.mark.parametrize("late", ["none", "member", "group", "revoke"])
def test_member_notices_are_free_and_rechecked_before_delivery(bench, late):  # noqa: F811
    r = bench
    r.now[0] = day(20, 16)
    r.app.grant(ROOM, ALICE, {"history.read"})
    r.app.set_group_access(ROOM, repeat_reminders=True)
    orders = ["每周一早上九点提醒我带" + thing for thing in ("水", "书")]
    r.model.replies = [
        tools(
            *[
                (
                    str(i),
                    "schedule",
                    {"op": "create", "trigger": ORDER["trigger"], "text": body[-2:], "evidence": body},
                )
                for i, body in enumerate(orders)
            ]
        ),
        "等确认。",
    ]
    run(r, "，".join(orders))
    assert deliver(r).text.count("已设置") == 2
    r.model.calls.clear()
    r.now[0] = day(21, 9)
    if late == "member":
        r.app.set_schedule_policy(ROOM, per_member=1, per_scope=3, min_interval=15)
    assert r.app.register_due() == (1 if late == "member" else 2)
    if late == "group":
        r.app.set_schedule_policy(ROOM, per_member=1, per_scope=1, min_interval=15)
    if late == "revoke":
        r.app.set_group_access(ROOM, repeat_reminders=False)
    assert not r.app.work_one()
    if late == "none":
        sent = [deliver(r).text, deliver(r).text]
        assert all(sum(word in text for text in sent) == 1 for word in ("带水", "带书"))
    elif late != "revoke":
        assert "带水" in deliver(r).text
    assert not r.app.delivery.claim(ROOM, "desk") and not r.model.calls and not r.web.calls


@pytest.mark.parametrize("text", ["把发票交给小何，核对收件单", "不要发月报"])
def test_literal_notice_preserves_punctuation_and_negation(bench, text):  # noqa: F811
    r = bench
    r.now[0] = day(20, 16)
    args = {"op": "create", "text": text}
    r.model.replies = [tools(("n", "schedule", args)), "暂存。"]
    run(r, "明早九点提醒我" + text)
    assert text in deliver(r).text
    (job,) = r.app.jobs(ROOM, ALICE)
    assert job.text == text
    r.now[0] = job.next_at
    r.model.calls.clear()
    assert r.app.register_due() == 1 and text in deliver(r).text
    assert not r.model.calls
