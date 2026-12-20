"""Multiple obligations share a budget, while each result needs independent evidence."""

import json
from dataclasses import replace

import pytest

from .native_support import ARTICLE, SEARCH, names, receive, run, tools
from .support import ALICE, MONTH, ROOM, deliver
from .test_compound_tasks import PRIMARY, SCHEDULE, SECOND
from .test_compound_tasks import combined as combined  # noqa: PLC0414 - shared pytest fixture
from .test_read_assets import gallery as gallery  # noqa: PLC0414

LOOKUP = "帮我联网核对上海科技馆周六的票价"
WRITE = "每月4号提醒我发月报"
PRICE = "周六成人票 60 元。"
WRITE_CALL = tools(("write", "schedule", dict(MONTH, evidence=WRITE)))
SEARCH_MUSEUM = tools(("tickets", "web_search", {"query": "上海科技馆 周六 票价"}))


def results(r, rid):
    with r.app.store.read() as db:
        return [
            dict(row)
            for row in db.execute(
                "SELECT ordinal,kind,result,safe_code,parts FROM goal_results WHERE s=? AND run=? ORDER BY ordinal",
                (ROOM.key, rid),
            )
        ]


@pytest.mark.parametrize(
    "prompt",
    [
        LOOKUP + "，另外" + WRITE,
        WRITE + "，另外" + LOOKUP,
        WRITE + "；" + LOOKUP,
        LOOKUP + "，" + WRITE,
    ],
)
def test_read_and_change_are_bound_separately_in_any_order(combined, prompt):
    r = combined
    r.web.pages = [[replace(ARTICLE, title="上海科技馆", text=PRICE)]]
    r.model.replies = [
        WRITE_CALL,
        SEARCH_MUSEUM,
        PRICE + "到时候一定叫你，包在我身上。",
    ]
    rid = run(r, prompt)
    text = deliver(r).text
    assert len(r.app.jobs(ROOM, ALICE)) == 1 and len(r.web.calls) == 1
    assert "60" in text and "发月报" in text and "包在我身上" not in text
    rows = results(r, rid)
    assert [(v["kind"], v["result"], v["safe_code"]) for v in rows] == [
        ("reading", "completed", "ok"),
        ("schedule", "completed", "ok"),
    ]
    assert all(json.loads(v["parts"]) == [{"part": 0}] for v in rows)
    assert not any(x in str(rows) for x in ("上海", "月报", "alice", "https://"))
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "suffix,code,expected",
    [
        ("明天提醒我开会", "reminder_missing_time", "几点"),
        ("明早9点提醒我", "reminder_missing_text", "什么"),
        ("明天提醒我发月报，另外每天提醒我买花", "reminder_missing_time", "几点"),
        ("查到有票才提醒我买票", "reminder_conditional", "没设置"),
    ],
)
def test_unsettled_change_preserves_independent_research(
    combined, suffix, code, expected
):
    r = combined
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH]
    draft = {"op": "create", "evidence": suffix.split("，")[0]}
    if code != "reminder_missing_text":
        draft["text"] = draft["evidence"].split("提醒我")[-1]
    r.model.replies.append(tools(("draft", "schedule", draft)))
    r.model.replies.append("周五看到行星。")
    rid = run(r, PRIMARY + "，另外" + suffix)
    text = deliver(r).text
    assert "周五" in text and expected in text
    assert not r.app.jobs(ROOM, ALICE) and len(r.web.calls) == 1
    assert "已设置" not in text
    assert [(v["result"], v["safe_code"]) for v in results(r, rid)] == [
        ("completed", "ok"),
        ("needs_input", code),
    ]


def test_a_search_miss_does_not_erase_a_real_schedule_receipt(combined):
    r = combined
    r.web.pages = [[], []]
    r.model.replies = [
        SCHEDULE,
        SEARCH,
        tools(("retry", "web_search", {"query": "北京"})),
        "价格 999 元，已提醒。",
    ]
    rid = run(r, PRIMARY + SECOND)
    text = deliver(r).text
    assert "发月报" in text and "999" not in text and "没有找到" in text
    assert [(v["result"], v["safe_code"]) for v in results(r, rid)] == [
        ("failed", "empty_result"),
        ("completed", "ok"),
    ]


def test_schedule_contents_cannot_supply_a_fetch_target(combined):
    r = combined
    r.model.replies = [SEARCH, "行星可见。", "未设置提醒。"]
    r.web.pages = [[ARTICLE]]
    run(r, PRIMARY + "，另外每月4号提醒我查看 https://private.example.org/doc")
    assert all("private." not in str(call) for call in r.web.calls)
    assert all(call[0] != "read" for call in r.web.calls)


def test_single_chat_has_no_goal_rows_or_extra_exchange(combined):
    r = combined
    r.model.replies = ["你好。"]
    rid = run(r, "你好")
    assert not results(r, rid) and len(r.model.calls) == 1


def test_step_and_goal_are_persisted_together_before_lane_handoff(combined):
    r = combined
    r.model.replies = [SCHEDULE, SEARCH, "周五。"]
    r.web.pages = [[ARTICLE]]
    rid = receive(r, PRIMARY + SECOND)
    assert r.app.work_one(lane="chat") == rid
    with r.app.store.read() as db:
        row = db.execute(
            "SELECT checkpoint FROM read_runs WHERE run=?", (rid,)
        ).fetchone()
    state = json.loads(row[0])
    assert state["observed"][0]["result"]["proposal"] == "pending_commit"
    assert state["extensions"]["batch"]["items"][0]["effects"][0]["action"] == "create"
    progress = {k: state["observed"][0]["result"][k] for k in ("operation", "proposal", "count")}
    assert progress == {"operation": "create", "proposal": "pending_commit", "count": 1}
    assert not any(v in str(progress) for v in ("月报", "北京", "alice", "https://"))
    assert not results(r, rid)
    assert r.app.work_one(lane="share") == rid
    assert len(results(r, rid)) == 2 and len(r.app.jobs(ROOM, ALICE)) == 1
    assert len(r.web.calls) == 1 and len(r.model.calls) == 3


@pytest.mark.parametrize(
    "prompt",
    [
        "别人说，" + WRITE + "，另外" + LOOKUP,
        "请解释一下“" + WRITE + "，另外" + LOOKUP + "”",
        "别联网，" + LOOKUP + "，另外" + WRITE,
        "不要现在联网，每月4号提醒我上网核对上海科技馆周六的票价",
    ],
)
def test_other_sources_never_grant_external_authority(combined, prompt):
    r = combined
    r.model.replies = [SEARCH_MUSEUM, "收到"]
    run(r, prompt)
    assert not r.web.calls and not r.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize(
    "unavailable,code,reason",
    [
        ("off", "feature_disabled", "开启"),
        ("denied", "permission_denied", "权限"),
        ("reader", "service_unavailable", "连接"),
    ],
)
def test_unavailable_read_preserves_an_authorized_independent_change(
    combined, unavailable, code, reason
):
    r = combined
    if unavailable == "off":
        r.app.set_skill(ROOM, "search", enabled=False)
    elif unavailable == "denied":
        r.app.grant(ROOM, ALICE, {"schedule.repeat", "history.read"})
    else:
        r.web.allow_search = False
    r.model.replies = [WRITE_CALL, SEARCH_MUSEUM, "门票一元，放心！"]
    rid = run(r, LOOKUP + "，另外" + WRITE)
    text = deliver(r).text
    assert not r.web.calls and len(r.app.jobs(ROOM, ALICE)) == 1
    assert reason in text and "一元" not in text and "发月报" in text
    assert all("web_search" not in names(call) for call in r.model.calls)
    assert [(v["result"], v["safe_code"]) for v in results(r, rid)] == [
        ("failed", code),
        ("completed", "ok"),
    ]


@pytest.mark.parametrize("primary", ["算一下2+3", "介绍一下月球"])
def test_an_ordinary_answer_is_not_a_failed_search(combined, primary):
    r = combined
    r.model.replies = [SCHEDULE, "这是一条普通回答。"]
    rid = run(r, primary + SECOND)
    assert not r.web.calls and len(r.app.jobs(ROOM, ALICE)) == 1
    assert [(v["kind"], v["result"]) for v in results(r, rid)] == [
        ("answer", "completed"),
        ("schedule", "completed"),
    ]


@pytest.mark.parametrize(
    "answer",
    [
        "周五可以看到行星。放心，四号一定通知你。",
        "周五可以看到行星，到点我喊你，交给我。",
        "周五可见。放心，一定准时叫你。",
        "周五可见。月报我帮你记着了。",
        "周五可见。提醒已创建并发送。",
    ],
)
def test_unverified_receipts_fall_back_to_supported_evidence(combined, answer):
    r = combined
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH, answer, answer]
    run(r, PRIMARY + SECOND)
    out = deliver(r).text
    assert not r.app.jobs(ROOM, ALICE)
    assert "周五" in out and "没有新建" in out
    assert all(
        claim not in out
        for claim in ("通知你", "喊你", "叫你", "记着了", "已创建", "交给我")
    )


def test_innocent_notice_in_the_evidence_survives(combined):
    r = combined
    r.web.pages = [[replace(ARTICLE, text="天文台提醒，周五有雨。")]]
    r.model.replies = [SEARCH, SCHEDULE, "天文台提醒周五有雨。"]
    run(r, PRIMARY + SECOND)
    text = deliver(r).text
    assert "天文台提醒" in text and "周五" in text and "已设置" in text


def test_discarded_answer_is_not_marked_as_a_completed_goal(combined):
    r = combined
    r.model.replies = [SCHEDULE, "月报的事我记下了，四号一定通知你。"]
    rid = run(r, "介绍一下月球" + SECOND)
    message = deliver(r).text
    assert "已设置" in message and "通知你" not in message
    assert [(v["result"], v["safe_code"]) for v in results(r, rid)] == [
        ("failed", "incomplete_material"),
        ("completed", "ok"),
    ]


def test_goal_write_crash_rolls_back_business_change_outbox_and_receipt(
    combined, monkeypatch
):
    from wechat_agent.v3 import task_goals
    from wechat_agent.v3.runtime import NATIVE_LEASE_MS

    from .test_task_runtime import Crash

    r = combined
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH, SCHEDULE, "周五可见。"]
    rid = receive(r, PRIMARY + SECOND)
    record = task_goals.record

    def lose_process(outcomes, db, run, action):
        record(outcomes, db, run, action)
        for table in ("goal_results", "outbox", "schedule_receipts"):
            assert db.execute(
                f"SELECT 1 FROM {table} WHERE s=? AND run=?", (ROOM.key, rid)
            ).fetchone()
        raise Crash()

    with monkeypatch.context() as m:
        m.setattr(task_goals, "record", lose_process)
        with pytest.raises(Crash):
            r.app.work_one()
    assert not results(r, rid) and not r.app.jobs(ROOM, ALICE)
    assert not r.app.delivery.claim(ROOM, "desk")
    r.now[0] += NATIVE_LEASE_MS
    assert r.app.work_one() == rid
    assert len(r.web.calls) == 1 and len(r.model.calls) == 3
    assert len(r.app.jobs(ROOM, ALICE)) == 1 and len(results(r, rid)) == 2
    assert "已设置" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
