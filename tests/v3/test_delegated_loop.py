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
    drawing.app.grant(ROOM, "other", {"history.read"})
    assigned(drawing)
    if blocked:
        if blocked == "revoke":
            drawing.app.grant(ROOM, ALICE, GRANTS)
        else:
            drawing.app.set_skill(ROOM, "schedules", enabled=False)
        drawing.app.register_due()
        drawing.app.work_one()
        assert not drawing.web.calls and not drawing.model.calls and not drawing.app.delivery.claim(ROOM, "desk")
        return
    assert drawing.app.register_due() == 1

    def history():
        view = context(drawing)
        assert (view["window_start"], view["window_end_exclusive"]) == (day(14), day(21))
        assert not {"schedule", "memory", "voice"} & names(drawing.model.calls[-1])
        return tools(("e", "recall", {"query": "显卡", "collections": ["chat"]}))

    def quotes():
        rows = str(result(drawing.model.calls[-1], "e")["items"])
        assert all(t in rows for t in ("更正", "预算", "3200", "A17", "C31", "待定"))
        assert "X98" not in rows and "X99" not in rows
        return tools(("qa", "web_search", {"query": "A17 显卡 价格"}), ("qc", "web_search", {"query": "C31 显卡 价格"}))

    desc = {"kind": "bar", "title": "显卡售价减去群预算", "unit": "元"}

    def compute():
        ids = [result(drawing.model.calls[-1], k)["evidence_id"] for k in ("e", "a", "c")]
        return calc(
            "import re\nrows, a, c = sources\n"
            "budget = int(re.search('预算 *([0-9]+)', ' '.join(p['text'] for p in rows))[1])\n"
            "[[label,int(re.search('[0-9]+', page[0]['text'])[0])-budget] "
            "for label,page in [('A17',a),('C31',c)]]",
            inputs=ids,
            outputs=desc,
        )

    a, c = [Page("ok", f"https://shop.example/{m}", m, p + " 元。") for m, p in (("A17", "2999"), ("C31", "3399"))]
    drawing.web.pages = [[a], [c], a, c]
    fetch = tools(("a", "web_fetch", {"target": "hit1"}), ("c", "web_fetch", {"target": "hit2"}))
    drawing.model.replies = [
        history,
        quotes,
        fetch,
        compute,
        preview(drawing),
        pick(drawing),
        "A17 为 2999 元，低于预算 201 元。C31 为 3399 元，超 199 元。\n[参考来源]",
    ]
    rid = drawing.app.work_one()
    assert rid and len(drawing.model.calls) == 7
    assert sorted(c[1] for c in drawing.web.calls if c[0] == "search") == ["A17 显卡 价格", "C31 显卡 价格"]
    assert result(drawing.model.calls[-1], "calc")["value"] == [["A17", -201], ["C31", 199]]
    msg = deliver(drawing).text
    assert all(s in msg for s in ("低于预算 201", "超 199", "shop.example/A17", "shop.example/C31"))
    chart = deliver(drawing)
    assert chart.kind == "image"
    assert assets.load_image(drawing.app.store.root, chart.asset).startswith(b"\x89PNG")
    assert not drawing.app.register_due() and not drawing.app.work_one() and not drawing.app.delivery.claim(ROOM, "desk")
    assert drawing.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed", "confirmed"]
    with drawing.app.store.read() as db:
        through = db.execute("SELECT max(seq) FROM events WHERE s=?", (ROOM.key,)).fetchone()[0]
        viewer = {"s": ROOM.key, "actor": "other", "anchor": drawing.now[0], "through_seq": through}
        text, image = [row for row in scene.nearby(db, viewer) if row.get("context_only")]
        assert "低于预算 201" in text["text"] and OBJECTIVE not in str(text)
        assert image["kind"] == "image" and image["count"] == 1 and "text" not in image


def test_new_grants_do_not_expand_a_scheduled_loop(bench):  # noqa: F811
    bench.now[0] = day(20, 16)
    grants = {"schedule.agent", "schedule.repeat", "history.read"}
    bench.app.grant(ROOM, ALICE, grants, denied={"web.search", "links.read"})
    objective = "给大家讲个科学小故事"
    order = {"op": "create", "task": {"objective": objective, "output": "text"}, "trigger": ORDER["trigger"]}
    bench.model.replies = [tools(("j", "schedule", order)), "等回执。"]
    run(bench, "每周一早上九点，" + objective)
    (job,) = bench.app.jobs(ROOM, ALICE)
    deliver(bench)
    bench.app.grant(ROOM, ALICE, grants | GRANTS, denied=set())
    bench.now[0] = job.next_at
    assert bench.app.register_due() == 1
    bench.model.replies = ["我来讲个科学故事。"]
    assert bench.app.work_one()
    assert not ({"web_search", "sandbox", "memory", "schedule"} & names(bench.model.calls[-1]))
    assert "科学故事" in deliver(bench).text and not bench.web.calls
